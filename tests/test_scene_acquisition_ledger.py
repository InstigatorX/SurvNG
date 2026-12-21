import sqlite3
import threading
from unittest.mock import patch

import pytest

from survng.app.event_store.scene_acquisition import EventStoreSceneAcquisitionMixin


class Ledger(EventStoreSceneAcquisitionMixin):
    def __init__(self, root):
        self.storage_dir=root
        self.db_path=root/"ledger.db"
        self._lock=threading.RLock()
        self._init_scene_acquisition_db()

    def _connect(self):
        conn=sqlite3.connect(self.db_path)
        conn.row_factory=sqlite3.Row
        conn.execute("pragma foreign_keys=on")
        return conn


def observed(confidence=.3):
    return {"label":"chair","confidence":confidence,"frame_source":"live",
            "captured_at_epoch":100,"box":{"x1":1,"y1":2,"x2":3,"y2":4}}


def sample(ledger, key="s", *, observations=None, **extra):
    return ledger.acquire_scene_sample(sample_id=key,camera_id="gate",captured_epoch=100,
        source="discovery",status="complete",observations=[observed()] if observations is None else observations,**extra)


def decision(ledger, key="d", samples=("s",), verdict="supported"):
    return ledger.record_scene_activity_decision(decision_id=key,sample_ids=samples,verdict=verdict,
        activity_epoch=100,reason="measured movement",policy_version="test-v1")


def enqueue(ledger, key="s", **extra):
    return ledger.enqueue_scene_candidate("gate",seed_sample_id=key,start_epoch=95,end_epoch=110,
        deadline_epoch=200,available_at_epoch=100,**extra)


def test_acquisition_without_event_or_incident_and_first_write_replay(tmp_path):
    ledger=Ledger(tmp_path)
    first=sample(ledger)
    replay=sample(ledger,observations=[observed(.9)])
    assert first["created"] and not replay["created"]
    assert replay["observations"][0]["confidence"] == .3
    assert Ledger(tmp_path).scene_sample("s")["observation_ids"] == first["observation_ids"]
    with ledger._connect() as conn:
        assert not conn.execute("select 1 from sqlite_master where name='scene_incidents'").fetchone()
        assert ledger._scene_sample(conn,"s")["id"] == "s"
        assert len(ledger._scene_samples(conn,"gate",90,110)) == 1


def test_batched_samples_preserve_exact_times_text_and_child_order(tmp_path):
    ledger = Ledger(tmp_path)
    at = 1_800_000_000.0000002
    key = 'gate-"雪"'
    witnesses = [{"label": "α"}, {"box": [2, 5]}, {"label": "α"}]
    ledger.acquire_scene_sample(
        sample_id=key, camera_id="gate", captured_epoch=at, source="recorded_main", status="complete",
        metadata={"activity_witnesses": witnesses, "detail": '{"verbatim": 3.141592653589793}'},
        observations=[dict(observed(), captured_at_epoch=at + delay, label=label, snapshot_path="雪.jpg")
                      for delay, label in [(1, "person"), (0, "dog"), (0, "car")]],
    )
    sample(ledger, "empty", observations=[])
    with ledger._connect() as conn:
        expected = [ledger._sample_payload(conn, name) for name in ("empty", key)]
        actual = ledger._sample_payloads(conn, ["empty", key, "missing", key, "empty"])
        assert actual == expected
        assert actual[1]["captured_epoch"] == at
        assert len(actual[1]["metadata"]["activity_witnesses"]) == 2
        assert len(actual[1]["observations"]) == 3


def test_complete_empty_and_failed_samples_remain_distinct(tmp_path):
    ledger=Ledger(tmp_path)
    assert sample(ledger,observations=[])["status"] == "complete"
    failed=ledger.acquire_scene_sample(sample_id="failed",camera_id="gate",captured_epoch=101,
        source="discovery",status="failed",observations=[],metadata={"reason":"decoder_unavailable"})
    assert failed["status"] == "failed"
    assert failed["observations"] == []
    with pytest.raises(ValueError,match="collision"):
        ledger.acquire_scene_sample(sample_id="s",camera_id="other",captured_epoch=100,
            source="discovery",status="complete",observations=[])


def test_decision_sample_references_follow_atomic_writes_and_deletes(tmp_path):
    ledger = Ledger(tmp_path)
    sample(ledger)
    sample(ledger, "second")
    with pytest.raises(RuntimeError):
        with ledger._connect() as conn:
            ledger._record_scene_activity_decision(
                conn, decision_id="rolled-back", sample_ids=["s"], verdict="pending",
                activity_epoch=None, reason="waiting", policy_version=1,
            )
            raise RuntimeError("rollback")
    decision(ledger)
    with ledger._connect() as conn:
        assert [tuple(r) for r in conn.execute("select * from scene_decision_samples")] == [("d", "s")]
        conn.execute("update scene_activity_decisions set sample_ids_json='[\"second\"]' where id='d'")
        assert [tuple(r) for r in conn.execute("select * from scene_decision_samples")] == [("d", "second")]
        conn.execute("delete from scene_activity_decisions where id='d'")
        assert conn.execute("select count(*) from scene_decision_samples").fetchone()[0] == 0


def test_cumulative_decision_keeps_all_links_without_fetching_each_camera(tmp_path):
    ledger = Ledger(tmp_path)
    keys = [f"frame-{i:04}" for i in range(1680)]
    converted = 0

    def count_rows(cursor, values):
        nonlocal converted
        converted += 1
        return sqlite3.Row(cursor, values)

    with ledger._connect() as conn:
        conn.executemany(
            "insert into acquired_samples values(?,'gate',100,'tracking','complete','{}','','',0)",
            ((key,) for key in keys),
        )
        conn.row_factory = count_rows
        saved = ledger._record_scene_activity_decision(
            conn, decision_id="d", sample_ids=[*reversed(keys), keys[0]], verdict="supported",
            activity_epoch=100, reason="measured movement", policy_version="test-v1",
        )
        # The writer can validate the full history with a bounded result.
        assert converted <= 3
        assert saved["camera_id"] == "gate"
        assert saved["sample_ids"] == keys
        assert [r[0] for r in conn.execute(
            "select sample_id from scene_decision_samples where decision_id='d' order by sample_id"
        )] == keys
    assert decision(ledger, samples=keys) == saved
    with pytest.raises(ValueError, match="identity collision"):
        decision(ledger, samples=keys[:-1])


def test_decision_checks_missing_and_mixed_samples_even_on_replay(tmp_path):
    ledger = Ledger(tmp_path)
    sample(ledger, "a", observations=[])
    sample(ledger, "b", observations=[])
    decision(ledger, samples=["a", "b"])
    with ledger._connect() as conn:
        conn.execute("update acquired_samples set camera_id='Gate' where id='b'")
    for keys in (["a", "b"], ["a", "missing"], ["missing"]):
        with pytest.raises(ValueError, match="must exist and belong to one camera"):
            decision(ledger, samples=keys)


def test_supported_decision_admits_atomically_and_only_once(tmp_path):
    ledger=Ledger(tmp_path)
    sample(ledger)
    decision(ledger)
    assert len(ledger.scene_pending_activity_decisions("gate")) == 1
    with pytest.raises(RuntimeError):
        with ledger._connect() as conn:
            ledger._admit_scene_activity(conn,decision_id="d",event_id=9,episode_id="episode")
            raise RuntimeError("event transaction failed")
    assert len(ledger.scene_pending_activity_decisions()) == 1
    with ledger._connect() as conn:
        ledger._admit_scene_activity(conn,decision_id="d",event_id=9,episode_id="episode")
        ledger._admit_scene_activity(conn,decision_id="d",event_id=9,episode_id="episode")
    assert ledger.scene_pending_activity_decisions() == []
    decision(ledger,"u",verdict="unsupported")
    with ledger._connect() as conn,pytest.raises(ValueError,match="supported"):
        ledger._admit_scene_activity(conn,decision_id="u",event_id=9,episode_id="episode")


def _change_clock_at_sql(ledger, clock, instant, monkeypatch, marker="begin"):
    connect = ledger._connect

    def delayed():
        conn = connect()

        def trace(sql):
            if marker in sql.lower():
                clock.return_value = instant

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(ledger, "_connect", delayed)


@pytest.mark.parametrize("acquired_at,expires", [(110, 170), (175, 200), (200, None)])
def test_candidate_claim_uses_time_at_writer_acquisition(tmp_path, monkeypatch, acquired_at, expires):
    ledger = Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        queued = enqueue(ledger)
        _change_clock_at_sql(ledger, clock, acquired_at, monkeypatch)
        job = ledger.claim_scene_candidate("gate", lease_owner="worker")
        if expires is None:
            assert job is None
            assert ledger.scene_activity_decision(queued["id"] + ":deadline")["verdict"] == "incomplete"
        else:
            assert job["lease_expires_at_epoch"] == expires
            assert job["updated_at"] == acquired_at


@pytest.mark.parametrize("selected_at", [99, 105, 200])
def test_candidate_rechecks_eligibility_after_selection(tmp_path, monkeypatch, selected_at):
    ledger = Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        enqueue(ledger)
        if selected_at == 105:
            ledger.claim_scene_candidate("gate", lease_owner="first", lease_seconds=10)
        clock.return_value = 115
        _change_clock_at_sql(ledger, clock, selected_at, monkeypatch, "order by available_at_epoch")
        assert ledger.claim_scene_candidate("gate", lease_owner="next") is None
        with ledger._connect() as conn:
            row = conn.execute("select lease_owner,attempts from scene_candidate_jobs").fetchone()
            assert tuple(row) == (("first", 1) if selected_at == 105 else ("", 0))


@pytest.mark.parametrize("action", ["finish", "defer", "finish_after_read"])
def test_candidate_lease_expiring_while_waiting_for_writer_is_fenced(tmp_path, monkeypatch, action):
    ledger = Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        enqueue(ledger)
        job = ledger.claim_scene_candidate("gate", lease_owner="worker", lease_seconds=10)
        decision(ledger)
        marker = "from scene_activity_decisions" if action == "finish_after_read" else "begin"
        _change_clock_at_sql(ledger, clock, 110, monkeypatch, marker)
        owner = dict(lease_owner="worker", lease_token=job["lease_token"])
        if action != "defer":
            assert not ledger.finish_scene_candidate(job["id"], decision_id="d", **owner)
        else:
            assert not ledger.defer_scene_candidate(job["id"], reason="retry", **owner)
        replacement = ledger.claim_scene_candidate("gate", lease_owner="next")
        assert replacement["lease_token"] > job["lease_token"]


@pytest.mark.parametrize("before,after,valid", [(109, 109.9, True), (109, 110, False), (110, 109, False)])
def test_admission_rechecks_lease_after_query(tmp_path, before, after, valid):
    ledger = Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        enqueue(ledger)
        job = ledger.claim_scene_candidate("gate", lease_owner="worker", lease_seconds=10)
        clock.return_value = before
        with ledger._connect() as conn:
            conn.set_trace_callback(lambda sql: setattr(clock, "return_value", after))
            args = conn, job["id"], "worker", job["lease_token"]
            if valid:
                assert ledger.assert_scene_candidate_lease(*args)["id"] == job["id"]
            else:
                with pytest.raises(ValueError, match="expired"):
                    ledger.assert_scene_candidate_lease(*args)


def test_candidate_expiring_during_cleanup_is_not_claimed(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path)
    sample(ledger)
    sample(ledger, "next")
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        ledger.enqueue_scene_candidate("gate", seed_sample_id="s", start_epoch=95, end_epoch=110,
                                       deadline_epoch=120, available_at_epoch=100)
        clock.return_value = 125
        queued = enqueue(ledger, "next")
        record = ledger._record_scene_activity_decision

        def slow_cleanup(conn, **kwargs):
            clock.return_value = 200
            return record(conn, **kwargs)

        monkeypatch.setattr(ledger, "_record_scene_activity_decision", slow_cleanup)
        assert ledger.claim_scene_candidate("gate", lease_owner="worker") is None
        assert ledger.claim_scene_candidate("gate", lease_owner="worker") is None
        assert ledger.scene_activity_decision(queued["id"] + ":deadline")["verdict"] == "incomplete"


def test_coalesced_candidate_lease_fences_old_worker_and_preserves_new_samples(tmp_path):
    ledger=Ledger(tmp_path)
    sample(ledger)
    sample(ledger,"second")
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=100):
        queued=enqueue(ledger)
        first=ledger.claim_scene_candidate("gate",lease_owner="worker",lease_seconds=1)
        assert enqueue(ledger,"second")["id"] == queued["id"]
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=102):
        second=Ledger(tmp_path).claim_scene_candidate("gate",lease_owner="worker",lease_seconds=10)
        assert second["lease_token"] > first["lease_token"]
        decision(ledger,samples=("s","second"))
        assert not ledger.finish_scene_candidate(queued["id"],lease_owner="worker",lease_token=first["lease_token"],decision_id="d")
        with ledger._connect() as conn,pytest.raises(ValueError,match="superseded"):
            ledger.assert_scene_candidate_lease(conn,queued["id"],"worker",first["lease_token"])
        assert ledger.finish_scene_candidate(queued["id"],lease_owner="worker",lease_token=second["lease_token"],decision_id="d")


def test_new_sample_while_running_requeues_followup(tmp_path):
    ledger=Ledger(tmp_path)
    sample(ledger)
    sample(ledger,"second")
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=100):
        queued=enqueue(ledger)
        job=ledger.claim_scene_candidate("gate",lease_owner="worker")
        enqueue(ledger,"second")
        decision(ledger)
        assert ledger.finish_scene_candidate(queued["id"],lease_owner="worker",lease_token=job["lease_token"],decision_id="d")
        assert ledger.claim_scene_candidate("gate",lease_owner="worker")["attempts"] == 2


def test_expired_verification_is_incomplete_and_keeps_original_evidence(tmp_path):
    ledger=Ledger(tmp_path)
    first=sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=100):
        queued=enqueue(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=201):
        assert ledger.claim_scene_candidate("gate",lease_owner="worker") is None
    assert ledger.scene_activity_decision(queued["id"]+":deadline")["verdict"] == "incomplete"
    assert ledger.scene_activity_decision(queued["id"]+":deadline")["activity_epoch"] is None
    assert ledger.scene_sample("s")["observation_ids"] == first["observation_ids"]


def test_expired_snapshot_does_not_resurrect_on_new_sample(tmp_path):
    ledger=Ledger(tmp_path)
    first=sample(ledger,observations=[{**observed(),"snapshot_path":"snapshots/test.jpg"}])
    with ledger._connect() as conn:
        ledger._expire_acquired_snapshots(conn,["snapshots/test.jpg"])
    second=sample(ledger,"second",observations=[{**observed(),"snapshot_path":"snapshots/test.jpg"}])
    assert second["observations"][0]["snapshot_path"] == ""
    assert ledger.scene_acquired_observation(first["observation_ids"][0])["snapshot_path"] == ""


def test_acquisition_registers_media_without_filesystem_dependency(tmp_path):
    ledger=Ledger(tmp_path)
    with ledger._connect() as conn:
        conn.execute("create table scene_snapshot_assets(snapshot_path text primary key,camera_id text,created_at text,snapshot_size_bytes integer)")
    sample(ledger,snapshot_path="snapshots/frame.jpg",metadata={"snapshot_size_bytes":1234})
    with ledger._connect() as conn:
        asset=conn.execute("select * from scene_snapshot_assets").fetchone()
        assert asset["snapshot_path"] == "snapshots/frame.jpg"
        assert asset["snapshot_size_bytes"] == 1234


def test_candidate_defer_and_event_commit_are_fenced(tmp_path):
    ledger=Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=100):
        queued=enqueue(ledger)
        job=ledger.claim_scene_candidate("gate",lease_owner="worker",lease_seconds=1)
    with patch("survng.app.event_store.scene_acquisition.time.time",return_value=102):
        assert not ledger.defer_scene_candidate(queued["id"],lease_owner="worker",lease_token=job["lease_token"],reason="recording_not_ready")
        with ledger._connect() as conn,pytest.raises(ValueError,match="expired"):
            ledger.assert_scene_candidate_lease(conn,queued["id"],"worker",job["lease_token"])
        current=ledger.claim_scene_candidate("gate",lease_owner="worker")
        assert ledger.defer_scene_candidate(queued["id"],lease_owner="worker",lease_token=current["lease_token"],reason="recording_not_ready",retry_delay_seconds=0)
        assert ledger.claim_scene_candidate("gate",lease_owner="next")["attempts"] == 3


def test_confirmation_includes_prior_empty_discovery_for_arrival_evidence(tmp_path):
    ledger=Ledger(tmp_path)
    ledger.acquire_scene_sample(sample_id='empty-before',camera_id='gate',captured_epoch=90,source='live_discovery',status='complete',observations=[])
    ledger.acquire_scene_sample(sample_id='person-now',camera_id='gate',captured_epoch=100,source='live_discovery',status='complete',observations=[observed()])
    with patch('survng.app.event_store.scene_acquisition.time.time',return_value=100):
        job=ledger.enqueue_scene_candidate('gate',seed_sample_id='person-now',start_epoch=95,end_epoch=105,deadline_epoch=200)
    assert job['start_epoch']==90
    assert job['end_epoch']==105


def test_link_batch_checks_all_samples_before_writing_and_accepts_duplicates(tmp_path):
    ledger = Ledger(tmp_path)
    sample(ledger, "a")
    sample(ledger, "b")
    with ledger._connect() as conn:
        with pytest.raises(LookupError, match="sample not found"):
            ledger._link_scene_acquisitions(conn, sample_ids=["a", "unknown"], event_id=9)
        assert not conn.execute("select 1 from acquired_sample_events").fetchone()
        for _ in range(2):
            ledger._link_scene_acquisitions(conn, sample_ids=["a", "b", "a"], event_id=9)
        assert conn.execute("select count(*) from acquired_sample_events where event_id=9").fetchone()[0] == 2
