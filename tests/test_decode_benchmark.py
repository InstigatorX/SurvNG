"""The recorded-decode test measures each option and suggests only exact, faster ones."""

from __future__ import annotations

import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from survng.app import decode_benchmark
from survng.app.decode_benchmark import DecodeBenchmark, recent_main_recordings, run_measurements, suggest
from survng.app.security import required_api_scope


def _tested(software, gpu_decode=None, scaled=None):
    modes = {"software": {"supported": True, "frames": 20, **software}}
    modes["gpu_decode"] = gpu_decode or {"supported": False, "error": "No GPU render device was found."}
    if scaled is not None:
        modes["gpu_decode_and_scale"] = scaled
    return [{"camera_id": "gate", "width": 2560, "height": 1440, "modes": modes}]


def test_nothing_recorded_in_a_format_is_not_tested():
    mode, notes = suggest([])
    assert mode == "software" and "not tested" in notes[0]


def test_gpu_decode_is_suggested_only_when_it_gives_the_same_frames_and_is_not_slower():
    software = {"wall_seconds": 2.0, "cpu_seconds": 4.0}
    faster = {"supported": True, "identical": True, "wall_seconds": 1.4, "cpu_seconds": 1.5}
    assert suggest(_tested(software, faster))[0] == "gpu_decode"
    # Much cheaper and only a little slower still pays.
    assert suggest(_tested(software, {**faster, "wall_seconds": 2.4, "cpu_seconds": 2.0}))[0] == "gpu_decode"
    # Slower without a large CPU saving: the result would arrive later.
    slower = {**faster, "wall_seconds": 3.0, "cpu_seconds": 3.0}
    mode, notes = suggest(_tested(software, slower))
    assert mode == "software" and "slower" in notes[-1]
    assert suggest(_tested(software, {**faster, "identical": False}))[0] == "software"
    mode, notes = suggest(_tested(software))
    assert mode == "software" and "No GPU render device" in notes[0]


def test_gpu_resizing_is_reported_but_never_suggested():
    software = {"wall_seconds": 2.0, "cpu_seconds": 4.0}
    exact = {"supported": True, "identical": True, "wall_seconds": 3.0, "cpu_seconds": 3.5}
    scaled = {"supported": True, "identical": False, "lowest_psnr_db": 26.0, "wall_seconds": 0.5, "cpu_seconds": 0.5}
    mode, notes = suggest(_tested(software, exact, scaled))
    assert mode == "software"
    assert any("26.0 dB" in note and "Not suggested" in note for note in notes)


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg unavailable")
    path = tmp_path_factory.mktemp("decode-test") / "segment.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=3",
        "-c:v", "libx264", "-threads", "1", "-bf", "0", str(path),
    ], check=True, capture_output=True, timeout=30)
    return SimpleNamespace(ffmpeg=ffmpeg, path=path)


def test_measurement_decodes_each_option_and_reports_what_the_gpu_could_not(clip):
    result = run_measurements({
        "ffmpeg_path": clip.ffmpeg, "sample_fps": 2.0, "render_device": "",
        "recordings": [{"camera_id": "gate", "path": str(clip.path)},
                       {"camera_id": "gone", "path": str(clip.path.with_name("missing.mp4"))}],
    })
    h264 = result["codecs"]["h264"]
    assert [item["camera_id"] for item in h264["tested"]] == ["gate"]
    software = h264["tested"][0]["modes"]["software"]
    assert software["supported"] and software["frames"] >= 5 and software["wall_seconds"] > 0
    assert h264["tested"][0]["modes"]["gpu_decode"] == {"supported": False, "error": "No GPU render device was found."}
    assert h264["suggested"] == "software" and h264["supported"] == ["software"]
    assert result["codecs"]["hevc"]["tested"] == [] and result["codecs"]["hevc"]["suggested"] == "software"


def test_a_gpu_that_fails_is_reported_unsupported_not_measured_in_software(clip, monkeypatch):
    # A render device that exists by name but cannot decode.
    monkeypatch.setattr("survng.app.recorded_decoder.dri_render_device", lambda: "/nonexistent/renderD128")
    result = run_measurements({
        "ffmpeg_path": clip.ffmpeg, "sample_fps": 2.0, "render_device": "/nonexistent/renderD128",
        "recordings": [{"camera_id": "gate", "path": str(clip.path)}],
    })
    modes = result["codecs"]["h264"]["tested"][0]["modes"]
    assert modes["software"]["supported"]
    assert modes["gpu_decode"]["supported"] is False and modes["gpu_decode"]["error"]
    assert modes["gpu_decode_and_scale"]["supported"] is False


def test_ten_bit_video_is_reported_as_decoding_in_software_under_gpu_decode(clip, monkeypatch):
    monkeypatch.setattr(decode_benchmark, "_probe", lambda path, ffmpeg_path: {
        "codec": "hevc", "width": 320, "height": 180, "pixel_format": "yuv420p10le"})
    monkeypatch.setattr(decode_benchmark, "_decode", lambda *args: {"wall_seconds": 1.0, "cpu_seconds": 1.0,
                                                                     "frames": []})
    result = run_measurements({"ffmpeg_path": clip.ffmpeg, "render_device": "/dev/dri/renderD128",
                               "recordings": [{"camera_id": "gate", "path": str(clip.path)}]})
    hevc = result["codecs"]["hevc"]
    assert hevc["tested"][0]["modes"]["gpu_decode"]["supported"] is False
    assert "decodes in software" in hevc["tested"][0]["modes"]["gpu_decode"]["error"]
    assert hevc["suggested"] == "software"


def test_no_frames_prove_nothing():
    software = {"wall_seconds": 2.0, "cpu_seconds": 4.0, "frames": 0}
    exact = {"supported": True, "identical": True, "wall_seconds": 1.0, "cpu_seconds": 1.0}
    assert suggest(_tested(software, exact))[0] == "software"


def test_an_unexpected_failure_ends_the_run_instead_of_leaving_it_running():
    benchmark = DecodeBenchmark(timeout=5)

    def broken():
        raise TypeError("index unavailable")

    benchmark.start(ffmpeg_path="ffmpeg", sample_fps=2.0, recordings=broken)
    deadline = time.monotonic() + 5
    while benchmark.status()["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    status = benchmark.status()
    assert status["state"] == "failed" and "index unavailable" in status["error"]


def test_the_test_runs_in_its_own_process_and_keeps_its_result(clip, monkeypatch):
    monkeypatch.setattr(decode_benchmark, "_render_device", lambda: "")
    benchmark = DecodeBenchmark(timeout=120)
    assert benchmark.status() == {"state": "idle"}
    started = benchmark.start(ffmpeg_path=clip.ffmpeg, sample_fps=2.0,
                              recordings=lambda: [{"camera_id": "gate", "path": str(clip.path)}])
    assert started["state"] == "running"
    with pytest.raises(RuntimeError):
        benchmark.start(ffmpeg_path=clip.ffmpeg, sample_fps=2.0, recordings=list)
    deadline = time.monotonic() + 120
    while benchmark.status()["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.2)
    status = benchmark.status()
    assert status["state"] == "complete", status
    assert status["codecs"]["h264"]["tested"][0]["camera_id"] == "gate"
    assert status["finished_at"] >= status["started_at"]


def test_newest_finalized_main_recording_of_each_camera_is_measured(tmp_path):
    older, newer = tmp_path / "older.mp4", tmp_path / "newer.mp4"
    older.write_bytes(b"x")
    newer.write_bytes(b"x")
    recorder = SimpleNamespace(recording_rows_between=lambda camera, start, end, **kwargs: [
        {"path": str(older), "start_epoch": 10.0}, {"path": str(newer), "start_epoch": 20.0},
        {"path": str(tmp_path / "deleted.mp4"), "start_epoch": 30.0}])
    workers = {"gate": SimpleNamespace(tracking_frames=SimpleNamespace(recorder=recorder)),
               "door": SimpleNamespace()}
    assert recent_main_recordings(workers, now=1000.0) == [{"camera_id": "gate", "path": str(newer)}]


def test_the_decode_test_is_an_administrative_surface():
    assert required_api_scope("GET", "/api/system/decode-test") == "admin"
    assert required_api_scope("POST", "/api/system/decode-test") == "admin"
