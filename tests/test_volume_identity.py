"""Regression tests for expected-volume checks before index deletion."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
from survng.app.media_storage import MediaStorageRegistry
from survng.app.recording_process.recorder import Recorder
from survng.app.volume_identity import (
    VolumeGate,
    VolumeIdentityStore,
    WITNESS_NAME,
    before_final_witness,
)


def _row(path: Path, start: float) -> dict:
    return {
        "path": str(path),
        "name": path.name,
        "size_bytes": 8,
        "modified_at": start,
        "start_epoch": start,
        "duration_seconds": 10,
        "end_epoch": start + 10,
        "source": "main",
        "playable": 1,
        "health_error": "",
        "validated": 1,
        "stream_fingerprint": "",
        "fingerprint_checked": 1,
        "playback_duration_seconds": 10,
        "location_id": "default",
    }


class VolumeIdentityTests(unittest.TestCase):
    def test_established_identity_preserves_rows_when_the_mountpoint_remains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = root / "index"
            media = root / "media"
            media.mkdir()
            clip = media / "clip.mp4"
            clip.write_bytes(b"recording")
            recorder = Recorder("ffmpeg", media, segment_seconds=10, index_dir=index)
            start = time.time() - 30
            recorder._store_recording_rows("gate", "main", [_row(clip, start)])
            store = VolumeIdentityStore(index / "volume-identity.sqlite3")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            clip.unlink()
            (media / WITNESS_NAME).unlink()
            recorder._volume_gate_instance = VolumeGate(store, fallback_root=media)

            result = recorder.recording_at("gate", start + 1)
            with recorder._index_connection() as connection:
                remaining = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
            self.assertIsNone(result)
            self.assertEqual(remaining, 1)
            self.assertTrue(store.get(media).token)

    def test_replacement_disk_is_not_enrolled_by_a_mounted_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media"
            media.mkdir()
            store = VolumeIdentityStore(root / "volume-identity.sqlite3")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            original = store.get(media).token
            (media / WITNESS_NAME).write_text("replacement-token")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            gate = VolumeGate(store, fallback_root=media)
            clip = media / "clip.mp4"
            self.assertEqual(store.get(media).token, original)
            self.assertEqual(gate.verdict(clip), "unavailable")
            with patch("survng.app.volume_identity._mounted", return_value=False):
                self.assertFalse(store.reconcile(media, require_mount=False))
                self.assertEqual((media / WITNESS_NAME).read_text(), "replacement-token")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                self.assertTrue(store.reconcile(media, require_mount=False))
            self.assertEqual(store.get(media).token, original)
            self.assertEqual((media / WITNESS_NAME).read_text(), original)
            self.assertEqual(gate.verdict(clip), "confirmed_absent")

    def test_witness_mismatch_between_stat_and_final_read_preserves_the_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media"
            media.mkdir()
            clip = media / "clip.mp4"
            clip.write_bytes(b"recording")
            store = VolumeIdentityStore(root / "volume-identity.sqlite3")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            clip.unlink()
            recorder = Recorder("ffmpeg", media, segment_seconds=10, index_dir=root / "index")
            start = time.time() - 30
            recorder._store_recording_rows("gate", "main", [_row(clip, start)])
            recorder._volume_gate_instance = VolumeGate(store, fallback_root=media)

            def drop_witness(_dir_fd: int) -> None:
                os.remove(media / WITNESS_NAME)

            token = before_final_witness.set(drop_witness)
            try:
                result = recorder.recording_at("gate", start + 1)
            finally:
                before_final_witness.reset(token)
            with recorder._index_connection() as connection:
                remaining = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]

        self.assertIsNone(result)
        self.assertEqual(remaining, 1)

    def test_genuine_deletion_on_a_verified_volume_prunes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media"
            media.mkdir()
            clip = media / "clip.mp4"
            clip.write_bytes(b"recording")
            store = VolumeIdentityStore(root / "volume-identity.sqlite3")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            clip.unlink()
            recorder = Recorder("ffmpeg", media, segment_seconds=10, index_dir=root / "index")
            start = time.time() - 30
            recorder._store_recording_rows("gate", "main", [_row(clip, start)])
            recorder._volume_gate_instance = VolumeGate(store, fallback_root=media)

            self.assertIsNone(recorder.recording_at("gate", start + 1))
            with recorder._index_connection() as connection:
                remaining = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]

        self.assertEqual(remaining, 0)

    def test_volume_return_serves_the_indexed_file_without_reindex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media"
            media.mkdir()
            clip = media / "clip.mp4"
            clip.write_bytes(b"recording")
            store = VolumeIdentityStore(root / "volume-identity.sqlite3")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            witness = (media / WITNESS_NAME).read_text()
            (media / WITNESS_NAME).unlink()
            recorder = Recorder("ffmpeg", media, segment_seconds=10, index_dir=root / "index")
            start = time.time() - 30
            recorder._store_recording_rows("gate", "main", [_row(clip, start)])
            recorder._volume_gate_instance = VolumeGate(store, fallback_root=media)
            self.assertIsNone(recorder.recording_at("gate", start + 1))
            (media / WITNESS_NAME).write_text(witness)
            found = recorder.recording_at("gate", start + 1)

        self.assertEqual(found["path"], str(clip))

    def test_identity_database_stays_readable_when_the_media_root_is_gone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media"
            media.mkdir()
            store = VolumeIdentityStore(root / "state" / "volume-identity.sqlite3")
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(media)
            token = store.get(media).token
            for child in media.iterdir():
                child.unlink()
            media.rmdir()
            self.assertEqual(store.get(media).token, token)

    def test_unknown_stat_preserves_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp)
            clip = media / "clip.mp4"
            clip.write_bytes(b"recording")
            recorder = Recorder("ffmpeg", media, segment_seconds=10)
            start = time.time() - 30
            recorder._store_recording_rows("gate", "main", [_row(clip, start)])
            with patch("survng.app.recording_process.index.path_presence", return_value="unknown"):
                self.assertIsNone(recorder.recording_at("gate", start + 1))
                removed = recorder._prune_missing_index_rows()
            with recorder._index_connection() as connection:
                remaining = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
        self.assertEqual(removed, 0)
        self.assertEqual(remaining, 1)

    def test_required_mount_applies_to_locations_configured_through_a_symlink_or_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            disk = root / "disk"
            disk.mkdir()
            (root / "link").symlink_to(disk, target_is_directory=True)
            clip = disk / "recordings" / "gate" / "clip.mp4"
            for i, configured in enumerate((str(root / "link"), "~/disk")):
                with self.subTest(configured=configured), patch.dict(os.environ, {"HOME": str(root)}):
                    registry = MediaStorageRegistry(root, MediaStorageConfig(locations=[
                        MediaStorageLocationConfig(id="archive", path=configured, require_mount=True),
                    ]))
                    gate = VolumeGate(VolumeIdentityStore(root / f"volume-identity-{i}.sqlite3"), media_storage=registry)
                    with (
                        patch("survng.app.volume_identity._mounted", return_value=False),
                        patch.object(MediaStorageRegistry, "_has_mounted_ancestor", return_value=False),
                    ):
                        self.assertEqual(registry.status("archive").state, "not_mounted")
                        self.assertEqual(gate.verdict(clip), "unavailable")
                    with patch("survng.app.volume_identity._mounted", return_value=True):
                        self.assertEqual(gate.verdict(clip), "unavailable")
                        gate.store.note_mounted(disk)
                        self.assertEqual(gate.verdict(clip), "confirmed_absent")


def test_split_identity_protects_retention_and_recovery(tmp_path, monkeypatch):
    from survng.app.config import AppConfig
    from survng.app.database_retention import DatabaseRetention
    from survng.app.main_database import forget_startup_recovery
    from survng.app.manager import AppManager

    monkeypatch.setattr("survng.app.volume_identity._mounted", lambda _: True)
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    disk = tmp_path / "external"
    snapshot = disk / "snapshots" / "gate" / "old.jpg"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_bytes(b"original")
    index = tmp_path / "index"
    config = AppConfig(
        storage_dir=str(tmp_path / "local"), database_dir=str(tmp_path / "db"),
        recording_index_dir=str(index),
        media_storage=MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="disk", path=str(disk), require_mount=True),
        ]),
    )
    # The pre-upgrade recorder has already enrolled the original disk.
    store = VolumeIdentityStore(index / "volume-identity.sqlite3")
    store.note_mounted(disk)
    disk.rename(tmp_path / "original")
    snapshot.parent.mkdir(parents=True)
    snapshot.write_bytes(b"replacement")
    manager = AppManager(config)
    try:
        events = manager.events
        event = events.add_event("gate", "object", snapshot_path=str(snapshot),
                                 created_at="2020-01-01T00:00:00+00:00")
        assert manager.recorder._file_verdict(snapshot) == "unavailable"
        assert events.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 0
        assert snapshot.read_bytes() == b"replacement"
        assert events._snapshot_gate() is manager.recorder._volume_gate()
        retention = DatabaseRetention(events, lambda: config.database_retention)
        assert retention._motion_verdict(disk / "motion_samples" / "old.jpg") == "unavailable"
        assert not (disk / WITNESS_NAME).exists()
        snapshot.unlink()
        with events._connect() as connection:
            connection.execute("insert into media_deletion_claims(path, role, claimed_at) "
                               "values (?, 'snapshot', 0)", (str(snapshot),))
    finally:
        manager.stop_all()
    forget_startup_recovery()
    manager = AppManager(config)
    try:
        with manager.events._connect() as connection:
            assert connection.execute("select snapshot_path from events where id=?",
                                      (event["id"],)).fetchone()[0] == str(snapshot)
            assert connection.execute("select count(*) from media_deletion_claims").fetchone()[0] == 1
    finally:
        manager.stop_all()


def test_metadata_remembers_legacy_volume_across_index_rebuild(tmp_path, monkeypatch):
    monkeypatch.setattr("survng.app.volume_identity._mounted", lambda _: True)
    disk = tmp_path / "media"
    disk.mkdir()
    old = VolumeIdentityStore(tmp_path / "old" / "volume-identity.sqlite3")
    old.note_mounted(disk)
    (disk / WITNESS_NAME).write_text("wrong-disk")
    config = MediaStorageConfig(locations=[MediaStorageLocationConfig(
        id="photos", path=str(disk), roles=["snapshots"],
    )])
    for index in (tmp_path / "old" / "index.v2", tmp_path / "rebuilt"):
        registry = MediaStorageRegistry(tmp_path, config)
        registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=index)
        gate = registry.volume_gate()
        assert gate.store.get(disk) == old.get(disk)
        assert gate.verdict(disk / "snapshots" / "gone.jpg") == "unavailable"
        assert (disk / WITNESS_NAME).read_text() == "wrong-disk"


def test_conflicting_identities_block_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr("survng.app.volume_identity._mounted", lambda _: True)
    disk = tmp_path / "disk"
    disk.mkdir()
    for directory, token in (("index", "old"), ("db", "new")):
        (disk / WITNESS_NAME).write_text(token)
        VolumeIdentityStore(tmp_path / directory / "volume-identity.sqlite3").note_mounted(disk)
    registry = MediaStorageRegistry(tmp_path, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="archive", path=str(disk)),
    ]))
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    assert registry.volume_gate().verdict(disk / "snapshots" / "old.jpg") == "unavailable"
    assert (disk / WITNESS_NAME).read_text() == "new"


def test_snapshot_only_late_mount_enrolled_on_first_write(tmp_path, monkeypatch):
    disk = tmp_path / "disk"
    mounted = False
    monkeypatch.setattr("survng.app.volume_identity._mounted", lambda _: mounted)
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: mounted))
    registry = MediaStorageRegistry(tmp_path, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="photos", path=str(disk), roles=["snapshots"], require_mount=True),
    ]))
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    disk.mkdir()
    mounted = True
    photo = disk / "snapshots" / "example.jpg"
    gate = registry.volume_gate()
    assert gate.verdict(photo) == "unavailable"
    assert not (disk / WITNESS_NAME).exists()
    registry.directory("snapshots", "gate")
    assert gate.verdict(photo) == "confirmed_absent"
    (disk / WITNESS_NAME).unlink()
    assert gate.verdict(photo) == "unavailable"


def _start_optional_snapshots(tmp_path, disk):
    from survng.app.events import EventStore

    config = MediaStorageConfig(locations=[MediaStorageLocationConfig(
        id="photos", path=str(disk), roles=["snapshots"], require_mount=False,
    )])
    registry = MediaStorageRegistry(tmp_path, config)
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    return registry, EventStore(tmp_path / "local", database_dir=tmp_path / "db", media_storage=registry)


@pytest.mark.parametrize("recovery", [False, True], ids=["retention", "restart"])
def test_optional_late_mount_protects_snapshot_after_disappearance(tmp_path, monkeypatch, recovery):
    from survng.app.main_database import forget_startup_recovery

    mount = tmp_path / "mount"
    disk = mount / "media"
    disk.mkdir(parents=True)
    mounted = False
    monkeypatch.setattr(os.path, "ismount", lambda path: mounted and Path(path) == mount)

    registry, events = _start_optional_snapshots(tmp_path, disk)
    (disk / "snapshots" / "gate").mkdir(parents=True)
    assert not (disk / WITNESS_NAME).exists()
    mount.rename(tmp_path / "underlay")
    disk.mkdir(parents=True)
    mounted = True
    photo = registry.directory("snapshots", "gate", "gate") / "old.jpg"
    photo.write_bytes(b"original")
    event = events.add_event("gate", "object", snapshot_path=str(photo),
                             created_at="2020-01-01T00:00:00+00:00")
    mount.rename(tmp_path / "offline")
    (tmp_path / "underlay").rename(mount)
    mounted = False

    if recovery:
        with events._connect() as connection:
            connection.execute("insert into media_deletion_claims(path, role, claimed_at) "
                               "values (?, 'snapshot', 0)", (str(photo),))
        forget_startup_recovery()
        registry, events = _start_optional_snapshots(tmp_path, disk)
        with events._connect() as connection:
            assert connection.execute("select count(*) from media_deletion_claims").fetchone()[0] == 1
    else:
        photo.write_bytes(b"unrelated")
        assert events.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 0
        assert photo.read_bytes() == b"unrelated"

    with events._connect() as connection:
        assert connection.execute("select snapshot_path from events where id=?",
                                  (event["id"],)).fetchone()[0] == str(photo)
    assert (tmp_path / "offline" / photo.relative_to(mount)).read_bytes() == b"original"
    assert registry.volume_gate().verdict(photo) == "unavailable"
    with pytest.raises(OSError):
        registry.directory("snapshots", "gate", "gate")


@pytest.mark.parametrize("failure", ["no_database", "probe", "witness", "commit"])
def test_unverified_mount_blocks_placement_and_cleanup(tmp_path, monkeypatch, failure):
    disk = tmp_path / "disk"
    disk.mkdir()
    registry = MediaStorageRegistry(tmp_path, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="photos", path=str(disk), require_mount=False),
    ]))
    anchor = disk if failure == "no_database" else tmp_path
    registry.configure_volume_identity(database_dir=anchor / "db", recording_index_dir=anchor / "index")
    gate = registry.volume_gate()

    def probe(path):
        if failure == "probe":
            raise OSError("mount probe failed")
        return Path(path) == disk

    monkeypatch.setattr(os.path, "ismount", probe)
    if failure == "witness":
        monkeypatch.setattr("survng.app.volume_identity._write_witness", lambda *args, **kwargs: False)
    if failure == "commit":
        monkeypatch.setattr(gate.store, "_insert", lambda *args, **kwargs: None)
    with pytest.raises(OSError, match="unverified volume"):
        registry.directory("snapshots", "gate")
    assert not (disk / "snapshots").exists()
    photo = disk / "snapshots" / "old.jpg"
    assert gate.verdict(photo) == "unavailable"
    photo.parent.mkdir()
    photo.write_bytes(b"keep")
    with pytest.raises(OSError):
        gate.unlink(photo)
    assert photo.read_bytes() == b"keep"
    assert gate.store.get(disk) is None


def test_sticky_placement_checks_existing_witness_and_fails_over(tmp_path, monkeypatch):
    disk = tmp_path / "external"
    local = tmp_path / "local"
    disk.mkdir()
    local.mkdir()
    monkeypatch.setattr(os.path, "ismount", lambda path: Path(path) == disk)
    (disk / WITNESS_NAME).write_text("existing")
    registry = MediaStorageRegistry(tmp_path, MediaStorageConfig(placement="priority", locations=[
        MediaStorageLocationConfig(id="disk", path=str(disk), priority=100, require_mount=True),
        MediaStorageLocationConfig(id="local", path=str(local), priority=1),
    ]))
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    assert registry.directory("snapshots", "gate") == disk / "snapshots"
    disk.rename(tmp_path / "offline")
    disk.mkdir()
    (disk / WITNESS_NAME).write_text("other")
    assert registry.directory("snapshots", "gate") == local / "snapshots"
    assert registry.volume_gate().store.get(disk).token == "existing"
    assert (disk / WITNESS_NAME).read_text() == "other"
    assert not (disk / "snapshots").exists()
    assert registry.volume_gate().store.get(local).token == (local / WITNESS_NAME).read_text()


def test_local_snapshot_is_not_reassigned_to_a_late_mount(tmp_path, monkeypatch):
    from survng.app.main_database import forget_startup_recovery

    disk = tmp_path / "disk"
    disk.mkdir()
    mounted = False
    monkeypatch.setattr(os.path, "ismount", lambda path: mounted and Path(path) == disk)

    registry, events = _start_optional_snapshots(tmp_path, disk)
    photo = registry.directory("snapshots", "gate", "gate") / "old.jpg"
    photo.write_bytes(b"local")
    event = events.add_event("gate", "object", snapshot_path=str(photo),
                             created_at="2020-01-01T00:00:00+00:00")
    disk.rename(tmp_path / "local-disk")
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"unrelated")
    mounted = True
    for restart in (False, True):
        if restart:
            forget_startup_recovery()
            registry, events = _start_optional_snapshots(tmp_path, disk)
        with pytest.raises(OSError, match="unverified volume"):
            registry.directory("snapshots", "gate", "gate")
        assert events.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 0
        assert photo.read_bytes() == b"unrelated"
        assert not registry.volume_gate().store.reconcile(disk, require_mount=False)
        assert not (disk / WITNESS_NAME).exists()
        with events._connect() as connection:
            assert connection.execute("select snapshot_path from events where id=?",
                                      (event["id"],)).fetchone()[0] == str(photo)
    disk.rename(tmp_path / "late-mount")
    (tmp_path / "local-disk").rename(disk)
    mounted = False
    assert registry.volume_gate().verdict(photo) == "present"
    assert events.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 1
    assert (tmp_path / "late-mount" / photo.relative_to(disk)).read_bytes() == b"unrelated"


def test_local_directory_without_identity_anchor_rejects_swap_during_creation(tmp_path, monkeypatch):
    disk = tmp_path / "disk"
    disk.mkdir()
    registry = MediaStorageRegistry(disk, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="photos", path=str(disk), require_mount=False),
    ]))
    registry.configure_volume_identity(database_dir=disk / "db", recording_index_dir=disk / "index")
    assert registry.volume_gate().store.path is None
    photo = registry.directory("snapshots", "gate") / "photo.jpg"
    photo.write_bytes(b"local")
    registry.volume_gate().unlink(photo)
    assert not photo.exists()

    mkdir = Path.mkdir

    def swap(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == disk / "snapshots" / "gate":
            disk.rename(tmp_path / "old")
            mkdir(disk)

    monkeypatch.setattr(Path, "mkdir", swap)
    with pytest.raises(OSError, match="changed during placement"):
        registry.directory("snapshots", "gate", "gate")


def test_swap_between_stat_and_unlink_preserves_replacement(tmp_path):
    disk = tmp_path / "disk"
    disk.mkdir()
    photo = disk / "image.jpg"
    photo.write_bytes(b"old")
    store = VolumeIdentityStore(tmp_path / "db" / "volume-identity.sqlite3")
    assert store.reconcile(disk, require_mount=False)
    gate = VolumeGate(store, fallback_root=disk)

    def replace_root(_fd):
        disk.rename(tmp_path / "original")
        disk.mkdir()
        photo.write_bytes(b"new")

    hook = before_final_witness.set(replace_root)
    try:
        with unittest.TestCase().assertRaises(OSError):
            gate.unlink(photo)
    finally:
        before_final_witness.reset(hook)
    assert photo.read_bytes() == b"new"
    assert (tmp_path / "original" / photo.name).read_bytes() == b"old"


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("original_mounted", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
def test_unbound_upgrade_requires_verified_original_before_cleanup(
    tmp_path, monkeypatch, original_mounted, replacement,
):
    from survng.app.main_database import forget_startup_recovery

    disk = tmp_path / "photos"
    disk.mkdir()
    mounted = False
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: mounted))
    _, owner = _start_optional_snapshots(tmp_path, disk)
    # The old writer created a file without ever recording a volume token.
    mounted = original_mounted
    photo = disk / "snapshots" / "gate" / "sample.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"original")
    event = owner.add_event("gate", "object", snapshot_path=str(photo), created_at="2020")
    with owner._connect() as conn:
        if not replacement:
            conn.execute("insert into media_deletion_claims values (?, 'snapshot', 0)", (str(photo),))
    disk.rename(tmp_path / "original")
    mounted = not original_mounted
    photo.parent.mkdir(parents=True)
    if replacement:
        photo.write_bytes(b"unrelated")
    for _ in range(2):
        forget_startup_recovery()
        registry, owner = _start_optional_snapshots(tmp_path, disk)
        gate = registry.volume_gate()
        assert gate.verdict(photo) == "unavailable"
        with pytest.raises(OSError):
            registry.directory("snapshots", "gate", "gate")
        gate.store.note_mounted(disk)
        assert gate.store.get(disk) is None and not (disk / WITNESS_NAME).exists()
        owner.apply_snapshot_retention(time.time(), 100)
        with owner._connect() as conn:
            assert conn.execute("select snapshot_path from events where id=?", (event["id"],)).fetchone()[0] == str(photo)
            if not replacement:
                assert conn.execute("select count(*) from media_deletion_claims").fetchone()[0] == 1
        if replacement:
            assert photo.read_bytes() == b"unrelated"

    disk.rename(tmp_path / "replacement")
    (tmp_path / "original").rename(disk)
    mounted = original_mounted
    assert gate.verdict(photo) == "unavailable"
    assert photo.read_bytes() == b"original"
    assert gate.store.reconcile(disk, require_mount=False)
    assert owner.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 1
    assert not photo.exists()
    assert owner.apply_snapshot_retention(time.time(), 100)["selected_files"] == 0
    if replacement:
        assert (tmp_path / "replacement" / photo.relative_to(disk)).read_bytes() == b"unrelated"


def test_default_local_storage_with_colocated_databases_survives_reopen(tmp_path, monkeypatch):
    from survng.app.events import EventStore

    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: False))
    config = MediaStorageConfig(locations=[MediaStorageLocationConfig(id="main", path=str(tmp_path))])

    def start():
        registry = MediaStorageRegistry(tmp_path, config)
        registry.configure_volume_identity(database_dir=tmp_path, recording_index_dir=tmp_path)
        return registry, EventStore(tmp_path, media_storage=registry)

    registry, owner = start()
    photo = registry.directory("snapshots", "gate") / "sample.jpg"
    photo.write_bytes(b"original")
    owner.add_event("gate", "object", snapshot_path=str(photo), created_at="2020")
    registry, owner = start()
    assert registry.directory("snapshots", "gate") == photo.parent
    assert owner.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 1
    assert not photo.exists()


def test_unverified_relative_claim_cannot_redirect_into_verified_sibling(tmp_path, monkeypatch):
    from survng.app.events import EventStore
    from survng.app.main_database import forget_startup_recovery

    a, b = tmp_path / "media", tmp_path / "media-new"
    for root in (a, b):
        (root / "snapshots").mkdir(parents=True)
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    database = tmp_path / "database"
    store = EventStore(tmp_path, database)
    raw = "media/snapshots/gate/sample.jpg"
    with store._connect() as conn:
        conn.execute("insert into media_deletion_claims values (?, 'snapshot', 0)", (raw,))
    registry = MediaStorageRegistry(tmp_path, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="old", path=str(a), roles=["snapshots"]),
        MediaStorageLocationConfig(id="new", path=str(b), roles=["snapshots"]),
    ]))
    registry.configure_volume_identity(database_dir=database, recording_index_dir=tmp_path / "index")
    sibling = registry.directory("snapshots", "gate", "gate") / "sample.jpg"
    assert sibling.is_relative_to(b)
    sibling.write_bytes(b"unrelated")
    (a / "snapshots" / "gate").symlink_to(sibling.parent, target_is_directory=True)
    forget_startup_recovery()
    store = EventStore(tmp_path, database, registry)
    with store._connect() as conn:
        assert conn.execute("select count(*) from media_deletion_claims").fetchone()[0] == 1
    with pytest.raises(PermissionError):
        store._snapshot_path_for_retention(raw)
    assert sibling.read_bytes() == b"unrelated"


@pytest.mark.parametrize("layout", ["inside", "equal", "outside"])
def test_unbound_snapshot_relative_to_storage_directory(tmp_path, monkeypatch, layout):
    from survng.app.events import EventStore

    disk = tmp_path / "media"
    base = {"inside": disk / "snapshots", "equal": disk, "outside": tmp_path}[layout]
    photo = disk / "snapshots" / "gate" / "sample.jpg"
    photo.parent.mkdir(parents=True)
    db = tmp_path / "database"
    owner = EventStore(base, db)
    owner.add_event("gate", "object", snapshot_path=str(photo), created_at="2020")
    photo.write_bytes(b"unrelated")
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    registry = MediaStorageRegistry(base, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="media", path=str(disk), roles=["snapshots"]),
    ]))
    registry.configure_volume_identity(database_dir=db, recording_index_dir=tmp_path / "index")
    owner = EventStore(base, db, registry)
    assert owner.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 0
    assert photo.read_bytes() == b"unrelated"
    assert not (disk / WITNESS_NAME).exists()


def _prior_binding(path, root, monkeypatch, *, versioned=True, mounted=True):
    """Model the recorder's untracked index or the intermediate v1 auto-enrollment."""
    import sqlite3
    from contextlib import closing
    from survng.app.schema_migrations import MIGRATIONS, migrate_schema

    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, monkeypatch.context() as patcher:
        conn.execute("create table volume_identity(root text primary key, token text, external integer)")
        conn.execute("insert into volume_identity values(?, 'prior', ?)", (str(root), int(mounted)))
        conn.commit()
        if versioned:
            patcher.setitem(MIGRATIONS, "volume_identity", MIGRATIONS["volume_identity"][:1])
            migrate_schema(conn, "volume_identity")
    (root / WITNESS_NAME).write_text("prior")


@pytest.mark.parametrize("original_mounted", [False, True])
@pytest.mark.parametrize("claim", [False, True])
def test_intermediate_binding_does_not_authorize_historical_snapshots(
    tmp_path, monkeypatch, original_mounted, claim,
):
    from survng.app.events import EventStore
    from survng.app.main_database import forget_startup_recovery

    mounted = original_mounted
    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: mounted))
    disk = tmp_path / "photos"
    photo = disk / "snapshots/gate/sample.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"original")
    # The seed revision recorded the snapshot with no identity.
    owner = EventStore(tmp_path / "local", tmp_path / "db")
    event = owner.add_event("gate", "object", snapshot_path=str(photo), created_at="2020")
    disk.rename(tmp_path / "original")
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"unrelated")
    mounted = not original_mounted
    # Intermediate startup or a later placement bound the replacement.
    _prior_binding(tmp_path / "db/volume-identity.sqlite3", disk, monkeypatch, mounted=mounted)
    if claim:
        with owner._connect() as conn:
            conn.execute("insert into media_deletion_claims values (?, 'snapshot', 0)", (str(photo),))

    for _ in range(2):
        forget_startup_recovery()
        registry, owner = _start_optional_snapshots(tmp_path, disk)
        gate = registry.volume_gate()
        assert gate.verdict(photo) == gate.verdict(photo.with_name("missing.jpg")) == "unavailable"
        with pytest.raises(OSError):
            registry.directory("snapshots", "gate", "new")
        assert owner.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 0
        assert photo.read_bytes() == b"unrelated"
        with owner._connect() as conn:
            assert conn.execute("select snapshot_path from events where id=?", (event["id"],)).fetchone()[0] == str(photo)
            if claim:
                assert conn.execute("select count(*) from media_deletion_claims").fetchone()[0] == 1

    disk.rename(tmp_path / "replacement")
    (tmp_path / "original").rename(disk)
    mounted = original_mounted
    assert gate.verdict(photo) == "unavailable"
    assert not gate.store.reconcile(disk, require_mount=False)
    assert gate.store.reconcile(disk, require_mount=False, replace_unverified=True)
    assert (disk / WITNESS_NAME).read_text() != "prior"
    registry, owner = _start_optional_snapshots(tmp_path, disk)
    assert registry.volume_gate().verdict(photo) == "present"
    assert owner.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 1
    assert owner.apply_snapshot_retention(time.time(), 100)["selected_files"] == 0
    assert (tmp_path / "replacement" / photo.relative_to(disk)).read_bytes() == b"unrelated"


@pytest.mark.parametrize("prior_index,required,allowed", [
    ("untracked", True, True), ("untracked", False, False), ("versioned", True, False),
    ("none", True, False), ("samefile", True, False),
])
def test_only_independent_prior_recorder_anchor_confirms_required_mount(
    tmp_path, monkeypatch, prior_index, required, allowed,
):
    from survng.app.events import EventStore

    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    disk = tmp_path / "photos"
    photo = disk / "snapshots/gate/sample.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"photo")
    db, index = tmp_path / "db", tmp_path / "index"
    owner = EventStore(tmp_path / "local", db)
    owner.add_event("gate", "object", snapshot_path=str(photo), created_at="2020")
    _prior_binding(db / "volume-identity.sqlite3", disk, monkeypatch)
    if prior_index == "samefile":
        index = db
    elif prior_index != "none":
        _prior_binding(index / "volume-identity.sqlite3", disk, monkeypatch, versioned=prior_index == "versioned")
    for current_index in (index, tmp_path / "rebuilt"):
        registry = MediaStorageRegistry(tmp_path, MediaStorageConfig(locations=[MediaStorageLocationConfig(
            id="photos", path=str(disk), roles=["snapshots"], require_mount=required,
        )]))
        registry.configure_volume_identity(database_dir=db, recording_index_dir=current_index)
        gate = registry.volume_gate()
        assert gate.verdict(photo) == ("present" if allowed else "unavailable")
        assert gate.enroll(disk) == allowed
        assert (disk / WITNESS_NAME).read_text() == "prior"


def test_verified_original_with_prior_witness_resumes_after_restart(tmp_path, monkeypatch):
    from survng.app.events import EventStore

    monkeypatch.setattr(MediaStorageRegistry, "_has_mounted_ancestor", staticmethod(lambda _: True))
    disk = tmp_path / "photos"
    photo = disk / "snapshots/gate/sample.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"original")
    owner = EventStore(tmp_path / "local", tmp_path / "db")
    owner.add_event("gate", "object", snapshot_path=str(photo), created_at="2020")
    _prior_binding(tmp_path / "db/volume-identity.sqlite3", disk, monkeypatch)
    registry, _ = _start_optional_snapshots(tmp_path, disk)
    gate = registry.volume_gate()
    assert gate.store.needs_verification(disk)
    assert not gate.store.reconcile(disk, require_mount=False, replace_unverified=True)
    assert gate.store.reconcile(disk, require_mount=False)
    assert (disk / WITNESS_NAME).read_text() == "prior"
    assert gate.enroll(disk, placement=False)
    registry, owner = _start_optional_snapshots(tmp_path, disk)
    assert registry.volume_gate().verdict(photo) == "present"
    assert owner.apply_snapshot_retention(time.time(), 100)["deleted_files"] == 1
    assert not photo.exists()
