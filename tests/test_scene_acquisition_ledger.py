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


def test_decision_links_validate_and_insert_as_a_batch(tmp_path):
    ledger = Ledger(tmp_path)
    keys = ["s", "second", "third"]
    for key in keys:
        sample(ledger, key, observations=[])
    decision(ledger, samples=keys)
    with ledger._connect() as conn:
        statements = []
        conn.set_trace_callback(statements.append)
        ledger._admit_scene_activity(conn, decision_id="d", event_id=9, episode_id="episode")
        conn.set_trace_callback(None)
        assert {row[0] for row in conn.execute("select sample_id from acquired_sample_events where event_id=9")} == set(keys)
        assert sum("into acquired_sample_events" in sql for sql in statements) == 1
        with pytest.raises(LookupError, match="sample not found"):
            ledger._link_scene_acquisitions(conn, sample_ids=[*keys, "missing"], event_id=10)
        assert not conn.execute("select 1 from acquired_sample_events where event_id=10").fetchone()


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


@pytest.mark.parametrize("operation", ["renew", "finish", "defer"])
def test_lease_expiring_while_waiting_for_writer_cannot_be_used(tmp_path, operation):
    ledger = Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        enqueue(ledger)
        job = ledger.claim_scene_candidate("gate", lease_owner="worker", lease_seconds=1)
        decision(ledger)
        params = {"lease_owner": "worker", "lease_token": job["lease_token"]}
        if operation == "finish":
            params["decision_id"] = "d"
        elif operation == "defer":
            params["reason"] = "retry"
        connect = ledger._connect

        def busy_writer():
            conn = connect()
            conn.set_trace_callback(lambda sql: setattr(clock, "return_value", 102)
                                    if sql.lower().startswith("begin") else None)
            return conn

        with patch.object(ledger, "_connect", busy_writer):
            assert not getattr(ledger, operation + "_scene_candidate")(job["id"], **params)
        assert clock.return_value == 102
        assert not ledger.renew_scene_candidate(job["id"], lease_owner="worker", lease_token=job["lease_token"])
        other = ledger.claim_scene_candidate("gate", lease_owner="second")
        assert other["lease_token"] > job["lease_token"]


def test_defer_preserves_absolute_due_time_and_rejects_two_clocks(tmp_path):
    ledger = Ledger(tmp_path)
    sample(ledger)
    with patch("survng.app.event_store.scene_acquisition.time.time", return_value=100) as clock:
        enqueue(ledger)
        job = ledger.claim_scene_candidate("gate", lease_owner="worker")
        params = dict(lease_owner="worker", lease_token=job["lease_token"], reason="retry")
        with pytest.raises(ValueError):
            ledger.defer_scene_candidate(job["id"], retry_delay_seconds=10, retry_at_epoch=115, **params)
        clock.return_value = 105
        assert ledger.defer_scene_candidate(job["id"], retry_at_epoch=115, **params)
        clock.return_value = 114
        assert not ledger.claim_scene_candidate("gate", lease_owner="next")
        clock.return_value = 115
        assert ledger.claim_scene_candidate("gate", lease_owner="next")["id"] == job["id"]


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


def test_early_claim_rechecks_generation_without_holding_database_writer(tmp_path):
    ledger = Ledger(tmp_path)
    with patch("time.time", return_value=110) as clock:
        for key in ("b", "a"):
            sample(ledger, key)
        ledger.enqueue_scene_candidate("gate", seed_sample_id="b", start_epoch=95, end_epoch=105,
                                       deadline_epoch=200, available_at_epoch=115)

        def merge(captured, start, end):
            assert (captured, start, end) == (100, 95, 105)
            ledger.enqueue_scene_candidate("gate", seed_sample_id="a", start_epoch=90, end_epoch=118,
                                           deadline_epoch=200, available_at_epoch=125)
            return True

        assert ledger.claim_scene_candidate("gate", lease_owner="test", early_ready=merge) is None
        clock.return_value = 115
        job = ledger.claim_scene_candidate("gate", lease_owner="test")
        assert job["attempts"] == 1 and job["lease_generation"] == 2
        assert job["seed_sample_ids"] == ["a", "b"] and job["end_epoch"] == 118


def test_protected_claim_skips_repeated_failure_even_when_new_job_is_early(tmp_path):
    ledger = Ledger(tmp_path)
    with patch("time.time", return_value=120) as clock:
        sample(ledger, "old")
        old = enqueue(ledger, "old")
        for _ in range(2):
            retry = ledger.claim_scene_candidate("gate", lease_owner="worker")
            assert ledger.defer_scene_candidate(
                retry["id"], lease_owner="worker", lease_token=retry["lease_token"],
                reason="source_evidence_unavailable", retry_delay_seconds=0,
            )
        clock.return_value = 160
        ledger.acquire_scene_sample(sample_id="new", camera_id="gate", captured_epoch=150,
                                    source="discovery", status="complete", observations=[])
        fresh = ledger.enqueue_scene_candidate("gate", seed_sample_id="new", start_epoch=140,
                                               end_epoch=155, deadline_epoch=250, available_at_epoch=165)
        assert ledger.claim_scene_candidate(
            "gate", lease_owner="worker", priority_only=True, early_ready=lambda *_: False,
        ) is None
        reserved = ledger.claim_scene_candidate(
            "gate", lease_owner="worker", priority_only=True, early_ready=lambda *_: True,
        )
        assert reserved["id"] == fresh["id"] and reserved["early"]
        assert ledger.claim_scene_candidate("gate", lease_owner="worker")["id"] == old["id"]
