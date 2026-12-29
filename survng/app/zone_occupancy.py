"""Live zone occupancy for the native Home Assistant sensor.

A completed scene look replaces the camera's occupied zones, including those of
a parked vehicle that is stationary scene context. A failed look does not
change occupancy.

A look is one frame, and the detector does not read a parked vehicle the same
way in every frame. A vehicle that has not moved therefore keeps its zone
through a weak, relabelled or missing detection (see ZoneOccupancyBook).
Otherwise the sensor turns off and on again, which reads as a new arrival.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import CameraConfig, DetectionZone
from .object_motion import SAME_SUBJECT_MIN_IOU
from .scene_context_memory import (
    INTERCHANGEABLE_SUBJECT_LABELS,
    Box,
    box_iou,
    normalized_box,
    same_subject_label,
)

# Only vehicles are held. They stand still for hours and keep their shape; a
# person who is no longer seen has usually left, so their zone clears at once.
HELD_LABELS = INTERCHANGEABLE_SUBJECT_LABELS | {"van", "motorcycle"}
# A vehicle seen in one place by at least two looks has parked. Its zone clears
# only when at least this many looks in a row, spanning at least this long,
# show nothing in its place. Looks are 10 s apart while the scene changes and
# a heartbeat (120 s) apart otherwise, so a count alone would let someone
# walking past clear it, and a time alone would let one bad look clear it.
PARKED_MIN_LOOKS = 2
PARKED_ABSENT_LOOKS = 2
PARKED_ABSENT_SECONDS = 60.0
# A verification reports the instant of the look that asked for it, and may
# finish minutes later. An earlier time than this is a clock change.
SAME_LOOK_SECONDS = 0.001
VERIFICATION_MAX_DELAY_SECONDS = 600.0
# Zone settings that decide what occupies a zone. When one changes, a vehicle
# held under the old settings is judged afresh.
_ZONE_RULES = {"name", "enabled", "points", "object_classes", "confidence_threshold",
               "min_depth_m", "max_depth_m", "behavior"}


def _observation(payload: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = {
        "label": payload.get("label"),
        "zones": list(payload.get("zones") or []),
    }
    box = normalized_box(payload)
    if box is not None:
        found["place"] = box
    if payload.get("fast_geometry_untrusted") and not found["zones"]:
        # The live stream is not aligned with the zones, so an empty zone list
        # says nothing about where this object is.
        found["zones_unknown"] = True
    return found


def labeled_zone_observations(objects: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return label, zones and place of detector objects and nested scene observations."""
    found: list[dict[str, Any]] = []
    for item in objects or []:
        if not isinstance(item, dict):
            continue
        if item.get("label"):
            found.append(_observation(item))
        for observation in item.get("observations") or []:
            if not isinstance(observation, dict):
                continue
            payload = observation.get("payload", observation)
            if isinstance(payload, dict) and payload.get("label"):
                found.append(_observation(payload))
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


def _label(item: dict[str, Any]) -> str:
    return str(item.get("label") or "").strip().lower()


def _observed_epoch(payload: dict[str, Any]) -> float | None:
    try:
        observed = datetime.fromisoformat(str(payload.get("timestamp") or ""))
    except ValueError:
        return None
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    return observed.timestamp()


@dataclass(slots=True)
class _Vehicle:
    """A vehicle in one zone, at the place it was last confirmed there."""

    label: str
    place: Box
    looks: int = 1
    absent_looks: int = 0
    absent_since: float = 0.0

    def in_place(self, label: str, place: Box | None) -> bool:
        return (
            place is not None
            and same_subject_label(self.label.lower(), label.lower())
            and box_iou(self.place, place) >= SAME_SUBJECT_MIN_IOU
        )

    def shown_by(self, objects: list[dict[str, Any]]) -> bool:
        return any(self.in_place(_label(item), item.get("place")) for item in objects)

    def left(self, observed_at: float) -> bool:
        """Count a look that did not show this vehicle; True once its zone clears."""
        if self.looks < PARKED_MIN_LOOKS:
            return True
        if not self.absent_looks:
            self.absent_since = observed_at
        self.absent_looks += 1
        return (
            self.absent_looks >= PARKED_ABSENT_LOOKS
            and observed_at - self.absent_since >= PARKED_ABSENT_SECONDS
        )


@dataclass(slots=True)
class _ZoneVehicles:
    rules: dict[str, Any]
    vehicles: list[_Vehicle]


@dataclass(slots=True)
class _CameraLook:
    observed_at: float
    zones: dict[str, _ZoneVehicles] = field(default_factory=dict)


class ZoneOccupancyBook:
    """Occupied zones per camera, keeping those of vehicles that have not moved.

    Only a confident detection inside the zone occupies it. After that, any
    detection of the vehicle still in its place keeps it occupied, whatever its
    confidence, its vehicle class or the stream's alignment with the zones.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cameras: dict[str, _CameraLook] = {}

    def observe(
        self,
        camera: CameraConfig,
        payload: dict[str, Any],
        *,
        fail_safe_seconds: float,
    ) -> dict[str, Any] | None:
        """The occupied zones after one completed look, or None to leave them as they are."""
        objects = [item for item in payload.get("objects") or [] if isinstance(item, dict)]
        occupied = {zone: set(labels) for zone, labels in zone_entries(camera.zones, objects).items()}
        observed_at = _observed_epoch(payload)
        if observed_at is not None:
            with self._lock:
                held = self._look(camera, objects, observed_at, fail_safe_seconds)
            if held is None:
                return None
            for zone, labels in held.items():
                occupied.setdefault(zone, set()).update(labels)
        return {
            "camera_id": camera.id,
            "timestamp": payload.get("timestamp"),
            "fail_safe_seconds": fail_safe_seconds,
            "zones": [
                {"zone": zone, "classes": sorted(labels)}
                for zone, labels in sorted(occupied.items())
            ],
        }

    def _look(
        self,
        camera: CameraConfig,
        objects: list[dict[str, Any]],
        observed_at: float,
        fail_safe_seconds: float,
    ) -> dict[str, set[str]] | None:
        """Zones kept by vehicles still in place, or None when the look decides nothing."""
        last = self._cameras.get(camera.id)
        if last is not None:
            elapsed = observed_at - last.observed_at
            if -VERIFICATION_MAX_DELAY_SECONDS <= elapsed < -SAME_LOOK_SECONDS:
                # A slow verification of an earlier moment. A later look has
                # already shown what is there now.
                return None
            if elapsed >= fail_safe_seconds or elapsed < -SAME_LOOK_SECONDS:
                # Home Assistant has let these zones expire, or the clock moved.
                last = None
        same_look = last is not None and observed_at - last.observed_at <= SAME_LOOK_SECONDS

        rules = {zone.name.strip(): zone.model_dump(include=_ZONE_RULES) for zone in camera.zones}
        before = {
            name: known.vehicles for name, known in (last.zones if last is not None else {}).items()
            if rules.get(name) == known.rules
        }
        known_vehicles = [vehicle for vehicles in before.values() for vehicle in vehicles]
        everywhere = [zone.name.strip() for zone in camera.zones]
        for item in objects:
            if (
                item.get("zones_unknown")
                and not any(vehicle.shown_by([item]) for vehicle in known_vehicles)
                and zone_entries(camera.zones, [{**item, "zones": everywhere}])
            ):
                # Something is there, but this look cannot tell in which zone.
                return None

        look = _CameraLook(observed_at)
        held: dict[str, set[str]] = {}
        for zone in camera.zones:
            name = zone.name.strip()
            vehicles: list[_Vehicle] = []
            for item in objects:
                label, place = _label(item), item.get("place")
                if (
                    label not in HELD_LABELS or place is None
                    or not zone_entries([zone], [item])
                    or any(vehicle.in_place(label, place) for vehicle in vehicles)
                ):
                    continue
                known = next((v for v in before.get(name, []) if v.in_place(label, place)), None)
                looks = 1 if known is None else known.looks + (0 if same_look else 1)
                vehicles.append(_Vehicle(str(item["label"]).strip(), place, looks))
            for vehicle in before.get(name, []):
                if any(now.in_place(vehicle.label, vehicle.place) for now in vehicles):
                    continue
                if vehicle.shown_by(objects):
                    vehicle.absent_looks = 0
                    vehicle.looks += 0 if same_look else 1
                elif not same_look and vehicle.left(observed_at):
                    continue
                vehicles.append(vehicle)
                held.setdefault(name, set()).add(vehicle.label)
            if vehicles:
                look.zones[name] = _ZoneVehicles(rules[name], vehicles)
        self._cameras[camera.id] = look
        return held
