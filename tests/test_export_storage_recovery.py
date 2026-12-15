"""Transient storage failures must not retire long-lived consumers."""
import multiprocessing
import os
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
    recorder.lease_recordings_for_playback.return_value = recorder.recording_rows_between.return_value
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


def test_partial_accounting_failure_does_not_replace_publication_error(exports, tmp_path):
    job = {"id": "test", "camera_id": "gate", "start_epoch": 100, "kind": "recording"}
    output = tmp_path / "render.mp4"
    output.write_bytes(b"render")
    cancelled = threading.Event()
    cancelled.set()
    with patch.object(exports.store, "update", side_effect=sqlite3.OperationalError("offline")) as update:
        with pytest.raises(InterruptedError):
            exports._publish(job, output, cancelled)
        update.assert_called_once()
        with patch("survng.app.media_exports.os.replace", side_effect=OSError("publish failed")):
            with pytest.raises(OSError, match="publish failed"):
                exports._write_manifest("test", {}, exports_dir=exports.exports_dir)


def _optional_export_manager(base, root, *, standalone=False):
    from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
    from survng.app.media_storage import MediaStorageRegistry

    registry = MediaStorageRegistry(base / "storage", MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="archive", path=str(root), roles=["exports"], require_mount=False),
    ]))
    if not standalone:
        registry.configure_volume_identity(database_dir=base / "database", recording_index_dir=base / "index")
    return MediaExportManager(base / "storage", base / "database", lambda: None,
                              lambda: "ffmpeg", lambda: "cpu", media_storage=registry)


@pytest.mark.parametrize("underlying_files", [False, True])
def test_late_optional_mount_preserves_claim_and_bytes_through_restart(tmp_path, monkeypatch, underlying_files):
    from survng.app.media_storage import MediaStorageRegistry

    root = tmp_path / "archive"
    root.mkdir()
    mounted = False
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: mounted))
    manager = _optional_export_manager(tmp_path, root)
    # A local directory exists at startup. The first real placement is on a late mount.
    root.rename(tmp_path / "underlying")
    root.mkdir()
    mounted = True
    job = manager.store.create(dict(kind="recording", camera_id="gate", source="main",
                                    start_epoch=100, end_epoch=110))
    job_id = job["id"]
    source = tmp_path / "render.mp4"
    source.write_bytes(b"x" * 32)
    output, name = manager._publish(job, source, threading.Event())
    manager._write_manifest(job_id, {"source": "original"}, exports_dir=manager.exports_dir)
    manifest = manager.manifest_dir / f"{job_id}.json"
    manager.store.update(job_id, status="completed", output_name=name, expires_at="2000")
    assert manager.output_path(job_id)[0] == output

    root.rename(tmp_path / "disconnected")
    (tmp_path / "underlying").rename(root)
    mounted = False
    if underlying_files:
        for path in (output, manifest):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"unrelated")
    manager.cleanup()
    for owner in (manager, _optional_export_manager(tmp_path, root)):
        owner.cleanup()
        if underlying_files:
            assert output.read_bytes() == manifest.read_bytes() == b"unrelated"
        claim = owner.store.get(job_id)
        assert claim and claim["status"] == "deleting" and claim["output_path"] == str(output)
        assert claim["size_bytes"] == owner.summary()["bytes"] == 32
    root.rename(tmp_path / "underlying")
    (tmp_path / "disconnected").rename(root)
    mounted = True
    assert output.read_bytes() == source.read_bytes() and manifest.exists()
    owner.cleanup()
    owner.cleanup()
    assert not output.exists() and not manifest.exists()
    assert owner.store.get(job_id) is None and owner.summary()["bytes"] == 0


def test_exports_recheck_identity_for_download_and_after_rendering(tmp_path, monkeypatch):
    from survng.app.media_storage import MediaStorageRegistry

    root = tmp_path / "media"
    root.mkdir()
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    manager = _optional_export_manager(tmp_path, root)
    job_id, output, _ = _completed_export(manager)
    assert manager.output_path(job_id)[0] == output
    job = manager.store.create(dict(kind="recording", camera_id="gate", source="main",
                                    start_epoch=200, end_epoch=210))
    destination = manager._prepare_output_directory()
    source = tmp_path / "render.mp4"
    source.write_bytes(b"render")
    root.rename(tmp_path / "original")
    output.parent.mkdir(parents=True)
    output.write_bytes(b"unrelated")
    manager.manifest_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        manager.output_path(job_id)
    with pytest.raises(OSError):
        manager._publish(job, source, threading.Event(), exports_dir=destination)
    with pytest.raises(OSError):
        manager._write_manifest(job["id"], {}, exports_dir=destination)
    assert list(output.parent.iterdir()) == [output] and not list(manager.manifest_dir.iterdir())
    assert output.read_bytes() == b"unrelated"


@pytest.mark.parametrize("artifact", ["output", "manifest"])
def test_interrupted_rename_retries_partial_before_releasing_bytes(exports, tmp_path, artifact):
    job = exports.store.create(dict(kind="recording", camera_id="gate", source="main",
                                    start_epoch=100, end_epoch=110))
    exports.store.update(job["id"], status="running")
    source = tmp_path / "render.mp4"
    source.write_bytes(b"render")
    if artifact == "manifest":
        exports._publish(job, source, threading.Event())
    with patch("survng.app.media_exports.os.replace", side_effect=SystemExit), pytest.raises(SystemExit):
        if artifact == "manifest":
            exports._write_manifest(job["id"], {}, exports_dir=exports.exports_dir)
        else:
            exports._publish(job, source, threading.Event())
    partial, = exports.exports_dir.rglob("*.partial")
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    remove = restored._remove_artifact

    def blocked(path):
        if path == partial:
            raise PermissionError("busy")
        remove(path)

    with patch.object(restored, "_remove_artifact", blocked):
        restored.cleanup()
    assert partial.exists()
    assert restored.store.get(job["id"])["output_path"]
    assert restored.summary()["bytes"] == len(b"render")
    restored.cleanup()
    assert not partial.exists() and restored.summary()["bytes"] == 0
    assert restored.store.get(job["id"])["status"] == "failed"


def test_export_volume_replaced_during_job_update(tmp_path, monkeypatch):
    from pathlib import Path
    from survng.app.media_storage import MediaStorageRegistry

    root = tmp_path / "media"
    root.mkdir()
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    manager = _optional_export_manager(tmp_path, root)
    job = manager.store.create(dict(kind="recording", camera_id="gate", source="main",
                                    start_epoch=100, end_epoch=110))
    source = tmp_path / "render.mp4"
    source.write_bytes(b"render")
    update = manager.store.update

    def swap(job_id, **fields):
        update(job_id, **fields)
        final = Path(fields["output_path"])
        root.rename(tmp_path / "original")
        final.parent.mkdir(parents=True)
        final.write_bytes(b"other")
        final.with_suffix(".mp4.partial").write_bytes(b"unrelated")

    with patch.object(manager.store, "update", swap), pytest.raises(OSError):
        manager._publish(job, source, threading.Event())
    final = Path(manager.store.get(job["id"])["output_path"])
    assert final.read_bytes() == b"other"
    assert final.with_suffix(".mp4.partial").read_bytes() == b"unrelated"


def _restart_unbound_exports(base, disk, mounted):
    from survng.app.media_storage import MediaStorageRegistry

    with patch.object(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: mounted)):
        owner = _optional_export_manager(base, disk)
        owner.cleanup()
        with pytest.raises(OSError):
            owner._prepare_output_directory()


@pytest.mark.parametrize("mounted", [False, True])
@pytest.mark.parametrize("collision", [False, True])
def test_unbound_export_upgrade_defers_every_artifact_until_owner_verifies(tmp_path, monkeypatch, mounted, collision):
    from survng.app.media_storage import MediaStorageRegistry

    disk = tmp_path / "media"
    disk.mkdir()
    # Legacy placements could publish without ever creating a witness.
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: False))
    owner = _optional_export_manager(tmp_path, disk)
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: not mounted))
    jobs, originals = {}, {}
    for status in ("completed", "failed", "cancelled"):
        key, output, manifest = _completed_export(owner, size=7)
        error = "transcode failed" if status == "failed" else ""
        owner.store.update(key, status=status, error=error)
        jobs[key] = (output, status, error)
        for path in (output, manifest):
            partial = path.with_suffix(path.suffix + ".partial")
            partial.write_bytes(b"partial")
            originals[path] = path.read_bytes()
            originals[partial] = partial.read_bytes()
    assert owner.media_storage.volume_gate().store.get(disk) is None
    disk.rename(tmp_path / "detached")
    disk.mkdir()
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: mounted))
    if collision:
        for path in originals:
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"unrelated")
            os.utime(path, (1, 1))  # Also exercise the stale partial sweep.

    def check_pending(owner):
        assert owner.summary()["bytes"] == 21
        for key, (output, status, error) in jobs.items():
            row = owner.store.get(key)
            assert row["size_bytes"] == 7 and row["output_path"] == str(output)
            if status == "completed":
                assert row["status"] == "deleting"
            else:
                assert row["status"] == status and row["error"] == error
        for path, original in originals.items():
            assert (tmp_path / "detached" / path.relative_to(disk)).read_bytes() == original
            if collision:
                assert path.read_bytes() == b"unrelated"

    # Standalone consumers must consult the actual exports database too.
    owner = _optional_export_manager(tmp_path, disk, standalone=True)
    owner.cleanup()
    check_pending(owner)
    child = multiprocessing.get_context("spawn").Process(target=_restart_unbound_exports, args=(tmp_path, disk, mounted))
    child.start()
    child.join(30)
    if child.is_alive():
        child.terminate()
        child.join()
        pytest.fail("export recovery hung")
    assert child.exitcode == 0
    check_pending(owner)
    disk.rename(tmp_path / "replacement")
    (tmp_path / "detached").rename(disk)
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: not mounted))
    owner = _optional_export_manager(tmp_path, disk)
    owner.cleanup()
    assert owner.summary()["bytes"] == 21
    assert all(path.read_bytes() == content for path, content in originals.items())
    assert owner.media_storage.volume_gate().store.reconcile(disk, require_mount=False)
    owner.cleanup()
    assert owner.summary()["bytes"] == 0
    assert all(not path.exists() for path in originals)
    assert all(owner.store.get(key) is None for key in jobs)
    with patch.object(owner, "_remove_artifact") as remove:
        owner.cleanup()
        remove.assert_not_called()


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_expiry_preserves_rollback_outcome_while_storage_unavailable(exports, status):
    key, output, _ = _completed_export(exports, size=7)
    exports.store.update(key, status=status, error="original failure")
    with patch.object(exports, "_remove_artifact", side_effect=PermissionError("offline")):
        exports.cleanup()
        exports.cleanup()
    row = exports.store.get(key)
    assert row["status"] == status and row["error"] == "original failure"
    assert row["output_path"] == str(output) and row["size_bytes"] == 7
    exports.cleanup()
    assert exports.store.get(key) is None and not output.exists()


def test_pathless_interrupted_job_waits_for_verified_volume_before_retry(tmp_path, monkeypatch):
    from survng.app.media_storage import MediaStorageRegistry

    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: False))
    disk = tmp_path / "media"
    disk.mkdir()
    manager = _optional_export_manager(tmp_path, disk)
    key, output, manifest = _completed_export(manager, expired=False)
    manager.store.update(key, status="running", output_path="", size_bytes=0)
    disk.rename(tmp_path / "detached")
    disk.mkdir()
    for path in (output, manifest):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"unrelated")
    owner = _optional_export_manager(tmp_path, disk)
    owner.cleanup()
    row = owner.store.get(key)
    assert row["phase"] == "Rolling back" and row["status"] == "failed"
    with pytest.raises(RuntimeError):
        owner.set_protected(key, True)
    assert output.read_bytes() == manifest.read_bytes() == b"unrelated"
    disk.rename(tmp_path / "replacement")
    (tmp_path / "detached").rename(disk)
    assert owner.media_storage.volume_gate().store.reconcile(disk, require_mount=False)
    owner.cleanup()
    assert not output.exists() and not manifest.exists()
    assert owner.store.get(key)["error"] == row["error"] == "export interrupted by server restart"
    assert not owner.store.pending_deletion_ids("")


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_pathless_expiry_preserves_original_outcome_on_unverified_volume(exports, status):
    key, output, manifest = _completed_export(exports, size=7)
    exports.store.update(key, status=status, phase="Stopped", output_path="", error="original outcome")
    with patch.object(exports, "_remove_artifact", side_effect=PermissionError("offline")):
        exports.cleanup()
        exports.cleanup()
    row = exports.store.get(key)
    assert row["status"] == status and row["error"] == "original outcome"
    assert row["size_bytes"] == 7 and output.exists() and manifest.exists()
    exports.cleanup()
    assert exports.store.get(key) is None and not output.exists() and not manifest.exists()


@pytest.mark.parametrize("status", ["failed", "cancelled"])
@pytest.mark.parametrize("crash", ["before", "after_output", "after_manifest"])
def test_rollback_excludes_protect_across_crash(exports, status, crash):
    key, output, manifest = _completed_export(exports, expired=False, size=7)
    exports.store.update(key, status=status, phase="Rollback pending", error="original")
    remove = exports._remove_artifact

    def reject_protect(owner):
        with pytest.raises(RuntimeError):
            owner.set_protected(key, True)
        batch = owner.batch([key], "protect")
        assert not batch["results"] and batch["errors"][0]["id"] == key
        row = owner.store.get(key)
        assert row["status"] == status and row["error"] == "original" and not row["protected"]
        assert row["output_path"] == str(output) and owner.summary()["bytes"] == 7

    def interrupt(path):
        if crash == "before":
            reject_protect(exports)
            raise SystemExit
        remove(path)
        if (crash == "after_output" and path == output) or (crash == "after_manifest" and path == manifest):
            reject_protect(exports)
            raise SystemExit

    with patch.object(exports, "_remove_artifact", interrupt), pytest.raises(SystemExit):
        exports.cleanup()
    assert output.exists() == (crash == "before")
    assert manifest.exists() == (crash != "after_manifest")
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    reject_protect(restored)
    with patch.object(restored, "_remove_artifact", side_effect=OSError("offline")):
        restored.cleanup()
    reject_protect(restored)
    restored.cleanup()
    assert not output.exists() and not manifest.exists() and restored.summary()["bytes"] == 0
    row = restored.store.get(key)
    assert row["status"] == status and row["error"] == "original" and not row["output_path"]
    with patch.object(restored, "_remove_artifact") as unlink:
        restored.cleanup()
        unlink.assert_not_called()
    restored.store.update(key, expires_at="2000")
    restored.cleanup()
    assert restored.store.get(key) is None


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_protection_wins_after_pending_list_and_keeps_stale_partials(exports, status):
    key, output, manifest = _completed_export(exports, expired=False, size=7)
    exports.store.update(key, status=status, phase="Rollback pending", error="original")
    artifacts = {path: path.read_bytes() for path in (output, manifest)}
    for path in (output, manifest):
        partial = path.with_suffix(path.suffix + ".partial")
        partial.write_bytes(b"unfinished")
        os.utime(partial, (1, 1))
        artifacts[partial] = partial.read_bytes()
    pending = exports.store.pending_deletion_ids

    def protect_first(after):
        ids = pending(after)
        assert key in ids and exports.batch([key], "protect")["results"][0]["protected"]
        return ids

    with patch.object(exports.store, "pending_deletion_ids", protect_first):
        exports.cleanup()
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    restored.cleanup()
    row = restored.store.get(key)
    assert row["status"] == status and row["error"] == "original" and row["protected"]
    assert row["output_path"] == str(output) and restored.summary()["bytes"] == 7
    assert all(path.read_bytes() == data for path, data in artifacts.items())
    restored.set_protected(key, False)
    restored.cleanup()
    assert all(not path.exists() for path in artifacts) and restored.summary()["bytes"] == 0


def test_stale_protect_update_cannot_win_after_rollback(exports):
    key, output, manifest = _completed_export(exports, expired=False, size=7)
    exports.store.update(key, status="failed", phase="Rollback pending")
    protect = exports.store.set_protected_if_not_deleting

    def rollback_first(*args, **kwargs):
        exports.cleanup()
        return protect(*args, **kwargs)

    with patch.object(exports.store, "set_protected_if_not_deleting", rollback_first), pytest.raises(RuntimeError):
        exports.set_protected(key, True)
    assert not output.exists() and not manifest.exists()
    assert not exports.store.get(key)["protected"]


@pytest.mark.parametrize("failed_at", ["output_rename", "manifest_rename", "after_manifest"])
def test_protected_publication_failure_keeps_job_artifacts_for_unprotect(exports, tmp_path, failed_at):
    job = exports.store.create(dict(kind="recording", camera_id="gate", source="main",
                                    start_epoch=100, end_epoch=110))
    key = job["id"]
    rendered = tmp_path / "video.mp4"
    rendered.write_bytes(b"seven!!")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [{"path": str(rendered)}]
    recorder.lease_recordings_for_playback.return_value = recorder.recording_rows_between.return_value
    exports._recorder = lambda: recorder
    exports._queue.put_nowait(key)
    exports._queue.put_nowait(None)
    replace = os.replace

    def fail_rename(src, dst, **kwargs):
        if (failed_at == "output_rename" and dst.endswith(".mp4")
                or failed_at == "manifest_rename" and dst.endswith(".json")):
            assert exports.set_protected(key, True)["protected"]
            raise OSError("publication failed")
        replace(src, dst, **kwargs)

    write = exports._write_manifest

    def fail_after_manifest(*args, **kwargs):
        write(*args, **kwargs)
        if failed_at == "after_manifest":
            assert exports.set_protected(key, True)["protected"]
            raise InterruptedError

    with patch.object(exports, "_build_recording", return_value=(rendered, [])), \
         patch.object(exports, "_write_manifest", side_effect=fail_after_manifest), \
         patch("survng.app.media_exports.os.replace", side_effect=fail_rename):
        exports._run()
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    restored.cleanup()
    row = restored.store.get(key)
    assert row["protected"] and row["output_path"] and restored.summary()["bytes"] == 7
    media, = restored.recording_dir.iterdir()
    assert media.read_bytes() == rendered.read_bytes()
    assert media.name.endswith(".partial") == (failed_at == "output_rename")
    if failed_at != "output_rename":
        manifest, = restored.manifest_dir.iterdir()
        assert manifest.name.endswith(".partial") == (failed_at == "manifest_rename")
    if failed_at == "after_manifest":
        assert row["status"] == "cancelled"
    else:
        assert row["status"] == "failed" and row["error"] == "publication failed"
    restored.set_protected(key, False)
    restored.cleanup()
    assert restored.summary()["bytes"] == 0
    assert not list(restored.recording_dir.iterdir()) and not list(restored.manifest_dir.iterdir())


def test_protected_interrupted_copy_keeps_written_partial_and_budget(exports):
    job = exports.store.create(dict(kind="recording", camera_id="gate", source="main",
                                    start_epoch=100, end_epoch=110))
    key = job["id"]
    exports.store.update(key, status="running")
    exports._prepare_output_directory()
    final = exports.recording_dir / f"{key}-example.mp4"
    partial = final.with_suffix(".mp4.partial")
    with pytest.raises(InterruptedError):
        with exports._publication(final, job_id=key) as writer:
            writer.write(b"partial")
            assert exports.set_protected(key, True)["protected"]
            raise InterruptedError
    exports._finish_cancelled(key)
    os.utime(partial, (1, 1))
    restored = MediaExportManager(exports.storage_dir, exports.database_dir, lambda: None,
                                  lambda: "ffmpeg", lambda: "cpu")
    restored.cleanup()
    row = restored.store.get(key)
    assert row["output_path"] == str(partial) and restored.summary()["bytes"] == 7
    assert partial.read_bytes() == b"partial" and not final.exists()
    restored.set_protected(key, False)
    restored.cleanup()
    assert not partial.exists() and restored.summary()["bytes"] == 0


@pytest.mark.parametrize("operation", ["expiry", "manual", "batch"])
def test_resolved_rollback_only_retires_row(exports, tmp_path, operation):
    key, output, manifest = _completed_export(exports, expired=False, size=7)
    exports.store.update(key, status="failed", error="original")
    exports.cleanup()
    row = exports.store.get(key)
    assert row["phase"] == "Rolled back" and not row["output_path"] and row["size_bytes"] == 0
    assert not output.exists() and not manifest.exists()

    # A resolved job owns no files, even if its old names are reused.
    output.write_bytes(b"new recording")
    manifest.write_bytes(b"new manifest")
    other = tmp_path / "offline" / "exports"
    exports.export_roots.append(other)
    remove = exports._remove_artifact

    def offline(path):
        if path.is_relative_to(other):
            raise OSError("unrelated volume unavailable")
        remove(path)

    with patch.object(exports, "_remove_artifact", side_effect=offline) as unlink:
        if operation == "expiry":
            exports.store.update(key, expires_at="2000")
            exports.cleanup()
        elif operation == "manual":
            assert exports.cancel_or_delete(key)["deleted"]
        else:
            assert exports.batch([key], "delete")["results"][0]["deleted"]
        unlink.assert_not_called()
    assert exports.store.get(key) is None
    assert output.read_bytes() == b"new recording" and manifest.read_bytes() == b"new manifest"
