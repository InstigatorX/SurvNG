"""Live zone occupancy for the native Home Assistant sensor.

A completed scene look replaces the camera's occupied zones, including those of
a parked vehicle that is stationary scene context. A failed look does not
change occupancy.
"""

from __future__ import annotations

from typing import Any

from .config import CameraConfig, DetectionZone


def labeled_zone_observations(objects: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return label and zones from detector objects and nested scene observations."""
    found: list[dict[str, Any]] = []
    for item in objects or []:
        if not isinstance(item, dict):
            continue
        if item.get("label"):
            found.append({
                "label": item.get("label"),
                "zones": list(item.get("zones") or []),
            })
        for observation in item.get("observations") or []:
            if not isinstance(observation, dict):
                continue
            payload = observation.get("payload", observation)
            if isinstance(payload, dict) and payload.get("label"):
                found.append({
                    "label": payload.get("label"),
                    "zones": list(payload.get("zones") or []),
                })
    return found


def _zone_config(zone: DetectionZone | dict[str, Any]) -> tuple[str, bool, str, set[str]]:
    if isinstance(zone, DetectionZone):
        name = zone.name
        enabled = bool(zone.enabled)
        behavior = zone.behavior
        classes = zone.object_classes
    else:
        name = str(zone.get("name") or "")
        enabled = zone.get("enabled") is not False
        behavior = str(zone.get("behavior") or "incident")
        classes = zone.get("object_classes") or []
    allowed = {str(label).strip().lower() for label in classes if str(label).strip()}
    return name.strip(), enabled, behavior, allowed


def zone_entries(
    zones: list[DetectionZone] | list[dict[str, Any]],
    objects: list[dict[str, Any]],
) -> dict[str, frozenset[str]]:
    """Occupied incident zones. Class filters apply; the notification switch does not."""
    occupied: dict[str, set[str]] = {}
    for zone in zones:
        name, enabled, behavior, allowed = _zone_config(zone)
        if not name or not enabled or behavior != "incident":
            continue
        labels: set[str] = set()
        for item in objects:
            if not isinstance(item, dict) or name not in (item.get("zones") or []):
                continue
            label = str(item.get("label") or "").strip()
            if not label:
                continue
            if allowed and label.lower() not in allowed:
                continue
            labels.add(label)
        if labels:
            occupied[name] = labels
    return {name: frozenset(labels) for name, labels in occupied.items()}


# A discovery frame is often still "pending": the scene was sampled, and an
# incident has not been decided. "unsupported" means the look finished and
# found no activity, so it must not replace occupancy. "incomplete" never saw
# enough of the scene to publish or clear.
OCCUPANCY_LOOK_VERDICTS = frozenset({"", "pending", "supported"})


def scene_look_publishes(verdict: str | None, *, detection_completed: bool) -> bool:
    """True when a scene sample may replace the camera's occupied zones."""
    if not detection_completed:
        return False
    return str(verdict or "") in OCCUPANCY_LOOK_VERDICTS


def zone_occupancy_snapshot(
    camera: CameraConfig,
    payload: dict[str, Any],
    *,
    fail_safe_seconds: float,
) -> dict[str, Any]:
    """The occupied zones one completed scene look shows."""
    occupied = zone_entries(camera.zones, list(payload.get("objects") or []))
    return {
        "camera_id": camera.id,
        "timestamp": payload.get("timestamp"),
        "fail_safe_seconds": fail_safe_seconds,
        "zones": [
            {"zone": zone, "classes": sorted(labels)}
            for zone, labels in sorted(occupied.items())
        ],
    }
