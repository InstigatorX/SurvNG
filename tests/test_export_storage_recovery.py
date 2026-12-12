"""Transient storage failures must not retire long-lived consumers."""
import sqlite3
import threading
from unittest.mock import Mock, patch

import pytest

from survng.app.media_exports import MediaExportManager


@pytest.fixture
def exports(tmp_path):
    return MediaExportManager(
        tmp_path / "storage", tmp_path / "database", recorder=lambda: None,
        ffmpeg_path=lambda: "ffmpeg", hardware_backend=lambda: "cpu",
    )


@pytest.mark.parametrize("failure", ["lookup", "cleanup", "failure_write", "cancel_write"])
def test_export_worker_survives_storage_failure(exports, failure):
    jobs = [exports.store.create({
        "kind": "recording", "camera_id": "gate", "source": "main",
        "start_epoch": 100, "end_epoch": 110,
    }) for _ in range(2)]
    if failure == "cancel_write":
        exports.store.update(jobs[0]["id"], cancel_requested=1)
    for job in jobs:
        exports._queue.put_nowait(job["id"])
    exports._queue.put_nowait(None)
    target = {
        "lookup": (exports.store, "get"), "cleanup": (exports, "cleanup"),
        "failure_write": (exports.store, "update"), "cancel_write": (exports.store, "update"),
    }[failure]
    original = getattr(*target)
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise sqlite3.OperationalError("injected temporary storage failure")
        return original(*args, **kwargs)

    execute = Mock(side_effect=[RuntimeError("injected transcode failure"), None]
                   if failure == "failure_write" else None)
    with patch.object(*target, side_effect=fail_once), patch.object(exports, "_execute", execute):
        exports._run()
    assert failed
    assert execute.call_count == (1 if failure == "cancel_write" else 2)
    if failure in {"failure_write", "cancel_write"}:
        assert exports.store.get(jobs[0]["id"])["status"] == (
            "failed" if failure == "failure_write" else "cancelled"
        )
    assert exports._active_job_id == ""


def test_export_shutdown_interrupts_failed_lookup_retry(exports):
    entered = threading.Event()
    exports._queue.put_nowait("pending")
    def unavailable(_job_id):
        entered.set()
        raise sqlite3.OperationalError("database unavailable")
    errors = []
    def run():
        try:
            exports._run()
        except BaseException as error:
            errors.append(error)
    with patch.object(exports.store, "get", side_effect=unavailable):
        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert entered.wait(2)
        finally:
            exports._stop.set()
            thread.join(2)
    assert not thread.is_alive()
    assert not errors


def test_export_shutdown_persists_cancellation_when_storage_is_available(exports):
    job = exports.store.create({
        "kind": "recording", "camera_id": "gate", "source": "main",
        "start_epoch": 100, "end_epoch": 110,
    })
    exports._queue.put_nowait(job["id"])
    def cancelled(_job, _cancel):
        exports._stop.set()
        raise InterruptedError
    with patch.object(exports, "_execute", side_effect=cancelled):
        exports._run()
    assert exports.store.get(job["id"])["status"] == "cancelled"


def _completed_export(manager, *, expired=True, size=32):
    job = manager.store.create({
        "kind": "recording", "camera_id": "gate", "source": "main",
        "start_epoch": 100, "end_epoch": 110,
    })
    job_id = job["id"]
    output = manager.recording_dir / f"{job_id}-clip.mp4"
    manifest = manager.manifest_dir / f"{job_id}.json"
    for path in (output, manifest):
        path.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"x" * size)
    manifest.write_text("{}")
    manager.store.update(job_id, status="completed", output_path=str(output),
                         size_bytes=size, expires_at="2000" if expired else "2999")
    return job_id, output, manifest


@pytest.mark.parametrize("operation", ["expiry", "quota", "manual", "forced"])
def test_failed_deletion_remains_counted_and_retries_after_restart(exports, operation):
    size = 1024 * 1024 + 1
    exports.max_storage_bytes = size - 1
    job_id, output, manifest = _completed_export(exports, expired=operation == "expiry", size=size)
    if operation == "forced":
        exports.set_protected(job_id, True)
    with patch.object(type(output), "unlink", side_effect=PermissionError("denied")):
        if operation in {"manual", "forced"}:
            reply = exports.cancel_or_delete(job_id, force=operation == "forced")
            assert not reply.get("deleted")
            assert "output_path" not in reply
        else:
            exports.cleanup()
    assert output.exists() and manifest.exists()
    assert exports.store.completed_size_bytes() == exports.summary()["bytes"] == size
    pending = exports.store.get(job_id)
    assert pending["status"] == "deleting" and pending["error"]
    assert pending["output_path"] == str(output)
    with pytest.raises(RuntimeError):
        exports.set_protected(job_id, True)
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    assert restored.summary()["bytes"] == size
    restored.cleanup()
    assert not output.exists() and not manifest.exists()
    assert restored.store.get(job_id) is None
    assert restored.summary()["bytes"] == 0


def test_manifest_failure_after_unlink_and_crash_before_row_removal(exports):
    job_id, output, manifest = _completed_export(exports)
    original = type(output).unlink

    def fail_manifest(path, **kwargs):
        if path == manifest:
            raise PermissionError("busy")
        original(path, **kwargs)

    with patch.object(type(output), "unlink", fail_manifest):
        exports.cleanup()
    assert not output.exists() and manifest.exists()
    assert exports.store.get(job_id)["status"] == "deleting"
    with patch.object(exports.store, "delete", side_effect=sqlite3.OperationalError("busy")):
        with pytest.raises(sqlite3.OperationalError):
            exports.cleanup()
    assert not manifest.exists()
    assert exports.store.get(job_id)["status"] == "deleting"
    exports.cleanup()
    assert exports.store.get(job_id) is None


def test_manual_delete_honors_protection_won_before_claim(exports):
    job_id, output, _ = _completed_export(exports)
    claim = exports.store.claim_unprotected_cleanup

    def protect_first(*args, **kwargs):
        exports.set_protected(job_id, True)
        return claim(*args, **kwargs)

    with patch.object(exports.store, "claim_unprotected_cleanup", side_effect=protect_first):
        with pytest.raises(PermissionError):
            exports.cancel_or_delete(job_id)
    assert exports.store.get(job_id)["protected"] and output.exists()


def test_cleanup_rejects_symlink_substitution(exports):
    job_id, output, manifest = _completed_export(exports)
    other = output.with_name("different.mp4")
    output.rename(other)
    output.symlink_to(other)
    exports.cleanup()
    assert other.exists() and manifest.exists()
    assert exports.store.get(job_id)["status"] == "deleting"


@pytest.mark.parametrize("during_check", [False, True])
def test_export_cleanup_waits_for_correct_volume(tmp_path, during_check):
    from survng.app.volume_identity import before_final_witness
    from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
    from survng.app.media_storage import MediaStorageRegistry

    root = tmp_path / "media"
    root.mkdir()
    registry = MediaStorageRegistry(tmp_path / "storage", MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="external", path=str(root), roles=["exports"]),
    ]))
    registry.configure_volume_identity(
        database_dir=tmp_path / "database", recording_index_dir=tmp_path / "index",
    )
    assert registry.volume_gate().store.reconcile(root, require_mount=False)
    manager = MediaExportManager(tmp_path / "storage", tmp_path / "database", lambda: None,
                                 lambda: "ffmpeg", lambda: "cpu", media_storage=registry)
    job_id, output, manifest = _completed_export(manager)
    displaced = tmp_path / "original"

    def replace_media(_fd=None):
        if not displaced.exists():
            root.rename(displaced)
        output.parent.mkdir(parents=True)
        output.write_bytes(b"other-volume")
        manifest.parent.mkdir()
        manifest.write_text("other-volume")

    if during_check:
        token = before_final_witness.set(replace_media)
        try:
            manager.cleanup()
        finally:
            before_final_witness.reset(token)
    else:
        root.rename(displaced)
        manager.cleanup()
        assert manager.store.get(job_id)["status"] == "deleting"
        replace_media()
        manager.cleanup()
    assert output.read_bytes() == b"other-volume"
    assert manifest.read_text() == "other-volume"
    assert manager.store.completed_size_bytes() == 32
    root.rename(tmp_path / "replacement")
    displaced.rename(root)
    manager.cleanup()
    assert manager.store.get(job_id) is None
    assert not output.exists() and not manifest.exists()


def test_pending_quota_claim_does_not_consume_newer_exports(exports):
    size = exports.max_storage_bytes = 1024 * 1024
    old_id, old, _ = _completed_export(exports, expired=False, size=size)
    new_id, new, _ = _completed_export(exports, expired=False, size=size)
    with patch.object(type(old), "unlink", side_effect=PermissionError("denied")):
        exports.cleanup()
        exports.cleanup()
    assert exports.store.get(old_id)["status"] == "deleting"
    assert exports.store.get(new_id)["status"] == "completed"
    assert exports.summary()["bytes"] == 2 * size
    exports.cleanup()
    assert not old.exists() and new.exists()
    assert exports.summary()["bytes"] == size


def test_pending_claim_survives_stale_cancellation(exports):
    job_id, output, _ = _completed_export(exports)
    assert exports.store.claim_unprotected_cleanup(job_id)
    assert not exports.store.request_cancel(job_id)
    assert exports.store.get(job_id)["status"] == "deleting"
    exports.cleanup()
    assert not output.exists()


def test_expiry_claim_rechecks_renewed_lifetime(exports):
    job_id, output, _ = _completed_export(exports)
    expired = exports.store.expired

    def expired_before_renewal(*args, **kwargs):
        stale = expired(*args, **kwargs)
        exports.set_protected(job_id, True)
        exports.set_protected(job_id, False)
        return stale

    with patch.object(exports.store, "expired", side_effect=expired_before_renewal):
        exports.cleanup()
    assert exports.store.get(job_id)["status"] == "completed"
    assert output.exists()


@pytest.mark.parametrize("failure", [InterruptedError("cancelled"), RuntimeError("manifest failure")])
def test_failed_publication_retains_original_outcome_and_retries_cleanup(exports, tmp_path, failure):
    job = exports.store.create({
        "kind": "recording", "camera_id": "gate", "source": "main",
        "start_epoch": 100, "end_epoch": 110,
    })
    job_id = job["id"]
    rendered = tmp_path / "video.mp4"
    rendered.write_bytes(b"output")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [{"path": str(rendered)}]
    exports._recorder = lambda: recorder
    exports._queue.put_nowait(job_id)
    exports._queue.put_nowait(None)
    with patch.object(exports, "_build_recording", return_value=(rendered, [])), \
         patch.object(exports, "_write_manifest", side_effect=failure), \
         patch.object(exports, "_remove_artifact", side_effect=OSError("volume unavailable")):
        exports._run()
    row = exports.store.get(job_id)
    assert row["status"] == ("cancelled" if isinstance(failure, InterruptedError) else "failed")
    if row["status"] == "failed":
        assert row["error"] == "manifest failure"
    output, = exports.recording_dir.iterdir()
    assert row["output_path"] == str(output)
    assert exports.store.completed_size_bytes() == exports.summary()["bytes"] == len(b"output")
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    restored.cleanup()
    assert not output.exists()
    assert restored.summary()["bytes"] == 0
    assert restored.store.get(job_id)["status"] == row["status"]


def test_partial_cleanup_failure_does_not_replace_publication_error(exports, tmp_path):
    job = {"id": "test", "camera_id": "gate", "start_epoch": 100, "kind": "recording"}
    output = tmp_path / "render.mp4"
    output.write_bytes(b"render")
    cancelled = threading.Event()
    cancelled.set()
    with patch.object(exports, "_remove_artifact", side_effect=OSError("offline")):
        with pytest.raises(InterruptedError):
            exports._publish(job, output, cancelled)
        with patch("survng.app.media_exports.os.replace", side_effect=OSError("publish failed")):
            with pytest.raises(OSError, match="publish failed"):
                exports._write_manifest("test", {}, exports_dir=exports.exports_dir)
