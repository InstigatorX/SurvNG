"""Decode ONVIF messages without consulting mutable camera or transport state."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from xml.etree import ElementTree

from .motion_topics import FIELD_DETECTOR_TOPIC, normalize_motion_topic


@dataclass(frozen=True, slots=True)
class _RawOnvifNotification:
    topic: str
    normalized_topic: str
    message_xml: str
    simple_items: tuple[tuple[str, str], ...]
    dialect: str = ""
    operation: str = ""
    source: tuple[tuple[str, str], ...] = ()
    data: tuple[tuple[str, str], ...] = ()
    key: tuple[tuple[str, str], ...] = ()
    # Server arrival metadata is independent of vendor payload equality.
    admission: int | None = field(default=None, compare=False, repr=False)
    receipt: tuple[datetime, float] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class CameraEvent:
    camera_id: str
    transport: str
    generation: int
    received_at: datetime
    received_monotonic: float
    camera_timestamp: datetime | None
    notice: _RawOnvifNotification


class NotificationDecoder:
    """The raw message takes precedence over an incomplete Zeep representation."""

    def normalize_event(
        self, camera_id: str, transport: str, generation: int,
        parsed: Any, raw: _RawOnvifNotification | None,
    ) -> CameraEvent:
        if raw is None:
            raw = self._parsed_field_notification(parsed)
        if raw is None:
            topic, message = self._extract_event(parsed)
            raw = _RawOnvifNotification(topic, self._normalized_topic(topic), message, ())
        received_at, received_monotonic = raw.receipt or (datetime.now(timezone.utc), time.monotonic())
        return CameraEvent(
            camera_id, transport, generation, received_at, received_monotonic,
            self._event_time(parsed, raw.message_xml), raw,
        )

    def _event_time(self, notification: Any, message: str) -> datetime | None:
        for name in ("UtcTime", "utcTime", "timestamp", "Timestamp"):
            value = getattr(notification, name, None)
            parsed = self._parse_event_time(value)
            if parsed is not None:
                return parsed

        match = re.search(
            r"\b(20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b",
            message,
        )
        if match:
            return self._parse_event_time(match.group(1))
        return None

    def _parse_event_time(self, value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _notification_inputs(
        parsed_notifications: list[Any],
        raw_notifications: list[_RawOnvifNotification],
    ) -> list[tuple[Any | None, _RawOnvifNotification | None]]:
        if raw_notifications:
            return [(None, raw) for raw in raw_notifications]
        return [(parsed, None) for parsed in parsed_notifications]

    @staticmethod
    def _normalized_topic(topic: str) -> str:
        return normalize_motion_topic(topic)

    @staticmethod
    def _xml_local_name(tag: str) -> str:
        return str(tag).rsplit("}", 1)[-1]

    @staticmethod
    def _stringify_xml_static(element: Any) -> str:
        try:
            from lxml import etree

            return etree.tostring(element, encoding="unicode")
        except Exception:
            try:
                return ElementTree.tostring(element, encoding="unicode")
            except Exception:
                return str(element)

    @classmethod
    def _raw_pullmessages_notifications(
        cls, raw_xml: str
    ) -> list[_RawOnvifNotification]:
        if not raw_xml:
            return []
        try:
            root = ElementTree.fromstring(raw_xml)
        except ElementTree.ParseError:
            return []
        notifications: list[_RawOnvifNotification] = []
        for notification in root.iter():
            if cls._xml_local_name(notification.tag) != "NotificationMessage":
                continue
            notifications.append(cls._raw_notification(notification))
        return notifications

    @classmethod
    def _raw_notification(cls, notification: Any) -> _RawOnvifNotification:
        topic_element = next(
            (
                child for child in notification
                if cls._xml_local_name(child.tag) == "Topic"
            ),
            None,
        )
        message_element = next(
            (
                child for child in notification
                if cls._xml_local_name(child.tag) == "Message"
            ),
            None,
        )
        topic = str(topic_element.text or "").strip() if topic_element is not None else ""
        dialect = topic_element.get("Dialect", "") if topic_element is not None else ""
        return cls._message_notification(topic, message_element, dialect)

    @classmethod
    def _parsed_field_notification(cls, parsed: Any) -> _RawOnvifNotification | None:
        # When PullMessages capture is unavailable Zeep can lose the mixed
        # text of Topic, but its xsd:any element still belongs to the original
        # NotificationMessage. Use that sibling Topic and the same XML decoder.
        message = getattr(parsed, "Message", None)
        element = getattr(message, "_value_1", message)
        if hasattr(element, "getparent"):
            wrapper = element.getparent()
            holder = wrapper.getparent() if wrapper is not None else None
            if holder is not None and cls._xml_local_name(holder.tag) == "NotificationMessage":
                notice = cls._raw_notification(holder)
                return notice if notice.normalized_topic == FIELD_DETECTOR_TOPIC else None

        topic = str(getattr(parsed, "Topic", ""))
        if cls._normalized_topic(topic) != FIELD_DETECTOR_TOPIC:
            return None
        if isinstance(element, str):
            try:
                element = ElementTree.fromstring(element)
            except ElementTree.ParseError:
                return None
        if not ElementTree.iselement(element):
            return None
        return cls._message_notification(topic, element)

    @classmethod
    def _message_notification(
        cls, topic: str, message_element: Any, dialect: str = "",
    ) -> _RawOnvifNotification:
        message_xml = (
            cls._stringify_xml_static(message_element)
            if message_element is not None
            else ""
        )
        simple_items = tuple(
            (
                str(item.attrib.get("Name") or "").strip().lower(),
                str(item.attrib.get("Value") or "").strip().lower(),
            )
            for item in message_element.iter()
            if cls._xml_local_name(item.tag) == "SimpleItem"
            and str(item.attrib.get("Name") or "").strip()
        ) if message_element is not None else ()
        def fields(group: str) -> tuple[tuple[str, str], ...]:
            if message_element is None:
                return ()
            return tuple(
                (item.get("Name", ""), item.get("Value", ""))
                for section in message_element.iter()
                if cls._xml_local_name(section.tag) == group
                for item in section
                if cls._xml_local_name(item.tag) == "SimpleItem"
            )

        return _RawOnvifNotification(
            dialect=dialect,
            operation=next((
                element.get("PropertyOperation", "") for element in message_element.iter()
                if "PropertyOperation" in element.attrib
            ), "") if message_element is not None else "",
            source=fields("Source"),
            key=fields("Key"),
            data=fields("Data"),
            topic=topic,
            normalized_topic=cls._normalized_topic(topic),
            message_xml=message_xml,
            simple_items=simple_items,
        )

    def _extract_event(
        self,
        notification: Any,
        raw_notification: _RawOnvifNotification | None = None,
    ) -> tuple[str, str]:
        if raw_notification is not None:
            return raw_notification.topic, raw_notification.message_xml
        topic = str(getattr(notification, "Topic", ""))
        message = self._stringify_message(getattr(notification, "Message", ""))
        return topic, message

    def _stringify_message(self, message: Any) -> str:
        if message is None:
            return ""
        if isinstance(message, str):
            return message
        parts: list[str] = [str(message)]
        value = getattr(message, "_value_1", None)
        if value is not None:
            parts.append(self._stringify_xml(value))
        for name in ("Message", "Data", "Source", "Key"):
            value = getattr(message, name, None)
            if value is not None:
                parts.append(str(value))
        return " ".join(part for part in parts if part)

    def _stringify_xml(self, element: Any) -> str:
        return self._stringify_xml_static(element)
