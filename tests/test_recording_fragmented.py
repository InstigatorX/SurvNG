"""Fragmented recording segments: written by the recorder, read like plain ones."""
from __future__ import annotations

import math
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
        patch("survng.app.recording_process.recorder.packet_reports_supported", return_value=False),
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
    for command in (fragmented, plain):
        assert command[command.index("-copytb") + 1] == "1"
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
    legacy = (
        r"-map 0:v:0 -map 0:a:0? -c copy -copyinkf:v -bsf:v noise=drop=eq(pts\,nopts)+eq(dts\,nopts) "
        "-t 12 -f fifo -fifo_format framecrc -queue_size 600 -drop_pkts_on_overflow 1 -attempt_recovery 1 "
        "-recover_any_error 1 -format_opts flush_packets=1 pipe:24"
    )
    ps = (
        f"101 ffmpeg -f segment {camera}/{template}\n"
        f"102 ffmpeg -f segment {camera}/.survng-other/%09d.mp4\n"
        f"103 ffmpeg -f segment {camera}/{template} extra\n"
        f"104 ffmpeg -f segment {camera.parent}/live/{template}\n"
        f"105 ffmpeg -f segment {camera}/{template} {' '.join(Recorder._report_args(23))}\n"
        f"108 ffmpeg -f segment {camera}/{template} {' '.join(Recorder._report_args(23, 24))}\n"
        f"109 ffmpeg -f segment {camera}/{template} {' '.join(Recorder._report_args(23))} {legacy}\n"
        f"110 ffmpeg -f segment {camera}/{template} {' '.join(Recorder._report_args(23))} {legacy} extra\n"
        f"106 ffmpeg -f segment {camera}/{template} {' '.join(Recorder._report_args(23))} extra\n"
        f"107 ffmpeg -f segment {camera}/{template} -f null pipe:23\n"
    )
    with patch("subprocess.check_output", return_value=ps):
        assert recorder._owned_ffmpeg_recorders({("gate", "main")}) == {("gate", "main"): [101, 105, 108, 109]}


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


def _timed_publisher(root: Path) -> SegmentPublisher:
    """Fixtures for media offsets have a known packet origin at handover."""
    publisher = SegmentPublisher.start(root)
    publisher.report = Mock(uncertain_start=False)
    publisher.report.recording_start.side_effect = lambda *, seen, final: (seen, 0.0)
    publisher.report.recording_cut.return_value = None
    return publisher


def _stage_cut(publisher: SegmentPublisher, cut: int) -> Path:
    path = publisher.directory / f"{cut:09d}.mp4"
    path.write_bytes(b"fixture")
    return path

@pytest.fixture(scope="module", params=[(False, 0.0), (True, 0.8)])
def first_cut_video(request, tmp_path_factory):
    """Real long-GOP video, with audio starting early and ending late."""
    import json

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg unavailable")
    fragmented, delay = request.param
    directory = tmp_path_factory.mktemp("first-cut")
    path = directory / "long.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=20:duration=3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4.5",
        "-vf", f"setpts=PTS+{delay}/TB", "-fps_mode", "passthrough",
        "-c:v", "libx264", "-threads", "1", "-bf", "0", "-g", "60",
        "-c:a", "aac", "-avoid_negative_ts", "disabled",
        *(["-movflags", "+frag_keyframe+delay_moov+default_base_moof"] if fragmented else []),
        str(path),
    ], check=True, timeout=15)
    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "format=start_time,duration:packet=pts_time,duration_time",
        "-of", "json", str(path),
    ], timeout=15))
    packets = probe["packets"]
    start = float(packets[0]["pts_time"])
    end = float(packets[-1]["pts_time"]) + float(packets[-1]["duration_time"])
    assert start == pytest.approx(delay, abs=.03)
    assert float(probe["format"]["start_time"]) == pytest.approx(0, abs=.03)
    assert end - start == pytest.approx(3.0, abs=.001)
    assert float(probe["format"]["duration"]) > end + .5
    return path, start, end


@pytest.mark.parametrize("restart", [False, True])
def test_first_cut_video_range_survives_rediscovery_and_replay(tmp_path, first_cut_video, restart):
    source, lead, end = first_cut_video
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=2)
    root = recorder._camera_dir("gate", "live")
    root.mkdir(parents=True)
    publisher = _timed_publisher(root)
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "live", *args)
    try:
        shutil.copyfile(source, _stage_cut(publisher, 0))
        publisher.publish()
        publisher.journal.write_text(f"000000000.mp4,0,{end}\n")
        _stage_cut(publisher, 1)
        publisher.publish()
        first, second = publisher.published_paths
        original = first.stat()
        origin = recorder.recording_start_epoch(first)
        raw = recorder._recording_rows_for_files("gate", "live", [first, second], writer_closed=True)
        recorder._store_recording_rows("gate", "live", raw)
        if restart:
            publisher.close()
            recorder = Recorder("ffmpeg", tmp_path, segment_seconds=2)
            recorder._recover_recording_segments("gate", "live")
        else:
            publisher.drain_timings()
        recorder._resume_final_index()
        recorder._store_recording_rows("gate", "live", raw)
        recorder = Recorder("ffmpeg", tmp_path, segment_seconds=2)

        rows = recorder.recording_rows_between("gate", origin, origin + end + 2, "live", discover_missing=False)
        assert rows[0]["start_epoch"] - origin == pytest.approx(lead, abs=.001)
        assert rows[0]["end_epoch"] - origin == pytest.approx(end, abs=.001)
        assert rows[0]["duration_seconds"] == pytest.approx(3.0, abs=.001)
        assert rows[0]["path"] == str(first) and os.path.samestat(original, first.stat())
        assert first.read_bytes() == source.read_bytes()
        if lead > .1:
            assert recorder.recording_at("gate", origin + lead / 2, source="live") is None
        tail = origin + end - .1
        assert recorder.recording_at("gate", tail, source="live")["path"] == str(first)
        if not restart:
            groups, gaps = MediaExportManager._continuous_groups(rows, origin, origin + end + 2)
            assert [len(group) for group in groups] == [2] and not gaps
    finally:
        publisher.close()


def test_first_cut_probe_is_durable_and_ignores_a_later_container_measurement(tmp_path, first_cut_video):
    source, lead, end = first_cut_video
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=2)
    root = recorder._camera_dir("gate", "live")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "live", *args)
    try:
        shutil.copyfile(source, _stage_cut(publisher, 0))
        publisher.journal.write_text(f"000000000.mp4,0,{end}\n")
        _stage_cut(publisher, 1)
        publisher.publish()
        first, second = publisher.published_paths
        origin = recorder.recording_start_epoch(first)
        # Even if an early validation captured the audio tail.
        raw = recorder._recording_rows_for_files("gate", "live", [first], writer_closed=True)
        raw[0].update(validated=True, duration_seconds=4.5, end_epoch=origin + 4.5)
        recorder._store_recording_rows("gate", "live", raw)
        with patch.object(recorder, "_store_segment_timing", side_effect=sqlite3.OperationalError("busy")):
            with pytest.raises(sqlite3.OperationalError):
                publisher.drain_timings()
        assert publisher.settled_sequence_limit() == 0
        publisher.drain_timings()
        with patch.object(recorder, "_probe_recording", return_value=(None, "probe failed: temporary timeout")):
            recorder._resume_final_index()
        assert recorder._unsettled_recording_timings(raw)
        # No new segment or new discovery can be needed to retry the probe.
        reopened = Recorder("ffmpeg", tmp_path, segment_seconds=2)
        # A failed metadata read is cached under this exact size and mtime.
        # The final probe must be able to recover without another file write.
        with patch("survng.app.recording_media._read_mp4_box", return_value=b""):
            assert mp4_playback_metadata(first) == ("", None)
        reopened._resume_final_index()
        assert second.is_file()
        row, = reopened.recording_rows("gate", source="live")
        assert row["start_epoch"] - origin == pytest.approx(lead, abs=.001)
        assert row["end_epoch"] - origin == pytest.approx(end, abs=.001)
        reopened.schedule_revalidation(first, "retry")
        with patch.object(reopened, "_recording_file_is_stable", return_value=True):
            reopened._validate_index_batch()
        with reopened._index_connection() as db:
            start, duration, finish = db.execute(
                "SELECT start_epoch,duration_seconds,end_epoch FROM recordings WHERE path=?", (str(first),),
            ).fetchone()
        assert start - origin == pytest.approx(lead, abs=.001)
        assert duration == pytest.approx(3, abs=.001) and finish == start + duration
        row, = reopened.recording_rows("gate", source="live")
        assert row["stream_fingerprint"] and row["playback_duration_seconds"] == pytest.approx(3, abs=.001)
    finally:
        publisher.close()


@pytest.fixture
def cut_probe(tmp_path, request):
    import json

    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=2)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = _timed_publisher(root)
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "main", *args)
    try:
        _stage_cut(publisher, 0)
        first_end = 0 if getattr(request, "param", None) == "zero_end" else 3.8
        publisher.journal.write_text(f"000000000.mp4,0,{first_end}\n")
        with patch("time.time", return_value=1_735_689_600.0), patch("time.monotonic", return_value=50.0):
            publisher.publish()
            _stage_cut(publisher, 1)
            if getattr(request, "param", None) == "delayed_link":
                with patch("os.link", side_effect=OSError("link failed")), pytest.raises(OSError, match="link failed"):
                    publisher.publish()
                assert len(publisher.published_paths) == 1 and publisher.timing_ready.is_set()
            else:
                publisher.publish()
        path = publisher.published_paths[0]
        raw = recorder._recording_rows_for_files("gate", "main", [path], writer_closed=True)
        recorder._store_recording_rows("gate", "main", raw)

        def result(flags="K", lead=.8):
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "format": {"duration": "4.5", "start_time": "0"},
                "packets": [{"pts_time": lead, "flags": flags}],
            }))

        def saved():
            with recorder._index_connection() as db:
                return db.execute("SELECT * FROM recordings WHERE path=?", (str(path),)).fetchone()

        def pending():
            with recorder._index_connection() as db:
                return db.execute(
                    "SELECT 1 FROM recording_index_metadata WHERE key=?", ("final-index:" + str(path),),
                ).fetchone() is not None

        with (
            patch.object(recorder, "_recording_file_is_stable", return_value=True) as stable,
            patch("survng.app.recording_process.index.subprocess.run", return_value=result()) as probe,
            patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("verified", 3.0)) as metadata,
        ):
            yield SimpleNamespace(
                recorder=recorder, publisher=publisher, path=path, origin=publisher.anchor, raw=raw,
                stable=stable, probe=probe, result=result, metadata=metadata, saved=saved, pending=pending,
            )
    finally:
        publisher.close()


@pytest.mark.parametrize("flags,lead", [("KD", .8), ("K", 5.0), ("K", None)])
def test_first_cut_validation_keeps_rejected_video_unplayable(cut_probe, flags, lead):
    q = cut_probe
    q.recorder.queue_recording_validation(q.raw)
    q.publisher.drain_timings()
    q.probe.return_value = q.result(flags, lead)
    for _ in range(3):
        q.recorder._resume_final_index()
    assert not q.pending()
    assert not q.saved()["playable"]
    # A validation queued before the final probe cannot undo its verdict.
    q.recorder._validate_index_batch()
    assert not q.saved()["playable"]
    q.recorder.schedule_revalidation(q.path, "retry")
    q.recorder._validate_index_batch()
    assert not q.saved()["playable"]


def test_first_cut_validation_measures_rediscovered_file_without_final_key(cut_probe):
    q = cut_probe
    assert not q.pending()
    q.recorder.queue_recording_validation(q.raw)
    q.recorder._validate_index_batch()
    stored = q.saved()
    assert stored["start_epoch"] == q.origin + .8
    assert stored["end_epoch"] == q.origin + 3.8
    assert stored["playback_duration_seconds"] == 3 and stored["stream_fingerprint"] == "verified"
    q.metadata.assert_called_once_with(q.path, fresh=True)


@pytest.fixture
def long_cut(tmp_path, request):
    """A late keyframe at cut 321, with the preceding cut ending on time."""
    import json

    nominal = getattr(request, "param", 10)
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=nominal)
    root = recorder._camera_dir("gate", "live")
    root.mkdir(parents=True)
    publisher = _timed_publisher(root)
    publisher.segment_seconds = recorder.segment_seconds
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "live", *args)
    try:
        publisher.sequence = 321
        publisher.journal.write_text("000000320.mp4,3200,3210\n")
        _stage_cut(publisher, 321).write_bytes(b"video" * 500)
        with patch("time.time", return_value=1_735_689_600.0), patch("time.monotonic", return_value=50.0):
            publisher.publish()
        path = publisher.published_paths[-1]
        start = recorder.recording_start_epoch(path)
        os.utime(path, (start + 12, start + 12))
        raw = recorder._recording_rows_for_files("gate", "live", [path])
        recorder._store_recording_rows("gate", "live", raw)

        def saved():
            with recorder._index_connection() as db:
                return dict(db.execute("SELECT * FROM recordings WHERE path=?", (str(path),)).fetchone())

        def pending():
            with recorder._index_connection() as db:
                return db.execute(
                    "SELECT 1 FROM recording_index_metadata WHERE key=?", ("final-index:" + str(path),),
                ).fetchone() is not None

        def close(duration=11.992, shift=0):
            with publisher.journal.open("a") as stream:
                stream.write(f"000000321.mp4,{3210 + shift},{3210 + shift + duration}\n")
            _stage_cut(publisher, 322).write_bytes(b"next" * 500)
            publisher.publish()
            rows = recorder._recording_rows_for_files("gate", "live", list(publisher.published_paths))
            recorder._store_recording_rows("gate", "live", rows)
            publisher.drain_timings()

        def result(fault=None):
            # Synthetic delivery order matching the observed 240-packet,
            # 11.992 s video. The longer audio must never extend the picture.
            packets = [dict(pts=i * 4497, dts=i * 4497, duration=4497,
                            pts_time=str(i * 4497 / 90000), flags="K" if not i else "_")
                       for i in range(240)]
            if fault == "truncated":
                packets.pop()
            elif fault == "corrupt":
                packets[127]["flags"] = "C"
            elif fault == "jump":
                packets[127]["pts"] += 90000
            elif fault == "lead":
                for packet in packets:
                    packet["pts"] += 9000
                packets[0]["pts_time"] = "0.1"
            elif fault == "variable":
                packets[0]["duration"] += 100
                packets[1].update(pts=4597, dts=4597, pts_time=str(4597 / 90000), duration=4397)
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "format": {"duration": "14", "start_time": "0"},
                "streams": [{"time_base": "1/90000"}], "packets": packets,
            }))

        with (
            patch("survng.app.recording_process.index.subprocess.run", return_value=result()) as probe,
            patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("video", 11.992)) as metadata,
        ):
            recorder.resolve_recording_playback_metadata([saved()])
            yield SimpleNamespace(recorder=recorder, publisher=publisher, path=path, start=start,
                                  raw=raw, saved=saved, pending=pending, close=close, result=result,
                                  probe=probe, metadata=metadata)
    finally:
        publisher.close()


@pytest.mark.parametrize("long_cut", [10, 8], indirect=True)
def test_long_cut_measured_tail_survives_rediscovery_and_restart(long_cut, tmp_path):
    q = long_cut
    assert q.saved()["playback_duration_seconds"] == 11.992
    # Even a stale mtime and readable fragments do not prove writer close.
    assert not q.pending() and not q.saved()["validated"]
    assert q.saved()["duration_seconds"] == q.recorder.segment_seconds
    q.probe.assert_not_called()
    q.close()
    restarted = Recorder("ffmpeg", tmp_path, segment_seconds=q.recorder.segment_seconds)
    restarted._resume_final_index(recover=False)
    restarted._store_recording_rows("gate", "live", q.raw)
    row = q.saved()
    assert row["end_epoch"] == q.start + 11.992
    assert row["duration_seconds"] == row["playback_duration_seconds"] == 11.992
    assert row["validated"] and row["playable"] and not q.pending()
    command = q.probe.call_args.args[0]
    assert command[command.index("-read_intervals") + 1] == "%+#4097"
    assert restarted.recording_at("gate", q.start + 11, source="live")["path"] == str(q.path)
    rows = restarted.recording_rows_between("gate", q.start + 11, q.start + 13, "live", discover_missing=False)
    assert len(rows) == 2 and rows[0]["end_epoch"] == rows[1]["start_epoch"]
    _, gaps = MediaExportManager._continuous_groups(rows, q.start + 11, q.start + 13)
    assert not gaps


@pytest.mark.parametrize("fault", ["truncated", "corrupt", "jump", "lead"])
def test_long_cut_incomplete_packet_evidence_cannot_extend_availability(long_cut, fault):
    q = long_cut
    q.close()
    q.probe.return_value = q.result(fault)
    q.recorder._resume_final_index(recover=False)
    assert q.saved()["end_epoch"] == q.start + 10
    assert q.recorder.recording_at("gate", q.start + 11, source="live") is None


def test_long_cut_keeps_real_gap_after_measured_tail(long_cut):
    q = long_cut
    q.close(duration=14)
    q.recorder._resume_final_index(recover=False)
    assert q.saved()["end_epoch"] == q.start + 11.992
    assert q.recorder.recording_at("gate", q.start + 13, source="live") is None


@pytest.mark.parametrize("change", ["suspend", "replace", "index"])
def test_long_cut_rejects_stale_probe_and_keeps_retry(long_cut, change):
    q = long_cut
    q.close()

    def race(*args, **kwargs):
        if change == "suspend":
            q.recorder.schedule_revalidation(q.path, "retry")
        elif change == "index":
            with q.recorder._index_connection() as db:
                db.execute("UPDATE recordings SET size_bytes=size_bytes+1 WHERE path=?", (str(q.path),))
        else:
            replacement = q.path.with_suffix(".new")
            replacement.write_bytes(q.path.read_bytes())
            os.utime(replacement, ns=(q.path.stat().st_atime_ns, q.path.stat().st_mtime_ns))
            replacement.replace(q.path)
        return q.result()

    q.probe.side_effect = race
    q.recorder._resume_final_index(recover=False)
    assert q.pending() and q.saved()["duration_seconds"] == 10
    if change == "suspend":
        assert not q.saved()["playable"] and q.saved()["health_error"] == "retry"
    q.probe.side_effect = None
    q.recorder._resume_final_index(recover=False)
    assert q.saved()["playable"] and q.saved()["end_epoch"] == q.start + 11.992
    assert not q.pending()


def test_long_cut_keeps_corrected_start_with_variable_packet_durations(long_cut):
    q = long_cut
    q.close(shift=1.4323)
    q.probe.return_value = q.result("variable")
    q.recorder._resume_final_index(recover=False)
    shifted = q.start + 1.4323
    assert q.saved()["start_epoch"] == shifted
    assert q.saved()["end_epoch"] == shifted + 11.992
    assert q.recorder.recording_at("gate", q.start + 1, source="live") is None
    q.recorder.schedule_revalidation(q.path, "retry")
    q.recorder._validate_index_batch()
    assert q.saved()["playable"] and q.saved()["end_epoch"] == shifted + 11.992


def test_long_cut_stalled_writer_and_ordinary_cut_do_not_start_packet_jobs(long_cut):
    q = long_cut
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes["gate", "live"] = (process, threading.Event(), q.publisher)
    q.recorder.queue_recording_validation(q.raw)
    assert q.recorder._validate_index_batch() == 0
    q.close(10.035)
    assert not q.pending()
    q.probe.assert_not_called()


def test_long_cut_missing_header_retries_and_keeps_an_unindexed_tail(long_cut):
    q = long_cut
    q.close()
    with q.recorder._index_connection() as db:
        db.execute("DELETE FROM recordings WHERE path=?", (str(q.path),))
    q.metadata.return_value = ("", None)
    q.recorder._resume_final_index(recover=False)
    assert q.pending()
    q.recorder._resume_final_index(recover=False)
    assert not q.pending() and not q.saved()["validated"]
    assert q.saved()["end_epoch"] == q.start + 10


def test_long_cut_validation_stop_preserves_unindexed_fallback_job(long_cut):
    q = long_cut
    q.close()
    with q.recorder._index_connection() as db:
        db.execute("DELETE FROM recordings WHERE path=?", (str(q.path),))
    key = "final-index:" + str(q.path)

    def job():
        with q.recorder._index_connection() as db:
            return db.execute("SELECT rowid FROM recording_index_metadata WHERE key=?", (key,)).fetchone()

    prior = job()
    assert prior is not None

    def stop(*args, **kwargs):
        q.recorder._index_stop.set()
        return q.result("lead")

    q.probe.side_effect = stop
    q.recorder._resume_final_index(recover=False)
    q.probe.assert_called_once()
    with q.recorder._index_connection() as db:
        assert db.execute("SELECT 1 FROM recordings WHERE path=?", (str(q.path),)).fetchone() is None
    assert job() == prior
    q.recorder._index_stop.clear()
    q.probe.side_effect = None
    q.recorder._resume_final_index(recover=False)
    assert not q.pending() and q.saved()["validated"] and q.saved()["playable"]
    assert q.saved()["end_epoch"] == q.start + 11.992


@pytest.mark.parametrize("owner", ["final", "validation"])
@pytest.mark.parametrize("fault", ["lead", "truncated", "missing_header"])
def test_long_cut_suspended_probe_requires_a_recorded_verdict(long_cut, owner, fault):
    q = long_cut
    q.close()
    if owner == "validation":
        q.recorder._resume_final_index(recover=False)
    before = q.saved()
    q.recorder.schedule_revalidation(q.path, "retry")
    if fault == "missing_header":
        q.metadata.return_value = ("", None)
    else:
        q.probe.return_value = q.result(fault)
    for _ in range(3):
        q.recorder._resume_final_index(recover=False)
        q.recorder._validate_index_batch()
    row = q.saved()
    assert row["validated"] and not row["playable"]
    assert row["health_error"] and row["health_error"] != "retry"
    assert not q.pending() and str(q.path) not in q.recorder._validation_pending_set
    for field in ("start_epoch", "duration_seconds", "end_epoch", "playback_duration_seconds"):
        assert row[field] == before[field]
    q.metadata.return_value = ("video", 11.992)
    q.probe.return_value = q.result()
    q.recorder.schedule_revalidation(q.path, "retry with recovered media")
    assert q.recorder._validate_index_batch() == 1
    assert q.saved()["playable"] and q.saved()["end_epoch"] == q.start + 11.992


@pytest.mark.parametrize("phase", ["cached", "during_read", "both", "bridge"])
def test_long_cut_suspended_fragment_lookup_cannot_serve_video(long_cut, phase):
    q = long_cut
    q.close()
    key = ("gate", "live")
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes[key] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(key)
    following = q.publisher.published_paths[-1]

    def measure(path):
        if phase == "during_read":
            q.recorder.schedule_revalidation(path, "retry")
        return 11.2 if phase == "bridge" else 11.992

    def read(offset):
        return q.recorder.open_recording("gate", q.start + offset, "live")

    with (
        patch("time.time", return_value=q.start + 13),
        patch("survng.app.recording_process.index.fragmented_readable_seconds", side_effect=measure),
        patch("survng.app.recording_process.index.fragmented_readable_progress", return_value=(2, None)),
    ):
        if phase == "bridge":
            q.recorder.schedule_revalidation(following, "retry")
            assert read(11.5) is None
            return
        if phase != "during_read":
            assert read(11)["path"] == str(q.path)
            q.recorder.schedule_revalidation(q.path, "retry")
        if phase == "both":
            q.recorder.schedule_revalidation(following, "retry")
        assert read(11) is None
        q.recorder._resume_final_index(recover=False)
        assert read(11)["path"] == str(q.path)
        if phase == "both":
            assert read(12.5) is None


@pytest.mark.parametrize("race", ["changed", "deleted"])
def test_first_cut_final_probe_cannot_overwrite_intervening_index_change(cut_probe, race):
    q = cut_probe
    q.publisher.drain_timings()
    before = q.saved()

    def change(*args, **kwargs):
        with q.recorder._index_connection() as db:
            if race == "deleted":
                db.execute("DELETE FROM recordings WHERE path=?", (str(q.path),))
            else:
                db.execute("UPDATE recordings SET size_bytes=size_bytes+1 WHERE path=?", (str(q.path),))
        return q.result()

    q.probe.side_effect = change
    q.recorder._resume_final_index(recover=False)
    q.probe.assert_called_once()
    if race == "deleted":
        assert q.saved() is None
    else:
        assert q.saved()["size_bytes"] == before["size_bytes"] + 1 and not q.saved()["validated"]
    assert q.pending()


@pytest.mark.parametrize("shift", [0, 1.4323])
def test_long_cut_measured_live_tail_cannot_bridge_real_gap(long_cut, shift):
    q = long_cut
    q.close(duration=13, shift=shift)
    key = ("gate", "live")
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes[key] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(key)
    start = q.start + shift

    def read(offset):
        return q.recorder.open_recording("gate", start + offset, "live")

    with (
        patch("time.time", return_value=start + 13.1),
        patch("survng.app.recording_process.index.fragmented_readable_seconds", return_value=11.992),
        patch("survng.app.recording_process.index.fragmented_readable_progress", return_value=(2, None)),
    ):
        assert read(5)["path"] == str(q.path)
        q.recorder._resume_final_index(recover=False)
        assert q.saved()["end_epoch"] == start + 11.992
        assert read(11)["start_epoch"] == start and read(11)["end_epoch"] == start + 11.992
        assert read(12.4) is None
        assert read(13.05)["path"] == str(q.publisher.published_paths[-1])
        q.recorder.schedule_revalidation(q.path, "retry")
        assert read(5) is None
        assert read(13.05)["path"] == str(q.publisher.published_paths[-1])


@pytest.mark.parametrize("owner", ["final", "historical"])
@pytest.mark.parametrize("fault", ["lead", "truncated", "missing_header"])
def test_long_cut_unsupported_clock_finishes_conservative_repair(long_cut, owner, fault):
    q = long_cut
    q.close(duration=11.992 if owner == "final" else 10.03)
    older = q.path.with_name("20230101-000005.mp4")
    older.write_bytes(b"fixture")
    rows = q.recorder._recording_rows_for_files("gate", "live", [older], writer_closed=True)
    q.recorder._store_recording_rows("gate", "live", rows)
    with q.recorder._index_connection() as db:
        db.execute("UPDATE recordings SET validated=1 WHERE path=?", (str(q.publisher.published_paths[-1]),))
        # A short provisional span must not grow to the nominal duration.
        db.execute("UPDATE recordings SET duration_seconds=8.5,end_epoch=start_epoch+8.5 WHERE path=?", (str(q.path),))
    if fault == "missing_header":
        q.metadata.return_value = ("", None)
    else:
        q.probe.return_value = q.result(fault)
    if owner == "final":
        q.recorder._resume_final_index(recover=False)
        q.recorder._resume_final_index(recover=False)
        assert not q.pending() and q.saved()["validated"]
    with patch.object(q.recorder, "_recording_file_is_stable", return_value=True):
        counts = [q.recorder._validate_index_batch(limit=1, discover_unqueued=True) for _ in range(4)]
    assert sum(counts) == (1 if owner == "final" else 2)
    assert q.saved()["validated"] and q.saved()["playable"]
    assert q.saved()["end_epoch"] == q.start + 8.5 and q.saved()["duration_seconds"] == 8.5
    with q.recorder._index_connection() as db:
        assert db.execute("SELECT validated FROM recordings WHERE path=?", (str(older),)).fetchone()[0]


@pytest.mark.parametrize("race", ["changed", "deleted"])
def test_long_cut_unsupported_clock_rejects_stale_job(long_cut, race):
    q = long_cut
    q.close()

    def change(*args, **kwargs):
        with q.recorder._index_connection() as db:
            if race == "deleted":
                db.execute("DELETE FROM recordings WHERE path=?", (str(q.path),))
            else:
                db.execute("UPDATE recordings SET size_bytes=size_bytes+1 WHERE path=?", (str(q.path),))
        return q.result("lead")

    q.probe.side_effect = change
    q.recorder._resume_final_index(recover=False)
    assert q.pending()
    with q.recorder._index_connection() as db:
        row = db.execute("SELECT size_bytes,validated FROM recordings WHERE path=?", (str(q.path),)).fetchone()
    if race == "deleted":
        assert row is None
    else:
        assert tuple(row) == (q.path.stat().st_size + 1, 0)


@pytest.mark.parametrize("phase", ["listing", "scan"])
def test_long_cut_rolled_out_during_fragment_lookup_is_not_served(long_cut, phase):
    q = long_cut
    q.close()
    key = ("gate", "live")
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes[key] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(key)
    find = q.recorder._find_open_segment
    if phase == "listing":
        q.recorder._resume_final_index(recover=False)

    def rollover():
        with q.publisher.journal.open("a") as journal:
            journal.write("000000322.mp4,3221.992,3231.992\n")
        _stage_cut(q.publisher, 323)
        q.publisher.publish()
        assert q.path not in list(q.publisher.published_paths)[-2:]
        q.recorder.schedule_revalidation(q.path, "retry")

    def listing(*args):
        selected = find(*args)
        if phase == "listing":
            rollover()
        return selected

    def scan(path):
        assert path == q.path
        if phase == "scan":
            rollover()
        return 11.992

    with (
        patch("time.time", return_value=q.start + 13),
        patch.object(q.recorder, "_find_open_segment", side_effect=listing),
        patch("survng.app.recording_process.index.fragmented_readable_seconds", side_effect=scan),
    ):
        row = q.recorder.open_recording("gate", q.start + 5, "live")
    assert not q.saved()["playable"] and row is None


def test_long_cut_header_retry_saturation_does_not_displace_oldest_job(long_cut):
    q = long_cut
    q.close()
    q.metadata.return_value = ("", None)
    q.recorder._resume_final_index(recover=False)
    assert q.pending()
    retries = q.recorder._missing_closed_headers
    # Model a full queue without creating or probing 4095 other files.
    retries.update({q.path.with_name(f"unavailable-{i}.mp4"): (1, i, 1, 1) for i in range(4095)})
    other = q.path.with_name(q.path.name.replace("-000000321.mp4", "-000000320.mp4"))
    other.write_bytes(b"video" * 500)
    q.recorder._index_closed_recording("gate", "live", other)
    assert len(retries) <= 4096
    q.recorder._resume_final_index(recover=False)
    assert not q.pending() and q.saved()["validated"]


@pytest.mark.parametrize("changed", [False, True])
def test_long_cut_unsupported_replay_preserves_only_the_same_file(long_cut, changed):
    q = long_cut
    q.close()
    q.recorder._resume_final_index(recover=False)
    assert q.saved()["duration_seconds"] == 11.992
    if changed:
        q.path.write_bytes(b"other" * 800)
    q.probe.return_value = q.result("lead")
    q.recorder._checkpoint_closed_recordings([("gate", "live", [q.path])])
    q.recorder._resume_final_index(recover=False)
    assert not q.pending() and q.saved()["validated"]
    assert q.saved()["duration_seconds"] == (10 if changed else 11.992)
    assert q.saved()["playback_duration_seconds"] == (None if changed else 11.992)


def test_long_cut_saturated_retry_accepts_recovered_header_under_packet_guard(long_cut):
    q = long_cut
    q.close()
    retries = q.recorder._missing_closed_headers
    retries.update({q.path.with_name(f"unavailable-{i}.mp4"): (1, i, 1, 1) for i in range(4096)})
    q.metadata.side_effect = [("", None), ("video", 11.992)]
    q.recorder._resume_final_index(recover=False)
    assert not q.pending() and q.saved()["end_epoch"] == q.start + 11.992
    q.probe.assert_called_once()
    assert "%+#4097" in q.probe.call_args.args[0]
    assert len(retries) == 4096


@pytest.mark.parametrize("owner", ["final", "historical"])
@pytest.mark.parametrize("order", ["csv_first", "probe_first", "during_commit"])
@pytest.mark.parametrize("evidence", ["missing_header", "unsupported", "measured"])
def test_long_cut_delayed_csv_does_not_add_leading_gap_to_video(long_cut, owner, order, evidence):
    q = long_cut
    with patch.object(q.publisher, "drain_timings"):
        q.close(duration=8.5, shift=1.4323)
    assert q.saved()["duration_seconds"] == pytest.approx(9.9323, abs=.000001)
    if evidence == "missing_header":
        q.metadata.return_value = ("", None)
    elif evidence == "unsupported":
        q.probe.return_value = q.result("lead")
    else:
        # The real video ends ahead of the CSV boundary. It must win.
        q.metadata.return_value = ("video", 8.25)
    if order == "csv_first":
        q.publisher.drain_timings()
    if owner == "final":
        q.recorder._checkpoint_closed_recordings([("gate", "live", [q.path])])
        method = "_store_recording_rows"
    else:
        q.recorder.queue_recording_validation(q.raw)
        method = "_update_generated_validation"
    commit = getattr(q.recorder, method)

    def finish(*args, **kwargs):
        if order == "during_commit" and (owner == "historical" or kwargs.get("final_job") is not None):
            q.publisher.drain_timings()
        return commit(*args, **kwargs)

    with patch.object(q.recorder, method, side_effect=finish):
        for _ in range(3):
            if owner == "final":
                q.recorder._resume_final_index(recover=False)
            else:
                q.recorder._validate_index_batch()
    assert not q.pending() and q.saved()["validated"]
    if order == "probe_first":
        q.publisher.drain_timings()
    q.recorder._store_recording_rows("gate", "live", q.raw)
    row = q.saved()
    assert row["start_epoch"] == q.start + 1.4323
    assert row["duration_seconds"] == (8.25 if evidence == "measured" else 8.5)
    assert row["end_epoch"] == row["start_epoch"] + row["duration_seconds"]
    assert row["end_epoch"] <= q.recorder.recording_start_epoch(q.publisher.published_paths[-1]) + .000001


def _mixed_video_clock():
    # Reconstruct the observed clock bounds and composition-offset histogram.
    # The intervening DTS deltas are synthetic, not a saved camera stream.
    offsets = [0] + [6000] * 66 + [5999] * 42 + [3001] * 31 + [5759] + [3000] * 78
    packets = []
    for i, offset in enumerate(offsets):
        dts = 977749 * i // 218
        pts = dts + offset
        duration = 977749 * (i + 1) // 218 - dts if i < 218 else 3000
        packets.append(dict(pts=pts, pts_time=str(pts / 90000), dts=dts, duration=duration, flags="K" if not i else "_"))
    return {"format": {"duration": "10.944000", "start_time": "0"},
            "streams": [{"time_base": "1/90000"}], "packets": packets}


def test_first_cut_uses_complete_presentation_coverage(cut_probe):
    import json

    q = cut_probe
    clock = _mixed_video_clock()
    assert len(clock["packets"]) == 219
    assert sum(p["duration"] for p in clock["packets"]) == 980749
    q.probe.return_value.stdout = json.dumps(clock)
    q.metadata.return_value = ("verified", 980749 / 90000)
    q.publisher.drain_timings()
    q.recorder._resume_final_index()
    assert not q.pending()
    duration = 983749 / 90000

    def check():
        row = dict(q.saved())
        assert row["validated"] and row["playable"]
        assert row["start_epoch"] == q.origin
        assert row["duration_seconds"] == row["playback_duration_seconds"] == pytest.approx(duration, abs=1e-6)
        assert row["end_epoch"] == q.origin + duration
        assert q.recorder.recording_at("gate", q.origin + 10.92)["path"] == str(q.path)
        q.recorder.resolve_recording_playback_metadata([row])
        assert row["duration_seconds"] == pytest.approx(duration, abs=1e-6)

    check()
    q.recorder.schedule_revalidation(q.path, "retry")
    assert not q.saved()["playable"]
    q.recorder._validate_index_batch()
    check()
    # Failure after the corrected result must not demote it to decode length.
    q.recorder.schedule_revalidation(q.path, "retry")
    q.probe.return_value = q.result(flags="KD", lead=0)
    q.recorder._validate_index_batch()
    row = q.saved()
    assert not row["playable"]
    assert row["duration_seconds"] == row["playback_duration_seconds"] == pytest.approx(duration, abs=1e-6)


@pytest.mark.parametrize("middle_pts,expected", [(1500, .4), (5800, .3)])
def test_first_cut_presentation_maximum_can_precede_last_packet(cut_probe, middle_pts, expected):
    import json

    q = cut_probe
    # Nonzero file origin, 0.2 s audio lead. Decode order is I, P, B.
    # A PTS jump of several seconds inside the audio tail is not coverage.
    q.probe.return_value.stdout = json.dumps({
        "format": {"duration": "5", "start_time": "1"},
        "streams": [{"time_base": "1/1000"}],
        "packets": [
            dict(pts=1200, pts_time="1.2", dts=1100, duration=100, flags="K"),
            dict(pts=middle_pts, dts=1200, duration=100, flags="_"),
            dict(pts=1300, dts=1300, duration=100, flags="_"),
        ],
    })
    q.metadata.return_value = ("verified", .3)
    q.recorder.queue_recording_validation(q.raw)
    q.recorder._validate_index_batch()
    row = q.saved()
    assert row["start_epoch"] == q.origin + .2
    assert row["duration_seconds"] == row["playback_duration_seconds"] == expected
    assert row["end_epoch"] == row["start_epoch"] + expected


@pytest.mark.parametrize("count,missing_ticks,extend", [(4096, 0, True), (4096, 1, False), (4097, 0, False)])
def test_first_cut_packet_end_requires_exact_header_and_complete_scan(cut_probe, count, missing_ticks, extend):
    import json

    q = cut_probe
    scale = 2_000_000
    packets = [dict(pts=i * 2000 + (2000 if i else 0), dts=i * 2000, duration=2000, flags="_")
               for i in range(count)]
    packets[0].update(pts_time="0", flags="K")
    q.probe.return_value.stdout = json.dumps({
        "format": {"duration": "5", "start_time": "0"},
        "streams": [{"time_base": f"1/{scale}"}],
        "packets": packets,
    })
    # A single missing tick here is less than one microsecond. The extra
    # sentinel packet also prevents treating a capped prefix as a full scan.
    header = (count * 2000 + missing_ticks) / scale
    q.metadata.return_value = ("verified", header)
    q.publisher.drain_timings()
    q.recorder._resume_final_index()
    row = q.saved()
    expected = (count + 1) * 2000 / scale if extend else header
    assert row["duration_seconds"] == row["playback_duration_seconds"] == expected


@pytest.mark.parametrize("fault", ["missing", "partial", "reset", "invalid_scale", "outlier", "discard", "negative"])
def test_first_cut_unsupported_clocks_keep_header_duration(cut_probe, fault):
    import json

    q = cut_probe
    clock = _mixed_video_clock()
    packets = clock["packets"]
    if fault == "missing":
        del packets[-1]["duration"]
    elif fault == "partial":
        packets.pop()
    elif fault == "reset":
        packets[1]["dts"] = 0
    elif fault == "invalid_scale":
        clock["streams"][0]["time_base"] = "1/0"
    elif fault == "outlier":
        packets[-1]["pts"] += 90000
    elif fault == "discard":
        packets[-1]["flags"] = "D"
    elif fault == "negative":
        packets[1]["pts"] = -1
    q.probe.return_value.stdout = json.dumps(clock)
    q.metadata.return_value = ("verified", 980749 / 90000)
    q.publisher.drain_timings()
    q.recorder._resume_final_index()
    row = q.saved()
    assert row["validated"] and row["playable"]
    assert row["duration_seconds"] == row["playback_duration_seconds"] == 980749 / 90000


def test_first_cut_packet_probe_is_bounded(cut_probe):
    q = cut_probe
    q.publisher.drain_timings()
    q.recorder._resume_final_index()
    q.probe.assert_called_once()
    args = q.probe.call_args.args[0]
    limit = args[args.index("-read_intervals") + 1]
    assert limit.startswith("%+#") and 219 < int(limit[3:]) <= 8193
    fields = args[args.index("-show_entries") + 1]
    assert "dts" in fields and "time_base" in fields and "duration" in fields.split("packet=")[1].split(":")[0]
    assert q.probe.call_args.kwargs["timeout"] <= 8
    q.recorder._probe_recording(q.publisher.published_paths[1])
    args = q.probe.call_args.args[0]
    assert args[args.index("-read_intervals") + 1] == "%+#1"


@pytest.mark.parametrize("cut_probe", ["delayed_link"], indirect=True)
def test_first_cut_stalled_writer_is_not_a_closed_packet_source(cut_probe):
    from collections import deque

    q = cut_probe
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes["gate", "main"] = (process, threading.Event(), q.publisher)
    q.recorder.queue_recording_validation(q.raw)
    other = q.path.with_name("20250101-000005.mp4")
    other.write_bytes(b"fixture")
    rows = q.recorder._recording_rows_for_files("gate", "main", [other], writer_closed=True)
    q.recorder._store_recording_rows("gate", "main", rows)
    q.recorder.queue_recording_validation(rows)
    # Stable size/mtime alone cannot distinguish a stalled stream. Withhold
    # the close marker until the first validation pass has returned.
    with patch.object(q.publisher, "closed_starts", deque()):
        q.recorder._validate_index_batch(limit=1)
        q.probe.assert_not_called()
        assert not q.saved()["validated"]
        # A pending first cut rotates behind other work even at a limit of one.
        assert q.recorder._validate_index_batch(limit=1) == 1
        assert q.probe.call_args.args[0][-1] == str(other)
    q.recorder._validate_index_batch(limit=1)
    assert q.saved()["validated"] and q.saved()["playable"]


@pytest.mark.parametrize("already_suspended", [False, True])
def test_first_cut_validation_suspension_during_probe_rejects_stale_result(cut_probe, already_suspended):
    q = cut_probe
    process = Mock()
    process.poll.return_value = None
    key = ("gate", "main")
    q.recorder.processes[key] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(key)
    if already_suspended:
        q.recorder.schedule_revalidation(q.path, "retry")
    else:
        q.recorder.queue_recording_validation(q.raw)

    def suspend_during_probe(*args, **kwargs):
        q.recorder.schedule_revalidation(q.path, "retry")
        return q.result()

    q.probe.side_effect = suspend_during_probe
    assert q.recorder._validate_index_batch() == 0
    row = q.saved()
    assert not q.pending() and not row["playable"] and not row["validated"] and row["health_error"] == "retry"
    assert q.recorder._first_cut_results[key] == (q.path, q.origin, 0)
    q.probe.side_effect = None
    q.probe.return_value = q.result(lead=.2)
    assert q.recorder._validate_index_batch() == 1
    assert q.saved()["start_epoch"] == q.origin + .2 and q.saved()["playable"]
    assert q.recorder._first_cut_results[key] == (q.path, q.origin + .2, 3)


def test_first_cut_validation_releases_probe_on_exception(cut_probe):
    q = cut_probe
    q.recorder.queue_recording_validation(q.raw)

    def overlapping_validation(*args, **kwargs):
        q.metadata.side_effect = None
        q.recorder.queue_recording_validation(q.raw)
        assert q.recorder._validate_index_batch(limit=1) == 0
        raise OSError("read interrupted")

    q.metadata.side_effect = overlapping_validation
    with pytest.raises(OSError, match="read interrupted"):
        q.recorder._validate_index_batch(limit=1)
    # The overlapping request stays queued, and can now own its own probe.
    assert q.recorder._validate_index_batch(limit=1) == 1
    assert q.saved()["validated"] and q.saved()["playable"]


@pytest.mark.parametrize("race", ["repeat", "terminal", "replacement", "final", "none"])
def test_first_cut_validation_confirmed_absence_respects_newer_owner(cut_probe, race):
    q = cut_probe
    q.recorder.schedule_revalidation(q.path, "retry")
    observed = []

    def absent(path):
        assert Path(path) == q.path
        if observed:
            if race == "repeat":
                q.recorder.schedule_revalidation(q.path, "retry")
            elif race == "final":
                q.recorder._checkpoint_closed_recordings([("gate", "main", [q.path])])
            elif race in {"terminal", "replacement"}:
                with q.recorder._index_connection() as db:
                    db.execute({
                        "terminal": "UPDATE recordings SET validated=1",
                        "replacement": "UPDATE recordings SET size_bytes=size_bytes+1",
                    }[race])
        observed.append(dict(q.saved()))
        return "confirmed_absent"

    with patch.object(q.recorder, "_file_verdict", side_effect=absent):
        assert q.recorder._validate_index_batch(limit=1) == 0
    assert len(observed) == 2 and not q.probe.called
    if race == "none":
        assert q.saved() is None
    else:
        row = q.saved()
        assert row is not None and dict(row) == observed[1]
    assert bool(q.recorder._validation_pending) == (race not in {"terminal", "none"})


@pytest.mark.parametrize("race", ["changed", "deleted", "final_pending"])
def test_first_cut_validation_does_not_republish_stale_identity(cut_probe, race):
    q = cut_probe
    q.recorder.queue_recording_validation(q.raw)

    def change(*args, **kwargs):
        if race == "final_pending":
            q.publisher.drain_timings()
        else:
            with q.recorder._index_connection() as db:
                if race == "deleted":
                    db.execute("DELETE FROM recordings")
                else:
                    db.execute("UPDATE recordings SET size_bytes=size_bytes+1")
        return "verified", 3.0

    q.metadata.side_effect = change
    q.recorder._validate_index_batch()
    q.metadata.assert_called()
    if race == "deleted":
        assert q.saved() is None
    else:
        assert not q.saved()["validated"]
        assert q.pending() == (race == "final_pending")


@pytest.mark.parametrize("retry", ["confirmed_absent", "present"])
def test_first_cut_validation_disputed_presence_retains_queued_request(cut_probe, retry):
    q = cut_probe
    q.recorder.schedule_revalidation(q.path, "retry")
    before = dict(q.saved())
    with patch.object(q.recorder, "_file_verdict", side_effect=["present", "confirmed_absent"]) as verdict:
        count = q.recorder._validate_index_batch(limit=1)
    assert verdict.call_count == 2 and not q.probe.called
    assert count == 0 and dict(q.saved()) == before
    assert list(q.recorder._validation_pending) == [str(q.path)]
    if retry == "confirmed_absent":
        with patch.object(q.recorder, "_file_verdict", side_effect=[retry, retry]) as verdict:
            assert q.recorder._validate_index_batch(limit=1) == 0
        assert verdict.call_count == 2 and q.saved() is None
    else:
        assert q.recorder._validate_index_batch(limit=1) == 1
        assert q.saved()["validated"] and q.saved()["playable"]
    assert not q.recorder._validation_pending


def test_first_cut_validation_preserves_measurement_during_retry(cut_probe):
    q = cut_probe
    q.probe.return_value = q.result(lead=0.0)
    q.publisher.drain_timings()
    q.recorder._resume_final_index()
    q.recorder.schedule_revalidation(q.path, "retry")
    q.recorder._store_recording_rows("gate", "main", q.raw)
    row = q.saved()
    assert not row["validated"] and not row["playable"]
    assert row["duration_seconds"] == 3 and row["end_epoch"] == q.origin + 3
    assert q.recorder.recording_at("gate", q.origin + 2.5) is None
    # A buffered pre-close discovery must lose even with validated=0.
    early = dict(q.raw[0], size_bytes=q.path.stat().st_size - 1)
    q.recorder._store_recording_rows("gate", "main", [early])
    frozen = q.saved()
    assert frozen["size_bytes"] == q.path.stat().st_size
    assert not frozen["playable"] and frozen["health_error"] == "retry"
    assert frozen["end_epoch"] == q.origin + 3 and frozen["playback_duration_seconds"] == 3
    q.recorder._validate_index_batch()
    q.recorder._store_recording_rows("gate", "main", q.raw)
    retried = q.saved()
    assert retried["validated"] and retried["playable"] and retried["end_epoch"] == q.origin + 3


@pytest.mark.parametrize("lead", [0.0, .8])
@pytest.mark.parametrize("failure", ["header", "packet"])
@pytest.mark.parametrize("owner", ["unacknowledged", "late_marker"])
def test_first_cut_failed_replay_keeps_measured_end(cut_probe, lead, failure, owner):
    q = cut_probe
    q.probe.return_value = q.result(lead=lead)
    if owner == "unacknowledged":
        q.publisher.drain_timings()
        # Interrupt after the measured row commits but before removing the job.
        assert q.recorder._index_closed_recording("gate", "main", q.path)
    else:
        q.recorder.queue_recording_validation(q.raw)
        q.recorder._validate_index_batch()
        q.publisher.drain_timings()
    assert q.pending()
    measured = q.saved()
    assert measured["end_epoch"] == q.origin + lead + 3
    if failure == "header":
        q.metadata.return_value = ("", None)
        q.recorder._resume_final_index()
        assert q.pending()
    else:
        q.probe.return_value = q.result(flags="KD", lead=lead)
    q.recorder._resume_final_index()
    assert not q.pending()
    replayed = q.saved()
    assert not replayed["playable"] and replayed["validated"] and replayed["health_error"]
    for field in ("start_epoch", "duration_seconds", "end_epoch", "playback_duration_seconds"):
        assert replayed[field] == measured[field]
    q.publisher.cleanup()
    result = _timing_budget_pass(q.recorder, q.origin + lead + 2.5 + 7 * 86400, "age")
    assert result["deleted_files"] == 0 and q.path.is_file()


def test_first_cut_validation_does_not_lose_metadata_to_concurrent_resolver(cut_probe):
    q = cut_probe
    q.probe.return_value = q.result(lead=0)
    q.publisher.drain_timings()
    before = dict(q.saved())
    q.metadata.side_effect = lambda path, *, fresh=False: ("verified", 3) if fresh else ("", None)

    def complete(_):
        q.recorder._resume_final_index()
        return True

    q.stable.side_effect = complete
    q.recorder.resolve_recording_playback_metadata([before])
    assert not q.pending()
    stored = q.saved()
    assert stored["stream_fingerprint"] == "verified" and stored["playback_duration_seconds"] == 3


def test_first_cut_validation_refreshes_cached_open_segment(cut_probe):
    q = cut_probe
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes["gate", "main"] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(("gate", "main"))
    with (
        patch("time.time", return_value=q.origin + 4.0),
        patch("survng.app.recording_process.index.fragmented_readable_seconds", return_value=3),
    ):
        q.recorder.open_recording("gate", q.origin + 1)
        q.publisher.drain_timings()
        q.recorder._resume_final_index()
        row = q.recorder.open_recording("gate", q.origin + 3.4)
        assert row["path"] == str(q.path) and not row["open"]
        assert row["start_epoch"] == q.origin + .8 and row["end_epoch"] == q.origin + 3.8
        assert q.recorder.open_recording("gate", q.origin + .4) is None
        _, closed = q.recorder._find_open_segment("gate", "main", q.origin + 4)
        assert closed[1] == q.origin + .8
        q.recorder.schedule_revalidation(q.path, "retry")
        assert q.recorder.open_recording("gate", q.origin + 3.4) is None
        q.recorder._validate_index_batch()
        assert q.recorder.open_recording("gate", q.origin + 3.4)["path"] == str(q.path)


@pytest.mark.parametrize("cut_probe", ["delayed_link"], indirect=True)
@pytest.mark.parametrize("state", ["cached", "suspended", "during_read"])
def test_first_cut_latest_file_uses_final_probe_before_successor_link(cut_probe, state):
    q = cut_probe
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes["gate", "main"] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(("gate", "main"))

    def finalize(*_):
        q.publisher.drain_timings()
        q.recorder._resume_final_index()
        return 3.0, None

    with (
        patch("time.time", return_value=q.origin + 4.0),
        patch("survng.app.recording_process.index.fragmented_readable_progress", return_value=(3, None)) as scan,
    ):
        assert q.recorder.open_recording("gate", q.origin + 1)["open"]
        if state == "during_read":
            scan.side_effect = finalize
        else:
            finalize()
            if state == "suspended":
                q.recorder.schedule_revalidation(q.path, "retry")
        assert q.recorder.open_recording("gate", q.origin + .4) is None
        scan.side_effect = None
        found, closed = q.recorder._find_open_segment("gate", "main", q.origin + 4)
        assert found is None
        if state == "suspended":
            assert q.recorder.open_recording("gate", q.origin + 1) is None
            q.recorder._validate_index_batch()
        else:
            assert closed[:2] == (q.path, q.origin + .8)
        row = q.recorder.open_recording("gate", q.origin + 3.4)
        assert row["path"] == str(q.path) and not row["open"] and row["end_epoch"] == q.origin + 3.8
        assert q.recorder.open_recording("gate", q.origin + 3.8) is None
        q.publisher.publish()
        successor = q.recorder.open_recording("gate", q.origin + 3.9)
        assert successor["path"] == str(q.publisher.published_paths[1]) and successor["open"]


def test_first_cut_predecessor_probe_commits_during_fragment_read(cut_probe):
    q = cut_probe
    process = Mock()
    process.poll.return_value = None
    q.recorder.processes["gate", "main"] = (process, threading.Event(), q.publisher)
    q.recorder._fragmented_keys.add(("gate", "main"))

    def finalize(path):
        assert path == q.path
        q.publisher.drain_timings()
        q.recorder._resume_final_index()
        return 3.0

    with (
        patch("time.time", return_value=q.origin + 4.0),
        patch("survng.app.recording_process.index.fragmented_readable_seconds", side_effect=finalize),
    ):
        row = q.recorder.open_recording("gate", q.origin + 3.4)
    assert row["path"] == str(q.path) and not row["open"] and "covers_from" not in row
    assert row["start_epoch"] == q.origin + .8 and row["end_epoch"] == q.origin + 3.8


@pytest.mark.parametrize("cut_probe", ["zero_end"], indirect=True)
def test_first_cut_zero_csv_end_still_checkpoints_probe(cut_probe):
    q = cut_probe
    with q.publisher.journal.open("a") as journal:
        journal.write("000000001.mp4,0,10\n")
    _stage_cut(q.publisher, 2)
    q.publisher.publish()
    assert q.publisher.sequence == 3 and q.publisher.settled_sequence_limit() == 0
    q.publisher.drain_timings()
    assert q.pending() and q.publisher.settled_sequence_limit() == 1
    q.recorder._resume_final_index()
    assert not q.pending() and q.saved()["end_epoch"] == q.origin + 3.8


def test_first_cut_ack_after_suspension_retries_across_restart(cut_probe, tmp_path):
    q = cut_probe
    q.publisher.drain_timings()
    q.publisher.cleanup()
    finalize = q.recorder._index_closed_recording

    def suspend_after_commit(*args):
        assert finalize(*args) and q.pending()
        q.recorder.schedule_revalidation(q.path, "retry")
        return True

    with patch.object(q.recorder, "_index_closed_recording", side_effect=suspend_after_commit):
        q.recorder._resume_final_index()
    assert q.pending() and not q.saved()["playable"]
    reopened = Recorder("ffmpeg", tmp_path, segment_seconds=2)
    reopened._resume_final_index()
    assert not q.pending() and q.saved()["playable"] and q.saved()["end_epoch"] == q.origin + 3.8


def test_first_cut_ack_after_suspension_during_probe_rejects_stale_result(cut_probe):
    q = cut_probe
    q.publisher.drain_timings()

    def suspend_during_probe(*args, **kwargs):
        q.recorder.schedule_revalidation(q.path, "retry")
        return q.result()

    q.probe.side_effect = suspend_during_probe
    q.recorder._resume_final_index()
    row = q.saved()
    assert q.pending() and not row["playable"] and not row["validated"] and row["health_error"] == "retry"
    q.probe.side_effect = None
    q.recorder._resume_final_index()
    assert not q.pending() and q.saved()["playable"] and q.saved()["end_epoch"] == q.origin + 3.8


def test_first_cut_ack_after_confirmed_absence_retires_suspended_job(cut_probe):
    q = cut_probe
    q.publisher.drain_timings()
    q.recorder.schedule_revalidation(q.path, "retry")
    q.path.unlink()
    q.recorder._resume_final_index()
    assert not q.pending()


def test_first_cut_suspension_between_commit_and_final_ack_keeps_validation(cut_probe):
    q = cut_probe
    q.publisher.drain_timings()
    assert q.recorder._index_closed_recording("gate", "main", q.path)
    q.recorder.schedule_revalidation(q.path, "retry")
    q.recorder._validate_index_batch()
    assert q.pending() and not q.saved()["playable"]
    # The original final worker now acknowledges its earlier successful write.
    with q.recorder._index_connection() as db:
        db.execute("DELETE FROM recording_index_metadata WHERE key=?", ("final-index:" + str(q.path),))
    q.recorder._validate_index_batch()
    row = q.saved()
    assert row["validated"] and row["playable"] and row["end_epoch"] == q.origin + 3.8


@pytest.mark.parametrize("measured", [True, False])
def test_delayed_csv_retains_only_measured_suspended_duration(cut_probe, measured):
    q = cut_probe
    second = q.publisher.published_paths[1]
    rows = q.recorder._recording_rows_for_files("gate", "main", [second], writer_closed=True)
    opened = rows[0]["start_epoch"]
    rows[0].update(duration_seconds=3, end_epoch=opened + 3, validated=measured)
    q.recorder._store_recording_rows("gate", "main", rows)
    if measured:
        with q.recorder._index_connection() as db:
            db.execute("UPDATE recordings SET playback_duration_seconds=3 WHERE path=?", (str(second),))
    q.recorder.schedule_revalidation(second, "retry")
    q.recorder._store_segment_timing("gate", "main", second, opened + 1, 2)
    with q.recorder._index_connection() as db:
        saved = db.execute("SELECT * FROM recordings WHERE path=?", (str(second),)).fetchone()
    assert not saved["playable"] and not saved["validated"]
    assert saved["start_epoch"] == opened + 1 and saved["duration_seconds"] == (3 if measured else 2)
    assert saved["end_epoch"] == opened + (4 if measured else 3)


def test_first_cut_validation_unreadable_header_retries_then_settles(cut_probe):
    q = cut_probe
    q.publisher.drain_timings()
    q.metadata.return_value = ("", None)
    q.recorder._resume_final_index()
    assert q.pending()
    for _ in range(2):
        q.recorder._resume_final_index()
    assert not q.pending() and not q.saved()["playable"]


def test_first_cut_remux_and_concat_keep_all_frames(tmp_path, first_cut_video):
    from survng.app.encoded_fragments import FragmentWindow
    from survng.app.recording_media import recording_concat_input_args
    from survng.app.recording_media_runtime import RecordingMediaRuntime

    source, lead, end = first_cut_video
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    recorder = Recorder(ffmpeg, tmp_path, segment_seconds=2)
    root = recorder._camera_dir("gate", "live")
    root.mkdir(parents=True)
    publisher = _timed_publisher(root)
    try:
        shutil.copyfile(source, _stage_cut(publisher, 0))
        publisher.publish()
        first, = publisher.published_paths
    finally:
        publisher.close()
    start = recorder.recording_start_epoch(first) + lead
    row = dict(path=str(first), name=first.name, start_epoch=start, duration_seconds=3.0,
               end_epoch=start + 3, playback_duration_seconds=3.0)
    manager = SimpleNamespace(storage_dir=tmp_path, database_dir=tmp_path, recorder=recorder, camera=lambda _: True)
    runtime = RecordingMediaRuntime(SimpleNamespace(
        get_config=lambda: SimpleNamespace(ffmpeg_path=ffmpeg),
        get_manager=lambda: manager,
        ffprobe_path=lambda: ffprobe,
        validate_recording_range=lambda *_: None,
    ))
    runtime._maintain_recording_cache = lambda _: None
    runtime._maintain_recording_preview_cache = lambda _: None
    runtime._hardware_acceleration_mode = lambda: "off"
    runtime._recording_day_rows = lambda *args, **kwargs: [row]
    init, media = runtime._recording_day_fmp4_paths("gate", first.name, start, start + 3, "live")
    # The encoded-fragment endpoint and the direct HLS path must use the
    # same media origin. A corrected start also changes the browser URL.
    window = FragmentWindow("gate", "live", start, start + 3)
    fragments = runtime.encoded_fragment_source()
    entry, = fragments.fragments(window)
    assert fragments.materialize(entry).media_path == media
    if lead:
        provisional = dict(row, start_epoch=start - lead)
        with patch.object(runtime, "_recording_day_rows", return_value=[provisional]):
            previous, = fragments.fragments(window)
            assert previous.source_identity != entry.source_identity
            assert fragments.materialize(previous).media_path != media
        # Frame timestamps are file-relative. Compare pixels and reported
        # time to the same final frame addressed from the original MP4.
        expected_path, _ = runtime._recording_step_frame(provisional, start + 2.95)
        actual_path, actual = runtime._recording_step_frame(row, start + 2.95)
        assert actual == pytest.approx(start + 2.95, abs=.001)
        assert actual_path.read_bytes() == expected_path.read_bytes()
    fragments.close()
    output = tmp_path / "playback.mp4"
    output.write_bytes(init.read_bytes() + media.read_bytes())

    def frames(*inputs):
        listing = subprocess.check_output([
            ffmpeg, "-v", "error", *inputs, "-map", "0:v:0", "-fps_mode",
            "passthrough", "-f", "framemd5", "-",
        ], timeout=15)
        return [line.split(b",")[-1].strip() for line in listing.splitlines() if not line.startswith(b"#")]

    expected = frames("-i", str(first))
    assert len(expected) == 60 and frames("-i", str(output)) == expected
    concat = runtime._write_concat_file([row, row])
    try:
        args = recording_concat_input_args([row, row])
        assert frames(*args, "-f", "concat", "-safe", "0", "-i", str(concat), "-t", "6") == expected * 2
    finally:
        concat.unlink()


@pytest.mark.parametrize("jump", [1.4323, 3.5, -0.4])
@pytest.mark.parametrize("recover", [False, True])
def test_closed_cut_uses_its_own_start_and_keeps_its_path(tmp_path, jump, recover):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = _timed_publisher(root)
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
            # The file did not change names. A worker can still be running
            # against the old mapping while the correction is queued.
            assert not recorder.recording_clocks_current("gate", {str(provisional): anchor + 8}, fresh=True)
            recorder._drain_segment_timings()
        # Both delayed discovery and a final probe carry the filename time.
        recorder._store_recording_rows("gate", "main", initial)
        initial[-1].update(validated=True, duration_seconds=9.0, end_epoch=anchor + 17)
        recorder._store_recording_rows("gate", "main", initial)
        restarted = Recorder("ffmpeg", tmp_path)
        rows = sorted(restarted.recording_rows("gate"), key=lambda r: r["start_epoch"])
        assert [r["path"] for r in rows] == [str(previous), str(provisional)]
        assert rows[1]["start_epoch"] - anchor == pytest.approx(8 + jump, abs=1e-6)
        assert not restarted.recording_clocks_current("gate", {str(provisional): anchor + 8}, fresh=False)
        assert restarted.recording_clocks_current("gate", {str(provisional): anchor + 8 + jump}, fresh=False)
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


def test_isolated_late_cuts_across_a_gap_do_not_confirm_a_delay():
    clock = SegmentClock()
    for offset in range(10, 650, 10):
        clock.observe(offset, offset + (9 if offset >= 600 else 0))
    assert clock.held == 0
    clock.observe(1500, 1509)
    assert clock.held == 0


@pytest.mark.parametrize("remaining", [0, 9])
def test_confirmed_delay_is_rechecked_after_an_observation_gap(remaining):
    clock = SegmentClock()
    for offset in range(10, 1500, 10):
        clock.observe(offset, offset + (9 if offset >= 600 else 0))
    assert clock.held == 9
    clock.observe(2400, 2400 + remaining)
    assert clock.held == remaining


def test_drift_that_stops_at_a_delay_is_not_extrapolated():
    clock = SegmentClock()
    for offset in range(10, 21600, 10):
        # Delivery slowed for an hour, then settled at a fixed backlog.
        lag = min(offset, 3600) * 0.0005 + (9 if offset >= 3600 else 0)
        shift = clock.observe(offset, offset + lag)
    assert 0 <= shift <= 2
    assert clock.held == pytest.approx(9, abs=0.5)


def _late_labels(delay, *, hours=3.0, speed=1.0, seconds=10, noise=0.02):
    """Label errors (label minus true time) at each cut, for video delivered ``delay(t)`` s late."""
    import random

    rng = random.Random(3)
    clock = SegmentClock()
    errors = []
    for cut in range(1, int(hours * 3600 / seconds)):
        offset = cut * seconds
        true = offset / speed
        shift = clock.observe(offset, true + delay(true) + rng.uniform(0, noise))
        errors.append((true, offset + shift - true))
    return clock, errors


@pytest.mark.parametrize("noise", [0.02, 0.5])
@pytest.mark.parametrize("late", [3.0, 9.0])
def test_a_sudden_delivery_delay_is_held_and_never_followed(late, noise):
    clock, errors = _late_labels(lambda t: late if t >= 3600 else 0.0, noise=noise)
    # Two hours later the labels are still on the media clock, and the clock says how late delivery is.
    assert max(abs(error) for _, error in errors) < 0.6
    assert clock.held == pytest.approx(late, abs=0.6)


def test_a_delay_that_clears_by_itself_leaves_the_labels_where_they_were():
    clock, errors = _late_labels(lambda t: 9.0 if 3600 <= t < 5400 else 0.0)
    assert max(abs(error) for _, error in errors) < 0.1
    assert clock.held == 0


def test_a_backlog_that_drains_slowly_does_not_pull_the_labels_early():
    # Delivery catches up over ten minutes: that is not a fast camera clock.
    clock, errors = _late_labels(lambda t: max(0.0, 9.0 - max(0.0, t - 5400) / 66) if t >= 3600 else 0.0)
    assert max(abs(error) for _, error in errors) < 0.6
    assert clock.held == 0


@pytest.mark.parametrize("speed", [0.9995, 1.0005])
@pytest.mark.parametrize("start", [600, 3600])
def test_local_drift_is_bounded_during_a_delay_and_recovers_after_catchup(start, speed):
    duration = 7200
    end = start + duration
    clock, errors = _late_labels(lambda t: 9.0 if start <= t < end else 0.0, hours=7, speed=speed)
    # A fast clock looks like a draining queue. Without packets, allow the
    # unmeasured drift during the hold, never the nine seconds of backlog.
    drift = max(0.0, speed - 1) * duration
    assert max(abs(error) for _, error in errors) < max(1.6, drift + 0.1)
    assert clock.held == 0
    assert max(abs(error) for t, error in errors if t >= end + 3 * 3600) < 1.6


@pytest.mark.parametrize("drift", [0.0002, 0.0005])
@pytest.mark.parametrize("drain", [0, 600, 3600, 10800])
def test_early_delay_with_polled_cuts_does_not_freeze_drift_correction(drift, drain):
    # The publisher wakes just before a cut, then polls every half second.
    # A short run of these readings can hide a camera's drift completely.
    clock = SegmentClock()
    now = 0.0
    errors = []
    for offset in range(10, 86400, 10):
        true = offset * (1 + drift)
        late = 9 if 600 <= offset < 7800 else 0
        if 7800 <= offset < 7800 + drain:
            late = 9 * (1 - (offset - 7800) / drain)
        arrival = true + late
        now += min(10, max(0.5, offset + clock.shift - now - 0.25))
        while now < arrival:
            now += 0.5
        errors.append(abs(offset + clock.observe(offset, now) - true))
        if offset == 7200:
            assert clock.held == pytest.approx(9, abs=1)
    assert clock.held == 0
    # While the queue drains its arrival rate hides the drift. Once it
    # empties the labels must converge again.
    assert max(errors[:780]) < 2
    assert max(errors[-360:]) < 2


@pytest.mark.parametrize("late", [3.0, 9.0])
def test_a_delay_is_held_while_a_late_start_is_still_being_corrected(late):
    # FFmpeg probes a stream for seconds before it opens the first file, so
    # labels start late by that much and are walked back over minutes.
    clock = SegmentClock()
    held = []
    for cut in range(1, 720):
        shift = clock.observe(cut * 10, cut * 10 - 5.0 + (late if cut >= 12 else 0.0))
        held.append(clock.held)
    assert min(held[20:]) == pytest.approx(late, abs=0.3)
    assert shift == pytest.approx(-5.0, abs=0.6)


def test_a_long_delay_of_a_slow_camera_is_released_when_it_clears():
    clock, errors = _late_labels(lambda t: 9.0 if 7200 <= t < 25200 else 0.0, hours=10, speed=0.9995, seconds=60)
    assert clock.held == 0
    assert max(abs(error) for t, error in errors if t > 3600) < 2.0


def _day_of_labels(delay, sigma=0.05, drift=12e-6, *, clock=None):
    """Label errors over a day of 10 s cuts, for a camera clock that drifts a second a day."""
    import random

    rng = random.Random(5)
    clock = clock or SegmentClock()
    errors = []
    for cut in range(1, 8640):
        true = cut * 10 * (1 + drift)
        shift = clock.observe(cut * 10, true + delay(true) + abs(rng.gauss(0, sigma)))
        errors.append((true, cut * 10 + shift - true))
    return clock, errors


@pytest.mark.parametrize("sigma", [0.05, 0.3, 0.5])
@pytest.mark.parametrize("held, drained", [(0, 0.5), (0, 3), (5, 1), (5, 0.01), (30, 1)])
def test_a_delay_is_let_go_however_slowly_it_drains(held, drained, sigma):
    begin, end = 4 * 3600, (4 + held) * 3600
    clock, errors = _day_of_labels(
        lambda t: 0.0 if t < begin else 9.0 * min(1.0, max(0.0, 1 - (t - end) / (drained * 3600))), sigma)
    assert max(abs(error) for _, error in errors) < 1.2 + 2 * sigma
    if held < 20:
        assert clock.held == 0
        # This clock leaves up to a second of lag alone, delay or not.
        assert abs(errors[-1][1]) < 1.1 + sigma


@pytest.mark.parametrize("sigma", [0.05, 0.3, 0.5])
@pytest.mark.parametrize("period", [600, 3600, 4 * 3600])
@pytest.mark.parametrize("drift", [0, 12e-6])
def test_a_delay_that_wobbles_is_never_held_as_more_than_it_was(period, sigma, drift):
    clock = SegmentClock()
    held = []

    def delay(t):
        held.append(clock.held)
        return 0.0 if t < 4 * 3600 else 8.0 + 2.0 * math.sin(t * 2 * math.pi / period)

    _, errors = _day_of_labels(delay, sigma, drift, clock=clock)
    assert max(abs(error) for _, error in errors) < 1.1 + 2 * sigma
    assert max(held) < 10.5 + sigma


@pytest.mark.parametrize("late_start", [0.0, 3.0])
@pytest.mark.parametrize("hours, steps", [
    # The delays of the gate's sub-stream on 23 and 25 Dec: steps of one cut that add up and never go.
    (20, [(52064, 1.1), (52409, 2.7), (52632, 3.8)]),
    (22, [(1717, 2.9), (5702, 1.9), (8093, 3.3), (8154, 1.1)]),
])
def test_a_delay_that_arrives_in_steps_is_held_to_the_end(hours, steps, late_start):
    import random

    def labels(delayed):
        rng = random.Random(5)
        clock = SegmentClock()
        shifts = []
        for cut in range(1, hours * 360):
            true = cut * 10 * (1 + 12e-6)
            late = sum(size for at, size in steps if delayed and true >= at)
            shifts.append(clock.observe(cut * 10, true - late_start + late + abs(rng.gauss(0, 0.05))))
        return clock, shifts

    prompt, expected = labels(False)
    clock, shifts = labels(True)
    assert prompt.held == 0
    # A first step of about 1 s can still pass for jitter, and drift is unknown to a clock that is late
    # within its first half hour (a second a day here). The rest of the delay never reaches the labels.
    assert clock.held == pytest.approx(sum(size for _at, size in steps), abs=1.3)
    assert max(abs(a - b) for a, b in zip(shifts, expected)) < 1.3


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("minutes", [10, 28, 40])
def test_a_delay_soon_after_a_start_does_not_follow_jitter_as_drift(minutes, seed):
    import random

    # Half an hour of jittery deliveries can look like seconds of drift a day, or many more. A delay that
    # begins then must neither move the labels by that nor outlast the late deliveries.
    rng = random.Random(seed)
    clock = SegmentClock()
    errors = []
    for cut in range(1, 8640):
        true = cut * 10 * (1 + 12e-6)
        late = 9.0 if minutes * 60 < true < 20 * 3600 else 0.0
        errors.append(cut * 10 + clock.observe(cut * 10, true + late + abs(rng.gauss(0, 0.3))) - true)
        if cut == 6000:
            assert clock.held == pytest.approx(9.0, abs=1.2)
    assert max(abs(error) for error in errors) < 1.3
    assert clock.held == 0


@pytest.mark.parametrize("minutes, seed", [(10, 132), (10, 179), (40, 121), (40, 125)])
def test_the_end_of_a_delay_is_not_taken_for_a_new_one(minutes, seed):
    import random

    # The camera drifted a second during the delay, unmeasured, and half a second of jitter remains.
    rng = random.Random(seed)
    clock = SegmentClock()
    changes = []
    for cut in range(1, 7500):
        true = cut * 10 * (1 + 12e-6)
        late = 9.0 if minutes * 60 < true < 20 * 3600 else 0.0
        clock.observe(cut * 10, true + late + abs(rng.gauss(0, 0.5)))
        if bool(clock.held) != bool(len(changes) % 2):
            changes.append(true)
    assert len(changes) == 2
    assert changes[1] == pytest.approx(20 * 3600, abs=120)


def test_a_small_step_back_down_is_removed_from_the_backlog():
    clock, _ = _late_labels(
        lambda t: 0 if t < 600 or t >= 10800 else 5 if t < 3600 else 3.5, hours=6, speed=0.9995,
    )
    assert clock.held == 0


def test_partial_drain_does_not_count_measured_drift_twice():
    clock, errors = _late_labels(
        lambda t: 0 if t < 3600 else 9 if t < 14400 else 3, hours=10, speed=0.9995,
    )
    assert clock.held == pytest.approx(3, abs=0.5)
    assert max(abs(error) for _, error in errors) < 2


def test_a_second_delay_adds_to_the_first():
    clock, errors = _late_labels(lambda t: 0.0 if t < 3600 else 4.0 if t < 7200 else 9.0)
    assert max(abs(error) for _, error in errors) < 0.2
    assert clock.held == pytest.approx(9.0, abs=0.2)


def test_the_publisher_sees_a_delay_clear_however_late_it_expected_the_cut(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from survng.app.recording_process import segments

    publisher = segments.SegmentPublisher.start(tmp_path)
    now = [1000.0]
    held = []
    reports = []
    publisher.delayed = reports.append

    def arrives(cut):
        return 1000.0 + cut * 10 + (9.0 if 60 <= cut < 120 else 0.0)

    class Wake:
        opened = 0

        def clear(self):
            pass

        def wait(self, delay):
            now[0] += delay
            while arrives(self.opened) <= now[0]:
                cut = self.opened
                if cut:
                    with publisher.journal.open("a") as journal:
                        journal.write(f"{cut - 1:09d}.mp4,{(cut - 1) * 10}.0,{cut * 10}.0\n")
                (publisher.directory / f"{cut:09d}.mp4").touch()
                self.opened += 1
            held.append((now[0] - 1000, publisher.clock.held))

    publisher.wake = Wake()
    stop = SimpleNamespace(is_set=lambda: now[0] >= 1000 + 1800)

    monkeypatch.setattr(segments, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    process = Mock(pid=1)
    process.poll.return_value = None
    publisher.run(process, stop, 10, lambda paths: None, lambda: None)
    assert max(late for at, late in held if at < 600) == 0
    assert min(late for at, late in held if 700 < at < 1190) == pytest.approx(9.0, abs=0.6)
    assert max(late for at, late in held if at > 1300) == 0
    # Reported once a cut while it lasts, and once that it is over.
    assert min(reports[:-1]) > 0 and reports[-1] == 0 and 50 <= len(reports) <= 65


@pytest.mark.parametrize("speed", [0.9995, 0.9998, 1.0, 1.0002, 1.0005])
def test_measured_arrival_keeps_names_within_a_few_frames(speed):
    clock, changes, last = SegmentClock(), [], 0.0
    for cut in range(1, 6 * 360):
        offset = cut * 10
        late = offset / speed - offset
        shift = clock.follow(late, offset / speed)
        assert abs(late - shift) <= 0.06
        if shift != last:
            changes.append(offset / speed)
        last = shift
    assert all(later - earlier >= 59 for earlier, later in zip(changes[1:], changes[2:]) if earlier > 60)
    assert speed != 1.0 or not changes


def test_a_stream_that_slips_is_followed_in_small_steps():
    clock, shifts = SegmentClock(), []
    for cut in range(1, 360):
        shifts.append(clock.follow(1.07 if cut >= 60 else 0.0, cut * 10.0))
    assert shifts[58] == 0.0 and max(b - a for a, b in zip(shifts, shifts[1:])) <= 0.0501
    assert shifts[60 + 22 * 6] == pytest.approx(1.07, abs=0.021)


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
        # Pace packets like the camera. A whole remux in one burst has no
        # wall-clock anchor against which to verify this seek.
        patch("survng.app.recording_process.recorder.ffmpeg_input_args",
              return_value=["-readrate", "1", "-readrate_initial_burst", "0", "-i", str(source)]),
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
            # Both cut zero's final probe and cut one's correction must
            # survive each failed attempt.
            assert store.call_count == 6
            for sequence in (0, 1):
                assert sum(c.args[2].stem.endswith(f"-{sequence:09d}") for c in store.call_args_list) == 3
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


@pytest.mark.parametrize("mutate", [False, True])
def test_periodic_discovery_writes_only_changed_rows(tmp_path, mutate):
    from contextlib import contextmanager

    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    # Two hourly folders' worth of discovery, including a partial final file.
    base = 1_735_689_600
    rows = [
        dict(path=str(tmp_path / f"{i}.mp4"), name=f"{i}.mp4", source="main", size_bytes=3000, modified_at=base,
             start_epoch=base + i * 10, duration_seconds=10, end_epoch=base + i * 10 + 10, location_id="primary")
        for i in range(721)
    ]
    recorder._store_recording_rows("gate", "main", rows[:-1])
    connect = recorder._index_connection
    with connect() as db:
        db.execute("UPDATE recordings SET start_epoch=start_epoch+1.4323,duration_seconds=8.5,"
                   "end_epoch=start_epoch+1.4323+8.5 WHERE path=?", (rows[0]["path"],))
        db.execute("UPDATE recordings SET validated=1,duration_seconds=11.992,end_epoch=start_epoch+11.992,"
                   "playback_duration_seconds=11.992 WHERE path=?", (rows[1]["path"],))
        db.execute("UPDATE recordings SET playable=0,health_error='retry',duration_seconds=8.5,"
                   "end_epoch=start_epoch+8.5,playback_duration_seconds=8.5 WHERE path=?", (rows[2]["path"],))
        protected = db.execute("SELECT * FROM recordings ORDER BY start_epoch LIMIT 3").fetchall()
    tail = rows[719]["path"]
    recorder._checkpoint_closed_recordings([("gate", "main", [Path(tail)])])
    if mutate:
        rows[4].update(duration_seconds=7, end_epoch=rows[4]["start_epoch"] + 7)
        rows[500].update(location_id="secondary")
        rows[600].update(size_bytes=4096)
        rows[601].update(modified_at=base + 1)
    else:
        rows.pop()
    changes = steps = 0

    def count():
        nonlocal steps
        steps += 100
        return 0

    @contextmanager
    def measured():
        nonlocal changes
        with connect() as db:
            db.set_progress_handler(count, 100)
            yield db
            changes += db.total_changes

    with (
        patch("time.time", return_value=base + 7200),
        patch.object(recorder, "_recent_hour_recording_files", return_value=[]),
        patch.object(recorder, "_recording_rows_for_files", return_value=rows),
        patch.object(recorder, "_index_connection", side_effect=measured),
        patch.object(recorder, "_log_index_exception") as failure,
    ):
        recorder.refresh_recording_index({"gate": _camera()}, run_maintenance=False)
    failure.assert_not_called()
    assert tail in recorder._fingerprint_pending_set
    with connect() as db:
        assert db.execute("SELECT 1 FROM recording_index_metadata WHERE key=?", ("final-index:" + tail,)).fetchone()
        assert db.execute("SELECT * FROM recordings ORDER BY start_epoch LIMIT 3").fetchall() == protected
        assert db.execute("SELECT count(*) FROM recordings").fetchone()[0] == (721 if mutate else 720)
        for row in rows[3:]:
            saved = db.execute("SELECT * FROM recordings WHERE path=?", (row["path"],)).fetchone()
            assert all(saved[key] == value for key, value in row.items())
    # Count trigger writes too. The new row and changed size each stamp a day.
    assert changes == (7 if mutate else 0)
    assert steps < 100 * len(rows)


@pytest.mark.parametrize("race", ["unchanged", "volume_unknown", "new_index", "new_file"])
def test_periodic_discovery_checks_changed_identity_outside_index_context(long_cut, race):
    from contextlib import contextmanager

    q = long_cut
    connect = q.recorder._index_connection
    with connect() as db:
        db.execute("UPDATE recordings SET validated=1 WHERE path=?", (str(q.path),))
    old_size = q.saved()["size_bytes"]
    q.path.write_bytes(b"final video" * 500)
    new_size = q.path.stat().st_size
    active = 0
    verdicts, stats = [], []
    stat = Path.stat

    @contextmanager
    def tracked():
        nonlocal active
        with connect() as db:
            active += 1
            try:
                yield db
            finally:
                active -= 1

    def verdict(path):
        assert path == q.path
        verdicts.append(active)
        if race == "new_index":
            with connect() as db:
                db.execute("UPDATE recordings SET size_bytes=size_bytes+1 WHERE path=?", (str(path),))
        if race == "new_file":
            path.write_bytes(b"another file")
        return "unavailable" if race == "volume_unknown" else "present"

    def observe(path, *args, **kwargs):
        if path == q.path and verdicts:
            stats.append(active)
        return stat(path, *args, **kwargs)

    with (
        patch.object(q.recorder, "_recent_hour_recording_files", return_value=[q.path]),
        patch.object(q.recorder, "_index_connection", side_effect=tracked),
        patch.object(q.recorder, "_file_verdict", side_effect=verdict),
        patch.object(Path, "stat", observe),
        patch.object(q.recorder, "_log_index_exception") as failure,
    ):
        camera = _camera(record=False, record_sub=True, live_stream_url="rtsp://example.invalid/live")
        q.recorder.refresh_recording_index({"gate": camera}, run_maintenance=False)
    failure.assert_not_called()
    row = q.saved()
    expected_size = new_size if race == "unchanged" else old_size + int(race == "new_index")
    assert row["size_bytes"] == expected_size and row["validated"] == int(race != "unchanged")
    assert verdicts == [0]
    assert stats == ([] if race == "volume_unknown" else [0])


def test_periodic_discovery_respects_late_finalization_and_suspended_estimate(long_cut):
    q = long_cut
    q.close(duration=10.03)
    paths = list(q.publisher.published_paths)
    discovered = q.recorder._recording_rows_for_files("gate", "live", paths)
    discovered[1].update(duration_seconds=7, end_epoch=discovered[1]["start_epoch"] + 7)
    with q.recorder._index_connection() as db:
        db.execute("UPDATE recordings SET duration_seconds=9,end_epoch=start_epoch+9 WHERE path=?", (str(q.path),))
    q.recorder.schedule_revalidation(paths[1], "retry")
    store = q.recorder._store_recording_rows

    def finalize(*args):
        # A concurrent final probe wins between discovery's read and write.
        with q.recorder._index_connection() as db:
            db.execute("UPDATE recordings SET validated=1,duration_seconds=11.992,"
                       "playback_duration_seconds=11.992,end_epoch=start_epoch+11.992 WHERE path=?", (str(q.path),))
        return store(*args)

    with (
        patch.object(q.recorder, "_recent_hour_recording_files", return_value=paths),
        patch.object(q.recorder, "_recording_rows_for_files", return_value=discovered),
        patch.object(q.recorder, "_store_recording_rows", side_effect=finalize),
        patch.object(q.recorder, "_log_index_exception") as failure,
    ):
        camera = _camera(record=False, record_sub=True, live_stream_url="rtsp://example.invalid/live")
        q.recorder.refresh_recording_index({"gate": camera}, run_maintenance=False)
    failure.assert_not_called()
    assert q.saved()["validated"] and q.saved()["duration_seconds"] == 11.992
    with q.recorder._index_connection() as db:
        row = db.execute("SELECT * FROM recordings WHERE path=?", (str(paths[1]),)).fetchone()
    assert not row["playable"] and row["health_error"] == "retry" and row["duration_seconds"] == 7


@pytest.mark.parametrize("race", ["deleted", "provisional", "reused_identity", "new_rowid", "suspend", "renew"])
def test_periodic_discovery_retry_must_still_own_the_indexed_row(long_cut, race):
    q = long_cut
    with q.recorder._index_connection() as db:
        db.execute("UPDATE recordings SET validated=1 WHERE path=?", (str(q.path),))
    if race == "renew":
        q.recorder.schedule_revalidation(q.path, "earlier suspension")
    q.path.write_bytes(b"completed video" * 500)
    stat = Path.stat
    checking = False
    expected = []

    def verdict(path):
        nonlocal checking
        checking = True
        return "present"

    def replace_after_stat(path, *args, **kwargs):
        nonlocal checking
        found = stat(path, *args, **kwargs)
        if checking and path == q.path:
            checking = False
            with q.recorder._index_connection() as db:
                if race == "deleted":
                    path.unlink()
                    db.execute("DELETE FROM recordings")
                elif race == "new_rowid":
                    db.execute("UPDATE recordings SET rowid=rowid+1")
                elif race in {"suspend", "renew"}:
                    q.recorder.schedule_revalidation(path, "late suspension")
                elif race == "provisional":
                    path.write_bytes(b"new")
                    db.execute("UPDATE recordings SET validated=0,size_bytes=3,modified_at=?",
                               (stat(path).st_mtime,))
                else:
                    # A replacement can reuse the old rowid and stat tuple.
                    db.execute("UPDATE recordings SET validated=0")
                expected.append(db.execute("SELECT rowid,* FROM recordings").fetchone())
        return found

    with (
        patch.object(q.recorder, "_recent_hour_recording_files", return_value=[q.path]),
        patch.object(q.recorder, "_file_verdict", side_effect=verdict),
        patch.object(Path, "stat", replace_after_stat),
        patch.object(q.recorder, "_log_index_exception") as failure,
    ):
        camera = _camera(record=False, record_sub=True, live_stream_url="rtsp://example.invalid/live")
        q.recorder.refresh_recording_index({"gate": camera}, run_maintenance=False)
    failure.assert_not_called()
    with q.recorder._index_connection() as db:
        assert expected == [db.execute("SELECT rowid,* FROM recordings").fetchone()]


@pytest.mark.parametrize("state", ["pending", "identical_retry", "restart", "confirmed_error"])
def test_periodic_discovery_replacement_preserves_pending_validation(long_cut, state, tmp_path):
    q = long_cut
    q.close()
    q.recorder._resume_final_index(recover=False)
    assert q.saved()["validated"] and q.saved()["playback_duration_seconds"] == 11.992
    q.recorder.schedule_revalidation(q.path, "late suspension")
    if state == "confirmed_error":
        q.probe.return_value = q.result("lead")
        assert q.recorder._validate_index_batch() == 1
        assert q.saved()["validated"] and not q.saved()["playable"]
        q.probe.return_value = q.result()
    q.path.write_bytes(b"replacement" * 500)
    if state == "restart":
        q.recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
        assert str(q.path) not in q.recorder._validation_pending_set
    fresh = q.path.stat()
    stat = Path.stat
    checking = False

    def verdict(path):
        nonlocal checking
        checking = True
        return "present"

    def after_stat(path, *args, **kwargs):
        nonlocal checking
        result = stat(path, *args, **kwargs)
        if checking and path == q.path:
            checking = False
            if state == "identical_retry":
                q.recorder.schedule_revalidation(path, "late suspension")
        return result

    with (
        patch.object(q.recorder, "_recent_hour_recording_files", return_value=[q.path]),
        patch.object(q.recorder, "_file_verdict", side_effect=verdict) as checked,
        patch.object(Path, "stat", after_stat),
        patch.object(q.recorder, "_log_index_exception") as failure,
    ):
        camera = _camera(record=False, record_sub=True, live_stream_url="rtsp://example.invalid/live")
        q.recorder.refresh_recording_index({"gate": camera}, run_maintenance=False)
    failure.assert_not_called()
    checked.assert_called_once_with(q.path)
    assert not checking
    row = q.saved()
    assert (row["size_bytes"], row["modified_at"]) == (fresh.st_size, fresh.st_mtime)
    assert not row["validated"] and row["playback_duration_seconds"] is None
    assert not row["stream_fingerprint"] and not row["fingerprint_checked"]
    if state == "confirmed_error":
        assert row["playable"] and not row["health_error"]
        assert str(q.path) not in q.recorder._validation_pending_set
        return
    assert not row["playable"] and row["health_error"] == "late suspension"
    assert str(q.path) in q.recorder._validation_pending_set
    q.metadata.return_value = ("replacement", 8.75)
    with patch.object(q.recorder, "_recording_file_is_stable", return_value=True):
        assert q.recorder._validate_index_batch() == 1
    row = q.saved()
    assert row["playable"] and row["validated"] and not row["health_error"]
    assert row["stream_fingerprint"] == "replacement" and row["playback_duration_seconds"] == 8.75
    assert str(q.path) not in q.recorder._validation_pending_set


@pytest.mark.parametrize("state", ["pending", "confirmed_error", "final_owner"])
def test_periodic_discovery_recovers_suspension_after_replacement_commit(long_cut, tmp_path, state):
    from contextlib import contextmanager

    q = long_cut
    q.close()
    q.recorder._resume_final_index(recover=False)
    q.recorder.schedule_revalidation(q.path, "late suspension")
    q.path.write_bytes(b"new video" * 500)
    camera = _camera(record=False, record_sub=True, live_stream_url="rtsp://example.invalid/live")
    with patch.object(q.recorder, "_recent_hour_recording_files", return_value=[q.path]):
        q.recorder.refresh_recording_index({"gate": camera}, run_maintenance=False)
    assert q.saved()["size_bytes"] == q.path.stat().st_size and not q.saved()["playable"]
    assert not q.pending()
    if state == "confirmed_error":
        q.probe.return_value = q.result("lead")
        with patch.object(q.recorder, "_recording_file_is_stable", return_value=True):
            assert q.recorder._validate_index_batch() == 1
        assert q.saved()["validated"] and not q.saved()["playable"]
    if state == "final_owner":
        q.recorder._checkpoint_closed_recordings([("gate", "live", [q.path])])
        assert q.pending()
    # A crash now loses the in-memory validation queue. The replacement
    # identity is already current and must not require another index write.
    restarted = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    connect = restarted._index_connection
    changes = []
    before = q.saved()

    @contextmanager
    def measured():
        with connect() as db:
            yield db
            changes.append(db.total_changes)

    with (
        patch.object(restarted, "_recent_hour_recording_files", return_value=[q.path]),
        patch.object(restarted, "_index_connection", side_effect=measured),
        patch.object(restarted, "_log_index_exception") as failure,
    ):
        for _ in range(2):
            restarted.refresh_recording_index({"gate": camera}, run_maintenance=False)
    failure.assert_not_called()
    assert changes and sum(changes) == 0 and q.saved() == before
    if state != "pending":
        assert not restarted._validation_pending
        return
    assert list(restarted._validation_pending) == [str(q.path)]
    q.metadata.return_value = ("replacement", 8.75)
    with patch.object(restarted, "_recording_file_is_stable", return_value=True):
        assert restarted._validate_index_batch() == 1
    assert q.saved()["playable"] and q.saved()["playback_duration_seconds"] == 8.75
    assert not restarted._validation_pending


@pytest.mark.parametrize("blocked", [0, 20])
def test_periodic_discovery_bounds_restart_recovery_and_allows_rotation(long_cut, blocked):
    q = long_cut
    paths = [q.path.with_name(q.path.stem[:-9] + f"{i:09d}.mp4") for i in range(1, 66)]
    rows = [dict(q.raw[0], path=str(path), name=path.name) for path in paths]
    q.recorder._store_recording_rows(
        "gate", "live", [dict(row, playable=False, health_error="retry") for row in rows],
    )
    q.recorder.queue_recording_validation(rows[:blocked])
    camera = _camera(record=False, record_sub=True, live_stream_url="rtsp://example.invalid/live")
    with (
        patch.object(q.recorder, "_recent_hour_recording_files", return_value=paths),
        patch.object(q.recorder, "_recording_rows_for_files", return_value=rows),
        patch.object(q.recorder, "_log_index_exception") as failure,
    ):
        for expected in (blocked + 20, 40, 40):
            q.recorder.refresh_recording_index({"gate": camera}, run_maintenance=False)
            assert len(q.recorder._validation_pending) == len(q.recorder._validation_pending_set) == expected
    failure.assert_not_called()
    q.recorder.schedule_revalidation(q.path, "explicit request")
    assert len(q.recorder._validation_pending) == 41
    first = list(q.recorder._validation_pending)[:20]
    with patch.object(q.recorder, "_file_verdict", return_value="unavailable"):
        assert q.recorder._validate_index_batch(limit=20) == 0
    assert not set(first).intersection(list(q.recorder._validation_pending)[:20])
    assert q.recorder._validation_pending[20] == str(q.path)


@pytest.mark.parametrize("changed", [False, True])
def test_periodic_discovery_does_not_auto_retry_legacy_suspensions(tmp_path, changed):
    recorder = Recorder("ffmpeg", tmp_path)
    path = recorder._camera_dir("gate", "main") / "20250101-100000.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    recorder._store_recording_rows("gate", "main", recorder._recording_rows_for_files("gate", "main", [path]))
    recorder.schedule_revalidation(path, "explicit check required")
    if changed:
        path.write_bytes(b"replacement")
    restarted = Recorder("ffmpeg", tmp_path)
    with (
        patch.object(restarted, "_recent_hour_recording_files", return_value=[path]),
        patch.object(restarted, "_log_index_exception") as failure,
    ):
        restarted.refresh_recording_index({"gate": _camera()}, run_maintenance=False)
    failure.assert_not_called()
    assert not restarted._validation_pending
    with restarted._index_connection() as db:
        row = db.execute("SELECT * FROM recordings WHERE path=?", (str(path),)).fetchone()
    assert not row["playable"] and not row["validated"] and row["health_error"] == "explicit check required"
    assert row["size_bytes"] == path.stat().st_size


@pytest.fixture
def legacy_probe(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    path = recorder._camera_dir("gate", "main") / "20250101-100000.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"legacy video" * 500)
    raw = recorder._recording_rows_for_files("gate", "main", [path])
    recorder._store_recording_rows("gate", "main", raw)

    def saved():
        with recorder._index_connection() as db:
            row = db.execute("SELECT rowid,* FROM recordings WHERE path=?", (str(path),)).fetchone()
        return None if row is None else dict(row)

    with (
        patch.object(recorder, "_recording_file_is_stable", return_value=True),
        patch.object(recorder, "_probe_recording", return_value=(9.5, "")) as probe,
        patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("fresh", 8.75)) as header,
        patch("survng.app.recording_process.index.mp4_stream_fingerprint", return_value="fresh") as fingerprint,
    ):
        yield SimpleNamespace(recorder=recorder, path=path, raw=raw, saved=saved,
                              probe=probe, header=header, fingerprint=fingerprint)


@pytest.mark.parametrize("race", [
    "suspend", "repeat", "terminal", "final", "deleted", "new_rowid", "new_index", "new_file", "growth", "metadata",
    "rewrite",
])
def test_legacy_validation_cannot_publish_a_displaced_probe(legacy_probe, race):
    q = legacy_probe
    q.recorder.schedule_revalidation(q.path, "retry")
    expected = []

    def intervene(path):
        if race in {"suspend", "repeat"}:
            q.recorder.schedule_revalidation(path, "retry" if race == "repeat" else "new suspension")
        elif race == "final":
            q.recorder._checkpoint_closed_recordings([("gate", "main", [path])])
        elif race == "new_file":
            replacement = path.with_suffix(".new")
            replacement.write_bytes(path.read_bytes())
            os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
            replacement.replace(path)
        elif race == "growth":
            with path.open("ab") as stream:
                stream.write(b"more")
        elif race == "rewrite":
            before = path.stat()
            path.write_bytes(b"x" * before.st_size)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            if path.stat().st_ctime_ns == before.st_ctime_ns:
                pytest.skip("filesystem did not expose a changed inode timestamp")
        else:
            with q.recorder._index_connection() as db:
                db.execute({
                    "terminal": "UPDATE recordings SET validated=1,health_error='confirmed invalid'",
                    "deleted": "DELETE FROM recordings",
                    "new_rowid": "UPDATE recordings SET rowid=rowid+1",
                    "new_index": "UPDATE recordings SET size_bytes=size_bytes+1",
                    "metadata": "UPDATE recordings SET fingerprint_checked=1,stream_fingerprint='newer',"
                                "playback_duration_seconds=8.25",
                }[race])
        expected.append(q.saved())
        return 9.5, ""

    q.probe.side_effect = intervene
    count = q.recorder._validate_index_batch(limit=1)
    assert expected == [q.saved()] and count == 0
    pending = str(q.path) in q.recorder._validation_pending_set
    assert pending == (race not in {"terminal", "deleted"})
    if race in {"repeat", "suspend"}:
        q.probe.side_effect = None
        assert q.recorder._validate_index_batch(limit=1) == 1
        assert q.saved()["playable"] and q.saved()["validated"]
        assert not q.recorder._validation_pending


def test_legacy_validation_historical_suspension_during_header_read(legacy_probe):
    q = legacy_probe
    before = q.saved()

    def suspend(path, **kwargs):
        q.recorder.schedule_revalidation(path, "late suspension")
        return "stale", 8.75

    q.header.side_effect = suspend
    count = q.recorder._validate_index_batch(limit=1, discover_unqueued=True)
    q.header.assert_called_once()
    assert q.saved() == dict(before, playable=0, validated=0, health_error="late suspension")
    assert count == 0 and list(q.recorder._validation_pending) == [str(q.path)]


@pytest.mark.parametrize("old", [False, True])
def test_legacy_validation_publishes_fresh_metadata_without_holding_index(legacy_probe, old):
    from contextlib import contextmanager

    q = legacy_probe
    connect = q.recorder._index_connection
    if old:
        with connect() as db:
            db.execute("UPDATE recordings SET fingerprint_checked=1,stream_fingerprint='old',playback_duration_seconds=1")
    q.recorder.schedule_revalidation(q.path, "retry")
    inside = False
    observations = []

    @contextmanager
    def measured():
        nonlocal inside
        with connect() as db:
            inside = True
            try:
                yield db
            finally:
                inside = False

    def media_read(*args, **kwargs):
        observations.append((inside, q.recorder._closed_cut_writes.locked()))
        return ("fresh", 8.75)

    q.header.side_effect = media_read
    q.fingerprint.side_effect = lambda path: media_read(path)[0]
    with patch.object(q.recorder, "_index_connection", side_effect=measured):
        assert q.recorder._validate_index_batch(limit=1) == 1
    row = q.saved()
    assert row["validated"] and row["playable"] and not row["health_error"]
    assert row["duration_seconds"] == 9.5 and row["end_epoch"] == row["start_epoch"] + 9.5
    assert row["stream_fingerprint"] == "fresh" and row["playback_duration_seconds"] == 8.75
    assert observations and all(observation == (False, False) for observation in observations)


@pytest.mark.parametrize("state", ["unknown", "confirmed_absent", "ambiguous", "late_unknown", "temporary"])
def test_legacy_validation_defers_uncertain_storage_and_temporary_probes(legacy_probe, state):
    q = legacy_probe
    q.recorder.schedule_revalidation(q.path, "retry")
    before = q.saved()
    verdicts = {
        "unknown": ["unknown"],
        "confirmed_absent": ["confirmed_absent", "confirmed_absent"],
        "ambiguous": ["confirmed_absent", "unknown"],
        "late_unknown": ["present", "unknown"],
        "temporary": ["present", "present"],
    }[state]
    if state == "temporary":
        q.probe.return_value = None, "probe failed: temporary timeout"
    with patch.object(q.recorder, "_file_verdict", side_effect=verdicts):
        assert q.recorder._validate_index_batch(limit=1) == 0
    if state == "confirmed_absent":
        assert q.saved() is None and not q.recorder._validation_pending
    else:
        assert q.saved() == before and list(q.recorder._validation_pending) == [str(q.path)]


@pytest.mark.parametrize("duration", [None, 9.5])
def test_legacy_validation_commits_terminal_failure_once(legacy_probe, duration):
    q = legacy_probe
    q.recorder.schedule_revalidation(q.path, "retry")
    q.probe.return_value = duration, "invalid media"
    assert q.recorder._validate_index_batch(limit=1) == 1
    assert q.saved()["validated"] and not q.saved()["playable"] and q.saved()["health_error"] == "invalid media"
    assert q.recorder._validate_index_batch(limit=1, discover_unqueued=True) == 0
    q.probe.assert_called_once()


@pytest.mark.parametrize("phase", ["probe", "ack"])
def test_legacy_validation_final_worker_cannot_acknowledge_a_new_suspension(legacy_probe, phase):
    q = legacy_probe
    # Stop a legacy direct writer with no publisher journal. Its tail is
    # checkpointed now for the maintenance worker to probe after restart.
    process = Mock()
    process.poll.return_value = 0
    q.recorder._index_stop.set()
    with patch.object(q.recorder, "_recent_hour_recording_files", return_value=[q.path]):
        q.recorder._queue_final_index(("gate", "main"), (process, threading.Event(), threading.Thread()))
        q.recorder._drain_final_index()
    q.recorder._index_stop.clear()

    def pending():
        with q.recorder._index_connection() as db:
            return db.execute("SELECT rowid FROM recording_index_metadata WHERE key=?",
                              ("final-index:" + str(q.path),)).fetchone()

    assert pending() and not q.probe.called
    close = q.recorder._index_closed_recording

    def close_and_suspend(*args):
        if phase == "probe":
            def suspend(path):
                q.recorder.schedule_revalidation(path, "retry")
                return 9.5, ""
            q.probe.side_effect = suspend
        complete = close(*args)
        if phase == "ack":
            assert complete
            q.recorder.schedule_revalidation(q.path, "retry")
        return complete

    with patch.object(q.recorder, "_index_closed_recording", side_effect=close_and_suspend):
        q.recorder._resume_final_index(recover=False)
    assert pending() and not q.saved()["playable"] and q.saved()["health_error"] == "retry"
    q.probe.side_effect = None
    q.recorder._resume_final_index(recover=False)
    assert not pending() and q.saved()["validated"] and q.saved()["playable"]
    assert q.recorder._validate_index_batch(limit=1) == 0 and q.probe.call_count == 2


def test_legacy_validation_final_worker_preserves_newer_metadata_pair(legacy_probe):
    q = legacy_probe
    q.recorder._checkpoint_closed_recordings([("gate", "main", [q.path])])
    q.header.return_value = "", None

    def update_metadata(path):
        assert q.header.called
        with q.recorder._index_connection() as db:
            db.execute("UPDATE recordings SET fingerprint_checked=1,stream_fingerprint='newer',"
                       "playback_duration_seconds=8.25")
        return 9.5, ""

    q.probe.side_effect = update_metadata
    q.recorder._resume_final_index(recover=False)
    q.probe.assert_called_once()
    q.probe.side_effect = None
    # A deferred retry with another inconclusive header must also keep the pair.
    q.recorder._resume_final_index(recover=False)
    row = q.saved()
    assert row["validated"] and row["playable"] and row["fingerprint_checked"]
    assert (row["stream_fingerprint"], row["playback_duration_seconds"]) == ("newer", 8.25)


@pytest.mark.parametrize("failures", [1, 3])
def test_legacy_validation_rotates_persistent_faults_behind_healthy_work(legacy_probe, failures):
    q = legacy_probe
    extra = [q.path.with_name(f"20250101-1000{i}0.mp4") for i in range(1, failures + 1)]
    for path in extra:
        path.write_bytes(b"next")
    rows = q.recorder._recording_rows_for_files("gate", "main", extra)
    q.recorder._store_recording_rows("gate", "main", rows)
    paths = [q.path, *extra]
    q.recorder.queue_recording_validation([{"path": str(path)} for path in paths])

    def probe(path):
        if path != paths[-1]:
            raise OSError("persistent fault")
        return 9.5, ""

    q.probe.side_effect = probe
    for _ in range(failures):
        with pytest.raises(OSError, match="persistent fault"):
            q.recorder._validate_index_batch(limit=len(paths))
    assert q.recorder._validate_index_batch(limit=1) == 1
    assert [call.args[0] for call in q.probe.call_args_list] == paths
    assert list(q.recorder._validation_pending) == [str(path) for path in paths[:-1]]


def test_legacy_validation_historical_lookup_failure_keeps_requested_work(legacy_probe):
    q = legacy_probe
    second = q.path.with_name("20250101-100010.mp4")
    second.write_bytes(b"next")
    rows = q.recorder._recording_rows_for_files("gate", "main", [second])
    q.recorder._store_recording_rows("gate", "main", rows)
    q.recorder.queue_recording_validation(q.raw + rows)
    with (
        patch.object(q.recorder, "_index_connection", side_effect=OSError("index unavailable")),
        pytest.raises(OSError, match="index unavailable"),
    ):
        q.recorder._validate_index_batch(limit=3, discover_unqueued=True)
    assert list(q.recorder._validation_pending) == [str(q.path), str(second)]
    assert q.recorder._validate_index_batch(limit=2) == 2


@pytest.mark.parametrize("limit", [2, 20])
def test_legacy_validation_exception_rotates_across_batch_boundary(legacy_probe, limit):
    q = legacy_probe
    extra = [q.path.with_name(f"20250101-1000{i:02d}.mp4") for i in range(1, limit + 1)]
    for path in extra:
        path.write_bytes(b"next")
    rows = q.recorder._recording_rows_for_files("gate", "main", extra)
    q.recorder._store_recording_rows("gate", "main", rows)
    paths = [q.path, *extra]
    q.recorder.queue_recording_validation([{"path": str(path)} for path in paths])

    def probe(path):
        if path in (paths[0], paths[-1]):
            raise OSError("persistent fault")
        return 9.5, ""

    q.probe.side_effect = probe
    for _ in range(2):
        with pytest.raises(OSError, match="persistent fault"):
            q.recorder._validate_index_batch(limit=limit)
    assert [call.args[0] for call in q.probe.call_args_list] == paths
    assert list(q.recorder._validation_pending) == [str(paths[0]), str(paths[-1])]


@pytest.mark.parametrize("interrupt", ["stop", "exception"])
def test_legacy_validation_keeps_interrupted_probe_and_batch_tail(legacy_probe, interrupt):
    q = legacy_probe
    second = q.path.with_name("20250101-100010.mp4")
    second.write_bytes(b"next")
    rows = q.recorder._recording_rows_for_files("gate", "main", [second])
    q.recorder._store_recording_rows("gate", "main", rows)
    q.recorder.queue_recording_validation(q.raw + rows)
    before = q.saved()

    def pause(path):
        if interrupt == "exception":
            raise OSError("interrupted")
        q.recorder._index_stop.set()
        return 9.5, ""

    q.probe.side_effect = pause
    if interrupt == "exception":
        with pytest.raises(OSError, match="interrupted"):
            q.recorder._validate_index_batch(limit=2)
    else:
        assert q.recorder._validate_index_batch(limit=2) == 0
    assert q.saved() == before
    expected = [str(q.path), str(second)]
    assert list(q.recorder._validation_pending) == (expected[::-1] if interrupt == "exception" else expected)
    q.recorder._index_stop.clear()
    q.probe.side_effect = None
    assert q.recorder._validate_index_batch(limit=2) == 2
    assert not q.recorder._validation_pending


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
    assert set(attempts) == set(paths)
    assert all(attempts.count(path) == 1 for path in set(paths) - blocked)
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
        assert publisher.correct.call_count == 5
        _stage_cut(publisher, 6)
        publisher.publish()
        with pytest.raises(ValueError, match="invalid recording timing marker"):
            publisher.drain_timings()
        assert malformed.exists()
        assert publisher.correct.call_count == 6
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
    assert sorted(corrected) == sorted(paths)
    assert not publisher.directory.exists()
    queue.assert_called_once_with(paths)


@pytest.mark.parametrize("correction", ["pending", "after_selection", "active"])
@pytest.mark.parametrize("pressure", [False, True])
def test_retention_keeps_a_cut_moved_over_its_cutoff_by_a_deferred_timing(tmp_path, correction, pressure):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    now = 1_800_000_000
    cutoff = now - (300 if pressure else 7 * 86400)
    publisher = SegmentPublisher.start(root)
    publisher.correct = lambda *args: recorder._store_segment_timing("gate", "main", *args)
    # Cut 1 is outside the two final probes. Its provisional end is 1 s
    # expired, but the muxer puts the actual end 1 s inside the safe range.
    for cut in range(4):
        _stage_cut(publisher, cut)
    publisher.journal.write_text(
        "000000000.mp4,0,8\n000000001.mp4,10,20\n000000002.mp4,20,30\n000000003.mp4,30,40\n"
    )
    with patch("time.time", return_value=cutoff - 19):
        publisher.publish()
    path = publisher.published_paths[1]
    initial = recorder._recording_rows_for_files("gate", "main", [path], writer_closed=True)
    assert initial[0]["end_epoch"] == cutoff - 1
    recorder._store_recording_rows("gate", "main", initial)
    if correction == "active":
        keeper = SimpleNamespace(
            stage=publisher.directory, settled_sequence_limit=publisher.settled_sequence_limit,
            drain_timings=publisher.drain_timings,
        )
        recorder.processes["gate", "main"] = (Mock(), threading.Event(), keeper)
    else:
        publisher.close()
        recorder._recover_recording_segments("gate", "main", drain=False)
        with recorder._index_connection() as db:
            assert not db.execute(
                "SELECT 1 FROM recording_index_metadata WHERE key=?", ("final-index:" + str(path),),
            ).fetchone()

    def apply(epoch):
        return recorder.retention._apply_plan(
            {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
            apply=True, now_epoch=epoch, quota_reclaim_bytes=int(pressure),
            planned_reclaim_bytes=1, free_reclaim_by_location={},
        )

    def finish_timings():
        # The first-cut probe and cut 1 correction may take separate
        # maintenance passes when the 250 ms timing budget expires.
        for _ in range(2):
            if correction == "active":
                recorder._drain_segment_timings()
                if not publisher.timing_ready.is_set():
                    return
            else:
                recorder._recover_recording_segments("gate", "main")
                if not publisher.directory.exists():
                    return
        pytest.fail("Both timing markers should settle within two passes")

    select = recorder.retention._candidates

    def selected(*args, **kwargs):
        rows = select(*args, **kwargs)
        assert [row["path"] for row in rows] == [str(path)]
        if correction == "after_selection":
            finish_timings()
        return rows

    try:
        with patch.object(recorder.retention, "_candidates", side_effect=selected):
            result = apply(now)
        assert result["deleted_files"] == 0 and path.exists()
        if correction != "after_selection":
            finish_timings()
        (saved,) = recorder.recording_rows("gate")
        assert saved["end_epoch"] == cutoff + 1
        assert apply(now)["deleted_files"] == 0
        # Age and pressure both remain effective once it truly expires.
        assert apply(now + 2)["deleted_files"] == 1
        assert not path.exists()
    finally:
        publisher.close()


def test_retention_fences_final_probes_and_uncertain_generation_state_per_page(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    for cut in range(4):
        _stage_cut(publisher, cut)
    publisher.journal.write_text("".join(f"{n:09d}.mp4,{n*10},{(n+1)*10}\n" for n in range(4)))
    publisher.publish()
    paths = list(publisher.published_paths)
    selected = recorder._recording_rows_for_files("gate", "main", paths, writer_closed=True)
    recorder._store_recording_rows("gate", "main", selected)
    publisher.close()
    recorder._recover_recording_segments("gate", "main", drain=False)
    assert not publisher.directory.exists()
    all_paths = {str(p) for p in paths}
    with patch.object(recorder, "_file_verdict", return_value="unknown") as verdict:
        assert recorder._unsettled_recording_timings(selected) == dict.fromkeys(all_paths, publisher.generation)
    verdict.assert_called_once_with(publisher.owner)
    with patch.object(recorder, "_index_connection", side_effect=sqlite3.OperationalError("busy")):
        assert recorder._unsettled_recording_timings(selected) == {path: path for path in all_paths}
    assert recorder._unsettled_recording_timings(selected) == {str(p): str(p) for p in paths[-2:]}


def test_live_generation_keeps_its_confirmed_prefix_eligible_during_a_late_correction(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.correct = Mock()
    try:
        for cut in range(2):
            _stage_cut(publisher, cut)
        publisher.journal.write_text("".join(
            f"{n:09d}.mp4,{n*10 + (1 if n == 4 else 0)},{(n+1)*10}\n" for n in range(8)
        ))
        publisher.publish()
        publisher.drain_timings()
        publisher.correct.assert_called_once()
        for cut in range(2, 8):
            _stage_cut(publisher, cut)
        publisher.publish()
        assert publisher.settled_sequence_limit() == 4
        with publisher.timing_lock:
            assert publisher.settled_sequence_limit() == 0
        publisher.correct.side_effect = OSError("busy")
        with pytest.raises(OSError, match="busy"):
            publisher.drain_timings()
        assert publisher.settled_sequence_limit() == 4
        publisher.correct.side_effect = None
        publisher.drain_timings()
        assert publisher.settled_sequence_limit() == 6
    finally:
        publisher.close()


def _timing_budget_pass(recorder, now, budget):
    # Exercise the file cap independently from each one-byte pressure target.
    return recorder.retention._apply_plan(
        {
            "policy": {"cleanup_batch_files": 1 if budget == "age" else 100},
            "per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}],
        },
        apply=True, now_epoch=now, quota_reclaim_bytes=int(budget == "quota"),
        planned_reclaim_bytes=1, free_reclaim_by_location={"default": 1} if budget == "free" else {},
    )


@pytest.mark.parametrize("budget", ["age", "quota", "free"])
@pytest.mark.parametrize("reason", ["final_probe", "changed_range"])
def test_deferred_cut_leaves_its_settled_sibling_eligible_next_pass(tmp_path, budget, reason):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    now = 1_800_000_000
    cutoff = now - (7 * 86400 if budget == "age" else 300)
    publisher = SegmentPublisher.start(root)
    try:
        for cut in (0, 1):
            _stage_cut(publisher, cut)
        publisher.journal.write_text("000000000.mp4,0,10\n000000001.mp4,10,20\n")
        with patch("time.time", return_value=cutoff - 60):
            publisher.publish()
        first, second = publisher.published_paths
        publisher.cleanup()
    finally:
        publisher.close()
    rows = recorder._recording_rows_for_files("gate", "main", [first, second], writer_closed=True)
    recorder._store_recording_rows("gate", "main", rows)
    if reason == "final_probe":
        recorder._queue_closed_recordings("gate", "main", [first])

    select = recorder.retention._candidates

    def race(*args, **kwargs):
        candidates = select(*args, **kwargs)
        assert [row["path"] for row in candidates] == [str(first)]
        if reason == "changed_range":
            # Its timing changed since selection, though it remains expired.
            with recorder._index_connection() as db:
                db.execute(
                    "UPDATE recordings SET end_epoch=end_epoch+1, duration_seconds=duration_seconds+1 WHERE path=?",
                    (str(first),),
                )
        return candidates

    with patch.object(recorder.retention, "_candidates", side_effect=race):
        result = _timing_budget_pass(recorder, now, budget)
    assert result["protected_files"] == 1 and result["deleted_files"] == 0
    assert first.exists() and second.exists()
    assert _timing_budget_pass(recorder, now, budget)["deleted_files"] == 1
    assert first.exists() and not second.exists()

    if reason == "final_probe":
        with (
            patch.object(recorder, "_probe_recording", return_value=(10.0, "")),
            patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 10.0)),
        ):
            recorder._resume_final_index()
    assert _timing_budget_pass(recorder, now, budget)["deleted_files"] == 1
    assert not first.exists()


@pytest.mark.parametrize("budget", ["age", "quota", "free"])
def test_deferred_timing_generations_do_not_consume_the_cleanup_budget(tmp_path, budget):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    now = 1_800_000_000
    cutoff = now - (7 * 86400 if budget == "age" else 300)
    publishers = []
    paths = []
    try:
        for n in range(3):
            publisher = SegmentPublisher.start(root)
            publishers.append(publisher)
            _stage_cut(publisher, 0)
            with patch("time.time", return_value=cutoff - 60 + 10 * n):
                publisher.publish()
            paths.append(publisher.published_paths[-1])
        publishers[-1].cleanup()
        rows = recorder._recording_rows_for_files("gate", "main", paths, writer_closed=True)
        recorder._store_recording_rows("gate", "main", rows)

        for _ in range(2):
            result = _timing_budget_pass(recorder, now, budget)
            assert result["protected_files"] == 1
            assert result["selected_files"] == result["deleted_files"] == 0
        assert _timing_budget_pass(recorder, now, budget)["deleted_files"] == 1
        assert [p.exists() for p in paths] == [True, True, False]
        publishers[0].cleanup()
        assert _timing_budget_pass(recorder, now, budget)["deleted_files"] == 1
        assert [p.exists() for p in paths] == [False, True, False]
    finally:
        for publisher in publishers:
            publisher.close()


def test_legacy_alias_cannot_bypass_unsettled_generated_recording_protection(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    try:
        _stage_cut(publisher, 0)
        publisher.publish()
        target = publisher.published_paths[0]
        alias = target.parent / "20200101-120000+0000.mp4"
        alias.symlink_to(target)
        rows = recorder._recording_rows_for_files("gate", "main", [alias], writer_closed=True)
        recorder._store_recording_rows("gate", "main", rows)
        result = recorder.retention._apply_plan(
            {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
            apply=True, now_epoch=1_800_000_000, quota_reclaim_bytes=0,
            planned_reclaim_bytes=1, free_reclaim_by_location={},
        )
        assert result["protected_files"] == 1 and target.is_file()
    finally:
        publisher.close()
