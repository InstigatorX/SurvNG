"""Inputs the shadow rules read. Everything here is plain data, replayable."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from .geometry import Box, clamp_box

LOOK_OK = "ok"
LOOK_SHED = "shed"
LOOK_FAILED = "failed"

SOURCE_LIVE = "live"
SOURCE_RING = "ring"

LIGHT_COLOUR = "colour"
LIGHT_INFRARED = "infrared"


@dataclass(frozen=True)
class Detection:
    """One detector box with its zone outcome (zone rule table, foot point)."""

    label: str
    confidence: float
    box: Box
    zone: str | None = None
    reporting: bool = True
    zone_checked: bool = True
    # 0..1, from the frame's pixels inside the box (runtime); 1.0 when unknown.
    sharpness: float = 1.0
    # Which detector pass found it: "full" (the whole frame) or "crop" (the
    # zoomed pass around the motion region).
    found_by: str = "full"

    def to_record(self) -> dict[str, Any]:
        return {
            "sharpness": round(float(self.sharpness), 3),
            "label": self.label,
            "confidence": round(float(self.confidence), 4),
            "box": [round(value, 5) for value in self.box],
            "zone": self.zone,
            "reporting": bool(self.reporting),
            "zone_checked": bool(self.zone_checked),
            "found_by": self.found_by,
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> "Detection | None":
        box = clamp_box(record.get("box") or ())
        if box is None:
            return None
        return cls(
            label=str(record.get("label") or ""),
            confidence=float(record.get("confidence") or 0.0),
            box=box,
            zone=record.get("zone") or None,
            reporting=bool(record.get("reporting", True)),
            zone_checked=bool(record.get("zone_checked", True)),
            sharpness=float(record.get("sharpness", 1.0)),
            found_by="crop" if record.get("found_by") == "crop" else "full",
        )


@dataclass(frozen=True)
class Look:
    """One detector pass on one in-memory frame.

    ``t`` is the frame's capture (receipt) time and ``seq`` its capture
    sequence. ``stream`` names the capture run the sequence belongs to; a
    new run restarts the "newer than the previous look" baseline.
    ``status`` is ``ok`` for a pass that ran, or ``shed`` / ``failed``.
    """

    camera: str
    t: float
    seq: int = 0
    stream: str = ""
    status: str = LOOK_OK
    source: str = SOURCE_LIVE
    width: int = 0
    height: int = 0
    light: str = LIGHT_COLOUR
    detections: tuple[Detection, ...] = ()
    motion: bool = False
    late: bool = False
    crop: bool = False
    extra: dict[str, Any] = field(default_factory=dict, compare=False)
    # The analysed frame, encoded, for a picture (runtime only; never stored).
    payload: Any = field(default=None, compare=False, repr=False)

    def to_record(self) -> dict[str, Any]:
        return {
            "type": "look",
            "camera": self.camera,
            "t": round(float(self.t), 3),
            "seq": int(self.seq),
            "stream": self.stream,
            "status": self.status,
            "source": self.source,
            "width": int(self.width),
            "height": int(self.height),
            "light": self.light,
            "motion": bool(self.motion),
            "late": bool(self.late),
            "crop": bool(self.crop),
            "detections": [item.to_record() for item in self.detections],
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> "Look":
        detections = tuple(
            item for item in (Detection.from_record(raw) for raw in record.get("detections") or ())
            if item is not None
        )
        if record.get("crop") and not any("found_by" in (raw or {}) for raw in record.get("detections") or ()):
            # Stored before each detection named its pass: on a look with a crop
            # pass, every detection is taken as found by the crop pass.
            detections = tuple(replace(item, found_by="crop") for item in detections)
        return cls(
            camera=str(record["camera"]),
            t=float(record["t"]),
            seq=int(record.get("seq") or 0),
            stream=str(record.get("stream") or ""),
            status=str(record.get("status") or LOOK_OK),
            source=str(record.get("source") or SOURCE_LIVE),
            width=int(record.get("width") or 0),
            height=int(record.get("height") or 0),
            light=str(record.get("light") or LIGHT_COLOUR),
            detections=detections,
            motion=bool(record.get("motion")),
            late=bool(record.get("late")),
            crop=bool(record.get("crop")),
        )
