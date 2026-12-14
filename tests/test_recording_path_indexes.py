from __future__ import annotations

from pathlib import Path

from survng.app.events import EventStore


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


def test_protected_paths_merge_the_three_covering_indexes(tmp_path: Path, monkeypatch) -> None:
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
    statements = []
    connection = store._connect()
    connection.set_trace_callback(statements.append)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", lambda: connection)
        assert store.protected_recording_paths() == {
            str(tmp_path / name) for name in ("event.mp4", "scene.mp4", "acquired.mp4", "shared.mp4")
        }
    query, = [sql for sql in statements if "acquired_observations" in sql]
    with store._connect() as conn:
        plan = [row[3] for row in conn.execute("explain query plan " + query)]
    for index in ("idx_events_recording_retention", "scene_observation_recording", "acquired_observation_recording"):
        assert any(f"COVERING INDEX {index}" in step for step in plan), plan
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
        conn.execute("update scene_observations set recording_path=?", (str(root / "scene.mp4"),))
        conn.executemany(
            "insert into acquired_observations values(?, 'gate', 1, '{}', '', ?)",
            [(str(i), f"unrelated/{i}.mp4") for i in range(12000)]
            + [("a", "./a.mp4"), ("b", "dir/../b.mp4"), ("c", "dir//c.mp4"),
               ("d", str(real / "d.mp4")), ("e", str(tmp_path / "external.mp4")),
               ("f", "dir/./f.mp4"), ("g", "g.mp4/")],
        )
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
