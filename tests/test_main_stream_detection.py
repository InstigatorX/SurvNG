"""Detection on the recorded main stream: stream choice, clock, and fallback."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from survng.app.camera_capture import (
    CameraCaptureService,
    CaptureOpenLimiter,
    FfmpegCaptureBackend,
    FfmpegCaptureOptions,
)
from survng.app.config import CameraConfig
from survng.app.ffmpeg_hw import CaptureDecodePlan, main_stream_decode_plan
from survng.app.main_stream_detection import RecordingClock, StreamChoice
from survng.app.packet_report import Packet, packet_reports_supported
from survng.app.recording_process.recorder import Recorder

MAIN, SMALL = "rtsp://camera.invalid/main", "rtsp://camera.invalid/small"


def _camera(**values) -> CameraConfig:
    return CameraConfig(**{"id": "gate", "name": "Gate", "stream_url": MAIN, "live_stream_url": SMALL, **values})


def test_the_setting_is_off_by_default_and_needs_a_small_stream():
    assert not _camera().detects_main_stream()
    assert _camera(detect_main_stream=True).detects_main_stream()
    assert not _camera(detect_main_stream=True, live_stream_url=None).detects_main_stream()
    assert not _camera(detect_main_stream=True, live_stream_url=MAIN).detects_main_stream()


# --- Which stream -------------------------------------------------------------


def test_a_stream_that_cannot_be_decoded_is_left_at_once_and_tried_less_and_less():
    choice = StreamChoice()
    assert choice.next_is_main(0) and choice.retry_in(0) is None
    now, waits = 0.0, []
    for _ in range(8):
        choice.failed(True, decoding=True, now=now)
        assert not choice.next_is_main(now) and choice.reason == "decoding"
        choice.opened(False, now)
        waits.append(choice.retry_in(now))
        assert not choice.main_due(now + waits[-1] - 1) and choice.main_due(now + waits[-1])
        now += waits[-1]
    assert waits == [60, 120, 240, 480, 960, 1920, 3600, 3600]
    choice.opened(True, now)
    assert choice.reason == "" and choice.retry_in(now) is None and not choice.main_due(now + 1e6)


def test_a_connection_failure_retries_main_once_then_takes_turns():
    choice = StreamChoice()
    opened = []
    for step in range(6):
        main = choice.next_is_main(step)
        opened.append(main)
        choice.failed(main, decoding=False, now=step)
    assert opened == [True, True, False, True, False, True]
    assert choice.retry_in(6) is None
    # The small stream came back first: main is looked for from there.
    choice.opened(False, 10)
    assert choice.reason == "connection" and choice.retry_in(10) == 60


def test_a_main_stream_that_always_drops_gives_way_to_the_small_one():
    choice, now, small = StreamChoice(), 0.0, 0
    for _ in range(40):
        main = choice.next_is_main(now)
        small += not main
        choice.opened(main, now)
        now += 2.0 if main else 60.0
        choice.failed(main, decoding=False, now=now)
    assert small >= 12
    # A stream that ran for a while gets its second try each time.
    choice, now = StreamChoice(), 0.0
    for _ in range(10):
        assert choice.next_is_main(now)
        choice.opened(True, now)
        now += 90
        choice.failed(True, decoding=False, now=now)


def test_main_is_not_left_waiting_when_the_small_stream_is_gone():
    choice = StreamChoice()
    for now in (0, 1):
        choice.failed(True, decoding=False, now=now)
    choice.opened(False, 2)
    wait = choice.retry_in(2)
    opened = []
    for now in range(3, 9):
        main = choice.next_is_main(now)
        opened.append(main)
        choice.failed(main, decoding=False, now=now)
    assert opened == [False, False, True, False, True, False]
    # Trying early does not put off the regular attempt.
    assert choice.retry_in(2) == wait


def test_the_small_stream_failing_does_not_bring_an_undecodable_main_forward():
    choice = StreamChoice()
    choice.failed(True, decoding=True, now=0)
    choice.opened(False, 0)
    for now in (10, 20, 30):
        choice.failed(False, decoding=False, now=now)
        assert not choice.next_is_main(now)
    assert choice.next_is_main(60)


@pytest.mark.parametrize(("ran", "wait"), [(599, 120), (600, 60)])
def test_ten_good_minutes_start_the_waits_over(ran, wait):
    choice = StreamChoice()
    choice.failed(True, decoding=True, now=0)
    choice.opened(True, 60)
    choice.failed(True, decoding=True, now=60 + ran)
    assert choice.retry_in(60 + ran) == wait


# --- The recording's clock ----------------------------------------------------


class _Clock:
    """One live connection. Its packet ``n`` is the recording's packet ``n``."""

    def __init__(self, recorded):
        self.now = 0.0
        self.slept = 0
        report = SimpleNamespace(
            packet_at=lambda micros: Packet(micros, False, micros, b"0x1", 0.0), zero=lambda: 500.0,
        )
        self.asked: list[float] = []

        def lookup(size, _checksum, near):
            self.asked.append(near)
            return recorded(size / 1e6, self)

        def sleep(seconds):
            self.now += seconds
            self.slept += 1

        self.clock = RecordingClock(report, lookup, monotonic=lambda: self.now, sleep=sleep)

    def at(self, media: float, *, arrived: float, now: float | None = None):
        return self.clock.epoch(round(media * 1e6), arrived=arrived, now=arrived + 0.5 if now is None else now)


def test_one_match_times_every_later_frame():
    source = _Clock(lambda media, _: 1000.0 + media if media == 1.0 else None)
    assert source.at(1.0, arrived=1001.1) == pytest.approx(1001.0)
    assert source.asked == [501.0]
    assert source.at(1.2, arrived=1001.3) == pytest.approx(1001.2)
    assert source.slept == 0


def test_the_first_frame_waits_for_the_recorder_but_only_once():
    source = _Clock(lambda _media, state: 1000.0 if state.now >= 0.3 else None)
    assert source.at(0.0, arrived=1000.1) == 1000.0
    assert 5 <= source.slept <= 8
    absent = _Clock(lambda *_: None)
    assert absent.at(0.0, arrived=1000.0) is None
    slept = absent.slept
    assert absent.now == pytest.approx(1.0, abs=0.1)
    assert absent.at(0.2, arrived=1000.2) is None and absent.slept == slept


def test_a_repeated_packet_does_not_move_the_clock_but_a_new_recorder_does():
    shift = {2: 0.64}
    source = _Clock(lambda media, _: 1000.0 + media + shift.get(round(media), 0.0))
    for media in (0, 1, 2, 3):
        assert source.at(media, arrived=1000.0 + media) == pytest.approx(1000.0 + media)
    shift.update({media: 0.3 for media in range(4, 20)})
    got = [source.at(media, arrived=1000.0 + media) - 1000.0 - media for media in range(4, 9)]
    assert got == pytest.approx([0, 0, 0.3, 0.3, 0.3])


def test_a_host_clock_that_was_set_does_not_take_detection_down():
    """The recording keeps its own timeline; live frames would all be stale."""
    source = _Clock(lambda media, _: 1000.0 + media)
    assert source.at(0.0, arrived=1000.0) == 1000.0
    source.now = 10.0
    assert source.at(10.0, arrived=1010.2) == 1010.0
    assert source.at(10.2, arrived=1070.2) is None
    assert source.at(10.4, arrived=1008.0, now=1008.5) is None


def test_a_burst_after_connecting_still_uses_the_recording():
    source = _Clock(lambda media, _: 1000.0 + media)
    assert source.at(0.0, arrived=1002.0) == 1000.0  # released late, all at once


# --- Capture ------------------------------------------------------------------


class _Handle:
    def __init__(self, decoding_failed=False):
        self.decoding_failed = decoding_failed
        self.closed = threading.Event()
        self.stopped = threading.Event()
        self.main = False

    def is_opened(self):
        return not self.closed.is_set()

    def set_buffer_size(self, _size):
        pass

    def read(self):
        time.sleep(0.005)
        if self.stopped.is_set() or self.closed.is_set():
            return False, None
        return True, np.zeros((4, 8 if self.main else 4, 3), dtype=np.uint8)

    def close(self):
        self.closed.set()


class _Backend:
    """``main`` and ``small`` say what opening does: True, False, "undecodable" or an event to wait for."""

    def __init__(self, main=True, small=True):
        self.main, self.small = main, small
        self.opens: list[str] = []
        self.handles: list[_Handle] = []

    def create_handle(self):
        self.handles.append(_Handle())
        return self.handles[-1]

    def open(self, handle, url, cancelled, *, open_timeout_ms=None, shrink_main=False):
        assert (url == MAIN) is shrink_main
        assert not shrink_main or open_timeout_ms == 10_000
        handle.main = shrink_main
        self.opens.append("main" if shrink_main else "small")
        outcome = self.main if shrink_main else self.small
        if isinstance(outcome, threading.Event):
            while not outcome.wait(0.005):
                if cancelled():
                    return False
            outcome = True
        handle.decoding_failed = outcome == "undecodable"
        return outcome is True

    def reading(self, main: bool) -> _Handle:
        return next(handle for handle in reversed(self.handles) if handle.main is main and handle.is_opened())


@pytest.fixture
def capture():
    services = []

    def start(backend, **values):
        frames = []
        service = CameraCaptureService(
            camera_id="gate", source_url={"main": MAIN, "live": SMALL}.__getitem__, backend=backend,
            frame_observer=frames.append, retry_initial_seconds=0.01, retry_max_seconds=0.02, detect_main=True, **values,
        )
        services.append(service)
        service.start()
        return service, frames

    yield start
    for service in services:
        service.request_stop()
        assert service.wait_stopped(3) == {}
        service.close()


def _until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _stream(service) -> str:
    return service.status()["detection_stream"]["stream"]


def test_main_is_read_for_the_live_source(capture):
    service, frames = capture(_Backend())
    _until(lambda: len(frames) > 2)
    assert all(frame.source == "live" and frame.from_main and frame.width == 8 for frame in frames)
    assert service.latest("live").from_main
    assert service.status()["detection_stream"] == {"stream": "main", "reason": "", "main_retry_seconds": None}


def test_an_undecodable_main_falls_back_at_once_and_main_returns_without_a_gap(capture):
    backend = _Backend(main="undecodable")
    with patch("survng.app.main_stream_detection.MAIN_RETRY_INITIAL_SECONDS", 0.15):
        service, frames = capture(backend)
        _until(lambda: _stream(service) == "small")
        assert backend.opens[:2] == ["main", "small"]
        assert service.status()["detection_stream"]["reason"] == "decoding"
        # The next attempt fails too. The small stream never notices.
        _until(lambda: backend.opens.count("main") == 2)
        small = backend.reading(main=False)
        opening = backend.main = threading.Event()
        _until(lambda: backend.opens.count("main") == 3)
        count = len(frames)
        _until(lambda: len(frames) > count + 3)
        assert small.is_opened() and _stream(service) == "small"
        opening.set()
        _until(lambda: _stream(service) == "main")
    assert small.closed.is_set() and backend.opens.count("small") == 1
    generations = {frame.from_main: frame.generation for frame in frames}
    assert generations[True] == generations[False] + 1
    assert service.status()["capture_stats"]["live"]["stream_switches"] == 1


def test_a_lost_connection_uses_whichever_stream_returns_first(capture):
    backend = _Backend()
    service, frames = capture(backend)
    _until(lambda: frames)
    backend.main = backend.small = False
    backend.reading(main=True).stopped.set()
    _until(lambda: len(backend.opens) >= 6)
    assert backend.opens[:6] == ["main", "main", "small", "main", "small", "main"]
    backend.small = True
    _until(lambda: _stream(service) == "small")
    assert service.status()["detection_stream"]["reason"] == "connection"


def test_main_takes_over_when_the_small_stream_fails_during_the_attempt(capture):
    backend = _Backend(main="undecodable")
    with patch("survng.app.main_stream_detection.MAIN_RETRY_INITIAL_SECONDS", 0.05):
        service, _frames = capture(backend)
        _until(lambda: _stream(service) == "small")
        opening = backend.main = threading.Event()
        attempts = backend.opens.count("main")
        _until(lambda: backend.opens.count("main") > attempts)
        backend.small = False
        backend.reading(main=False).stopped.set()
        _until(lambda: backend.opens.count("small") >= 3)
        opening.set()
        _until(lambda: _stream(service) == "main")


def test_main_that_drops_after_its_first_frame_ends_on_the_small_stream(capture):
    backend = _Backend()
    service, _frames = capture(backend)
    for _ in range(2):
        _until(lambda: backend.handles and backend.handles[-1].main and not backend.handles[-1].closed.is_set())
        handle = backend.handles[-1]
        handle.stopped.set()
        _until(handle.closed.is_set)
    _until(lambda: _stream(service) == "small")
    assert backend.opens == ["main", "main", "small"]


def test_main_connects_anew_when_its_times_are_lost(capture):
    backend = _Backend()
    with patch("survng.app.camera_capture.CAPTURE_UNTIMED_SECONDS", 0.1):
        service, frames = capture(backend)
        _until(lambda: frames)
        first = backend.reading(main=True)
        time.sleep(0.2)
        assert not first.closed.is_set()  # never had times: connecting anew would not help
        first.captured_at = time.monotonic
        _until(lambda: service.status()["capture_stats"]["live"]["frames_timed_by_packet"] > 2)
        first.decoding_failed = True  # pictures did stop being usable, but not for that reason
        first.captured_at = lambda: None
        _until(first.closed.is_set)
        _until(lambda: len(backend.opens) == 2)
    assert backend.opens == ["main", "main"]


def test_stopping_ends_an_attempt_at_main(capture):
    backend = _Backend(main="undecodable")
    with patch("survng.app.main_stream_detection.MAIN_RETRY_INITIAL_SECONDS", 0.05):
        service, _frames = capture(backend)
        _until(lambda: _stream(service) == "small")
        backend.main = threading.Event()  # never set
        attempts = backend.opens.count("main")
        _until(lambda: backend.opens.count("main") > attempts)
        service.request_stop()
        assert service.wait_stopped(3) == {}
    assert all(handle.closed.is_set() for handle in backend.handles)
    assert not [thread for thread in threading.enumerate() if thread.name == "camera-gate-main-attempt"]


def test_without_the_setting_nothing_changes():
    backend = _Backend()
    service = CameraCaptureService(
        camera_id="gate", source_url={"main": MAIN, "live": SMALL}.__getitem__, backend=backend,
    )
    service.start()
    try:
        _until(lambda: service.latest("live") is not None)
        assert backend.opens == ["small"] and not service.latest("live").from_main
        assert service.status()["detection_stream"] == {}
    finally:
        service.request_stop()
        assert service.wait_stopped(3) == {}


def test_the_recorded_time_is_used_and_arrival_when_there_is_none():
    service = CameraCaptureService(
        camera_id="gate", source_url=str, backend=_Backend(), detect_main=True,
        wall_clock=lambda: 1000.0, monotonic_clock=lambda: 50.0,
    )
    service._stop.clear()

    def publish(captured_at, recorded):
        clock = Mock()
        clock.epoch.return_value = recorded
        image = np.zeros((2, 2, 3), dtype=np.uint8)
        assert service._publish_frame("live", image, None, captured_at, clock=clock, micros=7, from_main=True)
        clock.epoch.assert_called_once_with(7, arrived=950.0 + captured_at, now=1000.0)
        return service.latest("live").captured_at_epoch

    assert publish(49.5, 999.45) == 999.45
    assert publish(49.6, None) == 999.6
    stats = service.status()["capture_stats"]["live"]
    assert (stats["frames_timed_by_recording"], stats["frames_timed_by_packet"]) == (1, 1)


# --- FFmpeg -------------------------------------------------------------------


def test_the_graphics_plan_has_no_software_path():
    with (
        patch("survng.app.ffmpeg_hw.render_device_available", return_value=True),
        patch("survng.app.ffmpeg_hw.dri_render_device", return_value="/dev/dri/renderD128"),
        patch("survng.app.ffmpeg_hw.ffmpeg_hwaccels", return_value=frozenset({"vaapi", "qsv"})) as accels,
    ):
        assert main_stream_decode_plan("off", "ffmpeg") is None
        plan = main_stream_decode_plan("auto", "ffmpeg")
        assert main_stream_decode_plan("qsv", "ffmpeg") == plan
        accels.return_value = frozenset({"qsv"})
        assert main_stream_decode_plan("auto", "ffmpeg") is None
    backend = FfmpegCaptureBackend(CaptureOpenLimiter(1), FfmpegCaptureOptions(frame_rate=lambda: 5.0))
    command = backend._command(MAIN, plan)
    assert command[command.index("-hwaccel"):command.index("-i")] == [
        "-hwaccel", "vaapi", "-hwaccel_device", "/dev/dri/renderD128", "-hwaccel_output_format", "vaapi",
    ]
    filters = command[command.index("-vf") + 1]
    # Dropped frames are not scaled, and only the small picture is copied back.
    assert filters.index("select=") < filters.index("scale_vaapi=") < filters.index("hwdownload") < filters.index("showinfo")


def test_without_a_graphics_chip_main_is_refused_without_starting_anything():
    backend = FfmpegCaptureBackend(CaptureOpenLimiter(1), FfmpegCaptureOptions(main_hardware_acceleration=lambda: "off"))
    handle = backend.create_handle()
    with (
        patch("survng.app.camera_capture.packet_reports_supported", return_value=True),
        patch("survng.app.camera_capture.subprocess.Popen") as popen,
    ):
        assert not backend.open(handle, MAIN, lambda: False, shrink_main=True)
    popen.assert_not_called()
    handle.close()
    assert handle.decoding_failed and "graphics chip" in handle.error_detail()


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    if not shutil.which("ffmpeg") or not packet_reports_supported("ffmpeg"):
        pytest.skip("ffmpeg cannot list packets")
    path = tmp_path_factory.mktemp("clip") / "main.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=20",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "10", "-bf", "0", str(path),
    ], check=True, timeout=30)
    return path


def _open_main(clip: Path, filters: tuple[str, ...], timeout_ms: int = 5000):
    """The main-stream path of capture with a software stand-in for the chip."""
    backend = FfmpegCaptureBackend(
        CaptureOpenLimiter(1), FfmpegCaptureOptions(frame_rate=lambda: 5.0, read_timeout_ms=1000),
    )
    handle = backend.create_handle()
    with (
        patch.object(backend, "_main_stream_plan", return_value=CaptureDecodePlan("stand-in", (), filters)),
        patch("survng.app.camera_capture.ffmpeg_url_input_args", return_value=["-re", "-i", str(clip)]),
    ):
        return handle, backend.open(handle, str(clip), lambda: False, open_timeout_ms=timeout_ms, shrink_main=True)


@pytest.mark.parametrize("filters", [
    ("scale=w=-2:h=0:flags=nonsense",),  # cannot be set up: FFmpeg gives up
    ("select=0",),  # runs, but no picture ever comes out
])
def test_a_stream_that_arrives_without_pictures_is_a_decoding_failure(clip, filters):
    handle, opened = _open_main(clip, filters, timeout_ms=1500)
    assert not opened and handle.decoding_failed


def test_a_stream_that_does_not_arrive_is_a_connection_failure(clip):
    handle, opened = _open_main(clip.with_name("missing.mkv"), ("null",))
    assert not opened and not handle.decoding_failed


def test_a_decoder_that_stops_is_told_from_a_stream_that_ends(clip):
    handle, opened = _open_main(clip, ("null",))
    assert opened and handle.read()[0]
    # Packets go on arriving, but no frame follows.
    handle._geometries.maxsize = 0
    with patch.object(handle, "_wait_raw_geometry", return_value=None):
        assert not handle.read()[0]
    handle.close()
    assert handle.decoding_failed
    handle, opened = _open_main(clip, ("null",))
    handle._process.terminate()
    handle._process.wait(3)
    handle.close()
    assert opened and not handle.decoding_failed


def test_live_frames_carry_the_time_of_the_same_packets_in_the_recording(tmp_path, clip):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=2)
    camera = _camera(detect_main_stream=True)
    with (
        patch.object(recorder, "_audio_output_args", return_value=[]),
        patch("survng.app.recording_process.recorder.ffmpeg_input_args", return_value=["-re", "-i", str(clip)]),
    ):
        recorder.start(camera)
    handle = None
    try:
        time.sleep(2.0)
        # A second reader of the same video, 2 s behind in this test.
        handle, opened = _open_main(clip, ("null",))
        assert opened
        clock = handle.recording_clock(lambda *packet: recorder.packet_epoch("gate", *packet))
        times = []
        for _ in range(8):
            assert handle.read()[0]
            arrived = time.time() - time.monotonic() + handle.captured_at()
            times.append((handle.frame_micros / 1e6, clock.epoch(handle.frame_micros, arrived=arrived, now=time.time()), arrived))
        time.sleep(1.5)
    finally:
        if handle is not None:
            handle.close()
        recorder.stop("gate")
    paths = sorted(tmp_path.glob("recordings/gate/main/????-??-??/??/*.mp4"), key=lambda path: path.name[-13:])
    start = Recorder.recording_start_epoch(recorder, paths[1])  # begins 2 s into the video
    for media, recorded, arrived in times:
        assert recorded == pytest.approx(start + media - 2.0, abs=0.002)
        assert arrived - recorded > 1.5
    assert recorder.packet_epoch("gate", 1, b"0x1", 0.0) is None
