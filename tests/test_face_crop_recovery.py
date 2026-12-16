"""Regression checks on synthetic crops. No face detection or external media."""
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from survng.app.face_capture.pipeline import CapturedFace, CaptureResult
from survng.app.face_capture.store import FaceCaptureStore


def _capture(store, event_id):
    face = CapturedFace(0, 0.5, (0, 0, 8, 8), [], 0.9, 17.0,
                        np.ones(512, np.float32), np.zeros((8, 8, 3), np.uint8))
    store.record(event_id=event_id, camera_id="gate", event_epoch=100.0,
                 result=CaptureResult(faces=[face]), embedding_model="test", seconds=0.5)
    return Path(store.faces(event_id)[0]["crop_path"])


class Interrupted(BaseException):
    """Bypass ordinary I/O error recovery at a precise crash boundary."""


@pytest.mark.parametrize("action", ["forget", "replace"])
@pytest.mark.parametrize("after", [False, True], ids=["before-unlink", "after-unlink"])
def test_metadata_commit_and_interrupted_unlink(tmp_path, monkeypatch, action, after):
    from survng.app.face_capture.inventory import crop_inventory

    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)
    retained = _capture(store, 2)
    unlink = os.unlink

    def interrupt(path, **kwargs):
        assert Path(path).name == old.name
        if after:
            unlink(path, **kwargs)
        raise Interrupted

    with monkeypatch.context() as crash, pytest.raises(Interrupted):
        crash.setattr(os, "unlink", interrupt)
        if action == "forget":
            store.forget_events([1])
        else:
            _capture(store, 1)
    parked = old.parent / ".retiring" / old.name
    assert not old.exists() and parked.exists() is not after
    with store._connect() as connection:
        connection.execute("begin")
        assert crop_inventory(connection)["pending"] == int(not after)
    assert retained.exists()
    current = store.faces(1)
    if action == "forget":
        assert current == []
    else:
        assert len(current) == 1 and current[0]["crop_path"] != str(old)
    leftovers = []
    for _ in range(2):
        reopened = FaceCaptureStore(tmp_path)
        leftovers.append(old.exists() or parked.exists())
        assert retained.is_file()
        assert reopened.faces(1) == current
        assert all(Path(face["crop_path"]).is_file() for face in current)
    assert leftovers == [False, False]
    assert not _pending(reopened)


def _pending(store):
    with store._connect() as connection:
        return dict(connection.execute("select crop_path, attempts from face_crop_deletions"))


def test_alias_of_a_retained_capture_protects_the_target_until_repaired(tmp_path):
    store = FaceCaptureStore(tmp_path)
    target, alias = _capture(store, 1), _capture(store, 2)
    original = alias.rename(tmp_path / "original")
    alias.symlink_to(target.name)
    assert target.stat().st_nlink == 1
    assert store.forget_events([1]) == 1
    for _ in range(2):
        store = FaceCaptureStore(tmp_path)
        assert alias.is_file() and alias.is_symlink() and target.is_file()
        assert store.faces(2)[0]["crop_path"] == str(alias)
        assert str(target) in _pending(store)
    original.replace(alias)
    assert store.retry_crop_deletions() == 1
    assert alias.is_file() and not target.exists()


@pytest.mark.parametrize("interleave", ["before-rename", "before-unlink", "after-rename"])
def test_replacement_at_retirement_never_unlinks_the_substitute(tmp_path, monkeypatch, interleave):
    store = FaceCaptureStore(tmp_path)
    target = _capture(store, 1)
    parked = target.parent / ".retiring" / target.name
    control = tmp_path / "control"
    control.write_bytes(b"keep this")
    saved = tmp_path / "saved"
    rename, unlink = os.rename, os.unlink

    def switch_name(source, destination, **kwargs):
        assert source == destination == target.name
        rename(target, saved)
        rename(control, target)
        rename(source, destination, **kwargs)

    def inject_control(name, **kwargs):
        assert parked.is_file() and not target.exists()
        if interleave == "after-rename":
            rename(parked, saved)
            rename(control, parked)
            raise Interrupted
        rename(control, target)
        unlink(name, **kwargs)

    with monkeypatch.context() as fault:
        if interleave == "before-rename":
            fault.setattr(os, "rename", switch_name)
        else:
            fault.setattr(os, "unlink", inject_control)
        if interleave == "after-rename":
            with pytest.raises(Interrupted):
                store.forget_events([1])
        else:
            assert store.forget_events([1]) == 1
    for _ in range(2):
        store = FaceCaptureStore(tmp_path)
        if interleave == "before-unlink":
            assert target.read_bytes() == b"keep this" and not parked.exists()
        else:
            assert saved.is_file() and parked.read_bytes() == b"keep this"
            assert str(target) in _pending(store)


def test_untrusted_folder_or_occupied_quarantine_never_confers_cleanup_authority(tmp_path):
    store = FaceCaptureStore(tmp_path)
    target = _capture(store, 1)
    private = target.parent / ".retiring"
    private.mkdir(mode=0o700)
    parked = private / target.name
    parked.write_bytes(b"unrelated")
    assert store.forget_events([1]) == 1
    assert str(target) in _pending(store) and target.is_file()
    assert parked.read_bytes() == b"unrelated"
    parked.unlink()
    private.chmod(0o755)
    assert store.retry_crop_deletions() == 0 and target.exists()
    private.chmod(0o700)
    target.parent.chmod(0o775)
    assert store.retry_crop_deletions() == 0 and target.exists()
    target.parent.chmod(0o755)
    assert store.retry_crop_deletions() == 1 and not target.exists()


def test_owned_busy_day_can_drain_with_a_bounded_directory_check(tmp_path, monkeypatch):
    from survng.app.face_capture import crop_files

    store = FaceCaptureStore(tmp_path)
    target, retained = _capture(store, 1), _capture(store, 2)
    monkeypatch.setattr(crop_files, "DAY_ENTRY_LIMIT", 1)
    assert store.forget_events([1]) == 1
    assert retained.is_file() and not target.exists() and not _pending(store)


def _retire_without_unlink(store, monkeypatch, *event_ids):
    def unavailable(name, *args, **kwargs):
        raise PermissionError("synthetic busy file")

    with monkeypatch.context() as trouble:
        trouble.setattr(os, "rename", unavailable)
        assert store.forget_events(event_ids) == len(event_ids)


@pytest.mark.parametrize("stage", ["empty", "written", "uncommitted"])
def test_recover_new_crops_if_interrupted_before_replacement(tmp_path, monkeypatch, stage):
    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)
    fdopen, fsync = os.fdopen, os.fsync

    def open_interrupted(fd, mode, **kwargs):
        if mode == "wb":
            raise Interrupted
        return fdopen(fd, mode, **kwargs)

    def sync_interrupted(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise Interrupted

    def interrupt_event(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as crash, pytest.raises(Interrupted):
        if stage == "empty":
            crash.setattr(os, "fdopen", open_interrupted)
        elif stage == "written":
            crash.setattr(os, "fsync", sync_interrupted)
        else:
            # The rows and claims have changed, but the transaction is still open.
            crash.setattr(store, "_upsert_event", interrupt_event)
        _capture(store, 1)

    [path] = _pending(store)
    staged = Path(path)
    assert staged.is_file() and staged != old
    assert (staged.stat().st_size == 0) == (stage == "empty")
    for _ in range(2):
        reopened = FaceCaptureStore(tmp_path)
        assert not _pending(reopened)
        assert not staged.exists()
        assert old.is_file() and reopened.faces(1)[0]["crop_path"] == str(old)


def test_crash_before_writing_the_claim_cannot_leave_untracked_image_data(tmp_path, monkeypatch):
    from survng.app.face_capture import crop_files
    from survng.app.face_capture.inventory import crop_inventory

    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)

    def stop(*args):
        raise Interrupted

    with monkeypatch.context() as crash, pytest.raises(Interrupted):
        crash.setattr(crop_files, "_identity", stop)
        _capture(store, 1)
    reopened = FaceCaptureStore(tmp_path)
    assert old.is_file() and reopened.faces(1)[0]["crop_path"] == str(old)
    with store._connect() as connection:
        connection.execute("begin")
        sample = crop_inventory(connection)
    leftovers = [file for file in old.parent.glob("*.jpg") if file != old]
    assert sample["uncertain"] and sample["unreferenced"] == len(leftovers)
    assert all(file.stat().st_size == 0 for file in leftovers)


def test_another_opener_cannot_remove_an_active_write(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path)
    replace = store._replace_faces

    def check_interleaving(**kwargs):
        another = FaceCaptureStore(tmp_path)
        [path] = _pending(another)
        assert Path(path).is_file()
        replace(**kwargs)

    monkeypatch.setattr(store, "_replace_faces", check_interleaving)
    assert _capture(store, 1).is_file()
    assert not _pending(store)


@pytest.mark.parametrize("damage", ["replaced", "modified", "symlink", "hardlink"])
@pytest.mark.parametrize("before_retirement", [True, False])
def test_unverified_or_reused_file_is_preserved(tmp_path, monkeypatch, damage, before_retirement):
    store = FaceCaptureStore(tmp_path)
    path = _capture(store, 1)
    if not before_retirement:
        _retire_without_unlink(store, monkeypatch, 1)
    control = tmp_path / "control.jpg"
    if damage == "replaced":
        control.write_bytes(path.read_bytes())
        os.replace(control, path)  # same contents, new inode
    elif damage == "modified":
        path.write_bytes(b"a different crop")
    elif damage == "symlink":
        path.unlink()
        control.write_bytes(b"keep")
        path.symlink_to(control)
    else:
        os.link(path, control)
    contents = path.read_bytes()
    if before_retirement:
        assert store.forget_events([1]) == 1
    for _ in range(2):
        reopened = FaceCaptureStore(tmp_path)
        assert str(path) in _pending(reopened)
        assert path.read_bytes() == contents


def test_missing_leaf_is_complete_but_an_offline_or_replaced_directory_is_not(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path)
    first, second = _capture(store, 1), _capture(store, 2)
    _retire_without_unlink(store, monkeypatch, 1, 2)
    first.unlink()
    disconnected = tmp_path / "offline"
    store.crop_dir.rename(disconnected)
    assert store.retry_crop_deletions() == 0
    store.crop_dir.symlink_to(disconnected)
    assert store.retry_crop_deletions() == 0
    assert second.exists()
    with pytest.raises(OSError):
        _capture(store, 3)
    store.crop_dir.unlink()
    second.parent.mkdir(parents=True)
    second.write_bytes(b"replacement directory")
    assert store.retry_crop_deletions() == 0
    assert second.read_bytes() == b"replacement directory"
    store.crop_dir.rename(tmp_path / "other")
    disconnected.rename(store.crop_dir)
    assert store.retry_crop_deletions() == 2
    assert not _pending(store)
    assert not first.exists() and not second.exists()


def test_forged_crop_path_outside_the_owned_folder_is_never_used(tmp_path):
    store = FaceCaptureStore(tmp_path)
    path = _capture(store, 1)
    foreign = tmp_path / path.name
    foreign.write_bytes(b"retained")
    with store._connect() as connection:
        connection.execute("update face_captures set crop_path=?", (str(foreign),))
    assert store.forget_events([1]) == 1
    assert store.retry_crop_deletions() == 0
    assert path.exists() and foreign.read_bytes() == b"retained"


@pytest.mark.parametrize("alias", [False, True])
def test_reference_added_after_retirement_and_writer_at_unlink(tmp_path, monkeypatch, alias):
    store = FaceCaptureStore(tmp_path)
    retired, other = _capture(store, 1), _capture(store, 2)
    _retire_without_unlink(store, monkeypatch, 1)
    with store._connect() as conn:
        path = str(retired.parent) + "//" + retired.name if alias else str(retired)
        conn.execute("update face_captures set crop_path=? where event_id=2", (path,))
    assert FaceCaptureStore(tmp_path).retry_crop_deletions() == 0
    assert retired.exists()
    with store._connect() as conn:
        conn.execute("update face_captures set crop_path=? where event_id=2", (str(other),))

    unlink = os.unlink

    def race(name, **kwargs):
        assert name == retired.name
        with closing(sqlite3.connect(store.path, timeout=0)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("update face_captures set crop_path=? where event_id=2", (str(retired),))
        unlink(name, **kwargs)

    with monkeypatch.context() as concurrent:
        concurrent.setattr(os, "unlink", race)
        assert store.retry_crop_deletions() == 1
    assert not retired.exists() and other.is_file()


def test_failed_retirement_leaves_metadata_and_file_together(tmp_path):
    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)
    with store._connect() as connection:
        connection.execute(
            "create trigger fail before delete on face_capture_events begin select raise(abort,'stop'); end")
    with pytest.raises(sqlite3.IntegrityError, match="stop"):
        store.forget_events([1])
    assert not _pending(store)
    assert store.faces(1)[0]["crop_path"] == str(old) and old.is_file()


@pytest.mark.parametrize("action", ["capture", "failure", "forget"])
def test_event_write_must_take_effect_for_its_crop_transaction_to_commit(tmp_path, action):
    store = FaceCaptureStore(tmp_path)
    previous = _capture(store, 1) if action == "forget" else None
    operation = "delete" if previous else "insert"
    with store._connect() as connection:
        connection.execute(
            f"create trigger restored before {operation} on face_capture_events begin select raise(ignore); end")
    restored = FaceCaptureStore(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        if action == "capture":
            _capture(restored, 1)
        elif action == "failure":
            restored.record_failure(event_id=1, camera_id="gate", event_epoch=1.0, error="synthetic")
        else:
            restored.forget_events([1])
    assert not _pending(restored)
    assert restored.captured_event_ids() == ([1] if previous else [])
    assert len(restored.faces(1)) == int(previous is not None)
    assert list(restored.crop_dir.rglob("*.jpg")) == ([previous] if previous else [])


@pytest.mark.parametrize("action", ["replace", "forget"])
def test_retirement_claim_must_survive_the_last_metadata_write(tmp_path, action):
    store = FaceCaptureStore(tmp_path)
    original = _capture(store, 1)
    with store._connect() as connection:
        connection.execute(
            "create trigger restored after delete on face_captures begin "
            "delete from face_crop_deletions where crop_path=old.crop_path; end")
    restored = FaceCaptureStore(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        if action == "replace":
            _capture(restored, 1)
        else:
            restored.forget_events([1])
    assert restored.faces(1)[0]["crop_path"] == str(original)
    assert restored.captured_event_ids() == [1] and not _pending(restored)
    assert list(restored.crop_dir.rglob("*.jpg")) == [original]


@pytest.mark.parametrize("action", ["forget", "capture"])
@pytest.mark.parametrize("trigger", [
    "before insert on face_crop_deletions begin select raise(ignore); end",
    "after insert on face_crop_deletions begin update face_crop_deletions set witness='other'; end",
    "after insert on face_crop_deletions begin update face_crop_deletions set attempts=-1; end",
])
def test_restored_journal_must_accept_the_exact_claim_before_ownership_changes(tmp_path, action, trigger):
    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)
    with store._connect() as connection:
        connection.execute("create trigger restored " + trigger)
    restored = FaceCaptureStore(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        if action == "forget":
            restored.forget_events([1])
        else:
            _capture(restored, 1)
    assert restored.faces(1)[0]["crop_path"] == str(old) and not _pending(restored)
    assert [p for p in old.parent.glob("*.jpg") if p.stat().st_size] == [old]


@pytest.mark.parametrize("operation", ["insert", "delete"])
def test_ignored_capture_change_preserves_previous_event_and_image(tmp_path, operation):
    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)
    with store._connect() as connection:
        connection.execute(f"create trigger restored before {operation} on face_captures begin select raise(ignore); end")
    restored = FaceCaptureStore(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        if operation == "insert":
            _capture(restored, 1)
        else:
            restored.forget_events([1])
    assert restored.faces(1)[0]["crop_path"] == str(old) and restored.captured_event_ids() == [1]
    assert list(old.parent.glob("*.jpg")) == [old] and not _pending(restored)


def test_matching_conflict_is_valid_but_a_missing_peer_rolls_back_the_whole_batch(tmp_path):
    store = FaceCaptureStore(tmp_path)
    first, second = _capture(store, 1), _capture(store, 2)
    with store._connect() as connection:
        connection.execute("alter table face_crop_deletions add column obsolete text")
        connection.execute("insert into face_crop_deletions(crop_path,witness) "
                           "select crop_path,crop_witness from face_captures where event_id=1")
        connection.execute("create trigger restored before insert on face_crop_deletions begin select raise(ignore); end")
    with pytest.raises(sqlite3.IntegrityError):
        store.forget_events([1, 2])
    assert first.is_file() and second.is_file() and len(store.captured_event_ids()) == 2
    with store._connect() as connection:
        connection.execute("drop trigger restored")
    assert store.forget_events([1, 2]) == 2
    assert not _pending(store) and not first.exists() and not second.exists()


@pytest.mark.parametrize("collation", ["BINARY", "binary"])
def test_claim_keys_stay_binary_on_a_restored_nocase_column(tmp_path, monkeypatch, collation):
    store = FaceCaptureStore(tmp_path)
    target = _capture(store, 1)
    held = str(target.with_suffix(".JPG"))
    with store._connect() as connection:
        connection.executescript(
            "drop table face_crop_deletions;"
            "create table face_crop_deletions(crop_path text collate nocase not null,witness text not null,"
            f"attempts integer not null default 0,primary key(crop_path collate {collation}))")
        connection.execute("insert into face_crop_deletions values(?,'',-1)", (held,))
    restored = FaceCaptureStore(tmp_path)
    _retire_without_unlink(restored, monkeypatch, 1)
    assert _pending(restored) == {str(target): 1, held: -1}
    assert restored.retry_crop_deletions() == 1 and not target.exists()
    assert _pending(restored) == {held: -1}


def test_blocked_queue_entry_does_not_starve_a_later_page(tmp_path, monkeypatch):
    from survng.app.face_capture import crop_files

    store = FaceCaptureStore(tmp_path)
    monkeypatch.setattr(crop_files, "BATCH_SIZE", 2)
    paths = [_capture(store, event_id) for event_id in range(1, 6)]
    paths[0].write_bytes(b"reused")
    store.forget_events(range(1, 6))
    assert len(_pending(store)) == 4
    assert store.retry_crop_deletions() == 2
    assert store.retry_crop_deletions() == 1
    assert list(_pending(store)) == [str(paths[0])]
    assert paths[0].read_bytes() == b"reused"
    assert all(not p.exists() for p in paths[1:])


def test_old_directory_identity_does_not_block_a_current_claim_in_the_same_page(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path)
    stale, current = _capture(store, 1), _capture(store, 2)
    _retire_without_unlink(store, monkeypatch, 1, 2)
    with store._connect() as connection:
        connection.execute(
            "update face_crop_deletions set witness='old'||substr(witness,instr(witness,':')), attempts=0 "
            "where crop_path=?", (str(stale),))
    assert store.retry_crop_deletions() == 1
    assert stale.is_file() and not current.exists()
    assert list(_pending(store)) == [str(stale)]


def test_retry_does_not_recreate_an_offline_database(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path / "face?#%")
    path = _capture(store, 1)
    _retire_without_unlink(store, monkeypatch, 1)
    other = tmp_path / "disconnected"
    store.path.rename(other)
    assert store.retry_crop_deletions() == 0
    assert not store.path.exists() and path.is_file()
    other.rename(store.path)
    assert store.retry_crop_deletions() == 1


def test_inventory_counts_only_bounded_candidates_and_never_drains_the_queue(tmp_path, monkeypatch):
    from survng.app.face_capture.inventory import crop_inventory

    store = FaceCaptureStore(tmp_path)
    retained, candidate = _capture(store, 1), _capture(store, 2)
    _retire_without_unlink(store, monkeypatch, 2)
    old = retained.parent / "77-123456789-0.jpg"
    old.write_bytes(b"historical")
    (retained.parent / "alias.jpg").symlink_to(old)
    before = _pending(store)
    with store._connect() as conn:
        conn.execute("pragma query_only=1")
        with pytest.raises(ValueError, match="snapshot"):
            crop_inventory(conn)
        conn.execute("begin")
        conn.execute("select 1 from face_captures limit 1").fetchone()
        sidecars = {p.name for p in tmp_path.iterdir()}
        sample = crop_inventory(conn, limit=2)
        assert sample["truncated"] and sample["visited"] == 2
        assert crop_inventory(conn) == dict(
            visited=7, referenced=1, pending=1, unreferenced=1, unknown=1, truncated=False, uncertain=True)
        assert conn.in_transaction and not conn.total_changes
        assert sidecars == {p.name for p in tmp_path.iterdir()}
        with pytest.raises(ValueError):
            crop_inventory(conn, limit=4097)
    assert before == _pending(store)
    assert retained.exists() and candidate.exists() and old.read_bytes() == b"historical"


def _version_one(tmp_path, monkeypatch):
    from survng.app.face_capture.groups import ensure_group_schema
    from survng.app.face_capture.store import SCHEMA
    from survng.app.schema_migrations import MIGRATIONS, migrate_schema

    database = tmp_path / FaceCaptureStore.DATABASE_NAME
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript(SCHEMA)
        ensure_group_schema(conn)
        with monkeypatch.context() as previous:
            previous.setitem(MIGRATIONS, "face", MIGRATIONS["face"][:1])
            migrate_schema(conn, "face")
    return database


def test_read_only_inventory_without_a_restored_performance_index(tmp_path):
    from survng.app.face_capture.inventory import crop_inventory

    store = FaceCaptureStore(tmp_path)
    for event in range(1, 4):
        _capture(store, event).unlink()
    retained = _capture(store, 4)
    with store._connect() as conn:
        conn.execute("drop index face_captures_crop")
        conn.execute("pragma query_only=1")
        conn.execute("begin")
        clipped = crop_inventory(conn, limit=3)
        assert clipped["unknown"] == 1 and clipped["uncertain"] and not clipped["unreferenced"]
        complete = crop_inventory(conn)
        assert complete["referenced"] == 1 and complete["uncertain"]
        assert conn.in_transaction and not conn.total_changes and retained.is_file()
        assert not conn.execute("select 1 from sqlite_schema where name='face_captures_crop'").fetchone()


def test_upgrade_retains_unverifiable_legacy_files_and_restores_only_performance_indexes(tmp_path, monkeypatch):
    from survng.app.face_capture.inventory import crop_inventory

    database = _version_one(tmp_path, monkeypatch)
    old = tmp_path / "face-captures" / "gate" / "1970-01-01" / "1-123456789-0.jpg"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"legacy")
    with closing(sqlite3.connect(database)) as conn:
        conn.execute(
            "insert into face_captures(event_id,camera_id,track,offset_seconds,captured_epoch,box_json,"
            "landmarks_json,detector,confidence,norm,embedding,embedding_model,crop_path,capture_version,created_at)"
            "values(1,'gate',0,0,0,'[]','[]','yunet',1,1,x'00','test',?,1,'t')", (str(old),))
        conn.commit()
        receipt = conn.execute("select * from schema_migrations").fetchone()
        conn.execute("begin")
        assert crop_inventory(conn)["referenced"] == 1
    store = FaceCaptureStore(tmp_path)
    replacement = _capture(store, 1)
    assert old.read_bytes() == b"legacy" and replacement.is_file()
    assert _pending(store) == {str(old): -1}
    with store._connect() as connection:
        assert tuple(connection.execute("select * from schema_migrations where version=1").fetchone()) == receipt
        assert connection.execute("pragma user_version").fetchone()[0] == 2
        connection.execute("drop index face_captures_crop")
    with FaceCaptureStore(tmp_path)._connect() as connection:
        assert "face_captures_crop" in {r[1] for r in connection.execute("pragma index_list(face_captures)")}
    assert _pending(store) == {str(old): -1}


def test_upgrade_conflict_rolls_back_the_whole_step_and_retries(tmp_path, monkeypatch):
    database = _version_one(tmp_path, monkeypatch)
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("create table face_crop_deletions (other integer)")
        conn.execute("insert into face_crop_deletions values(4)")
        conn.commit()
        with pytest.raises(sqlite3.DatabaseError, match="face_crop_deletions"):
            FaceCaptureStore(tmp_path)
        assert conn.execute("pragma user_version").fetchone()[0] == 1
        assert conn.execute("select * from face_crop_deletions").fetchall() == [(4,)]
        assert conn.execute("select count(*) from schema_migrations").fetchone()[0] == 1
        assert "crop_witness" not in {r[1] for r in conn.execute("pragma table_info(face_captures)")}
        conn.execute("alter table face_crop_deletions rename to unrelated")
    with FaceCaptureStore(tmp_path)._connect() as connection:
        assert connection.execute("pragma user_version").fetchone()[0] == 2
        assert connection.execute("select * from unrelated").fetchone()[0] == 4


@pytest.mark.parametrize("damage", [
    "drop table face_crop_deletions;"
    "create table face_crop_deletions(crop_path text not null primary key,witness text not null,"
    "attempts integer not null,unique(attempts) on conflict replace)",
    "create unique index competing on face_crop_deletions(attempts) where attempts<2",
    "create unique index competing on face_crop_deletions(lower(crop_path))",
    "create unique index competing on face_crop_deletions(crop_path collate nocase)",
    "drop index face_captures_crop;create index face_captures_crop on face_captures(event_id)",
    "drop index face_crop_deletions_attempts;"
    "create index face_crop_deletions_attempts on face_crop_deletions(attempts) where attempts>1",
    "alter table face_crop_deletions rename to displaced;"
    "create table face_crop_deletions(crop_path text not null,witness text not null,attempts integer not null);"
    "insert into face_crop_deletions select * from displaced",
    "alter table face_crop_deletions rename to displaced;"
    "create table face_crop_deletions(crop_path text not null,witness text not null,attempts integer not null,"
    "extra integer, primary key(crop_path,extra))",
])
def test_restored_incompatible_schema_stops_before_cleanup(tmp_path, monkeypatch, damage):
    from survng.app.schema_migrations import SchemaMigrationError

    store = FaceCaptureStore(tmp_path)
    old = _capture(store, 1)
    _retire_without_unlink(store, monkeypatch, 1)
    with store._connect() as connection:
        connection.executescript(damage)
    with pytest.raises(SchemaMigrationError, match="face"):
        FaceCaptureStore(tmp_path)
    assert old.is_file()


def test_redundant_unique_path_key_preserves_independent_claims(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path)
    files = [_capture(store, event) for event in (1, 2)]
    with store._connect() as connection:
        connection.execute("create unique index extra on face_crop_deletions(attempts,crop_path) where attempts>=0")
    _retire_without_unlink(store, monkeypatch, 1, 2)
    assert len(_pending(store)) == 2
    assert not _pending(FaceCaptureStore(tmp_path))
    assert all(not file.exists() for file in files)


def test_indeterminate_interrupted_write_stays_for_manual_review(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path)
    previous = _capture(store, 1)
    fdopen = os.fdopen

    def short_write(fd, mode, **kwargs):
        if mode == "wb":
            os.write(fd, b"partial")
            raise Interrupted
        return fdopen(fd, mode, **kwargs)

    with monkeypatch.context() as interruption, pytest.raises(Interrupted):
        interruption.setattr(os, "fdopen", short_write)
        _capture(store, 1)
    [staged] = _pending(store)
    for _ in range(2):
        reopened = FaceCaptureStore(tmp_path)
        assert str(previous) == reopened.faces(1)[0]["crop_path"] and previous.exists()
        assert staged in _pending(reopened) and Path(staged).read_bytes() == b"partial"


def test_replacing_the_directory_aborts_publication_and_retains_the_previous_capture(tmp_path, monkeypatch):
    store = FaceCaptureStore(tmp_path)
    previous = _capture(store, 1)
    publish = store._replace_faces
    parked = tmp_path / "disconnected"

    def switch(**kwargs):
        previous.parent.rename(parked)
        previous.parent.mkdir()
        original = Path(kwargs["written"][0][1])
        original.write_bytes(b"foreign")
        publish(**kwargs)

    monkeypatch.setattr(store, "_replace_faces", switch)
    with pytest.raises(OSError, match="changed"):
        _capture(store, 1)
    [staged] = _pending(store)
    assert Path(staged).read_bytes() == b"foreign"
    previous.parent.rename(tmp_path / "foreign")
    parked.rename(previous.parent)
    assert store.retry_crop_deletions() == 1
    assert not Path(staged).exists()
    assert previous.is_file() and store.faces(1)[0]["crop_path"] == str(previous)


def test_conflicting_v1_column_cannot_confer_ownership(tmp_path, monkeypatch):
    database = _version_one(tmp_path, monkeypatch)
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("alter table face_captures add column crop_witness text not null default 'foreign'")
        with pytest.raises(sqlite3.DatabaseError, match="crop_witness"):
            FaceCaptureStore(tmp_path)
        assert conn.execute("pragma user_version").fetchone()[0] == 1
        assert not conn.execute("select 1 from sqlite_schema where name='face_crop_deletions'").fetchone()


def test_matching_backup_restores_pending_work_but_a_new_root_cannot_delete_old_media(tmp_path, monkeypatch):
    import shutil

    original = tmp_path / "original"
    store = FaceCaptureStore(original)
    expired, retained = _capture(store, 1), _capture(store, 2)
    _retire_without_unlink(store, monkeypatch, 1)
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    with store._connect() as source, closing(sqlite3.connect(recovery / store.DATABASE_NAME)) as backup:
        source.backup(backup)
    shutil.copytree(store.crop_dir, recovery / store.crop_dir.name)
    for _ in range(2):
        moved = FaceCaptureStore(recovery)
        assert str(expired) in _pending(moved)
        assert expired.is_file() and retained.is_file()
        assert (recovery / expired.relative_to(original)).is_file()
    # Restore the matching snapshot at its original path with the same media.
    with closing(sqlite3.connect(recovery / store.DATABASE_NAME)) as source, store._connect() as dest:
        source.backup(dest)
    restored = FaceCaptureStore(original)
    assert not _pending(restored)
    assert not expired.exists()
    assert retained.is_file() and restored.faces(2)[0]["crop_path"] == str(retained)
