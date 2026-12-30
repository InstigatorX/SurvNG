import json
import threading
import time
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from unittest.mock import Mock, patch

from survng.app.config import DetectorConfig
from survng.app.face_capture import service as service_module
from survng.app.face_capture.pipeline import CapturedFace, CaptureResult
from survng.app.face_capture.service import MAX_ATTEMPTS, FaceCaptureService
from survng.app.face_capture.store import FaceCaptureStore
from survng.app.inference_runtime.supervisor import InferenceSupervisor
from survng.app.inference_runtime.types import InferenceShed, InferenceUnavailable, InferenceWorkload

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def _person_event(consensus=True):
    return json.dumps([{"label": "person", "temporal_consensus": consensus, "box": {"x1": 0, "y1": 0, "x2": 1, "y2": 1}}])


def _database(tmp_path: Path, rows):
    path = tmp_path / "survng.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        "create table events (id integer primary key, camera_id text, objects_json text, created_at text);"
        "create table scene_observations (event_id integer, payload_json text, captured_epoch real);"
    )
    connection.executemany("insert into events values (?, ?, ?, ?)", rows)
    connection.commit()
    connection.close()
    return path


def _service(tmp_path, rows, enabled=True):
    config = SimpleNamespace(
        detector=DetectorConfig(face_capture_enabled=enabled, face_capture_backfill_hours=24.0),
        ffmpeg_path="ffmpeg", hardware_acceleration="",
    )
    return FaceCaptureService(
        config=lambda: config, events_db_path=_database(tmp_path, rows),
        inference=lambda: SimpleNamespace(capture_faces=lambda crop: [], detect_enrichment=lambda *a, **k: []),
        recording_rows=lambda *a, **k: [],
    )


def _at(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def test_the_newest_settled_confirmed_person_event_comes_first(tmp_path):
    service = _service(tmp_path, [
        (1, "gate", _person_event(), _at(120)),
        (2, "gate", _person_event(), _at(30)),
        (3, "gate", _person_event(consensus=False), _at(20)),  # no confirmed person
        (4, "gate", _person_event(), _at(0.5)),  # recordings not settled yet
        (5, "gate", _person_event(), _at(60 * 30)),  # older than the backfill
    ])
    assert service.next_event(NOW)[0] == 2


def test_done_events_are_skipped_and_failures_retry_a_few_times(tmp_path):
    service = _service(tmp_path, [(2, "gate", _person_event(), _at(60)), (1, "gate", _person_event(), _at(90))])
    service.store.record(event_id=2, camera_id="gate", event_epoch=0.0, result=CaptureResult(),
                         embedding_model="m", seconds=1.0)
    assert service.next_event(NOW)[0] == 1
    for _ in range(MAX_ATTEMPTS):
        assert service.next_event(NOW)[0] == 1
        service.store.record_failure(event_id=1, camera_id="gate", event_epoch=0.0, error="boom")
        _age_failures(service.store)
    assert service.next_event(NOW) is None


def _age_failures(store, seconds=service_module.FAILURE_RETRY_SECONDS + 1):
    old = datetime.fromtimestamp(time.time() - seconds, timezone.utc).isoformat()
    with sqlite3.connect(store.path) as connection:
        connection.execute("update face_capture_events set updated_at = ? where state = 'failed'", (old,))
    connection.close()


def test_a_new_service_spaces_the_retry_of_a_recent_failure(tmp_path):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    service.store.record_failure(event_id=1, camera_id="gate", event_epoch=0.0, error="boom")
    # A fresh service (a manager reload) has no hold in memory for event 1.
    assert service.next_event(NOW) is None
    service._deferred.clear()
    _age_failures(service.store)
    assert service.next_event(NOW)[0] == 1


def test_disabled_capture_does_nothing_and_leaves_no_store(tmp_path):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))], enabled=False)
    assert service.run_once(NOW) is False
    assert not (tmp_path / "face-captures.sqlite3").exists()
    assert service.status()["faces"] == 0


def test_shed_inference_defers_without_using_an_attempt(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])

    def shed(**kwargs):
        raise InferenceUnavailable("shed")

    monkeypatch.setattr(service_module, "capture_event", shed)
    assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {}


def test_a_capture_is_stored_and_a_failure_is_recorded(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60)), (2, "gate", _person_event(), _at(30))])
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [[1.0, 1.0]] * 5, 0.9, 17.0, np.ones(512, np.float32),
                        np.zeros((20, 20, 3), np.uint8))
    outcomes = iter([CaptureResult(faces=[face], moment_source="sub-stream"), RuntimeError("decoder failed")])

    def fake_capture(**kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(service_module, "capture_event", fake_capture)
    assert service.run_once(NOW) is True
    assert service.run_once(NOW) is False  # a failure waits the idle interval
    assert service.store.attempts([1, 2]) == {2: ("done", 1, 1), 1: ("failed", 1, 1)}
    stored = service.store.faces(2)
    assert len(stored) == 1 and Path(stored[0]["crop_path"]).is_file()
    assert np.frombuffer(stored[0]["embedding"], np.float32).shape == (512,)


def test_faces_of_events_removed_by_retention_are_forgotten(tmp_path):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [], 0.9, 17.0, np.ones(512, np.float32), np.zeros((20, 20, 3), np.uint8))
    for event_id in (1, 99):
        service.store.record(event_id=event_id, camera_id="gate", event_epoch=0.0,
                             result=CaptureResult(faces=[face]), embedding_model="m", seconds=1.0)
    crop = Path(service.store.faces(99)[0]["crop_path"])
    # Due on the first check even on a host up for less than the interval
    # (a fresh CI runner): monotonic time starts near boot.
    with patch("survng.app.face_capture.service.time.monotonic", return_value=60.0):
        service._prune_if_due()
    assert service.store.captured_event_ids() == [1]
    assert not crop.exists()


def test_a_rerun_replaces_the_event_faces_and_their_crops(tmp_path):
    store = FaceCaptureStore(tmp_path)
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [], 0.9, 17.0, np.ones(512, np.float32), np.zeros((20, 20, 3), np.uint8))
    store.record(event_id=7, camera_id="gate", event_epoch=0.0, result=CaptureResult(faces=[face, face]),
                 embedding_model="m", seconds=1.0)
    first = {row["crop_path"] for row in store.faces(7)}
    store.record(event_id=7, camera_id="gate", event_epoch=0.0, result=CaptureResult(faces=[face]),
                 embedding_model="m", seconds=1.0)
    second = [row["crop_path"] for row in store.faces(7)]
    assert len(second) == 1 and Path(second[0]).is_file()
    assert not first & set(second)  # a rerun never overwrites crops the old rows point at
    assert not any(Path(p).exists() for p in first)
    assert store.attempts([7]) == {7: ("done", 2, 1)}


def test_the_face_worker_runs_only_for_capture():
    assert not DetectorConfig().face_worker_enabled()
    assert DetectorConfig(face_capture_enabled=True).face_worker_enabled()


def test_events_older_than_a_captured_batch_are_still_reached(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "CANDIDATE_BATCH", 2)
    service = _service(tmp_path, [(i, "gate", _person_event(), _at(100 - i)) for i in range(1, 6)])
    for event_id in (5, 4, 3):
        service.store.record(event_id=event_id, camera_id="gate", event_epoch=0.0, result=CaptureResult(),
                             embedding_model="m", seconds=1.0)
    assert service.next_event(NOW)[0] == 2


def test_unanswered_person_detection_defers_instead_of_finishing_the_event():
    from survng.app.face_capture.service import _people

    inference = SimpleNamespace(detect_enrichment=lambda *a, **k: [{"status": "detector_unavailable"}])
    with pytest.raises(InferenceUnavailable):
        _people(inference, DetectorConfig(), np.zeros((8, 8, 3), np.uint8))


def test_main_stream_errors_without_faces_count_as_a_failed_attempt(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    monkeypatch.setattr(service_module, "capture_event",
                        lambda **kwargs: CaptureResult(errors=["main stream -1.0..+1.0: face inference failed"]))
    assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {1: ("failed", 1, 1)}


def test_a_failed_lookup_before_the_capture_uses_an_attempt(tmp_path):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])

    def broken_rows(*args, **kwargs):
        raise OSError("recording index locked")

    service._recording_rows = broken_rows
    assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {1: ("failed", 1, 1)}


def test_a_window_without_main_stream_frames_is_retried_not_done(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    monkeypatch.setattr(service_module, "capture_event", lambda **kwargs: CaptureResult(main_frames=0))
    assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {1: ("failed", 1, 1)}


def test_a_failure_to_store_faces_uses_an_attempt(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    monkeypatch.setattr(service_module, "capture_event", lambda **kwargs: CaptureResult(main_frames=5))

    def disk_full(**kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(service.store, "record", disk_full)
    assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {1: ("failed", 1, 1)}


def test_a_deferred_event_backs_off_so_older_events_are_reached(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60)), (2, "gate", _person_event(), _at(30))])

    def shed(**kwargs):
        raise InferenceUnavailable("worker timed out")

    monkeypatch.setattr(service_module, "capture_event", shed)
    assert service.run_once(NOW) is False
    assert service.next_event(NOW)[0] == 1
    assert service.store.attempts([1, 2]) == {}


def test_unloaded_capture_models_defer_instead_of_using_attempts(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    service._inference = lambda: SimpleNamespace(face_capture_unavailable=lambda: "models missing")
    monkeypatch.setattr(service_module, "capture_event", lambda **kwargs: pytest.fail("captured"))
    assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {}
    # However long the models stay unloaded, the event is neither held nor failed.
    for _ in range(service_module.MAX_CONSECUTIVE_DEFERRALS + 1):
        assert service.run_once(NOW) is False
    assert service.store.attempts([1]) == {}
    assert 1 not in service._deferred


def test_preemption_by_incident_work_is_not_counted_toward_failure(tmp_path, monkeypatch):
    from survng.app.evidence_work import EvidenceWorkPreempted

    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])

    def preempted(**kwargs):
        raise EvidenceWorkPreempted()

    monkeypatch.setattr(service_module, "capture_event", preempted)
    for _ in range(service_module.MAX_CONSECUTIVE_DEFERRALS + 1):
        assert service.capture(*service.next_event(NOW)) is None
        service._deferred[1] = (service._deferred[1][0], 0.0)  # the hold has passed
    assert service.store.attempts([1]) == {}
    assert service._deferred[1][0] == 0


def test_a_full_scan_cut_short_by_a_newer_event_is_finished_on_the_next_pass(tmp_path):
    # Event 1 is confirmed only after event 2 was scanned past it.
    rows = [(1, "gate", _person_event(consensus=False), _at(90)), (2, "gate", _person_event(), _at(60))]
    service = _service(tmp_path, rows)
    service.store.record(event_id=2, camera_id="gate", event_epoch=0.0, result=CaptureResult(),
                         embedding_model="m", seconds=1.0)
    assert service.next_event(NOW) is None
    assert service._scan_floor == 2
    connection = sqlite3.connect(tmp_path / "survng.sqlite3")
    connection.execute("update events set objects_json = ? where id = 1", (_person_event(),))
    connection.execute("insert into events values (3, 'gate', ?, ?)", (_person_event(), _at(30)))
    connection.commit()
    connection.close()
    service._full_scan_due = 0.0  # the hourly full scan is due
    assert service.next_event(NOW)[0] == 3  # the full scan returns the newer event first
    service.store.record(event_id=3, camera_id="gate", event_epoch=0.0, result=CaptureResult(),
                         embedding_model="m", seconds=1.0)
    assert service.next_event(NOW)[0] == 1


def test_a_malformed_stored_observation_is_skipped():
    from survng.app.face_capture.events import stored_people

    connection = sqlite3.connect(":memory:")
    connection.execute("create table scene_observations (event_id integer, payload_json text, captured_epoch real)")
    connection.executemany("insert into scene_observations values (1, ?, ?)", [
        ("not json", 10.0),
        ("[1, 2]", 10.0),
        (json.dumps({"label": "person", "box": {"x1": 0, "y1": 0, "x2": 10, "y2": 20}}), None),
        (json.dumps({"label": "person", "box": {"x1": 0, "y1": 0, "x2": 10, "y2": 20}}), 11.0),
    ])
    assert stored_people(connection, 1, 10.0, None) == [(1.0, [(0.0, 0.0, 10.0, 20.0)])]


def test_a_failed_event_waits_before_its_next_attempt(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60)), (2, "gate", _person_event(), _at(30))])
    monkeypatch.setattr(service_module, "capture_event", lambda **kwargs: CaptureResult(main_frames=0))
    assert service.run_once(NOW) is False
    assert service.store.attempts([2]) == {2: ("failed", 1, 1)}
    assert service.next_event(NOW)[0] == 1


def test_an_event_whose_epoch_has_not_settled_waits(tmp_path):
    qualification = {"status": "motion_qualification", "motion_qualification": {
        "evidence_frame_at_epoch": NOW.timestamp() - 30.0}}
    objects = json.dumps([json.loads(_person_event())[0], qualification])
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60)), (2, "gate", objects, _at(30))])
    assert service.next_event(NOW)[0] == 1


def test_a_new_capture_version_retries_events_that_used_their_attempts(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    for _ in range(MAX_ATTEMPTS):
        service.store.record_failure(event_id=1, camera_id="gate", event_epoch=0.0, error="boom")
    assert service.next_event(NOW) is None
    monkeypatch.setattr(service_module, "CAPTURE_VERSION", 2)
    service._full_scan_due = 0.0  # a new version arrives with a restart: a full scan
    assert service.next_event(NOW)[0] == 1
    from survng.app.face_capture import store as store_module

    monkeypatch.setattr(store_module, "CAPTURE_VERSION", 2)
    service.store.record_failure(event_id=1, camera_id="gate", event_epoch=0.0, error="boom")
    assert service.store.attempts([1]) == {1: ("failed", 1, 2)}


def test_after_a_full_scan_only_newer_events_are_read_but_waiting_ones_are_kept(tmp_path, monkeypatch):
    rows = [(1, "gate", _person_event(), _at(90)), (2, "gate", _person_event(), _at(60))]
    service = _service(tmp_path, rows)
    for event_id in (1, 2):
        service.store.record(event_id=event_id, camera_id="gate", event_epoch=0.0, result=CaptureResult(),
                             embedding_model="m", seconds=1.0)
    assert service.next_event(NOW) is None
    assert service._scan_floor == 2
    reads = []
    real = service_module.person_events
    monkeypatch.setattr(service_module, "person_events",
                        lambda connection, **kw: reads.append(kw) or real(connection, **kw))
    connection = sqlite3.connect(tmp_path / "survng.sqlite3")
    connection.execute("insert into events values (3, 'gate', ?, ?)", (_person_event(), _at(30)))
    connection.commit()
    connection.close()
    assert service.next_event(NOW)[0] == 3
    assert len(reads) == 1  # one page, stopped at the floor
    # A deferred event keeps the floor below it, so it is not skipped later.
    service._deferred[3] = (1, time.monotonic() + 60)
    assert service.next_event(NOW) is None
    assert service._scan_floor == 2


def test_backlog_shares_one_refresh_and_looks_up_only_window_pages(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(service_module, "CANDIDATE_BATCH", 2)
    service = _service(tmp_path, [(i, "gate", _person_event(), _at(i * 10)) for i in range(1, 6)]
                       + [(99, "gate", _person_event(), _at(1500))])
    pages = []
    attempts = service.store.attempts

    def lookup(ids):
        pages.append(list(ids))
        return attempts(pages[-1])

    monkeypatch.setattr(service.store, "attempts", lookup)
    with ThreadPoolExecutor(max_workers=6) as callers:
        results = list(callers.map(service.backlog, [NOW] * 6))
    assert results == [{"events": 5, "oldest_epoch": (NOW - timedelta(minutes=50)).timestamp()}] * 6
    assert [len(page) for page in pages] == [2, 2, 1]
    assert sorted(event_id for page in pages for event_id in page) == [1, 2, 3, 4, 5]


def test_backlog_streams_the_indexed_window_once(tmp_path, monkeypatch):
    service = _service(tmp_path, [(i, "gate", _person_event(), _at(15)) for i in range(1, 12)])
    with sqlite3.connect(service._events_db_path) as conn:
        conn.execute("create index idx_events_created_at on events(created_at desc)")
    monkeypatch.setattr(service_module, "CANDIDATE_BATCH", 2)
    statements = []
    connect = service._events_connection

    def traced():
        connection = connect()
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(service, "_events_connection", traced)
    assert service.backlog(NOW)["events"] == 11
    reads = [sql for sql in statements if "from events" in sql.lower()]
    assert len(reads) == 1
    assert "order by id" not in reads[0].lower()


def test_the_backlog_counts_only_due_events_that_still_need_a_search(tmp_path):
    service = _service(tmp_path, [
        (1, "gate", _person_event(), _at(60 * 30)),  # older than the catch-up window: never searched
        (2, "gate", _person_event(), _at(300)),
        (3, "gate", _person_event(), _at(200)),  # failed once: tried again
        (4, "gate", _person_event(), _at(100)),  # done
        (5, "gate", _person_event(), _at(90)),  # out of attempts
        (6, "gate", _person_event(consensus=False), _at(80)),
        (7, "gate", _person_event(), _at(0.5)),  # recordings not settled yet: not behind
    ])
    service.store.record(event_id=4, camera_id="gate", event_epoch=0.0, result=CaptureResult(), embedding_model="m", seconds=1.0)
    for event_id in (3, 5, 5, 5):
        service.store.record_failure(event_id=event_id, camera_id="gate", event_epoch=0.0, error="x")
    assert service.backlog(NOW) == {"events": 2, "oldest_epoch": (NOW - timedelta(minutes=300)).timestamp()}
    # The page polls: the count is reused for a while, then read again.
    service.store.record(event_id=2, camera_id="gate", event_epoch=0.0, result=CaptureResult(), embedding_model="m", seconds=1.0)
    assert service.backlog(NOW)["events"] == 2
    service._backlog = None
    assert service.backlog(NOW)["events"] == 1
    service.store.record(event_id=3, camera_id="gate", event_epoch=0.0, result=CaptureResult(), embedding_model="m", seconds=1.0)
    service._backlog = None
    assert service.backlog(NOW) == {"events": 0, "oldest_epoch": None}


def test_a_crop_that_cannot_be_written_leaves_no_files_behind(tmp_path):
    store = FaceCaptureStore(tmp_path)
    good = CapturedFace(track=0, offset=0.0, box=(0, 0, 8, 8), landmarks=[], confidence=0.9, norm=20.0,
                        embedding=np.zeros(512, np.float32), crop=np.zeros((8, 8, 3), np.uint8))
    bad = CapturedFace(track=0, offset=1.0, box=(0, 0, 8, 8), landmarks=[], confidence=0.9, norm=20.0,
                       embedding=np.zeros(512, np.float32), crop=np.empty((0, 0, 3), np.uint8))
    with pytest.raises(Exception):
        store.record(event_id=1, camera_id="gate", event_epoch=0.0, result=CaptureResult(faces=[good, bad]),
                     embedding_model="m", seconds=1.0)
    assert not [path for path in store.crop_dir.rglob("*") if path.is_file()]


def test_an_event_deferred_again_and_again_becomes_a_failed_attempt(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])

    def shed(**kwargs):
        raise InferenceUnavailable("face inference request timed out")

    monkeypatch.setattr(service_module, "capture_event", shed)
    for _ in range(service_module.MAX_CONSECUTIVE_DEFERRALS - 1):
        assert service.capture(*service.next_event(NOW)) is None
        service._deferred[1] = (service._deferred[1][0], 0.0)  # the hold has passed
    assert service.store.attempts([1]) == {}
    service.capture(*service.next_event(NOW))
    assert service.store.attempts([1])[1][:2] == ("failed", 1)


def test_shedding_for_incident_work_never_counts_toward_failure(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])

    def shed(**kwargs):
        raise InferenceShed("face capture shed for incident inference")

    monkeypatch.setattr(service_module, "capture_event", shed)
    for _ in range(3 * service_module.MAX_CONSECUTIVE_DEFERRALS):
        assert service.capture(*service.next_event(NOW)) is None
        service._deferred[1] = (service._deferred[1][0], 0.0)  # the hold has passed
    assert service.store.attempts([1]) == {}


def _searchable_service(tmp_path, monkeypatch, inference):
    """A service whose one event has ten sub-stream and main-stream frames of a person."""
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    service._inference = lambda: inference

    def frames(*args, **kwargs):
        return lambda start, end: ((start + step * (end - start) / 10, np.zeros((200, 200, 3), np.uint8))
                                   for step in range(10))

    monkeypatch.setattr(service_module, "sub_stream_source", frames)
    monkeypatch.setattr(service_module, "main_stream_source", frames)
    return service


class _BusyDevice:
    """Real admission with stand-in workers. An incident starts between answers."""

    def __init__(self, monkeypatch, busy=False):
        self.supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, face_capture_enabled=True, object_worker_count=1))
        self.answered = {"detect": 0, "capture_faces": 0}
        self.waiting = threading.Event()
        self.busy = busy
        gate = self.supervisor._device_condition
        wait = gate.wait
        leave = self.supervisor._leave_device_workload

        def waiting(timeout=None):
            self.waiting.set()
            return wait(timeout)

        def left(workload, route=None):
            leave(workload, route)
            if self.busy and workload is InferenceWorkload.ENRICHMENT:
                assert self.supervisor._enter_device_workload(InferenceWorkload.INCIDENT_INITIAL)

        def answer(operation, **kwargs):
            self.answered[operation] += 1
            if operation == "detect":
                return [{"label": "person", "box": {"x1": 20, "y1": 10, "x2": 180, "y2": 190}}]
            return [{"box": (10.0, 10.0, 70.0, 80.0), "landmarks": [[20.0, 20.0]] * 5, "confidence": 0.9,
                     "norm": 17.0, "embedding": np.ones(512, np.float32)}]

        monkeypatch.setattr(gate, "wait", waiting)
        monkeypatch.setattr(self.supervisor, "_leave_device_workload", left)
        for worker in (*self.supervisor._object_workers, self.supervisor._face):
            monkeypatch.setattr(worker, "request", answer)

    def release(self):
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)


def test_a_busy_device_resumes_the_frame_on_notification_without_rejections(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    kept, answered = {}, {}
    for name in ("idle", "busy"):
        (tmp_path / name).mkdir()
        device = _BusyDevice(monkeypatch, busy=name == "busy")
        service = _searchable_service(tmp_path / name, monkeypatch, device.supervisor)
        with ThreadPoolExecutor(max_workers=1) as pool:
            capture = pool.submit(service.capture, *service.next_event(NOW))
            while not capture.done():
                if device.waiting.wait(0.05):
                    device.waiting.clear()
                    device.release()
            assert capture.result() > 0
        assert service.store.attempts([1])[1][:2] == ("done", 1)
        kept[name] = [(face["track"], face["offset_seconds"], face["norm"]) for face in service.store.faces(1)]
        answered[name] = device.answered
    assert kept["busy"] == kept["idle"]
    assert answered["busy"] == answered["idle"]
    assert min(answered["busy"].values()) > 1
    status = device.supervisor.workload_status()
    assert status["enrichment_sources"]["face_capture"]["rejected"] == 0
    assert status["classes"]["enrichment"]["waited"] == sum(answered["busy"].values()) - 1
    assert status["classes"]["enrichment"]["blocked_ms"] > 0


def test_capacity_wait_is_cumulative_and_another_event_gets_a_turn(tmp_path, monkeypatch):
    from survng.app.inference_runtime import supervisor as runtime

    device = _BusyDevice(monkeypatch, busy=True)
    service = _searchable_service(tmp_path, monkeypatch, device.supervisor)
    with sqlite3.connect(service._events_db_path) as conn:
        conn.execute("insert into events values (?,?,?,?)", (2, "gate", _person_event(), _at(20)))
    gate = device.supervisor._device_condition
    elapsed = 0.0

    def release_after_delay(timeout):
        nonlocal elapsed
        elapsed += min(timeout, 0.04)
        if timeout > 0.04:
            gate.release()
            try:
                device.release()
            finally:
                gate.acquire()

    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(gate, "wait", release_after_delay)
    monkeypatch.setattr(service_module, "CAPTURE_WAIT_SECONDS", 0.10)
    assert service.run_once(NOW) is False
    assert elapsed == pytest.approx(0.10)
    assert sum(device.answered.values()) == 3
    assert service.store.attempts([2]) == {}
    assert service.next_event(NOW)[0] == 1
    device.busy = False
    device.release()
    assert service.run_once(NOW)
    assert service.store.attempts([1])[1][0] == "done"
    # On resumption, completed frames do not need inference again.
    first = device.answered.copy()
    service._deferred.clear()
    with sqlite3.connect(service._events_db_path) as conn:
        conn.execute("insert into events values (?,?,?,?)", (3, "gate", _person_event(), _at(10)))
    # A constant stream of fresh events must not starve the checkpoint.
    assert service.run_once(NOW)
    assert service.store.attempts([2])[2][0] == "done"
    assert service.next_event(NOW)[0] == 3
    assert device.answered["capture_faces"] == 2 * (first["capture_faces"] - 1)


def test_interleaved_events_keep_answers_within_the_checkpoint_limit(tmp_path, monkeypatch):
    import weakref
    from survng.app.face_capture import pipeline

    service = _service(tmp_path, [(i, f"camera{i}", _person_event(), _at(10 * i)) for i in range(1, 5)])
    answered = []
    images = []
    monotonic = 0.0
    available = 0

    def frames(*args, **kwargs):
        def read(start, end):
            for offset in (-0.1, 0.1):
                frame = np.zeros((200, 200, 3), np.uint8)
                images.append(weakref.ref(frame))
                yield offset, frame
        return read

    def answer(kind):
        nonlocal available
        if not available:
            raise InferenceShed("busy")
        available -= 1
        answered.append((service.last_event_id, kind))

    def detect(frame, **kwargs):
        answer("detect")
        return [{"label": "person", "box": {"x1": 20, "y1": 10, "x2": 180, "y2": 190}}]

    def capture(crop):
        answer("face")
        return [{"box": (10.0, 10.0, 70.0, 80.0), "landmarks": [[20.0, 20.0]] * 5, "confidence": 0.9,
                 "norm": 17.0, "embedding": np.ones(512, np.float32)}]

    monkeypatch.setattr(service_module, "main_stream_source", frames)
    monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: monotonic))
    monkeypatch.setattr(service_module, "plan_offsets", lambda *args: [0.0])
    monkeypatch.setattr(pipeline, "MAX_CANDIDATE_BYTES", 1024)
    inference = SimpleNamespace(detect_enrichment=detect, capture_faces=capture)
    service._inference = lambda: inference
    peak = jpeg_peak = 0
    for _ in range(24):
        available = 1
        service.run_once(NOW)
        peak = max(peak, len(service._paused or {}))
        jpeg_peak = max(jpeg_peak, sum(len(entry[-1]) for paused in (service._paused or {}).values()
                                      for entry in paused.progress.checkpoint.found))
        assert all(ref() is None for ref in images)
        if service.processed == 4:
            break
        if available:
            monotonic = min(until for _, until in service._deferred.values() if until > monotonic)
    assert peak == 4 and service.processed == 4 and service.failed == 0
    assert 1024 < jpeg_peak <= 2048
    for event_id in (1, 2, 3, 4):
        assert [kind for event, kind in answered if event == event_id] == ["detect", "face"] * 2
        assert service.store.attempts([event_id])[event_id][:2] == ("done", 1)
        assert len(service.store.faces(event_id)) == 1
    assert not service._paused and not service._deferred


@pytest.mark.parametrize("change", ["unchanged", "plan", "model", "recording", "workers", "stop"])
def test_only_matching_capture_inputs_can_resume_a_saved_answer(tmp_path, monkeypatch, change):
    device = _BusyDevice(monkeypatch, busy=True)
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    service._inference = lambda: device.supervisor
    event = service.next_event(NOW)
    row = {"start_epoch": event[2] - 1, "duration_seconds": 2, "path": str(tmp_path / "clip.mp4")}
    service._recording_rows = lambda *args, **kw: [row] if args[3] == "main" else []
    plan = [0.0]
    monkeypatch.setattr(service_module, "plan_offsets", lambda *args: plan)
    monkeypatch.setattr(service_module, "CAPTURE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(service_module, "main_stream_source", lambda *args: (
        lambda start, end: [(0.0, np.zeros((200, 200, 3), np.uint8))]))
    assert service.capture(*event) is None
    assert device.answered == {"detect": 1, "capture_faces": 0} and service._paused
    device.busy = False
    device.release()
    if change == "stop":
        service.stop()
        assert not service._paused and not service.store.attempts([1])
        return
    if change == "plan":
        plan[0] = 0.05
    elif change == "model":
        service._config().detector.face_capture_embedding_model_path = "new-model.xml"
    elif change == "recording":
        row["duration_seconds"] = 3
    elif change == "workers":
        with patch.object(device.supervisor, "_reconfigure_roles_unfenced"):
            device.supervisor.reconfigure_roles(device.supervisor.config, {"face"})
    assert service.capture(*event) == 1
    assert device.answered == {"detect": 1 if change == "unchanged" else 2, "capture_faces": 1}
    assert not service._paused and service.store.attempts([1])[1][:2] == ("done", 1)


@pytest.mark.parametrize("pressure", ["idle", "pulses", 239.9, 240.0, 240.1, 260.799, 260.8])
def test_three_cameras_drain_without_repeating_work_or_holding_decoders(tmp_path, monkeypatch, pressure):
    from survng.app.inference_runtime import supervisor as runtime

    device = _BusyDevice(monkeypatch)
    service = _searchable_service(tmp_path, monkeypatch, device.supervisor)
    with sqlite3.connect(service._events_db_path) as conn:
        conn.executemany("insert into events values (?,?,?,?)", [
            (2, "back", _person_event(), _at(25)), (3, "front", _person_event(), _at(20)),
        ])
    clock = 0.0
    decoders = 0
    held = 0.0
    incident = InferenceWorkload.INCIDENT_INITIAL
    gate = device.supervisor._device_condition
    release = device.supervisor._leave_device_workload
    periods = []
    if pressure == "pulses":
        periods = [(round(4.2 * i, 3), round(4.2 * i + 4, 3)) for i in range(60)]
    elif pressure != "idle":
        periods = [(0.0, pressure)]
    end = periods[-1][1] if periods else 0.0
    busy_until = None

    def advance(seconds):
        nonlocal clock, busy_until
        clock = round(clock + seconds, 8)
        if busy_until is not None and clock >= busy_until:
            release(incident)
            busy_until = None
        while periods and periods[0][0] <= clock:
            _, until = periods.pop(0)
            if clock < until:
                assert device.supervisor._enter_device_workload(incident)
                busy_until = until

    def leave(workload, route=None):
        release(workload, route)
        if workload is InferenceWorkload.ENRICHMENT:
            assert busy_until is None
            advance(0.02)

    def wait(timeout):
        nonlocal held
        assert busy_until is not None
        delay = min(timeout, busy_until - clock)
        if decoders:
            held += delay
        gate.release()
        try:
            advance(max(1e-8, delay))
        finally:
            gate.acquire()

    def source(*args, **kwargs):
        def frames(start, end):
            nonlocal decoders
            decoders += 1
            try:
                for step in range(10):
                    yield start + step * (end - start) / 10, np.full((200, 200, 3), step, np.uint8)
            finally:
                decoders -= 1
        return frames

    for module in (service_module, runtime):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(service_module, "sub_stream_source", source)
    monkeypatch.setattr(service_module, "main_stream_source", source)
    monkeypatch.setattr(device.supervisor, "_leave_device_workload", leave)
    monkeypatch.setattr(gate, "wait", wait)
    advance(0)
    turns = []
    for _ in range(30):
        worked = service.run_once(NOW + timedelta(seconds=clock))
        turns.append(service.last_event_id)
        assert not decoders
        if service.processed == 3:
            break
        if not service._wake.is_set():
            advance(service_module.BETWEEN_EVENTS_SECONDS if worked else service_module.IDLE_SECONDS)
        service._wake.clear()
    assert service.processed == 3 and not service.failed
    assert sorted(turns[:3]) == [1, 2, 3]
    assert device.answered == {"detect": 270, "capture_faces": 270}
    assert clock <= end + 12.81
    assert held <= (3.01 if pressure == "pulses" else 0.26)
    assert not service._paused and not service._deferred
    assert all(service.store.attempts([i])[i][:2] == ("done", 1) for i in (1, 2, 3))
    assert all(service.store.faces(i) for i in (1, 2, 3))


def test_waiting_loop_observes_a_due_retry_before_the_next_idle_poll(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    clock = 100.0
    waits = []
    monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: clock))
    service._hold(1, 0, 0.001)
    monkeypatch.setattr(service, "run_once", lambda: False)

    def wait(delay):
        waits.append(delay)
        service._stop.set()

    monkeypatch.setattr(service._wake, "wait", wait)
    service._run()
    assert waits == pytest.approx([0.001])


def test_immediate_sheds_without_answers_do_not_block_a_fifth_event(tmp_path, monkeypatch):
    service = _service(tmp_path, [(i, f"camera{i}", _person_event(), _at(10 * i)) for i in range(1, 6)])
    device = _BusyDevice(monkeypatch)
    service._inference = lambda: device.supervisor
    seen = []

    def detect(*args, **kwargs):
        seen.append(service.last_event_id)
        if len(seen) <= 4:
            raise InferenceShed("busy")
        return []

    monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(service_module, "main_stream_source", lambda *a, **k: (
        lambda start, end: [(0.0, np.zeros((200, 200, 3), np.uint8))]))
    monkeypatch.setattr(service_module, "plan_offsets", lambda *a: [0.0])
    monkeypatch.setattr(device.supervisor, "detect_enrichment", detect)
    for _ in range(4):
        assert not service.run_once(NOW)
    assert len(set(seen)) == 4
    assert service.run_once(NOW)
    assert set(seen) == set(range(1, 6))
    assert service.store.attempts([service.last_event_id])[service.last_event_id][:2] == ("done", 1)


def test_model_downtime_preserves_all_held_events_until_capacity_returns(tmp_path, monkeypatch):
    device = _BusyDevice(monkeypatch, busy=True)
    service = _searchable_service(tmp_path, monkeypatch, device.supervisor)
    with sqlite3.connect(service._events_db_path) as conn:
        conn.executemany("insert into events values (?,?,?,?)", [
            (2, "back", _person_event(), _at(25)), (3, "front", _person_event(), _at(20)),
        ])
    monkeypatch.setattr(service_module, "CAPTURE_WAIT_SECONDS", 0.01)
    for event_id in (3, 2, 1):
        assert not service.run_once(NOW)
        assert service.last_event_id == event_id
        device.release()
    device.busy = False
    service._deferred.clear()
    with patch.object(device.supervisor, "face_capture_unavailable", return_value="model offline"):
        for _ in range(3):
            assert not service.run_once(NOW)
    assert not service.store.attempts([1, 2, 3])
    assert set(service._paused) == {1, 2, 3}
    assert device.answered == {"detect": 3, "capture_faces": 0}
    assert all(service.run_once(NOW) for _ in range(3))
    assert device.answered == {"detect": 270, "capture_faces": 270}
    assert not service._paused and not service._deferred


def test_replacement_before_publication_forces_a_fresh_lookup(tmp_path, monkeypatch):
    from survng.app.face_capture.pipeline import _StreamSource

    device = _BusyDevice(monkeypatch)
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    service._inference = lambda: device.supervisor
    event = service.next_event(NOW)
    path = tmp_path / "file.mp4"
    path.write_bytes(b"a")
    row = {"path": str(path), "start_epoch": event[2] - 1, "duration_seconds": 2}
    lookup = Mock(side_effect=lambda *args, **kw: [row] if args[3] == "main" else [])
    service._recording_rows = lookup
    monkeypatch.setattr(service_module, "plan_offsets", lambda *args: [0.0])
    monkeypatch.setattr(_StreamSource, "_size", lambda *_: (200, 200))

    def frames(*args, **kwargs):
        yield 1.0, np.zeros((200, 200, 3), np.uint8)
        if path.read_bytes() == b"a":
            new = tmp_path / "new.mp4"
            new.write_bytes(b"b")
            new.replace(path)

    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", frames)
    assert service.capture(*event) is None
    assert not service.store.attempts([1]) and not service._paused
    assert service.capture(*event) == 1
    assert lookup.call_count == 4
    assert device.answered == {"detect": 2, "capture_faces": 2}
    assert service.store.attempts([1])[1][:2] == ("done", 1)


@pytest.mark.parametrize("change", [
    "uncertain", "clock", "during_size", "during_sub", "missing_sub", "empty_sub", "after_staging",
    "during_publication", "clock_during_publication", "pending_clock_during_publication",
])
def test_capture_checks_frozen_recordings_before_open_and_publication(tmp_path, monkeypatch, change):
    from survng.app.face_capture.pipeline import _StreamSource
    from survng.app.recording_names import write_clock_fault

    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    device = _BusyDevice(monkeypatch)
    service._inference = lambda: device.supervisor
    event = service.next_event(NOW)
    generation = "c" * 32
    main = tmp_path / "2026-12-25" / "08" / f"20261225-085501.000000+0000-{generation}-000000000.mp4"
    main.parent.mkdir(parents=True)
    main.write_bytes(b"main")
    sub = tmp_path / "sub.mp4"
    if change != "missing_sub":
        sub.write_bytes(b"sub")
    if change == "clock":
        write_clock_fault(tmp_path, generation, 0)
    opened = []
    measured = []

    def rows(camera, low, high, source, **kwargs):
        path = main if source == "main" else sub
        return [{"path": str(path), "start_epoch": event[2] - 1, "duration_seconds": 2,
                 "timing_uncertain": source == "main" and change == "uncertain"}]

    def dimensions(path):
        measured.append(path)
        if change == "during_size":
            main.write_bytes(b"replacement")
        return 200, 200

    def decode(_ffmpeg, path, *args, **kwargs):
        opened.append(path)
        if path == sub:
            if change == "during_sub":
                main.write_bytes(b"replacement")
            return
        if change in ("missing_sub", "empty_sub"):
            sub.write_bytes(b"new file")
        yield 1.0, np.zeros((200, 200, 3), np.uint8)

    replace = service.store._replace_faces

    def publish(**kwargs):
        if change == "after_staging":
            assert kwargs["written"]
            write_clock_fault(tmp_path, generation, 0)
        return replace(**kwargs)

    if change in ("during_publication", "clock_during_publication", "pending_clock_during_publication"):
        from survng.app.face_capture import crop_files
        from survng.app.recording_process.recorder import Recorder

        recorder = Recorder("ffmpeg", tmp_path)
        service._recording_time_uncertain = recorder.recording_time_uncertain

        transfer = crop_files.publish

        def change_during_publication(*args):
            transfer(*args)
            if change == "pending_clock_during_publication":
                recorder._remember_clock_fault(generation, 0)
            elif change == "clock_during_publication":
                write_clock_fault(tmp_path, generation, 0)
            else:
                main.write_bytes(b"replaced")

        monkeypatch.setattr(crop_files, "publish", change_during_publication)

    service._recording_rows = rows
    monkeypatch.setattr(service_module, "plan_offsets", lambda *args: [0.0])
    monkeypatch.setattr("survng.app.recording_media.mp4_video_dimensions", dimensions)
    monkeypatch.setattr(_StreamSource, "_size", lambda _, path: (200, 200) if path.exists() else None)
    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", decode)
    monkeypatch.setattr(service.store, "_replace_faces", publish)
    assert service.capture(*event) is None
    if change == "pending_clock_during_publication":
        assert service._deferred[1][0] == 0 and service._wake.is_set()
    if change in ("clock", "uncertain"):
        assert measured == []
    if change in ("clock", "uncertain", "during_size", "during_sub"):
        assert main not in opened and not any(device.answered.values())
    else:
        assert main in opened
    assert not service._paused and service.failed == 0 and not service.store.attempts([1])
    assert not list(service.store.crop_dir.rglob("*.jpg"))


@pytest.mark.parametrize("persisted", [False, True])
def test_offline_face_reader_respects_local_clock_cutoff_without_media_marker(tmp_path, persisted):
    from survng.app.face_capture.__main__ import _rows_reader
    from survng.app.recording_process.recorder import Recorder

    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    root = recorder._camera_dir("gate", "main") / "2026-12-25" / "08"
    root.mkdir(parents=True)
    generation = "c" * 32
    files = [root / f"20261225-0855{i:02d}.000000+0000-{generation}-{i:09d}.mp4" for i in (1, 2)]
    for path in files:
        path.write_bytes(b"x" * 2048)
    rows = recorder._recording_rows_for_files("gate", "main", files, writer_closed=True)
    recorder._store_recording_rows("gate", "main", rows)
    read = _rows_reader(recorder.index_path, "gate")
    start = recorder.recording_start_epoch(files[0])
    assert len(read("main", start, start + 20)) == 2
    recorder._remember_clock_fault(generation, 2)
    if persisted:
        recorder._persist_clock_fault(generation, 2)
    assert [row["path"] for row in read("main", start, start + 20)] == [str(files[0])]


@pytest.mark.parametrize("withdraw", ["after_capture", "before_commit"])
def test_offline_seed_defers_a_clock_withdrawn_before_publication(tmp_path, monkeypatch, withdraw):
    from survng.app.face_capture import __main__ as cli
    from survng.app.recording_frame_runs import file_generation
    from survng.app.recording_process.recorder import Recorder

    recorder = Recorder("ffmpeg", tmp_path)
    event = datetime.now(timezone.utc) - timedelta(hours=1)
    _database(tmp_path, [(1, "gate", _person_event(), event.isoformat())])
    config = tmp_path / "config.json"
    config.write_text('{"detector": {}}')
    generation = "c" * 32
    path = tmp_path / f"20261225-085502.000000+0000-{generation}-000000002.mp4"
    path.write_bytes(b"recording")

    def capture(**kwargs):
        result = CaptureResult(main_frames=1, recording_generations={path: file_generation(path)})
        if withdraw == "after_capture":
            recorder._remember_clock_fault(generation, 2)
        return result

    if withdraw == "before_commit":
        upsert = FaceCaptureStore._upsert_event

        def revoke(*args, **kwargs):
            upsert(*args, **kwargs)
            recorder._remember_clock_fault(generation, 2)

        monkeypatch.setattr(FaceCaptureStore, "_upsert_event", staticmethod(revoke))

    monkeypatch.setattr(cli.os, "nice", lambda _: None)
    monkeypatch.setenv("OV_CPU_THREADS_NUM", "1")
    monkeypatch.setattr(cli, "_People", Mock())
    monkeypatch.setattr("survng.app.face_capture.engine.FaceCaptureEngine", Mock(return_value=Mock(
        ready=True, embedding_model="m")))
    monkeypatch.setattr(cli, "capture_event", capture)
    assert cli.main([str(tmp_path), "--recording-index", str(recorder.index_path), "--config", str(config),
                     "--store-dir", str(tmp_path), "--cameras", "all", "--seed"]) == 0
    assert recorder.recording_time_uncertain(path)
    assert not FaceCaptureStore(tmp_path).attempts([1])


@pytest.mark.parametrize("cancel", ["seed", "stop", "before_commit"])
def test_cancellation_after_staging_preserves_previous_crops_and_attempts(tmp_path, monkeypatch, cancel):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(1500))])
    seed = service.store.create_seed(start_epoch=NOW.timestamp() - 2 * 86400,
                                     end_epoch=NOW.timestamp(), cameras=["gate"], total=1)
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [], 0.9, 17.0, np.ones(512, np.float32),
                        np.zeros((50, 50, 3), np.uint8))
    if cancel == "before_commit":
        from survng.app.face_capture import crop_files

        service.store.record(event_id=1, camera_id="gate", event_epoch=NOW.timestamp(),
                             result=CaptureResult(faces=[face]), embedding_model="old", seconds=1)
        with sqlite3.connect(service.store.path) as connection:
            connection.execute("update face_capture_events set capture_version=0 where event_id=1")
        transfer = crop_files.publish

        def stop_after_transfer(*args):
            transfer(*args)
            service._stop.set()

        monkeypatch.setattr(crop_files, "publish", stop_after_transfer)
    before = service.store.attempts([1])
    original = list(service.store.crop_dir.rglob("*.jpg"))
    monkeypatch.setattr(service_module, "capture_event", lambda **kwargs: CaptureResult(faces=[face], main_frames=1))
    replace = service.store._replace_faces

    def publish(**kwargs):
        assert kwargs["written"]
        if cancel == "seed":
            service.store.set_seed_state(seed, "cancelled")
        elif cancel == "stop":
            service._stop.set()
        return replace(**kwargs)

    monkeypatch.setattr(service.store, "_replace_faces", publish)
    assert not service.run_once(NOW)
    assert not service._paused and not service.failed and service.store.attempts([1]) == before
    assert list(service.store.crop_dir.rglob("*.jpg")) == original
    assert [Path(row["crop_path"]) for row in service.store.faces(1)] == original
    assert service.store.seeds()[0]["state"] == "cancelled" if cancel == "seed" else service._stop.is_set()
    assert service.store.seeds()[0]["processed"] == 0


def test_a_seed_cancelled_during_the_last_model_call_cannot_publish(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(1500))])
    seed = service.store.create_seed(start_epoch=NOW.timestamp() - 2 * 86400,
                                     end_epoch=NOW.timestamp(), cameras=["gate"], total=1)

    def cancel(**kwargs):
        service.store.set_seed_state(seed, "cancelled")
        return CaptureResult(main_frames=1)

    monkeypatch.setattr(service_module, "capture_event", cancel)
    assert not service.run_once(NOW)
    assert not service._paused and not service._deferred and not service.store.attempts([1])


def test_a_cancelled_seed_cannot_resume_an_old_checkpoint(tmp_path, monkeypatch):
    device = _BusyDevice(monkeypatch, busy=True)
    service = _searchable_service(tmp_path, monkeypatch, device.supervisor)
    monkeypatch.setattr(service_module, "CAPTURE_WAIT_SECONDS", 0.01)
    with sqlite3.connect(service._events_db_path) as conn:
        conn.execute("update events set created_at=?", (_at(1500),))
    seed = service.store.create_seed(start_epoch=NOW.timestamp() - 2 * 86400,
                                     end_epoch=NOW.timestamp(), cameras=["gate"], total=1)
    assert not service.run_once(NOW)
    assert service._paused is not None
    service.store.set_seed_state(seed, "cancelled")
    service._deferred.clear()
    assert not service.run_once(NOW)
    assert service._paused is None
    assert service.store.attempts([1]) == {}


def test_saturation_sets_the_event_aside_without_an_attempt(tmp_path, monkeypatch):
    device = _BusyDevice(monkeypatch, busy=True)
    service = _searchable_service(tmp_path, monkeypatch, device.supervisor)
    monkeypatch.setattr(service_module, "CAPTURE_WAIT_SECONDS", 0.05)
    assert service.capture(*service.next_event(NOW)) is None
    status = device.supervisor.workload_status()
    assert status["enrichment_sources"]["face_capture"]["rejected"] == 1
    assert status["classes"]["enrichment"]["waited"] == 1
    assert service.store.attempts([1]) == {}
    assert service._deferred[1][0] == 0


def test_stopping_interrupts_an_admission_wait(tmp_path, monkeypatch):
    device = _BusyDevice(monkeypatch, busy=True)
    service = _searchable_service(tmp_path, monkeypatch, device.supervisor)
    outcome = []
    thread = threading.Thread(target=lambda: outcome.append(service.capture(*service.next_event(NOW))))
    thread.start()
    assert device.waiting.wait(5)
    service._stop.set()
    thread.join(2)
    assert not thread.is_alive() and outcome == [None]
    assert service.store.attempts([1]) == {} and 1 not in service._deferred


def test_a_detector_failure_is_not_retried_like_a_refusal(tmp_path, monkeypatch):
    service = _searchable_service(tmp_path, monkeypatch, None)
    failing = Mock(return_value=[{"status": "detector_unavailable", "error": "worker died"}])
    service._inference = lambda: SimpleNamespace(detect_enrichment=failing, capture_faces=None)
    assert service.capture(*service.next_event(NOW)) is None
    assert failing.call_count == 1
    assert service._deferred[1][0] == 1  # counted toward failure, as before


def test_moments_another_event_of_the_visit_captured_are_skipped(tmp_path, monkeypatch):
    """Overlapping events of one visit share frames; a covered moment is not captured twice."""
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60)), (2, "gate", _person_event(), _at(60))])
    with sqlite3.connect(service._events_db_path) as connection:
        connection.executescript(
            "create table scene_event_membership (event_id integer primary key, episode_id text);"
            "insert into scene_event_membership values (1, 'visit'), (2, 'visit');")
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [], 0.9, 17.0, np.ones(512, np.float32), np.zeros((20, 20, 3), np.uint8))
    event_epoch = (NOW - timedelta(minutes=60)).timestamp()
    # Event 1 decoded the moment at +0.5 s.
    service.store.record(event_id=1, camera_id="gate", event_epoch=event_epoch,
                         result=CaptureResult(faces=[face], moments=[0.5], decoded_moments=[0.5]),
                         embedding_model="m", seconds=1.0)
    seen = {}

    def fake_capture(**kwargs):
        covered = kwargs["covered"]
        # The same moment (within 0.25 s) is covered; a nearby other one is not.
        seen["covered"] = (covered(0.5), covered(0.6), covered(1.0))
        # Every moment it chose was covered: nothing decoded, nothing failed.
        return CaptureResult(covered_moments=2)

    monkeypatch.setattr(service_module, "capture_event", fake_capture)
    service.capture(2, "gate", event_epoch, {})
    assert seen["covered"] == (True, True, False)
    assert service.store.attempts([2])[2][0] == "done"
    assert service.store.faces(2) == []


def test_faces_grouped_on_a_later_pass_still_hand_their_names_on(tmp_path):
    handed = []
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    service._on_identities = lambda *args: handed.append(args)
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [], 0.9, 17.0, np.ones(512, np.float32), np.zeros((20, 20, 3), np.uint8))
    service.store.record(event_id=1, camera_id="gate", event_epoch=123.0,
                         result=CaptureResult(faces=[face]), embedding_model="m", seconds=1.0)
    # A failed grouping hands nothing on (it would record no names).
    with patch.object(type(service.groups), "assign", side_effect=RuntimeError("database is locked")):
        assert service._group(1) is None
    assert handed == []
    service._hand_off(service._group(None) or ())
    assert handed == [(1, "gate", 123.0)]


def test_without_an_episode_nothing_counts_as_covered(tmp_path):
    from survng.app.face_capture.events import same_visit_events

    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60))])
    with sqlite3.connect(service._events_db_path) as connection:
        assert same_visit_events(connection, 1) == []  # no scene tables at all


def _manager_for_identities(faces, recorded=()):
    from survng.app.manager import AppManager

    manager = AppManager.__new__(AppManager)
    manager._event_identity_faces = lambda event_id: faces
    manager.events = SimpleNamespace(update_scene_identities=Mock(), scene_identities_of=Mock(return_value=list(recorded)))
    manager.config = SimpleNamespace(detector=SimpleNamespace(camera_transition_routes=[]))
    manager.state_events = SimpleNamespace(publish=Mock())
    manager.mqtt = SimpleNamespace(publish=Mock())
    manager._refresh_incident_notification = Mock()
    return manager


FACE_A = {"observation_id": 5, "person_id": 1, "name": "Person A", "confidence": 0.7,
          "status": "automatic", "review_status": "auto_identified", "origin": "face_capture"}


def test_names_a_live_event_gains_are_announced_once_and_refresh_its_incident():
    manager = _manager_for_identities([FACE_A])
    manager._face_capture_identities(9, "gate", time.time() - 60)
    manager.mqtt.publish.assert_called_once()
    topic, payload = manager.mqtt.publish.call_args.args
    assert topic == "events/identity" and payload["action"] == "assigned" and payload["name"] == "Person A"
    manager._refresh_incident_notification.assert_called_once_with("gate", 9)
    # Handed off again (a recapture) with the same names: nothing to announce.
    again = _manager_for_identities([FACE_A], recorded=[{**FACE_A, "identity_id": 1_000_000_001}])
    again._face_capture_identities(9, "gate", time.time() - 60)
    again.mqtt.publish.assert_not_called()
    again._refresh_incident_notification.assert_not_called()


def test_a_name_a_live_event_lost_is_announced_cleared():
    manager = _manager_for_identities([], recorded=[{**FACE_A, "identity_id": 1_000_000_001}])
    manager._face_capture_identities(9, "gate", time.time())
    assert manager.events.update_scene_identities.call_args.args[:2] == (9, [])
    payload = manager.mqtt.publish.call_args.args[1]
    assert payload["action"] == "cleared" and payload["active"] is False and payload["person_id"] == 1
    manager._refresh_incident_notification.assert_called_once_with("gate", 9)


def test_names_of_a_past_event_are_recorded_without_notifying_again():
    manager = _manager_for_identities([FACE_A])
    manager._face_capture_identities(9, "gate", time.time() - 7 * 24 * 3600)
    manager.events.update_scene_identities.assert_called_once()
    manager.mqtt.publish.assert_not_called()
    manager._refresh_incident_notification.assert_not_called()


def test_a_failed_hand_off_is_queued_for_the_name_sync(tmp_path):
    from survng.app.face_capture.store import FaceCaptureStore

    manager = _manager_for_identities([FACE_A])
    manager.events.update_scene_identities.side_effect = RuntimeError("database is locked")
    manager.face_capture = SimpleNamespace(store=FaceCaptureStore(tmp_path))
    manager._start_identity_sync = Mock()
    manager._face_capture_identities(9, "gate", time.time())
    assert manager.face_capture.store.identity_sync_batch() == [(9, 1)]
    manager._start_identity_sync.assert_called_once()
    manager.mqtt.publish.assert_not_called()


def test_people_page_edits_sync_names_through_one_worker_with_the_latest_names(tmp_path):
    import threading as threading_module

    from survng.app.face_capture.store import FaceCaptureStore

    manager = _manager_for_identities([])
    store = FaceCaptureStore(tmp_path)
    manager.face_capture = SimpleNamespace(store=store, has_store=lambda: True)
    names = {"current": [{"name": "first"}]}
    manager._event_identity_faces = lambda event_id: names["current"]
    manager._identity_sync_lock = threading_module.Lock()
    manager._identity_sync_running = False
    manager._stopping = manager._closed = False
    started = []
    with patch("survng.app.manager.threading.Thread",
               lambda target, **_kw: SimpleNamespace(start=lambda: started.append(target))):
        manager.sync_face_identities([7, 8])
        manager.sync_face_identities([7])  # a second edit before the worker ran
        assert len(started) == 1  # one worker
        names["current"] = [{"name": "second"}]  # the later edit's names
        started[0]()
    written = {call.args[0]: call.args[1] for call in manager.events.update_scene_identities.call_args_list}
    assert written == {7: [{"name": "second"}], 8: [{"name": "second"}]}
    # One notice for the batch.
    assert manager.state_events.publish.call_count == 1
    assert manager.state_events.publish.call_args.args[1]["event_ids"] == [7, 8]
    manager.mqtt.publish.assert_not_called()
    assert manager._identity_sync_running is False and not store.identity_sync_pending()


def test_queued_name_syncs_survive_a_reload_and_resume_at_start(tmp_path):
    import threading as threading_module

    from survng.app.face_capture.store import FaceCaptureStore

    store = FaceCaptureStore(tmp_path)
    store.queue_identity_sync([3])  # left by a generation that stopped
    manager = _manager_for_identities([])
    manager.face_capture = SimpleNamespace(store=store, has_store=lambda: True)
    manager._identity_sync_lock = threading_module.Lock()
    manager._identity_sync_running = False
    manager._stopping = manager._closed = False
    started = []
    with patch("survng.app.manager.threading.Thread",
               lambda target, **_kw: SimpleNamespace(start=lambda: started.append(target))):
        manager._resume_identity_sync()
        started[0]()
    assert manager.events.update_scene_identities.call_args.args[0] == 3
    assert not store.identity_sync_pending()


def test_a_failed_name_sync_stays_queued_for_a_later_try(tmp_path):
    import threading as threading_module

    from survng.app.face_capture.store import FaceCaptureStore

    store = FaceCaptureStore(tmp_path)
    manager = _manager_for_identities([])
    manager.events.update_scene_identities.side_effect = RuntimeError("database is locked")
    manager.face_capture = SimpleNamespace(store=store, has_store=lambda: True)
    manager._identity_sync_lock = threading_module.Lock()
    manager._identity_sync_running = False
    manager._stopping = manager._closed = False
    started, retries = [], []
    with patch("survng.app.manager.threading.Thread",
               lambda target, **_kw: SimpleNamespace(start=lambda: started.append(target))), \
            patch("survng.app.manager.threading.Timer",
                  lambda seconds, function: SimpleNamespace(start=lambda: retries.append((seconds, function)))):
        manager.sync_face_identities([4])
        started[0]()
    assert store.identity_sync_batch() == [(4, 1)]  # still queued
    assert manager._identity_sync_running is False and len(started) == 1  # stopped, not respun
    # ... and tries again by itself a minute later.
    assert [seconds for seconds, _ in retries] == [60.0]


def test_a_sync_done_for_an_older_version_keeps_the_newer_queueing(tmp_path):
    from survng.app.face_capture.store import FaceCaptureStore

    store = FaceCaptureStore(tmp_path)
    store.queue_identity_sync([5])
    [(event_id, version)] = store.identity_sync_batch()
    store.queue_identity_sync([5])  # an edit while the worker had it
    store.identity_sync_done(event_id, version)
    assert store.identity_sync_batch() == [(5, 2)]


def test_a_recapture_that_no_longer_decodes_a_moment_recaptures_who_skipped_it(tmp_path):
    from survng.app.face_capture.store import FaceCaptureStore

    store = FaceCaptureStore(tmp_path)
    store.record(event_id=1, camera_id="gate", event_epoch=100.0,
                 result=CaptureResult(moments=[0.5], decoded_moments=[0.5]), embedding_model="m", seconds=1.0)
    store.record(event_id=2, camera_id="gate", event_epoch=100.0, result=CaptureResult(covered_moments=1),
                 embedding_model="m", seconds=1.0, covered_by=[1])
    store.record(event_id=1, camera_id="gate", event_epoch=100.0,
                 result=CaptureResult(moments=[0.5], decoded_moments=[]), embedding_model="m", seconds=1.0)
    assert store.attempts([2])[2][2] == 0


def test_names_come_from_face_capture():
    from survng.app.manager import FACE_CAPTURE_IDENTITY_OFFSET, AppManager

    manager = AppManager.__new__(AppManager)
    capture_rows = [{"event_id": 9, "person_id": 3, "person_name": "Person A", "source": "face_capture",
                     "auto_identified": True, "review_status": "auto_identified", "match_confidence": 0.6}]
    manager.face_capture = SimpleNamespace(groups=SimpleNamespace(identity_observations=lambda ids: capture_rows),
                                           has_store=lambda: True)
    assert manager.face_identity_observations([9])[0]["person_name"] == "Person A"
    # A host that never captured has no store and no names.
    manager.face_capture = SimpleNamespace(has_store=lambda: False)
    assert manager.face_identity_observations([9]) == []
    manager.face_capture = SimpleNamespace(groups=SimpleNamespace(identity_observations=lambda ids: capture_rows),
                                           has_store=lambda: True)
    # Everywhere a person keeps their id; only scene identities, which join
    # episodes by id, give face capture's people ids of their own.
    manager.config = SimpleNamespace(detector=SimpleNamespace(
        face_capture_enabled=True, camera_transition_routes=[]))
    [face] = manager._event_identity_faces(9)
    assert face["identity_id"] == 3 and face["person_id"] == 3
    manager.events = SimpleNamespace(update_scene_identities=Mock())
    manager._record_scene_identities(9, [face])
    [recorded] = manager.events.update_scene_identities.call_args.args[1]
    assert recorded["identity_id"] == FACE_CAPTURE_IDENTITY_OFFSET + 3


def test_an_event_that_skipped_a_removed_events_moments_is_captured_again(tmp_path):
    from survng.app.face_capture.store import FaceCaptureStore

    store = FaceCaptureStore(tmp_path)
    face = CapturedFace(0, 0.5, (0, 0, 60, 60), [], 0.9, 17.0, np.ones(512, np.float32), np.zeros((20, 20, 3), np.uint8))
    store.record(event_id=1, camera_id="gate", event_epoch=100.0,
                 result=CaptureResult(faces=[face], moments=[0.5], decoded_moments=[0.5]),
                 embedding_model="m", seconds=1.0)
    store.record(event_id=2, camera_id="gate", event_epoch=100.0, result=CaptureResult(covered_moments=1),
                 embedding_model="m", seconds=1.0, covered_by=[1])
    assert store.decoded_moments("gate", [1], 0, 1000) == [(1, 100.5)]
    store.forget_events([1])
    state, attempts, version = store.attempts([2])[2]
    assert version == 0 and attempts == 0  # taken again, as after a version change
    assert store.decoded_moments("gate", [1], 0, 1000) == []


def test_events_reset_for_recapture_are_reached_before_the_next_full_scan(tmp_path):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(60)), (2, "gate", _person_event(), _at(60))])
    service.store.record(event_id=1, camera_id="gate", event_epoch=100.0,
                         result=CaptureResult(moments=[0.5], decoded_moments=[0.5]), embedding_model="m", seconds=1.0)
    service.store.record(event_id=2, camera_id="gate", event_epoch=100.0, result=CaptureResult(covered_moments=1),
                         embedding_model="m", seconds=1.0, covered_by=[1])
    assert service.next_event(NOW) is None  # both done; the floor moves past them
    service.store.forget_events([1])
    candidate = service.next_event(NOW)
    assert candidate is not None and candidate[0] == 2


def test_names_queued_elsewhere_are_noticed_by_the_capture_pass(tmp_path, monkeypatch):
    # Include a freshly booted host. Zero is a valid first reading.
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 59.0, 60.0]
    monkeypatch.setattr(service_module, "time", clock)
    noticed = []
    service = _service(tmp_path, [])
    service._on_sync_queued = lambda: noticed.append(True)
    service.store.queue_identity_sync([3])  # e.g. by the offline seed
    service._check_sync_queue()
    assert noticed == [True]
    service._check_sync_queue()  # within the minute: not again
    assert noticed == [True]
    service._check_sync_queue()
    assert noticed == [True, True]


def test_delayed_crop_unlink_still_hands_off_names_and_retries_when_idle(tmp_path, monkeypatch):
    service = _service(tmp_path, [(1, "gate", _person_event(), _at(30))])
    handed = []
    service._on_identities = lambda *args: handed.append(args)
    face = CapturedFace(0, 0.5, (0, 0, 8, 8), [], 0.9, 17.0, np.ones(512, np.float32), np.zeros((8, 8, 3), np.uint8))
    monkeypatch.setattr(service_module, "capture_event", lambda **kwargs: CaptureResult(faces=[face]))
    assert service.capture(1, "gate", 123.0, {}) == 1
    old = Path(service.store.faces(1)[0]["crop_path"])
    [group] = service.groups.groups("unnamed")["groups"]
    service.groups.name_group(group["id"], "A")
    handed.clear()
    with patch("os.unlink", side_effect=PermissionError("temporary")):
        assert service.capture(1, "gate", 123.0, {}) == 1
    assert handed == [(1, "gate", 123.0)] and service.failed == 0
    assert service.store.attempts([1])[1][:2] == ("done", 2)
    assert [(p["name"], p["faces"]) for p in service.groups.people()] == [("A", 1)]
    new = Path(service.store.faces(1)[0]["crop_path"])
    parked = old.parent / ".retiring" / old.name
    assert parked.is_file() and not old.exists() and new != old
    assert not service.run_once(NOW)
    assert not old.exists() and not parked.exists() and new.is_file()
    assert handed == [(1, "gate", 123.0)]
    assert service.store.forget_events([1]) == 1
    assert not service.groups.people() and not new.exists()
