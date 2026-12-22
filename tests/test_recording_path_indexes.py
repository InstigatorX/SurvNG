from __future__ import annotations

from pathlib import Path

import pytest

from survng.app.events import EventStore


def link(conn, names) -> None:
    """Incidents that own these recordings."""
    conn.executemany(
        "insert into events(camera_id,kind,recording_path,objects_json,created_at) "
        "values('gate','motion',?,'[]','2026-01-01T00:00:00+00:00')", ((name,) for name in names),
    )


def test_protected_recording_path_indexes_exist(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    with store._connect() as conn:
        indexes = {
            row["name"]
            for row in conn.execute("select name from sqlite_master where type='index'")
        }
    assert "idx_events_recording_retention" in indexes
    assert "scene_observation_recording" in indexes
    assert "acquired_observation_recording" in indexes


def test_protected_path_pages_keep_one_snapshot_across_a_concurrent_move(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    real = store._connect
    paths = [f"{i:06d}.mp4" for i in range(2510)] + ['snow-☃-"\\\n.mp4', "z-last.mp4"]
    with real() as writer:
        link(writer, paths)
    reads = 0
    returned = 0

    def observe(sql):
        nonlocal reads
        if "FROM events" not in sql:
            return
        reads += 1
        if reads == 2:
            # Move the last path behind the next page boundary. A fresh
            # snapshot per page would lose both spellings from this plan.
            with real() as writer:
                writer.execute("update events set recording_path='!moved.mp4' "
                               "where recording_path='z-last.mp4'")

    def measured():
        conn = real()
        conn.set_trace_callback(observe)
        factory = conn.row_factory

        def counted(cursor, fields):
            nonlocal returned
            returned += 1
            return factory(cursor, fields)

        conn.row_factory = counted
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", measured)
        assert store.protected_recording_paths() == {str(tmp_path / path) for path in paths}
    assert 1 < reads < 10
    assert returned < 10
    assert store.protected_recording_paths() == {str(tmp_path / p) for p in paths[:-1] + ["!moved.mp4"]}


def test_protected_path_pages_preserve_legacy_values_and_discard_partial_results(tmp_path):
    store = EventStore(tmp_path)
    paths = [f"a{i:04d}" for i in range(1200)] + ["z" * 3000, "z\x00two", b"legacy", "🎥.mp4"]
    with store._connect() as db:
        link(db, paths)
    assert store.protected_recording_paths() == {str(tmp_path / str(path)) for path in paths}


def test_upgrade_drops_the_indexes_only_the_old_rule_used(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    old = {"scene_observations_recording_aliases", "acquired_observations_recording_aliases"}
    with store._connect() as conn:
        for name in old:
            conn.execute(f"create index {name} on {name.removesuffix('_recording_aliases')}(recording_path)")
    with EventStore(tmp_path)._connect() as conn:
        assert not old & {row[0] for row in conn.execute("select name from sqlite_master where type='index'")}


def test_only_an_incidents_own_segment_is_protected(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    store.add_event(
        "gate", "motion", recording_path="event.mp4",
        objects_json='[{"label":"person","confidence":0.9,"box":{"x1":2,"y1":2,"x2":3,"y2":3}}]',
    )
    with store._connect() as conn:
        conn.execute("update scene_observations set recording_path='scene.mp4'")
        conn.execute("update acquired_observations set recording_path='acquired.mp4'")
        conn.executemany(
            "insert into acquired_observations values(?, 'gate', 1, '{}', '', ?)",
            [("a", "shared.mp4"), ("b", "shared.mp4"), ("c", "")],
        )
        link(conn, ["event.mp4", ""])
    statements = []
    connection = store._connect()
    connection.set_trace_callback(statements.append)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", lambda: connection)
        assert store.protected_recording_paths() == {str(tmp_path / "event.mp4")}
    tracked = {str(tmp_path / name) for name in ("scene.mp4", "acquired.mp4", "shared.mp4")}
    assert store.protected_recording_subset(tracked | {str(tmp_path / "event.mp4")}) == {str(tmp_path / "event.mp4")}
    query, = [sql for sql in statements if "recording_path" in sql]
    with store._connect() as conn:
        plan = [row[3] for row in conn.execute("explain query plan " + query)]
    assert any("COVERING INDEX idx_events_recording_retention" in step for step in plan), plan
    assert not any("TEMP B-TREE" in step for step in plan), plan


def test_subset_preserves_path_aliases_and_seeks_past_history(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "storage"
    real = tmp_path / "disk"
    real.mkdir()
    root.symlink_to(real, target_is_directory=True)
    store = EventStore(root)
    store.add_event(
        "gate", "motion", recording_path="event.mp4",
        objects_json='[{"label":"person","confidence":0.9,"box":{"x1":2,"y1":2,"x2":3,"y2":3}}]',
    )
    with store._connect() as conn:
        link(conn, [str(root / "scene.mp4"), *(f"unrelated/{i}.mp4" for i in range(12000)),
                    "./a.mp4", "dir/../b.mp4", "dir//c.mp4", str(real / "d.mp4"),
                    str(tmp_path / "external.mp4"), "dir/./f.mp4", "g.mp4/"])
    candidates = {str(real / x) for x in (
        "event.mp4", "scene.mp4", "a.mp4", "b.mp4", "dir/c.mp4", "d.mp4", "dir/f.mp4",
        "g.mp4", "free.mp4",
    )} | {str(tmp_path / "external.mp4")}
    expected = store.protected_recording_paths() & candidates
    assert expected == candidates - {str(real / "free.mp4")}
    ticks = 0

    def tick():
        nonlocal ticks
        ticks += 1
        return 0

    connect = store._connect

    def measured():
        conn = connect()
        conn.set_progress_handler(tick, 100)
        return conn

    monkeypatch.setattr(store, "_connect", measured)
    assert store.protected_recording_subset(candidates) == expected
    assert ticks < 100, ticks


def test_subset_only_normalizes_aliases_for_canonical_candidates(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    clips = [f"clips/{i}.mp4" for i in range(1200)]
    other = str(tmp_path.parent / "external.mp4")
    with store._connect() as conn:
        link(conn, [*(name if i % 2 else str(tmp_path / name) for i, name in enumerate(clips)),
                    other, "clips/../legacy.mp4"])
    candidates = {str(tmp_path / name) for name in clips + ["legacy.mp4", "free.mp4"]} | {other}
    expected = store.protected_recording_paths() & candidates
    assert expected == candidates - {str(tmp_path / "free.mp4")}
    normalize = store._recording_keys
    seen = []

    def counted(rows, root, real):
        keys = list(rows)
        seen.extend(keys)
        return normalize(keys, root, real)

    monkeypatch.setattr(store, "_recording_keys", counted)
    assert store.protected_recording_subset(candidates) == expected
    assert seen == ["clips/../legacy.mp4"]
    unusual = candidates | {"clips/3.mp4", str(tmp_path) + "/./clips/3.mp4"}
    assert store.protected_recording_subset(unusual) == expected


def test_subset_returns_bounded_results_for_dense_pages(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    names = [f"clips/{i:04d} '🎥, [1].mp4" for i in range(1000)]
    candidates = {str(tmp_path / name) for name in names}
    # Include the first and last positions, a page boundary and a miss in
    # both pages. Only the candidate spelling can identify a protected file.
    referenced = [name for i, name in enumerate(names) if i not in (1, 998)]
    connect = store._connect
    with connect() as conn:
        link(conn, referenced)

    returned = 0

    def measured():
        conn = connect()
        factory = conn.row_factory

        def counted(cursor, fields):
            nonlocal returned
            returned += 1
            return factory(cursor, fields)

        conn.row_factory = counted
        return conn

    expected = store.protected_recording_paths() & candidates
    assert expected == {str(tmp_path / name) for name in referenced}
    monkeypatch.setattr(store, "_connect", measured)
    assert store.protected_recording_subset(candidates) == expected
    # Returning every hit takes the interpreter lock for each busy index row.
    assert returned <= 4


def test_subset_stops_after_one_matching_incident(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    with store._connect() as conn:
        link(conn, ["shared.mp4"] * 6000)

    ticks = 0
    connect = store._connect

    def tick():
        nonlocal ticks
        ticks += 1
        return 0

    def measured():
        conn = connect()
        conn.set_progress_handler(tick, 100)
        return conn

    monkeypatch.setattr(store, "_connect", measured)
    shared = str(tmp_path / "shared.mp4")
    assert store.protected_recording_subset({shared, str(tmp_path / "free.mp4")}) == {shared}
    # Membership should cost a few index seeks, regardless of the number
    # of incidents that refer to the same clip.
    assert ticks < 100, ticks


def test_subset_keeps_one_snapshot_across_mixed_recording_pages(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    paths = [f"{i:04d}.mp4" for i in range(1200)]
    moved = str(tmp_path / "late.mp4")
    candidates = {str(tmp_path / name) for name in paths} | {moved}
    connect = store._connect
    with connect() as conn:
        link(conn, (str(tmp_path / name) if i % 2 else name for i, name in enumerate(paths)))

    probes = []
    with connect() as writer:
        def trace(sql):
            if "recording_path" in sql and "_recording_aliases" not in sql:
                probes.append(sql)
                if len(probes) == 2:
                    writer.execute("update events set recording_path=?", (moved,))
                    writer.commit()

        def measured():
            conn = connect()
            conn.set_trace_callback(trace)
            return conn

        with monkeypatch.context() as patch:
            patch.setattr(store, "_connect", measured)
            result = store.protected_recording_subset(candidates)
    assert len(probes) >= 2
    assert result == candidates - {moved}
    assert store.protected_recording_subset(candidates) == {moved}
    with connect() as conn:
        plan = [row[3] for row in conn.execute("explain query plan " + probes[0])]
    assert any("SEARCH" in step and "COVERING INDEX idx_events_recording_retention" in step for step in plan), plan


def test_readers_exclude_other_owners_but_not_unrelated_files(tmp_path: Path) -> None:
    from survng.app.recording_ownership import RecordingLocks

    owner = RecordingLocks(tmp_path)
    other = RecordingLocks(tmp_path)
    first = str(tmp_path / "one")
    second = str(tmp_path / "two")
    read = owner.shared([first])
    assert read is not None
    with read:
        assert other.exclusive([first]) is None
        write, paths = other.exclusive_available([first, second])
        assert write is not None and paths == {second}
        with write:
            assert owner.shared([first, second]) is None
            assert other.exclusive([second]) is None
        reader = other.shared([first])
        assert reader is not None
    read.close()
    assert owner.exclusive([first]) is None
    reader.close()
    acquired = other.exclusive([first, second])
    assert acquired is not None
    acquired.close()


def test_producer_process_death_releases_only_its_own_recording(tmp_path: Path) -> None:
    import subprocess
    import sys
    from survng.app.recording_ownership import RecordingLocks

    owner = RecordingLocks(tmp_path)
    key = str(tmp_path / "movie")
    code = """
from survng.app.recording_ownership import RecordingLocks
import sys
from pathlib import Path
locks = RecordingLocks(Path(sys.argv[1]))
lease = locks.shared([sys.argv[2]])
assert lease
print('leased', flush=True)
sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(tmp_path), key],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as worker:
        try:
            assert worker.stdout.readline() == b"leased\n"
            assert owner.exclusive([key]) is None
        finally:
            worker.kill()
            worker.wait(timeout=5)
    lease = owner.exclusive([key])
    assert lease is not None
    lease.close()


def test_admission_reserves_before_presence_through_commit(tmp_path: Path, monkeypatch) -> None:
    from survng.app.recording_ownership import RecordingLocks

    actual = tmp_path / "real"
    linked = tmp_path / "alias"
    actual.mkdir()
    linked.symlink_to(actual, target_is_directory=True)
    store = EventStore(linked)
    clip = actual / "recordings" / "gate" / "main" / "open.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"segment")
    other = RecordingLocks(actual)
    original = store._snapshot_gate().verdict
    observed = []

    def verdict(path):
        assert other.exclusive([str(clip)]) is None
        with store._connect() as conn:
            conn.execute("begin immediate")
        observed.append("probe")
        return original(path)

    admit = store._admit_event_evidence

    def check_insert(conn, event_id):
        assert conn.in_transaction
        assert other.exclusive([str(clip)]) is None
        observed.append("insert")
        return admit(conn, event_id)

    monkeypatch.setattr(store._snapshot_gate(), "verdict", verdict)
    monkeypatch.setattr(store, "_admit_event_evidence", check_insert)
    store.add_event("gate", "motion", recording_path="recordings/./gate/x/../main/open.mp4")
    assert observed == ["probe", "insert"]
    assert store.protected_recording_subset({str(clip)}) == {str(clip)}
    exclusive = other.exclusive([str(clip)])
    assert exclusive is not None
    exclusive.close()


def test_retired_recording_is_not_attached_and_does_not_erase_prior_link(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    old = tmp_path / "recordings" / "keep.mp4"
    old.parent.mkdir()
    old.write_bytes(b"kept")
    gone = old.with_name("retired.mp4")
    gone.write_bytes(b"read")
    event = store.add_event("gate", "motion", recording_path=str(old))
    gone.unlink()
    store.refine_event_evidence(event["id"], recording_path=str(gone), snapshot_path="", objects_json="[]")
    fresh = EventStore(tmp_path)
    other = fresh.add_event("gate", "motion", recording_path=str(gone))
    assert not other["recording_path"]
    assert fresh.protected_recording_paths() == {str(old)}
    with fresh._connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == 2
        assert [r[0] for r in conn.execute("select reason from recording_attachment_issues")] == [
            "confirmed_absent", "confirmed_absent",
        ]


def test_missing_nested_path_does_not_inherit_parent_or_discard_source(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    clip = tmp_path / "recordings" / "actual.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"video")
    store.acquire_scene_sample(
        sample_id="sample", camera_id="gate", captured_epoch=1234, source="recorded_main",
        status="complete", recording_path=str(clip),
        observations=[{"label": "person", "recording_path": "recordings/lost.mp4"}],
    )
    with store._connect() as conn:
        assert conn.execute("select recording_path from acquired_samples").fetchone()[0] == "recordings/actual.mp4"
        assert conn.execute("select recording_path from acquired_observations").fetchone()[0] == ""
        assert conn.execute("select attempted_path from recording_attachment_issues").fetchone()[0] == "recordings/lost.mp4"


def test_playback_or_write_failure_never_drops_an_incident(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    target = tmp_path / "recordings" / "gate.mp4"
    target.parent.mkdir()
    target.write_bytes(b"alive")

    def lock_failure(paths):
        raise OSError("local metadata is unavailable")

    monkeypatch.setattr(store._recordings.locks, "shared_available", lock_failure)
    first = store.add_event("gate", "motion", recording_path=str(target))
    assert first["created"] and not first["recording_path"]
    second = store.add_event("gate", "motion", recording_path="recordings/../../old/movie.mp4")
    assert second["created"] and not second["recording_path"]
    with store._connect() as conn:
        issues = dict(conn.execute("select event_id, reason from recording_attachment_issues"))
        assert issues == {first["id"]: "unavailable", second["id"]: "outside"}


def test_retry_can_reattach_only_the_same_reserved_generation(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    clip = tmp_path / "recordings" / ("20260105-000000.000000+0000-" + "a"*32 + "-000000001.mp4")
    clip.parent.mkdir()
    clip.write_bytes(b"original")
    replacement = clip.with_name(clip.name.replace("a"*32, "b"*32))
    replacement.write_bytes(b"other")

    def submit(path: Path):
        return store.acquire_scene_sample(
            sample_id="recorded", camera_id="gate", captured_epoch=1234,
            source="recorded_main", status="complete",
            observations=[{"label": "person", "recording_path": str(path)}],
        )

    busy = store._recordings.locks.exclusive([str(clip)])
    assert busy is not None
    with busy:
        assert submit(clip)["created"]
    with store._connect() as conn:
        assert conn.execute("select reason from recording_attachment_issues").fetchone()[0] == "busy"

    def attached():
        with store._connect() as conn:
            return conn.execute("select recording_path from acquired_observations").fetchone()[0]

    assert not submit(replacement)["created"]
    assert not attached()
    assert not submit(clip)["created"]
    assert attached() == f"recordings/{clip.name}"
    with store._connect() as conn:
        assert conn.execute("select count(*) from recording_attachment_issues").fetchone()[0] == 0


def test_aborted_admission_releases_reservation(tmp_path: Path, monkeypatch) -> None:
    import pytest

    store = EventStore(tmp_path)
    target = tmp_path / "recordings" / "gate.mp4"
    target.parent.mkdir()
    target.write_bytes(b"alive")

    def fail(conn, event_id):
        assert conn.in_transaction
        raise RuntimeError("interrupted")

    monkeypatch.setattr(store, "_admit_event_evidence", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        store.add_event("gate", "motion", recording_path=str(target))
    assert not store.protected_recording_paths()
    lease = store._recordings.locks.exclusive([str(target)])
    assert lease is not None
    lease.close()


def test_new_tracking_recording_is_linked_but_expires_like_any_other(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    target = tmp_path / "recordings" / "tracked.mp4"
    target.parent.mkdir()
    target.write_bytes(b"video")
    event = store.add_event("gate", "motion", created_at="2026-01-01T00:00:00+00:00")
    store.update_object_tracking(event["id"], {"scene_observations": [{
        "label": "person", "confidence": 0.9, "recording_path": str(target),
        "frame_source": "recorded_main", "frame_timestamp_exact": True,
        "captured_at_epoch": 1767225600,
        "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25},
    }]})
    assert store.protected_recording_subset({str(target)}) == set()
    with store._connect() as conn:
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()
        assert conn.execute("select recording_path from acquired_observations").fetchone()[0] == "recordings/tracked.mp4"


def test_volume_failure_does_not_clear_an_earlier_verified_link(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    old = tmp_path / "recordings" / "previous.mp4"
    old.parent.mkdir()
    old.write_bytes(b"verified")
    event = store.add_event("gate", "motion", recording_path=str(old))
    monkeypatch.setattr(store._snapshot_gate(), "verdict", lambda _: "unavailable")
    store.refine_event_evidence(event["id"], snapshot_path="", recording_path="recordings/offline.mp4", objects_json="[]")
    assert store.protected_recording_paths() == {str(old)}
    with store._connect() as conn:
        reason, path = conn.execute(
            "select reason, attempted_path from recording_attachment_issues where event_id=?", (event["id"],)
        ).fetchone()
        assert (reason, path) == ("unavailable", "recordings/offline.mp4")


def test_retention_rechecks_real_incident_committed_during_volume_probe(tmp_path: Path) -> None:
    from survng.app.recorder import Recorder

    real = tmp_path / "media"
    real.mkdir()
    linked = tmp_path / "alias"
    linked.symlink_to(real, target_is_directory=True)
    store = EventStore(linked)
    recorder = Recorder(
        "ffmpeg", real, protected_recording_paths=store.protected_recording_paths,
        protected_recording_subset=store.protected_recording_subset,
    )
    clip = real / "recordings/gate/main/2026-01-05/00" / (
        "20260105-000000.000000+0000-" + "f" * 32 + "-000000001.mp4"
    )
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"synthetic")
    start = recorder.recording_start_epoch(clip)
    assert start
    with recorder._index_connection() as index:
        index.execute(
            "insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
            "start_epoch,duration_seconds,end_epoch) values (?, 'gate','main',?,9,?,?,1,?)",
            (str(clip), clip.name, start, start, start + 1),
        )
    service = recorder.retention
    verdict = service.volume_verdict

    def admit(path):
        result = verdict(path)
        relative = "recordings/./gate/main/extra/../2026-01-05/00/" + clip.name
        assert store.add_event("gate", "motion", recording_path=relative)["recording_path"]
        return result

    service.volume_verdict = admit
    service._apply_plan(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        apply=True, now_epoch=start + 9 * 86400, planned_reclaim_bytes=0,
        quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    assert store.protected_recording_subset({str(clip)}) == {str(clip)}
    assert clip.read_bytes() == b"synthetic"
    with recorder._index_connection() as index:
        assert index.execute("select count(*) from recordings where path=?", (str(clip),)).fetchone()[0] == 1


@pytest.mark.parametrize("linked_root", [False, True])
def test_expired_tracked_footage_is_deleted_and_its_incident_stays_readable(tmp_path: Path, linked_root) -> None:
    from datetime import datetime, timezone
    from survng.app.config import primary_media_storage
    from survng.app.incident_lifecycle import IncidentLifecycle
    from survng.app.incident_reader import IncidentNotificationReader
    from survng.app.media_storage import MediaStorageRegistry
    from survng.app.recorder import Recorder

    if linked_root:
        real = tmp_path / "disk"
        real.mkdir()
        tmp_path = tmp_path / "storage"
        tmp_path.symlink_to(real, target_is_directory=True)
    media = MediaStorageRegistry(tmp_path, primary_media_storage(str(tmp_path)))
    store = EventStore(tmp_path, media_storage=media)
    recorder = Recorder(
        "ffmpeg", tmp_path, media_storage=media, protected_recording_paths=store.protected_recording_paths,
        protected_recording_subset=store.protected_recording_subset,
    )
    store.deleted_recordings = recorder.deleted_recordings
    tmp_path = tmp_path.resolve()  # The index names files under the real root.
    clips = []
    for second in range(0, 50, 10):
        clip = tmp_path / "recordings/gate/main/2026-01-05/00" / (
            f"20260105-0000{second:02d}.000000+0000-" + "f" * 32 + f"-{second:09d}.mp4"
        )
        clip.parent.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(b"synthetic")
        clips.append(clip)
    start = recorder.recording_start_epoch(clips[0])
    with recorder._index_connection() as index:
        index.executemany(
            "insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
            "start_epoch,duration_seconds,end_epoch) values (?, 'gate','main',?,9,?,?,10,?)",
            [(str(c), c.name, start + 10 * i, start + 10 * i, start + 10 * i + 10) for i, c in enumerate(clips)],
        )
    event = store.add_event("gate", "motion", recording_path=str(clips[0]),
                            created_at=datetime.fromtimestamp(start, timezone.utc).isoformat())
    # A parked car is seen in every segment while the incident is tracked.
    store.update_object_tracking(event["id"], {"scene_observations": [{
        "label": "car", "confidence": 0.9, "recording_path": str(clip), "frame_source": "recorded_main",
        "frame_timestamp_exact": True, "captured_at_epoch": start + 10 * i + 1,
        "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25},
    } for i, clip in enumerate(clips)]})
    with store._connect() as conn:
        assert conn.execute("select count(distinct recording_path) from scene_observations").fetchone()[0] == 5
    before = store.scene_incident(event_id=event["id"])

    def available(incident):
        return [o["recording_available"] for s in incident["scene_objects"] for o in s["observations"]]

    # This index already existed when the footage was recorded.
    with recorder._index_connection() as index:
        index.execute("delete from recording_index_metadata where key='created_epoch'")
    assert available(before) == [True] * 5
    # Fill the notification cache while everything is still there.
    assert [set(available(item)) for item in store.list_scene_incident_notifications()] == [{True}]

    def clean(age_days):
        return recorder.retention._apply_plan(
            {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
            apply=True, now_epoch=start + age_days * 86400, planned_reclaim_bytes=0,
            quota_reclaim_bytes=0, free_reclaim_by_location={},
        )

    assert clean(6)["deleted_files"] == 0
    assert clean(9)["deleted_files"] == 4
    assert [clip.exists() for clip in clips] == [True, False, False, False, False]
    assert store.get(event["id"])["recording_path"]
    after = store.scene_incident(event_id=event["id"])
    assert available(after) == [True, False, False, False, False]
    assert [available(item) for item in store.list_scene_incidents()] == [available(after)]
    assert available(before) == [True] * 5
    for incident in (before, after):
        for subject in incident["scene_objects"]:
            for sighting in subject["observations"]:
                del sighting["recording_available"]
    assert after["scene_objects"] == before["scene_objects"]

    # Notifications show one sighting per object, from the cache.
    clips[0].unlink()
    with recorder._index_connection() as index:
        index.execute("delete from recordings where path=?", (str(clips[0]),))
    assert [set(available(item)) for item in store.list_scene_incident_notifications()] == [{False}]
    corrected = store.correct_scene_incident(after["id"], after["revision"], {
        "operation": "label", "object_id": after["scene_objects"][0]["id"], "label": "truck",
    })
    assert available(corrected) == [False] * 5
    # The correction is published after the footage is gone.
    assert [set(available(entry["payload"])) for entry in store.scene_pending_notifications()] == [{False}]
    published = []
    lifecycle = IncidentLifecycle(store, published.append, reader=IncidentNotificationReader(store.db_path))
    try:
        assert lifecycle.run_once() == 1
    finally:
        lifecycle.close()
    assert set(available(published[0])) == set(available({"scene_objects": published[0]["objects"]})) == {False}


@pytest.mark.parametrize("broken", ["event database", "recording index"])
def test_failed_footage_check_does_not_fail_a_saved_correction(tmp_path: Path, monkeypatch, caplog, broken) -> None:
    import json
    import sqlite3
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock
    from survng.app.incident_queries import (
        IncidentQueryDependencies, IncidentQueryService, create_incident_query_router,
    )

    store = EventStore(tmp_path)
    clip = tmp_path / "recordings/clip.mp4"
    clip.parent.mkdir(exist_ok=True)
    clip.write_bytes(b"synthetic")
    event = store.add_event("gate", "motion", recording_path=str(clip), objects_json=json.dumps([
        {"label": "car", "confidence": 0.9, "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25}},
    ]))
    incident = store.scene_incident(event_id=event["id"])
    manager = SimpleNamespace(events=store, state_events=Mock(), face_identity_observations=lambda _ids: [])
    routes = create_incident_query_router(
        IncidentQueryDependencies(lambda: manager, threading.RLock()), IncidentQueryService(),
    ).router.routes
    correct = next(route.endpoint for route in routes if route.path == "/api/incidents/{incident_id}/corrections")
    failed = []

    def fail(*_args):
        failed.append(True)
        raise sqlite3.OperationalError("disk I/O error")

    if broken == "event database":
        # The correction commits on the first connection. The check opens the next.
        connections = iter([store._connect, fail])
        connect = store._connect
        monkeypatch.setattr(store, "_connect", lambda: next(connections, connect)())
        store.deleted_recordings = lambda paths: paths
    else:
        store.deleted_recordings = fail
    result = correct(incident["id"], {
        "expected_revision": incident["revision"], "operation": "label",
        "object_id": incident["scene_objects"][0]["id"], "label": "truck",
    })

    assert failed
    assert result["revision"] == incident["revision"] + 1
    [subject] = result["scene_objects"]
    assert subject["label"] == "truck"
    assert [sighting["recording_available"] for sighting in subject["observations"]] == [True]
    manager.state_events.publish.assert_called_once_with("incident", {
        "incident_id": incident["id"], "revision": result["revision"], "updated": True, "reason": "operator_correction",
    })
    # Repeated failures log one error.
    store.deleted_recordings = fail
    assert store.scene_incident(incident["id"])["scene_objects"][0]["label"] == "truck"
    assert len([record for record in caplog.records if record.levelname == "ERROR"]) == 1


def test_only_footage_known_to_be_deleted_counts_as_deleted(tmp_path: Path) -> None:
    import time
    from datetime import datetime, timezone
    from survng.app.recorder import Recorder

    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=60)

    def clip(age_seconds):
        started = datetime.fromtimestamp(time.time() - age_seconds, timezone.utc)
        return str(tmp_path / f"recordings/gate/main/{started:%Y-%m-%d/%H/%Y%m%d-%H%M%S%z}.mp4")

    # One may still be open or waiting to be indexed, one has an unknown age.
    old, recent, imported = clip(3600), clip(330), str(tmp_path / "recordings/imported.mp4")
    # The index is new, so it may not have found the old one yet.
    assert recorder.deleted_recordings({old, recent, imported}) == set()
    with recorder._index_connection() as index:
        index.execute("update recording_index_metadata set value='0' where key='created_epoch'")
    assert recorder.deleted_recordings({old, recent, imported}) == {old}


def test_footage_stays_available_after_its_storage_moved(tmp_path: Path) -> None:
    import json
    from survng.app.config import primary_media_storage
    from survng.app.media_storage import MediaStorageRegistry
    from survng.app.recorder import Recorder

    data, disk = tmp_path / "data", tmp_path / "disk"
    data.mkdir()

    def open_stores():
        media = MediaStorageRegistry(data, primary_media_storage(str(disk)))
        return EventStore(data, media_storage=media), Recorder("ffmpeg", data, media_storage=media)

    clip = disk / "recordings/gate/main/2026-01-05/00/20260105-000000.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"synthetic")
    store, recorder = open_stores()
    with recorder._index_connection() as index:
        index.execute("delete from recording_index_metadata where key='created_epoch'")
        index.execute("insert into recordings(path,camera_id,source,name,size_bytes,modified_at,start_epoch,"
                      "duration_seconds,end_epoch) values (?,'gate','main','x',9,1,1,10,11)", (str(clip),))
    event = store.add_event("gate", "motion", recording_path=str(clip), objects_json=json.dumps([
        {"label": "car", "confidence": 0.9, "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25}},
    ]))

    disk = disk.rename(tmp_path / "moved")
    store, recorder = open_stores()
    recorder._rebase_recording_index_paths()
    store.deleted_recordings = recorder.deleted_recordings
    [subject] = store.scene_incident(event_id=event["id"])["scene_objects"]
    assert [sighting["recording_available"] for sighting in subject["observations"]] == [True]


def test_locked_recording_index_does_not_hold_up_incident_messages(tmp_path: Path) -> None:
    import json
    import time
    from survng.app.incident_lifecycle import IncidentLifecycle
    from survng.app.recorder import Recorder

    store = EventStore(tmp_path)
    recorder = Recorder("ffmpeg", tmp_path)
    clip = tmp_path / "recordings/clip.mp4"
    clip.parent.mkdir(exist_ok=True)
    clip.write_bytes(b"synthetic")
    for camera in ("gate", "door", "yard"):
        store.add_event(camera, "motion", recording_path=str(clip), objects_json=json.dumps([
            {"label": "car", "confidence": 0.9, "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25}},
        ]))
    checks = []

    def check(paths):
        checks.append(paths)
        return recorder.deleted_recordings(paths)

    store.deleted_recordings = check
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    with recorder._index_connection() as index:
        index.execute("pragma locking_mode=exclusive")
        index.execute("begin exclusive")
        started = time.monotonic()
        try:
            assert lifecycle.run_once() == 3
            assert store.scene_incident(published[0]["incident_id"])
        finally:
            lifecycle.close()
        # One short wait for the lock, then no check until it had time to clear.
        assert time.monotonic() - started < 5
        assert len(checks) == 1


def test_interrupted_first_start_still_dates_the_recording_index(tmp_path: Path, monkeypatch) -> None:
    import time
    from survng.app.recorder import Recorder
    from survng.app.recording_process import index

    def interrupted(*_args):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patched:
        patched.setattr(index, "create_index_logged", interrupted)
        with pytest.raises(RuntimeError, match="stopped"):
            Recorder("ffmpeg", tmp_path)
    recorder = Recorder("ffmpeg", tmp_path)
    with recorder._index_connection() as connection:
        [created] = connection.execute("select value from recording_index_metadata where key='created_epoch'").fetchone()
    assert abs(time.time() - float(created)) < 60


def test_duplicate_intent_retries_only_its_own_recording_and_reports_persisted_link(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    clip = tmp_path / "recordings" / ("20260105-000000.000000+0000-" + "a" * 32 + "-000000001.mp4")
    clip.parent.mkdir()
    clip.write_bytes(b"original")
    other = clip.with_name(clip.name.replace("a" * 32, "b" * 32))
    other.write_bytes(b"other")

    def submit(path):
        return store.add_event("gate", "motion", recording_path=str(path),
                               detection_intent_id="intent", created_at="2026-01-05T00:00:00+00:00")

    with store._recordings.locks.exclusive([str(clip)]):
        first = submit(clip)
        assert not first["recording_path"]
    assert not submit(other)["recording_path"]
    retry = submit(clip)
    assert retry["id"] == first["id"] and not retry["created"]
    assert retry["recording_path"] == submit(other)["recording_path"] == "recordings/" + clip.name
    with store._connect() as conn:
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()
        assert conn.execute("select count(*) from event_evidence_outbox "
                            "where kind='incident_metadata_updated'").fetchone()[0] == 1
    origin = dict(route_origin_camera_id="source", route_origin_event_id=100)
    one = store.add_event("gate", "motion", recording_path=str(clip), **origin)
    duplicate = store.add_event("gate", "motion", recording_path=str(other), **origin)
    assert not duplicate["created"] and duplicate["recording_path"] == one["recording_path"]


def test_broken_recording_symlink_preserves_incident(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    clip = tmp_path / "recordings" / "broken.mp4"
    clip.parent.mkdir()
    clip.symlink_to(clip)
    event = store.add_event("gate", "motion", recording_path=str(clip))
    assert event["created"] and not event["recording_path"]
    with store._connect() as conn:
        assert conn.execute("select reason from recording_attachment_issues").fetchone()[0] == "unavailable"


_DETECTION = {"label": "person", "confidence": 0.9, "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25}}


def _linked_event(tmp_path: Path):
    import json

    store = EventStore(tmp_path)
    clip = tmp_path / "recordings" / "gate.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"video")
    snapshot = tmp_path / "snapshots" / "gate.jpg"
    snapshot.parent.mkdir()
    snapshot.write_bytes(b"image")
    event = store.add_event(
        "gate", "motion", snapshot_path=str(snapshot), recording_path=str(clip),
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert event["recording_path"] == "recordings/gate.mp4"
    return store, event, json.dumps([_DETECTION])


def test_unreserved_projection_keeps_the_incident_link_on_acquired_observations(tmp_path: Path) -> None:
    store, event, detections = _linked_event(tmp_path)
    # This writer takes no reservation. The incident's own durable link
    # must reach the acquisition ledger as it reaches the scene projection.
    assert store.replace_detected_objects(
        event["id"], detections, expected_snapshot_path=event["snapshot_path"],
    ) is not None
    with store._connect() as conn:
        assert [row[0] for row in conn.execute("select recording_path from acquired_observations")] == [
            "recordings/gate.mp4",
        ]
        assert [row[0] for row in conn.execute("select recording_path from scene_observations")] == [
            "recordings/gate.mp4",
        ]
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()


def test_unreserved_projection_does_not_inherit_another_recording(tmp_path: Path) -> None:
    import json

    store, event, _ = _linked_event(tmp_path)
    other = tmp_path / "recordings" / "other.mp4"
    other.write_bytes(b"video")
    assert store.replace_detected_objects(
        event["id"], json.dumps([{**_DETECTION, "recording_path": str(other)}]),
        expected_snapshot_path=event["snapshot_path"],
    ) is not None
    with store._connect() as conn:
        assert conn.execute("select recording_path from acquired_observations").fetchone()[0] == ""
        assert tuple(conn.execute(
            "select attempted_path, reason from recording_attachment_issues where acquired_id is not null"
        ).fetchone()) == ("recordings/other.mp4", "unverified")


def _refuse(conn, observation: str, path: str, reason: str) -> None:
    # The state left by a projection that refused this link.
    conn.execute("update acquired_observations set recording_path='' where id=?", (observation,))
    conn.execute(
        "insert into recording_attachment_issues(acquired_id, attempted_path, reason) values(?,?,?)",
        (observation, path, reason),
    )


def _acquired(store) -> dict[str, str]:
    with store._connect() as conn:
        return dict(conn.execute("select id, recording_path from acquired_observations order by id"))


def test_next_projection_restores_only_its_own_link_refused_as_unverified(tmp_path: Path) -> None:
    import json

    store, event, _ = _linked_event(tmp_path)
    detections = [{**_DETECTION, "box": {"x1": offset, "y1": 1, "x2": offset + 20, "y2": 25}} for offset in (1, 40, 80)]
    store.replace_detected_objects(event["id"], json.dumps(detections), expected_snapshot_path=event["snapshot_path"])
    own, other, busy = sorted(_acquired(store))
    with store._connect() as conn:
        _refuse(conn, own, "recordings/gate.mp4", "unverified")
        # Neither another recording nor another kind of refusal is inherited.
        _refuse(conn, other, "recordings/elsewhere.mp4", "unverified")
        _refuse(conn, busy, "recordings/gate.mp4", "busy")
    assert store.update_objects(event["id"], store.get(event["id"])["objects_json"]) is not None
    assert _acquired(store) == {own: "recordings/gate.mp4", other: "", busy: ""}
    with store._connect() as conn:
        assert {tuple(row) for row in conn.execute(
            "select acquired_id, attempted_path, reason from recording_attachment_issues"
        )} == {(other, "recordings/elsewhere.mp4", "unverified"), (busy, "recordings/gate.mp4", "busy")}


def test_next_projection_does_not_restore_a_link_the_incident_may_not_hold(tmp_path: Path) -> None:
    store, event, detections = _linked_event(tmp_path)
    store.replace_detected_objects(event["id"], detections, expected_snapshot_path=event["snapshot_path"])
    observation, = _acquired(store)
    with store._connect() as conn:
        # An imported row can name a path outside the store. Matching the
        # parent event is not enough to make that a playable link.
        conn.execute("update events set recording_path='../outside.mp4' where id=?", (event["id"],))
        _refuse(conn, observation, "../outside.mp4", "unverified")
    assert store.update_objects(event["id"], store.get(event["id"])["objects_json"]) is not None
    assert _acquired(store) == {observation: ""}
    with store._connect() as conn:
        assert conn.execute("select count(*) from recording_attachment_issues").fetchone()[0] == 1


def test_verified_offer_in_a_new_sample_restores_an_unverified_refusal(tmp_path: Path) -> None:
    import json

    store, event, detections = _linked_event(tmp_path)
    store.replace_detected_objects(event["id"], detections, expected_snapshot_path=event["snapshot_path"])
    observation, = _acquired(store)
    with store._connect() as conn:
        _refuse(conn, observation, "recordings/gate.mp4", "unverified")
        captured, payload = conn.execute(
            "select captured_epoch, payload_json from acquired_observations where id=?", (observation,),
        ).fetchone()
    item = {**json.loads(payload), "captured_at_epoch": captured}

    def offer(sample: str, path: str) -> None:
        store.acquire_scene_sample(
            sample_id=sample, camera_id="gate", captured_epoch=captured, source="recorded_main",
            status="complete", observations=[{**item, "recording_path": path}],
        )

    (tmp_path / "recordings" / "elsewhere.mp4").write_bytes(b"video")
    offer("different", "recordings/elsewhere.mp4")
    assert _acquired(store) == {observation: ""}
    with store._connect() as conn:
        conn.execute("update recording_attachment_issues set reason='busy'")
    # A temporary refusal keeps its own rule: a legacy name is not reattached.
    offer("legacy", "recordings/gate.mp4")
    assert _acquired(store) == {observation: ""}
    with store._connect() as conn:
        conn.execute("update recording_attachment_issues set reason='unverified'")
    offer("same", "recordings/gate.mp4")
    assert _acquired(store) == {observation: "recordings/gate.mp4"}
    with store._connect() as conn:
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()


def test_additional_analysis_of_a_retained_sample_keeps_the_incident_link(tmp_path: Path) -> None:
    import json

    store, event, _ = _linked_event(tmp_path)
    captured = 1767225600.0
    earlier = {**_DETECTION, "frame_source": "recorded_main"}
    store.acquire_scene_sample(
        sample_id="retained", camera_id="gate", captured_epoch=captured, source="recorded_main",
        status="complete", observations=[earlier],
    )
    # The incident refers to that sample and adds a detection it lacks,
    # which is acquired as a separate analysis of the same capture.
    later = {**earlier, "captured_at_epoch": captured, "box": {"x1": 60, "y1": 1, "x2": 80, "y2": 25}}
    batch = {"status": "scene_observations", "samples": [
        {"id": "retained", "captured_epoch": captured, "source": "recorded_main", "status": "complete"},
    ]}
    assert store.update_objects(event["id"], json.dumps([later, batch])) is not None
    with store._connect() as conn:
        assert [row[0] for row in conn.execute(
            "select o.recording_path from acquired_observations o join acquired_sample_observations a "
            "on a.observation_id=o.id where a.sample_id like 'sample-analysis-%'"
        )] == ["recordings/gate.mp4"]
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()
