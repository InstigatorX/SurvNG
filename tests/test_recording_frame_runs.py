import shutil
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from survng.app.face_capture.pipeline import rows_for_window
from survng.app.recording_frame_runs import FrameRunError, stream_frames

FFMPEG = shutil.which("ffmpeg")


def test_rollback_withholds_a_frozen_source_before_any_decoder_or_probe(tmp_path, monkeypatch):
    from survng.app import recording_frame_runs as runs
    from survng.app.face_capture import pipeline
    from survng.app.recording_names import write_clock_fault

    generation = "c" * 32
    path = tmp_path / "2026-12-25" / "08" / f"20261225-085501.000000+0000-{generation}-000000000.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"preserved")
    row = {"path": str(path), "start_epoch": 100, "end_epoch": 110}
    source = pipeline._StreamSource("main", lambda *_: [row], 100, "ffmpeg", None)
    checkpoint = pipeline._Checkpoint(generations={path: runs.file_generation(path)})
    assert checkpoint.unchanged()
    write_clock_fault(tmp_path, generation, 0)
    assert not checkpoint.unchanged()
    monkeypatch.setattr(source, "_size", lambda *_: pytest.fail("metadata probe"))
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("decoder launched"))
    with pytest.raises(runs.FrameSequenceChanged):
        next(source.identified_frames(1, 2))
    with pytest.raises(runs.FrameSequenceChanged):
        next(stream_frames("ffmpeg", path, 1, 2, size=(96, 64), consumer="test"))
    with pytest.raises(FrameRunError):
        runs.list_segment_frames("ffprobe", path)
    with pytest.raises(FrameRunError):
        runs.decode_frame_run("ffmpeg", path, None, 0, 1, 10, size=None, plans=(),
                              consumer="test", hardware_timeout=1, cpu_timeout=1)
    assert path.read_bytes() == b"preserved"


@pytest.mark.parametrize("operation", ["listing", "decoding", "streaming"])
def test_a_clock_failure_during_media_io_rejects_the_result(tmp_path, monkeypatch, operation):
    from survng.app import recording_frame_runs as runs
    from survng.app.recording_names import write_clock_fault

    generation = "b" * 32
    path = tmp_path / "2026-12-25" / "08" / f"20261225-085501.000000+0000-{generation}-000000002.mp4"
    path.parent.mkdir(parents=True)
    path.touch()

    def complete(*args, **kw):
        write_clock_fault(tmp_path, generation, 2)
        return SimpleNamespace(returncode=0, stdout=b'{"packets":[{"pts_time":0}]}', stderr=b"",
                               ok=True, output=[np.zeros((32, 32, 3), np.uint8)])

    if operation == "listing":
        monkeypatch.setattr(subprocess, "run", complete)
        with pytest.raises(FrameRunError):
            runs.list_segment_frames("ffprobe", path)
    elif operation == "decoding":
        monkeypatch.setattr(runs, "run_decoder", complete)
        with pytest.raises(FrameRunError):
            runs.decode_frame_run("ffmpeg", path, runs.SegmentFrames((0,), (0,)), 0, 1, 32,
                                  size=(32, 32), plans=(runs.DecodePlan("cpu"),), consumer="test",
                                  hardware_timeout=1, cpu_timeout=1)
    else:
        def decode(*args):
            yield 0, complete().output[0]
        monkeypatch.setattr(runs, "_stream_with_plan", decode)
        with pytest.raises(runs.FrameSequenceChanged):
            next(stream_frames("ffmpeg", path, 0, 1, size=(32, 32), consumer="test"))


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    if FFMPEG is None:
        pytest.skip("ffmpeg is not installed")
    path = tmp_path_factory.mktemp("stream") / "clip.mp4"
    subprocess.run([
        FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=96x64:rate=10:duration=4", "-c:v", "libx264", "-g", "7", "-bf", "2", "-y", str(path),
    ], check=True, capture_output=True, timeout=20)
    return path


def test_every_frame_of_a_window_comes_once_in_order_with_its_time(clip):
    frames = list(stream_frames(FFMPEG, clip, 1.05, 2.55, size=(96, 64), consumer="test"))
    times = [pts for pts, _ in frames]
    assert times == pytest.approx([1.1 + 0.1 * i for i in range(15)], abs=1e-6)
    assert all(frame.shape == (64, 96, 3) and frame.dtype == np.uint8 for _, frame in frames)
    # Frames that differ in the source differ here too (no duplicates).
    assert len({frame.tobytes() for _, frame in frames}) == len(frames)


def test_a_window_matches_the_same_frames_decoded_from_the_start(clip):
    whole = dict(stream_frames(FFMPEG, clip, 0.0, 4.0, size=(96, 64), consumer="test"))
    window = dict(stream_frames(FFMPEG, clip, 2.0, 3.0, size=(96, 64), consumer="test"))
    assert window and all(np.array_equal(frame, whole[pts]) for pts, frame in window.items())


@pytest.mark.parametrize("duplicate_pts", [False, True])
def test_a_long_admission_wait_closes_the_decoder_then_resumes_the_same_window(
    clip, tmp_path, monkeypatch, duplicate_pts,
):
    from survng.app import recording_frame_runs as runs
    from survng.app.config import DetectorConfig
    from survng.app.evidence_work import cancellable_evidence_work
    from survng.app.inference_runtime import supervisor as runtime
    from survng.app.inference_runtime.types import InferenceWorkload

    source = clip
    if duplicate_pts:
        source = tmp_path / "equal.mkv"
        subprocess.run([
            FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(clip),
            "-vf", r"settb=1/10,setpts=if(eq(N\,20)\,19\,N)", "-fps_mode", "passthrough",
            "-c:v", "ffv1", "-threads", "1", str(source),
        ], check=True, capture_output=True, timeout=20)

    def frames():
        return stream_frames(FFMPEG, source, 0.33, 3.72, size=(96, 64), consumer="face_capture")

    expected = list(frames())
    if duplicate_pts:
        assert expected[15][0] == expected[16][0]
        assert not np.array_equal(expected[15][1], expected[16][1])
    active = []
    opened = []

    class Decoder(runs.StreamingDecode):
        def __init__(self, command, **kwargs):
            super().__init__(command, **kwargs)
            active.append(self)
            opened.append(command)

        def close(self):
            super().close()
            active.remove(self)

    supervisor = runtime.InferenceSupervisor(DetectorConfig(enabled=False, face_capture_enabled=True))
    gate = supervisor._device_condition
    elapsed = 0.0
    held = 0.0

    def wait(timeout):
        nonlocal elapsed, held
        if active:
            held += timeout
        elapsed += timeout
        if elapsed >= 0.25:
            gate.release()
            try:
                supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
            finally:
                gate.acquire()

    monkeypatch.setattr(runs, "StreamingDecode", Decoder)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(gate, "wait", wait)
    monkeypatch.setattr(supervisor._face, "request", lambda *a, **k: [])
    actual = []
    with cancellable_evidence_work(lambda: False, source="face_capture", admission_wait=1.0):
        for pts, frame in frames():
            actual.append((pts, frame))
            if len(actual) == 17:
                assert supervisor._enter_device_workload(InferenceWorkload.INCIDENT_INITIAL)
                supervisor.capture_faces(frame)
    assert not active and held <= 0.05
    assert len(opened) == 2
    assert len({cmd[cmd.index("-ss") + 1] for cmd in opened}) == 1
    assert [pts for pts, _ in actual] == [pts for pts, _ in expected]
    assert all(np.array_equal(a[1], b[1]) for a, b in zip(actual, expected))


def test_short_peer_notifications_do_not_restart_the_decoder(monkeypatch):
    from survng.app.config import DetectorConfig
    from survng.app.evidence_work import admission_budget, cancellable_evidence_work
    from survng.app.inference_runtime import supervisor as runtime
    from survng.app.inference_runtime.types import InferenceWorkload

    gate_owner = runtime.InferenceSupervisor(DetectorConfig(enabled=False, face_capture_enabled=True))
    gate = gate_owner._device_condition
    elapsed = 0.0
    closed = []

    def notify_peer(timeout):
        nonlocal elapsed
        elapsed += min(.003, timeout)
        if elapsed >= .015:
            gate.release()
            try:
                gate_owner._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
            finally:
                gate.acquire()

    monkeypatch.setattr(gate, "wait", notify_peer)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(gate_owner._face, "request", lambda *a, **k: [])
    assert gate_owner._enter_device_workload(InferenceWorkload.INCIDENT_INITIAL)
    with cancellable_evidence_work(lambda: False, source="face_capture", admission_wait=1):
        budget = admission_budget()
        budget.on_blocked = lambda: closed.append(elapsed)
        gate_owner.capture_faces(np.zeros((40, 40, 3), np.uint8))
        assert budget.remaining == pytest.approx(1 - elapsed)
    assert not closed


def test_cancellation_while_waiting_for_a_missing_timestamp(tmp_path, monkeypatch):
    import threading
    import time
    from survng.app import recording_frame_runs as runs
    from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

    stopped = threading.Event()
    closed = []

    class Decoder:
        stalled = False
        remaining = 8

        def __init__(self, command, **kwargs):
            kwargs["on_stderr_line"](b"Parsed_showinfo n:0 pts_time:0\n")

        def read_exact(self, size):
            if not self.remaining:
                return b""
            self.remaining -= 1
            return bytes(size)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(runs, "StreamingDecode", Decoder)
    frames = stream_frames("ffmpeg", tmp_path / "a.mp4", 0, 2, size=(16, 16), consumer="test")
    with pytest.raises(EvidenceWorkPreempted), cancellable_evidence_work(stopped.is_set):
        assert next(frames)[0] == 0
        started = time.monotonic()
        threading.Timer(.1, stopped.set).start()
        next(frames)
        pytest.fail("cancelled timestamp wait returned a frame")
    assert time.monotonic() - started < 1
    assert closed


def test_a_missing_file_raises_a_frame_run_error(tmp_path):
    if FFMPEG is None:
        pytest.skip("ffmpeg is not installed")
    with pytest.raises(FrameRunError):
        list(stream_frames(FFMPEG, tmp_path / "gone.mp4", 0.0, 1.0, size=(96, 64), consumer="test"))


def test_frames_keep_their_own_times_and_size_across_a_resolution_change(tmp_path):
    from survng.app.evidence_work import admission_budget, cancellable_evidence_work

    # FFmpeg rebuilds the filter graph at the change and showinfo counts from
    # 0 again; later frames must not take a neighbour's time.
    if FFMPEG is None:
        pytest.skip("ffmpeg is not installed")
    parts = []
    for index, (size, duration) in enumerate((("96x64", 0.5), ("48x32", 1.5))):
        part = tmp_path / f"{index}.ts"
        subprocess.run([
            FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            f"testsrc2=size={size}:rate=10:duration={duration}", "-c:v", "libx264", "-g", "5",
            "-output_ts_offset", str(index * 3.0), "-f", "mpegts", "-y", str(part),
        ], check=True, capture_output=True, timeout=20)
        parts.append(part.read_bytes())
    joined = tmp_path / "joined.ts"
    joined.write_bytes(b"".join(parts))
    frames = list(stream_frames(FFMPEG, joined, 0.0, 10.0, size=(96, 64), consumer="test"))
    assert len(frames) == 20
    assert all(frame.shape == (64, 96, 3) for _, frame in frames)
    times = [pts for pts, _ in frames]
    assert None not in times
    assert all(later > earlier for earlier, later in zip(times, times[1:]))
    assert times[:5] == pytest.approx([0.1 * i for i in range(5)], abs=1e-6)
    resumed = []
    with cancellable_evidence_work(lambda: False, source="face_capture", admission_wait=1.0):
        for item in stream_frames(FFMPEG, joined, 0.0, 10.0, size=(96, 64), consumer="face_capture"):
            resumed.append(item)
            if len(resumed) in (4, 9):
                admission_budget().on_blocked()
    assert [pts for pts, _ in resumed] == times
    assert all(np.array_equal(a[1], b[1]) for a, b in zip(resumed, frames))


def test_window_rows_are_looked_up_once_per_source_and_filtered():
    calls = []
    segments = [{"start_epoch": 100.0 + 10 * i, "duration_seconds": 10.0, "path": f"{i}.mp4"} for i in range(4)]

    def rows(source, start, end):
        calls.append((source, start, end))
        return segments

    cached = rows_for_window(rows, 100.0, 140.0)
    assert [r["path"] for r in cached("main", 112.0, 118.0)] == ["1.mp4"]
    assert [r["path"] for r in cached("main", 119.0, 121.0)] == ["1.mp4", "2.mp4"]
    cached("live", 100.0, 101.0)
    assert calls == [("main", 100.0, 140.0), ("live", 100.0, 140.0)]


def test_an_unprobeable_segment_is_noted_and_the_next_one_still_streams(clip, tmp_path):
    from survng.app.face_capture.pipeline import main_stream_source

    segments = [
        {"start_epoch": 100.0, "duration_seconds": 1.0, "path": str(tmp_path / "gone.mp4")},
        {"start_epoch": 101.0, "duration_seconds": 4.0, "path": str(clip)},
    ]
    source = main_stream_source(lambda _source, _start, _end: segments, 100.0, FFMPEG)
    offsets = [offset for offset, _ in source(0.5, 2.0)]
    assert offsets and min(offsets) >= 1.0
    assert len(source.errors) == 1 and "gone.mp4" in source.errors[0]
