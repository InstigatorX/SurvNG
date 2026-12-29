"""Refinement reads a fragmented segment while the recorder is still writing it."""
from __future__ import annotations

import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from survng.app.config import CameraConfig
from survng.app.motion_pipeline import object_detection
from survng.app.motion_pipeline.object_detection import (
    RECORDED_OPEN_SEGMENT_READY_SECONDS,
    RecordedMotionObjectDetector,
    _EventRecordedSampler,
)
from survng.app import recording_media
from survng.app.recording_media import fragmented_readable_seconds, mp4_playback_metadata
from survng.app.recording_process import index as recording_index
from survng.app.recording_process.recorder import Recorder


def _near(value: float):
    # Absolute: the default tolerance is relative, which on an epoch is
    # about half an hour.
    return pytest.approx(value, abs=0.05)


def _segment_path(root: Path, camera: str, start: float) -> Path:
    stamp = datetime.fromtimestamp(start)
    directory = root / "recordings" / camera / "main" / stamp.strftime("%Y-%m-%d") / stamp.strftime("%H")
    directory.mkdir(parents=True, exist_ok=True)
    return directory / stamp.strftime("%Y%m%d-%H%M%S.mp4")


def _running(recorder: Recorder, camera: str, *, fragmented: bool) -> None:
    key = (camera, "main")
    with recorder._lock:
        recorder.processes[key] = (Mock(poll=Mock(return_value=None)), Mock(), Mock())
        if fragmented:
            recorder._fragmented_keys.add(key)


@pytest.fixture(scope="module")
def fragmented_bytes(tmp_path_factory) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg unavailable")
    path = tmp_path_factory.mktemp("open-segment") / "complete.mp4"
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=160x120:rate=10:duration=8", "-c:v", "libx264", "-g", "10", "-bf", "2",
        "-movflags", Recorder._segment_layout_args(
            CameraConfig(id="x", name="X", stream_url="rtsp://x.invalid/x", recording_fragmented=True)
        )[1].removeprefix("movflags=").split(":")[0],
        "-y", str(path),
    ], check=True, capture_output=True, timeout=60)
    return path.read_bytes()


def _written_until(complete: bytes, fragments: int) -> bytes:
    """The file as it stands after FFmpeg has completed ``fragments`` fragments."""
    cursor, seen = 0, 0
    while cursor + 8 <= len(complete):
        size = int.from_bytes(complete[cursor:cursor + 4], "big")
        if complete[cursor + 4:cursor + 8] == b"moof":
            if seen == fragments:
                # Part-way through the next fragment: its header is written,
                # its media data is not all there yet.
                return complete[: cursor + size + 200]
            seen += 1
        cursor += size
    return complete


def test_plain_cameras_do_not_read_open_segments(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=False)
    assert not recorder.reads_open_segments("gate")
    assert recorder.open_recording("gate", time.time()) is None


def test_a_stopped_recorder_has_no_open_segment(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    recorder.processes[("gate", "main")][0].poll.return_value = 1
    assert not recorder.reads_open_segments("gate")
    assert recorder.open_recording("gate", time.time()) is None


def test_open_segment_grows_with_completed_fragments_and_is_never_indexed(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    assert recorder.reads_open_segments("gate")
    start = float(int(time.time()) - 4)
    path = _segment_path(tmp_path, "gate", start)

    path.write_bytes(_written_until(fragmented_bytes, 2))
    row = recorder.open_recording("gate", start + 1.5)
    assert row is not None and row["open"] and row["path"] == str(path)
    assert row["start_epoch"] == start
    assert row["end_epoch"] == _near(start + 2.0)

    # Before the open segment: not this file's business.
    assert recorder.open_recording("gate", start - 0.5) is None
    # Inside it but not written yet: the row says how far it has got.
    pending = recorder.open_recording("gate", start + 3.5)
    assert pending is not None and pending["end_epoch"] <= start + 3.5

    path.write_bytes(_written_until(fragmented_bytes, 4))
    assert recorder.open_recording("gate", start + 3.5)["end_epoch"] == _near(start + 4.0)

    assert recorder.recording_rows("gate", limit=8, source="main") == []
    assert recorder._take_recording_edge_refreshes() == {}


def test_the_open_segment_is_found_with_one_directory_listing(tmp_path, fragmented_bytes, monkeypatch):
    # The older-segment lookup below must not relist just because a slow
    # runner let a second pass.
    monkeypatch.setattr(recording_index, "OPEN_SEGMENT_RELIST_SECONDS", 3600.0)
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 3)
    _segment_path(tmp_path, "gate", start - 10).write_bytes(fragmented_bytes)
    _segment_path(tmp_path, "gate", start).write_bytes(_written_until(fragmented_bytes, 2))
    with patch.object(
        recorder, "_recent_hour_recording_files", wraps=recorder._recent_hour_recording_files,
    ) as listing:
        for offset in (0.5, 1.0, 1.5, 9.0, -2.0):
            recorder.open_recording("gate", start + offset)
    # Media storage is listed once per segment, not once per lookup.
    assert listing.call_count == 1


def test_no_open_file_is_remembered_instead_of_listed_on_every_lookup(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    # The camera stalled: FFmpeg is alive but its newest file is long closed.
    stale = float(int(time.time()) - 40)
    _segment_path(tmp_path, "gate", stale).write_bytes(fragmented_bytes)
    with patch.object(
        recorder, "_recent_hour_recording_files", wraps=recorder._recent_hour_recording_files,
    ) as listing:
        for _ in range(6):
            assert recorder.open_recording("gate", time.time() - 1.0) is None
        assert listing.call_count == 1
        # Looked for again later, not never.
        with recorder._lock:
            path, start, listed = recorder._open_segments[("gate", "main")]
            recorder._open_segments[("gate", "main")] = (path, start, listed - 5.0)
        recorder.open_recording("gate", time.time() - 1.0)
        assert listing.call_count == 2


def test_the_previous_process_last_file_is_not_taken_for_the_open_segment(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    now = time.time()
    # Killed 2 s ago; its file is recent enough to look active by age alone.
    old = _segment_path(tmp_path, "gate", float(int(now) - 6))
    old.write_bytes(_written_until(fragmented_bytes, 3))
    with recorder._lock:
        recorder._recorder_started_at[("gate", "main")] = now - 0.5
    # The new process has not created its file yet. The old file may be
    # offered as what it is, a closed one, but never as the open segment:
    # a target past its end must go to the index, not be polled for.
    row = recorder.open_recording("gate", now - 0.2)
    assert row is not None and row["path"] == str(old)
    assert row["open"] is False and row["end_epoch"] <= now - 0.2
    new = _segment_path(tmp_path, "gate", float(int(now)))
    new.write_bytes(_written_until(fragmented_bytes, 1))
    with recorder._lock:
        recorder._open_segments.pop(("gate", "main"))
    row = recorder.open_recording("gate", float(int(now)) + 0.5)
    assert row is not None and row["path"] == str(new)


def test_a_file_named_in_the_second_of_the_restart_is_looked_past(tmp_path, fragmented_bytes, monkeypatch):
    monkeypatch.setattr(recording_index, "OPEN_SEGMENT_RELIST_SECONDS", 3600.0)
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    key = ("gate", "main")
    second = float(int(time.time()) - 2)
    # The old process opened this file and was replaced within the same
    # second; by name alone it could be the new process's first file.
    old = _segment_path(tmp_path, "gate", second)
    old.write_bytes(_written_until(fragmented_bytes, 1))
    with recorder._lock:
        recorder._recorder_started_at[key] = second + 0.6
    assert recorder.open_recording("gate", second + 0.5)["path"] == str(old)
    new = _segment_path(tmp_path, "gate", second + 1)
    new.write_bytes(_written_until(fragmented_bytes, 1))
    # Within a second nothing is listed again ...
    assert recorder.open_recording("gate", second + 1.5)["path"] == str(old)
    # ... but it is not trusted for the rest of the segment either.
    monkeypatch.setattr(recording_index, "OPEN_SEGMENT_RELIST_SECONDS", 1.0)
    with recorder._lock:
        path, start, listed = recorder._open_segments[key]
        recorder._open_segments[key] = (path, start, listed - 1.5)
    assert recorder.open_recording("gate", second + 1.5)["path"] == str(new)


def test_the_segment_just_closed_stays_readable_until_the_index_has_it(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    key = ("gate", "main")
    start = float(int(time.time()) - 11)
    old = _segment_path(tmp_path, "gate", start)
    old.write_bytes(_written_until(fragmented_bytes, 3))
    with recorder._lock:
        # Found while it was open, some seconds ago.
        recorder._open_segments[key] = (old, start, time.time() - 5.0)
    # The recorder rolled over: the old file is complete, a new one is open.
    old.write_bytes(fragmented_bytes)
    new = _segment_path(tmp_path, "gate", start + 10)
    new.write_bytes(_written_until(fragmented_bytes, 1))

    current = recorder.open_recording("gate", start + 10.5)
    assert current["path"] == str(new) and current["open"]
    # A target in the last second of the closed segment: not indexed yet,
    # but readable to its full length without waiting for the indexer.
    closed = recorder.open_recording("gate", start + 7.5)
    assert closed is not None and closed["path"] == str(old)
    assert closed["open"] is False
    assert closed["end_epoch"] == _near(start + 8.0)
    assert recorder.open_recording("gate", start - 1.0) is None
    assert recorder._take_recording_edge_refreshes() == {}
    # It is forgotten once the index can be expected to have it.
    with recorder._lock:
        path, began, _expires, successor = recorder._previous_segments[key]
        recorder._previous_segments[key] = (path, began, time.time() - 1.0, successor)
    assert recorder.open_recording("gate", start + 7.5) is None


def test_the_just_closed_segment_is_found_without_any_earlier_lookup(tmp_path, fragmented_bytes):
    # A quiet camera: nothing asked about the segment while it was open, and
    # the only thing cached is a file from ten minutes ago.
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    key = ("gate", "main")
    start = float(int(time.time()) - 11)
    closed_file = _segment_path(tmp_path, "gate", start)
    closed_file.write_bytes(fragmented_bytes)
    open_file = _segment_path(tmp_path, "gate", start + 10)
    open_file.write_bytes(_written_until(fragmented_bytes, 1))
    for stale in (None, (tmp_path / "long-ago.mp4", start - 600.0, time.time() - 600.0), (None, 0.0, time.time() - 30.0)):
        with recorder._lock:
            recorder._previous_segments.pop(key, None)
            if stale is None:
                recorder._open_segments.pop(key, None)
            else:
                recorder._open_segments[key] = stale
        # An event in the last seconds of the segment that just closed.
        row = recorder.open_recording("gate", start + 7.5)
        assert row is not None and row["path"] == str(closed_file), stale
        assert row["open"] is False
        assert recorder.open_recording("gate", start + 10.5)["path"] == str(open_file)
    assert recorder._take_recording_edge_refreshes() == {}


def test_the_closed_file_is_still_found_late_in_the_open_segments_run(tmp_path, fragmented_bytes):
    # A job delayed by ten seconds, on a camera nothing else asked about.
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    key = ("gate", "main")
    now = float(int(time.time()))
    closed_file = _segment_path(tmp_path, "gate", now - 22)
    closed_file.write_bytes(fragmented_bytes)
    # Named 11 s ago and still being written: a late cut after a late name.
    open_file = _segment_path(tmp_path, "gate", now - 11)
    open_file.write_bytes(_written_until(fragmented_bytes, 4))

    row = recorder.open_recording("gate", now - 15.0)
    assert row is not None and row["path"] == str(closed_file) and row["open"] is False
    still_open = recorder.open_recording("gate", now - 9.0)
    assert still_open["path"] == str(open_file) and still_open["open"] is True
    # Usable until the index can be expected to have it, and no longer.
    assert recorder._previous_segments[key][2] == _near((now - 22) + 10 + 15)


def test_the_closed_files_length_is_read_once(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 11)
    closed_file = _segment_path(tmp_path, "gate", start)
    closed_file.write_bytes(fragmented_bytes)
    _segment_path(tmp_path, "gate", start + 10).write_bytes(_written_until(fragmented_bytes, 1))
    with patch.object(
        recording_index, "fragmented_readable_seconds", wraps=recording_index.fragmented_readable_seconds,
    ) as measure:
        for offset in (5.0, 6.0, 7.0, 7.5):
            assert recorder.open_recording("gate", start + offset)["path"] == str(closed_file)
    # A closed file does not grow; walking its fragment headers on storage
    # for every sample of every pass buys nothing.
    assert [call.args[0] for call in measure.call_args_list] == [closed_file]


def test_an_overdue_file_with_no_successor_is_not_taken_as_finished(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    # A long keyframe interval: the segment is 16 s in and still being
    # written. It is too old to be called open, but nothing follows it yet.
    start = float(int(time.time()) - 16)
    overdue = _segment_path(tmp_path, "gate", start)
    overdue.write_bytes(_written_until(fragmented_bytes, 5))
    row = recorder.open_recording("gate", start + 4.0)
    assert row["path"] == str(overdue) and row["open"] is False
    assert row["end_epoch"] == _near(start + 5.0)

    # It grew to 6 s, and then the next file appeared, named 6 s after it.
    overdue.write_bytes(_written_until(fragmented_bytes, 6)[:-200])
    assert recorder.open_recording("gate", start + 4.0)["end_epoch"] == _near(start + 6.0)
    successor = _segment_path(tmp_path, "gate", start + 6)
    successor.write_bytes(_written_until(fragmented_bytes, 1))
    with recorder._lock:
        path, began, _listed = recorder._open_segments[("gate", "main")]
        recorder._open_segments[("gate", "main")] = (path, began, time.time() - 5.0)
    # 5.5 s is in the first file. A length remembered from when it was 5 s
    # long would hand this instant to the successor's first frame, 0.5 s late.
    row = recorder.open_recording("gate", start + 5.5)
    assert row["path"] == str(overdue)
    assert row["end_epoch"] == _near(start + 6.0)


def test_the_open_file_is_read_only_where_it_has_grown(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 2)
    open_file = _segment_path(tmp_path, "gate", start)
    open_file.write_bytes(_written_until(fragmented_bytes, 3))
    assert recorder.open_recording("gate", start)["end_epoch"] == _near(start + 3.0)

    positions: list[int] = []
    real_scan = recording_media._scan_fragments

    def scan(path, track, cursor, ticks):
        positions.append(cursor)
        return real_scan(path, track, cursor, ticks)

    with patch.object(recording_media, "_scan_fragments", side_effect=scan), patch.object(
        recording_media, "_read_mp4_box", side_effect=AssertionError("header read again"),
    ):
        assert recorder.open_recording("gate", start)["end_epoch"] == _near(start + 3.0)
        open_file.write_bytes(_written_until(fragmented_bytes, 5))
        assert recorder.open_recording("gate", start)["end_epoch"] == _near(start + 5.0)
    # Each lookup starts where the last one stopped, past the fragments
    # already counted, and never back at the start of the file.
    assert positions[0] > 0 and positions[1] == positions[0]


def test_a_new_file_under_the_same_name_is_scanned_from_its_start(tmp_path, fragmented_bytes):
    path = tmp_path / "open.mp4"
    path.write_bytes(_written_until(fragmented_bytes, 3))
    seconds, scan = recording_media.fragmented_readable_progress(path)
    assert seconds == _near(3.0)
    # A restarted recorder rewrote the name within the same second, and the
    # new file is already longer than the old one was. Its fragments differ.
    other = tmp_path / "other.mp4"
    subprocess.run([
        shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "mandelbrot=size=160x120:rate=10", "-t", "8", "-c:v", "libx264", "-g", "10", "-bf", "2",
        "-movflags", "+frag_keyframe+delay_moov+default_base_moof", "-y", str(other),
    ], check=True, capture_output=True, timeout=60)
    path.write_bytes(other.read_bytes())
    assert recording_media.fragmented_readable_progress(path, scan)[0] == _near(8.0)
    # The same file, grown, is resumed and agrees with a scan from the start.
    path.write_bytes(_written_until(fragmented_bytes, 3))
    _seconds, scan = recording_media.fragmented_readable_progress(path)
    path.write_bytes(_written_until(fragmented_bytes, 6))
    assert recording_media.fragmented_readable_progress(path, scan)[0] == _near(6.0)
    assert recording_media.fragmented_readable_seconds(path) == _near(6.0)


def test_a_plain_closed_file_does_not_hand_its_time_to_the_open_segment(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 3)
    # The camera was just switched to fragmented: the file before is a
    # plain MP4, whose length cannot be told from fragment headers.
    plain = _segment_path(tmp_path, "gate", start)
    plain.write_bytes(b"not a fragmented file")
    _segment_path(tmp_path, "gate", start + 2).write_bytes(_written_until(fragmented_bytes, 1))
    row = recorder.open_recording("gate", start + 0.5)
    # Inside the plain file by name: for the index, not the open segment.
    assert row is not None and row["path"] == str(plain) and row["open"] is False
    assert row["end_epoch"] == start


def test_a_late_file_name_on_a_fragmented_camera_is_read_from_the_open_segment(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 10)
    # 8 s of video in the closed file; the next name landed at +9, a second
    # after that video ends. The index cannot bridge this until the open
    # file closes, about ten seconds from now.
    closed_file = _segment_path(tmp_path, "gate", start)
    closed_file.write_bytes(fragmented_bytes)
    open_file = _segment_path(tmp_path, "gate", start + 9)
    open_file.write_bytes(_written_until(fragmented_bytes, 1))

    in_hole = recorder.open_recording("gate", start + 8.5)
    assert in_hole["path"] == str(open_file) and in_hole["open"]
    assert in_hole["start_epoch"] == start + 9
    # Still inside the closed file's video: that file.
    assert recorder.open_recording("gate", start + 7.9)["path"] == str(closed_file)

    # A real gap before the open file is not bridged: the closed row comes
    # back and its end tells the caller to ask the index.
    far = _segment_path(tmp_path, "cam2", start + 12)
    far.write_bytes(_written_until(fragmented_bytes, 1))
    _segment_path(tmp_path, "cam2", start).write_bytes(fragmented_bytes)
    _running(recorder, "cam2", fragmented=True)
    gap = recorder.open_recording("cam2", start + 9.0)
    assert gap["open"] is False and gap["end_epoch"] == _near(start + 8.0)

    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=recorder, frame_reader=lambda *args, **kwargs: None,
    )
    with patch.object(recorder, "open_recording", wraps=recorder.open_recording) as asked:
        for offset in (8.1, 8.5, 8.9):
            row = sampler.recording_at(start + offset)
            assert row is not None and row["path"] == str(open_file)
    # The samples in one hole share one answer.
    assert asked.call_count == 1
    assert recorder._take_recording_edge_refreshes() == {}

    # The open file exists but has no fragment yet: its first frame, which
    # is what a hole sample reads, is not there. That is "look again soon",
    # not a read of an empty file.
    open_file.write_bytes(fragmented_bytes[:40])
    waiting = _EventRecordedSampler(
        camera_id="gate", recorder=recorder, frame_reader=lambda *args, **kwargs: None,
    )
    assert waiting.recording_at(start + 8.5) is None
    assert waiting.open_segment_pending and waiting.open_segment_lookups == 0


def test_a_listing_that_spans_a_restart_does_not_restore_the_old_file(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 3)
    _segment_path(tmp_path, "gate", start).write_bytes(_written_until(fragmented_bytes, 2))
    listed = recorder._recent_hour_recording_files

    def restart_during_listing(*args, **kwargs):
        files = listed(*args, **kwargs)
        with recorder._lock:
            recorder._recorder_generation[("gate", "main")] = 7
        return files

    _segment_path(tmp_path, "gate", start - 10).write_bytes(fragmented_bytes)
    with patch.object(recorder, "_recent_hour_recording_files", side_effect=restart_during_listing):
        recorder.open_recording("gate", start + 1.0)
    assert ("gate", "main") not in recorder._open_segments
    # Nor the closed file it saw: that belonged to the process now replaced.
    assert ("gate", "main") not in recorder._previous_segments


def test_a_restarted_recorder_forgets_the_segment_it_was_writing(tmp_path, fragmented_bytes):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 6)
    old = _segment_path(tmp_path, "gate", start)
    old.write_bytes(_written_until(fragmented_bytes, 2))
    assert recorder.open_recording("gate", start + 1.0)["path"] == str(old)

    camera = CameraConfig(
        id="gate", name="Gate", stream_url="rtsp://camera.invalid/main", recording_fragmented=True,
    )
    process = Mock(pid=4321, stderr=iter(()))
    process.poll.return_value = None
    spawned: list[float] = []

    def spawn(*_args, **_kwargs):
        time.sleep(0.02)
        spawned.append(time.time())
        return process

    with recorder._lock:
        recorder.processes.clear()
        recorder._previous_segments[("gate", "main")] = (old, start, time.time() + 60, True)
    with (
        patch("survng.app.recording_process.recorder.subprocess.Popen", side_effect=spawn),
        patch("survng.app.recording_process.recorder.packet_reports_supported", return_value=False),
        patch.object(recorder, "_audio_output_args", return_value=[]),
        patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
        patch.object(recorder, "_kill_pid"),
        patch("survng.app.recording_process.recorder.os.killpg"),
    ):
        try:
            before = time.time()
            recorder.start(camera, "main")
            key = ("gate", "main")
            # Start time is taken before the process exists, and every start
            # is a new generation.
            # (a first file named in the second before a late-recorded start
            # would never be recognised as this process's own).
            assert before <= recorder._recorder_started_at[key] < spawned[0]
            assert key not in recorder._previous_segments
            assert recorder._recorder_generation[key] == 1
            assert key not in recorder._open_segments
            # An old file can share this second or appear newer after a
            # backwards clock step. This generation has not opened a file.
            stamp = float(int(time.time()))
            stale = _segment_path(tmp_path, "gate", stamp)
            stale.write_bytes(_written_until(fragmented_bytes, 2))
            assert recorder.open_recording("gate", time.time() + 0.5) is None
            new = _segment_path(tmp_path, "gate", stamp - 1)
            new.write_bytes(_written_until(fragmented_bytes, 1))
            recorder.processes[key][2].published_paths.append(new)
            assert recorder.open_recording("gate", time.time() + 0.5)["path"] == str(new)
        finally:
            recorder.stop("gate", "main")
    assert not recorder.reads_open_segments("gate")


def test_readable_seconds_is_not_cached_as_the_file_grows(tmp_path, fragmented_bytes):
    path = tmp_path / "open.mp4"
    before = mp4_playback_metadata.__globals__["_cached_playback_metadata"].cache_info().currsize
    for fragments, expected in ((1, 1.0), (3, 3.0), (5, 5.0)):
        path.write_bytes(_written_until(fragmented_bytes, fragments))
        assert fragmented_readable_seconds(path) == _near(expected)
    after = mp4_playback_metadata.__globals__["_cached_playback_metadata"].cache_info().currsize
    assert after == before
    path.write_bytes(fragmented_bytes[:40])
    assert fragmented_readable_seconds(path) is None


class _OpenRecorder:
    """An index with nothing in it yet and one segment being written."""

    ffmpeg_path = "ffmpeg"
    hardware_acceleration = "off"
    segment_seconds = 10.0

    def __init__(self, start: float, readable: float, *, open_reads: bool = True) -> None:
        self.start = start
        self.readable = readable
        self.open_reads = open_reads
        self.index_lookups = 0

    def reads_open_segments(self, _camera_id: str) -> bool:
        return self.open_reads

    def open_recording(self, _camera_id: str, epoch: float):
        if not self.open_reads or epoch < self.start:
            return None
        return {
            "path": "open.mp4", "start_epoch": self.start,
            "end_epoch": self.start + self.readable, "open": True,
        }

    def recording_at(self, _camera_id: str, _epoch: float, request_refresh: bool = True):
        self.index_lookups += 1
        return None

    def recording_rows_between(self, *_args, **_kwargs):
        return []


def test_sampler_serves_the_open_segment_without_asking_the_indexer():
    recorder = _OpenRecorder(start=1000.0, readable=4.0)
    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=recorder, frame_reader=lambda *args, **kwargs: None,
    )
    row = sampler.recording_at(1003.5)
    assert row is not None and row["open"]
    assert sampler.open_segment_lookups == 1 and not sampler.open_segment_pending
    # Not written yet: a miss that must not send the indexer to list storage.
    assert sampler.recording_at(1004.5) is None
    assert sampler.open_segment_pending
    assert recorder.index_lookups == 0
    # Older than the open segment: the index answers, as before.
    assert sampler.recording_at(999.0) is None
    assert recorder.index_lookups == 1
    # The readable end moved on; a row kept beyond one pass would hide that.
    recorder.readable = 5.0
    sampler._open_row = None
    assert sampler.recording_at(1004.5) is not None


def test_offsets_of_one_pass_share_one_read_of_the_open_segment(monkeypatch):
    # Not a timing test: a stalled runner must not expire the memo mid-pass.
    monkeypatch.setattr(object_detection, "RECORDED_OPEN_SEGMENT_MEMO_SECONDS", 3600.0)
    recorder = _OpenRecorder(start=1000.0, readable=4.0)
    calls: list[float] = []
    original = recorder.open_recording
    recorder.open_recording = lambda camera, epoch: calls.append(epoch) or original(camera, epoch)
    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=recorder, frame_reader=lambda *args, **kwargs: None,
    )
    for epoch in (1001.0, 1001.5, 1002.0, 1003.0):
        assert sampler.recording_at(epoch) is not None
    assert calls == [1001.0]
    # Still routed correctly from the kept row: older goes to the index.
    assert sampler.recording_at(999.0) is None and recorder.index_lookups == 1


def test_the_last_frame_interval_of_the_written_data_waits_for_the_next_fragment():
    # Completed fragments end at 4.0 s; their last frame is one interval
    # earlier, so nothing can be decoded "at or after" 3.95 s yet.
    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=_OpenRecorder(start=1000.0, readable=4.0),
        frame_reader=lambda *args, **kwargs: None,
    )
    assert sampler.recording_at(1003.95) is None and sampler.open_segment_pending
    assert sampler.open_segment_lookups == 0
    assert sampler.recording_at(1003.7) is not None


def test_sampler_reads_the_just_closed_segment_whole_and_leaves_its_end_to_the_index():
    class Recorder(_OpenRecorder):
        def open_recording(self, _camera_id: str, epoch: float):
            if 990.0 <= epoch < 1000.0:
                return {"path": "closed.mp4", "start_epoch": 990.0, "end_epoch": 999.9, "open": False}
            return super().open_recording(_camera_id, epoch)

    recorder = Recorder(start=1000.0, readable=1.0)
    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=recorder, frame_reader=lambda *args, **kwargs: None,
    )
    # No tail margin: the file is complete, its last frames are all there.
    row = sampler.recording_at(999.85)
    assert row is not None and row["path"] == "closed.mp4" and not sampler.open_segment_pending
    # Past its end is a hole or the next segment: the index decides, and
    # this is not "wait for the next fragment".
    assert sampler.recording_at(999.95) is None
    assert recorder.index_lookups == 1 and not sampler.open_segment_pending
    # The kept closed row must not answer for the segment now open.
    assert sampler.recording_at(1000.5)["path"] == "open.mp4"


def test_a_failed_read_of_the_open_segment_is_not_followed_by_nudged_retries():
    single_reads: list[float] = []

    def single(_path, offset, **_kwargs):
        single_reads.append(offset)
        return None

    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=_OpenRecorder(start=1000.0, readable=4.0),
        frame_reader=single,
        # FFmpeg 8 cannot open a file that ends inside a fragment header.
        batch_frame_reader=lambda path, offsets, **kwargs: ({}, 1),
    )
    frames, processes, fallbacks = sampler.frames_at(
        Path("open.mp4"), [2.5, 3.5], deadline=None, single_frame_fallback=False,
    )
    assert (frames, processes, fallbacks) == ({}, 1, 0) and single_reads == []
    # A closed segment keeps the nudged single-frame fallback.
    sampler.frames_at(Path("closed.mp4"), [2.5, 3.5], deadline=None)
    assert single_reads == [2.5, 3.5]


def _detector(recorder) -> RecordedMotionObjectDetector:
    return RecordedMotionObjectDetector(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        SimpleNamespace(config=SimpleNamespace()),
        recorder,
        lambda: None,
    )


def test_refinement_is_due_a_fragment_after_the_frame_not_at_segment_close():
    target = 1_800_000_000.0
    fragmented = _detector(_OpenRecorder(start=target - 2.0, readable=1.0))
    assert fragmented._predicted_index_epoch(target, 0.75) == target + RECORDED_OPEN_SEGMENT_READY_SECONDS
    # A long settle still wins.
    assert fragmented._predicted_index_epoch(target, 3.0) == target + 3.0

    plain = _OpenRecorder(start=target - 2.0, readable=1.0, open_reads=False)
    # The newest indexed segment ended 2 s before the frame: wait for the next close.
    plain.recording_rows_between = lambda *args, **kwargs: [{"end_epoch": target - 2.0}]
    assert _detector(plain)._predicted_index_epoch(target, 0.75) == target + 8.0 + 1.0


def test_detector_reads_a_frame_from_the_segment_still_being_written(tmp_path, fragmented_bytes):
    recorder = Recorder(shutil.which("ffmpeg"), tmp_path, segment_seconds=10)
    recorder.hardware_acceleration = "off"
    _running(recorder, "gate", fragmented=True)
    start = float(int(time.time()) - 5)
    path = _segment_path(tmp_path, "gate", start)
    path.write_bytes(_written_until(fragmented_bytes, 4))
    backend = _detector(recorder)

    sampler = _EventRecordedSampler(
        camera_id="gate", recorder=recorder,
        frame_reader=backend._read_recorded_frame,
        batch_frame_reader=backend._read_recorded_frames,
    )
    row = sampler.recording_at(start + 2.5)
    assert row is not None and row["open"]
    frames, processes = backend._read_recorded_frames(Path(row["path"]), [2.5, 3.5])
    assert processes == 1 and set(frames) == {2.5, 3.5}
    for offset, item in frames.items():
        assert isinstance(item.frame, np.ndarray) and item.frame.shape == (120, 160, 3)
        assert offset <= item.actual_offset < offset + 0.1 + 1e-6
    # Beyond the completed fragments nothing is decodable yet, and nothing
    # was asked of the indexer for a file it must not index while open.
    assert sampler.recording_at(start + 4.5) is None and sampler.open_segment_pending
    assert recorder._take_recording_edge_refreshes() == {}


def test_a_frame_not_yet_written_is_polled_quickly_and_then_found(monkeypatch):
    event_epoch = 1_800_000_000.0
    recorder = _OpenRecorder(start=event_epoch - 3.0, readable=1.0)
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        # FFmpeg completes the fragment while refinement waits.
        recorder.readable = 6.0

    class Detector:
        config = None

        def detect(self, _frame, confidence_threshold=None):
            return [{"label": "car", "confidence": 0.9, "box": (2, 2, 12, 12)}]

    from tests.test_recorded_object_detection import detector_config, detected

    Detector.config = detector_config(
        confidence_threshold=0.5, require_incident_zone=False,
        event_confirmation_frames=1, event_class_confirmation_frames={},
    )
    Detector.detect = lambda self, _frame, confidence_threshold=None: [detected("car", 0.8, (2, 2, 12, 12))]
    backend = RecordedMotionObjectDetector(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        Detector(), recorder, lambda: None,
    )
    monkeypatch.setattr(object_detection, "RECORDED_EVENT_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(object_detection.time, "time", lambda: event_epoch + 20.0)
    monkeypatch.setattr(object_detection.time, "sleep", sleep)
    monkeypatch.setattr(
        backend, "_read_recorded_frames",
        lambda path, offsets, **kwargs: ({
            offset: object_detection._DecodedRecordedFrame(
                frame=np.zeros((20, 20, 3), dtype=np.uint8),
                actual_offset=offset,
                exact_timestamp=True,
            )
            for offset in offsets
        }, 1),
    )
    result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

    assert result.frame_source == "recorded_main"
    assert sleeps and sleeps[0] == object_detection.RECORDED_OPEN_SEGMENT_RETRY_SECONDS
    assert recorder.index_lookups == 0


def _polling_backend(monkeypatch, recorder, frames_reader, *, budget=None):
    from tests.test_recorded_object_detection import detector_config, detected

    class Detector:
        config = detector_config(
            confidence_threshold=0.5, require_incident_zone=False,
            event_confirmation_frames=1, event_class_confirmation_frames={},
        )

        def detect(self, _frame, confidence_threshold=None):
            return [detected("car", 0.8, (2, 2, 12, 12))]

    backend = RecordedMotionObjectDetector(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        Detector(), recorder, lambda: None, decode_budget=budget,
    )
    monkeypatch.setattr(object_detection, "RECORDED_EVENT_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(backend, "_read_recorded_frames", frames_reader)
    return backend


def test_quick_retries_of_an_unreadable_open_frame_are_capped(monkeypatch):
    event_epoch = 1_800_000_000.0
    # Everything is "written", but the decoder keeps returning nothing: a
    # stream with seconds between frames, or a frame that will not decode.
    recorder = _OpenRecorder(start=event_epoch - 3.0, readable=30.0)
    sleeps: list[float] = []
    clock = [0.0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    backend = _polling_backend(monkeypatch, recorder, lambda path, offsets, **kwargs: ({}, 1))
    monkeypatch.setattr(object_detection.time, "time", lambda: event_epoch + 20.0)
    monkeypatch.setattr(object_detection.time, "sleep", sleep)
    monkeypatch.setattr(object_detection.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(object_detection, "RECORDED_EVENT_RETRY_SECONDS", 6.0)
    backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

    quick = object_detection.RECORDED_OPEN_SEGMENT_QUICK_RETRIES
    assert sleeps[:quick] == [object_detection.RECORDED_OPEN_SEGMENT_RETRY_SECONDS] * quick
    # After that the ordinary interval: no FFmpeg four times a second for
    # the rest of the retry budget.
    ordinary = object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS
    assert sleeps[quick:quick + 3] == [ordinary] * 3
    assert len(sleeps) <= quick + 7


def test_the_open_files_frame_size_is_read_once_per_job(monkeypatch):
    from survng.app.motion_pipeline.recorded_decode_budget import RecordedDecodeBudget

    event_epoch = 1_800_000_000.0
    recorder = _OpenRecorder(start=event_epoch - 3.0, readable=30.0)
    budget = RecordedDecodeBudget(max_processes=2, memory_budget_bytes=512 << 20)
    clock = [0.0]
    sized: list[str] = []
    passes: list[int] = []

    def reader(path, offsets, **kwargs):
        passes.append(len(offsets))
        return ({}, 1)

    def dimensions(path):
        sized.append(str(path))
        return (3840, 2160)

    backend = _polling_backend(monkeypatch, recorder, reader, budget=budget)
    monkeypatch.setattr(object_detection, "mp4_video_dimensions", dimensions)
    monkeypatch.setattr(object_detection.time, "time", lambda: event_epoch + 20.0)
    monkeypatch.setattr(object_detection.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(object_detection.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(object_detection, "RECORDED_EVENT_RETRY_SECONDS", 4.0)
    backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

    # Several passes over the growing file, one look at its header: the
    # shared ceiling covers a 4K frame before the first decode, and the
    # per-size dimension cache does not gain an entry per pass.
    assert len(passes) > 1 and sized == ["open.mp4"]
    assert budget._largest_observed_frame_bytes == 3840 * 2160 * 3


def test_a_job_with_no_indexed_rows_reserves_memory_at_the_cameras_real_frame_size(monkeypatch):
    from survng.app.motion_pipeline.recorded_decode_budget import RecordedDecodeBudget

    event_epoch = 1_800_000_000.0
    recorder = _OpenRecorder(start=event_epoch - 3.0, readable=30.0)
    budget = RecordedDecodeBudget(max_processes=2, memory_budget_bytes=512 << 20)
    reservations: list[int | None] = []
    reserve = budget.reserve_workflow

    def record(**kwargs):
        reservations.append(kwargs.get("frame_bytes"))
        return reserve(**kwargs)

    monkeypatch.setattr(budget, "reserve_workflow", record)
    frame = np.zeros((20, 30, 3), dtype=np.uint8)
    backend = _polling_backend(
        monkeypatch, recorder,
        lambda path, offsets, **kwargs: ({
            offset: object_detection._DecodedRecordedFrame(frame=frame, actual_offset=offset, exact_timestamp=True)
            for offset in offsets
        }, 1),
        budget=budget,
    )
    monkeypatch.setattr(object_detection.time, "time", lambda: event_epoch + 20.0)
    backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))
    backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

    # The first job of a camera has nothing to go on and takes the fallback;
    # every later one is sized from what was actually decoded. Without this
    # each open-segment job reserved 36 MiB a frame and shut the others out.
    assert reservations == [None, frame.nbytes]
    assert budget.status()["active_workflows"] == 0

    # Another camera's first job has decoded nothing of its own. A frame
    # size borrowed from a smaller camera would under-reserve: the fallback.
    other = _polling_backend(
        monkeypatch, recorder,
        lambda path, offsets, **kwargs: ({}, 1),
        budget=budget,
    )
    monkeypatch.setattr(object_detection, "RECORDED_EVENT_RETRY_SECONDS", 0.2)
    other.detect(datetime.fromtimestamp(event_epoch, timezone.utc))
    assert reservations[-1] is None

    # A camera that does not read open segments is sized as it always was.
    recorder.open_reads = False
    backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))
    assert reservations[-1] is None


def test_a_sample_waiting_on_the_index_keeps_the_ordinary_retry_interval(monkeypatch):
    event_epoch = 1_800_000_000.0
    # The open file starts just after the event: the earliest samples are
    # before it and miss in the index (a restart gap), the later ones are in
    # it but not written yet.
    recorder = _OpenRecorder(start=event_epoch + 0.2, readable=0.0)
    sleeps: list[float] = []
    clock = [0.0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    backend = _polling_backend(monkeypatch, recorder, lambda path, offsets, **kwargs: ({}, 1))
    monkeypatch.setattr(object_detection.time, "time", lambda: event_epoch + 20.0)
    monkeypatch.setattr(object_detection.time, "sleep", sleep)
    monkeypatch.setattr(object_detection.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(object_detection, "RECORDED_EVENT_RETRY_SECONDS", 6.0)
    backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

    # Every index miss asks the indexer for a discovery (a directory listing
    # on the recording storage). Four passes a second would ask for four.
    assert recorder.index_lookups > 0
    assert sleeps and object_detection.RECORDED_OPEN_SEGMENT_RETRY_SECONDS not in sleeps
    assert len(sleeps) <= 7


def test_two_open_segment_jobs_fit_the_decode_budget_together():
    from survng.app.motion_pipeline.recorded_decode_budget import RecordedDecodeBudget

    budget = RecordedDecodeBudget(max_processes=2, memory_budget_bytes=261 << 20)
    full_hd = 1920 * 1080 * 3
    budget.observe_frame_bytes(full_hd)
    first = budget.reserve_workflow(maximum_frames=16, frame_bytes=full_hd, incident_epoch=1.0)
    assert first is not None
    # Sized from a real frame, a second job is admitted alongside the first.
    second = budget.reserve_workflow(
        maximum_frames=16, frame_bytes=full_hd, incident_epoch=2.0, deadline=time.monotonic() + 0.2,
    )
    assert second is not None
    second.release()
    # At the fallback size it is not: this is what every open-segment job did.
    blocked = budget.reserve_workflow(
        maximum_frames=16, incident_epoch=3.0, deadline=time.monotonic() + 0.2,
    )
    assert blocked is None
    first.release()
