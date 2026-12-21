"""What a subject join refuses, and what the audit reports. Synthetic sightings only."""
import ast
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from survng.app.event_store import scene_association as gate
from survng.app.event_store import scenes
from survng.app.events import EventStore
from survng.app.local_observability import _database_snapshot

BASE = 1800000000
TRACK = "7:tracking:run:1"


def sighting(second, x=10, *, key="7:recorded:R", source="recorded_main", subject="a", camera="gate",
             label="person", encoded=False, **extra):
    payload = {"label": label, "frame_source": source, "detection_frame_width": 100,
               "detection_frame_height": 100, "box": {"x1": x, "y1": 10, "x2": x + 20, "y2": 60}, **extra}
    if source is None:
        del payload["frame_source"]
    identity = f"{subject}:{camera}:{key}:{second}:{x}"
    return gate.Sighting(identity, subject, camera, BASE + second, key, json.dumps(payload) if encoded else payload)


def track(points, *, key=TRACK, **extra):
    return [sighting(second, x, key=key, source="tracking", **extra) for second, x in points]


def test_gate_constants_are_the_projection_rules_constants():
    assert gate.SAME_INSTANT_SECONDS == scenes.SUBJECT_SAME_FRAME_SECONDS
    # Half the box: the join's own threshold since before the gate, not another rule's.
    assert gate.SAME_INSTANT_OVERLAP == 0.5
    assert gate.OFF_TRACK_OVERLAP == scenes.SUBJECT_ELSEWHERE_OVERLAP
    assert gate.VEHICLE_REACH_SECONDS == scenes.EXPLAINED_VEHICLE_SECONDS
    assert gate.OTHER_REACH_SECONDS == scenes.EXPLAINED_OTHER_SECONDS
    assert gate.VEHICLE_LABELS == scenes.EXPLAINED_VEHICLE_LABELS
    assert gate.MAIN_CLOCK_SOURCES == scenes.EXPLAINED_MAIN_SOURCES
    assert scenes.LIVE_SOURCES < gate.LIVE_CLOCK_SOURCES
    assert not gate.MAIN_CLOCK_SOURCES & gate.LIVE_CLOCK_SOURCES


def test_locked_subjects_are_never_joined():
    assert gate.join_verdict([sighting(0)], [sighting(5)], locked=True) == gate.LOCKED
    assert gate.join_verdict([sighting(0)], [sighting(5)]) == ""


@pytest.mark.parametrize("shift,refusal", [(6, ""), (7, gate.SAME_INSTANT)])
def test_one_instant_needs_half_the_box_shared(shift, refusal):
    # Boxes 20 wide: shifted by 6 they share 0.54, by 7 they share 0.48.
    left, right = [sighting(0)], [sighting(0.005, 10 + shift, subject="b")]
    assert gate.join_verdict(left, right) == refusal
    assert gate.join_verdict(right, left) == refusal


def test_sightings_of_other_frames_and_cameras_do_not_conflict():
    assert gate.join_verdict([sighting(0)], [sighting(0.02, 70, subject="b")]) == ""
    assert gate.join_verdict([sighting(0)], [sighting(0, 70, subject="b", camera="yard")]) == ""


@pytest.mark.parametrize("live", sorted(gate.LIVE_CLOCK_SOURCES))
def test_live_and_main_clocks_are_never_one_instant(live):
    # The live stream stamps a moving car up to a second late: at one
    # timestamp its live box and its main-recording box are apart.
    main = sighting(5, 10, label="car")
    seen_live = sighting(5, 40, source=live, subject="b", label="car")
    assert gate.join_verdict([main], [seen_live]) == ""
    assert gate.join_verdict([seen_live], [main]) == ""
    # Two sightings of one clock are still compared.
    assert gate.join_verdict([seen_live], [sighting(5, 10, source=live, label="car")]) == gate.SAME_INSTANT
    assert gate.join_verdict([main], [sighting(5, 40, source="tracking", subject="b")]) == gate.SAME_INSTANT


@pytest.mark.parametrize("other", ["recorded_main", "live_fast_path", None])
def test_a_sighting_that_names_no_clock_is_compared_with_every_clock(other):
    unnamed = sighting(5, 10, source=None)
    assert gate.clock_class(unnamed.payload) == ""
    assert gate.join_verdict([unnamed], [sighting(5, 70, source=other, subject="b")]) == gate.SAME_INSTANT


@pytest.mark.parametrize("x,refusal", [(20, ""), (21, gate.OFF_TRACK)])
def test_a_sighting_between_two_samples_of_the_other_track_must_be_near_it(x, refusal):
    # Against the track's box at x=10: shifted by 10 they share 0.33, by 11 they share 0.29.
    other = track([(0, 10), (1, 10)], subject="b")
    assert gate.join_verdict([sighting(0.5, x)], other) == refusal
    assert gate.join_verdict(other, [sighting(0.5, x)]) == refusal


def test_the_track_is_where_its_samples_put_it_at_that_time():
    moving = track([(0, 10), (1, 50)], subject="b")
    assert gate.join_verdict([sighting(0.5, 30)], moving) == ""
    assert gate.join_verdict([sighting(0.5, 10)], moving) == gate.OFF_TRACK


def test_off_track_needs_samples_close_on_both_sides():
    assert gate.join_verdict([sighting(1.2, 70)], track([(0, 10), (2.4, 10)], subject="b")) == ""
    # Before the track's first sample or after its last, nothing brackets it.
    assert gate.join_verdict([sighting(-0.5, 70), sighting(1.5, 70)], track([(0, 10), (1, 10)], subject="b")) == ""
    # A vehicle moves further between samples: 0.6 s, where a person has 1 s.
    samples = [(0, 10), (1.4, 10)]
    assert gate.join_verdict([sighting(0.7, 70)], track(samples, subject="b")) == gate.OFF_TRACK
    assert gate.join_verdict([sighting(0.7, 70, label="car")], track(samples, subject="b", label="car")) == ""
    assert gate.join_verdict([sighting(0.5, 70, label="car")],
                             track([(0, 10), (1, 10)], subject="b", label="car")) == gate.OFF_TRACK
    # The track's label decides the reach, whatever the sighting is called.
    assert gate.join_verdict([sighting(0.7, 70)], track(samples, subject="b", label="car")) == ""
    assert gate.join_verdict([sighting(0.7, 70, label="car")], track(samples, subject="b")) == gate.OFF_TRACK


def test_off_track_judges_main_recording_sightings_against_real_tracks_only():
    other = track([(0, 10), (1, 10)], subject="b")
    # The live clock may be a second off; an unnamed clock is not trusted here.
    assert gate.join_verdict([sighting(0.5, 70, source="live_fast_path")], other) == ""
    assert gate.join_verdict([sighting(0.5, 70, source=None)], other) == ""
    # One sample is a detection, and a refinement key is not a track.
    assert gate.join_verdict([sighting(0.5, 70)], track([(0, 10)], subject="b")) == ""
    assert gate.join_verdict([sighting(0.5, 70)], [sighting(0, subject="b"), sighting(1, subject="b")]) == ""
    assert gate.join_verdict([sighting(0.5, 70)], track([(0, 10), (1, 10)], subject="b", camera="yard")) == ""
    # A sample in the sighting's own frame is the same-instant rule's case.
    assert gate.join_verdict([sighting(0.005, 70, source="live_fast_path")], other) == ""
    assert gate.join_verdict([sighting(0.005, 70)], other) == gate.SAME_INSTANT


def test_two_tracks_are_judged_against_each_other():
    # Another tracking run samples other frames: the same object is near, another is not.
    first = track([(0, 10), (1, 10), (2, 10)], subject="b")
    assert gate.join_verdict(track([(0.5, 12), (1.5, 12)], key="7:tracking:rerun:4"), first) == ""
    assert gate.join_verdict(track([(0.5, 70), (1.5, 70)], key="7:tracking:rerun:4"), first) == gate.OFF_TRACK


def test_a_track_that_switches_person_cannot_fuse_the_two_people():
    person_a = track([(t / 2, 10) for t in range(8)], key="7:tracking:run:19", subject="a")
    person_b = track([(t / 2, 70) for t in range(8)], key="7:tracking:run:20", subject="b")
    # Between the two while they are close, then on one, then on the other.
    switching = track([(0, 40), (0.5, 40), (1, 14), (1.5, 14), (2.5, 66), (3, 66), (3.5, 66)],
                      key="7:tracking:run:18", subject="c")
    assert gate.join_verdict(person_a, switching) == gate.SAME_INSTANT
    assert gate.join_verdict(person_b, switching) == gate.SAME_INSTANT
    # Refinement sightings of each person, between the samples, are refused too.
    assert gate.join_verdict([sighting(2.75, 10)], switching) == gate.OFF_TRACK
    assert gate.join_verdict([sighting(1.25, 70, subject="b")], switching) == gate.OFF_TRACK
    # The limit: a sighting where the track was at that time is not refused.
    assert gate.join_verdict([sighting(1.25, 12)], switching) == ""


def test_payloads_are_decoded_only_when_a_rule_reads_them():
    far = sighting(50, 70, subject="b", encoded=True)
    assert gate.join_verdict([sighting(0, encoded=True)], [far]) == ""
    assert isinstance(far._payload, str)
    assert gate.join_verdict([sighting(0, encoded=True)], [sighting(0, 70, subject="b", encoded=True)]) == gate.SAME_INSTANT
    assert gate.Sighting("o", "a", "gate", 0, None, "not json").payload == {}


def test_audit_reports_two_places_at_one_instant_and_sightings_off_their_track():
    clean = [sighting(t, subject="clean") for t in (0, 1, 2)] + track([(0, 10), (1, 10), (2, 10)], subject="clean")
    two_places = [sighting(4, 10, subject="mixed"), sighting(4, 70, subject="mixed", key="7:recorded:S")]
    off_track = track([(6, 10), (7, 10)], subject="mixed") + [sighting(6.5, 70, subject="mixed")]
    locked = [sighting(4, 10, subject="held"), sighting(4, 70, subject="held")]
    report = gate.audit_subjects(clean + two_places + off_track + locked, locked={"held"})
    assert (report["subjects"], report["sightings"]) == (2, 11)
    assert [(entry["subject"], entry["epoch"], entry["overlap"]) for entry in report["same_instant"]] == [
        ("mixed", BASE + 4, 0.0)]
    assert sorted(report["same_instant"][0]["observations"]) == sorted(item.id for item in two_places)
    assert [(entry["subject"], entry["observation"], entry["track_key"]) for entry in report["off_track"]] == [
        ("mixed", off_track[-1].id, TRACK)]
    assert report["inexact"] == 0


def test_audit_marks_violations_that_rest_on_an_inexact_timestamp():
    seen = [sighting(4, 10), sighting(4, 70, key="7:recorded:S", frame_timestamp_exact=False)]
    seen += track([(6, 10), (7, 10)], frame_timestamp_exact=False) + [sighting(6.5, 70)]
    report = gate.audit_subjects(seen)
    assert [entry["inexact"] for entry in report["same_instant"]] == [True]
    assert [entry["inexact"] for entry in report["off_track"]] == [True]
    assert report["inexact"] == 2


# What a new sighting may join.

def test_assignment_refuses_a_sighting_that_puts_the_subject_in_two_places():
    subject = [sighting(5, 10, key="7:recorded:S")]
    assert gate.assignment_verdict(sighting(5.005, 16), subject) == ""
    assert gate.assignment_verdict(sighting(5.005, 17), subject) == gate.SAME_INSTANT
    # Another frame, another camera, or the other clock: no instant to compare.
    assert gate.assignment_verdict(sighting(5.02, 70), subject) == ""
    assert gate.assignment_verdict(sighting(5, 70, camera="yard"), subject) == ""
    assert gate.assignment_verdict(sighting(5, 70, source="live_fast_path", frame_geometry_trusted=False), subject) == ""


@pytest.mark.parametrize("x,refusal", [(20, ""), (21, gate.OFF_TRACK)])
def test_assignment_refuses_a_main_sighting_off_the_subjects_track(x, refusal):
    subject = track([(0, 10), (1, 10)], subject="b")
    assert gate.assignment_verdict(sighting(0.5, x), subject) == refusal
    # The live clock may be a second off, and a sighting of the track's own key is the track.
    assert gate.assignment_verdict(sighting(0.5, 70, source="live_fast_path"), subject) == ""
    assert gate.assignment_verdict(sighting(0.5, 70, key=TRACK, source="tracking"), subject) == ""


def test_an_untrusted_live_sighting_is_only_judged_against_main_sightings_in_its_frame():
    untrusted = sighting(5, source="live_fast_path", frame_geometry_trusted=False).payload
    trusted = sighting(5, source="live_discovery", frame_geometry_trusted=True).payload
    main, unnamed = sighting(5).payload, sighting(5, source=None).payload
    assert gate.untrusted_live(untrusted) and not gate.untrusted_live(trusted)
    assert not gate.untrusted_live({**main, "frame_geometry_trusted": False})
    # Its own clock, or one not named, as always.
    for new, stored in ((main, main), (trusted, untrusted), (untrusted, trusted), (main, unnamed), (unnamed, trusted)):
        assert gate.same_frame_evidence(new, stored)
    # Across clocks only a main sighting against an untrusted live one says where that subject was.
    assert gate.same_frame_evidence(untrusted, main)
    for new, stored in ((trusted, main), (main, trusted), (main, untrusted)):
        assert not gate.same_frame_evidence(new, stored)


# Through the store.

def observation(second, key="recorded:R", x=10, source="recorded_main", **extra):
    return {"label": "person", "confidence": .9, "captured_at_epoch": BASE + second,
            "scene_track_key": key, "frame_source": source, "frame_timestamp_exact": True,
            "recording_path": "recordings/gate.mp4", "detection_frame_width": 100,
            "detection_frame_height": 100, "box": {"x1": x, "y1": 10, "x2": x + 20, "y2": 60}, **extra}


def add(store, observations, camera="gate"):
    return store.add_event(camera, "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                           objects_json=json.dumps([{"status": "scene_observations", "observations": observations}]))


def subject_of(store, key):
    with store._connect() as conn:
        return conn.execute("select object_id from scene_track_aliases where track_key like ?", ("%" + key,)).fetchone()[0]


def join(store, retained, duplicate):
    with store._connect() as conn:
        return store._scene_join_subjects(conn, retained, duplicate)


def test_join_is_not_refused_by_a_live_box_at_a_main_timestamp(tmp_path):
    store = EventStore(tmp_path)
    # One moving car: the live check's box carries the live stream's clock.
    event = add(store, [observation(5, "recorded:L", 10, "live_fast_path", label="car"),
                        observation(5, "recorded:R", 40, label="car")])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2
    assert join(store, subject_of(store, "recorded:R"), subject_of(store, "recorded:L")) is True
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 1
    assert store.scene_association_counts()["joined"] == 1


def test_two_main_boxes_apart_at_one_instant_still_refuse_the_join(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(5, "recorded:L", 10), observation(5, "recorded:R", 40)])
    assert join(store, subject_of(store, "recorded:R"), subject_of(store, "recorded:L")) is False
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2
    assert join(store, subject_of(store, "recorded:L"), subject_of(store, "recorded:R")) is False
    # Proposed twice, in either order: two attempts at one pair.
    assert store.scene_association_counts() == {
        "joined": 0, "refused_locked_attempts": 0, "refused_locked_pairs": 0,
        "refused_same_instant_attempts": 2, "refused_same_instant_pairs": 1,
        "refused_off_track_attempts": 0, "refused_off_track_pairs": 0, "refused_pair_resets": 0,
        "refused_assignment_same_instant_attempts": 0, "refused_assignment_off_track_attempts": 0,
        "refused_move_locked_attempts": 0, "alert_drain_failures": 0,
        **dict.fromkeys(scenes.REPAIR_COUNTERS + scenes.REPAIR_GAUGES, 0),
        "repair_enabled": 1, "repair_max_sightings": 5000}


def test_shared_frame_does_not_join_a_subject_that_is_off_the_track_elsewhere(tmp_path):
    store = EventStore(tmp_path)
    # The refinement key names another object at -4.5 s, then the tracked one.
    event = add(store, [observation(-4.5, x=70), observation(0), observation(1)])
    store.record_scene_observations(event["id"], [observation(t, "tracking:T", source="tracking") for t in (-5, -4)])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2
    # The track reaches a frame the refinement subject shares with it.
    store.record_scene_observations(event["id"], [observation(t, "tracking:T", source="tracking") for t in (0, 3)])
    current = store.scene_incident(event_id=event["id"])
    assert len(current["scene_objects"]) == 2
    counts = store.scene_association_counts()
    assert counts["refused_off_track_attempts"] >= 1 and counts["refused_off_track_pairs"] == 1
    report = store.scene_subject_audit(current["id"])
    assert report["same_instant"] == [] and report["off_track"] == []


def test_untrusted_live_sighting_beside_a_tracked_person_stays_its_own_subject(tmp_path):
    # The join check no longer compares a live box with a main box at one
    # stamp. What keeps this pair apart is the continuation rule, which does:
    # the tracked person was where the live box is half a second before and
    # after, and is seen elsewhere at the live box's stamp. Without that one
    # sighting the live box continues the tracked subject. A continuation
    # rule that tells the clocks apart needs a replacement that keeps this.
    store = EventStore(tmp_path)
    event = add(store, [observation(3, "recorded:R", 70)])
    tracked_person = [observation(second, f"tracking:{event['id']}:run:1", x, source="tracking")
                      for second, x in ((3, 70), (3.5, 70), (4, 70), (4.5, 70), (5, 40), (5.5, 70), (6, 70))]
    live = observation(5, None, 70, "live_fast_path", frame_geometry_trusted=False)
    del live["scene_track_key"]
    store.update_object_tracking(event["id"], {"state": "complete", "scene_observations": tracked_person})
    store.record_scene_observations(event["id"], [live])
    current = store.scene_incident(event_id=event["id"])
    assert sorted(len(item["observations"]) for item in current["scene_objects"]) == [1, 8]
    assert store.scene_association_counts()["joined"] == 0
    # Replay and a later pass over the finished event leave them apart.
    store.update_object_tracking(event["id"], {"state": "complete", "scene_observations": tracked_person})
    store.record_scene_observations(event["id"], [live])
    assert sorted(len(item["observations"]) for item in store.scene_incident(event_id=event["id"])["scene_objects"]) == [1, 8]


def live(second, x=10, trusted=False, source="live_fast_path", **extra):
    """A keyless live-check sighting on the live stream's clock."""
    item = observation(second, None, x, source, frame_geometry_trusted=trusted, **extra)
    del item["scene_track_key"], item["recording_path"]
    return item


def subject_sizes(store, event):
    return sorted(len(item["observations"]) for item in store.scene_incident(event_id=event["id"])["scene_objects"])


@pytest.mark.parametrize("jump,refusal", [(2, "same_instant"), (1.25, "off_track")])
def test_a_refinement_key_that_jumps_away_from_the_track_does_not_take_the_track_subject(tmp_path, jump, refusal):
    # The key's first sighting is on the track; its next one is where the
    # track was not, in a tracked frame or between two tracked frames. It is
    # judged as if it had no key, and replay leaves it there.
    store = EventStore(tmp_path)
    event = add(store, [observation(-30, "recorded:seed", 80)])
    store.record_scene_observations(event["id"], [observation(t / 2, "tracking:T", source="tracking") for t in range(7)])
    refinement = [observation(0.25, "recorded:R"), observation(jump, "recorded:R", 70)]
    store.record_scene_observations(event["id"], refinement)
    current = store.scene_incident(event_id=event["id"])
    assert subject_sizes(store, event) == [1, 1, 8]
    report = store.scene_subject_audit(current["id"])
    assert report["same_instant"] == [] and report["off_track"] == []
    assert store.scene_association_counts()[f"refused_assignment_{refusal}_attempts"] == 1
    # The alias stays with the subject that holds the key's first sighting.
    with store._connect() as conn:
        track_subject = conn.execute("select object_id from scene_track_aliases where track_key like '%tracking:T'").fetchone()[0]
    assert subject_of(store, "recorded:R") == track_subject
    store.record_scene_observations(event["id"], refinement)
    assert subject_sizes(store, event) == [1, 1, 8]
    assert store.scene_subject_audit(current["id"])["same_instant"] == []


@pytest.mark.parametrize("key", ["recorded:N", "recorded:B"])
def test_a_vetoed_candidate_leaves_the_continuation_to_the_other(tmp_path, key):
    # Two subjects were where the new sighting is; one of them holds a track
    # that was elsewhere then. That one cannot take it, so it is not
    # ambiguous between the two. With that subject's key, the alias and the
    # continuation propose it twice; it is judged and counted once.
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 40)])
    other = [sighting(0.3, key="7:recorded:A", subject="a"), sighting(0.8, key="7:recorded:A", subject="a")]
    off = track([(0, 70), (1, 70)], subject="b") + [sighting(0.45, key="7:recorded:B", subject="b"),
                                                     sighting(0.55, key="7:recorded:B", subject="b")]
    with store._connect() as conn:
        stored_subject(conn, event, other), stored_subject(conn, event, off)
        conn.execute("insert into scene_track_aliases select episode_id,?,'b' from scene_objects where id='b'",
                     (f"{event['id']}:recorded:B",))
    store.record_scene_observations(event["id"], [observation(0.5, key)])
    with store._connect() as conn:
        assert conn.execute("select object_id from scene_observations where captured_epoch=?",
                            (BASE + 0.5,)).fetchone()[0] == "a"
    assert store.scene_association_counts()["refused_assignment_off_track_attempts"] == 1


def test_untrusted_live_sighting_is_not_the_place_a_demand_track_begins_from(tmp_path):
    # The live check saw someone at a doorway; a track stored on demand begins
    # there 38.5 s earlier and walks off. The demand rule's 45 s of direct
    # evidence (slice 1b) no longer reaches an untrusted live place.
    store = EventStore(tmp_path)
    event = add(store, [live(40, 10)])
    walker = [observation(1.5 + t / 2, "tracking:T", 10 + 3 * t, source="tracking") for t in range(10)]
    store.record_scene_observations(event["id"], walker, activity=False)
    assert subject_sizes(store, event) == [1, 10]


def test_untrusted_live_sighting_is_not_the_place_a_subject_is_extended_from(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(0, "recorded:A"), observation(1, "recorded:A")])
    # Within the direct window it may attach to the subject seen there.
    store.record_scene_observations(event["id"], [live(2, 14)])
    assert subject_sizes(store, event) == [3]
    # Carried on from the live box at the speed since the subject's last main
    # sighting, it would be here 4 s later. The main recording says it stood still.
    store.record_scene_observations(event["id"], [observation(6, "recorded:B", 30)])
    assert subject_sizes(store, event) == [1, 3]


def test_untrusted_live_sighting_never_hides_where_the_main_recording_saw_the_subject(tmp_path):
    # Stamped on another clock and placed in a frame whose geometry is not
    # known to match, a live box of the subject away from the new sighting
    # does not make that subject somewhere else.
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 40)])
    seen = [sighting(4.5, 70, key="7:recorded:A"), sighting(5.5, 70, key="7:recorded:A"),
            sighting(5, 40, key="", source="live_fast_path", frame_geometry_trusted=False)]
    with store._connect() as conn:
        stored_subject(conn, event, seen)
    store.record_scene_observations(event["id"], [observation(5, "recorded:B", 70)])
    assert subject_of(store, "recorded:B") == "a"


def test_untrusted_live_sighting_stays_out_of_a_person_who_also_has_live_sightings_there(tmp_path):
    # The T08 shape: the person's subject holds untrusted live sightings of
    # its own just before and after, where the new live box is; its main
    # recording puts it elsewhere at that stamp. Two subjects, as before the
    # continuation told the clocks apart. Both the main sighting in the frame
    # (still compared with an untrusted live one) and the nearest place
    # (that same sighting, stamped in the frame) say so.
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 10)])
    person = track([(3, 70), (3.5, 70), (4, 70), (4.5, 70), (5, 40), (5.5, 70), (6, 70)])
    person += [sighting(t, 70, key="", source="live_fast_path", frame_geometry_trusted=False) for t in (4.6, 5.4)]
    with store._connect() as conn:
        stored_subject(conn, event, person)
    store.record_scene_observations(event["id"], [live(5, 70)])
    assert subject_sizes(store, event) == [1, 1, 9]


def test_untrusted_live_sighting_does_not_carry_a_main_subject_past_the_direct_window(tmp_path):
    # The live box may attach to the subject the main recording saw 1.5 s
    # earlier, but it is not that subject's place for a main sighting 1.5 s
    # later: the main recording last saw the subject 3 s before that.
    store = EventStore(tmp_path)
    event = add(store, [observation(1, "recorded:A", 12)])
    store.record_scene_observations(event["id"], [live(2.5, 12)])
    assert subject_sizes(store, event) == [2]
    store.record_scene_observations(event["id"], [observation(4, "recorded:B", 12)])
    assert subject_sizes(store, event) == [1, 2]


def test_untrusted_live_sighting_does_not_link_a_glimpse_to_a_track(tmp_path):
    # A glimpse, a live box 1.8 s later, and a track starting 0.3 s after
    # that, all in one place: the glimpse and the track meet only through
    # the live box, so they stay two subjects.
    store = EventStore(tmp_path)
    event = add(store, [observation(8.2, "recorded:G", 10)])
    store.record_scene_observations(event["id"], [live(10, 10)])
    store.record_scene_observations(event["id"], [
        observation(10.3 + t / 2, f"tracking:{event['id']}:run:1", 10, source="tracking") for t in range(6)])
    subjects = store.scene_incident(event_id=event["id"])["scene_objects"]
    assert len(subjects) == 2
    assert not any({"recorded_main", "tracking"} <= {o["frame_source"] for o in item["observations"]}
                   for item in subjects)


def test_untrusted_live_sightings_of_one_object_follow_each_other_along_its_path(tmp_path):
    # Live against live is one image space, whatever its geometry against
    # the main recording: the live check's later box continues the object's
    # path from its earlier ones, 3 s on.
    store = EventStore(tmp_path)
    event = add(store, [live(0, 10), live(0.5, 13), live(1, 16)])
    assert subject_sizes(store, event) == [3]
    store.record_scene_observations(event["id"], [live(4, 34)])
    assert subject_sizes(store, event) == [4]


def test_main_sighting_in_the_frame_keeps_an_untrusted_live_box_off_a_track_whose_class_flickers(tmp_path):
    # In the one tracked frame at the live stamp the car is labelled a truck,
    # elsewhere. Only the main sighting of that frame, read against the
    # untrusted live box despite the clocks (same_frame_evidence), shows the
    # car was not where the box is; the car's places before and after are.
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 10)])
    key = f"tracking:{event['id']}:run:1"
    car = [observation(second, key, x, source="tracking", label="car")
           for second, x in ((3, 70), (3.5, 70), (4, 70), (4.5, 70), (5.5, 70), (6, 70))]
    car.append(observation(5, key, 40, source="tracking", label="truck"))
    store.record_scene_observations(event["id"], car)
    store.record_scene_observations(event["id"], [live(5, 70, label="car")])
    assert subject_sizes(store, event) == [1, 1, 7]


@pytest.mark.parametrize("activity", [True, False])
def test_untrusted_live_boxes_chained_less_than_two_seconds_apart_do_not_lengthen_a_main_subject(tmp_path, activity):
    # Owner's decision: the 2 s window caps the subject's span too. The first
    # live box is 1.9 s from a main sighting and attaches; the later ones are
    # only near each other, so they make a subject of their own.
    store = EventStore(tmp_path)
    event = add(store, [observation(0, "recorded:A", 10), observation(0.5, "recorded:A", 10)])
    for second, x in ((2.4, 11), (4.3, 12), (6.2, 13), (8.1, 14)):
        store.record_scene_observations(event["id"], [live(second, x)], activity=activity)
    subjects = store.scene_incident(event_id=event["id"])["scene_objects"]
    assert sorted(sorted(o["frame_source"] for o in item["observations"]) for item in subjects) == [
        ["live_fast_path", "live_fast_path", "live_fast_path"],
        ["live_fast_path", "recorded_main", "recorded_main"]]


def test_live_sightings_on_a_camera_with_untrusted_geometry_keep_todays_subject_count(tmp_path):
    # Owner's decision (question 1, option a): an untrusted live sighting may
    # attach by place within the direct window, in either arrival order. Two
    # people, each seen first by the live check, then by refinement, then by
    # the live check again: two subjects, each holding its live sightings.
    store = EventStore(tmp_path)
    event = add(store, [live(5, 10), live(5.3, 70)])
    store.record_scene_observations(event["id"], [
        observation(4.6, "recorded:A", 10), observation(5.1, "recorded:A", 11), observation(5.6, "recorded:A", 12),
        observation(4.7, "recorded:B", 70), observation(5.2, "recorded:B", 70), observation(5.7, "recorded:B", 70)])
    store.record_scene_observations(event["id"], [live(6.1, 13)])
    store.record_scene_observations(event["id"], [live(6.4, 71, source="live_discovery")])
    subjects = store.scene_incident(event_id=event["id"])["scene_objects"]
    assert sorted(sorted(o["frame_source"] for o in item["observations"]) for item in subjects) == [
        ["live_discovery", "live_fast_path", "recorded_main", "recorded_main", "recorded_main"],
        ["live_fast_path", "live_fast_path", "recorded_main", "recorded_main", "recorded_main"]]


def test_finished_track_does_not_take_a_subject_that_is_off_another_of_its_tracks(tmp_path):
    # The join of a subject a track explains is refused like any other: the
    # track's subject also holds a second track, which was elsewhere then.
    store = EventStore(tmp_path)
    event = add(store, [observation(0.3, "recorded:C")])
    first, second = f"tracking:{event['id']}:run:1", f"tracking:{event['id']}:other:1"
    stored = [observation(-6, first, source="tracking"), observation(-5, first, source="tracking"),
              observation(-4.5, second, source="tracking")]
    store.update_object_tracking(event["id"], {"state": "running", "scene_observations": stored})
    stored += [observation(-0.5, second, 70, source="tracking"), observation(0.9, second, 70, source="tracking")]
    stored += [observation(t, first, source="tracking") for t in (-3, -1.6, 0.0, 0.2, 0.4, 0.6)]
    store.update_object_tracking(event["id"], {"state": "complete", "scene_observations": stored})
    assert sorted(len(item["observations"]) for item in store.scene_incident(event_id=event["id"])["scene_objects"]) == [1, 11]
    counts = store.scene_association_counts()
    assert (counts["joined"], counts["refused_off_track_pairs"]) == (0, 1)


def stored_subject(conn, event, sightings):
    """Store one subject's sightings as given, past the rules that would group them."""
    episode = conn.execute("select episode_id from scene_observations where event_id=?", (event["id"],)).fetchone()[0]
    conn.execute("insert into scene_objects(id,episode_id) values(?,?)", (sightings[0].subject, episode))
    conn.executemany(
        "insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,track_key,"
        "payload_json,snapshot_path,recording_path) values(?,?,?,?,?,?,?,?,'','')",
        [(item.id, event["id"], episode, item.subject, item.camera, item.epoch, item.key, json.dumps(item.payload))
         for item in sightings])
    return sightings


def test_shared_frames_judge_an_unchanged_refusal_once_but_count_each_attempt(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = add(store, [observation(-5)])
    incident = store.scene_incident(event_id=event["id"])
    calls = []
    original = store._scene_join_sides

    def sides(conn, a, b):
        calls.append((a, b))
        return original(conn, a, b)

    monkeypatch.setattr(store, "_scene_join_sides", sides)
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        for subject in ("a", "b"):
            shared = [sighting(t, subject=subject, source_observation_id=f"frame-{t}") for t in range(12)]
            stored_subject(conn, event, [*shared, sighting(13, 10 if subject == "a" else 70, subject=subject)])
        store._scene_merge_shared_objects(conn, incident["id"])
    counts = store.scene_association_counts()
    assert counts["refused_same_instant_attempts"] == 12
    assert counts["refused_same_instant_pairs"] == 1
    assert calls == [("a", "b")]


def test_shared_frame_reconsiders_a_refusal_after_subject_changes(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(-5)])
    incident = store.scene_incident(event_id=event["id"])
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        # A is off B's path at 0.5. C supplies an actual tracked point there.
        stored_subject(conn, event, [sighting(.5, subject="a"),
                                     sighting(1.5, subject="a", source_observation_id="ab"),
                                     sighting(1.7, subject="a", source_observation_id="ab2")])
        stored_subject(conn, event, [sighting(t, 70, subject="b", key=TRACK, source="tracking") for t in (0, 1)] + [
            sighting(1.5, subject="b", source_observation_id="ab"),
            sighting(1.6, subject="b", source_observation_id="bc"),
            sighting(1.7, subject="b", source_observation_id="ab2")])
        stored_subject(conn, event, [sighting(.5, subject="c", key=TRACK, source="tracking"),
                                     sighting(1.6, subject="c", source_observation_id="bc")])
        store._scene_merge_shared_objects(conn, incident["id"])
        assert conn.execute("select count(*) from scene_observations where object_id='a'").fetchone()[0] == 10
    counts = store.scene_association_counts()
    assert counts["refused_off_track_attempts"] == 1 and counts["joined"] == 2


def test_shared_frame_first_owner_can_receive_sightings_again_after_being_emptied(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(-5)])
    incident = store.scene_incident(event_id=event["id"])
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        # Keep the original anchor for X, even after Y moves all of A to B.
        stored_subject(conn, event, [sighting(0, subject="a", source_observation_id="x"),
                                     sighting(2, subject="a", source_observation_id="y"),
                                     sighting(4, subject="a", source_observation_id="z")])
        stored_subject(conn, event, [sighting(1, subject="b", source_observation_id="y")])
        stored_subject(conn, event, [sighting(3, subject="c", source_observation_id="x")])
        stored_subject(conn, event, [sighting(5, subject="d", source_observation_id="z")])
        store._scene_merge_shared_objects(conn, incident["id"])
        owners = conn.execute("select object_id from scene_observations where captured_epoch>=? "
                              "order by captured_epoch", (BASE,))
        assert [row[0] for row in owners] == ["b", "b", "b", "a", "b", "b"]


@pytest.mark.parametrize("left,right,verdict", [
    # Spans a reach apart on each side of the window: nothing can disagree.
    ([(0, 10), (5, 10)], [(7, 70), (9, 70)], ""),
    # One instant where the spans meet.
    ([(-50, 10), (5, 10)], [(5, 70), (60, 70)], gate.SAME_INSTANT),
    # The bracketing samples lie on the window's upper and lower edge.
    ([(-50, 10), (5, 70)], "track:4,6,60", gate.OFF_TRACK),
    ([(5, 70), (50, 10)], "track:-60,4,6", gate.OFF_TRACK),
    # Just beyond the reach on one side: not bracketed, in the window or out of it.
    ([(-50, 10), (5, 70)], "track:3.9,6,60", ""),
])
def test_join_reads_enough_of_each_subject_to_match_a_full_comparison(tmp_path, left, right, verdict):
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 40)])
    if isinstance(right, str):
        right = track([(float(second), 10) for second in right.split(":")[1].split(",")], subject="b")
    else:
        right = [sighting(second, x, subject="b", key="7:recorded:S") for second, x in right]
    left = [sighting(second, x) for second, x in left]
    with store._connect() as conn:
        stored_subject(conn, event, left), stored_subject(conn, event, right)
        for sides in (store._scene_join_sides(conn, "a", "b"), store._scene_join_sides(conn, "b", "a")):
            assert len(sides[0]) + len(sides[1]) < len(left) + len(right)
            assert gate.join_verdict(*sides) == gate.join_verdict(left, right) == verdict
        assert store._scene_join_subjects(conn, "a", "b") is (not verdict)


@pytest.mark.parametrize("count", [256, 257])
def test_join_compares_the_last_sighting_even_when_an_overlap_is_large(tmp_path, count):
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 40)])
    left = [sighting(i * .03125 + .0000003, subject="a", note=f"α\0{i}") for i in range(count)]
    right = [sighting(i * .03125 + .0000003, x, subject="b", key="7:recorded:S")
             for i, x in [(0, 10), (count - 1, 70)]]
    with store._connect() as conn:
        stored_subject(conn, event, left)
        stored_subject(conn, event, right)
        a, b = store._scene_join_sides(conn, "a", "b")
        assert [(row.id, row.epoch, row.payload) for row in a] == [(row.id, row.epoch, row.payload) for row in left]
        assert gate.join_verdict(a, b) == gate.SAME_INSTANT
        assert not store._scene_join_subjects(conn, "a", "b")


def test_continuation_batches_boxes_but_rechecks_ownership_and_gaps(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 40)])
    with store._connect() as conn:
        for i in range(12):
            stored_subject(conn, event, [sighting(1, 70 if i else 10, subject=str(i), key=f"7:recorded:{i}")])
        stored_subject(conn, event, [sighting(-80, subject="earlier")])
        episode = conn.execute("select episode_id from scene_objects where id='0'").fetchone()[0]
        reads = []
        execute = conn.execute

        def count(sql, *args):
            if "payload_json" in sql:
                reads.append(sql)
            return execute(sql, *args)

        conn.execute = count
        boxes = {}

        def judge(gaps=()):
            return store._scene_continued_subject(conn, episode, observation(1.5), BASE + 1.5, activity=True,
                                                  camera="gate", payloads=boxes, gaps=gaps, inferred=False)

        assert judge() == "0"
        assert len(reads) < 6
        assert store._scene_join_subjects(conn, "earlier", "0")
        assert judge() == "earlier"
        assert judge([BASE + 1.25]) is None


def test_join_compares_a_subject_on_two_cameras_camera_by_camera(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 40)])
    # Seen on one camera for a while and once on another, where the other subject's track was elsewhere.
    left = [sighting(second, 10) for second in (0, 1, 2)] + [sighting(50, 10, camera="yard")]
    right = track([(1, 70), (49.5, 70), (50.5, 70)], subject="b", camera="yard")
    elsewhere = [sighting(50, 70, subject="c", key="7:recorded:S")]
    with store._connect() as conn:
        for subject in (left, right, elsewhere):
            stored_subject(conn, event, subject)
        assert gate.join_verdict(*store._scene_join_sides(conn, "a", "b")) == gate.join_verdict(left, right) == gate.OFF_TRACK
        # Boxes apart at one instant on different cameras are no conflict.
        assert gate.join_verdict(*store._scene_join_sides(conn, "c", "a")) == gate.join_verdict(elsewhere, left) == ""
        assert store._scene_join_subjects(conn, "a", "b") is False and store._scene_join_subjects(conn, "a", "c") is True


def test_refused_pairs_are_counted_once_until_the_bounded_memory_starts_again(tmp_path, monkeypatch):
    monkeypatch.setattr(scenes, "JOIN_REFUSED_PAIRS_MAX", 2)
    store = EventStore(tmp_path)
    for attempt, pair in enumerate((("a", "b"), ("b", "a"), ("a", "c"), ("a", "b"), ("a", "d"), ("a", "b"))):
        store._scene_count_join(*pair, gate.SAME_INSTANT)
    counts = store.scene_association_counts()
    # The third distinct pair empties the memory, so the first is counted again.
    assert (counts["refused_same_instant_attempts"], counts["refused_same_instant_pairs"],
            counts["refused_pair_resets"]) == (6, 4, 1)
    store._scene_count_join("a", "b", "")
    assert store.scene_association_counts()["joined"] == 1


def test_locked_subject_is_refused_and_counted(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(0, "recorded:L", 10), observation(9, "recorded:R", 70)])
    current = store.scene_incident(event_id=event["id"])
    assert len(current["scene_objects"]) == 2
    held, other = subject_of(store, "recorded:L"), subject_of(store, "recorded:R")
    store.correct_scene_incident(current["id"], current["revision"],
                                 {"operation": "label", "object_id": held, "label": "dog"})
    assert join(store, other, held) is False and join(store, held, other) is False
    counts = store.scene_association_counts()
    assert (counts["refused_locked_attempts"], counts["refused_locked_pairs"]) == (2, 1)
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2


def test_audit_reports_what_alias_assignment_still_lets_in(tmp_path):
    # Assignment by alias is not gated yet: a refinement key that jumps to
    # another object, and a track of the first, end in one subject.
    store = EventStore(tmp_path)
    event = add(store, [observation(0), observation(1.5, x=70), observation(2, x=70)])
    store.record_scene_observations(event["id"], [observation(t, "tracking:T", source="tracking") for t in (0, 1, 2)])
    current = store.scene_incident(event_id=event["id"])
    assert len(current["scene_objects"]) == 1
    report = store.scene_subject_audit(current["id"])
    assert [(entry["epoch"], entry["overlap"]) for entry in report["same_instant"]] == [(BASE + 2, 0.0)]
    assert [(entry["epoch"], entry["overlap"]) for entry in report["off_track"]] == [(BASE + 1.5, 0.0)]
    # An operator's correction takes the subject out of the audit.
    store.correct_scene_incident(current["id"], current["revision"], {
        "operation": "label", "object_id": current["scene_objects"][0]["id"], "label": "dog"})
    assert store.scene_subject_audit(current["id"])["subjects"] == 0


def test_status_shows_only_the_allowlisted_join_counts():
    class Store:
        def scene_association_counts(self):
            return {"joined": 3, "refused_locked_attempts": 0, "refused_same_instant_attempts": 7,
                    "refused_same_instant_pairs": 2, "refused_off_track_attempts": True,
                    "object_id": "object-secret"}

    snapshot = _database_snapshot({}, None, Store())
    assert snapshot["scene_association"] == {
        "joined": 3, "refused_locked_attempts": 0, "refused_locked_pairs": None,
        "refused_same_instant_attempts": 7, "refused_same_instant_pairs": 2,
        "refused_off_track_attempts": None, "refused_off_track_pairs": None, "refused_pair_resets": None,
        "refused_assignment_same_instant_attempts": None, "refused_assignment_off_track_attempts": None,
        "refused_move_locked_attempts": None, "alert_drain_failures": None,
        **dict.fromkeys(scenes.REPAIR_COUNTERS + scenes.REPAIR_GAUGES + scenes.REPAIR_SETTINGS)}
    assert _database_snapshot({}, None, object())["scene_association"] == {}


# Membership is scene_observations.object_id; scene_track_aliases decides
# where the next sighting of a key goes. These two tests are a tripwire, not a
# guarantee: they read SQL text in string literals, so a statement built at
# run time, or a new spelling of one, passes unseen. They make a new writer
# show up in review, and the sets below name who may write. The operator's
# associate and separate go through the join and move primitives; the
# incident split (path 13) still writes its own statements.
MEMBERSHIP_WRITERS = {
    ("event_store/scenes.py", "_scene_join_subjects"),
    ("event_store/scenes.py", "_scene_move_sightings_many"),
    ("event_store/scenes.py", "_scene_project"),
    ("event_store/scenes.py", "correct_scene_incident"),  # the incident split
}
ALIAS_WRITERS = {
    ("event_store/scenes.py", "<module>"),  # JOIN_SUBJECT_ALIASES_SQL, run by the join
    ("event_store/scenes.py", "_scene_rebuild_key_aliases"),
    ("event_store/scenes.py", "_scene_project"),
    ("event_store/scenes.py", "correct_scene_incident"),  # the incident split
}
_INSERT = r"(?:insert\s+(?:or\s+\w+\s+)?|replace\s+)into\s+"
_UPDATE = r"update\s+(?:or\s+\w+\s+)?"
MEMBERSHIP_WRITE = re.compile(
    _UPDATE + r"scene_observations\b(?:\s+as\s+\w+)?\s+set\b(?:(?!\bwhere\b)[^;])*?\bobject_id\s*="
    r"|" + _INSERT + r"scene_observations\b",
    re.IGNORECASE)
ALIAS_WRITE = re.compile(
    _UPDATE + r"scene_track_aliases\b|" + _INSERT + r"scene_track_aliases\b|delete\s+from\s+scene_track_aliases\b",
    re.IGNORECASE)


def _sql_text(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value for part in node.values
                       if isinstance(part, ast.Constant) and isinstance(part.value, str))
    return ""


def _writers(root, statement):
    writers = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def visit(node, owner):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # The method, not a helper nested inside it.
                owner = owner if owner != "<module>" else node.name
            if statement.search(_sql_text(node)):
                writers.add((path.relative_to(root).as_posix(), owner))
            for child in ast.iter_child_nodes(node):
                visit(child, owner)

        visit(tree, "<module>")
    return writers


def test_only_the_named_functions_write_subject_membership():
    app = Path(scenes.__file__).resolve().parents[1]
    assert _writers(app, MEMBERSHIP_WRITE) == MEMBERSHIP_WRITERS


def test_only_the_named_functions_write_track_aliases():
    app = Path(scenes.__file__).resolve().parents[1]
    assert _writers(app, ALIAS_WRITE) == ALIAS_WRITERS


def test_writer_scan_finds_split_formatted_and_aliased_statements(tmp_path):
    (tmp_path / "rogue.py").write_text(
        "ALIASES = 'delete from scene_track_aliases where object_id=?'\n"
        "def move(conn):\n"
        "    def inner():\n"
        "        conn.execute('update scene_observations set snapshot_path=?,'\n"
        "                     'object_id=? where id=?')\n"
        "    inner()\n"
        "def read(conn):\n"
        "    conn.execute('select object_id from scene_observations where object_id=?')\n"
        "    conn.execute('update scene_observations set snapshot_path=? where object_id=?')\n"
        "    conn.execute('select object_id from scene_track_aliases where track_key=?')\n"
        "def store(conn, extra):\n"
        "    conn.execute(f'insert or ignore into scene_observations(id{extra}) values(?)')\n"
        "def renamed(conn):\n"
        "    conn.execute('UPDATE scene_observations AS o SET object_id=? WHERE o.id=?')\n"
        "def replaced(conn):\n"
        "    conn.execute('replace into scene_observations(id) values(?)')\n"
        "    conn.execute('replace into scene_track_aliases values(?,?,?)')\n"
        "def repointed(conn):\n"
        "    conn.execute('update or ignore scene_track_aliases set object_id=?')\n",
        encoding="utf-8")
    assert _writers(tmp_path, MEMBERSHIP_WRITE) == {
        ("rogue.py", "move"), ("rogue.py", "store"), ("rogue.py", "renamed"), ("rogue.py", "replaced")}
    assert _writers(tmp_path, ALIAS_WRITE) == {
        ("rogue.py", "<module>"), ("rogue.py", "replaced"), ("rogue.py", "repointed")}


@pytest.mark.parametrize("activity", [True, False])
def test_untrusted_live_is_not_inferred_onto_a_main_subject(tmp_path, activity):
    """An untrusted live box joins a main subject only within the direct window (I3a)."""
    store = EventStore(tmp_path)
    event = add(store, [observation(-300, "recorded:seed", 80)])
    # A main track that stood still at x=10 for 2 s, then ended.
    store.record_scene_observations(
        event["id"], [observation(t / 2, "tracking:T", 10, source="tracking") for t in range(5)])
    # 4 s later an untrusted live box where it stood: rest (eager) or the 45 s
    # demand window would otherwise take it into the track's subject.
    store.record_scene_observations(event["id"], [live(6.0, 10)], activity=activity)
    assert subject_sizes(store, event) == [1, 1, 5]
