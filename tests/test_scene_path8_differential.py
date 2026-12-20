"""Changing a distant run of the same subject must leave finishing joins unchanged."""
import json
import random

from survng.app.event_store import EventStore
from tests.test_scene_repair import BASE, add, obs, query


def build(tmp_path, seed):
    """Two to four events of one episode, tracks in up to three lanes and candidate subjects about them."""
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


def test_other_runs_of_the_same_subject_do_not_change_finishing_joins(tmp_path):
    cases = moves = 0
    for seed in range(40):
        store, episode, events = build(tmp_path / str(seed), seed)
        for event in events:
            event_id = event["id"]
            other = next(e["id"] for e in events if e["id"] != event_id)

            def finish(conn):
                store._scene_absorb_explained_subjects(conn, episode, event_id, ())

            def with_history(conn):
                # Add an earlier run for every track in the finishing event.
                # Its label and time deliberately differ from the current run.
                conn.execute(
                    "insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                    "track_key,payload_json,snapshot_path,recording_path) "
                    "select 'history-'||id,?,episode_id,object_id,camera_id,captured_epoch-100,"
                    "?||':tracking:old:'||object_id,json_set(payload_json,'$.label','dog'),'','' "
                    "from scene_observations where event_id=? and track_key like '%:tracking:%'",
                    (other, other, event_id))
                finish(conn)

            with store._lock, store._connect() as conn:
                before, local = joined(conn, finish)
                _, extended = joined(conn, with_history)
            assert local == {o: extended[o] for o in local}, (seed, event_id)
            moves += sum(local[o] != subject for subject, group in before.items() for o in group)
            cases += 1
    assert cases >= 80 and moves > 0
