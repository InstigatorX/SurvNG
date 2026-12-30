from __future__ import annotations

import threading
import weakref
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from .camera_semantics import reported_notice_category, reported_notice_state
from .motion_topics import FIELD_DETECTOR_TOPIC
from .onvif_field import FieldUpdate
from .onvif_scheduler import shared_snapshot
from .security import redact_secret_text

MAX_EVENTS = 1000
MAX_XML_CHARACTERS = 16_384

# Object classes come from the shared camera taxonomy (motion_topics and
# camera_semantics), so this page names notices the way SurvNG decides them.
_OBJECT_CLASSES = frozenset({"person", "vehicle", "animal", "face"})
_RULE_CLASSES = frozenset({"person", "vehicle", "animal"})

# Display-only names for well-known ONVIF events that are not object classes.
# They label the inspector; nothing in motion or incident admission reads them.
# A doorbell press is deliberately not a person claim: see classify_topic.
_EVENT_TYPES_BY_TERMINAL = {
    "visitor": "doorbell",  # Reolink doorbell button
    "package": "package",  # Reolink package detection
}
_EVENT_TYPES_BY_PREFIX = (
    ("ruleengine/countaggregation/", "object_count"),
    ("videosource/globalscenechange/", "tamper"),
    ("device/trigger/", "io"),
    ("device/", "device"),
    ("monitoring/", "device"),
)


@dataclass(frozen=True, slots=True)
class OnvifInspectorEvent:
    seq: int
    received_at: str
    event_at: str
    camera_id: str
    topic: str
    normalized_topic: str
    classification: str | None
    active: bool | None
    # What the payload's State/IsMotion/IsInside said, for any topic. Unlike
    # ``active`` it is not a motion start and never drives class state.
    reported_state: bool | None
    # Display-only label for known non-object events (doorbell, package, ...).
    event_type: str | None
    # True when SurvNG recognized this notice as a new doorbell press; False
    # for other notices on a configured doorbell topic; None otherwise.
    doorbell_press: bool | None
    recognized: bool
    changed: bool
    simple_items: tuple[tuple[str, str], ...]
    message_xml: str
    rule_class: str | None = None


class OnvifInspector:
    """In-memory, observational ONVIF event tap.

    This object must never participate in camera control or motion admission.
    It only records already-received notifications for diagnostics.
    """

    def __init__(self, max_events: int = MAX_EVENTS) -> None:
        self._events: deque[OnvifInspectorEvent] = deque(maxlen=max(1, max_events))
        self._topic_states: dict[tuple[str, str], bool] = {}
        # Remember which topic owns each displayed class. A field exit must
        # not clear a newer explicit report from a different detector.
        self._class_states: dict[tuple[str, str], tuple[bool, str, str]] = {}
        self._rule_states: dict[tuple[str, str], tuple[bool, str]] = {}
        self._listeners: dict[str, weakref.ReferenceType[Any]] = {}
        self._retired: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._lock = threading.RLock()

    @staticmethod
    def classify_topic(
        normalized_topic: str,
        message: str = "",
        simple_items: tuple[tuple[str, str], ...] | list[tuple[str, str]] | None = None,
    ) -> str | None:
        topic = str(normalized_topic or "").strip().lower()
        category = reported_notice_category(topic, message, simple_items)
        if category in _OBJECT_CLASSES:
            return category
        terminal = topic.rsplit("/", 1)[-1] if topic else ""
        if "motion" in terminal or topic == FIELD_DETECTOR_TOPIC:
            return "motion"
        return None

    @staticmethod
    def event_type(normalized_topic: str) -> str | None:
        """Name a known event that is not an object class, for display only."""
        topic = str(normalized_topic or "").strip().lower()
        terminal = topic.rsplit("/", 1)[-1] if topic else ""
        if terminal in _EVENT_TYPES_BY_TERMINAL:
            return _EVENT_TYPES_BY_TERMINAL[terminal]
        for prefix, label in _EVENT_TYPES_BY_PREFIX:
            if topic.startswith(prefix):
                return label
        return None

    def register_listener(self, camera_id: str, listener: Any, *, provisional: bool = False) -> None:
        key = str(camera_id)
        if provisional:
            with self._lock:
                ref = self._listeners.get(key)
            owner = ref() if ref else None
            if owner is not None and owner.running:
                return
        with self._lock:
            if not provisional or self._listeners.get(key) is ref:
                self._listeners[key] = weakref.ref(listener)

    def record_retirement(self, camera_id: str, reason: str, counts: dict) -> None:
        # Keep only counters. Never retain the listener, endpoint or credentials.
        with self._lock:
            self._retired.pop(camera_id, None)
            self._retired[camera_id] = {"reason": reason, **counts}
            if len(self._retired) > 256:
                del self._retired[next(iter(self._retired))]

    def record(
        self,
        *,
        camera_id: str,
        topic: str,
        normalized_topic: str,
        active: bool | None,
        simple_items: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
        message_xml: str = "",
        received_at: datetime | None = None,
        event_at: datetime | None = None,
        doorbell_press: bool | None = None,
        field: FieldUpdate | None = None,
    ) -> OnvifInspectorEvent:
        camera_id = str(camera_id)
        topic = redact_secret_text(str(topic or ""))[:1024]
        normalized_topic = str(normalized_topic or "").strip().lower()[:1024]
        raw_items = tuple((str(name), str(value)) for name, value in simple_items)
        rule_class = None
        if field is None:
            classification = self.classify_topic(normalized_topic, str(message_xml or ""), raw_items)
        else:
            classification = field.category or "motion"
            if field.category is None and field.rule in _RULE_CLASSES:
                rule_class = field.rule
        reported_state = reported_notice_state(str(message_xml or ""), raw_items)
        event_type = None if classification else self.event_type(normalized_topic)
        received = received_at or datetime.now(timezone.utc)
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        received = received.astimezone(timezone.utc)

        event_time = ""
        if event_at is not None:
            if event_at.tzinfo is None:
                event_at = event_at.replace(tzinfo=timezone.utc)
            event_time = event_at.astimezone(timezone.utc).isoformat()

        items = tuple(
            (
                redact_secret_text(str(name))[:256],
                redact_secret_text(str(value))[:1024],
            )
            for name, value in simple_items
        )
        safe_xml = redact_secret_text(str(message_xml or ""))[:MAX_XML_CHARACTERS]

        key = (camera_id, normalized_topic)
        stamp = received.isoformat()
        with self._lock:
            previous = self._topic_states.get(key)
            # The event describes one object. Camera state spans all occupants.
            current = field.occupied if field else active
            changed = (current is not None and previous != current) or doorbell_press is True
            if current is not None:
                self._topic_states[key] = current
            if field is not None:
                changed = changed or field.changed
                self._class_states[(camera_id, "motion")] = (field.occupied, stamp, normalized_topic)
                for category in _OBJECT_CLASSES:
                    class_key = (camera_id, category)
                    prior = self._class_states.get(class_key)
                    occupied = category in field.active_classes
                    # The field can become empty even if a new subscription
                    # no longer knows the ObjectType of the departing ID.
                    reported = category == field.category and (active or prior is None)
                    field_changed = prior and prior[2] == normalized_topic and prior[0] != occupied
                    if reported or field_changed:
                        self._class_states[class_key] = (occupied, stamp, normalized_topic)
                        changed = changed or prior is None or prior[0] != occupied
                for rule in _RULE_CLASSES:
                    rule_key = (camera_id, rule)
                    last = self._rule_states.get(rule_key)
                    occupied = rule in field.active_rules
                    if (last is None and rule == rule_class) or (last and last[0] != occupied):
                        self._rule_states[rule_key] = (occupied, stamp)
                        changed = True
            elif classification is not None and active is not None:
                self._class_states[(camera_id, classification)] = (active, stamp, normalized_topic)

            self._seq += 1
            event = OnvifInspectorEvent(
                seq=self._seq,
                received_at=stamp,
                event_at=event_time,
                camera_id=camera_id,
                topic=topic,
                normalized_topic=normalized_topic,
                classification=classification,
                active=active,
                reported_state=reported_state,
                event_type=event_type,
                doorbell_press=doorbell_press,
                recognized=active is not None or doorbell_press is not None,
                changed=changed,
                simple_items=items,
                message_xml=safe_xml,
                rule_class=rule_class,
            )
            self._events.append(event)
            return event

    def events_after(
        self,
        after: int = 0,
        *,
        camera: str = "",
        recognized_only: bool = False,
        changes_only: bool = False,
        limit: int = 250,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            events = list(self._events)
            next_seq = self._seq

        filtered = [
            event
            for event in events
            if event.seq > after
            and (not camera or event.camera_id == camera)
            and (not recognized_only or event.recognized)
            and (not changes_only or event.changed)
        ]
        filtered = filtered[-limit:]
        return {
            "next": next_seq,
            "events": [self._event_dict(event) for event in filtered],
        }

    @staticmethod
    def _event_dict(event: OnvifInspectorEvent) -> dict[str, Any]:
        payload = asdict(event)
        payload["simple_items"] = [
            {"name": name, "value": value}
            for name, value in event.simple_items
        ]
        return payload

    def state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            listener_refs = dict(self._listeners)
            retired = dict(self._retired)
            class_states = dict(self._class_states)
            rule_states = dict(self._rule_states)
            topic_states = dict(self._topic_states)
            seq = self._seq

        cameras: dict[str, Any] = {}
        camera_ids = set(listener_refs)
        camera_ids.update(camera for camera, _ in class_states)
        camera_ids.update(camera for camera, _ in topic_states)

        for camera_id in sorted(camera_ids):
            listener = listener_refs.get(camera_id)
            instance = listener() if listener is not None else None

            classes = {}
            for (candidate_camera, classification), (active, changed_at, _) in class_states.items():
                if candidate_camera == camera_id:
                    classes[classification] = {
                        "active": active,
                        "changed_at": changed_at,
                    }

            topics = {}
            for (candidate_camera, topic), active in topic_states.items():
                if candidate_camera == camera_id:
                    topics[topic] = active

            listener_state: dict[str, Any] = {
                "registered": instance is not None,
                "running": False,
                "connected": False,
            }
            if instance is not None:
                generation = getattr(instance, "listener_generation", None)
                onvif = getattr(getattr(instance, "camera", None), "onvif", None)
                if getattr(onvif, "transport", None) == "push":
                    listener_state["push_delivery_state"] = getattr(instance, "push_delivery_state", "down")
                listener_state.update(
                    {
                        "transport": getattr(onvif, "transport", "pullpoint"),
                        "running": bool(getattr(instance, "running", False)),
                        "connected": bool(getattr(instance, "connected", False)),
                        "last_event_at": str(getattr(instance, "last_event_at", "") or ""),
                        "last_camera_event_at": str(
                            getattr(instance, "last_camera_event_at", "") or ""
                        ),
                        "last_motion_event_at": str(
                            getattr(instance, "last_motion_event_at", "") or ""
                        ),
                        "last_topic": str(getattr(instance, "last_topic", "") or ""),
                        "last_error": str(getattr(instance, "last_error", "") or ""),
                        "last_poll_error": str(
                            getattr(instance, "last_poll_error", "") or ""
                        ),
                        "subscription_termination_time": str(
                            getattr(instance, "subscription_termination_time", "") or ""
                        ),
                        "subscription_lifetime_seconds": getattr(
                            instance, "subscription_lifetime_seconds", None
                        ),
                        "notifications_received": int(
                            getattr(instance, "notifications_received", 0) or 0
                        ),
                        "motion_events_received": int(
                            getattr(instance, "motion_events_received", 0) or 0
                        ),
                        "inactive_motion_events": int(
                            getattr(instance, "inactive_motion_events", 0) or 0
                        ),
                        "unrecognized_notifications": int(
                            getattr(instance, "unrecognized_notifications", 0) or 0
                        ),
                        "renewal_attempts": int(
                            getattr(instance, "renewal_attempts", 0) or 0
                        ),
                        "renewals": int(getattr(instance, "renewals", 0) or 0),
                        "renewal_errors": int(
                            getattr(instance, "renewal_errors", 0) or 0
                        ),
                        "resubscriptions": int(
                            getattr(instance, "resubscriptions", 0) or 0
                        ),
                        "poll_timeouts": int(
                            getattr(instance, "poll_timeouts", 0) or 0
                        ),
                        "poll_errors": int(
                            getattr(instance, "poll_errors", 0) or 0
                        ),
                    }
                )

                diagnostics = getattr(instance, "lease_diagnostics", None)
                if diagnostics is not None:
                    listener_state.update(diagnostics())
                # A sample straddling a restart must not anchor a counter delta.
                listener_state["listener_generation"] = (
                    generation if generation == getattr(instance, "listener_generation", None) else None
                )

            if camera_id in retired:
                listener_state["last_retired_push_flow"] = retired[camera_id].copy()
            cameras[camera_id] = {
                **listener_state,
                "classes": classes,
                "rules": {
                    rule: {"active": active, "changed_at": changed_at}
                    for (camera, rule), (active, changed_at) in rule_states.items()
                    if camera == camera_id
                },
                "topics": topics,
            }

        return {
            "seq": seq,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "cameras": cameras,
            "shared": shared_snapshot(),
        }

    def clear(self) -> dict[str, int]:
        with self._lock:
            count = len(self._events)
            self._events.clear()
            self._retired.clear()
            self._topic_states.clear()
            self._class_states.clear()
            self._rule_states.clear()
            return {"cleared": count, "next": self._seq}


ONVIF_INSPECTOR = OnvifInspector()
