"""Per-camera memory of what sits where.

A spot is a place, not an object: a kind, one box per light mode, and clocks.
Matching uses geometry only. There is no embedding, no movement test and no
box-to-box identity carried between frames; a spot only says "a box of this
kind keeps appearing here".

Every forgetting clock reads the camera's *looked clock*, which advances only
by looks that actually ran on that camera. Outages and unlooked time never
age a spot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .geometry import Box, area_ratio, clamp_box, containment, iou
from .settings import ShadowSettings

PROVISIONAL = "provisional"
STANDING = "standing"
STAYING = "staying"


@dataclass
class Spot:
    id: int
    kind: str
    boxes: dict[str, Box]
    first_seen_t: float
    last_seen_t: float
    first_clock: float
    last_seen_clock: float
    status: str = PROVISIONAL
    became_t: float | None = None
    away_seen: bool = False
    # Looked-clock value when a vehicle box last overlapped this spot without
    # matching it: the place is not vacant while that keeps happening.
    last_overlap_clock: float | None = None
    # The highest detector confidence this spot has been matched with.
    max_confidence: float = 0.0
    # The first box seen per light mode. A spot's box may be refined, but only
    # while it still overlaps this anchor, so a spot never follows a subject.
    anchors: dict[str, Box] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for light, box in self.boxes.items():
            self.anchors.setdefault(light, box)

    def box_for(self, light: str) -> Box:
        if light in self.boxes:
            return self.boxes[light]
        return next(iter(self.boxes.values()))

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "boxes": {light: [round(v, 5) for v in box] for light, box in self.boxes.items()},
            "first_seen_t": self.first_seen_t,
            "last_seen_t": self.last_seen_t,
            "first_clock": self.first_clock,
            "last_seen_clock": self.last_seen_clock,
            "status": self.status,
            "became_t": self.became_t,
            "away_seen": self.away_seen,
            "last_overlap_clock": self.last_overlap_clock,
            "max_confidence": self.max_confidence,
            "anchors": {light: [round(v, 5) for v in box] for light, box in self.anchors.items()},
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> "Spot | None":
        boxes = {}
        for light, raw in (record.get("boxes") or {}).items():
            box = clamp_box(raw)
            if box is not None:
                boxes[str(light)] = box
        if not boxes:
            return None
        anchors = {}
        for light, raw in (record.get("anchors") or {}).items():
            box = clamp_box(raw)
            if box is not None:
                anchors[str(light)] = box
        return cls(
            anchors=anchors,
            id=int(record["id"]),
            kind=str(record["kind"]),
            boxes=boxes,
            first_seen_t=float(record["first_seen_t"]),
            last_seen_t=float(record["last_seen_t"]),
            first_clock=float(record["first_clock"]),
            last_seen_clock=float(record["last_seen_clock"]),
            status=str(record.get("status") or PROVISIONAL),
            became_t=record.get("became_t"),
            away_seen=bool(record.get("away_seen")),
            last_overlap_clock=record.get("last_overlap_clock"),
            max_confidence=float(record.get("max_confidence") or 0.0),
        )


@dataclass
class SpotMatch:
    """How one detection relates to the camera's spots in this frame."""

    spot_id: int | None = None
    spot_status: str | None = None
    masked: bool = False
    touching: bool = False
    # Matched to a place already seen on an earlier look that has never had a
    # strong detection: a faint box sitting still there may not open anything.
    weak_place: bool = False


@dataclass
class SpotEvent:
    kind: str  # promoted | departed | forgotten | dropped
    spot: dict[str, Any]
    t: float


@dataclass
class SpotMemory:
    settings: ShadowSettings
    spots: list[Spot] = field(default_factory=list)
    next_id: int = 1
    # (t, box, spot id) of recent departures, and reappearances found since
    # the engine last collected them.
    recent_departures: list[tuple[float, Box, int]] = field(default_factory=list)
    reappeared: list[dict[str, Any]] = field(default_factory=list)

    # -- matching -----------------------------------------------------------
    def _score(self, spot: Spot, box: Box, light: str, loose: bool) -> tuple[float, bool]:
        """Return (score, exact) for a candidate; score 0 means no match."""
        s = self.settings
        candidate = spot.box_for(light)
        overlap = iou(candidate, box)
        if overlap >= s.spot_match_iou:
            return overlap, True
        if containment(candidate, box) >= s.spot_match_containment and area_ratio(candidate, box) >= s.spot_match_area_ratio:
            return max(overlap, 1e-6), False
        if loose and (overlap >= s.spot_loose_iou or containment(candidate, box) >= s.spot_loose_containment):
            return max(overlap, 1e-6), False
        return 0.0, False

    def observe(
        self,
        *,
        t: float,
        clock: float,
        light: str,
        loose: bool,
        detections: list[tuple[str, Box]],
        confidences: list[float] | None = None,
    ) -> tuple[list[SpotMatch], list[SpotEvent]]:
        """Feed one counted look. ``detections`` are ``(kind, box)`` pairs.

        Returns one :class:`SpotMatch` per detection, in order, and the
        events the look caused (promotions, departures, forgetting).
        """
        s = self.settings
        matches = [SpotMatch() for _ in detections]
        events: list[SpotEvent] = []
        pairs: list[tuple[float, int, int, bool]] = []
        for index, (kind, box) in enumerate(detections):
            for spot_index, spot in enumerate(self.spots):
                if spot.kind != kind:
                    continue
                score, exact = self._score(spot, box, light, loose)
                if score > 0:
                    pairs.append((score, index, spot_index, exact))
        pairs.sort(key=lambda item: -item[0])
        used_dets: set[int] = set()
        used_spots: set[int] = set()
        for score, index, spot_index, exact in pairs:
            if index in used_dets or spot_index in used_spots:
                continue
            used_dets.add(index)
            used_spots.add(spot_index)
            spot = self.spots[spot_index]
            box = detections[index][1]
            if light not in spot.boxes:
                # Learn the first box for a light mode.
                spot.boxes[light] = box
                spot.anchors[light] = box
            elif exact or loose:
                # A box only moves on an IoU match (or a loose refresh after a
                # light switch), and never away from where the spot began.
                anchor = spot.anchors.setdefault(light, spot.boxes[light])
                limit = s.spot_loose_iou if loose else s.spot_match_iou
                if iou(anchor, box) >= limit:
                    spot.boxes[light] = box
            spot.last_seen_t = t
            spot.last_seen_clock = clock
            spot.away_seen = False
            if confidences is not None:
                spot.max_confidence = max(spot.max_confidence, float(confidences[index]))
            matches[index] = SpotMatch(
                spot_id=spot.id,
                spot_status=spot.status,
                masked=spot.status in (STANDING, STAYING),
                # Decided after this match counted: a strong box here makes the
                # place strong from now on. A spot created on this look is not
                # yet "a place" (a moving faint subject makes a new one each look).
                weak_place=confidences is not None and spot.max_confidence < s.strong_confidence,
            )

        # Boxes touching an established spot they did not match.
        for index, (kind, box) in enumerate(detections):
            if matches[index].spot_id is not None:
                continue
            for spot in self.spots:
                if spot.kind == kind and spot.status in (STANDING, STAYING) and iou(spot.box_for(light), box) > s.touch_iou:
                    matches[index].touching = True
                    break

        # Departure evidence belongs to one spot: a vehicle box that overlaps
        # that standing spot and is not itself explained by a standing or
        # staying spot (unmatched, or matched to a provisional one): the parked
        # vehicle pulling out of its place. A passing car elsewhere, or a
        # neighbour parked beside it, says nothing about it.
        overlapping: dict[int, bool] = {}
        for spot in self.spots:
            if spot.kind != "vehicle" or spot.status != STANDING:
                continue
            for index, (kind, box) in enumerate(detections):
                if (kind == "vehicle" and matches[index].spot_status not in (STANDING, STAYING)
                        and iou(spot.box_for(light), box) > s.touch_iou):
                    overlapping[spot.id] = True
                    break

        # New provisional spots for unmatched boxes.
        for index, (kind, box) in enumerate(detections):
            if matches[index].spot_id is not None:
                continue
            created = self._create(kind, box, light, t, clock)
            if created is not None:
                if confidences is not None:
                    created.max_confidence = float(confidences[index])
                matches[index].spot_id = created.id
                matches[index].spot_status = PROVISIONAL

        # Promotions for matched spots, aging for the rest.
        matched_ids = {m.spot_id for m in matches if m.spot_id is not None}
        survivors: list[Spot] = []
        for spot in self.spots:
            if spot.id in matched_ids:
                if spot.status == PROVISIONAL:
                    in_place = clock - spot.first_clock
                    if spot.kind == "vehicle" and in_place >= s.vehicle_standing_after_s:
                        spot.status = STANDING
                        spot.became_t = t
                        events.append(SpotEvent("promoted", spot.to_record(), t))
                    elif spot.kind != "vehicle" and (
                        in_place >= s.staying_after_s(spot.kind)
                        # Never strong and still there: scenery, much sooner.
                        or (confidences is not None and spot.max_confidence < s.strong_confidence
                            and in_place >= s.weak_staying_after_s)
                    ):
                        spot.status = STAYING
                        spot.became_t = t
                        events.append(SpotEvent("promoted", spot.to_record(), t))
                survivors.append(spot)
                continue
            unseen = clock - spot.last_seen_clock
            if spot.status == PROVISIONAL:
                if unseen >= s.provisional_drop_unmatched_s:
                    events.append(SpotEvent("dropped", spot.to_record(), t))
                    continue
            elif spot.status == STANDING:
                if overlapping.get(spot.id):
                    spot.away_seen = True
                    spot.last_overlap_clock = clock
                # Departed: a vehicle was seen leaving this place, and the place
                # has been vacant (no matching or overlapping vehicle box) in
                # every look of the last departure_unseen_s of looked time.
                vacant = clock - max(spot.last_seen_clock, spot.last_overlap_clock or spot.last_seen_clock)
                if spot.away_seen and vacant >= s.departure_unseen_s:
                    events.append(SpotEvent("departed", spot.to_record(), t))
                    self.recent_departures.append((t, spot.box_for(light), spot.id))
                    continue
                if unseen >= s.standing_forget_unseen_s:
                    events.append(SpotEvent("forgotten", spot.to_record(), t))
                    continue
            elif spot.status == STAYING:
                if unseen >= s.staying_forget_unseen_s:
                    events.append(SpotEvent("forgotten", spot.to_record(), t))
                    continue
            survivors.append(spot)
        self.spots = survivors
        return matches, events

    def _create(self, kind: str, box: Box, light: str, t: float, clock: float) -> Spot | None:
        s = self.settings
        provisional = [spot for spot in self.spots if spot.status == PROVISIONAL]
        if len(provisional) >= s.spots_provisional_max or len(self.spots) >= s.spots_max:
            if not provisional:
                # Every slot holds a standing or staying spot: a provisional
                # never evicts one, so this box stays a plain subject.
                return None
            # Drop the provisional spot that has gone longest without a match.
            oldest = min(provisional, key=lambda spot: (spot.last_seen_clock, spot.first_seen_t))
            self.spots.remove(oldest)
        if kind == "vehicle":
            window = s.reappear_window_s
            self.recent_departures = [d for d in self.recent_departures if t - d[0] <= window]
            for departed_t, departed_box, departed_id in self.recent_departures:
                if iou(departed_box, box) >= s.spot_match_iou:
                    # A vehicle back at a place minutes after its "departure":
                    # possibly a false departure. Counted so the week measures it.
                    self.reappeared.append({"departed_spot": departed_id, "departed_t": departed_t, "t": t})
                    self.recent_departures.remove((departed_t, departed_box, departed_id))
                    break
        spot = Spot(
            id=self.next_id,
            kind=kind,
            boxes={light: box},
            first_seen_t=t,
            last_seen_t=t,
            first_clock=clock,
            last_seen_clock=clock,
        )
        self.next_id += 1
        self.spots.append(spot)
        return spot

    def staying_recently_matched(self, kind: str, box: Box, light: str, t: float, within_s: float) -> bool:
        """A staying spot of ``kind`` overlapping ``box`` matched under ``within_s`` ago."""
        for spot in self.spots:
            if spot.status != STAYING or spot.kind != kind:
                continue
            if t - spot.last_seen_t < within_s and iou(spot.box_for(light), box) > self.settings.touch_iou:
                return True
        return False

    def status_of(self, spot_id: int) -> str | None:
        for spot in self.spots:
            if spot.id == spot_id:
                return spot.status
        return None

    # -- persistence ----------------------------------------------------------
    def to_record(self) -> dict[str, Any]:
        return {"next_id": self.next_id, "spots": [spot.to_record() for spot in self.spots]}

    @classmethod
    def from_record(cls, settings: ShadowSettings, record: dict[str, Any] | None) -> "SpotMemory":
        memory = cls(settings)
        if not record:
            return memory
        memory.next_id = int(record.get("next_id") or 1)
        for raw in record.get("spots") or ():
            try:
                spot = Spot.from_record(raw)
            except (KeyError, TypeError, ValueError):
                spot = None
            if spot is not None:
                memory.spots.append(spot)
                memory.next_id = max(memory.next_id, spot.id + 1)
        return memory
