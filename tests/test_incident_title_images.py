import threading
from types import SimpleNamespace

import cv2
import numpy as np

from survng.app.config import AuditAiConfig
from survng.app.incident_queries import IncidentQueryDependencies, IncidentQueryService, create_incident_query_router
from survng.app.incident_title_images import IncidentEvidenceLoader, MAX_FILE_ATTEMPTS, cross_camera_frames, incident_title_images


def _write_snapshot(path, shade):
    assert cv2.imwrite(str(path), np.full((900, 1500, 3), shade, dtype=np.uint8))


def test_title_route_loads_complementary_retained_frames_outside_provider_lock(tmp_path, monkeypatch):
    _write_snapshot(tmp_path / "match.jpg", 45)
    _write_snapshot(tmp_path / "cover.jpg", 30)
    _write_snapshot(tmp_path / "door.jpg", 60)
    _write_snapshot(tmp_path / "late.jpg", 90)
    lock = threading.RLock()
    incident = {
        "incident_id": "scene", "start_epoch": 100, "snapshot_observation_id": "cover",
        "scene_objects": [{"observations": [
            {"id": "cover", "camera_id": "drive", "captured_at": 110, "snapshot_available": True},
            {"id": "duplicate", "camera_id": "drive", "captured_at": 111, "snapshot_available": True},
        ]}],
        "evidence_images": [{"id": "gallery-1", "camera_id": "door", "captured_epoch": 109}],
        "events": [{"id": 2, "camera_id": "door", "snapshot_path": "available", "snapshot_captured_at": 125}],
    }
    manager = SimpleNamespace(
        storage_dir=tmp_path, media_storage=None,
        config=SimpleNamespace(audit_ai=AuditAiConfig(enabled=True, incident_titles_enabled=True), cameras=[
            SimpleNamespace(id="drive", name="Driveway"), SimpleNamespace(id="door", name="Front door"),
            SimpleNamespace(id="gate", name="Gate")]),
        events=SimpleNamespace(scene_incident=lambda _: incident,
                               scene_incident_version=lambda key: {"id": key, "revision": 1},
                               incident_ai_artifact=lambda *args: None,
                               scene_observation=lambda _: {"snapshot_path": "cover.jpg"},
                               scene_evidence_image=lambda _: {"snapshot_path": "door.jpg"},
                               get=lambda key: ({"camera_id": "gate", "created_at": 97, "snapshot_path": "match.jpg"} if key == 42
                                                else {"snapshot_path": "late.jpg"})),
    )
    trace = {"anchor_event_id": 2, "anchor_camera_id": "door", "matches": [
        {"event_id": 42, "camera_id": "gate", "match_strength": "appearance_similarity", "appearance_similarity": .81,
         "confidence": .81, "reasons": ["private face name"], "start_at": "private absolute time"},
    ]}
    monkeypatch.setattr(IncidentQueryService, "cross_camera_trace", lambda *args, **kwargs: trace)

    def title(self, scene, config, names, *, load_images, save_ready):
        assert not lock._is_owned()
        frames = load_images()
        candidate = {"camera": "Gate", "second": -3, "approximate_time": True, "relation": "cross_camera_candidate",
                     "match_strength": "appearance_similarity", "similarity": .81,
                     "match_scope": "related_incident", "frame_role": "representative_event_cover"}
        assert load_images.cross_camera_available
        assert load_images.cross_camera_context == [candidate]
        assert [metadata for metadata, _ in frames] == [candidate,
            {"camera": "Front door", "second": 9}, {"camera": "Driveway", "second": 10},
            {"camera": "Front door", "second": 25}]
        for (_, jpeg), expected in zip(frames, [45, 60, 30, 90], strict=True):
            assert jpeg.startswith(b"\xff\xd8")
            pixels = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            assert max(pixels.shape[:2]) == 1280
            assert pixels[0, 0, 0] == expected
        return {"status": "skipped"}

    monkeypatch.setattr("survng.app.incident_queries.IncidentTitleGenerator.title", title)
    bundle = create_incident_query_router(IncidentQueryDependencies(lambda: manager, lock), IncidentQueryService())
    route = next(item.endpoint for item in bundle.router.routes if item.path == "/api/incidents/{incident_id}/title")
    assert route("scene") == {"status": "skipped"}


def test_title_frames_keep_temporal_spread_and_camera_diversity(tmp_path):
    for second in range(10):
        _write_snapshot(tmp_path / f"{second}.jpg", second)
    frames = [{"id": f"gallery-{second}", "camera_id": "b" if second == 2 else "a", "captured_epoch": 100 + second}
              for second in range(10)]
    images = incident_title_images({"start_epoch": 100, "evidence_images": frames}, {"a": "A", "b": "B"},
                                  lambda frame: tmp_path / f"{int(frame.epoch - 100)}.jpg")
    assert [metadata["second"] for metadata, _ in images] == [0, 1, 2, 3, 4, 5, 7, 9]


def test_title_frames_skip_expired_corrupt_and_outside_images(tmp_path):
    from survng.app.incident_title_images import title_frame_path

    storage = tmp_path / "media"
    storage.mkdir()
    _write_snapshot(tmp_path / "outside.jpg", 10)
    (storage / "snapshot.jpg").symlink_to(tmp_path / "outside.jpg")
    (storage / "corrupt.jpg").write_bytes(b"not a picture")
    manager = SimpleNamespace(storage_dir=storage, media_storage=None,
                              events=SimpleNamespace(get=lambda event_id: {"snapshot_path":
                                  {1: "snapshot.jpg", 2: "corrupt.jpg", 3: "expired.jpg"}[event_id]}))
    events = [{"id": key, "camera_id": "door", "created_at": 100 + key, "snapshot_path": "available"}
              for key in [1, 2, 3]]
    assert incident_title_images({"events": events}, {}, lambda frame: title_frame_path(manager, frame)) == []


def test_expired_cluster_cannot_hide_retained_frames(tmp_path):
    _write_snapshot(tmp_path / "valid.jpg", 90)
    _write_snapshot(tmp_path / "cover.jpg", 30)
    # All references are one source on one camera. Without a cover the oldest
    # cluster is expired; with a readable cover the furthest cluster is expired.
    for cover_available in [False, True]:
        observations = [{"camera_id": "c", "snapshot_available": True, "id": str(second),
                         "captured_at": 100 + second} for second in range(41)]
        valid_second = 20 if cover_available else 40
        incident = {"scene_objects": [{"observations": observations}], "start_epoch": 100,
                    "snapshot_observation_id": "0"}
        attempts = []

        def locate(frame):
            attempts.append(frame.key)
            if frame.key == str(valid_second):
                return tmp_path / "valid.jpg"
            if frame.key == "0" and cover_available:
                return tmp_path / "cover.jpg"
            raise FileNotFoundError

        images = incident_title_images(incident, {}, locate)
        assert [meta["second"] for meta, _ in images] == ([0, 20] if cover_available else [40])
        assert len(attempts) <= MAX_FILE_ATTEMPTS


def test_gallery_can_supply_an_expired_observation_at_the_same_time(tmp_path):
    _write_snapshot(tmp_path / "valid.jpg", 32)
    incident = {
        "start_epoch": 100, "snapshot_observation_id": "old-0",
        "scene_objects": [{"observations": [
            {"id": f"old-{i}", "camera_id": "a", "captured_at": 100, "snapshot_available": True}
            for i in range(24)]}],
        "evidence_images": [{"id": "gallery-1", "camera_id": "a", "captured_epoch": 100}],
    }
    attempts = []
    def locate(frame):
        attempts.append(frame.key)
        return tmp_path / "valid.jpg" if frame.source == "gallery" else None

    images = incident_title_images(incident, {}, locate)
    assert len(images) == 1 and attempts == ["old-0", "gallery-1"]



def test_cross_camera_context_excludes_weak_same_camera_and_incident_members(tmp_path):
    rows = {j: {"camera_id": "drive" if j == 2 else f"camera-{j}", "created_at": 100 + j,
                "snapshot_path": f"{j}.jpg"} for j in range(1, 10)}
    trace = {"anchor_camera_id": "drive", "matches": [
        {"event_id": j, "match_strength": "context_candidate" if j == 3 else "appearance_similarity", "confidence": 1/j}
        for j in rows
    ]}
    incident = {"event_ids": [1], "start_epoch": 100, "evidence_images": [
        {"id": f"gallery-{j}", "camera_id": "drive", "captured_epoch": 100 + j} for j in range(9)]}
    candidates = cross_camera_frames(incident, trace, rows.get)
    assert [frame.key for frame in candidates] == [4, 5, 6, 7, 8, 9]
    for j in range(9):
        _write_snapshot(tmp_path / f"gallery-{j}.jpg", 10 + j)
    # First two strong matches have no readable picture. Preserve space for the next two.
    for j in [6, 7]:
        _write_snapshot(tmp_path / f"{j}.jpg", 20 + j)
    images = incident_title_images(incident, {}, lambda f: tmp_path / f"{f.key}.jpg", cross_camera=candidates)
    assert len(images) == 8
    assert [meta["second"] for meta, _ in images if meta.get("relation")] == [6, 7]
    for j in [6, 7]:
        (tmp_path / f"{j}.jpg").unlink()
    frames = incident_title_images(incident, {}, lambda f: tmp_path / f"{f.key}.jpg", cross_camera=candidates)
    assert len(frames) == 8 and all("relation" not in meta for meta, _ in frames)

def test_unavailable_trace_preserves_primary_frames_and_differs_from_empty_trace(tmp_path):
    from fastapi import HTTPException

    incident = {"start_epoch": 100, "evidence_images": [{"id": "g", "camera_id": "drive", "captured_epoch": 102}]}
    _write_snapshot(tmp_path / "local.jpg", 10)
    def busy():
        raise HTTPException(503, detail="Trace busy")
    loader = IncidentEvidenceLoader(incident, {"drive": "Drive"}, lambda _: tmp_path / "local.jpg", busy)
    assert [meta for meta, _ in loader()] == [{"camera": "Drive", "second": 2}]
    assert loader.cross_camera_available is False and loader.cross_camera_context == []
    loader.trace_frames = lambda: []
    assert len(loader()) == 1 and loader.cross_camera_available is True and loader.cross_camera_context == []
