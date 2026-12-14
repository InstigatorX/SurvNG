"""Fragmented recording segments: written by the recorder, read like plain ones."""
from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from survng.app.config import CameraConfig
from survng.app.media_exports import MediaExportManager
from survng.app.recording_media import (
    mp4_playback_metadata,
    mp4_stream_fingerprint,
    mp4_video_dimensions,
)
from survng.app.recording_process.recorder import Recorder
from survng.app.recording_process.segments import SegmentClock, SegmentPublisher


def _camera(**overrides) -> CameraConfig:
    return CameraConfig(
        id="gate", name="Gate", stream_url="rtsp://example.invalid/main", **overrides,
    )


def test_plain_mp4_is_the_default_and_adds_no_muxer_options():
    camera = _camera()
    assert camera.recording_fragmented is False
    assert Recorder._segment_layout_args(camera) == []


def test_a_fragmented_camera_gets_keyframe_fragments_with_a_delayed_moov():
    args = Recorder._segment_layout_args(_camera(recording_fragmented=True))
    assert args[0] == "-segment_format_options"
    options = dict(item.split("=", 1) for item in args[1].split(":"))
    assert set(options["movflags"].split("+")) - {""} == {
        "frag_keyframe", "delay_moov", "default_base_moof",
    }
    # Each finished fragment reaches the file at once instead of waiting in
    # FFmpeg's write buffer.
    assert options["flush_packets"] == "1"


def test_the_recorder_command_carries_the_layout_per_camera(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    cameras = [
        _camera(recording_fragmented=True),
        CameraConfig(id="door", name="Door", stream_url="rtsp://example.invalid/door"),
    ]
    # An empty stderr ends the recorder's log reader at once.
    processes = [Mock(pid=4321, stderr=iter(())), Mock(pid=4322, stderr=iter(()))]
    for process in processes:
        process.poll.return_value = None
        process.wait.return_value = 0
    with (
        patch("survng.app.recording_process.recorder.subprocess.Popen", side_effect=processes) as popen,
        patch.object(recorder, "_audio_output_args", return_value=[]),
        patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
        patch.object(recorder, "_kill_pid"),
        # stop() signals the process group; these pids are not ours.
        patch("survng.app.recording_process.recorder.os.killpg"),
    ):
        try:
            for camera in cameras:
                recorder.start(camera, "main")
        finally:
            for camera in cameras:
                recorder.stop(camera.id, "main")
    fragmented, plain = (call.args[0] for call in popen.call_args_list[:2])
    assert "survng_camera=gate" in fragmented and "survng_camera=door" in plain
    position = fragmented.index("-segment_format_options")
    # Muxer options belong to the output: after -segment_format, before the path.
    assert fragmented.index("-segment_format") < position == len(fragmented) - 3
    assert fragmented[position + 1].startswith("movflags=")
    assert fragmented[-1].endswith(".mp4")
    assert "-segment_format_options" not in plain
    assert len(fragmented) == len(plain) + 2


# --- Real FFmpeg -----------------------------------------------------------


@pytest.fixture(scope="module")
def segments(tmp_path_factory):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg unavailable")
    root = tmp_path_factory.mktemp("fragmented")
    source = root / "source.mkv"
    # Video with B-frames and audio, as cameras send it; a keyframe every second.
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=9",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=9",
        "-c:v", "libx264", "-g", "10", "-bf", "2", "-c:a", "aac", "-y", str(source),
    ], check=True, capture_output=True, timeout=60)
    written: dict[str, list[Path]] = {}
    for layout, camera in (
        ("plain", _camera()),
        ("fragmented", _camera(recording_fragmented=True)),
    ):
        directory = root / layout
        directory.mkdir()
        # The recorder's own segment muxer arguments, fed from a file.
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            "-f", "segment", "-segment_time", "3", "-reset_timestamps", "1",
            "-segment_format", "mp4", *Recorder._segment_layout_args(camera),
            str(directory / "seg%02d.mp4"),
        ], check=True, capture_output=True, timeout=60)
        written[layout] = sorted(directory.glob("seg*.mp4"))
    assert len(written["plain"]) == len(written["fragmented"]) == 3
    return SimpleNamespace(ffmpeg=ffmpeg, root=root, **written)


def _probe_duration(path: Path) -> float:
    result = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=duration", "-of", "csv=p=0", str(path),
    ], check=True, capture_output=True, text=True, timeout=30)
    return float(result.stdout.strip())


def test_fragmented_segments_report_the_same_video_duration_as_plain(segments):
    for plain, fragmented in zip(segments.plain, segments.fragmented, strict=True):
        _fingerprint, plain_duration = mp4_playback_metadata(plain)
        _fingerprint, fragmented_duration = mp4_playback_metadata(fragmented)
        assert plain_duration == pytest.approx(3.0)
        # Before the fragment reader this was None, and playback fell back to
        # durations estimated from file names.
        assert fragmented_duration == pytest.approx(plain_duration)
        assert fragmented_duration == pytest.approx(_probe_duration(fragmented), abs=0.001)


def test_plain_and_fragmented_segments_of_one_stream_share_identity(segments):
    # A different fingerprint would insert a playback discontinuity and split
    # exports wherever a camera's layout changed.
    for plain, fragmented in zip(segments.plain, segments.fragmented, strict=True):
        assert mp4_stream_fingerprint(plain)
        assert mp4_stream_fingerprint(fragmented) == mp4_stream_fingerprint(plain)
        assert mp4_video_dimensions(fragmented) == mp4_video_dimensions(plain) == (160, 120)


def _stream_starts(path: Path) -> list[str]:
    result = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time",
        "-of", "csv=p=0", str(path),
    ], check=True, capture_output=True, text=True, timeout=30)
    return sorted(result.stdout.split())


def _joined_frames(ffmpeg: str, paths: list[Path], listing: Path) -> list[str]:
    listing.write_text("".join(f"file '{path}'\n" for path in paths))
    result = subprocess.run([
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
        "-i", str(listing), "-ss", "1", "-t", "7", "-an", "-f", "framemd5", "-",
    ], check=True, capture_output=True, text=True, timeout=60)
    return [line for line in result.stdout.splitlines() if not line.startswith("#")]


def test_fragmented_segments_keep_each_tracks_start_offset(segments):
    # With empty_moov FFmpeg writes the index before it has seen a packet, so
    # B-frame video and audio lose their start offsets in every segment.
    offsets = set()
    for plain, fragmented in zip(segments.plain, segments.fragmented, strict=True):
        assert _stream_starts(fragmented) == _stream_starts(plain)
        offsets.update(_stream_starts(plain))
    # The source really has non-zero offsets, or this would prove nothing.
    assert any(float(item.split(",")[1]) > 0 for item in offsets)


def test_joined_playback_is_frame_identical_across_layouts(segments, tmp_path):
    plain = _joined_frames(segments.ffmpeg, segments.plain, tmp_path / "plain.ffconcat")
    fragmented = _joined_frames(segments.ffmpeg, segments.fragmented, tmp_path / "fragmented.ffconcat")
    # A camera switched part-way through: plain, then fragmented, then plain.
    mixed = _joined_frames(
        segments.ffmpeg,
        [segments.plain[0], segments.fragmented[1], segments.plain[2]],
        tmp_path / "mixed.ffconcat",
    )
    assert len(plain) == 70
    # Same frames at the same timestamps: no held frame at a segment join.
    assert fragmented == plain
    assert mixed == plain


def test_fragmented_layout_is_what_was_written(segments):
    def top_level(path: Path) -> list[bytes]:
        data = path.read_bytes()
        boxes, cursor = [], 0
        while cursor + 8 <= len(data):
            size = int.from_bytes(data[cursor:cursor + 4], "big")
            boxes.append(data[cursor + 4:cursor + 8])
            if size < 8:
                break
            cursor += size
        return boxes

    plain = top_level(segments.plain[0])
    fragmented = top_level(segments.fragmented[0])
    assert b"moof" not in plain and plain.index(b"moov") > plain.index(b"mdat")
    # The index comes first and every second of video starts a fragment (the
    # muxer may add a short one to flush trailing audio).
    assert fragmented.index(b"moov") < fragmented.index(b"moof")
    assert fragmented.count(b"moof") >= 3


def test_an_open_fragmented_segment_reports_only_its_completed_fragments(segments, tmp_path):
    complete = segments.fragmented[0].read_bytes()
    fragments = []
    cursor = 0
    while cursor + 8 <= len(complete):
        size = int.from_bytes(complete[cursor:cursor + 4], "big")
        if complete[cursor + 4:cursor + 8] == b"moof":
            fragments.append(cursor)
        cursor += size
    # FFmpeg is part-way through writing the third second's media data.
    third, fourth = fragments[2], fragments[3]
    writing = tmp_path / "open.mp4"
    writing.write_bytes(complete[: third + (fourth - third) // 2])
    _fingerprint, duration = mp4_playback_metadata(writing)
    assert duration == pytest.approx(2.0)
    assert mp4_video_dimensions(writing) == (160, 120)

    # Nothing but the initial moov yet: readable identity, no duration.
    started = tmp_path / "started.mp4"
    started.write_bytes(complete[: complete.index(b"moof") - 4])
    assert mp4_playback_metadata(started) == (mp4_stream_fingerprint(segments.fragmented[0]), None)


def test_index_validation_accepts_a_fragmented_segment(segments, tmp_path):
    recorder = Recorder(segments.ffmpeg, tmp_path, segment_seconds=3)
    duration, error = recorder._probe_recording(segments.fragmented[1])
    assert error == ""
    # Container duration includes the audio tail and B-frame lead-in.
    assert duration == pytest.approx(3.0, abs=0.5)


def test_index_resolves_exact_playback_duration_for_fragmented_rows(segments, tmp_path):
    recorder = Recorder(segments.ffmpeg, tmp_path, segment_seconds=3)
    path = segments.fragmented[2]
    stat = path.stat()
    row = {
        "path": str(path), "start_epoch": 1000.0, "duration_seconds": 3.0, "end_epoch": 1003.0,
        "size_bytes": stat.st_size, "modified_at": stat.st_mtime,
        "stream_fingerprint": "", "fingerprint_checked": 0, "playback_duration_seconds": None,
    }
    recorder.resolve_recording_playback_metadata([row])
    assert row["stream_fingerprint"] == mp4_stream_fingerprint(segments.plain[2])
    assert row["duration_seconds"] == pytest.approx(_probe_duration(path), abs=0.001)
    assert row["end_epoch"] == pytest.approx(1000.0 + row["duration_seconds"])


@pytest.mark.parametrize("fragmented", [True, False])
def test_catch_up_preserves_all_frames_and_index_times_across_recorder_restarts(tmp_path, fragmented):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg unavailable")

    def decoded(paths):
        frames = []
        for path in paths:
            output = subprocess.check_output([
                ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v", "-fps_mode",
                "passthrough", "-f", "framemd5", "-",
            ], timeout=15)
            frames.extend(line.split(b",")[-1].strip() for line in output.splitlines() if not line.startswith(b"#"))
        return frames

    # Feed four segments in a burst. A wall-clock filename overwrites the
    # previous segment when two keyframes cross cut points in the same second.
    source = tmp_path / "camera.mkv"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=8",
        "-c:v", "libx264", "-g", "10", "-bf", "0", str(source),
    ], check=True, timeout=15)
    original = decoded([source])
    assert len(set(original)) == 80
    recorder = Recorder(ffmpeg, tmp_path, segment_seconds=2)
    camera = _camera(recording_fragmented=fragmented)
    previous = set()
    with (
        patch.object(recorder, "_audio_output_args", return_value=[]),
        patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
        patch("survng.app.recording_process.recorder.ffmpeg_input_args", return_value=["-i", str(source)]),
    ):
        for _ in range(2):
            recorder.start(camera)
            process = recorder.processes[(camera.id, "main")][0]
            try:
                assert process.wait(timeout=15) == 0
            finally:
                recorder.stop(camera.id)
            paths = set(recorder.recordings_dir.glob("gate/main/????-??-??/??/*.mp4"))
            assert previous <= paths
            rows = recorder._recording_rows_for_files(camera.id, "main", list(paths - previous))
            assert len(rows) == 4
            assert decoded([row["path"] for row in rows]) == original
            starts = [row["start_epoch"] for row in rows]
            assert [t - starts[0] for t in starts] == pytest.approx([0, 2, 4, 6], abs=0.001)
            recorder._store_recording_rows(camera.id, "main", rows)
            assert recorder.indexed_path_subset(set(map(str, paths))) == set(map(str, paths))
            previous = paths


def test_open_segment_survives_a_clock_step_and_crash_recovery_is_idempotent(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate")
    root.mkdir(parents=True)
    recorder._queue_closed_recordings = Mock()
    publisher = SegmentPublisher.start(root)
    anchor = 1_800_003_599.75
    try:
        first = publisher.directory / "000000000.mp4"
        with first.open("wb", buffering=0) as stream:
            stream.write(b"fragment")
            with patch("time.time", return_value=anchor):
                publisher.publish()
            published = publisher.published_paths[0]
            stream.write(b"-tail")
            assert published.read_bytes() == b"fragment-tail"
        # A late keyframe cuts at 11.25s instead of the 10s target. The
        # second open occurs after a backward wall-clock step.
        publisher.journal.write_text("000000000.mp4,0,11.25\n")
        pending = publisher.directory / "000000001.mp4"
        pending.write_bytes(b"next")
        os.utime(pending, (anchor - 300, anchor - 300))
        recorder._recover_recording_segments("gate", "main")
        assert pending.exists()  # still leased
        with patch.object(Path, "unlink", side_effect=OSError("interrupted after link")):
            with pytest.raises(OSError):
                publisher.publish()
    finally:
        publisher.close()
    recorder._recover_recording_segments("gate", "main")
    recorder._recover_recording_segments("gate", "main")
    assert not publisher.directory.exists()
    recorder._queue_closed_recordings.assert_called_once()
    rows = recorder._recording_rows_for_files("gate", "main", list(root.glob("????-??-??/??/*.mp4")))
    assert [row["start_epoch"] for row in rows] == [anchor, anchor + 11.25]
    assert [Path(row["path"]).read_bytes() for row in rows] == [b"fragment-tail", b"next"]


def test_publisher_refuses_to_replace_an_unrelated_file_and_retries(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    pending = publisher.directory / "000000000.mp4"
    pending.write_bytes(b"original")
    try:
        actual_link = os.link

        def arrive_before_link(src, dst, **kwargs):
            dst.write_bytes(b"unrelated")
            actual_link(src, dst, **kwargs)

        with patch("os.link", side_effect=arrive_before_link) as link:
            with pytest.raises(FileExistsError):
                publisher.publish()
        target = link.call_args.args[1]
        assert target.read_bytes() == b"unrelated"
        assert pending.read_bytes() == b"original"
        target.unlink()
        publisher.publish()
        assert target.read_bytes() == b"original"
        publisher.cleanup()
    finally:
        publisher.close()


def test_recorder_recognizes_its_own_generation_template_only(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    camera = recorder._camera_dir("gate")
    template = f".survng-{'a'*32}/%09d.mp4"
    ps = (
        f"101 ffmpeg -f segment {camera}/{template}\n"
        f"102 ffmpeg -f segment {camera}/.survng-other/%09d.mp4\n"
        f"103 ffmpeg -f segment {camera}/{template} extra\n"
        f"104 ffmpeg -f segment {camera.parent}/live/{template}\n"
    )
    with patch("subprocess.check_output", return_value=ps):
        assert recorder._owned_ffmpeg_recorders({("gate", "main")}) == {("gate", "main"): [101]}


def test_startup_recovers_a_disabled_stream_on_the_previous_disk_only_after_verification(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    recorder.recording_roots.append(tmp_path / "previous" / "recordings")
    former = recorder.recording_roots[-1] / "gate" / "live"
    former.mkdir(parents=True)
    publisher = SegmentPublisher.start(former)
    pending = publisher.directory / "000000000.mp4"
    pending.write_bytes(b"pending")
    recorder._queue_closed_recordings = Mock()
    with (
        patch.object(recorder.retention, "start"),
        patch("survng.app.recording_process.index.threading.Thread"),
        patch.object(recorder, "_file_verdict", return_value="unavailable") as verdict,
        patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
    ):
        recorder.start_indexer([_camera(record=False, record_sub=False)])
        recorder._queue_closed_recordings.assert_not_called()
        verdict.return_value = "present"
        recorder._recovery_root_after.clear()
        recorder.reconcile({})
        assert pending.exists()
        # A late writer exit releases its generation even when policy never
        # authorizes a new writer to start on this volume.
        publisher.close()
        recorder.reconcile({})
        recorder.reconcile({})
        recorder._queue_closed_recordings.assert_called_once()
        camera_id, source, paths = recorder._queue_closed_recordings.call_args.args
        assert (camera_id, source) == ("gate", "live")
        assert len(paths) == 1 and paths[0].read_bytes() == b"pending"
        assert paths[0].is_relative_to(former)
        assert not publisher.directory.exists()


def test_publication_leaves_nfs_placeholders_to_the_client(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    marker = publisher.directory / ".nfs123"
    marker.write_bytes(b"client-owned")
    publisher.journal.touch()
    try:
        with patch("time.sleep"):
            with pytest.raises(OSError):
                publisher.cleanup()
        assert marker.read_bytes() == b"client-owned"
        assert publisher.owner.exists() and publisher.journal.exists()
        with patch("time.sleep", side_effect=lambda _: marker.unlink()):
            publisher.cleanup()
        assert not publisher.directory.exists()
        assert publisher.fd == -1
    finally:
        publisher.close()


@pytest.mark.parametrize("stop_requested", [True, False])
def test_exit_checkpoints_before_cleanup_and_survives_a_crash_before_drain(tmp_path, segments, stop_requested):
    recorder = Recorder(segments.ffmpeg, tmp_path)
    camera_dir = recorder._camera_dir("gate")
    camera_dir.mkdir(parents=True)
    publisher = SegmentPublisher.start(camera_dir)
    shutil.copyfile(segments.fragmented[0], publisher.directory / "000000000.mp4")
    publisher.journal.write_text("000000000.mp4,0,3\n")
    process = Mock()
    process.poll.return_value = None if stop_requested else 0
    stop = threading.Event()
    if stop_requested:
        stop.set()

    def checkpoint(paths):
        assert publisher.owner.exists() and publisher.journal.exists()
        recorder._queue_closed_recordings("gate", "main", paths)

    publisher.run(process, stop, 3, checkpoint, lambda: pytest.fail("unexpected deferral"))
    assert not publisher.directory.exists()
    assert not publisher.published_paths  # the normal stop path must not enqueue it again
    assert not recorder.recording_rows("gate")
    # Simulate a crash between the publisher's exit and the parent's normal
    # status/stop path. No camera restart or recording directory scan follows.
    reopened = Recorder(segments.ffmpeg, tmp_path)
    reopened.set_camera_enabled("gate", False)
    with patch.object(reopened, "_probe_recording", wraps=reopened._probe_recording) as probe:
        reopened._resume_final_index()
        reopened._resume_final_index()
    assert probe.call_count == 1
    assert len(reopened.recording_rows("gate")) == 1


def test_failed_exit_checkpoint_keeps_recovery_evidence(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    (publisher.directory / "000000000.mp4").write_bytes(b"capture")
    publisher.journal.write_text("000000000.mp4,0,3\n")
    process = Mock()
    process.poll.return_value = 0
    defer = Mock()
    publisher.run(process, threading.Event(), 3, Mock(side_effect=sqlite3.OperationalError("busy")), defer)
    defer.assert_called_once()
    assert publisher.owner.exists() and publisher.journal.exists()
    paths = list(publisher.published_paths)
    assert len(paths) == 1 and paths[0].read_bytes() == b"capture"
    queue = Mock()
    SegmentPublisher.recover(tmp_path, verified=lambda _: True, queue=queue)
    queue.assert_called_once_with(paths)
    assert not publisher.directory.exists()


def test_recovery_retries_a_late_mount_and_temporary_queue_failure_without_a_new_writer(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder.recordings_dir
    camera_dir = recorder._camera_dir("gate")
    camera_dir.mkdir(parents=True)
    publisher = SegmentPublisher.start(camera_dir)
    (publisher.directory / "000000000.mp4").write_bytes(b"first")
    publisher.publish()
    journal = "".join(f"{seq:09d}.mp4,{seq*10:.6f},{(seq+1)*10:.6f}\n" for seq in range(1000))
    publisher.journal.write_text(journal)
    assert len(journal) > 4096 and journal[-769] != "\n"
    (publisher.directory / "000001000.mp4").write_bytes(b"delayed")
    publisher.close()
    detached = tmp_path / "detached"
    root.rename(detached)
    failed = sqlite3.OperationalError("busy")
    queue = Mock(side_effect=[failed, None])
    recorder._queue_closed_recordings = queue
    with (
        patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
        patch("time.monotonic", return_value=100.0) as clock,
    ):
        recorder._recover_recording_segments("gate", "main")
        detached.rename(root)
        recorder.reconcile({})
        queue.assert_not_called()
        clock.return_value = 161.0
        recorder.reconcile({})
        assert queue.call_count == 1
        assert publisher.owner.exists() and publisher.journal.exists()
        recorder.reconcile({})
        recorder.reconcile({})
        assert queue.call_count == 2
        assert not publisher.directory.exists()
        paths = queue.call_args.args[2]
        assert [path.read_bytes() for path in paths] == [b"first", b"delayed"]
        assert recorder.recording_start_epoch(paths[1]) - recorder.recording_start_epoch(paths[0]) == 10000


def _stage_cut(publisher: SegmentPublisher, cut: int) -> Path:
    path = publisher.directory / f"{cut:09d}.mp4"
    path.write_bytes(b"fixture")
    return path


@pytest.mark.parametrize("jump", [1.4323, 3.5, -0.4])
@pytest.mark.parametrize("recover", [False, True])
def test_closed_cut_uses_its_own_start_and_keeps_its_path(tmp_path, jump, recover):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "main", *args)
    try:
        _stage_cut(publisher, 0)
        publisher.publish()
        anchor = publisher.anchor
        publisher.journal.write_text("000000000.mp4,0,8\n")
        _stage_cut(publisher, 1)
        publisher.publish()
        previous, provisional = publisher.published_paths
        # Discovery can race finalization, including reading a partial file.
        initial = recorder._recording_rows_for_files("gate", "main", [previous, provisional])
        recorder._store_recording_rows("gate", "main", initial)
        with publisher.journal.open("a") as stream:
            stream.write(f"000000001.mp4,{8 + jump},{17 + jump}\n")
        if recover:
            publisher.close()
            recorder._recover_recording_segments("gate", "main")
            assert not publisher.directory.exists()
        else:
            _stage_cut(publisher, 2)
            publisher.publish()
            assert list(publisher.published_paths)[:2] == [previous, provisional]
            recorder.processes["gate", "main"] = (Mock(), threading.Event(), publisher)
            _opened, closed = recorder._find_open_segment("gate", "main", anchor + 20)
            assert closed[0] == provisional
            assert closed[1] - anchor == pytest.approx(8 + jump, abs=1e-6)
            recorder._drain_segment_timings()
        # Both delayed discovery and a final probe carry the filename time.
        recorder._store_recording_rows("gate", "main", initial)
        initial[-1].update(validated=True, duration_seconds=9.0, end_epoch=anchor + 17)
        recorder._store_recording_rows("gate", "main", initial)
        restarted = Recorder("ffmpeg", tmp_path)
        rows = sorted(restarted.recording_rows("gate"), key=lambda r: r["start_epoch"])
        assert [r["path"] for r in rows] == [str(previous), str(provisional)]
        assert rows[1]["start_epoch"] - anchor == pytest.approx(8 + jump, abs=1e-6)
        assert rows[1]["end_epoch"] - anchor == pytest.approx(17 + jump, abs=1e-6)
        assert rows[1]["duration_seconds"] == 9.0
        groups, gaps = MediaExportManager._continuous_groups(rows, anchor, anchor + 30)
        if jump > 0:
            assert len(groups) == 2 and len(gaps) == 1
            assert gaps[0]["duration_seconds"] == pytest.approx(jump, abs=1e-6)
            midpoint = anchor + 8 + jump / 2
            assert restarted.recording_at("gate", midpoint) is None
            # Detection also consults a 1.5 s bridge for rounded legacy
            # names. A measured muxer gap must never supply a future frame.
            with patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 8)):
                assert restarted.recording_for_index_hole("gate", midpoint) is None
        else:
            assert len(groups) == 1 and not gaps
        epoch = anchor + 8 + jump + 1
        row = restarted.recording_at("gate", epoch)
        assert row["path"] == str(provisional)
        assert epoch - row["start_epoch"] == pytest.approx(1.0, abs=1e-6)
    finally:
        publisher.close()


def test_fast_media_clock_corrects_without_using_remote_mtime_and_replays_after_crash(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    try:
        anchor = 1_800_000_000.0
        for cut in range(130):
            path = _stage_cut(publisher, cut)
            os.utime(path, (anchor + 6000, anchor + 6000))
            if cut:
                with publisher.journal.open("a") as stream:
                    stream.write(f"{cut-1:09d}.mp4,{(cut-1)*10.006},{cut*10.006}\n")
            # A wall-clock adjustment after startup must not reset the mapping.
            with (
                patch("time.time", return_value=anchor if cut == 0 else anchor - 600 + cut * 10),
                patch("time.monotonic", return_value=50 + cut * 10),
            ):
                publisher.publish()
        tail = list(publisher.published_paths)
        labels = [recorder.recording_start_epoch(p) for p in tail]
        assert abs(labels[-1] - anchor - 1290) < 0.25
        assert min(b - a for a, b in zip(labels, labels[1:])) >= 9.95
    finally:
        publisher.close()
    queued = []
    SegmentPublisher.recover(root, verified=lambda _: True, queue=queued.extend)
    assert queued == tail


def test_stalls_and_bursts_do_not_reset_the_clock():
    clock = SegmentClock()
    for cut in range(1, 300):
        offset = cut * 10
        # Files 100 to 124 are delayed and all delivered by the same poll.
        now = 1250 if 100 <= cut <= 124 else offset
        assert clock.observe(offset, now) == 0


@pytest.mark.parametrize("seconds_per_cut", [10, 300])
@pytest.mark.parametrize("speed", [0.9995, 1.0005])
def test_clock_tracks_sustained_rate_error_in_both_directions(seconds_per_cut, speed):
    clock = SegmentClock()
    for cut in range(1, 43200 // seconds_per_cut + 1):
        offset = cut * seconds_per_cut
        observed = offset / speed
        shift = clock.observe(offset, observed)
        assert abs(offset + shift - observed) < 2.0


def test_index_failure_preserves_the_csv_and_retries_on_recovery(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    _stage_cut(publisher, 0)
    _stage_cut(publisher, 1)
    publisher.journal.write_text("000000000.mp4,0,8\n000000001.mp4,10,16\n")
    publisher.publish()
    anchor = publisher.anchor
    publisher.close()
    with patch.object(recorder, "_store_segment_timing", side_effect=sqlite3.OperationalError("busy")):
        recorder._recover_recording_segments("gate", "main")
        assert publisher.owner.exists() and publisher.journal.exists()
    recorder._recover_recording_segments("gate", "main")
    assert not publisher.directory.exists()
    (row,) = recorder.recording_rows("gate")
    assert row["start_epoch"] - anchor == pytest.approx(10, abs=1e-6)


def test_muxer_gap_precedes_the_cut_in_real_playback_and_export(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg unavailable")
    source = tmp_path / "stream.mkv"
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=160x120:rate=20:duration=7", "-vf", r"setpts=PTS+gte(N\,40)*1.6/TB",
        "-fps_mode", "vfr", "-c:v", "libx264", "-threads", "1", "-bf", "0", "-g", "40", str(source),
    ], check=True, timeout=15)
    recorder = Recorder(ffmpeg, tmp_path, segment_seconds=2)
    camera = _camera(recording_fragmented=True)
    with (
        patch.object(recorder, "_audio_output_args", return_value=[]),
        patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
        patch("survng.app.recording_process.recorder.ffmpeg_input_args", return_value=["-i", str(source)]),
    ):
        recorder.start(camera)
        try:
            assert recorder.processes[(camera.id, "main")][0].wait(timeout=15) == 0
        finally:
            recorder.stop(camera.id)
    recorder._resume_final_index()
    rows = sorted(recorder.recording_rows(camera.id), key=lambda r: r["start_epoch"])
    origin = rows[0]["start_epoch"]
    assert [r["start_epoch"] - origin for r in rows] == pytest.approx([0, 3.6, 5.6, 7.6], abs=.001)
    assert [r["duration_seconds"] for r in rows] == pytest.approx([2, 2, 2, 1], abs=.001)
    assert recorder.recording_at(camera.id, origin + 3) is None
    assert recorder.recording_for_index_hole(camera.id, origin + 3) is None
    selected = recorder.recording_at(camera.id, origin + 4)
    assert selected["path"] == rows[1]["path"]

    def frame(path, offset):
        return subprocess.check_output([
            ffmpeg, "-v", "error", "-i", str(path), "-ss", f"{offset:.6f}",
            "-frames:v", "1", "-f", "md5", "-",
        ], timeout=15)

    assert frame(selected["path"], origin + 4 - selected["start_epoch"]) == frame(source, 4)
    groups, gaps = MediaExportManager._continuous_groups(rows, origin, origin + 9)
    assert [len(g) for g in groups] == [1, 3]
    assert gaps[0]["duration_seconds"] == pytest.approx(1.6, abs=.001)


@pytest.mark.parametrize("restart", [False, True])
def test_timing_write_failure_does_not_block_other_cuts_or_expire_work(tmp_path, restart):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "main", *args)
    recorder.processes["gate", "main"] = (Mock(), threading.Event(), publisher)
    try:
        with patch.object(recorder, "_store_segment_timing", side_effect=sqlite3.OperationalError("busy")) as store:
            for cut in range(70):
                _stage_cut(publisher, cut)
                if cut:
                    with publisher.journal.open("a") as stream:
                        begin = (cut - 1) * 10 + (1.4323 if cut == 2 else 0)
                        stream.write(f"{cut-1:09d}.mp4,{begin},{cut*10}\n")
                publisher.publish()
                assert publisher.sequence == cut + 1
                if cut in (2, 3, 69):
                    recorder._drain_segment_timings()
            assert store.call_count == 3
        assert len(list(root.glob("????-??-??/??/*.mp4"))) == 70
        assert not list(publisher.directory.glob("*.mp4"))
        if restart:
            publisher.close()
            recorder = Recorder("ffmpeg", tmp_path)
            recorder._recover_recording_segments("gate", "main")
            assert not publisher.directory.exists()
        else:
            recorder._drain_segment_timings()  # no new media to trigger the retry
        (row,) = recorder.recording_rows("gate")
        assert row["start_epoch"] - publisher.anchor == pytest.approx(11.4323, abs=1e-6)
    finally:
        publisher.close()


@pytest.mark.parametrize("race", ["volume_unknown", "identity_changed"])
def test_unconfirmed_compare_and_swap_preserves_correction_for_recovery(tmp_path, race):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    _stage_cut(publisher, 0)
    _stage_cut(publisher, 1)
    publisher.journal.write_text("000000000.mp4,0,8\n000000001.mp4,10,16\n")
    publisher.publish()
    path = publisher.published_paths[-1]
    stale = recorder._recording_rows_for_files("gate", "main", [path])
    stale[0].update(validated=True)
    recorder._store_recording_rows("gate", "main", stale)
    path.write_bytes(b"finalized video")
    publisher.close()
    real_verdict = recorder._file_verdict
    attempts = 0

    def interrupt_retry(candidate):
        nonlocal attempts
        if candidate == path:
            attempts += 1
            if attempts == 2:
                if race == "volume_unknown":
                    return "unavailable"
                # Change the indexed identity between reading the conflict
                # and retrying the conditional update.
                with recorder._index_connection() as conn:
                    conn.execute("update recordings set size_bytes = size_bytes + 1")
        return real_verdict(candidate)

    with patch.object(recorder, "_file_verdict", side_effect=interrupt_retry):
        recorder._recover_recording_segments("gate", "main")
    assert attempts >= 2
    assert publisher.owner.exists() and publisher.journal.exists()
    recorder._recover_recording_segments("gate", "main")
    assert not publisher.directory.exists()
    (row,) = recorder.recording_rows("gate")
    assert row["start_epoch"] - publisher.anchor == pytest.approx(10, abs=1e-6)
    assert row["size_bytes"] == path.stat().st_size


def _staged_timing_backlog(tmp_path, count):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.correct = Mock()
    for cut in range(count + 1):
        _stage_cut(publisher, cut)
    publisher.journal.write_text("".join(
        f"{cut:09d}.mp4,{cut * 10 + (1 if cut else 0)},{(cut + 1) * 10}\n"
        for cut in range(count + 1)
    ))
    publisher.publish()
    return publisher


def test_timing_backlog_checkpoints_tail_once_and_rotates_failures_on_restart(tmp_path):
    publisher = _staged_timing_backlog(tmp_path, 42)
    paths = list(publisher.published_paths)
    publisher.close()  # interrupted while still running
    queue = Mock()
    attempts = []
    blocked = set()

    def correct(path, start, duration):
        assert queue.call_count == 1
        attempts.append(path)
        if path in blocked or len(attempts) <= 17:
            blocked.add(path)
            raise OSError("unconfirmed recording identity")

    def recover():
        try:
            SegmentPublisher.recover(tmp_path, verified=lambda _: True, queue=queue, correct=correct)
        except OSError as exc:
            assert str(exc) == "unconfirmed recording identity"

    for _ in range(6):
        before = len(attempts)
        recover()
        assert 0 < len(attempts) - before <= 16
        assert publisher.owner.exists() and publisher.journal.exists()
    assert set(attempts) == set(paths[1:])
    assert all(attempts.count(path) == 1 for path in set(paths[1:]) - blocked)
    queue.assert_called_once_with(paths)
    blocked.clear()
    for _ in range(3):
        recover()
    assert not publisher.directory.exists()
    queue.assert_called_once_with(paths)


def test_exit_defers_timing_backlog_without_running_index_writes(tmp_path):
    publisher = _staged_timing_backlog(tmp_path, 42)
    paths = list(publisher.published_paths)
    queue, defer = Mock(), Mock()
    publisher.run(Mock(), threading.Event(), 10, queue, defer)
    queue.assert_called_once_with(paths)
    publisher.correct.assert_not_called()
    defer.assert_called_once()
    assert not publisher.published_paths
    assert publisher.owner.exists() and publisher.journal.exists()


def test_malformed_timing_survives_without_starving_valid_cuts(tmp_path):
    publisher = _staged_timing_backlog(tmp_path, 5)
    try:
        malformed = publisher.inbox / ("timing-" + "0" * 64)
        malformed.touch()
        with pytest.raises(ValueError, match="invalid recording timing marker"):
            publisher.drain_timings()
        assert malformed.exists()
        assert publisher.correct.call_count == 4
        _stage_cut(publisher, 6)
        publisher.publish()
        with pytest.raises(ValueError, match="invalid recording timing marker"):
            publisher.drain_timings()
        assert malformed.exists()
        assert publisher.correct.call_count == 5
    finally:
        publisher.close()


def test_slow_correction_retains_lease_without_holding_up_publisher_exit(tmp_path):
    publisher = _staged_timing_backlog(tmp_path, 4)
    paths = list(publisher.published_paths)
    entered, release = threading.Event(), threading.Event()
    queue, defer = Mock(), Mock()
    corrected = []

    def correct(path, start, duration):
        entered.set()
        assert release.wait(3)
        corrected.append(path)

    def recover():
        return SegmentPublisher.recover(tmp_path, verified=lambda _: True, queue=queue, correct=correct)

    publisher.correct = correct
    with ThreadPoolExecutor(2) as pool:
        draining = pool.submit(publisher.drain_timings)
        try:
            assert entered.wait(1)
            exiting = pool.submit(publisher.run, Mock(), threading.Event(), 10, queue, defer)
            exiting.result(timeout=1)
            queue.assert_called_once_with(paths)
            defer.assert_called_once()
            assert recover()  # the in-flight correction still owns the lease
        finally:
            release.set()
        draining.result(timeout=1)
    assert len(corrected) == 1
    assert recover()  # finish the interrupted batch
    assert not recover()  # final closed cut from the next inbox
    assert sorted(corrected) == sorted(paths[1:])
    assert not publisher.directory.exists()
    queue.assert_called_once_with(paths)
