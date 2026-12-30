from types import SimpleNamespace
from pathlib import Path
import pytest
from fastapi import HTTPException

from survng.app.recording_media_runtime import RecordingMediaRuntime


def test_frozen_segment_loses_its_timing_before_deferred_or_cached_use(tmp_path, monkeypatch):
    from survng.app.recorded_video_frames import sampled_video_frames
    from survng.app.recording_names import write_clock_fault

    generation = "a" * 32
    source = tmp_path / "2026-12-27" / "08" / f"20261227-080000.000000+0000-{generation}-000000002.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"intact")
    row = dict(path=str(source), start_epoch=120, end_epoch=150, duration_seconds=30)
    recorder = SimpleNamespace(recording_rows_between=lambda *a, **k: [row], recordings_dir=tmp_path)
    manager = SimpleNamespace(recorder=recorder, database_dir=tmp_path, config=SimpleNamespace())
    runtime = RecordingMediaRuntime(SimpleNamespace(get_manager=lambda: manager, get_config=lambda: manager.config))
    runtime._event_clip_path = lambda *a, **k: tmp_path / "clip.mp4"
    runtime._recording_preview_ready = lambda *a, **k: True
    event = dict(id=1, camera_id="gate", created_at="1970-01-01T00:02:00+00:00")
    pending = runtime._ensure_event_clip(event, before=0, after=30, defer_build=True)
    pending.path.write_bytes(b"old cached version")
    assert runtime._recording_preview_path(row, 122).suffix == ".jpg"
    write_clock_fault(tmp_path, generation, 2)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("unexpected probe or decode"))
    for lookup in (
        pending.build, lambda: runtime._recording_preview_path(row, 122),
        lambda: runtime._recording_preview_strip(row, width=160),
        lambda: runtime._recording_segment_frames(row), lambda: runtime._recording_step_frame(row, 122),
    ):
        with pytest.raises(HTTPException) as error:
            lookup()
        assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        runtime._ensure_event_clip(event, before=0, after=30)
    assert error.value.status_code == 404
    with pytest.raises(RuntimeError, match="clock"):
        next(sampled_video_frames(source, start_epoch=120, sample_fps=1, duration_seconds=1, ffmpeg_path="ffmpeg"))
    assert runtime._recording_storage_path(source) == source
    assert source.read_bytes() == b"intact"


def test_growing_clip_uses_new_frozen_recording_revision(tmp_path):
    rows = [{"path": "first.mp4", "start_epoch": 120, "end_epoch": 150,
             "duration_seconds": 30, "size_bytes": 50, "modified_at": 1}]
    recorder = SimpleNamespace(recording_rows_between=lambda *args, **kwargs: rows)
    manager = SimpleNamespace(recorder=recorder)
    runtime = RecordingMediaRuntime(SimpleNamespace(get_manager=lambda: manager))
    runtime._event_clip_path = lambda *args, **kwargs: tmp_path / "clip.mp4"
    offline = set()
    def storage_path(value, **kwargs):
        if value in offline:
            raise HTTPException(status_code=404, detail="offline")
        return Path(value)
    runtime._recording_storage_path = storage_path
    inputs = []
    def build(event, **kwargs):
        inputs.append(event["_recording_rows"])
        kwargs["output_path"].write_bytes(b"generated")
    runtime._build_event_clip = build
    event = {"id": 120, "camera_id": "gate", "created_at": "1970-01-01T00:02:00+00:00"}
    first = runtime._ensure_event_clip(event, before=0, after=120)
    assert runtime._ensure_event_clip(event, before=0, after=120) == first
    assert len(inputs) == 1
    rows.append({"path": "second.mp4", "start_epoch": 150, "end_epoch": 240,
                 "duration_seconds": 90, "size_bytes": 100, "modified_at": 2})
    second = runtime._ensure_event_clip(event, before=0, after=120)
    assert first != second
    assert len(inputs[0]) == 1 and len(inputs[1]) == 2
    assert runtime._ensure_event_clip(event, before=0, after=120) == second
    assert len(inputs) == 2
    offline.add("second.mp4")
    assert runtime._ensure_event_clip(event, before=0, after=120) == first
    offline.clear()
    assert runtime._ensure_event_clip(event, before=0, after=120) == second


def test_deferred_clip_builds_from_what_was_resolved_under_the_lease(tmp_path):
    from survng.app.recording_routes import PendingEventClip

    rows = [{"path": "first.mp4", "start_epoch": 120, "end_epoch": 150,
             "duration_seconds": 30, "size_bytes": 50, "modified_at": 1}]
    planning = SimpleNamespace(recorder=SimpleNamespace(recording_rows_between=lambda *a, **k: rows),
                               media_sessions=None)
    current = {"manager": planning}
    runtime = RecordingMediaRuntime(SimpleNamespace(get_manager=lambda: current["manager"]))
    runtime._event_clip_path = lambda *args, **kwargs: tmp_path / "clip.mp4"
    runtime._recording_storage_path = lambda value, **kwargs: Path(value)
    built_with = []

    def build(event, **kwargs):
        built_with.append(kwargs["active_manager"])
        kwargs["output_path"].write_bytes(b"generated")

    runtime._build_event_clip = build
    event = {"id": 120, "camera_id": "gate", "created_at": "1970-01-01T00:02:00+00:00"}
    pending = runtime._ensure_event_clip(event, before=0, after=120, active_manager=planning, defer_build=True)
    assert isinstance(pending, PendingEventClip) and built_with == []
    # A configuration save replaced the generation before the transcode ran.
    current["manager"] = SimpleNamespace(recorder=None, media_sessions=None)
    path = pending.build()
    assert path == pending.path and path.read_bytes() == b"generated"
    assert built_with == [planning]
    # A clip that already exists is returned directly, with nothing deferred.
    assert runtime._ensure_event_clip(event, before=0, after=120, active_manager=planning, defer_build=True) == path
