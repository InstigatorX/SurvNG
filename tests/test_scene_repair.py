"""Slice 3: the per-sighting subject repair, its job, its guard and its eligibility pin.

See docs/engineering/subject-association-gate-and-split.md, "Slice 3 design".
"""
from dataclasses import replace
import itertools
import json
import math
import random
import sqlite3
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from survng.app.event_store import EventStore
from survng.app.event_store import scene_association as gate
from survng.app.event_store import scenes
from survng.app.event_store.scene_alert_policy import may_raise, notifying_subjects, subjects_allow, visible_decision
from survng.app.event_store.scene_association import (
    RepairInput,
    Sighting,
    finalize_plan,
    repair_plan,
    repair_proposals,
)
from survng.app.event_store.scene_repair import REPAIR_MAX_ATTEMPTS, SceneRepairError
from survng.app.scene_repair_worker import SceneRepairWorker

BASE = 1800000000
RUN = "1:tracking:1:run:"


# Pure fixtures: sightings as the rule reads them.

def box(x, y=10, w=20, h=50):
    return {"x1": x, "y1": y, "x2": x + w, "y2": y + h}


def sight(id, subject, second, key, x, *, source="recorded_main", label="person", camera="gate", y=10, w=20,
          h=50, **extra):
    payload = {"label": label, "confidence": .9, "frame_source": source, "detection_frame_width": 100,
               "detection_frame_height": 100, "box": box(x, y, w, h), **extra}
    return Sighting(id, subject, camera, BASE + second, key or "", payload)


def track(prefix, subject, seconds, x_at, key, **extra):
    return [sight(f"{prefix}{index}", subject, second, key, x_at(second), source="tracking", **extra)
            for index, second in enumerate(seconds)]


def steps(start, stop, step=0.25):
    count = int(round((stop - start) / step))
    return [round(start + step * index, 4) for index in range(count + 1)]


def data(sightings, *, events=None, locked=(), finished=(1,)):
    sightings = tuple(sightings)
    return RepairInput(sightings, events or {s.id: 1 for s in sightings}, frozenset(locked), frozenset(finished))


def moves(plan):
    return dict(plan.moves)


def applied(input_, plan):
    """The sightings after the plan, with fresh ids for new subjects."""
    target = dict(plan.moves)
    named = {name: f"subject-{index}" for index, (name, _) in enumerate(plan.new_subjects)}
    return replace(input_, sightings=tuple(
        Sighting(s.id, named.get(target.get(s.id), target.get(s.id, s.subject)), s.camera, s.epoch, s.key, s.payload)
        for s in input_.sightings))


def walker(subject="B", key=RUN + "1", x0=10, start=0.0, stop=3.0, speed=0.0, prefix="t"):
    return track(prefix, subject, steps(start, stop), lambda t: x0 + speed * (t - start), key)


# Rules 1 to 4.

@pytest.mark.parametrize("barrier", ["sighting", "episode", "incoming", "job"])
def test_repair_recording_barriers_survive_repair_and_replay(tmp_path, barrier):
    store = EventStore(tmp_path)
    event = add(store, [obs(5.8, "recorded:R", 10)])
    gap = {"start_epoch": BASE + 5.85, "end_epoch": BASE + 5.95, "reason": "recording_unavailable"}
    if barrier == "episode":
        with store._connect() as conn:
            conn.execute("update scene_episodes set coverage_json=json_set(coverage_json,'$.gaps',json(?))",
                         (json.dumps([gap]),))
    if barrier == "job":
        store.enqueue_scene_tracking(event["id"], BASE, BASE + 45, deferred=True)
        with store._connect() as conn:
            conn.execute("update scene_analysis_jobs set coverage_gaps_json=?", (json.dumps([gap]),))
    stamp = {"association_after_epoch": gap["end_epoch"]} if barrier == "sighting" else {}
    samples = run(event, 1, (6, 6.5, 7), lambda t: 10, **stamp)
    finish(store, event, samples, coverage_gaps=[gap] if barrier == "incoming" else [])
    before = query(store, "select id,object_id from scene_observations order by id")
    assert len({subject for _, subject in before}) == 2
    [result] = repair_all(store)
    assert result["result"] == "done" and result["moved"] == 0
    finish(store, event, samples)
    assert query(store, "select id,object_id from scene_observations order by id") == before
    if barrier in ("episode", "incoming"):
        assert json.loads(query(store, "select coverage_json from scene_episodes")[0][0])["gaps"] == [gap]


@pytest.mark.parametrize("cut", [6.0, 6.5])
def test_repair_recording_sample_at_or_before_its_own_barrier_is_not_a_witness(cut):
    samples = track("t", "B", [6, 6.5, 7], lambda t: 10, RUN + "1", association_after_epoch=BASE + cut)
    assert not repair_plan(data([sight("x", "A", 5.8, "1:recorded:R", 10), *samples])).moves


def test_repair_recording_track_does_not_interpolate_between_events():
    samples = track("t", "B", [5, 6], lambda t: 10, RUN + "1")
    source = data([sight("x", "A", 5.5, "1:recorded:R", 10), *samples],
                  events={"x": 1, "t0": 1, "t1": 2}, finished=(1, 2))
    assert not repair_plan(source).moves


def test_repair_recording_barrier_blocks_indirect_moves():
    samples = track("t", "B", [6, 6.5, 7], lambda t: 10, RUN + "1", association_after_epoch=BASE + 5.95)
    placed = sight("main", "A", 6.1, "1:recorded:R", 10)
    for earlier in (sight("refinement", "A", 5.4, "1:recorded:R", 10),
                    sight("live", "A", 5.4, "", 10, source="live_fast_path")):
        assert moves(repair_plan(data([earlier, placed, *samples]))) == {"main": "B"}
    detached = [sight("prior", "A", 5.4, "1:recorded:R", 70), sight("away", "B", 6.1, "1:recorded:R", 70)]
    assert moves(repair_plan(data([*detached, *samples]))) == {"away": "new:away"}


@pytest.mark.parametrize("subject,x", [("A", 10), ("B", 70)])
def test_repair_recording_gap_blocks_interpolation_and_detachment(subject, x):
    samples = [sight("t1", "B", 5.5, RUN + "1", 10, source="tracking"),
               sight("t2", "B", 6, RUN + "1", 10, source="tracking", association_after_epoch=BASE + 5.95)]
    assert not repair_plan(data([sight("x", subject, 5.95, "1:recorded:R", x), *samples])).moves


def test_rule_one_places_a_sighting_on_one_subjects_track():
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker()]))
    assert moves(plan) == {"x": "B"}
    assert plan.counts["place"] == 1


@pytest.mark.parametrize("gap, placed", [(1.0, True), (1.02, False)])
def test_rule_one_reach_between_samples(gap, placed):
    samples = [sight("t0", "B", 0, RUN + "1", 10, source="tracking"),
               sight("t1", "B", 2 * gap, RUN + "1", 10, source="tracking")]
    plan = repair_plan(data([sight("x", "A", gap, "1:recorded:R", 10), *samples]))
    assert ("x" in moves(plan)) is placed


@pytest.mark.parametrize("offset, placed", [(0.3, True), (0.32, False)])
def test_rule_one_beyond_a_tracks_end(offset, placed):
    plan = repair_plan(data([sight("x", "A", 3.0 + offset, "1:recorded:R", 10), *walker()]))
    assert ("x" in moves(plan)) is placed


@pytest.mark.parametrize("shift, placed", [(4, True), (4.5, False)])
def test_rule_one_place_test_overlap(shift, placed):
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10 + shift), *walker()]))
    assert ("x" in moves(plan)) is placed


def test_rule_one_needs_the_tracks_label():
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10, label="dog"), *walker()]))
    assert plan.moves == ()


def test_unfinished_tracks_place_nothing():
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker()], finished=()))
    assert plan.moves == ()


@pytest.mark.parametrize("gap, follows", [(1.0, True), (1.05, False)])
def test_rule_two_follows_its_runs_placed_sighting(gap, follows):
    # x1 is on the track; x2 is past its end, alone, within one run of x1 or not.
    sightings = [sight("x1", "A", 2.9, "1:recorded:R", 10), sight("x2", "A", 2.9 + gap, "1:recorded:R", 10),
                 *walker()]
    plan = repair_plan(data(sightings))
    assert moves(plan).get("x2") == ("B" if follows else None)
    assert plan.counts["follow"] == int(follows)
    assert plan.unplaced == int(not follows)


def test_rule_two_does_not_follow_into_a_subject_whose_track_it_is_off():
    # x2 lies past track 1's end on the other side of the frame, between two
    # samples of the subject's second track there and away from it.
    sightings = [sight("x1", "A", 2.9, "1:recorded:R", 10), sight("x2", "A", 3.5, "1:recorded:R", 10),
                 *walker(), *walker(key=RUN + "2", x0=70, start=3.25, stop=4.0, prefix="u")]
    assert "x2" not in moves(repair_plan(data(sightings)))


def test_rule_three_detaches_a_sighting_off_its_own_subjects_track():
    # In a tracked frame, far from the track's box.
    plan = repair_plan(data([sight("x", "B", 1.0, "1:recorded:R", 70), *walker()]))
    assert moves(plan) == {"x": "new:x"}
    assert plan.new_subjects == (("new:x", "person"),)
    assert plan.counts["detach"] == 1


def test_rule_three_between_samples_needs_the_off_track_overlap():
    # Overlap with the interpolated box 0.33 stays; 0.25 is off.
    near = repair_plan(data([sight("x", "B", 1.1, "1:recorded:R", 20), *walker()]))
    far = repair_plan(data([sight("x", "B", 1.1, "1:recorded:R", 22), *walker()]))
    assert near.moves == () and moves(far) == {"x": "new:x"}


def test_rule_four_stays():
    plan = repair_plan(data([sight("x", "A", 10.0, "1:recorded:R", 10), *walker()]))
    assert plan.moves == () and plan.unplaced == 1


def test_a_sighting_on_tracks_of_two_subjects_stays():
    sightings = [sight("x", "A", 1.1, "1:recorded:R", 10), *walker(),
                 *walker(subject="C", key="1:tracking:9:run:1", prefix="u")]
    assert repair_plan(data(sightings)).moves == ()


def test_locked_subjects_are_neither_source_nor_target():
    sightings = [sight("x", "A", 1.1, "1:recorded:R", 10), *walker()]
    assert repair_plan(data(sightings, locked={"A"})).moves == ()
    assert repair_plan(data(sightings, locked={"B"})).moves == ()


def test_tracked_and_live_sightings_are_never_judged():
    sightings = [sight("live", "A", 1.1, "", 10, source="live_fast_path"),
                 sight("other", "A", 1.0, RUN + "5", 10, source="tracking"), *walker()]
    assert repair_plan(data(sightings)).moves == ()


# Rivals and neighbours.

def test_a_detection_of_the_tracks_own_run_with_another_key_is_a_rival():
    rival = [sight(f"r{t}", "C", t, RUN + "2", 16, source="tracking") for t in (1.0, 1.25)]
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker(), *rival]))
    assert plan.moves == ()


def test_a_detection_of_another_tracking_run_is_not_a_rival():
    # A second run sees the same object again: its track is in the same subject.
    other = [sight(f"r{t}", "B", t, "1:tracking:2:run:1", 12, source="tracking") for t in (1.0, 1.25)]
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker(), *other]))
    assert moves(plan) == {"x": "B"}


def test_the_events_own_keyless_box_of_the_tracked_object_is_not_a_rival():
    own = [sight("own", "C", 1.0, "", 10)]
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker(), *own]))
    assert moves(plan) == {"x": "B"}


def test_a_keyless_detection_beside_the_track_is_a_rival():
    beside = [sight("other", "C", 1.0, "", 16)]
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker(), *beside]))
    assert plan.moves == ()


def test_a_neighbour_of_the_sightings_own_pass_blocks():
    neighbour = sight("n", "C", 1.1, "1:recorded:S", 14)
    plan = repair_plan(data([sight("x", "A", 1.1, "1:recorded:R", 10), *walker(), neighbour]))
    assert "x" not in moves(plan)


# Detach target.

def detached(*extra, x_subject="B"):
    return [sight("x", x_subject, 1.0, "1:recorded:R", 70), *walker(), *extra]


def test_the_only_fitting_subject_is_reused():
    plan = repair_plan(data(detached(sight("u", "U", 5.0, "1:recorded:R", 70))))
    assert moves(plan) == {"x": "U"} and plan.new_subjects == ()


def test_a_live_only_subject_or_one_of_an_unrelated_label_is_not_a_target():
    live = sight("u", "U", 1.0, "1:recorded:R", 70, source="live_fast_path")
    dog = sight("v", "V", 5.0, "1:recorded:R", 70, label="dog")
    assert moves(repair_plan(data(detached(live, dog)))) == {"x": "new:x"}


def test_two_candidates_give_a_new_subject():
    plan = repair_plan(data(detached(sight("u", "U", 5.0, "1:recorded:R", 70),
                                     sight("v", "V", 6.0, "1:recorded:R", 70))))
    assert moves(plan) == {"x": "new:x"}


def test_a_candidate_holding_another_key_or_a_track_is_not_a_target():
    plan = repair_plan(data(detached(sight("u", "U", 5.0, "1:recorded:R", 70), sight("u2", "U", 6.0, "1:recorded:S", 70),
                                     sight("v", "V", 5.0, "1:recorded:R", 70),
                                     *track("w", "V", [7.0, 7.25], lambda t: 70, RUN + "3"))))
    assert moves(plan) == {"x": "new:x"}


def test_a_candidate_the_sighting_cannot_join_is_not_a_target():
    plan = repair_plan(data(detached(sight("u", "U", 1.0, "1:recorded:R", 40))))
    assert moves(plan) == {"x": "new:x"}


def test_a_keyless_sighting_gets_its_own():
    plan = repair_plan(data([sight("x", "B", 1.0, "", 70), sight("y", "B", 2.0, "", 70), *walker()]))
    assert moves(plan) == {"x": "new:x", "y": "new:y"}


def test_detached_sightings_of_one_key_from_one_subject_share_one_new_subject():
    plan = repair_plan(data([sight("x", "B", 1.0, "1:recorded:R", 70), sight("y", "B", 2.0, "1:recorded:R", 72),
                             *walker()]))
    assert moves(plan) == {"x": "new:x", "y": "new:x"}
    assert plan.new_subjects == (("new:x", "person"),)


# The same-instant check, to a fixed point.

def test_dropping_one_move_drops_the_move_it_now_meets():
    # x is placed on B's track but meets b, a sighting of B on no named clock
    # that stays there. x then stays in A, where y, placed on A's track, would
    # meet it: neither moves.
    sightings = [sight("x", "A", 1.1, "1:recorded:R", 10), sight("b", "B", 1.1, "", 45, source=None),
                 sight("y", "C", 1.1, "1:recorded:S", 70),
                 *walker(), *walker(subject="A", key=RUN + "2", x0=70, prefix="u")]
    plan = repair_plan(data(sightings))
    assert plan.moves == ()
    assert plan.counts["dropped_same_instant"] == 2


def test_a_follower_meeting_the_target_drops_all_of_its_sources_followers():
    sightings = [sight("x", "A", 1.6, "1:recorded:R", 10),
                 sight("l1", "A", 1.1, "", 80, source="live_fast_path"),
                 sight("l2", "A", 5.0, "", 10, source="live_fast_path"),
                 sight("bl", "B", 1.1, "", 10, source="live_fast_path"), *walker()]
    plan = repair_plan(data(sightings))
    assert moves(plan) == {"x": "B"}


def test_a_detach_group_meeting_itself_splits_off_the_later_sighting():
    # x and y are one key's boxes of two objects in one frame: together in
    # one new subject they would meet, so y gets a subject of its own.
    sightings = [sight("x", "B", 1.0, "1:recorded:R", 60), sight("y", "B", 1.0, "1:recorded:R", 80),
                 sight("z", "B", 2.0, "1:recorded:R", 70), *walker()]
    input_ = data(sightings)
    plan = repair_plan(input_)
    assert moves(plan) == {"x": "new:x", "y": "new:y", "z": "new:x"}
    assert repair_plan(applied(input_, plan)).moves == ()


def test_two_detached_sightings_at_one_instant_do_not_share_an_existing_subject():
    # x and y, of one key at one instant, are off their own subjects' tracks
    # and both fit U (no track, only this key): x goes there, y to its own.
    sightings = [sight("x", "B", 1.0, "1:recorded:R", 60), sight("y", "C", 1.0, "1:recorded:R", 80),
                 sight("u", "U", 2.0, "1:recorded:R", 70),
                 *walker(), *walker(subject="C", key=RUN + "2", x0=40, speed=0, prefix="c-")]
    input_ = data(sightings)
    plan = repair_plan(input_)
    assert moves(plan) == {"x": "U", "y": "new:y"}
    assert repair_plan(applied(input_, plan)).moves == ()


# Question 8: live and unnamed sightings follow their subject's main ones.

def test_live_sightings_follow_when_every_main_sighting_goes_to_one_target():
    sightings = [sight("x", "A", 1.1, "1:recorded:R", 10), sight("x2", "A", 1.6, "1:recorded:R", 10),
                 sight("trusted", "A", 2.0, "", 40, source="live_fast_path"),
                 sight("untrusted", "A", 2.1, "", 90, source="live_fast_path", frame_geometry_trusted=False),
                 sight("unnamed", "A", 2.2, "", 40, source=None), *walker()]
    plan = repair_plan(data(sightings))
    assert moves(plan) == {"x": "B", "x2": "B", "trusted": "B", "untrusted": "B", "unnamed": "B"}
    assert plan.counts["live_follow"] == 3


def test_a_follower_of_another_kind_of_object_stays():
    # Path 8 never sent a live sighting of another kind of object along with
    # a track. Vehicle labels are loose, as everywhere in the gate: kin go along.
    people = [sight("x", "A", 1.1, "1:recorded:R", 10), sight("x2", "A", 1.6, "1:recorded:R", 10),
              sight("dog", "A", 2.0, "", 10, source="live_fast_path", label="dog"),
              sight("person", "A", 2.1, "", 10, source="live_fast_path"), *walker()]
    assert moves(repair_plan(data(people))) == {"x": "B", "x2": "B", "person": "B"}
    cars = [sight("x", "A", 1.1, "1:recorded:R", 10, label="car"), sight("x2", "A", 1.6, "1:recorded:R", 10, label="car"),
            sight("truck", "A", 2.0, "", 10, source="live_fast_path", label="truck"),
            sight("person", "A", 2.1, "", 10, source="live_fast_path"),
            *track("t", "B", steps(0.0, 3.0), lambda t: 10, RUN + "1", label="car")]
    assert moves(repair_plan(data(cars))) == {"x": "B", "x2": "B", "truck": "B"}


def test_an_unrelated_track_cannot_supply_a_followers_label():
    sightings = [sight("x", "A", 1.1, "1:recorded:R", 10),
                 sight("main-dog", "A", 1.2, "1:recorded:R", 10, label="dog"),
                 *walker()]
    assert moves(repair_plan(data(sightings))) == {"x": "B"}
    sightings[1] = sight("live-dog", "A", 2.0, "", 10, source="live_fast_path", label="dog")
    older = track("old", "B", [-21, -20], lambda t: 10, "2:tracking:2:run:1", label="dog")
    events = {s.id: 1 for s in sightings}
    events.update({s.id: 2 for s in older})
    assert moves(repair_plan(data(sightings + older, events=events, finished=(1, 2)))) == {"x": "B"}


def test_live_sightings_stay_when_main_sightings_split_or_one_stays():
    stays = [sight("x", "A", 1.1, "1:recorded:R", 10), sight("x2", "A", 9.0, "1:recorded:S", 10),
             sight("l", "A", 2.0, "", 40, source="live_fast_path"), *walker()]
    assert moves(repair_plan(data(stays))) == {"x": "B"}
    split = [sight("x", "A", 1.1, "1:recorded:R", 10), sight("x2", "A", 1.6, "1:recorded:S", 70),
             sight("l", "A", 2.0, "", 40, source="live_fast_path"), *walker(),
             *walker(subject="C", key=RUN + "2", x0=70, prefix="u")]
    assert moves(repair_plan(data(split))) == {"x": "B", "x2": "C"}


# Freezing, order and idempotence.

def two_events():
    sightings = [sight("x", "A", 1.1, "2:recorded:R", 10), sight("y", "A", 1.6, "3:recorded:S", 10),
                 sight("l", "A", 2.0, "", 40, source="live_fast_path"), *walker()]
    events = {s.id: 1 for s in sightings}
    events.update(x=2, y=3, l=3)
    return data(sightings, events=events, finished=(1,))


def test_freezing_drops_exactly_the_events_moves_and_recomputes_followers():
    input_ = two_events()
    proposals = repair_proposals(input_)
    assert moves(finalize_plan(input_, proposals)) == {"x": "B", "y": "B", "l": "B"}
    assert moves(finalize_plan(input_, proposals, frozenset({2}))) == {"y": "B"}
    assert moves(finalize_plan(input_, proposals, frozenset({3}))) == {"x": "B"}


def scene(seed):
    rng = random.Random(seed)
    sightings = []
    for index, (subject, x0, speed) in enumerate((("B", 10, 2), ("C", 60, -2), ("D", 40, 0))):
        sightings += walker(subject=subject, key=RUN + str(index), x0=x0, speed=speed, prefix=f"t{index}-")
    subjects = ["A", "E", "F", "B", "C"]
    for number in range(rng.randint(4, 14)):
        second = round(rng.uniform(-0.5, 3.5), 2)
        x = rng.choice([10, 60, 40, 80]) + rng.choice([0, 1, 3, 30]) + (2 * second if rng.random() < .5 else 0)
        key = rng.choice(["2:recorded:R", "3:recorded:S", "4:recorded:T", ""])
        sightings.append(sight(f"x{number}", rng.choice(subjects), second, key, round(x, 1)))
    for number in range(rng.randint(0, 4)):
        sightings.append(sight(f"l{number}", rng.choice(subjects), round(rng.uniform(0, 3), 2), "",
                               rng.choice([10, 40, 60]), source="live_fast_path"))
    events = {s.id: 1 for s in sightings}
    events.update({s.id: int(s.key.split(":")[0]) if s.key else rng.choice([2, 3, 4])
                   for s in sightings if not s.id.startswith("t")})
    locked = {"F"} if rng.random() < .3 else set()
    return data(sightings, events=events, locked=locked, finished=(1,))


@pytest.mark.parametrize("seed", range(40))
def test_shuffled_input_gives_the_same_plan_and_a_second_run_plans_nothing(seed):
    input_ = scene(seed)
    plan = repair_plan(input_)
    shuffled = list(input_.sightings)
    random.Random(seed).shuffle(shuffled)
    assert repair_plan(data(shuffled, events=dict(input_.events), locked=input_.locked,
                            finished=input_.finished)) == plan
    assert repair_plan(applied(input_, plan)).moves == ()


def test_a_second_run_plans_nothing_with_rivals_present():
    rival = [sight("r", "C", 0.5, RUN + "2", 22, source="tracking"), sight("r2", "C", 0.75, RUN + "2", 22,
                                                                          source="tracking")]
    input_ = data([sight("x", "A", 1.1, "1:recorded:R", 10), sight("y", "B", 1.0, "1:recorded:S", 70),
                   *walker(), *rival])
    plan = repair_plan(input_)
    assert plan.moves
    assert repair_plan(applied(input_, plan)).moves == ()


@pytest.mark.parametrize("seed", range(60))
def test_freezing_more_events_only_removes_moves(seed):
    input_ = scene(seed)
    proposals = repair_proposals(input_)
    events = sorted(set(input_.events.values()))
    rng = random.Random(seed)
    frozen = frozenset()
    previous = moves(finalize_plan(input_, proposals, frozen))
    for event in rng.sample(events, len(events)):
        frozen |= {event}
        current = moves(finalize_plan(input_, proposals, frozen))
        assert current.items() <= previous.items()
        previous = current


def review_scene(seed):
    """The code review's random scene (tracks in lanes, keyed and keyless sightings, live ones, a lock)."""
    rng = random.Random(seed)
    sightings = []
    lanes = rng.sample([(10, 2), (60, -2), (40, 0), (25, 1), (75, 0)], rng.randint(2, 4))
    names = ["B", "C", "D", "G"]
    for i, (x0, speed) in enumerate(lanes):
        # Sometimes two tracks in one subject.
        subject = names[i] if rng.random() > .2 else names[0]
        sightings += walker(subject=subject, key=RUN + str(i), x0=x0, speed=speed, prefix=f"t{i}-",
                            start=rng.choice([0, 0.5]), stop=rng.choice([2.5, 3.0]))
    subjects = ["A", "E", "F", "B", "C", "D"]
    for n in range(rng.randint(4, 24)):
        second = rng.choice([round(rng.uniform(-0.5, 3.5), 2), round(rng.randint(0, 12) * 0.25, 2)])
        x = rng.choice([10, 60, 40, 25, 75, 80]) + rng.choice([0, 0, 1, 3, 12, 30]) + (2 * second if rng.random() < .5 else 0)
        key = rng.choice(["2:recorded:R", "3:recorded:S", "4:recorded:T", "2:recorded:U", ""])
        sightings.append(sight(f"x{n}", rng.choice(subjects), second, key, round(x, 1),
                               label=rng.choice(["person"] * 6 + ["car"])))
    for n in range(rng.randint(0, 6)):
        sightings.append(sight(f"l{n}", rng.choice(subjects), round(rng.uniform(0, 3), 2), "", rng.choice([10, 40, 60]),
                               source=rng.choice(["live_fast_path", "live_discovery"])))
    events = {s.id: 1 for s in sightings}
    events.update({s.id: int(s.key.split(":")[0]) if s.key else rng.choice([2, 3, 4])
                   for s in sightings if not s.id.startswith("t")})
    locked = {rng.choice(subjects)} if rng.random() < .3 else set()
    return data(sightings, events=events, locked=locked, finished=(1,))


# Seeds the review's probe found (288, 1773: a detach group with two sightings
# of one key at one instant; the rest: two such sightings fitting one existing
# subject). Each needed a second run before same-instant partners got targets
# of their own.
@pytest.mark.parametrize("seed", [288, 1773, 318, 4340, 5125, 5863, 7846])
def test_same_instant_detached_sightings_reach_the_fixed_point_in_one_run(seed):
    input_ = review_scene(seed)
    plan = repair_plan(input_)
    assert plan.moves
    assert repair_plan(applied(input_, plan)).moves == ()


def test_repair_recording_gaps_preserve_fixed_point():
    for seed in (288, 1773):
        source = replace(review_scene(seed), gap_ends=(BASE + .65, BASE + 2.25))
        assert not repair_plan(applied(source, repair_plan(source))).moves


def test_path_eight_and_the_repair_share_their_geometry():
    assert gate.PLACE_OVERLAP == scenes.SUBJECT_MATCH_OVERLAP
    assert gate.PLACE_AREA_RATIO == scenes.EXPLAINED_AREA_RATIO
    assert gate.PLACE_CENTRE_SHORT_SIDE == scenes.EXPLAINED_CENTRE_SHORT_SIDE
    assert gate.RIVAL_OVERLAP == scenes.EXPLAINED_RIVAL_OVERLAP
    assert gate.TRACK_END_SECONDS == scenes.EXPLAINED_END_SECONDS


# The notification rule.

def old_allow(decision, rules, fallback):
    """manager._scene_alert_enabled's subject loop before the policy module."""
    subjects = [subject for subject in decision.get("objects", []) if not subject.get("retrospective")]
    subjects.extend(decision.get("live_superseded_objects") or [])
    for subject in subjects:
        zones = subject.get("zones") or []
        if subject.get("eligible") and (not zones or any(rules.get(zone, True) for zone in zones)):
            return True
    if subjects:
        return False
    return fallback


def subject_lists(size):
    options = [{"eligible": eligible, "zones": list(zones)} for eligible in (True, False)
               for zones in ((), ("a",), ("b",), ("a", "b"), ("c",))]
    for count in range(size + 1):
        yield from itertools.product(options, repeat=count)


def allows(subjects, off, fallback):
    return subjects_allow(list(subjects), zone_enabled=lambda zone: zone not in off, fallback=fallback)


def test_may_raise_matches_every_zone_setting_and_fallback():
    settings = [(set(off), fallback) for count in range(4) for off in itertools.combinations("abc", count)
                for fallback in (True, False)]
    lists = list(subject_lists(2))
    for before in lists:
        for after in lists:
            brute = any(not allows(before, off, fallback) and allows(after, off, fallback)
                        for off, fallback in settings)
            assert may_raise(list(before), list(after)) is brute, (before, after)


def test_visible_decision_and_subjects_allow_match_the_old_inline_code():
    decision = {"event_id": 1, "eligible": True, "objects": [
        {"eligible": True, "zones": ["a"], "observation_id": "o1"},
        {"eligible": True, "zones": [], "observation_id": "o2", "retrospective": True},
        {"eligible": False, "zones": [], "observation_id": "o3"}],
        "live_superseded_objects": [{"eligible": True, "zones": ["b"], "observation_id": "o4"}]}
    for visible in ({"o1", "o2", "o3", "o4"}, {"o3"}, {"o2", "o4"}, set()):
        old = {**decision, "objects": [o for o in decision["objects"] if o["observation_id"] in visible],
               "live_superseded_objects": [o for o in decision["live_superseded_objects"]
                                           if o["observation_id"] in visible]}
        new = visible_decision(decision, visible)
        assert new == old
        for rules in ({}, {"a": False}, {"a": False, "b": False}):
            for fallback in (True, False):
                assert subjects_allow(notifying_subjects(new), zone_enabled=lambda z: rules.get(z, True),
                                      fallback=fallback) is old_allow(old, rules, fallback)
    assert "live_superseded_objects" not in visible_decision({"objects": []}, set())


# Store fixtures.

def obs(second, key, x, *, source="recorded_main", label="person", **extra):
    item = {"label": label, "confidence": .9, "captured_at_epoch": BASE + second, "scene_track_key": key,
            "frame_source": source, "frame_timestamp_exact": True, "recording_path": "recordings/gate.mp4",
            "detection_frame_width": 100, "detection_frame_height": 100, "box": box(x), **extra}
    if key is None:
        del item["scene_track_key"]
    return item


def hidden(**extra):
    """Below the display threshold: stored, but not on the page."""
    return {"confidence_threshold": .95, **extra}


def explicit(eligible, zones=()):
    return {"alert_eligible": eligible, "alert_reasons": [], "zones": list(zones)}


def add(store, observations, *, camera="gate", created=BASE, top=()):
    objects = [*top, {"status": "scene_observations", "observations": observations}]
    return store.add_event(camera, "motion", created_at=datetime.fromtimestamp(created, timezone.utc).isoformat(),
                           objects_json=json.dumps(objects))


def run(event, number, seconds, x_at, *, label="person", run_id=None, **extra):
    run_id = event["id"] if run_id is None else run_id
    return [obs(second, f"tracking:{run_id}:run:{number}", x_at(second), source="tracking", label=label, **extra)
            for second in seconds]


def finish(store, event, items, *, state="complete", **tracking):
    return store.update_object_tracking(event["id"], {"state": state, "scene_observations": items, **tracking})


def query(store, sql, parameters=()):
    with store._connect() as conn:
        return [tuple(row) for row in conn.execute(sql, parameters)]


def repair_all(store, *, now=None):
    now = time.time() + 600 if now is None else now
    results = []
    while (result := store.repair_pending_scene_subjects(now=now)) is not None:
        results.append(result)
        assert len(results) < 20
    return results


def subject_at(store, second, x, camera="gate"):
    rows = query(store, "select object_id from scene_observations where camera_id=? and abs(captured_epoch-?)<1e-6 "
                        "and json_extract(payload_json,'$.box.x1')=? and track_key not like '%:tracking:%'",
                 (camera, BASE + second, x))
    assert len(rows) == 1, rows
    return rows[0][0]


def observation_at(store, second, x, camera="gate"):
    rows = query(store, "select id from scene_observations where camera_id=? and abs(captured_epoch-?)<1e-6 "
                        "and json_extract(payload_json,'$.box.x1')=? and track_key not like '%:tracking:%'",
                 (camera, BASE + second, x))
    assert len(rows) == 1, rows
    return rows[0][0]


def track_subject(store, event, number, run_id=None):
    run_id = event["id"] if run_id is None else run_id
    rows = query(store, "select distinct object_id from scene_observations where track_key=?",
                 (f"{event['id']}:tracking:{run_id}:run:{number}",))
    assert len(rows) == 1, rows
    return rows[0][0]


def job(store):
    rows = query(store, "select state,attempts,result,armed_at,next_attempt_at,last_attempt_at "
                        "from scene_subject_repair_jobs")
    return [dict(zip(("state", "attempts", "result", "armed_at", "next_attempt_at", "last_attempt_at"), row))
            for row in rows]


def counts(store):
    return {name: value for name, value in store.scene_association_counts().items()
            if name.startswith("repair_") or name == "alert_dirty_events"}


def audit(store, event):
    return store.scene_subject_audit(store.scene_incident(event_id=event["id"])["id"])


def stored_decision(store, event_id):
    return query(store, "select payload_json from scene_alert_decisions where event_id=?", (event_id,))[0][0]


def full_rebuild(store, event_id):
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        conn.execute("delete from scene_alert_state where event_id=?", (event_id,))
        store._scene_refresh_alerts(conn, event_id)
        payload = conn.execute("select payload_json from scene_alert_decisions where event_id=?",
                               (event_id,)).fetchone()[0]
        conn.rollback()
    return payload


def jump(tmp_path, *, r=None, x1=None, x2=None, track2=None, extra=(), top=()):
    """T09 S2: refinement key R sees person A, then jumps to person B; both are tracked.

    Before the repair R's subject holds A's track and both people's
    refinement sightings; B's track is a subject of its own.
    """
    store = EventStore(tmp_path)
    event = add(store, [obs(0, "recorded:R", 10, **(r or {})), obs(0.5, "recorded:R", 11),
                        obs(1.0, "recorded:R", 60, **(x1 or {})), obs(1.5, "recorded:R", 61, **(x2 or {})),
                        *extra], top=top)
    seconds = steps(0.1, 3.1)
    items = run(event, 1, seconds, lambda t: 10) + run(event, 2, seconds, lambda t: 60)
    items += track2 or []
    finish(store, event, items)
    assert subject_at(store, 1.0, 60) == subject_at(store, 0, 10) == track_subject(store, event, 1)
    return store, event


# The regression cases.

def test_a_keys_jump_to_another_person_is_repaired(tmp_path):
    store, event = jump(tmp_path)
    a, b = track_subject(store, event, 1), track_subject(store, event, 2)
    assert len(audit(store, event)["same_instant"]) + len(audit(store, event)["off_track"]) > 0
    revision = store.scene_incident(event_id=event["id"])["revision"]
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    [result] = repair_all(store)
    assert result["moved"] == 2 and result["applications"] == 1
    assert [subject_at(store, t, x) for t, x in ((0, 10), (0.5, 11), (1.0, 60), (1.5, 61))] == [a, a, b, b]
    found = audit(store, event)
    assert found["same_instant"] == [] and found["off_track"] == []
    # Alert decisions are current, no event is left queued, and nothing notifies.
    assert stored_decision(store, event["id"]) == full_rebuild(store, event["id"])
    assert query(store, "select count(*) from scene_alert_dirty_events")[0][0] == 0
    assert query(store, "select count(*) from scene_notification_outbox")[0][0] == 0
    assert store.scene_incident(event_id=event["id"])["revision"] == revision + 1
    [row] = job(store)
    assert row["state"] == "done" and row["result"].startswith("moved=2 new=0")
    assert counts(store)["repair_applied"] == 1 and counts(store)["repair_moved_sightings"] == 2
    # A second run plans nothing.
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set state='queued',next_attempt_at=0")
    [again] = repair_all(store)
    assert again["moved"] == 0 and store.scene_incident(event_id=event["id"])["revision"] == revision + 1


def test_one_refinement_key_spanning_two_cars_ends_on_each_cars_subject_and_replay_keeps_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [obs(t, "recorded:R", 10 + 4 * t, label="car") for t in (0.2, 0.7, 1.2)]
                + [obs(t, "recorded:R", 60 + 4 * (t - 4), label="car") for t in (4.2, 4.7)])
    finish(store, event, run(event, 1, steps(0, 2), lambda t: 10 + 4 * t, label="car")
           + run(event, 2, steps(3.5, 5.5), lambda t: 60 + 4 * (t - 4), label="car"))
    car_a, car_b = track_subject(store, event, 1), track_subject(store, event, 2)
    assert subject_at(store, 4.2, 60.8) == car_a
    repair_all(store)
    assert subject_at(store, 1.2, 14.8) == car_a and subject_at(store, 4.2, 60.8) == car_b
    objects = query(store, "select objects_json from events where id=?", (event["id"],))[0][0]
    assert store.update_objects(event["id"], objects) is not None
    assert subject_at(store, 1.2, 14.8) == car_a and subject_at(store, 4.2, 60.8) == subject_at(store, 4.7, 62.8) == car_b
    assert query(store, "select count(*) from scene_demoted_track_keys")[0][0] == 1


def test_two_refinement_keys_that_swap_boxes_are_both_repaired(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [obs(t, "recorded:P", 10) for t in (0.1, 0.6)] + [obs(t, "recorded:P", 60) for t in (1.1, 1.6)]
                + [obs(t, "recorded:Q", 60) for t in (0.1, 0.6)] + [obs(t, "recorded:Q", 10) for t in (1.1, 1.6)])
    seconds = steps(0, 3)
    finish(store, event, run(event, 1, seconds, lambda t: 10) + run(event, 2, seconds, lambda t: 60))
    left, right = track_subject(store, event, 1), track_subject(store, event, 2)
    assert left != right
    repair_all(store)
    assert {subject_at(store, t, 10) for t in (0.1, 0.6, 1.1, 1.6)} == {left}
    assert {subject_at(store, t, 60) for t in (0.1, 0.6, 1.1, 1.6)} == {right}


@pytest.mark.parametrize("correction", ["association_locked=1", "label_override='dog'"])
def test_locked_and_relabelled_subjects_are_untouched(tmp_path, correction):
    store, event = jump(tmp_path)
    a = track_subject(store, event, 1)
    with store._connect() as conn:
        conn.execute(f"update scene_objects set {correction} where id=?", (a,))
    before = query(store, "select id,object_id from scene_observations order by id")
    [result] = repair_all(store)
    assert result["moved"] == 0
    assert query(store, "select id,object_id from scene_observations order by id") == before


def test_a_subject_spanning_two_episodes_is_judged_only_in_this_one(tmp_path):
    store, event = jump(tmp_path)
    a = track_subject(store, event, 1)
    other = add(store, [obs(1.0, "recorded:Y", 60)], camera="yard")
    with store._connect() as conn:
        incident = conn.execute("select incident_id from scene_episodes where camera_id='gate'").fetchone()[0]
        conn.execute("update scene_episodes set incident_id=? where camera_id='yard'", (incident,))
        conn.execute("update scene_observations set object_id=? where camera_id='yard'", (a,))
    repair_all(store)
    assert subject_at(store, 1.0, 60, camera="yard") == a
    assert subject_at(store, 1.0, 60) == track_subject(store, event, 2)
    assert other


# Path 8 and the repair together (I8).

def stable(store):
    return sorted(query(store, "select id,object_id from scene_observations"))


def replay(store, event):
    objects = query(store, "select objects_json from events where id=?", (event["id"],))[0][0]
    assert store.update_objects(event["id"], objects) is not None


@pytest.mark.parametrize("case", ["two_keys", "second_run", "interrupted"])
def test_path_eight_and_the_repair_reach_a_fixed_point_within_two_rounds(tmp_path, case):
    store = EventStore(tmp_path)
    event = add(store, [obs(0, "recorded:R", 10), obs(0.5, "recorded:R", 11), obs(1.0, "recorded:R", 60),
                        obs(1.5, "recorded:R", 61), obs(2.6, "recorded:S", 60), obs(2.9, "recorded:S", 60)])
    if case == "two_keys":
        # One person's track ends and a second key of the same run continues it.
        items = (run(event, 1, steps(0, 3), lambda t: 10) + run(event, 2, steps(0, 1.75), lambda t: 60)
                 + run(event, 3, steps(2, 3.5), lambda t: 60))
        finish(store, event, items)
    elif case == "second_run":
        finish(store, event, run(event, 1, steps(0, 3), lambda t: 10) + run(event, 2, steps(0, 3), lambda t: 60))
        finish(store, event, run(event, 1, steps(0, 3), lambda t: 10, run_id=99)
               + run(event, 2, steps(0, 3), lambda t: 60, run_id=99))
    else:
        finish(store, event, run(event, 1, steps(0, 3), lambda t: 10) + run(event, 2, steps(0, 3), lambda t: 60),
               state="interrupted")
    repair_all(store)
    first = stable(store)
    replay(store, event)
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set state='queued',next_attempt_at=0")
    repair_all(store)
    assert stable(store) == first
    replay(store, event)
    assert stable(store) == first
    found = audit(store, event)
    assert found["same_instant"] == [] and found["off_track"] == []


# Trigger and drain.

def refinement(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [obs(0, "recorded:R", 10), obs(0.5, "recorded:R", 11), obs(1.0, "recorded:R", 60),
                        obs(1.5, "recorded:R", 61)])
    return store, event


def tracks(event):
    seconds = steps(0.1, 3.1)
    return run(event, 1, seconds, lambda t: 10) + run(event, 2, seconds, lambda t: 60)


def scene_job(store, event, *, demand=False, end=45):
    store.enqueue_scene_tracking(event["id"], BASE, BASE + end)
    claimed = store.claim_scene_tracking("gate", "worker")
    if demand:
        with store._connect() as conn:
            conn.execute("update scene_analysis_jobs set admission='demand',requested_until=?,request_end_epoch=? "
                         "where episode_id=?", (time.time() + 60, BASE + end, claimed["episode_id"]))
    return {"episode_id": claimed["episode_id"], "lease_owner": "worker"}


def chunk(store, event, identity, *, consumed, items=None, end=45):
    window = BASE + (end if consumed else 10)
    finish(store, event, tracks(event) if items is None else items, scene_analysis_job=identity,
           window_end_epoch=window, scene_cursor_epoch=window)


def analysis_job(store):
    return dict(zip(("state", "admission"), query(store, "select state,admission from scene_analysis_jobs")[0]))


def test_eager_tracking_is_repaired_once_after_its_automatic_job_ends(tmp_path):
    store, event = refinement(tmp_path)
    identity = scene_job(store, event)
    chunk(store, event, identity, consumed=False)
    assert analysis_job(store)["state"] == "queued" and job(store)[0]["state"] == "queued"
    # A finished chunk is not repaired while the job has work queued.
    assert repair_all(store, now=time.time() + 1) == []
    assert store.claim_scene_tracking("gate", "worker") is not None
    chunk(store, event, identity, consumed=True, items=[])
    assert analysis_job(store)["state"] == "complete"
    [result] = repair_all(store, now=time.time() + 1)
    assert result["moved"] == 2 and counts(store)["repair_applied"] == 1
    assert repair_all(store, now=time.time() + 1) == []


def test_without_a_job_store_a_finished_event_arms_and_is_repaired(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    assert job(store)[0]["state"] == "queued"
    assert repair_all(store, now=time.time() + 1)[0]["moved"] == 2


def test_a_paused_demand_job_is_repaired_and_again_after_a_resumed_run(tmp_path):
    store, event = refinement(tmp_path)
    identity = scene_job(store, event, demand=True)
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set requested_until=?", (time.time() - 1,))
    chunk(store, event, identity, consumed=False)
    assert analysis_job(store)["state"] == "deferred"
    first = time.time() + 1
    assert repair_all(store, now=first)[0]["moved"] == 2
    # A viewer resumes it; its last chunk arms the row again.
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set state='queued',requested_until=?,retry_at=0", (time.time() + 60,))
    assert store.claim_scene_tracking("gate", "worker") is not None
    chunk(store, event, identity, consumed=True, items=[])
    assert job(store)[0]["state"] == "queued"
    assert repair_all(store, now=first + 5) == []
    [again] = repair_all(store, now=first + 11)
    assert again["result"] == "done" and counts(store)["repair_applied"] == 2


@pytest.mark.parametrize("state, admission, lease, requested, holds", [
    ("queued", "demand", 0, -1, False),        # lapsed demand work nobody runs
    ("running", "demand", -1, -1, False),      # its worker crashed after the view lapsed
    ("running", "automatic", -1, 0, True),     # a crashed automatic job: the claim reclaims it
    ("running", "automatic", 60, 0, True),     # a chunk running
    ("queued", "automatic", 0, 0, True),       # waiting for capacity or retry
    ("queued", "demand", 0, 60, True),         # requested and claimable
    ("deferred", "demand", 0, -1, False),
    ("complete", "automatic", 0, 0, False),
])
def test_only_a_pending_chunk_holds_the_repair_back(tmp_path, state, admission, lease, requested, holds):
    store, event = refinement(tmp_path)
    identity = scene_job(store, event)
    chunk(store, event, identity, consumed=True)
    now = time.time() + 1
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set state=?,admission=?,lease_expires=?,requested_until=?,"
                     "request_end_epoch=?,retry_at=?", (state, admission, now + lease if lease else 0,
                                                       now + requested if requested else 0, BASE + 45, now + 30))
    assert (repair_all(store, now=now) == []) is holds


def test_a_job_that_keeps_looking_pending_is_taken_after_twenty_minutes(tmp_path):
    store, event = refinement(tmp_path)
    identity = scene_job(store, event)
    chunk(store, event, identity, consumed=False)
    [row] = job(store)
    armed = row["armed_at"]
    # Re-arming a queued job keeps the start of its wait.
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        store._scene_arm_repair(conn, event["id"])
        store._scene_rearm_repair(conn, query(store, "select episode_id from scene_subject_repair_jobs")[0][0])
    assert job(store)[0]["armed_at"] == armed
    assert store.refresh_scene_repair_gauges(now=armed + 30)["repair_oldest_queued_seconds"] == 30
    assert counts(store)["repair_jobs_queued"] == 1
    assert repair_all(store, now=armed + 1199) == []
    [result] = repair_all(store, now=armed + 1201)
    assert result["moved"] == 2 and counts(store)["repair_wait_expired"] == 1


def test_a_repeated_finished_state_arms_only_with_new_sightings(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    repair_all(store)
    assert job(store)[0]["state"] == "done"
    # The same finished state with the same sightings: nothing new to repair.
    finish(store, event, tracks(event))
    finish(store, event, tracks(event), state="completed")
    assert job(store)[0]["state"] == "done"
    # A later chunk's finished state with sightings of its own arms again.
    finish(store, event, tracks(event) + run(event, 3, (2.0, 2.5), lambda t: 90))
    assert job(store)[0]["state"] == "queued"


def test_replays_and_failed_tracking_do_not_arm(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event), state="failed")
    assert job(store) == []
    replay(store, event)
    assert job(store) == []
    finish(store, event, tracks(event))
    repair_all(store)
    replay(store, event)
    store.record_scene_observations(event["id"], [obs(1.0, "recorded:R", 60)])
    assert job(store)[0]["state"] == "done"


def test_a_late_sighting_re_arms_no_sooner_than_ten_seconds_after_the_last_attempt(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    attempt = time.time() + 5
    repair_all(store, now=attempt)
    store.record_scene_observations(event["id"], [obs(2.0, None, 30)])
    [row] = job(store)
    assert row["state"] == "queued" and row["next_attempt_at"] == pytest.approx(attempt + 10)
    assert repair_all(store, now=attempt + 9) == []
    # A queued job keeps its backoff.
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set attempts=3,next_attempt_at=?", (attempt + 500,))
    store.record_scene_observations(event["id"], [obs(2.2, None, 30)])
    assert job(store)[0]["attempts"] == 3 and job(store)[0]["next_attempt_at"] == attempt + 500
    # A tracked sighting is not late evidence.
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set state='done',attempts=0,next_attempt_at=0")
    store.record_scene_observations(event["id"], run(event, 1, [3.35], lambda t: 10))
    assert job(store)[0]["state"] == "done"


def test_the_worker_takes_one_job_a_pass_and_refreshes_its_gauges(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set next_attempt_at=0")
    worker = SceneRepairWorker(store)
    assert counts(store)["repair_jobs_queued"] == 0
    assert worker.run_once() > 0
    assert counts(store)["repair_jobs_queued"] == 1  # read before the job ran
    assert worker.run_once() == 0 and counts(store)["repair_applied"] == 1
    worker.start()
    worker.stop()


def test_failed_worker_start_can_be_stopped_repeatedly(monkeypatch):
    import threading
    worker = SceneRepairWorker(Mock())
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("no threads")))
    with pytest.raises(RuntimeError, match="no threads"):
        worker.start()
    worker.stop()
    worker.stop()


def test_the_worker_logs_a_failure_and_keeps_running(caplog):
    events = Mock()
    events.repair_pending_scene_subjects.side_effect = RuntimeError("boom")
    worker = SceneRepairWorker(events, poll_seconds=.1)
    with pytest.raises(RuntimeError):
        worker.run_once()
    worker.start()
    time.sleep(.3)
    worker.stop()
    assert events.repair_pending_scene_subjects.call_count >= 2
    assert any("scene subject repair failed" in record.getMessage() for record in caplog.records)


# Off switch and size cap (owner, question 18).

def test_the_off_switch_keeps_jobs_queued_until_it_is_turned_back_on(tmp_path):
    store, event = refinement(tmp_path)
    settings = SimpleNamespace(scene_repair_enabled=False, scene_repair_max_sightings=5000)
    worker = SceneRepairWorker(store, settings=lambda: settings)
    finish(store, event, tracks(event))
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set next_attempt_at=0")
    assert worker.run_once() == 0
    assert job(store)[0]["state"] == "queued" and counts(store)["repair_applied"] == 0
    assert counts(store)["repair_enabled"] == 0
    # Arming goes on while it is off.
    store.record_scene_observations(event["id"], [obs(2.0, "recorded:S", 60)])
    assert job(store)[0]["state"] == "queued"
    settings.scene_repair_enabled = True
    assert worker.run_once() > 0
    assert job(store)[0]["state"] == "done" and counts(store)["repair_applied"] == 1
    assert counts(store)["repair_enabled"] == 1
    assert subject_at(store, 1.0, 60) == track_subject(store, event, 2)


def test_turning_the_repair_back_on_starts_the_wait_again(tmp_path):
    # A job armed while the repair was off must not count that time towards
    # the maximum wait and run while its analysis job still has a chunk queued.
    store, event = refinement(tmp_path)
    store.configure_scene_repair(enabled=False, max_sightings=5000)
    chunk(store, event, scene_job(store, event), consumed=False)
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set armed_at=armed_at-1300")
    stale = job(store)[0]["armed_at"]
    store.configure_scene_repair(enabled=True, max_sightings=5000)
    armed = job(store)[0]["armed_at"]
    assert armed > stale + 1200
    assert repair_all(store, now=armed + 1) == []
    # Only turning it on restarts the wait, not every poll that finds it on.
    store.configure_scene_repair(enabled=True, max_sightings=5000)
    assert job(store)[0]["armed_at"] == armed
    [result] = repair_all(store, now=armed + 1201)
    assert result["moved"] == 2 and counts(store)["repair_wait_expired"] == 1


def test_the_first_setting_after_a_restart_restarts_the_wait_and_a_failed_write_is_retried(tmp_path, monkeypatch):
    store, event = refinement(tmp_path)
    chunk(store, event, scene_job(store, event), consumed=False)
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set armed_at=armed_at-1300")
    stale = job(store)[0]["armed_at"]
    # The switch was turned on while the service was down: no "off" was seen.
    restarted = EventStore(tmp_path)
    assert restarted.scene_association_counts()["repair_enabled"] == 1
    connect = restarted._connect
    monkeypatch.setattr(restarted, "_connect", Mock(side_effect=sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError):
        restarted.configure_scene_repair(enabled=True, max_sightings=5000)
    assert job(store)[0]["armed_at"] == stale
    monkeypatch.setattr(restarted, "_connect", connect)
    restarted.configure_scene_repair(enabled=True, max_sightings=5000)
    armed = job(restarted)[0]["armed_at"]
    assert armed > stale + 1200
    assert repair_all(restarted, now=armed + 1) == []


def test_an_episode_above_the_size_cap_is_not_computed(tmp_path, monkeypatch):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    before = query(store, "select id,object_id from scene_observations order by id")
    store.configure_scene_repair(enabled=True, max_sightings=len(before) - 1)
    monkeypatch.setattr(store, "_scene_repair_snapshot", Mock(side_effect=AssertionError("read")))
    [result] = repair_all(store)
    assert result["result"] == "too_large" and result["sightings"] == len(before)
    assert job(store)[0]["state"] == "done" and job(store)[0]["result"] == "too_large"
    assert query(store, "select id,object_id from scene_observations order by id") == before
    assert counts(store)["repair_too_large"] == 1 and counts(store)["repair_applied"] == 0
    assert counts(store)["repair_max_sightings"] == len(before) - 1
    # At the cap it is computed.
    monkeypatch.undo()
    store.configure_scene_repair(enabled=True, max_sightings=len(before))
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set state='queued',next_attempt_at=0")
    [result] = repair_all(store)
    assert result["result"] == "done" and result["moved"] == 2


def test_the_worker_passes_the_size_cap_from_the_configuration(tmp_path):
    store, event = refinement(tmp_path)
    worker = SceneRepairWorker(store, settings=lambda: SimpleNamespace(scene_repair_enabled=True,
                                                                       scene_repair_max_sightings=10))
    finish(store, event, tracks(event))
    with store._connect() as conn:
        conn.execute("update scene_subject_repair_jobs set next_attempt_at=0")
    worker.run_once()
    assert job(store)[0]["result"] == "too_large" and counts(store)["repair_max_sightings"] == 10


# Guard.

def between(monkeypatch, action):
    """Run ``action`` after the snapshot and before the apply, once."""
    from survng.app.event_store import scene_repair
    original, done = scene_repair.finalize_plan, []

    def patched(*args, **kwargs):
        if not done:
            done.append(True)
            action()
        return original(*args, **kwargs)

    monkeypatch.setattr(scene_repair, "finalize_plan", patched)


def joined_yard(store):
    """A yard episode in the gate episode's incident."""
    yard = add(store, [obs(0, "recorded:Y", 40)], camera="yard")
    with store._connect() as conn:
        incident = conn.execute("select incident_id from scene_episodes where camera_id='gate'").fetchone()[0]
        conn.execute("update scene_episodes set incident_id=? where camera_id='yard'", (incident,))
    return yard


def test_demand_renewed_during_repair_waits_without_using_an_attempt(tmp_path, monkeypatch):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    store.enqueue_scene_tracking(event["id"], BASE, BASE + 45, deferred=True)
    now = time.time() + 1
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set state='running',admission='demand',lease_expires=?,"
                     "requested_until=?,request_end_epoch=end_epoch", (now - 1, now - 1))

    def renew():
        with store._connect() as conn:
            conn.execute("update scene_analysis_jobs set requested_until=?", (now + 60,))

    between(monkeypatch, renew)
    store.repair_pending_scene_subjects(now=now)
    [row] = job(store)
    assert row["state"] == "queued" and row["attempts"] == 0
    assert repair_all(store, now=now + 61)[0]["moved"] == 2


@pytest.mark.parametrize("source", ["episode", "job"])
def test_repair_recording_gap_invalidates_a_pending_plan(tmp_path, monkeypatch, source):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    if source == "job":
        store.enqueue_scene_tracking(event["id"], BASE, BASE + 45, deferred=True)

    def write():
        gaps = json.dumps([{"start_epoch": BASE + .1, "end_epoch": BASE + .2}])
        with store._connect() as conn:
            if source == "episode":
                conn.execute("update scene_episodes set coverage_json=json_set(coverage_json,'$.gaps',json(?))", (gaps,))
            else:
                conn.execute("update scene_analysis_jobs set coverage_gaps_json=?", (gaps,))

    between(monkeypatch, write)
    [result] = repair_all(store)
    assert result["result"] == "guard" and result["moved"] == 0


def test_batched_snapshot_preserves_exact_times_and_payloads(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    with store._connect() as conn:
        # Adjacent representable times near a Unix epoch can round to the
        # same JSON number. A time tie would change placement decisions.
        conn.execute("update scene_observations set captured_epoch=? where id=(select min(id) from scene_observations)",
                     (math.nextafter(BASE, math.inf),))
        episode = conn.execute("select id from scene_episodes").fetchone()[0]
        expected = conn.execute("select id,object_id,camera_id,captured_epoch,track_key,payload_json,event_id "
                                "from scene_observations order by captured_epoch,id").fetchall()
    data = store._scene_repair_snapshot(episode).data
    assert [(s.id, s.subject, s.camera, s.epoch, s.key, s.payload, data.events[s.id]) for s in data.sightings] == [
        (*row[:5], json.loads(row[5]), row[6]) for row in expected]


def test_guard_detects_a_change_to_only_the_sightings_event(tmp_path):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    other = add(store, [obs(2.0, "recorded:Y", 40)])
    with store._connect() as conn:
        episode = conn.execute("select episode_id from scene_observations where event_id=?", (event["id"],)).fetchone()[0]
        before = store._scene_repair_digest(conn, episode)
        conn.execute("update scene_observations set event_id=? where event_id=?", (other["id"], event["id"]))
        assert store._scene_repair_digest(conn, episode) != before


def test_alert_trigger_upgrade_is_durable_and_does_not_change_schema_on_restart(tmp_path):
    store, event = refinement(tmp_path)
    with store._connect() as conn:
        conn.execute("drop trigger scene_alert_observation_moved")
        conn.execute("create trigger scene_alert_observation_moved after update on scene_observations "
                     "begin delete from scene_alert_state where event_id=old.event_id; end")
    upgraded = EventStore(tmp_path)
    version = query(upgraded, "pragma schema_version")
    reopened = EventStore(tmp_path)
    assert query(reopened, "pragma schema_version") == version
    with reopened._connect() as conn:
        conn.execute("delete from scene_alert_dirty_events")
        conn.execute("update scene_observations set captured_epoch=captured_epoch+1")
    assert query(reopened, "select event_id from scene_alert_dirty_events") == [(event["id"],)]


def test_activity_in_another_episode_of_the_incident_does_not_fail_the_guard(tmp_path, monkeypatch):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    yard = joined_yard(store)
    between(monkeypatch, lambda: (store.record_scene_observations(yard["id"], [obs(1, "recorded:Y", 41)]),
                                  finish(store, yard, run(yard, 1, steps(0, 1), lambda t: 40))))
    # The yard's finished tracking queued its own episode's job too.
    gate, yard_result = repair_all(store, now=time.time() + 1)
    assert gate["moved"] == 2 and yard_result["result"] == "done"
    assert counts(store).get("repair_guard_retries", 0) == 0


@pytest.mark.parametrize("writer", ["sighting", "merge", "split"])
def test_a_writer_between_compute_and_apply_fails_the_guard(tmp_path, monkeypatch, writer):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))

    def write():
        if writer == "sighting":
            store.record_scene_observations(event["id"], [obs(2.0, None, 30)])
            return
        if writer == "merge":
            other = add(store, [obs(0, "recorded:Y", 40)], camera="yard")
            survivor, merged = store.scene_incident(event_id=other["id"]), store.scene_incident(event_id=event["id"])
            store.correct_scene_incident(survivor["id"], survivor["revision"], {
                "operation": "merge", "incident_ids": [merged["id"]],
                "expected_revisions": {merged["id"]: merged["revision"]}})
            return
        joined_yard(store)
        current = store.scene_incident(event_id=event["id"])
        gate_episode = query(store, "select id from scene_episodes where camera_id='gate'")[0][0]
        store.correct_scene_incident(current["id"], current["revision"], {
            "operation": "split", "episode_ids": [gate_episode]})

    before = query(store, "select id,object_id from scene_observations where track_key='1:recorded:R' order by id")
    between(monkeypatch, write)
    now = time.time() + 1
    [result] = repair_all(store, now=now)
    assert result["result"] == "guard"
    assert query(store, "select id,object_id from scene_observations where track_key='1:recorded:R' "
                        "order by id") == before
    [row] = job(store)
    assert row["state"] == "queued" and row["attempts"] == 1 and row["result"] == "guard"
    assert row["next_attempt_at"] == pytest.approx(now + 1)
    assert counts(store)["repair_guard_retries"] == 1


def test_eight_failures_give_up_the_job_survives_a_restart_and_a_new_trigger_re_arms_it(tmp_path, monkeypatch):
    from survng.app.event_store import scene_repair
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    real = scene_repair._digest
    monkeypatch.setattr(scene_repair, "_digest", lambda row: (*real(row)[:3], random.random(), real(row)[4]))
    now = time.time() + 1
    for attempt in range(REPAIR_MAX_ATTEMPTS):
        [result] = repair_all(store, now=now)
        assert result["result"] == "guard"
        now += 100
    assert repair_all(store, now=now) == []
    assert job(store)[0]["state"] == "given_up" and job(store)[0]["attempts"] == REPAIR_MAX_ATTEMPTS
    assert counts(store)["repair_given_up"] == 1 and counts(store)["repair_guard_retries"] == REPAIR_MAX_ATTEMPTS
    monkeypatch.setattr(scene_repair, "_digest", real)
    restarted = EventStore(tmp_path)
    assert job(restarted)[0]["state"] == "given_up"
    assert restarted.refresh_scene_repair_gauges()["repair_jobs_given_up"] == 1
    finish(restarted, event, [])
    assert job(restarted)[0]["state"] == "queued" and job(restarted)[0]["attempts"] == 0
    assert repair_all(restarted, now=now + 20)[0]["moved"] == 2


def test_an_exception_rolls_back_and_a_separate_write_counts_the_attempt(tmp_path, monkeypatch):
    store, event = refinement(tmp_path)
    finish(store, event, tracks(event))
    before = query(store, "select id,object_id from scene_observations order by id")
    monkeypatch.setattr(store, "_scene_pin_events", Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        store.repair_pending_scene_subjects(now=time.time() + 1)
    assert query(store, "select id,object_id from scene_observations order by id") == before
    [row] = job(store)
    assert row["state"] == "queued" and row["attempts"] == 1 and row["result"] == "error"
    assert counts(store)["repair_errors"] == 1
    assert counts(store)["repair_moved_sightings"] == counts(store)["repair_applied"] == 0
    monkeypatch.setattr(store, "_scene_pin_events", Mock(side_effect=SceneRepairError("pin_not_settled")))
    with pytest.raises(SceneRepairError):
        store.repair_pending_scene_subjects(now=time.time() + 10)
    assert job(store)[0]["result"] == "pin_not_settled"


# The eligibility pin and the notification check.

from survng.app.manager import AppManager  # noqa: E402


def top(second, x):
    """A top-level event object: it makes the sighting of its frame and place carry a legacy decision."""
    return {"label": "person", "confidence": .9, "track_id": 9, "captured_at_epoch": BASE + second,
            "frame_source": "recorded_main", "detection_frame_width": 100, "detection_frame_height": 100,
            "box": box(x)}


def build(tmp_path, *, r=None, x1=None, x2=None, top_objects=(), second_event=False):
    store = EventStore(tmp_path)
    event = add(store, [obs(0, "recorded:R", 10, **(r or {})), obs(0.5, "recorded:R", 11),
                        obs(1.0, "recorded:R", 60, **(x1 or {})), obs(1.5, "recorded:R", 61, **(x2 or {}))],
                top=top_objects)
    second = add(store, [obs(2.0, "recorded:Q", 10), obs(2.5, "recorded:Q", 60)], created=BASE + 2) if second_event else None
    return store, event, second


def person_tracks(event, samples=None):
    seconds = steps(0.1, 3.1)
    samples = samples or {}
    return run(event, 1, seconds, lambda t: 10) + [
        obs(second, f"tracking:{event['id']}:run:2", 60, source="tracking", **samples.get(second, {}))
        for second in seconds]


def allowed(store, event, *, exclude_motion=False):
    """The notifier's rule on the page's decision, visibility and fallback included."""
    manager = SimpleNamespace(config=SimpleNamespace(
        cameras=[], integration_notifications=SimpleNamespace(exclude_motion=exclude_motion)))
    page = store.scene_incident(event_id=event["id"])
    decision = next(item for item in page["alert_decisions"] if item["event_id"] == event["id"])
    return AppManager._scene_alert_enabled(manager, decision, {"kind": "object", "events": []})


def notifying(store, event):
    payload = json.loads(stored_decision(store, event["id"]))
    return [item for item in payload["objects"] if not item.get("retrospective")] + (
        payload.get("live_superseded_objects") or [])


def refresh(store, event):
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        store._scene_refresh_alerts(conn, event["id"])


def decisions(store, second, x):
    return query(store, "select d.source,json_extract(d.payload_json,'$.eligible'),"
                        "exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id) "
                        "from scene_observation_decisions d where d.observation_id=? order by d.source",
                 (observation_at(store, second, x),))


def retro_explicit(store):
    return query(store, "select count(*) from scene_retrospective_decisions r join scene_observation_decisions d "
                        "on d.id=r.decision_id where d.source='explicit'")[0][0]


def superseded_legacy(tmp_path):
    """(a): x1's live legacy eligible decision is superseded in R's subject by R's explicit one."""
    store, event, _ = build(tmp_path, r=explicit(False), x1={"incident_eligible": True}, top_objects=[top(1.0, 60)])
    finish(store, event, person_tracks(event))
    assert decisions(store, 1.0, 60) == [("legacy", 1, 0)]
    return store, event


def test_pin_a_a_superseded_legacy_decision_standing_alone_is_marked(tmp_path):
    store, event = superseded_legacy(tmp_path)
    assert not allowed(store, event) and notifying(store, event)
    [result] = repair_all(store)
    assert result["moved"] == 2 and result["pinned"] == 1 and result["dropped_events"] == []
    assert subject_at(store, 1.0, 60) == track_subject(store, event, 2)
    assert decisions(store, 1.0, 60) == [("legacy", 1, 1)]
    assert query(store, "select source from scene_regrouping_pins") == [("legacy",)]
    assert not allowed(store, event) and notifying(store, event)  # (e): never emptied
    assert counts(store)["repair_pinned_decisions"] == 1


def test_pin_b_all_retrospective_explicit_decisions_settle_in_one_round_without_marking_explicit(tmp_path):
    store, event, _ = build(tmp_path, r=explicit(False), x1={"incident_eligible": True}, top_objects=[top(1.0, 60)])
    finish(store, event, person_tracks(event, {0.6: explicit(True)}))
    with store._connect() as conn:
        conn.execute("insert into scene_retrospective_decisions select d.id from scene_observation_decisions d "
                     "join scene_observations o on o.id=d.observation_id where d.source='explicit' "
                     "and o.track_key like '%:tracking:%'")
    refresh(store, event)
    marked = retro_explicit(store)
    assert not allowed(store, event)
    calls = []
    original = store._scene_refresh_alerts_many
    store._scene_refresh_alerts_many = lambda conn, events: calls.extend(
        event_id for event_id in events if event_id == event["id"]) or original(conn, events)
    [result] = repair_all(store)
    assert result["moved"] == 2 and result["pinned"] == 1
    assert retro_explicit(store) == marked
    assert decisions(store, 1.0, 60) == [("legacy", 1, 1)]
    # Baseline, then one marking round and the check that nothing new is left.
    assert len(calls) == 3
    assert not allowed(store, event)


def test_pin_c_a_stale_baseline_is_rebuilt_first(tmp_path):
    store, event, _ = build(tmp_path, r=explicit(False), x2={"incident_eligible": True}, top_objects=[top(1.5, 61)])
    finish(store, event, person_tracks(event))
    # An earlier automatic move left x2's legacy decision standing alone and
    # dropped the event's state: that write, not the repair, made it notify.
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        alone = "object-alone"
        conn.execute("insert into scene_objects(id,episode_id,facet_label) select ?,episode_id,'person' "
                     "from scene_objects limit 1", (alone,))
        assert store._scene_move_sightings(conn, [observation_at(store, 1.5, 61)], alone, authority="automatic")
    [result] = repair_all(store)
    assert result["moved"] == 2 and result["pinned"] == 0
    assert decisions(store, 1.5, 61) == [("legacy", 1, 0)]


def test_pin_d_lowering_is_accepted(tmp_path):
    store, event, _ = build(tmp_path, x1=explicit(False), top_objects=[top(2.9, 60)])
    finish(store, event, person_tracks(event))
    store.record_scene_observations(event["id"], [obs(2.9, None, 60, incident_eligible=True)])
    assert subject_at(store, 2.9, 60) == track_subject(store, event, 2)
    assert allowed(store, event)
    [result] = repair_all(store)
    assert result["moved"] == 2 and result["dropped_events"] == []
    assert not allowed(store, event) and notifying(store, event)


@pytest.mark.parametrize("mode", ["eager", "demand"])
def test_pin_f_no_outbox_row_and_the_next_notifying_change_does_not_raise(tmp_path, mode):
    store, event, _ = build(tmp_path, r=explicit(False), x1={"incident_eligible": True}, top_objects=[top(1.0, 60)])
    if mode == "eager":
        finish(store, event, person_tracks(event))
    else:
        identity = scene_job(store, event, demand=True)
        chunk(store, event, identity, consumed=True, items=person_tracks(event))
    assert not allowed(store, event)
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    [result] = repair_all(store, now=time.time() + 1)
    assert result["moved"] == 2
    assert query(store, "select count(*) from scene_notification_outbox")[0][0] == 0
    store.settle_scene_incidents()
    assert not allowed(store, event) and not allowed(store, event, exclude_motion=True)


def test_pin_g_a_move_that_empties_the_visible_list_is_dropped_and_other_events_repair(tmp_path):
    store, event, second = build(tmp_path, r={**explicit(False), **hidden()}, x1=explicit(False), second_event=True)
    finish(store, event, person_tracks(event, {1.1: {**explicit(False), **hidden()}}))
    a, b = track_subject(store, event, 1), track_subject(store, event, 2)
    held = subject_at(store, 1.0, 60)
    assert held == subject_at(store, 0, 10) and subject_at(store, 2.5, 60) not in (a, b)
    assert not allowed(store, event)
    [result] = repair_all(store)
    # Event 1's moves would leave its notifying list with only hidden sightings.
    assert result["dropped_events"] == [event["id"]] and result["moved"] == 2
    assert {subject_at(store, t, x) for t, x in ((0, 10), (0.5, 11), (1.0, 60), (1.5, 61))} == {held}
    assert (subject_at(store, 2.0, 10), subject_at(store, 2.5, 60)) == (a, b)
    assert not allowed(store, event)
    assert counts(store)["repair_dropped_events"] == 1


def test_pin_h_a_hidden_notifying_outcome_brought_into_view_is_dropped(tmp_path):
    store, event, _ = build(tmp_path, r=explicit(False), x1=explicit(True))
    finish(store, event, person_tracks(event, {0.85: {**explicit(True), **hidden()}}))
    with store._connect() as conn:
        conn.execute("insert into scene_retrospective_decisions select id from scene_observation_decisions "
                     "where observation_id=?", (observation_at(store, 1.0, 60),))
    refresh(store, event)
    assert not allowed(store, event)
    a = track_subject(store, event, 1)
    [result] = repair_all(store)
    assert result["dropped_events"] == [event["id"]] and result["moved"] == 0
    assert subject_at(store, 1.0, 60) == a and not allowed(store, event)


def test_pin_i_a_relabelled_decision_of_a_pinned_observation_is_marked_too(tmp_path):
    store, event = superseded_legacy(tmp_path)
    repair_all(store)
    pinned, other = observation_at(store, 1.0, 60), observation_at(store, 0.5, 11)
    item = {"label": "man", "incident_eligible": True, "zones": []}
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        assert store._scene_record_decision(conn, pinned, item, legacy=True)
        assert store._scene_record_decision(conn, other, item, legacy=True)
    assert decisions(store, 1.0, 60) == [("legacy", 1, 1), ("legacy", 1, 1)]
    assert decisions(store, 0.5, 11) == [("legacy", 1, 0)]
    # A fresh store reads whether any pin exists before trusting the table.
    restarted = EventStore(tmp_path)
    with restarted._lock, restarted._connect() as conn:
        conn.execute("begin immediate")
        assert restarted._scene_record_decision(conn, pinned, {**item, "label": "woman"}, legacy=True)
    assert all(row[2] for row in decisions(restarted, 1.0, 60))


# Rounds.

def chained(tmp_path, links=4):
    """Event k (1..links) has one sighting placed on B's track. Its subject F_k
    also holds event k+1's live sighting, which follows only while event k's
    sighting moves."""
    store = EventStore(tmp_path)
    owner = add(store, [obs(0.0, "recorded:R", 10)])
    finish(store, owner, person_tracks(owner))
    b = track_subject(store, owner, 2)
    events, mains, lives = [], {}, {}
    for k in range(1, links + 1):
        t = round(0.7 + 0.5 * k, 2)
        event = add(store, [obs(t, "recorded:M", 60), obs(t + 0.05, None, 60, source="live_fast_path")],
                    created=BASE + k)
        events.append(event)
        mains[k] = query(store, "select id from scene_observations where event_id=? and track_key!=''",
                         (event["id"],))[0][0]
        lives[k] = query(store, "select id from scene_observations where event_id=? and track_key=''",
                         (event["id"],))[0][0]
    with store._connect() as conn:
        episode = conn.execute("select id from scene_episodes").fetchone()[0]
        for k in range(1, links + 1):
            conn.execute("insert into scene_objects(id,episode_id,facet_label) values(?,?,'person')", (f"F{k}", episode))
            conn.execute("update scene_observations set object_id=? where id=?", (f"F{k}", mains[k]))
            if k + 1 <= links:
                conn.execute("update scene_observations set object_id=? where id=?", (f"F{k}", lives[k + 1]))
        conn.execute("insert into scene_objects(id,episode_id,facet_label) values('L1',?,'person')", (episode,))
        conn.execute("update scene_observations set object_id='L1' where id=?", (lives[1],))
        conn.execute("delete from scene_track_aliases where track_key like '%:recorded:M'")
        conn.execute("update scene_subject_repair_jobs set state='queued',next_attempt_at=0")
    return store, events, mains, lives, b


def forced(store, monkeypatch, raising):
    """Decide which events raise: ``raising(event_id, conn)`` after the moves; nothing raises at baseline."""
    applied = []
    apply = store._scene_apply_repair_plan

    def counting(*args, **kwargs):
        applied.append(True)
        return apply(*args, **kwargs)

    def effective(conn, event_id, visible, decision):
        return [{"eligible": True, "zones": []}] if applied and raising(event_id, conn) else []

    monkeypatch.setattr(store, "_scene_apply_repair_plan", counting)
    monkeypatch.setattr(store, "_scene_effective_subjects", effective)
    return applied


def test_a_frozen_event_changes_anothers_follower_and_that_event_is_tested_again(tmp_path, monkeypatch):
    store, events, mains, lives, b = chained(tmp_path)
    first = events[0]["id"]
    applied = forced(store, monkeypatch, lambda event_id, conn: event_id == first)
    [result] = repair_all(store)
    assert result["dropped_events"] == [first] and result["capped_events"] == []
    assert result["applications"] == 2 == len(applied)
    subject = lambda observation: query(store, "select object_id from scene_observations where id=?", (observation,))[0][0]
    assert subject(mains[1]) == "F1" and subject(lives[2]) == "F1"
    assert [subject(mains[k]) for k in (2, 3, 4)] == [b] * 3 and [subject(lives[k]) for k in (3, 4)] == [b] * 2
    assert result["moved"] == 5 and counts(store)["repair_rounds_max"] == 2


def test_a_cascade_past_three_rounds_is_cut_and_the_final_plan_raises_nothing(tmp_path, monkeypatch):
    store, events, mains, lives, b = chained(tmp_path)
    ids = [event["id"] for event in events]

    def raising(event_id, conn):
        # Event 1 always; events 2 and 3 once their follower stays behind.
        k = ids.index(event_id) + 1
        if k == 1:
            return True
        if k in (2, 3):
            return conn.execute("select object_id from scene_observations where id=?", (lives[k],)).fetchone()[0] != b
        return False

    applied = forced(store, monkeypatch, raising)
    before = query(store, "select id,object_id from scene_observations order by id")
    [result] = repair_all(store)
    assert result["dropped_events"] == ids[:3] and result["capped_events"] == [ids[3]]
    assert result["applications"] == 3 == len(applied) and result["moved"] == 0
    assert query(store, "select id,object_id from scene_observations order by id") == before
    # Rolled-back rounds count no moves.
    assert counts(store)["repair_moved_sightings"] == 0
    assert counts(store)["repair_dropped_events"] == 3 and counts(store)["repair_capped_events"] == 1


def test_an_untested_final_application_that_raises_rolls_the_repair_back(tmp_path, monkeypatch):
    store, events, mains, lives, b = chained(tmp_path, links=2)
    first, second = (event["id"] for event in events)
    with store._connect() as conn:
        # Event 2 keeps the same moves when event 1 is frozen, so its second
        # application is the untested shortcut.
        conn.execute("insert into scene_objects(id,episode_id,facet_label) "
                     "select 'L2',episode_id,'person' from scene_objects where id='F1'")
        conn.execute("update scene_observations set object_id='L2' where id=?", (lives[2],))
    rounds = []
    apply = store._scene_apply_repair_plan
    monkeypatch.setattr(store, "_scene_apply_repair_plan",
                        lambda *args, **kwargs: rounds.append(True) or apply(*args, **kwargs))
    # Event 2 raises only on the untested application: the argument is broken.
    monkeypatch.setattr(store, "_scene_effective_subjects", lambda conn, event_id, visible, decision: (
        [{"eligible": True, "zones": []}] if rounds and (event_id == first or (event_id == second and len(rounds) > 1))
        else []))
    before = query(store, "select id,object_id from scene_observations order by id")
    with pytest.raises(SceneRepairError):
        store.repair_pending_scene_subjects(now=time.time() + 1)
    assert query(store, "select id,object_id from scene_observations order by id") == before
    assert job(store)[0]["result"] == "unexpected_raise" and counts(store)["repair_errors"] == 1
    assert counts(store)["repair_moved_sightings"] == 0 == counts(store)["repair_applied"]


# After a repair.

def test_after_a_repair_side_tables_are_current(tmp_path):
    store, event = jump(tmp_path, r=explicit(False), x1=explicit(True))
    repair_all(store)
    assert query(store, "select count(*) from scene_track_aliases a where not exists("
                        "select 1 from scene_observations o where o.episode_id=a.episode_id "
                        "and o.track_key=a.track_key and o.object_id=a.object_id)")[0][0] == 0
    assert query(store, "select count(*) from scene_demoted_track_keys d join scene_track_aliases a "
                        "on a.episode_id=d.episode_id and a.track_key=d.track_key")[0][0] == 0
    assert demoted_keys(store) == [f"{event['id']}:recorded:R"]
    payload = json.loads(stored_decision(store, event["id"]))
    for item in payload["objects"]:
        assert query(store, "select object_id from scene_observations where id=?",
                     (item["observation_id"],))[0][0] == item["object_id"]
    page = store.scene_incident(event_id=event["id"])
    listed = {subject["id"] for subject in page["scene_objects"]}
    assert listed == {track_subject(store, event, 1), track_subject(store, event, 2)}
    assert query(store, "select count(*) from scene_alert_dirty_events")[0][0] == 0
    assert store.refresh_scene_repair_gauges() == {"repair_jobs_queued": 0, "repair_jobs_given_up": 0,
                                                   "repair_oldest_queued_seconds": 0, "alert_dirty_events": 0}


def demoted_keys(store):
    return [row[0] for row in query(store, "select track_key from scene_demoted_track_keys")]


def test_relink_with_a_sighting_placed_before_the_tracklets_first_sample_is_a_known_limit(tmp_path):
    # Tracking stamps reid_relink only with entity_relink_enabled and
    # entity_relink_joins_objects on; the store decides the join on read.
    store = EventStore(tmp_path)
    event = add(store, [obs(0, "recorded:R", 10)])
    relink = {"track_key": f"tracking:{event['id']}:run:1", "gap_seconds": 12.0, "similarity": .82}
    finish(store, event, run(event, 1, (.5, 1, 2, 3), lambda t: 10)
           + run(event, 7, (15, 15.5, 16, 16.5, 17), lambda t: 70, reid_relink=relink))
    tracklet = track_subject(store, event, 7)
    store.record_scene_observations(event["id"], [obs(14.8, "recorded:S", 70)])
    with store._lock, store._connect() as conn:
        # Precondition: the refinement sighting 0.2 s before the tracklet in a subject of its own.
        conn.execute("begin immediate")
        conn.execute("insert into scene_objects(id,episode_id,facet_label) "
                     "select 'early',episode_id,'person' from scene_objects where id=?", (tracklet,))
        conn.execute("update scene_observations set object_id='early' where track_key like '%:recorded:S'")
        store._scene_arm_repair(conn, event["id"])
    listed = lambda: [bool(subject.get("appearance_joins"))
                      for subject in store.scene_incident(event_id=event["id"])["scene_objects"]]
    assert sorted(listed()) == [False, True]
    [result] = repair_all(store)
    assert result["moved"] == 1 and subject_at(store, 14.8, 70) == tracklet
    # Known limit: the placed sighting now comes first, so the tracklet is listed apart from track 1.
    assert listed() == [False, False]


# Plans of the new statements: each seeks an index.

def held_statements(store):
    """Statements the apply runs while it holds the events lock."""
    statements = []
    connect, apply = store._connect, store._scene_repair_apply
    holding = []

    def counting(conn):
        execute, executemany = conn.execute, conn.executemany

        def counted_execute(sql, *args):
            if holding:
                statements.append(sql)
            return execute(sql, *args)

        def counted_executemany(sql, rows):
            rows = list(rows)
            if holding:
                statements.extend([sql] * len(rows))
            return executemany(sql, rows)
        conn.execute, conn.executemany = counted_execute, counted_executemany
        return conn

    def counted(*args, **kwargs):
        holding.append(True)
        try:
            return apply(*args, **kwargs)
        finally:
            holding.clear()
    store._connect, store._scene_repair_apply = lambda: counting(connect()), counted
    return statements


def test_the_apply_runs_as_many_statements_for_many_events_as_for_few(tmp_path):
    # Every statement and row under the events lock hands the interpreter lock
    # over; with other threads busy, the live apply of 97 moves in 21 events
    # held the lock for 11 s with one or more statements per event and move.
    held = {}
    for links in (2, 8):
        store, events, mains, lives, b = chained(tmp_path / str(links), links=links)
        statements = held_statements(store)
        [result] = repair_all(store)
        assert result["moved"] >= links and result["applications"] == 1
        held[links] = len(statements)
    assert held[2] == held[8] <= 45, held


def test_pinning_many_outcomes_does_not_add_statements_under_the_writer(tmp_path):
    held = {}
    for count in (1, 100):
        store, event = superseded_legacy(tmp_path / str(count))
        with store._connect() as conn:
            observation = conn.execute("select observation_id from scene_observation_decisions "
                                       "where source='legacy'").fetchone()[0]
            for index in range(1, count):
                store._scene_record_decision(conn, observation, {
                    "incident_eligible": True, "zones": [str(index)], "label": "person"}, legacy=True)
        statements = held_statements(store)
        [result] = repair_all(store)
        assert result["moved"] == 2 and result["applications"] == 1
        assert result["pinned"] == count
        held[count] = len(statements)
        assert len(query(store, "select * from scene_regrouping_pins")) == count
        assert not allowed(store, event)
    assert held[1] == held[100], held


def test_pin_lookup_does_not_rescan_the_same_event_per_outcome(tmp_path):
    from survng.app.event_store.scene_repair import PIN_DECISIONS_SQL

    store, event = superseded_legacy(tmp_path)
    work = {}
    with store._connect() as conn:
        observation, subject = conn.execute(
            "select o.id,o.object_id from scene_observations o join scene_observation_decisions d "
            "on d.observation_id=o.id where d.source='legacy'").fetchone()
        requested = []
        for count in (30, 300):
            for index in range(len(requested), count):
                store._scene_record_decision(conn, observation, {
                    "incident_eligible": True, "zones": [str(index)], "label": "person"}, legacy=True)
                outcome = scenes._json({"eligible": True, "zones": [str(index)], "reasons": []})
                requested.append([event["id"], subject, 0, outcome])
            ticks = []
            conn.set_progress_handler(lambda: ticks.append(1), 100)
            try:
                rows = conn.execute(PIN_DECISIONS_SQL, (json.dumps(requested),)).fetchone()[0]
            finally:
                conn.set_progress_handler(None, 0)
            assert len(json.loads(rows)) == count
            work[count] = len(ticks)
    # A tenfold input increase would cost about 100x with a nested scan.
    assert 0 < work[300] < work[30] * 20, work


def test_the_repairs_statements_use_indexes(tmp_path):
    from survng.app.event_store import scene_repair
    store = EventStore(tmp_path)
    connection = sqlite3.connect(store.db_path)
    statements = [
        (scene_repair.NEXT_REPAIR_JOB_SQL, {"now": 1, "wait": 1200}, "scene_subject_repair_jobs_due"),
        (scene_repair.REARM_REPAIR_SQL, {"now": 1, "rearm": 10, "episode": "e"}, "scene_subject_repair_jobs_1"),
        (scene_repair.EPISODE_TRACKING_SQL, ("e",), "scene_members_episode"),
        (scene_repair.EPISODE_LOCKED_SQL, ("e",), "scene_observation_episode"),
        (scene_repair.REPAIR_GUARD_SQL, {"episode": "e"}, "scene_observation_episode"),
        (scenes.ALERT_ENTRIES_SQL, {"events": "[1]"}, "scene_alert_entries_1"),
        (scenes.ALERT_RETROSPECTIVE_EVENTS_SQL, {"events": "[1]"}, "scene_observation_event_time"),
        (scenes.ALERT_LIVE_OUTCOMES_SQL, {"events": "[1]"}, "scene_observation_event_time"),
        (scenes.LIVE_SUPERSEDED_EVENTS_SQL, {"events": "[1]"}, "scene_observation_event_time"),
        (scenes.REBUILD_ALERT_ENTRIES_SQL, {"events": "[1]"}, "scene_observation_event_time"),
        (scenes.KEY_SUBJECTS_SQL, ("e", '["k"]'), "scene_observation_episode"),
        (scene_repair.PIN_DECISIONS_SQL, ('[[1,"o",1,"x"]]',), "scene_observation_event_time"),
        ("select 1 from scene_regrouping_pins where observation_id=? and source=? and outcome=json_remove(?,'$.label')",
         ("o", "legacy", "{}"), "PRIMARY KEY"),
    ]
    try:
        for sql, parameters, index in statements:
            plan = [row[3] for row in connection.execute("explain query plan " + sql, parameters)]
            assert any(index in step for step in plan), plan
            assert not any(step.startswith("SCAN scene_") for step in plan), plan
    finally:
        connection.close()
