"""Canonical incident revisions are the sole notification membership source."""
import json
import threading
import time
from copy import deepcopy
from unittest.mock import Mock, patch

from survng.app.incident_lifecycle import CanonicalIncidentLifecycle, IncidentLifecycle


def scene(revision=1):
    return {
        "id": "scene-1", "incident_id": "scene-1", "revision": revision,
        "state": "active", "camera_id": "gate", "camera_ids": ["gate", "drive"],
        "start_at": "2026-09-12T12:00:00+00:00", "end_at": "2026-09-12T12:00:20+00:00",
        "summary": "Two people observed across Gate and Drive.",
        "scene_objects": [
            {"id": "person-1", "label": "person", "confidence": .94},
            {"id": "person-2", "label": "person", "confidence": .75,
             "incident_eligible": False, "zone_admission_reason": "outside_incident_zone"},
        ],
        "episodes": [{"camera_id": "gate"}, {"camera_id": "drive"}],
        "events": [{"id": 80913}, {"id": 80914}],
        "alert_decisions": [{"event_id": 80913, "eligible": True}],
    }


class Scenes:
    def __init__(self, *snapshots):
        self.pending = [dict(incident_id=item["incident_id"], revision=item["revision"], payload=deepcopy(item))
                        for item in snapshots]
        self.current = deepcopy(snapshots[-1]) if snapshots else scene()
        self.acknowledged = []
        self.acknowledged_alerts = []

    def scene_pending_notifications(self):
        return deepcopy(self.pending)

    def settle_scene_incidents(self):
        pass

    def acknowledge_scene_notification(self, incident_id, revision, *, zone_alert_ids=()):
        self.acknowledged.append((incident_id, revision))
        self.acknowledged_alerts.extend(zone_alert_ids)
        self.pending = [item for item in self.pending if (item["incident_id"], item["revision"]) != (incident_id, revision)]

    def list_scene_incident_notifications(self):
        return [deepcopy(self.current)]

    def scene_incident(self, incident_id=None, event_id=None):
        return deepcopy(self.current) if incident_id == self.current["incident_id"] else None


def test_canonical_payload_contains_every_subject_and_camera():
    store = Scenes(scene())
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    assert isinstance(lifecycle, CanonicalIncidentLifecycle)
    assert lifecycle.run_once() == 1
    payload = published[0]
    assert payload["schema_version"] == 3
    assert [item["confidence"] for item in payload["objects"]] == [.94, .75]
    assert payload["camera_ids"] == ["gate", "drive"]
    assert payload["event_ids"] == [80913, 80914]
    assert payload["summary"] == store.current["summary"]
    assert payload["alert_decisions"] == store.current["alert_decisions"]
    assert store.acknowledged == [("scene-1", 1)]


def test_replay_publishes_snapshot_revision_without_substituting_latest_state():
    first, latest = scene(1), scene(2)
    latest["scene_objects"].append({"id": "car-1", "label": "car"})
    store = Scenes(first, latest)
    published = []
    assert IncidentLifecycle(store, published.append).run_once() == 2
    assert [item["revision"] for item in published] == [1, 2]
    assert [len(item["objects"]) for item in published] == [2, 3]


def test_publication_failure_stops_ordered_replay_and_retries_after_restart():
    store = Scenes(scene(1), scene(2))
    failed = IncidentLifecycle(store, Mock(side_effect=RuntimeError("offline")))
    assert failed.run_once() == 0
    assert not store.acknowledged
    failed.close()
    published = []
    restored = IncidentLifecycle(store, published.append)
    restored.start()
    try:
        assert [item["revision"] for item in published] == [1, 2]
        assert not store.pending
    finally:
        restored.close()


def test_acknowledgement_failure_permits_at_least_once_delivery():
    store = Scenes({**scene(), "zone_alerts": [{"alert_id": "gate-drive-car"}]})
    acknowledge = store.acknowledge_scene_notification
    store.acknowledge_scene_notification = Mock(side_effect=RuntimeError("db unavailable"))
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    assert lifecycle.run_once() == 0
    assert len(store.pending) == 1
    store.acknowledge_scene_notification = acknowledge
    assert lifecycle.run_once() == 1
    assert [(item["incident_id"], item["revision"]) for item in published] == [("scene-1", 1)] * 2
    assert [item["zone_alerts"][0]["alert_id"] for item in published] == ["gate-drive-car"] * 2
    assert store.acknowledged_alerts == ["gate-drive-car"]


def test_invalid_snapshot_revision_is_not_published_or_acknowledged():
    store = Scenes(scene())
    store.pending[0]["payload"]["revision"] = 2
    publish = Mock()
    assert IncidentLifecycle(store, publish).run_once() == 0
    publish.assert_not_called()
    assert not store.acknowledged


def test_reads_return_detached_canonical_state_without_notifying():
    store = Scenes()
    publish = Mock()
    lifecycle = IncidentLifecycle(store, publish)
    returned = lifecycle.snapshot()[0]
    returned["objects"].clear()
    assert len(lifecycle.get("scene-1")["objects"]) == 2
    assert lifecycle.get("missing") is None
    publish.assert_not_called()


def test_wakeup_never_changes_membership_or_completes_incident_on_close():
    store = Scenes()
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    lifecycle.start()
    try:
        lifecycle.track_incident({"id": 999, "camera_id": "new-camera"}, "New Camera", allow_new=True)
        assert lifecycle.snapshot()[0]["event_ids"] == [80913, 80914]
        assert not published
    finally:
        lifecycle.close()
    assert store.current["state"] == "active"
    lifecycle.track_incident({"id": 1000}, allow_new=False)
    assert not published


def test_isolated_publication_replays_exact_snapshot_and_keeps_later_revision(tmp_path):
    from survng.app.events import EventStore
    from survng.app.incident_payload import canonical_incident_payload
    from survng.app.incident_reader import IncidentNotificationReader

    store = EventStore(tmp_path)
    for camera in ("drive", "gate"):
        store.add_event(camera, "motion", objects_json=json.dumps([
            {"label": "person", "confidence": .9, "box": {"x1": 1, "y1": 2, "x2": 10, "y2": 20}},
        ]))
    first, second = store.scene_pending_notifications()
    expected = [canonical_incident_payload(e["payload"]) for e in (first, second)]
    published = []

    def publish(payload):
        published.append(payload)
        if len(published) == 1:
            with store._lock, store._connect() as conn:
                store._scene_changed(conn, first["incident_id"])

    reader = IncidentNotificationReader(store.db_path)
    lifecycle = IncidentLifecycle(store, publish, reader=reader)
    try:
        store.scene_pending_notifications = Mock(side_effect=AssertionError("rendered on manager"))
        assert lifecycle.run_once() == 2
        assert published == expected
        assert lifecycle.run_once() == 1
        assert published[2]["incident_id"] == first["incident_id"]
        assert published[2]["revision"] == first["revision"] + 1
        assert lifecycle.run_once() == 0
    finally:
        lifecycle.close()
    store.scene_pending_notifications.assert_not_called()
    assert not EventStore(tmp_path).scene_pending_notifications()


def _exit_during_snapshot(path, channel):
    channel.recv(1)
    channel.close()


def _stall_during_snapshot(path, channel):
    channel.recv(1)
    channel.sendall((100).to_bytes(8, "big") + b"x")
    time.sleep(30)


def test_reader_exit_then_transport_failure_preserve_zone_alerts_and_order(tmp_path):
    from survng.app.events import EventStore
    from survng.app.incident_reader import IncidentNotificationReader

    store = EventStore(tmp_path)
    for camera in ("entry", "front"):
        store.add_event(camera, "motion")
    first, second = store.scene_pending_notifications()
    episode_id = first["payload"]["episodes"][0]["id"]

    def add_alert(zone):
        with store._lock, store._connect() as conn:
            conn.execute("insert into scene_zone_alerts values(?,?, 'person',?,1,2,1,0)",
                         (episode_id, zone, zone))
            store._scene_changed(conn, first["incident_id"])

    add_alert("driveway")
    # The new marker for the first incident goes behind the second.
    published = []

    def publish(payload):
        published.append((payload["incident_id"], [a["alert_id"] for a in payload.get("zone_alerts", [])]))
        if len(published) == 1:
            raise RuntimeError("transport unavailable")
        if len(published) == 3:
            add_alert("stairs")
            payload["zone_alerts"].clear()

    lifecycle = IncidentLifecycle(store, publish, reader=IncidentNotificationReader(store.db_path))
    try:
        with patch("survng.app.incident_reader._serve", _exit_during_snapshot):
            assert lifecycle.run_once() == 0
        assert not published
        assert lifecycle.run_once() == 0
        assert published == [(second["incident_id"], [])]
        assert lifecycle.run_once() == 2
        assert published[1:] == [(second["incident_id"], []), (first["incident_id"], ["driveway"])]
        assert lifecycle.run_once() == 1
        assert published[-1] == (first["incident_id"], ["stairs"])
        assert not store.scene_pending_notifications()
    finally:
        lifecycle.close()


def test_close_interrupts_partial_snapshot_then_restarts_with_pending_marker(tmp_path):
    from survng.app.events import EventStore
    from survng.app.incident_reader import IncidentNotificationReader

    store = EventStore(tmp_path)
    store.add_event("door", "motion")
    reader = IncidentNotificationReader(store.db_path)
    published = []
    lifecycle = IncidentLifecycle(store, published.append, reader=reader)
    partial = threading.Event()
    receive = reader._receive

    def receiving(size, stop):
        if size == 100:
            partial.set()
        return receive(size, stop)

    with (patch("survng.app.incident_reader._serve", _stall_during_snapshot),
          patch.object(reader, "_receive", receiving)):
        try:
            lifecycle.start()
            assert partial.wait(10)
        finally:
            lifecycle.close()
    assert reader._process is None
    assert not published
    assert len(store.scene_pending_notifications()) == 1
    complete = threading.Event()
    ack = store.acknowledge_scene_notification

    def acknowledged(*args, **kwargs):
        ack(*args, **kwargs)
        complete.set()

    store.acknowledge_scene_notification = acknowledged
    try:
        lifecycle.start()
        assert complete.wait(10)
    finally:
        lifecycle.close()
    assert len(published) == 1
    assert not store.scene_pending_notifications()


def test_two_hot_incidents_each_get_a_turn_even_if_markers_are_replaced(tmp_path):
    from survng.app.events import EventStore
    from survng.app.incident_reader import IncidentNotificationReader

    store = EventStore(tmp_path)
    for camera in ("a", "b"):
        store.add_event(camera, "motion")
    first, second = store.scene_pending_notifications()
    published = []

    def publish(payload):
        published.append((payload["id"], payload["revision"]))
        with store._lock, store._connect() as conn:
            for entry in (first, second):
                store._scene_changed(conn, entry["incident_id"])

    lifecycle = IncidentLifecycle(store, publish, reader=IncidentNotificationReader(store.db_path))
    try:
        assert lifecycle.run_once() == 2
        assert published == [(first["incident_id"], first["revision"]),
                             (second["incident_id"], second["revision"] + 1)]
    finally:
        lifecycle.close()


def test_reader_failures_back_off_despite_event_wakeups_and_recover(tmp_path):
    from survng.app.events import EventStore
    from survng.app.incident_reader import IncidentNotificationReader

    store = EventStore(tmp_path)
    store.add_event("entry", "motion")
    complete = threading.Event()
    reader = IncidentNotificationReader(store.db_path)
    lifecycle = IncidentLifecycle(store, lambda payload: complete.set(), reader=reader)
    start = reader._start
    attempts = []

    def fail_twice():
        attempts.append(time.monotonic())
        if len(attempts) <= 2:
            lifecycle.track_incident({})
            raise OSError("process unavailable")
        start()

    reader._start = fail_twice
    try:
        lifecycle.start()
        assert complete.wait(15)
    finally:
        lifecycle.close()
    assert len(attempts) == 3
    assert attempts[1] - attempts[0] >= .9
    assert attempts[2] - attempts[1] >= 1.9
    assert not store.scene_pending_notifications()


def test_slow_response_is_allowed_to_complete(tmp_path, caplog):
    from survng.app.incident_reader import IncidentNotificationReader

    reader = IncidentNotificationReader(tmp_path)
    reader._channel = Mock()
    reader._channel.recv.side_effect = [TimeoutError, b"ok"]
    with patch("survng.app.incident_reader.time") as clock:
        clock.monotonic.side_effect = [0, 1, 65, 65]
        assert reader._receive(2, threading.Event()) == b"ok"
    assert "still waiting" in caplog.text
