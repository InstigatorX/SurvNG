from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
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


def test_latest_prefers_main_and_falls_back_with_original_timestamps() -> None:
    capture = Mock()
    live = SimpleNamespace(
        image=np.full((10, 20, 3), 7, dtype=np.uint8),
        captured_at_epoch=100.0,
        captured_at_monotonic=50.0,
    )
    capture.request_frame.side_effect = [None, live]
    service = _service(capture=capture)

    sample = service.latest_with_fallback()

    assert sample is not None
    assert int(sample[0][0, 0, 0]) == 7
    assert sample[1:] == (100.0, 50.0)
    assert [call.args[0] for call in capture.request_frame.call_args_list] == [
        "main",
        "live",
    ]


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
