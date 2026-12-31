from pathlib import Path
from types import SimpleNamespace

from survng.app.incident_presenter import _event_row, _incident_row
from survng.app.recording_routes import RecordingRouteDependencies, create_recording_router


class _Recorder:
    def recording_availability_between(self, *_args, **_kwargs):
        return {
            "ranges": [{"start_epoch": 100.0, "end_epoch": 200.0}],
            "segment_count": 1,
        }


class _Events:
    def scene_incident(self, *, event_id):
        assert event_id == 7
        return {**_incident_row("gate", [_event_row(event) for event in self.for_camera_range()]),
                "id": "scene-gate", "incident_id": "scene-gate"}

    def for_camera_range(self, *_args, **_kwargs):
        return [{
            "id": 7,
            "camera_id": "gate",
            "kind": "object",
            "created_at": "1970-01-01T00:02:30+00:00",
            "snapshot_path": "snapshot.jpg",
            "recording_path": "",
            "objects_json": (
                '[{"label":"person","confidence":0.93,'
                '"incident_eligible":true}]'
            ),
        }]


class _Faces:
    def for_event_ids(self, event_ids):
        assert event_ids == [7]
        return [{
            "observation_id": 91,
            "event_id": 7,
            "person_id": 3,
            "candidate_person_id": None,
            "person_name": "Steve",
            "candidate_person_name": None,
            "match_confidence": 1.0,
            "candidate_confidence": None,
            "consensus": {"candidate_count": 3, "agreement_count": 3},
        }]


class _Manager:
    def __init__(self):
        self.recorder = _Recorder()
        self.events = _Events()
        self.faces = _Faces()
        self.config = SimpleNamespace(cameras=[])

    def camera(self, camera_id):
        return object() if camera_id == "gate" else None

    def face_identity_observations(self, event_ids):
        return self.faces.for_event_ids(event_ids)


def _dependencies(manager):
    return RecordingRouteDependencies(
        get_manager=lambda: manager,
        get_config=lambda: SimpleNamespace(cameras=[]),
        get_media_exports=lambda: SimpleNamespace(),
        public_url=lambda value: value,
        recording_rows=lambda *_args, **_kwargs: [],
        recording_day_rows=lambda *_args, **_kwargs: [],
        recording_preview_path=lambda *_args, **_kwargs: Path("preview.jpg"),
        recording_preview_timestamp=lambda _path: (None, "requested_offset"),
        recording_segment_path=lambda *_args, **_kwargs: Path("segment.mp4"),
        recording_day_fmp4_paths=lambda *_args, **_kwargs: (
            Path("init.mp4"), Path("media.m4s")
        ),
        recording_file_response=lambda *_args, **_kwargs: None,
        event_clip_window=lambda *_args: (5.0, 5.0),
        ensure_event_clip=lambda *_args, **_kwargs: Path("clip.mp4"),
    )


def test_recording_day_incident_preserves_projected_identity():
    manager = _Manager()
    bundle = create_recording_router(_dependencies(manager))

    payload = bundle.handlers["recording_day"](
        "gate",
        100.0,
        200.0,
        "main",
    )

    assert len(payload["incidents"]) == 1
    incident = payload["incidents"][0]
    assert incident["incident_id"] == "scene-gate"
    assert incident["identities"][0]["name"] == "Steve"
    assert incident["identities"][0]["status"] == "confirmed"
    assert incident["primary_identity"]["name"] == "Steve"
    assert "faces" not in incident


def test_recording_day_can_skip_identity_hydration_for_timeline():
    manager = _Manager()
    bundle = create_recording_router(_dependencies(manager))

    payload = bundle.handlers["recording_day"](
        "gate",
        100.0,
        200.0,
        "main",
        include_identities=False,
    )

    assert len(payload["incidents"]) == 1
    assert "identities" not in payload["incidents"][0]


def test_compact_day_batches_camera_lanes_and_preserves_legacy_details(tmp_path):
    import json
    from datetime import datetime, timezone
    from unittest.mock import patch

    from survng.app.events import EventStore

    manager = _Manager()
    manager.config.cameras = [SimpleNamespace(id=name, name=name) for name in ("gate", "yard")]
    store = manager.events = EventStore(tmp_path)
    bundle = create_recording_router(_dependencies(manager))
    base = 1780000000

    def add(seconds, camera="gate", label="person"):
        return store.add_event(
            camera, "motion", created_at=datetime.fromtimestamp(base + seconds, timezone.utc).isoformat(),
            snapshot_path=f"snapshots/{camera}/{seconds}.jpg",
            objects_json=json.dumps([{"label": label, "confidence": .8, "temporal_observations": 5,
                                      "box": {"x1": 10, "x2": 50, "y1": 5, "y2": 60}}]),
        )

    first = add(-2)
    add(2)
    other = add(10, "yard", "car")
    a = store.scene_incident(event_id=first["id"])
    b = store.scene_incident(event_id=other["id"])
    store.correct_scene_incident(a["id"], a["revision"], {
        "operation": "merge", "incident_ids": [b["id"]], "expected_revisions": {b["id"]: b["revision"]},
    })
    for t in range(300, 1500, 300):
        add(t)
    hidden = add(1800)
    with store._connect() as conn:
        conn.execute("update scene_incidents set state='unconfirmed' where id=?",
                     (store.scene_incident(event_id=hidden["id"])["id"],))

    for route, args in (("recording_day", ("gate",)), ("recording_grid_day", ())):
        get = bundle.handlers[route]
        legacy = get(*args, base, base + 2000, include_identities=False)
        assert len(legacy["incidents"]) == (5 if args else 6)
        with patch.object(store, "_connect", wraps=store._connect) as reads, \
                patch.object(store, "_scene_payload", side_effect=AssertionError("loaded full incident")):
            compact = get(*args, base, base + 2000, include_identities=False, compact=True)
        assert reads.call_count == 1
        assert not compact.get("events")
        assert len(compact["incidents"]) == len(legacy["incidents"])
        for row, old in zip(compact["incidents"], legacy["incidents"], strict=True):
            for key in ("id", "camera_id", "start_epoch", "last_epoch", "labels", "has_objects",
                        "representative_event_id", "snapshot_path", "snapshot_url", "evidence_revision"):
                assert row.get(key) == old.get(key), key
            assert "scene_objects" not in row and "activity" not in row
            if args:
                assert row["events"] == [{"id": event["id"]} for event in old["events"]]
        assert min(i["start_epoch"] for i in compact["incidents"]) == base - 2
