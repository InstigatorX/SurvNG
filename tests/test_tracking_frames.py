from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
import pytest

from survng.app.config import CameraConfig
from survng.app.tracking_frames import CameraFrameTimeline
from survng.app.video_frames import DecodedVideoFrame, VideoFrameReference


def _service(
    *,
    capture: Mock | None = None,
    recorder: Mock | None = None,
    sample_fps: float = 2.0,
) -> CameraFrameTimeline:
    effective_recorder = recorder if recorder is not None else Mock()
    effective_recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    if recorder is None:
        effective_recorder.recording_rows_between.return_value = []
    return CameraFrameTimeline(
        camera=CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://example.invalid/main",
            live_stream_url="rtsp://example.invalid/sub",
        ),
        capture=capture or Mock(),
        recorder=effective_recorder,
        stop_event=threading.Event(),
        sample_fps=lambda: sample_fps,
    )


def test_latest_main_is_none_when_only_the_live_stream_has_a_frame() -> None:
    capture = Mock()
    capture.request_frame.return_value = None
    service = _service(capture=capture)

    # Tracking reads the main stream only: no live frame stands in for it.
    assert service.latest("main") is None
    assert [call.args[0] for call in capture.request_frame.call_args_list] == ["main"]


def test_buffer_sampling_is_bounded_resized_and_cleared() -> None:
    service = _service(sample_fps=2.0)
    frame = np.zeros((900, 1600, 3), dtype=np.uint8)

    service.remember(frame, 100.0)
    service.remember(frame, 100.1)
    service.remember(frame, 100.5)
    service.resize(3.0)

    assert [sample[0] for sample in service.frames] == [100.0, 100.5]
    assert service.frames[0][1].shape == (360, 640, 3)
    assert service.frames.maxlen == 38
    service.clear()
    assert not service.frames


def test_recorded_and_buffered_frames_merge_in_timestamp_order_without_duplicates() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"segment")
        recorder.recording_rows_between.return_value = [{
            "path": str(path),
            "start_epoch": 100.0,
            "end_epoch": 101.0,
        }]
        service = _service(recorder=recorder)
        service.frames.extend([
            (100.5, np.full((10, 20, 3), 5, dtype=np.uint8)),
            (101.0, np.full((10, 20, 3), 10, dtype=np.uint8)),
        ])
        decoded = [
            (100.0, np.zeros((10, 20, 3), dtype=np.uint8)),
            (100.5, np.zeros((10, 20, 3), dtype=np.uint8)),
        ]

        with patch(
            "survng.app.tracking_frames.sampled_video_frames",
            return_value=iter(decoded),
        ):
            samples = list(service.recorded_frames(100.0, 101.0, 2.0, 640))

    assert [sample[0] for sample in samples] == [100.0, 100.5, 101.0]
    assert int(samples[1][1][0, 0, 0]) == 0
    recorder.recording_rows_between.assert_called_once_with(
        "gate", 100.0, 101.0, source="main"
    )


def test_recorded_catchup_uses_requested_window_as_post_seek_pts_origin() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"segment")
        recorder.recording_rows_between.return_value = [{
            "path": str(path),
            "start_epoch": 100.0,
            "end_epoch": 110.0,
        }]
        service = _service(recorder=recorder)

        with patch(
            "survng.app.tracking_frames.sampled_video_frames",
            return_value=iter([]),
        ) as sampled:
            list(service.recorded_frames(106.0, 107.0, 2.0, 640))

    assert sampled.call_args.kwargs["start_epoch"] == 106.0
    assert sampled.call_args.kwargs["start_offset_seconds"] == 6.0


def test_first_cut_tracking_and_cover_keep_the_requested_epoch(tmp_path: Path) -> None:
    path = tmp_path / f"19700101-000140.000000+0000-{'a' * 32}-000000000.mp4"
    path.touch()
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 101.5, "end_epoch": 105.5},
    ]
    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", return_value=iter([])) as sampled:
        list(service.read_recorded_frames(102.0, 103.0, 2.0, 640))
        list(service.recorded_frames(102.0, 103.0, 2.0, 640))
        service.recorded_frame_at(102.0, 640)
    assert sampled.call_count == 3
    for call in sampled.call_args_list:
        assert call.kwargs["start_epoch"] == 102.0
        assert call.kwargs["start_offset_seconds"] == 2.0


def test_first_cut_delayed_video_round_trips_exact_frame(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg unavailable")
    path = tmp_path / f"19700101-000140.000000+0000-{'a' * 32}-000000000.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=20:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-vf", "setpts=PTS+1/TB", "-fps_mode", "passthrough",
        "-c:v", "libx264", "-threads", "1", "-bf", "0", "-c:a", "aac", str(path),
    ], check=True, capture_output=True, timeout=15)
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 101.0, "end_epoch": 103.0},
    ]
    service = _service(recorder=recorder)
    recorder.ffmpeg_path = ffmpeg
    # This short window would contain only audio without the file-clock shift.
    frames = list(service.read_recorded_frames(101.25, 101.75, 4.0, 160))
    assert frames
    sample = frames[0]
    assert sample.reference.exact
    assert 1.25 <= sample.reference.pts_seconds < 1.75
    assert sample.captured_at == pytest.approx(100 + sample.reference.pts_seconds)
    exact = service.recorded_frame_at(sample.captured_at, 160, sample.reference)
    assert np.array_equal(exact, sample.frame)


def test_stopped_service_does_not_request_new_capture_frames() -> None:
    capture = Mock()
    service = _service(capture=capture)
    service.stop_event.set()

    assert service.latest("main") is None
    capture.request_frame.assert_not_called()


def test_clear_during_resize_does_not_reintroduce_a_stale_frame() -> None:
    service = _service(sample_fps=2.0)
    frame = np.zeros((900, 1600, 3), dtype=np.uint8)
    resizing = threading.Event()
    release = threading.Event()
    original_resize = cv2.resize

    def delayed_resize(*args, **kwargs):
        resizing.set()
        release.wait(timeout=1)
        return original_resize(*args, **kwargs)

    with patch("survng.app.tracking_frames.cv2.resize", side_effect=delayed_resize):
        writer = threading.Thread(target=service.remember, args=(frame, 100.0))
        writer.start()
        assert resizing.wait(timeout=1)
        service.clear()
        release.set()
        writer.join(timeout=1)

    assert not writer.is_alive()
    assert not service.frames


def test_recording_rows_are_sorted_before_cross_segment_deduplication() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        first = Path(tmpdir) / "first.mp4"
        second = Path(tmpdir) / "second.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        recorder.recording_rows_between.return_value = [
            {"path": str(second), "start_epoch": 101.0, "end_epoch": 102.0},
            {"path": str(first), "start_epoch": 100.0, "end_epoch": 101.0},
        ]
        service = _service(recorder=recorder)

        def decoded(path, **_kwargs):
            captured_at = 100.0 if path == first else 101.0
            return iter([(captured_at, np.zeros((4, 4, 3), dtype=np.uint8))])

        with patch(
            "survng.app.tracking_frames.sampled_video_frames",
            side_effect=decoded,
        ):
            samples = list(service.recorded_frames(100.0, 102.0, 1.0, 640))

    assert [captured_at for captured_at, _frame in samples] == [100.0, 101.0]


def test_recorded_catchup_streams_and_stops_before_decoding_later_segments() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    opened: list[str] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        first = Path(tmpdir) / "first.mp4"
        second = Path(tmpdir) / "second.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        recorder.recording_rows_between.return_value = [
            {"path": str(first), "start_epoch": 100.0, "end_epoch": 101.0},
            {"path": str(second), "start_epoch": 101.0, "end_epoch": 102.0},
        ]
        service = _service(recorder=recorder)

        def decoded(path, **_kwargs):
            opened.append(path.name)
            captured_at = 100.0 if path == first else 101.0
            yield captured_at, np.zeros((4, 4, 3), dtype=np.uint8)

        with patch(
            "survng.app.tracking_frames.sampled_video_frames",
            side_effect=decoded,
        ):
            samples = service.recorded_frames(100.0, 102.0, 1.0, 640)
            assert next(samples)[0] == 100.0
            assert opened == ["first.mp4"]
            service.stop_event.set()
            assert list(samples) == []

    assert opened == ["first.mp4"]


def test_recorded_cover_frame_bypasses_buffer_and_decodes_nominated_main_frame() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"segment")
        recorder.recording_rows_between.return_value = [{
            "path": str(path),
            "start_epoch": 100.0,
            "end_epoch": 110.0,
        }]
        service = _service(recorder=recorder)
        service.frames.append((104.0, np.full((10, 20, 3), 3, dtype=np.uint8)))
        full_detail = np.full((1920, 2560, 3), 9, dtype=np.uint8)

        with patch(
            "survng.app.tracking_frames.sampled_video_frames",
            return_value=iter([(104.25, full_detail)]),
        ) as decoder:
            selected = service.recorded_frame_at(104.25, 2560)

    assert selected is full_detail
    recorder.recording_rows_between.assert_called_once_with(
        "gate", 104.2, 104.3, source="main"
    )
    assert decoder.call_args.kwargs["maximum_width"] == 2560
    assert decoder.call_args.kwargs["start_offset_seconds"] == 4.25


def test_recorded_cover_resolution_is_independent_of_live_seed_coordinate_width() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"fixture")
        recorder.recording_rows_between.return_value = [{
            "path": str(path), "start_epoch": 100., "end_epoch": 110.}]
        service = _service(recorder=recorder)
        with patch("survng.app.tracking_frames.mp4_video_dimensions", return_value=(4512, 2512)), patch(
            "survng.app.tracking_frames.sampled_video_frames",
            return_value=iter([(104.25, np.zeros((2, 2, 3), dtype=np.uint8))]),
        ) as decoder:
            service.recorded_frame_at(104.25, 640)
        assert decoder.call_args.kwargs["maximum_width"] == 4512


def test_recorded_cover_frame_uses_exact_reference_before_timestamp_fallback() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"segment")
        recorder.recording_rows_between.return_value = [{
            "path": str(path),
            "start_epoch": 100.0,
            "end_epoch": 110.0,
        }]
        service = _service(recorder=recorder)
        reference = VideoFrameReference(
            source_path=path,
            seek_offset_seconds=4.0,
            pts=3000,
            pts_seconds=0.25,
            time_base_num=1,
            time_base_den=90000,
            captured_at=104.25,
        )
        full_detail = np.full((1920, 2560, 3), 9, dtype=np.uint8)

        with (
            patch(
                "survng.app.tracking_frames.video_frame_at_reference",
                return_value=DecodedVideoFrame(104.25, full_detail, reference),
            ) as exact_decoder,
            patch("survng.app.tracking_frames.sampled_video_frames") as fallback,
        ):
            selected = service.recorded_frame_at(104.25, 2560, reference)

    assert selected is full_detail
    exact_decoder.assert_called_once_with(
        reference,
        ffmpeg_path="/usr/bin/ffmpeg",
        maximum_width=2560,
    )
    fallback.assert_not_called()


def test_recorded_cover_does_not_approximate_when_exact_reference_fails() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"segment")
        recorder.recording_rows_between.return_value = [{
            "path": str(path),
            "start_epoch": 100.0,
            "end_epoch": 110.0,
        }]
        service = _service(recorder=recorder)
        reference = VideoFrameReference(
            source_path=path,
            seek_offset_seconds=4.0,
            pts=3000,
            pts_seconds=0.25,
            time_base_num=1,
            time_base_den=90000,
            captured_at=104.25,
        )

        with (
            patch(
                "survng.app.tracking_frames.video_frame_at_reference",
                return_value=None,
            ),
            patch("survng.app.tracking_frames.sampled_video_frames") as fallback,
        ):
            selected = service.recorded_frame_at(104.25, 2560, reference)

    assert selected is None
    fallback.assert_not_called()

def test_live_history_bridges_open_segment_tail_when_recordings_end() -> None:
    """Finalized segment ends; open next segment is filled from live history."""
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "segment.mp4"
        path.write_bytes(b"segment")
        # Only the finalized segment is indexed; the open tail is absent.
        recorder.recording_rows_between.return_value = [{
            "path": str(path),
            "start_epoch": 100.0,
            "end_epoch": 103.0,
        }]
        service = _service(recorder=recorder, sample_fps=2.0)
        # Live history covers the unfinalized 3.5s tail after recordings end.
        for epoch, value in (
            (103.5, 21),
            (104.0, 22),
            (104.5, 23),
            (105.0, 24),
            (105.5, 25),
            (106.0, 26),
        ):
            service.remember(
                np.full((10, 20, 3), value, dtype=np.uint8),
                epoch,
                source="live",
            )
        decoded = [
            (100.0, np.full((10, 20, 3), 1, dtype=np.uint8)),
            (101.0, np.full((10, 20, 3), 2, dtype=np.uint8)),
            (102.0, np.full((10, 20, 3), 3, dtype=np.uint8)),
            (103.0, np.full((10, 20, 3), 4, dtype=np.uint8)),
        ]
        with patch(
            "survng.app.tracking_frames.sampled_video_frames",
            return_value=iter(decoded),
        ):
            samples = list(service.recorded_frames(100.0, 106.5, 2.0, 640))

    epochs = [sample[0] for sample in samples]
    assert epochs == [100.0, 101.0, 102.0, 103.0, 103.5, 104.0, 104.5, 105.0, 105.5, 106.0]
    # Live-bridged samples keep their retained pixels.
    assert int(samples[-1][1][0, 0, 0]) == 26
    assert int(samples[4][1][0, 0, 0]) == 21


def test_history_capacity_covers_the_open_segment_bridge_window() -> None:
    """The retained deque must not be shorter than the advertised bridge."""
    for sample_fps in (1.0, 2.0, 3.0, 5.0):
        size = CameraFrameTimeline.buffer_size(sample_fps)
        assert (size - 1) / sample_fps >= 12.0


def test_main_clear_preserves_live_bridge_history() -> None:
    service = _service(sample_fps=2.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    service.remember(frame, 100.0, source="main")
    service.remember(frame, 100.5, source="live")
    service.clear("main")
    assert not service.frames
    assert [sample[0] for sample in service.live_frames] == [100.5]


def test_live_capture_restart_is_a_tracking_continuity_boundary() -> None:
    service = _service(sample_fps=2.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    service.remember(frame, 100.0, source="main")
    service.remember(frame, 100.5, source="live")
    service.clear("live", captured_at=101.0)

    batch = service.read_recorded_frames(100.0, 102.0, 2.0, 640)

    assert [sample[0] for sample in batch] == [100.0, 100.5]
    assert batch.covered_through == 100.5
    assert batch.interruption == "capture_generation_changed"


@pytest.mark.parametrize("rows, expected", [
    ([(95.0, 105.0)], [100.0, 100.5, 101.0, 101.5]),
    # The next file starts 0.2 s later, so nothing was recorded at 101.0.
    ([(91.0, 101.0), (101.2, 111.2)], [100.0, 100.5, 101.5]),
])
def test_live_capture_restart_does_not_break_recorded_footage(tmp_path: Path, rows, expected) -> None:
    recorder = Mock()
    clip = tmp_path / "main.mp4"
    clip.write_bytes(b"video")
    recorder.recording_rows_between.side_effect = lambda camera, start, end, **_: [
        {"path": str(clip), "start_epoch": a, "end_epoch": b} for a, b in rows if b > start and a < end
    ]
    service = _service(recorder=recorder, sample_fps=2.0)
    service.clear("live", captured_at=101.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)

    def decode(path, *, start_epoch, duration_seconds, **_options):
        return [(100.0 + i / 2, frame) for i in range(5)
                if start_epoch - 1e-6 <= 100.0 + i / 2 < start_epoch + duration_seconds]

    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decode):
        batch = service.read_recorded_frames(100.0, 102.0, 2.0, 640)

    assert [sample[0] for sample in batch] == expected
    assert batch.interruption is None


@pytest.mark.parametrize("read", ["read_recorded_frames", "recorded_frames"])
@pytest.mark.parametrize("failures,expected,attempts", [
    (1, [100.0, 100.5, 101.0, 101.5], 2),
    (2, [100.0, 100.5, 101.0, 101.5], 3),
    # A file that cannot be read stays a gap and does not hold the queue.
    (9, [100.0, 100.5], 3),
])
def test_failed_recording_read_is_tried_again(
    tmp_path: Path, monkeypatch, read, failures, expected, attempts,
) -> None:
    recorder = Mock()
    clip = tmp_path / "main.mp4"
    clip.write_bytes(b"video")
    recorder.recording_rows_between.return_value = [
        {"path": str(clip), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    service = _service(recorder=recorder, sample_fps=2.0)
    monkeypatch.setattr("survng.app.tracking_frames.TRACKING_READ_RETRY_SECONDS", (0.0, 0.0))
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    calls = []

    def decode(*_args, **_options):
        calls.append(1)
        for i in range(4):
            if i == 2 and len(calls) <= failures:
                raise RuntimeError("storage refused the read")
            yield 100.0 + i / 2, frame

    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decode):
        samples = list(getattr(service, read)(100.0, 102.0, 2.0, 640))

    assert [sample[0] for sample in samples] == expected
    assert len(calls) == attempts


def test_recording_read_that_hung_is_not_tried_again(tmp_path: Path, monkeypatch) -> None:
    recorder = Mock()
    clip = tmp_path / "main.mp4"
    clip.write_bytes(b"video")
    recorder.recording_rows_between.return_value = [
        {"path": str(clip), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    service = _service(recorder=recorder, sample_fps=2.0)
    monkeypatch.setattr("survng.app.tracking_frames.TRACKING_READ_RETRY_SECONDS", (0.0, 0.0))
    monkeypatch.setattr("survng.app.tracking_frames.TRACKING_READ_RETRY_FAILED_WITHIN_SECONDS", 0.05)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    calls = []

    def decode(*_args, **_options):
        calls.append(1)
        yield 100.0, frame
        # A slow reader of these frames is not a slow disk.
        time.sleep(0.1 if len(calls) == 2 else 0.0)
        raise RuntimeError("decoder stalled")

    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decode):
        for _sample in service.recorded_frames(100.0, 102.0, 2.0, 640):
            time.sleep(0.1)
    assert len(calls) == 2


def test_repeated_slow_recording_read_failures_share_one_time_limit(tmp_path: Path, monkeypatch) -> None:
    recorder = Mock()
    clip = tmp_path / "main.mp4"
    clip.write_bytes(b"video")
    recorder.recording_rows_between.return_value = [
        {"path": str(clip), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    service = _service(recorder=recorder)
    monkeypatch.setattr("survng.app.tracking_frames.TRACKING_READ_RETRY_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr("survng.app.tracking_frames.TRACKING_READ_RETRY_FAILED_WITHIN_SECONDS", 0.3)

    def decode(*_args, **_options):
        time.sleep(0.2)
        raise RuntimeError("storage refused the read")

    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decode) as sampled:
        assert not list(service.read_recorded_frames(100.0, 102.0, 2.0, 640))
    assert sampled.call_count == 2


def test_stopping_the_camera_ends_recording_read_retries(tmp_path: Path) -> None:
    recorder = Mock()
    clip = tmp_path / "main.mp4"
    clip.write_bytes(b"video")
    recorder.recording_rows_between.return_value = [
        {"path": str(clip), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    service = _service(recorder=recorder)

    def decode(*_args, **_options):
        service.stop_event.set()
        raise RuntimeError("storage refused the read")

    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decode) as sampled:
        assert not list(service.read_recorded_frames(100.0, 102.0, 2.0, 640))
    assert sampled.call_count == 1


def test_main_capture_restart_does_not_interrupt_continuous_live_bridge() -> None:
    service = _service(sample_fps=2.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    service.remember(frame, 100.0, source="live")
    service.clear("main", captured_at=100.5)
    service.remember(frame, 101.0, source="live")

    batch = service.read_recorded_frames(100.0, 101.0, 2.0, 640)

    assert [sample[0] for sample in batch] == [100.0, 101.0]
    assert batch.interruption is None


def test_recorder_epoch_rollover_is_a_tracking_continuity_boundary() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    recorder.recording_rows_between.return_value = []
    recorder.timestamp_health.return_value = {
        ("gate", "main"): {"last_rollover_at": "1970-01-01T00:01:41+00:00"}
    }
    service = _service(recorder=recorder, sample_fps=2.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    service.remember(frame, 100.0, source="live")
    service.remember(frame, 100.5, source="live")

    batch = service.read_recorded_frames(100.0, 102.0, 2.0, 640)

    assert [sample[0] for sample in batch] == [100.0, 100.5]
    assert batch.interruption == "recorder_epoch_changed"


def test_abutting_segments_stay_in_one_tracking_batch() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    recorder.timestamp_health.return_value = {
        ("gate", "main"): {"last_rollover_at": "1970-01-01T00:16:40+00:00"}
    }
    recorder.recording_rows_between.return_value = [
        {"start_epoch": 990.0, "end_epoch": 1000.0, "path": "/no/such/a.mp4"},
        {"start_epoch": 1000.0, "end_epoch": 1010.0, "path": "/no/such/b.mp4"},
    ]
    service = _service(recorder=recorder, sample_fps=2.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    service.remember(frame, 999.5, source="live")
    service.remember(frame, 1000.5, source="live")

    batch = service.read_recorded_frames(999.0, 1002.0, 2.0, 640)

    assert batch.interruption is None
    assert [sample[0] for sample in batch] == [999.5, 1000.5]
    assert any(call.args[2] == 1002.0 for call in recorder.recording_rows_between.call_args_list)


def test_discontinuous_segment_still_interrupts_tracking() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    recorder.timestamp_health.return_value = {
        ("gate", "main"): {"last_rollover_at": "1970-01-01T00:16:40+00:00"}
    }
    recorder.recording_rows_between.return_value = [
        {"start_epoch": 990.0, "end_epoch": 1000.0, "path": "/no/such/a.mp4"},
        {"start_epoch": 1003.0, "end_epoch": 1013.0, "path": "/no/such/b.mp4"},
    ]
    service = _service(recorder=recorder, sample_fps=2.0)
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    service.remember(frame, 999.5, source="live")
    service.remember(frame, 1000.5, source="live")

    batch = service.read_recorded_frames(999.0, 1005.0, 2.0, 640)

    assert batch.interruption == "recorder_epoch_changed"
    assert [sample[0] for sample in batch] == [999.5]


def test_tracking_batch_uses_maintained_index_without_filesystem_discovery() -> None:
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    recorder.recording_rows_between.return_value = []
    service = _service(recorder=recorder)

    assert list(service.read_recorded_frames(100.0, 102.0, 3.0, 1280)) == []
    recorder.recording_rows_between.assert_called_once_with(
        "gate", 100.0, 102.0, source="main", discover_missing=False,
    )


def _grid_decoder(opened: list[tuple[str, float, float]]):
    """A stand-in decoder that samples a file on the requested window's grid."""

    def decoded(path, *, start_epoch, sample_fps, duration_seconds, **_kwargs):
        opened.append((path.name, start_epoch, duration_seconds))
        interval = 1.0 / sample_fps
        steps = int(round(duration_seconds / interval))
        for step in range(steps):
            captured_at = start_epoch + step * interval
            image = np.full((4, 4, 3), int(captured_at * 2) % 251, dtype=np.uint8)
            yield DecodedVideoFrame(captured_at, image)

    return decoded


def _windowed_reads(service: CameraFrameTimeline, start: float, end: float, window: float) -> list[float]:
    """Read ``[start, end]`` the way a tracking session does, in short windows."""
    interval = 0.5
    seen: list[float] = []
    cursor = start - interval
    while cursor + interval < end:
        read_start = cursor + interval
        batch = service.read_recorded_frames(
            read_start, min(end, read_start + window), 2.0, 640, after_epoch=cursor,
        )
        fresh = [sample[0] for sample in batch if sample[0] > cursor]
        if not fresh:
            break
        seen.extend(fresh)
        cursor = fresh[-1]
    return seen


def test_sequential_tracking_reads_decode_each_recording_once(tmp_path: Path) -> None:
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    rows = [
        {"path": str(first), "start_epoch": 100.0, "end_epoch": 110.0},
        {"path": str(second), "start_epoch": 110.0, "end_epoch": 120.0},
    ]
    recorder = Mock()
    recorder.recording_rows_between.side_effect = lambda _camera, start, end, **_kwargs: [
        row for row in rows if row["start_epoch"] < end and row["end_epoch"] > start
    ]
    opened: list[tuple[str, float, float]] = []
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder(opened)):
        seen = _windowed_reads(_service(recorder=recorder), 100.0, 120.0, 4.0)
        direct_opened: list[tuple[str, float, float]] = []
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder(direct_opened)):
        whole = [sample[0] for sample in _service(recorder=recorder).read_recorded_frames(100.0, 120.0, 2.0, 640)]

    # The same samples as one uninterrupted read, with no gap or repeat.
    assert seen == whole == [100.0 + step * 0.5 for step in range(40)]
    assert [name for name, _start, _duration in opened] == ["first.mp4", "second.mp4"]


def test_tracking_read_ahead_is_bounded_within_a_long_recording(tmp_path: Path) -> None:
    path = tmp_path / "long.mp4"
    path.write_bytes(b"long")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 400.0},
    ]
    opened: list[tuple[str, float, float]] = []
    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder(opened)):
        seen = _windowed_reads(service, 100.0, 130.0, 4.0)

    assert seen == [100.0 + step * 0.5 for step in range(60)]
    assert all(duration <= 12.0 + 1e-6 for _name, _start, duration in opened)
    # Thirty seconds in four-second windows: one decode per twelve seconds.
    assert len(opened) == 3


def test_tracking_read_ahead_is_not_used_for_a_different_request(tmp_path: Path) -> None:
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    opened: list[tuple[str, float, float]] = []
    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder(opened)):
        service.read_recorded_frames(102.0, 104.0, 2.0, 640)
        # A repeat of the same window is served from the earlier decode.
        repeat = service.read_recorded_frames(102.0, 104.0, 2.0, 640)
        assert len(opened) == 1
        assert [sample[0] for sample in repeat] == [102.0, 102.5, 103.0, 103.5]
        # Before the decoded span, another width, another rate: each decodes.
        service.read_recorded_frames(100.0, 101.0, 2.0, 640)
        assert len(opened) == 2
        service.read_recorded_frames(100.5, 101.0, 2.0, 1280)
        assert len(opened) == 3
        service.read_recorded_frames(101.0, 102.0, 1.0, 1280)
        assert len(opened) == 4


def test_failed_tracking_decode_leaves_no_read_ahead(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("survng.app.tracking_frames.TRACKING_READ_RETRY_SECONDS", ())
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]

    def failing(_path, **_kwargs):
        yield DecodedVideoFrame(100.0, np.zeros((4, 4, 3), dtype=np.uint8))
        yield DecodedVideoFrame(105.0, np.zeros((4, 4, 3), dtype=np.uint8))
        raise RuntimeError("decoder exited")

    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=failing) as sampled:
        batch = service.read_recorded_frames(100.0, 104.0, 2.0, 640)
        assert [sample[0] for sample in batch] == [100.0]
        assert service._read_ahead is None
        service.read_recorded_frames(104.5, 108.0, 2.0, 640)
    assert sampled.call_count == 2


def test_idle_or_restarted_capture_releases_tracking_read_ahead(tmp_path: Path) -> None:
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder([])):
        service.read_recorded_frames(100.0, 104.0, 2.0, 640)
        assert service._read_ahead is not None
        # The release needs neither capture frames nor another read.
        assert service._read_ahead_timer is not None
        service._release_idle_read_ahead()
        assert service._read_ahead is not None
        service._read_ahead.used_at -= 31.0
        service._release_idle_read_ahead()
        assert service._read_ahead is None

        service.read_recorded_frames(100.0, 104.0, 2.0, 640)
        assert service._read_ahead is not None
        service.clear("main")
        assert service._read_ahead is None


def test_read_ahead_samples_match_direct_decodes_of_a_real_recording(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg unavailable")
    path = tmp_path / "segment.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=20:duration=10",
        "-c:v", "libx264", "-threads", "1", "-bf", "0", "-g", "200", str(path),
    ], check=True, capture_output=True, timeout=30)
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]

    def windows(service: CameraFrameTimeline, *, reuse: bool) -> list[DecodedVideoFrame]:
        samples: list[DecodedVideoFrame] = []
        cursor = 99.5
        while cursor + 0.5 < 110.0:
            if not reuse:
                service._read_ahead = None
            start = cursor + 0.5
            batch = service.read_recorded_frames(start, min(110.0, start + 4.0), 2.0, 160, after_epoch=cursor)
            fresh = [sample for sample in batch if sample[0] > cursor]
            if not fresh:
                break
            samples.extend(fresh)
            cursor = fresh[-1][0]
        return samples

    service = _service(recorder=recorder)
    recorder.ffmpeg_path = ffmpeg
    with patch(
        "survng.app.tracking_frames.sampled_video_frames",
        wraps=__import__("survng.app.tracking_frames", fromlist=["x"]).sampled_video_frames,
    ) as sampled:
        reused = windows(service, reuse=True)
        reused_launches = sampled.call_count
        direct = windows(service, reuse=False)
        direct_launches = sampled.call_count - reused_launches

    assert reused_launches == 1 < direct_launches
    assert [sample.captured_at for sample in reused] == pytest.approx(
        [sample.captured_at for sample in direct]
    )
    assert len(reused) >= 19
    for kept, fresh in zip(reused, direct):
        assert kept.reference.pts == fresh.reference.pts
        assert np.array_equal(kept.frame, fresh.frame)
    # A reused sample's reference still resolves to the same recorded frame.
    late = reused[-1]
    assert np.array_equal(service.recorded_frame_at(late.captured_at, 160, late.reference), late.frame)


def test_earlier_window_after_read_ahead_moved_on_decodes_again(tmp_path: Path) -> None:
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    opened: list[tuple[str, float, float]] = []
    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder(opened)):
        service.read_recorded_frames(100.0, 104.0, 2.0, 640)
        service.read_recorded_frames(104.0, 108.0, 2.0, 640)
        assert len(opened) == 1
        # The samples before 104 were released; this must not be cut short.
        earlier = service.read_recorded_frames(101.0, 105.0, 2.0, 640)

    assert len(opened) == 2
    assert [sample[0] for sample in earlier] == [101.0 + step * 0.5 for step in range(8)]


def test_changed_recording_under_the_same_path_is_decoded_again(tmp_path: Path) -> None:
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    rows = [{"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0}]
    recorder = Mock()
    recorder.recording_rows_between.side_effect = lambda *_args, **_kwargs: list(rows)
    opened: list[tuple[str, float, float]] = []
    service = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder(opened)):
        service.read_recorded_frames(100.0, 104.0, 2.0, 640)
        # The index corrects the file's start epoch.
        rows[0] = {"path": str(path), "start_epoch": 100.2, "end_epoch": 110.2}
        service.read_recorded_frames(104.0, 108.0, 2.0, 640)
        assert len(opened) == 2
        # The file itself is rewritten.
        path.write_bytes(b"a longer segment")
        service.read_recorded_frames(108.0, 110.0, 2.0, 640)
    assert len(opened) == 3


def test_windows_that_drift_off_the_grid_still_reuse_one_decode(tmp_path: Path) -> None:
    """At 25 fps a half-second step is not a whole number of source frames."""
    path = tmp_path / "long.mp4"
    path.write_bytes(b"long")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 400.0},
    ]
    opened: list[float] = []

    def decoded(_path, *, start_epoch, sample_fps, duration_seconds, **_kwargs):
        opened.append(start_epoch)
        interval = 1.0 / sample_fps
        for step in range(int(round(duration_seconds / interval))):
            # Each sample lands on the next 40 ms source frame.
            nominal = start_epoch + step * interval
            captured_at = 100.0 + np.ceil(round((nominal - 100.0) / 0.04, 6)) * 0.04
            if captured_at < start_epoch + duration_seconds:
                yield DecodedVideoFrame(float(captured_at), np.zeros((4, 4, 3), dtype=np.uint8))

    service = _service(recorder=recorder)
    seen: list[float] = []
    cursor = 99.5
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decoded):
        while cursor < 135.0:
            start = cursor + 0.5
            batch = service.read_recorded_frames(start, start + 4.0, 2.0, 640, after_epoch=cursor)
            # A session keeps at most eight samples of a batch.
            fresh = [sample[0] for sample in batch if sample[0] > cursor][:8]
            assert fresh
            seen.extend(fresh)
            cursor = fresh[-1]

    gaps = np.diff(seen)
    assert gaps.min() > 0.25 and gaps.max() < 0.75 + 1e-6
    # One decode per twelve seconds of recording, not one per window.
    assert len(opened) <= 4


def test_tracking_reads_recordings_with_the_configured_decode_per_codec(tmp_path: Path) -> None:
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    service = _service(recorder=recorder)
    modes = {"h264": "software", "hevc": "software"}
    service.recorded_decode = lambda: dict(modes)
    calls: list[dict] = []

    def decoded(_path, **kwargs):
        calls.append(kwargs)
        yield DecodedVideoFrame(kwargs["start_epoch"], np.zeros((4, 4, 3), dtype=np.uint8))

    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=decoded):
        service.read_recorded_frames(100.0, 101.0, 2.0, 640)
        # Software everywhere decodes exactly as before: no codec probe options.
        assert "codec_decode" not in calls[-1]
        modes["hevc"] = "gpu_decode"
        service.read_recorded_frames(100.0, 101.0, 2.0, 640)
    # A changed choice is not served from the earlier decode.
    assert len(calls) == 2
    assert calls[-1]["codec_decode"] == {"hevc": "gpu_decode"}


def test_read_ahead_does_not_replay_before_an_independent_window(tmp_path: Path) -> None:
    path = tmp_path / "segment.mp4"
    path.write_bytes(b"segment")
    recorder = Mock()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 100.0, "end_epoch": 110.0},
    ]
    timeline = _service(recorder=recorder)
    with patch("survng.app.tracking_frames.sampled_video_frames", side_effect=_grid_decoder([])):
        timeline.read_recorded_frames(100.0, 104.0, 2.0, 640, after_epoch=99.5)
        # A different job starts partway between the earlier samples.
        batch = timeline.read_recorded_frames(104.15, 108.15, 2.0, 640, after_epoch=103.65)
    assert [sample[0] for sample in batch] == [104.5 + step * 0.5 for step in range(8)]
