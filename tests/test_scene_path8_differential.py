"""Slice 4: path 8 bounded to the finishing event against path 8 as it was (unbounded), on the same stored states.

The bounded path never joins what the unbounded one left alone. It misses a
join only for a subject with a sighting outside path 8's reach of the
finishing event's tracked span (the repair places those later when their
sightings lie on one subject's tracks).
"""
import bisect
import json
import random

from survng.app.event_store import EventStore
from survng.app.event_store.scenes import (
    EXPLAINED_END_SECONDS,
    EXPLAINED_MAIN_SOURCES,
    EXPLAINED_OTHER_SECONDS,
    EXPLAINED_RIVAL_OVERLAP,
    EXPLAINED_VEHICLE_LABELS,
    EXPLAINED_VEHICLE_SECONDS,
    LIVE_COVER_SECONDS,
    SUBJECT_SAME_FRAME_SECONDS,
    _box_between,
    _kin,
    _live_near,
    _overlap,
    _place,
    _single,
    _tracking_pass,
)
from tests.test_scene_repair import BASE, add, obs, query


def unbounded_path_8(store, conn, episode_id, event_id):
    """``_scene_absorb_explained_subjects`` at 72b6c76c: every tracked sample of each subject is read."""
    self = store
    tracked = {row[0] for row in conn.execute(
        "select distinct o.object_id from scene_observations o join scene_objects s on s.id=o.object_id "
        "where o.episode_id=? and o.event_id=? and o.track_key like '%:tracking:%' "
        "and s.association_locked=0 and s.label_override is null", (episode_id, event_id))}
    if not tracked:
        return False
    tracks = {}
    for object_id in tracked:
        rows = conn.execute(
            "select captured_epoch,payload_json from scene_observations where object_id=? "
            "and track_key like '%:tracking:%' order by captured_epoch",
            (object_id,)).fetchall()
        if len(rows) >= 2:
            tracks[object_id] = [(row[0], json.loads(row[1])) for row in rows]
    if not tracks:
        return False
    low = min(track[0][0] for track in tracks.values()) - EXPLAINED_OTHER_SECONDS
    high = max(track[-1][0] for track in tracks.values()) + EXPLAINED_OTHER_SECONDS
    rows = conn.execute(
        "select o.id,o.object_id,o.captured_epoch,o.track_key,o.payload_json,s.association_locked,s.label_override "
        "from scene_observations o join scene_objects s on s.id=o.object_id "
        "where o.episode_id=? and o.captured_epoch between ? and ?", (episode_id, low, high)).fetchall()
    sightings = [(row["id"], row["object_id"], row["captured_epoch"], row["track_key"],
                  json.loads(row["payload_json"]), bool(row["association_locked"] or row["label_override"] is not None))
                 for row in rows]
    candidates = {}
    for observation_id, object_id, captured, track_key, item, corrected in sightings:
        if object_id not in tracks:
            candidates.setdefault(object_id, []).append((captured, track_key, item, corrected, observation_id))
    # Every detection by frame, whichever pass reported it.
    frame_epochs = sorted((captured, index) for index, (_, _, captured, _, _, _) in enumerate(sightings))

    def in_frame(captured):
        start = bisect.bisect_left(frame_epochs, (captured - SUBJECT_SAME_FRAME_SECONDS, -1))
        for epoch, index in frame_epochs[start:]:
            if epoch > captured + SUBJECT_SAME_FRAME_SECONDS:
                break
            yield sightings[index]

    # The geometry is shared with the repair (scene_association.py).
    kin, place, tracking_pass = _kin, _place, _tracking_pass

    def alone(object_id, subject, frame_epoch, track_item):
        # Any other detection of the tracking pass near the track there.
        for _, other_id, _, other_key, other, _ in in_frame(frame_epoch):
            if (other_id in (object_id, subject) or not tracking_pass(other_key, other)
                    or not kin(track_item.get("label"), other.get("label"))):
                continue
            if _overlap(other, track_item) >= EXPLAINED_RIVAL_OVERLAP:
                return False
        return True

    def single(observation_id, captured, track_key, item):
        return _single(observation_id, track_key, item,
                       ((other_id, other_key, other) for other_id, _, _, other_key, other, _ in in_frame(captured)))

    def explains(object_id, track, subject, seen):
        label = track[0][1].get("label")
        reach = EXPLAINED_VEHICLE_SECONDS if label in EXPLAINED_VEHICLE_LABELS else EXPLAINED_OTHER_SECONDS
        times = [epoch for epoch, _ in track]
        judged = 0
        for captured, track_key, item, corrected, observation_id in seen:
            if corrected or ":tracking:" in str(track_key or "") or item.get("label") != label:
                return False
            if item.get("frame_source") not in EXPLAINED_MAIN_SOURCES:
                # A live sighting goes along only when it is near the
                # track around its time, allowing for the live clock.
                index = bisect.bisect_left(times, captured - LIVE_COVER_SECONDS)
                if not any(abs(epoch - captured) <= LIVE_COVER_SECONDS and _live_near(item, entry)
                           for epoch, entry in track[index:index + 64]):
                    return False
                continue
            judged += 1
            if not single(observation_id, captured, track_key, item):
                return False
            index = bisect.bisect_left(times, captured - SUBJECT_SAME_FRAME_SECONDS)
            same = [entry for entry in track[index:] if abs(entry[0] - captured) <= SUBJECT_SAME_FRAME_SECONDS]
            if same:
                # The tracking pass reports an object once a frame: its
                # other detection in that frame is another object.
                if tracking_pass(track_key, item):
                    return False
                # Seen in a tracked frame: there, and nowhere else.
                if not all(place(item, entry[1]) for entry in same):
                    return False
                if not alone(object_id, subject, same[0][0], same[0][1]):
                    return False
                continue
            before = track[index - 1] if index > 0 else None
            after = track[index] if index < len(track) else None
            if before is not None and after is not None:
                if captured - before[0] > reach or after[0] - captured > reach:
                    return False
                expected = _box_between(before[1], after[1], (captured - before[0]) / (after[0] - before[0]))
                frames = (before, after)
            else:
                edge = before or after
                if edge is None or abs(edge[0] - captured) > EXPLAINED_END_SECONDS:
                    return False
                expected, frames = edge[1], (edge,)
            if expected is None or not place(item, expected):
                return False
            if not all(alone(object_id, subject, epoch, frame_item) for epoch, frame_item in frames):
                return False
        return judged > 0

    joined = False
    for subject, seen in candidates.items():
        main = [entry[0] for entry in seen if entry[2].get("frame_source") in EXPLAINED_MAIN_SOURCES]
        if not main:
            continue
        fits = [object_id for object_id, track in tracks.items()
                if track[0][0] - EXPLAINED_END_SECONDS <= min(main)
                and max(main) <= track[-1][0] + EXPLAINED_END_SECONDS
                and explains(object_id, track, subject, seen)]
        if len(fits) != 1:
            continue
        # Every sighting of the subject, not only those in this window.
        total = conn.execute("select count(*) from scene_observations where object_id=?", (subject,)).fetchone()[0]
        if total != len(seen):
            continue
        # A later sighting under the subject's own key follows it, as it
        # would have before: that pass named them one object.
        joined = self._scene_join_subjects(conn, fits[0], subject) or joined
    return joined


def build(tmp_path, seed):
    """Two to four events of one episode, tracks in up to three lanes and candidate subjects about them (diff_p8.py)."""
    rng = random.Random(seed)
    store = EventStore(tmp_path)
    count = rng.randint(2, 4)
    events = [add(store, [obs(-200 - index, "recorded:Z", 90)], created=BASE - 200 - index) for index in range(count)]
    episode = query(store, "select episode_id from scene_observations where event_id=?", (events[0]["id"],))[0][0]
    assert {query(store, "select episode_id from scene_observations where event_id=?", (event["id"],))[0][0]
            for event in events} == {episode}
    rows = []

    def put(subject, event, second, key, x, source=None, **extra):
        source = source or ("tracking" if ":tracking:" in key else "recorded_main")
        item = obs(second, key or None, x, source=source, **extra)
        rows.append((subject, (f"o{len(rows) + 1:05d}", event["id"], episode, subject, BASE + second,
                               f"{event['id']}:{key}" if key else "", json.dumps(item))))
    lanes = [(10, rng.choice([0, 1, 2])), (60, rng.choice([0, -1, -2])), (35, 0)]
    starts = sorted(rng.uniform(0, 30) for _ in events)
    for index, event in enumerate(events):
        start = round(starts[index], 2)
        end = round(start + rng.uniform(2, 8), 2)
        for lane, (x0, speed) in enumerate(lanes[:rng.randint(1, 3)]):
            subject = f"T{lane}" if rng.random() < .8 else f"T{lane}e{index}"
            second = start
            while second <= end:
                put(subject, event, round(second, 2), f"tracking:{event['id']}:run:{lane}", round(x0 + speed * second, 1),
                    label="car" if (lane == 1 and rng.random() < .05) else "person")
                second += rng.choice([0.25, 0.5, 0.5])
    for candidate in range(rng.randint(3, 10)):
        event = rng.choice(events)
        subject = f"C{candidate}"
        x0, speed = rng.choice(lanes)
        base = rng.uniform(-2, 40)
        for _ in range(rng.randint(1, 4)):
            second = round(base + rng.choice([0, 0.4, 0.9, 1.5, 3, 7]) * rng.random(), 2)
            put(subject, event, second, rng.choice([f"recorded:K{candidate}", "", f"recorded:K{candidate}"]),
                round(x0 + speed * second + rng.choice([0, 0, 1, 15]), 1))
        if rng.random() < .4:
            second = round(base + rng.uniform(-1.5, 2), 2)
            put(subject, event, second, "", round(x0 + speed * second + rng.choice([0, 3, 30]), 1),
                source=rng.choice(["live_fast_path", "live_discovery"]),
                **({"frame_geometry_trusted": False} if rng.random() < .3 else {}))
    with store._connect() as conn:
        conn.executemany("insert or ignore into scene_objects(id,episode_id) values(?,?)",
                         [(subject, episode) for subject, _ in rows])
        conn.executemany("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                         "track_key,payload_json,snapshot_path,recording_path) values(?,?,?,?,'gate',?,?,?,'','')",
                         [row for _, row in rows])
        if rng.random() < .2:
            conn.execute("update scene_objects set association_locked=1 where id=?", (rng.choice(["C0", "T1"]),))
    return store, episode, events


def joined(conn, path):
    """Run one path 8 in a transaction that is rolled back; return each subject's sightings before and after."""
    conn.execute("begin immediate")
    try:
        before = {}
        for observation_id, subject in conn.execute("select id,object_id from scene_observations"):
            before.setdefault(subject, set()).add(observation_id)
        path(conn)
        after = dict(conn.execute("select id,object_id from scene_observations"))
        return before, after
    finally:
        conn.rollback()


def test_the_bounded_path_joins_nothing_new_and_misses_only_subjects_seen_outside_its_window(tmp_path):
    cases = misses = 0
    for seed in range(40):
        store, episode, events = build(tmp_path / str(seed), seed)
        for event in events:
            event_id = event["id"]
            with store._lock, store._connect() as conn:
                low, high = conn.execute(
                    "select min(o.captured_epoch),max(o.captured_epoch) from scene_observations o "
                    "join scene_objects s on s.id=o.object_id where o.episode_id=? and o.event_id=? "
                    "and o.track_key like '%:tracking:%' and s.association_locked=0 and s.label_override is null",
                    (episode, event_id)).fetchone()
                before, old = joined(conn, lambda c: unbounded_path_8(store, c, episode, event_id))
                _, new = joined(conn, lambda c: store._scene_absorb_explained_subjects(c, episode, event_id))
                times = dict(conn.execute("select id,captured_epoch from scene_observations"))
                tracked = {row[0] for row in conn.execute(
                    "select distinct object_id from scene_observations where event_id=? "
                    "and track_key like '%:tracking:%'", (event_id,))}
            cases += 1
            for subject, sightings in before.items():
                first = min(sightings)
                # Who the subject's sightings are grouped with after each path.
                old_group = {o for o, s in old.items() if s == old[first]}
                new_group = {o for o, s in new.items() if s == new[first]}
                assert new_group <= old_group, (seed, event_id, subject)
                if new_group == old_group or subject in tracked:
                    continue
                # A candidate the unbounded path joined to a track and the
                # bounded one did not: it lies partly outside the window.
                inner = (low - EXPLAINED_OTHER_SECONDS, high + EXPLAINED_OTHER_SECONDS)
                assert any(not inner[0] <= times[o] <= inner[1] for o in sightings), (seed, event_id, subject)
                misses += 1
    # The states reach both outcomes, or the test proves nothing.
    assert cases >= 80 and misses > 0, (cases, misses)
