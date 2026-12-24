"""The shadow rules, driven by plain inputs.

``ShadowEngine`` reads four kinds of input, each a plain record that can be
stored and replayed:

- ``trigger(camera, t)``  a trigger bought a look window
- ``doorbell(camera, t)`` a doorbell press
- ``look(Look)``          one detector pass on one frame (or a shed/failed one)
- ``tick(now)``           the clock moved (bounds, windows, spacing, closes)

and appends what the new design WOULD have produced to ``records``. It never
tracks: nothing carries an identity. A kind is present or not on a camera,
per look; spots remember places by geometry and clock. Activity is measured
the same way: per camera and kind, a few anchors (recent places of that kind,
forgotten after ``movement_recent_s``) say whether this look's boxes moved at
least ``movement_min_heights`` from where that kind was; no box is followed
as a subject.
"""

from __future__ import annotations

import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Iterable

from .geometry import Box, merge_same_kind, track_anchors
from .grouping import REJOIN, Incident, choose_incident, incident_can_close
from .model import LOOK_FAILED, LOOK_OK, LOOK_SHED, Detection, Look
from .pictures import StretchPictures
from .settings import DEFAULT_SETTINGS, ShadowSettings
from .sounds import DoorbellFilter, offer_cause, release_pending
from .spots import STANDING, SpotMemory

HISTORY_S = 60.0


def clock_text(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


@dataclass
class _Box:
    kind: str
    confidence: float
    box: Box
    zone: str | None
    reporting: bool
    zone_checked: bool
    sharpness: float = 1.0
    found_by: str = "full"


@dataclass
class KindLook:
    """One kind on one look, after zones and spots."""

    best_free: float = 0.0  # qualifying and not touching an established spot
    best_any: float = 0.0  # qualifying, touching allowed (never masked)
    best_score: float = 0.0  # picture score: confidence x capped area x sharpness
    # The same over normal-pass (full-frame) boxes only: a picture ranks a
    # normal-pass sighting of a kind above a crop-pass one.
    best_score_full: float = 0.0
    # The same, leaving out boxes at a place that has never had a strong
    # detection: the weak opening rules use these.
    best_free_open: float = 0.0
    best_any_open: float = 0.0
    count: int = 0
    zone: str | None = None
    zone_checked: bool = True
    boxes: list[Box] = field(default_factory=list)
    spot_ids: list[int] = field(default_factory=list)
    # First-seen time of the place of each clear box (confident and large
    # enough for the clear-person rule; None when it matched no spot).
    clear_places: list[float | None] = field(default_factory=list)


@dataclass
class LookSummary:
    t: float
    seq: int
    source: str
    light: str
    motion: bool
    kinds: dict[str, KindLook]
    present: set[str] = field(default_factory=set)
    width: int = 0
    height: int = 0
    frame_dets: list[dict[str, Any]] = field(default_factory=list)
    payload: Any = None
    # Kinds whose boxes moved at least movement_min_heights from their
    # anchor on this look.
    moved: set[str] = field(default_factory=set)
    # Kinds active in the stretch on this look (opening, or moving); pictures
    # rank only these. None until the look is observed in a stretch.
    active: set[str] | None = None

    def best_any(self, kind: str) -> float:
        item = self.kinds.get(kind)
        return item.best_any if item else 0.0

    def best_free(self, kind: str) -> float:
        item = self.kinds.get(kind)
        return item.best_free if item else 0.0

    def best_free_open(self, kind: str) -> float:
        item = self.kinds.get(kind)
        return item.best_free_open if item else 0.0

    def best_any_open(self, kind: str) -> float:
        item = self.kinds.get(kind)
        return item.best_any_open if item else 0.0


@dataclass
class KindFacts:
    kind: str
    first_t: float
    first_zone: str | None
    start_fact: str
    confirmed_t: float | None = None
    last_presence_t: float | None = None
    last_zone: str | None = None
    present_now: bool = False
    top_counts: list[int] = field(default_factory=lambda: [0, 0])
    zones: set[str] = field(default_factory=set)

    def count(self, n: int) -> None:
        a, b = self.top_counts
        if n >= a:
            self.top_counts = [n, a]
        elif n > b:
            self.top_counts = [a, n]

    @property
    def at_least(self) -> int:
        """Highest count reached in two separate frames (never summed)."""
        return max(1, self.top_counts[1])


@dataclass
class Stretch:
    id: str
    camera: str
    opened_t: float
    grouped_t: float
    max_s: float
    movement: bool = False
    recorded: bool = True
    follow_on: bool = False
    chain_id: str = ""
    chain_index: int = 0
    doorbell: bool = False
    presses: int = 0
    incident_id: str | None = None
    kinds: dict[str, KindFacts] = field(default_factory=dict)
    quiet_s: float = 0.0
    last_presence_t: float | None = None
    closed_t: float | None = None
    end_reason: str | None = None
    end_facts: dict[str, str] = field(default_factory=dict)
    facts: list[str] = field(default_factory=list)
    vehicle_spot_ids: set[int] = field(default_factory=set)
    parked: bool = False
    zone_not_checked: bool = False
    looks: int = 0
    paused_looks: int = 0
    would_describe: bool | None = None
    promoted_t: float | None = None
    joined_by: str = ""
    # What started the look window this stretch opened in ("onvif:motion",
    # "sweep", ...); empty when it opened outside a window.
    trigger_source: str = ""
    open_rule: str = ""
    opening_looks: list[list[float]] = field(default_factory=list)
    # For display only: when the kind that opened it was first seen at or
    # above floor_confidence in the opening window (ring looks included).
    # Rules, sounds and grouping use opened_t and presence times, never this.
    seen_t: float | None = None

    def fact_line(self) -> str:
        parts = []
        if self.movement:
            parts.append("Movement")
        if self.doorbell:
            parts.append("doorbell pressed" + (f" ×{self.presses}" if self.presses > 1 else ""))
        for kind in ("person", "vehicle", "animal"):
            facts = self.kinds.get(kind)
            if facts is None:
                continue
            piece = f"{kind}: at least {facts.at_least} · {facts.start_fact}"
            end = self.end_facts.get(kind)
            if end:
                piece += f" · {end}"
            parts.append(piece)
        parts.extend(self.facts)
        if self.zone_not_checked:
            parts.append("zone not checked")
        if self.end_reason in ("bound", "interrupted") and not self.kinds:
            parts.append("still going" if self.end_reason == "bound" else "interrupted")
        return " | ".join(parts)

    def zones(self) -> list[str]:
        names: set[str] = set()
        for facts in self.kinds.values():
            names |= facts.zones
        return sorted(names)

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "camera": self.camera,
            "incident_id": self.incident_id,
            "opened_t": self.opened_t,
            "closed_t": self.closed_t,
            "last_presence_t": self.last_presence_t,
            "movement": self.movement,
            "recorded": self.recorded,
            "follow_on": self.follow_on,
            "chain_id": self.chain_id,
            "chain_index": self.chain_index,
            "doorbell": self.doorbell,
            "presses": self.presses,
            "kinds": {
                kind: {
                    "at_least": facts.at_least,
                    "start": facts.start_fact,
                    "end": self.end_facts.get(kind),
                    "first_t": facts.first_t,
                    "confirmed_t": facts.confirmed_t,
                    "last_presence_t": facts.last_presence_t,
                    "zones": sorted(facts.zones),
                }
                for kind, facts in self.kinds.items()
            },
            "end_reason": self.end_reason,
            "facts": list(self.facts),
            "fact_line": self.fact_line(),
            "zone_not_checked": self.zone_not_checked,
            "looks": self.looks,
            "paused_looks": self.paused_looks,
            "would_describe": self.would_describe,
            "promoted_t": self.promoted_t,
            "joined_by": self.joined_by,
            "trigger_source": self.trigger_source,
            "open_rule": self.open_rule,
            "opening_looks": [list(item) for item in self.opening_looks],
            "seen_t": self.seen_t if self.seen_t is not None else self.opened_t,
        }


@dataclass
class Window:
    start: float
    end: float
    motion_looks: int = 0
    opened: bool = False
    refused: bool = False
    source: str = ""
    # Time of the earliest look counted in this window (ring frames included).
    first_look_t: float | None = None


@dataclass
class CameraState:
    camera: str
    settings: ShadowSettings
    stream: str = ""
    last_seq: int | None = None
    clock: float = 0.0
    last_counted_t: float | None = None
    last_credit: float = 0.0
    recent: deque[LookSummary] = field(default_factory=deque)
    history: deque[LookSummary] = field(default_factory=deque)
    spots: SpotMemory = field(init=False)
    stretch: Stretch | None = None
    light: str | None = None
    light_switch_t: float | None = None
    sound_present: dict[str, float] = field(default_factory=dict)
    doorbell: DoorbellFilter = field(init=False)
    window: Window | None = None
    movement_rows: dict[int, int] = field(default_factory=dict)
    chains: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Downtime (could-not-look gaps): sound absence counts camera-up time only.
    gap_total: float = 0.0
    gap_since: float | None = None
    # Per kind, the last full-frame (normal-pass) sighting at strong_confidence:
    # what backs up a crop-pass detection.
    last_full_strong: dict[str, float] = field(default_factory=dict)
    # Activity: per kind, anchors ([box, last_seen_t]) and when it last moved.
    anchors: dict[str, list[list]] = field(default_factory=dict)
    last_moved: dict[str, float] = field(default_factory=dict)

    def up_clock(self, t: float) -> float:
        down = self.gap_total + (max(0.0, t - self.gap_since) if self.gap_since is not None else 0.0)
        return t - down

    def __post_init__(self) -> None:
        self.spots = SpotMemory(self.settings)
        self.doorbell = DoorbellFilter(self.settings)


class ShadowEngine:
    _still_look = False
    _crop_unbacked: list[int] = []

    def __init__(self, settings: ShadowSettings | None = None) -> None:
        self.settings = settings or DEFAULT_SETTINGS
        self.cameras: dict[str, CameraState] = {}
        self.incidents: list[Incident] = []
        self.records: list[dict[str, Any]] = []
        self.counters: Counter[str] = Counter()
        self.pictures: dict[str, StretchPictures] = {}
        self._role = ""
        self._role_stretch: str | None = None
        self._role_present: set[str] = set()
        self._role_at_spot = 0
        self._role_spot_boxes: list[list[float]] = []
        self._role_refused = False

    # ------------------------------------------------------------------ api
    def camera(self, camera: str) -> CameraState:
        state = self.cameras.get(camera)
        if state is None:
            state = CameraState(camera=camera, settings=self.settings)
            self.cameras[camera] = state
        return state

    def drain(self) -> list[dict[str, Any]]:
        records, self.records = self.records, []
        return records

    def stretch_open(self, camera: str) -> Stretch | None:
        state = self.cameras.get(camera)
        return state.stretch if state else None

    def window_active(self, camera: str) -> bool:
        state = self.cameras.get(camera)
        return bool(state and state.window)

    def trigger(self, camera: str, t: float, source: str = "") -> None:
        self.tick(t)
        cam = self.camera(camera)
        self.counters["triggers"] += 1
        absorbed = cam.stretch is not None
        if absorbed:
            self.counters["triggers_absorbed"] += 1
        elif cam.window is None:
            cam.window = Window(start=t, end=t + max(self.settings.live_offsets_s), source=source)
        else:
            cam.window.end = max(cam.window.end, t + max(self.settings.live_offsets_s))
        self._emit("trigger", camera=camera, t=t, source=source, absorbed=absorbed)

    def record_sweep(self, camera: str, t: float) -> None:
        """A background sweep look ran on ``camera`` (counted for the report)."""
        self.counters["sweeps"] += 1
        self._emit("window", camera=camera, t=t, start=t, outcome="sweep")

    def doorbell(self, camera: str, t: float) -> None:
        self.tick(t)
        cam = self.camera(camera)
        verdict = cam.doorbell.press(t)
        self.counters[f"doorbell_{verdict}"] += 1
        self._emit("doorbell", camera=camera, t=t, verdict=verdict)
        stretch = cam.stretch
        if stretch is None:
            stretch = self._open(cam, t, doorbell=True)
            if self.settings.pictures_enabled:
                chooser = StretchPictures(self.settings, stretch.id, camera, t)
                self.pictures[stretch.id] = chooser
                latest = cam.history[-1] if cam.history else None
                at_press = latest if latest is not None and abs(t - latest.t) <= 2.0 else None
                self.records.extend(chooser.doorbell_first(at_press))
        elif stretch.movement:
            self._promote(cam, stretch, t, kinds=())
            stretch.doorbell = True
            promoted = self.pictures.get(stretch.id)
            if promoted is not None:
                promoted.movement = False
                promoted.windows = []
                promoted._plan_windows(t)
        else:
            stretch.doorbell = True
        if verdict != "copy":
            stretch.presses += 1
        if verdict == "sound":
            self._cause(cam, stretch, {"camera": camera, "kind": "doorbell", "t": t}, t)

    def gap(self, camera: str, start: float, end: float | None = None, reason: str = "") -> None:
        """A could-not-look interval. ``end=None`` leaves it open until ``gap_end``."""
        cam = self.camera(camera)
        if end is not None:
            cam.gap_total += max(0.0, end - start)
        elif cam.gap_since is None:
            cam.gap_since = start
        self.counters["gaps"] += 1

    def gap_end(self, camera: str, t: float) -> None:
        cam = self.camera(camera)
        if cam.gap_since is not None:
            cam.gap_total += max(0.0, t - cam.gap_since)
            cam.gap_since = None

    def look(self, look: Look) -> str:
        """Feed one look. Returns its outcome: counted, repeat, shed or failed."""
        self.tick(look.t)
        cam = self.camera(look.camera)
        self._role = ""
        if look.status in (LOOK_SHED, LOOK_FAILED):
            outcome = look.status
            self._pause(cam, look.t)
        else:
            if look.stream != cam.stream:
                cam.stream = look.stream
                cam.last_seq = None
            if cam.last_seq is not None and look.seq <= cam.last_seq:
                outcome = "repeat"
                self._pause(cam, look.t)
            else:
                cam.last_seq = look.seq
                outcome = "counted"
                self._count(cam, look)
        self.counters[f"looks_{outcome}"] += 1
        if look.crop:
            self.counters["crop_passes"] += 1
        record = look.to_record()
        record["outcome"] = outcome
        if outcome == "counted":
            for index in self._crop_unbacked:
                record["detections"][index]["ignored"] = "crop_unbacked"  # only the zoomed pass saw it
        self._crop_unbacked = []
        stretch = cam.stretch
        record["stretch_id"] = self._role_stretch if self._role in ("close",) else (stretch.id if stretch else None)
        if not self._role:
            self._role = "paused" if outcome != "counted" and stretch is not None else ("skipped" if outcome != "counted" else "window")
        record["role"] = self._role
        record["present"] = sorted(self._role_present)
        record["at_spot"] = self._role_at_spot
        # This look would have opened under a weak rule but its faint box was
        # at a never-strong place (for the comparison page's explanation).
        record["weak_refused"] = self._role_refused
        # A present kind on this look was ignored because it did not move.
        record["still"] = bool(self._still_look) and outcome == "counted"
        record["spot_boxes"] = self._role_spot_boxes
        self._role_present = set()
        self._role_at_spot = 0
        self._role_spot_boxes = []
        self._role_refused = False
        self.records.append(record)
        return outcome

    def tick(self, now: float) -> None:
        s = self.settings
        for cam in list(self.cameras.values()):
            stretch = cam.stretch
            if stretch is not None:
                if stretch.movement and now >= stretch.opened_t + s.movement_watch_s:
                    self._close(cam, stretch, stretch.opened_t + s.movement_watch_s, "movement_end")
                elif not stretch.movement and now >= stretch.opened_t + stretch.max_s:
                    self._close(cam, stretch, stretch.opened_t + stretch.max_s, "bound")
            window = cam.window
            if window is not None and now >= window.end + s.window_grace_s:
                cam.window = None
                if cam.stretch is None and not window.opened:
                    if window.motion_looks >= s.movement_min_motion_looks:
                        self._open_movement(cam, window.end)
                    else:
                        self.counters["windows_empty"] += 1
                        self._emit("window", camera=cam.camera, t=window.end, start=window.start, outcome="nothing")
        for chooser in list(self.pictures.values()):
            self.records.extend(chooser.resolve(now))
        for cam in self.cameras.values():
            # Frames held for a Before/After pick are released by age even on a
            # camera that has gone quiet (no new look would release them).
            for old in cam.history:
                if old.payload is not None and now - old.t > s.picture_frame_memory_s:
                    old.payload = None
        for incident in list(self.incidents):
            sound = release_pending(incident, now=now, settings=s)
            if sound is not None:
                self._sound(sound)
            if not incident.pending_causes and incident_can_close(incident, now=now, settings=s):
                incident.closed_t = self._incident_close_t(incident, now)
                self._emit("incident", **incident.to_record())
                self.incidents.remove(incident)

    def interrupt_all(self, t: float) -> None:
        """A restart: close every open stretch as interrupted (no follow-on)."""
        for cam in self.cameras.values():
            if cam.stretch is not None:
                self._close(cam, cam.stretch, t, "interrupted")
            cam.window = None
            cam.recent.clear()
            cam.history.clear()
        for incident in list(self.incidents):
            incident.pending_causes.clear()
            incident.closed_t = t
            self._emit("incident", **incident.to_record())
        self.incidents.clear()

    # -------------------------------------------------------- persistence
    def export_state(self) -> dict[str, Any]:
        """Durable per-camera memory: looked clock, spots, sound clocks."""
        return {
            "cameras": {
                name: {
                    "clock": cam.clock,
                    "last_counted_t": cam.last_counted_t,
                    "spots": cam.spots.to_record(),
                    "sound_present": dict(cam.sound_present),
                    "gap_total": cam.gap_total,
                }
                for name, cam in self.cameras.items()
            }
        }

    def import_state(self, state: dict[str, Any] | None) -> None:
        for name, raw in ((state or {}).get("cameras") or {}).items():
            cam = self.camera(str(name))
            cam.clock = float(raw.get("clock") or 0.0)
            last = raw.get("last_counted_t")
            cam.last_counted_t = float(last) if last is not None else None
            cam.spots = SpotMemory.from_record(self.settings, raw.get("spots"))
            cam.sound_present = {str(k): float(v) for k, v in (raw.get("sound_present") or {}).items()}
            cam.gap_total = float(raw.get("gap_total") or 0.0)

    # ------------------------------------------------------------ internals
    def _emit(self, kind: str, **fields: Any) -> None:
        self.records.append({"type": kind, **fields})

    def _pause(self, cam: CameraState, t: float) -> None:
        """A shed, repeated or failed look: its time is neither quiet nor looked."""
        if cam.last_counted_t is not None and t > cam.last_counted_t:
            cam.last_counted_t = t
        if cam.stretch is not None:
            cam.stretch.paused_looks += 1

    def _count(self, cam: CameraState, look: Look) -> None:
        s = self.settings
        credit = 0.0
        if cam.last_counted_t is not None:
            credit = min(max(0.0, look.t - cam.last_counted_t), s.looked_credit_cap_s)
        cam.clock += credit
        cam.last_credit = credit
        cam.last_counted_t = look.t
        if cam.light is not None and look.light != cam.light:
            cam.light_switch_t = look.t
        cam.light = look.light
        loose = cam.light_switch_t is not None and look.t - cam.light_switch_t < s.light_switch_loose_s

        kept, ignored = self._backed(cam, look)
        self._crop_unbacked = ignored
        if ignored:
            # The accepted cost: crop-pass sightings no normal pass backed up.
            self.counters["crop_unbacked"] += len(ignored)
        boxes = self._boxes(kept)
        matches, events = cam.spots.observe(
            t=look.t, clock=cam.clock, light=look.light, loose=loose,
            detections=[(item.kind, item.box) for item in boxes],
            confidences=[item.confidence for item in boxes],
        )
        summary = LookSummary(
            t=look.t, seq=look.seq, source=look.source, light=look.light, motion=look.motion, kinds={},
            width=look.width, height=look.height, payload=look.payload,
        )
        for item, match in zip(boxes, matches):
            summary.frame_dets.append({
                "kind": item.kind,
                "confidence": round(item.confidence, 3),
                "box": [round(v, 4) for v in item.box],
                "in_zone": bool(item.reporting),
                "zone": item.zone,
                "at_spot": bool(match.masked),
                "light": look.light,
                "found_by": item.found_by,
            })
            if match.masked or not item.reporting or item.confidence < s.floor_confidence:
                continue
            kl = summary.kinds.setdefault(item.kind, KindLook())
            area = max(0.0, item.box[2] - item.box[0]) * max(0.0, item.box[3] - item.box[1])
            score = item.confidence * min(area, s.picture_area_cap) * item.sharpness
            kl.best_score = max(kl.best_score, score)
            if item.found_by != "crop":
                kl.best_score_full = max(kl.best_score_full, score)
            kl.count += 1
            kl.boxes.append(item.box)
            if match.spot_id is not None:
                kl.spot_ids.append(match.spot_id)
            if (
                item.kind == "person" and not match.touching
                and item.confidence >= s.clear_person_confidence
                and item.box[3] - item.box[1] >= s.clear_person_min_height
            ):
                place = next((spot.first_seen_t for spot in cam.spots.spots if spot.id == match.spot_id), None)
                kl.clear_places.append(place)
            if item.confidence > kl.best_any:
                kl.best_any = item.confidence
                kl.zone = item.zone
                kl.zone_checked = item.zone_checked
            if not match.touching and item.confidence > kl.best_free:
                kl.best_free = item.confidence
            if not match.weak_place:
                kl.best_any_open = max(kl.best_any_open, item.confidence)
                if not match.touching:
                    kl.best_free_open = max(kl.best_free_open, item.confidence)

        for index in ignored:
            # Stored with the picture for the overlay, never counted by anything.
            det = look.detections[index]
            summary.frame_dets.append({
                "kind": s.kind_of(det.label), "confidence": round(det.confidence, 3),
                "box": [round(v, 4) for v in det.box], "in_zone": bool(det.reporting), "zone": det.zone,
                "at_spot": False, "light": look.light, "found_by": "crop", "ignored": "crop_unbacked",
            })

        # Presence: strong on this look, or weak here within
        # presence_pair_window_s of a look where the same kind was strong.
        # Strong keeps it going; weak only helps, never on its own.
        for kind, kl in summary.kinds.items():
            if kl.best_any >= s.strong_confidence:
                summary.present.add(kind)
            elif any(
                old.best_any(kind) >= s.strong_confidence and look.t - old.t <= s.presence_pair_window_s
                for old in cam.history
            ):
                summary.present.add(kind)

        # Activity: did each kind's boxes move from their anchors?
        for kind in set(summary.kinds) | set(cam.anchors):
            this_kind = summary.kinds.get(kind)
            moved = track_anchors(
                cam.anchors.setdefault(kind, []), this_kind.boxes if this_kind else [], look.t,
                min_heights=s.movement_min_heights, forget_s=s.movement_recent_s,
                size_ratio_max=s.movement_size_ratio_max,
                min_size_change=s.movement_min_size_change,
            )
            if moved:
                summary.moved.add(kind)
                cam.last_moved[kind] = look.t
            if not cam.anchors[kind]:
                del cam.anchors[kind]
        self._still_look = False

        if cam.window is not None:
            first = cam.window.first_look_t
            cam.window.first_look_t = look.t if first is None else min(first, look.t)

        cam.recent.append(summary)
        while len(cam.recent) > s.open_window_looks or (
            cam.recent and look.t - cam.recent[0].t > s.open_window_max_s
        ):
            cam.recent.popleft()
        cam.history.append(summary)
        while cam.history and look.t - cam.history[0].t > HISTORY_S:
            cam.history.popleft()
        self._role_at_spot = sum(1 for det in summary.frame_dets if det["at_spot"])
        self._role_spot_boxes = [det["box"] for det in summary.frame_dets if det["at_spot"]]
        # Bound the frames held: keep them for the last picture_frame_memory_s
        # (enough for a Before at least 2 s ahead of the open window), and
        # never more than picture_frame_memory looks.
        for index, old in enumerate(cam.history):
            if old.payload is None:
                continue
            if look.t - old.t > s.picture_frame_memory_s or len(cam.history) - index > s.picture_frame_memory:
                old.payload = None
        self._role_present = set(summary.present)

        for event in events:
            self._spot_event(cam, event)
        for found in cam.spots.reappeared:
            self.counters["spots_reappeared"] += 1
            self._emit("spot", camera=cam.camera, t=found["t"], event="reappeared",
                       spot={"departed_spot": found["departed_spot"], "departed_t": found["departed_t"]})
        cam.spots.reappeared.clear()

        stretch = cam.stretch
        if stretch is None:
            if cam.window is not None and look.motion:
                cam.window.motion_looks += 1
            rules = self._open_rules(cam)
            opening = set(rules)
            if opening:
                stretch = self._open(cam, look.t, kinds=opening, rules=rules)
                if cam.window is not None:
                    cam.window.opened = True
                self._role = "open"
                summary.active = set(opening)
                self._open_pictures(cam, stretch, summary, opening)
                self._observe(cam, stretch, summary, look, force=opening)
                self._note_seen(stretch, opening)
            else:
                self._role = "window"
        elif stretch.movement:
            rules = self._open_rules(cam)
            opening = set(rules)
            if opening:
                self._promote(cam, stretch, look.t, kinds=opening, rules=rules)
                self._role = "open"
                chooser = self.pictures.get(stretch.id)
                summary.active = set(opening)
                if chooser is not None:
                    self.records.extend(chooser.promote(summary))
                self._observe(cam, stretch, summary, look, force=opening)
                self._note_seen(stretch, opening)
            else:
                stretch.looks += 1
                self._role = "watch"
                summary.active = set()
                chooser = self.pictures.get(stretch.id)
                if chooser is not None:
                    self.records.extend(chooser.look(summary))
        else:
            self._observe(cam, stretch, summary, look, force=set())
        if self._still_look:
            # The accepted cost: a present kind ignored because it did not move.
            self.counters["looks_still_ignored"] += 1

    def _backed(self, cam: CameraState, look: Look) -> tuple[list[Detection], list[int]]:
        """The look's detections that count, and the indexes of crop-pass ones that do not.

        A detection found only by the crop pass counts when a normal pass saw
        the same kind on this camera at strong_confidence or more on this look
        or within crop_backup_s before it. One that does not is ignored by
        every rule (no opening, joining, extending, count, sound, spot or
        movement anchor); it stays stored with the look, marked.
        """
        s = self.settings
        for det in look.detections:
            kind = s.kind_of(det.label)
            if det.found_by != "crop" and kind and det.confidence >= s.strong_confidence:
                cam.last_full_strong[kind] = look.t
        if s.crop_backup_s <= 0:
            return list(look.detections), []
        kept: list[Detection] = []
        ignored: list[int] = []
        for index, det in enumerate(look.detections):
            if det.found_by == "crop":
                kind = s.kind_of(det.label)
                last = cam.last_full_strong.get(kind) if kind else None
                if kind and (last is None or look.t - last > s.crop_backup_s):
                    ignored.append(index)
                    continue
            kept.append(det)
        return kept, ignored

    def _boxes(self, detections: Iterable[Detection]) -> list[_Box]:
        s = self.settings
        items = []
        for det in detections:
            kind = s.kind_of(det.label)
            if kind is None:
                continue
            items.append(_Box(kind, float(det.confidence), det.box, det.zone, det.reporting, det.zone_checked,
                              float(det.sharpness), det.found_by))
        return merge_same_kind(items, s.merge_iou)

    def _open_rules(self, cam: CameraState) -> dict[str, tuple[str, list[LookSummary]]]:
        """Kinds that qualify to open now, each with the rule and the looks it used."""
        s = self.settings
        if not cam.recent:
            return {}
        current = cam.recent[-1]
        result: dict[str, tuple[str, list[LookSummary]]] = {}
        refused = False
        still = False
        for kind in current.kinds:
            if current.best_any(kind) < s.floor_confidence:
                continue
            # Every rule but the doorbell needs the kind's boxes to have moved
            # among the looks that qualify it (activity, not presence).
            strong = [look for look in cam.recent if look.best_free(kind) >= s.strong_confidence]
            if len(strong) >= s.open_strong_min_looks and strong[-1].t - strong[0].t >= s.open_strong_min_gap_s:
                if self._moved_among(strong, kind):
                    result[kind] = ("two strong frames", strong)
                    continue
                clear = self._clear_person(cam) if kind == "person" else []
                if clear:
                    # A clearly seen, large person that appeared in this window
                    # opens without having moved yet.
                    result[kind] = ("two clear frames", clear)
                    self.counters["clear_person_opened"] += 1
                    continue
                still = True
            # The weak rules never count a faint box sitting at a place that has
            # never had a strong detection (a bush read as a faint person).
            rule = self._weak_rule(cam, kind, open_only=True)
            if rule is not None:
                if self._moved_among(rule[1], kind):
                    result[kind] = rule
                else:
                    still = True
            elif self._weak_rule(cam, kind, open_only=False) is not None:
                refused = True
        if refused and not result:
            self._count_refusal(cam)
        if still and not result and current.present:
            self._still_look = True
        return result

    def _clear_person(self, cam: CameraState) -> list[LookSummary]:
        """The two-strong rule met by clear person boxes at a place new in this window: those looks, or []."""
        s = self.settings
        since = cam.window.first_look_t if cam.window is not None else None
        clear = []
        for look in cam.recent:
            kl = look.kinds.get("person")
            if kl is None:
                continue
            # The place must not have existed before this look window (or, with
            # no window, before the first look considered here).
            start = since if since is not None else min(
                (old.t for old in cam.recent if old.kinds.get("person") and old.kinds["person"].clear_places),
                default=look.t,
            )
            if any(place is None or place >= start - 1e-6 for place in kl.clear_places):
                clear.append(look)
        if len(clear) >= s.open_strong_min_looks and clear[-1].t - clear[0].t >= s.open_strong_min_gap_s:
            return clear
        return []

    def _note_seen(self, stretch: Stretch, opening: Iterable[str]) -> None:
        """First sight of the opening kinds (display only), written with the stretch at once."""
        firsts = [stretch.kinds[kind].first_t for kind in opening if kind in stretch.kinds]
        stretch.seen_t = min([*firsts, stretch.opened_t]) if firsts else stretch.opened_t
        if stretch.recorded and stretch.closed_t is None:
            self._emit("stretch", **stretch.to_record())

    def _moved_among(self, looks: list[LookSummary], kind: str) -> bool:
        """Did this kind's boxes move at least movement_min_heights across these looks?

        Opening rules only: boxes up to movement_open_size_ratio_max apart in
        height may be one subject (the running anchors keep the stricter limit).
        """
        s = self.settings
        anchors: list[list] = []
        moved = False
        for look in looks:
            kl = look.kinds.get(kind)
            if kl is None:
                continue
            moved = track_anchors(anchors, kl.boxes, look.t, min_heights=s.movement_min_heights,
                                  forget_s=s.movement_recent_s, size_ratio_max=s.movement_open_size_ratio_max,
                                  min_size_change=s.movement_min_size_change) or moved
        return moved

    def _weak_rule(self, cam: CameraState, kind: str, *, open_only: bool) -> tuple[str, list[LookSummary]] | None:
        """3 of 5 weak, or 4 of 5 over 5 s beside a spot: the rule and its looks, or None."""
        s = self.settings
        free = (lambda look: look.best_free_open(kind)) if open_only else (lambda look: look.best_free(kind))
        anywhere = (lambda look: look.best_any_open(kind)) if open_only else (lambda look: look.best_any(kind))
        weak = [look for look in cam.recent if free(look) >= s.floor_confidence]
        if len(weak) >= s.open_weak_min_looks:
            return ("3 of 5 weak", weak)
        touching = [look for look in cam.recent if anywhere(look) >= s.floor_confidence]
        if len(touching) >= s.open_touch_min_looks and touching[-1].t - touching[0].t >= s.open_touch_min_span_s:
            return ("4 of 5 beside a spot", touching)
        return None

    def _count_refusal(self, cam: CameraState) -> None:
        """A weak opening refused at a never-strong place: once per look window."""
        self._role_refused = True
        if cam.window is not None:
            if cam.window.refused:
                return
            cam.window.refused = True
        self.counters["weak_open_refused"] += 1

    def _open_kinds(self, cam: CameraState) -> set[str]:
        return set(self._open_rules(cam))

    @staticmethod
    def _note_rule(stretch: Stretch, rules: dict[str, tuple[str, list[LookSummary]]], *, promoted: bool = False) -> None:
        kind = sorted(rules, key=lambda k: ("person", "animal", "vehicle").index(k) if k in ("person", "animal", "vehicle") else 9)[0]
        rule, looks = rules[kind]
        stretch.open_rule = f"Movement promotion ({rule}, {kind})" if promoted else f"{rule} ({kind})"
        stretch.opening_looks = [[look.t, look.seq] for look in looks]

    def _open_pictures(self, cam: CameraState, stretch: Stretch, summary: LookSummary, kinds: set[str]) -> None:
        if not self.settings.pictures_enabled:
            return
        chooser = StretchPictures(self.settings, stretch.id, cam.camera, stretch.opened_t)
        self.pictures[stretch.id] = chooser
        first_t = min(self._first_subject(cam, kind, summary.t)[0] for kind in kinds)
        before = None
        for look in reversed(cam.history):
            if look.t <= first_t - 2.0 and all(look.best_any(kind) < self.settings.floor_confidence for kind in kinds):
                before = look
                break
        self.records.extend(chooser.open(summary, before))

    def _first_subject(self, cam: CameraState, kind: str, now_t: float) -> tuple[float, str | None]:
        first = now_t
        zone = None
        for look in cam.recent:
            kl = look.kinds.get(kind)
            if kl is not None and kl.best_any >= self.settings.floor_confidence:
                first, zone = look.t, kl.zone
                break
        return first, zone

    def _start_fact(self, cam: CameraState, kind: str, first_t: float, zone: str | None) -> str:
        for look in cam.history:
            if look.t <= first_t - 2.0 and look.best_any(kind) < self.settings.floor_confidence:
                return f"appeared in {zone or 'view'}"
        return "already in view"

    def _observe(self, cam: CameraState, stretch: Stretch, summary: LookSummary, look: Look, *, force: set[str]) -> None:
        s = self.settings
        stretch.looks += 1
        present = set(summary.present) | set(force)
        for kind in list(present):
            kl = summary.kinds.get(kind)
            # A new kind joins an open stretch only on a strong detection
            # (or as one of the kinds that opened it).
            if kl is not None and kind not in stretch.kinds and kind not in force and kl.best_any < s.strong_confidence:
                present.discard(kind)
        ignored = {kind for kind in summary.kinds if kind not in present}
        if ignored:
            # The accepted cost: a weak-only kind no longer extends or joins.
            self.counters["looks_weak_ignored"] += 1
        # Activity: a new kind joins only if it moved within movement_recent_s;
        # a kind keeps the stretch from going quiet only on a look where it
        # moved (so the stretch closes close_quiet_s after the last movement).
        # A kind that stopped moving stays in the facts (still in view).
        for kind in list(present):
            if kind in force or kind in stretch.kinds:
                continue
            if look.t - cam.last_moved.get(kind, float("-inf")) > s.movement_recent_s:
                present.discard(kind)
                self._still_look = True
        active = {kind for kind in present if kind in force or kind in summary.moved}
        if present - active:
            self._still_look = True
        chooser = self.pictures.get(stretch.id)
        for kind in present:
            kl = summary.kinds.get(kind)
            if kl is None:
                continue
            facts = stretch.kinds.get(kind)
            if facts is not None and chooser is not None and kl.count > facts.top_counts[0]:
                chooser.reserve(look.t, f"count rise ({kind})")
            if facts is None:
                first_t, first_zone = self._first_subject(cam, kind, look.t)
                facts = KindFacts(
                    kind=kind,
                    first_t=first_t,
                    first_zone=first_zone,
                    start_fact=self._start_fact(cam, kind, first_t, first_zone) if not stretch.follow_on else "already in view",
                    confirmed_t=look.t,
                )
                stretch.kinds[kind] = facts
            facts.last_presence_t = look.t
            facts.last_zone = kl.zone
            facts.present_now = True
            facts.count(kl.count)
            if kl.zone:
                facts.zones.add(kl.zone)
            if not kl.zone_checked:
                stretch.zone_not_checked = True
            if kind == "vehicle":
                stretch.vehicle_spot_ids = set(kl.spot_ids)
        for kind, facts in stretch.kinds.items():
            if kind not in present:
                facts.present_now = False
        self._role_present = set(active)
        if self._role != "open":
            # "still": a kind in view that has stopped moving; it counts as quiet.
            self._role = "extend" if active else ("still" if present else ("late" if look.late else "quiet"))
        if active:
            for kind in sorted(active):
                if kind in summary.kinds:
                    self._sound_check(cam, stretch, kind, summary, look)
        summary.active = set(active)
        if chooser is not None:
            self.records.extend(chooser.look(summary))
        if active:
            stretch.quiet_s = 0.0
            stretch.last_presence_t = look.t
        elif not look.late:
            stretch.quiet_s += cam.last_credit
            if stretch.quiet_s >= s.close_quiet_s:
                self._role = "close"
                self._role_stretch = stretch.id
                self._close(cam, stretch, look.t, "quiet", after=summary)
        else:
            stretch.paused_looks += 1

    def _sound_check(self, cam: CameraState, stretch: Stretch, kind: str, summary: LookSummary, look: Look) -> None:
        s = self.settings
        kl = summary.kinds[kind]
        exempt = bool(kl.boxes) and all(
            cam.spots.staying_recently_matched(kind, box, look.light, look.t, s.staying_present_for_s)
            for box in kl.boxes
        )
        now_up = cam.up_clock(look.t)
        last = cam.sound_present.get(kind)
        cam.sound_present[kind] = now_up
        if exempt or stretch.movement or not stretch.recorded:
            return
        if last is None or now_up - last >= s.sound_absent_s:
            self._cause(cam, stretch, {"camera": cam.camera, "kind": kind, "t": look.t}, look.t)

    def _cause(self, cam: CameraState, stretch: Stretch, cause: dict[str, Any], t: float) -> None:
        incident = self._incident(stretch.incident_id)
        if incident is None:
            return
        sound = offer_cause(incident, cause, t=t, settings=self.settings)
        if sound is not None:
            self._sound(sound)

    def _sound(self, sound: dict[str, Any]) -> None:
        self.counters["sounds"] += 1
        self._emit("sound", **sound)
        for cause in sound.get("causes") or ():
            cam = self.cameras.get(str(cause.get("camera")))
            stretch = cam.stretch if cam is not None else None
            chooser = self.pictures.get(stretch.id) if stretch is not None else None
            if chooser is not None:
                chooser.reserve(float(sound["t"]), "sound")

    def _incident(self, incident_id: str | None) -> Incident | None:
        for incident in self.incidents:
            if incident.id == incident_id:
                return incident
        return None

    def _new_stretch(self, cam: CameraState, t: float, *, movement: bool = False) -> Stretch:
        stretch_id = f"{cam.camera}-{int(round(t * 1000))}"
        return Stretch(
            id=stretch_id, camera=cam.camera, opened_t=t, grouped_t=t,
            max_s=self.settings.stretch_max_s, movement=movement, chain_id=stretch_id,
        )

    def _group(self, stretch: Stretch, t: float) -> None:
        incident, why = choose_incident(self.incidents, camera=stretch.camera, t=t, settings=self.settings)
        if incident is None:
            incident = Incident(id=f"i-{stretch.id}", start_t=t)
            self.incidents.append(incident)
        else:
            stretch.joined_by = why
            self.counters["stretches_joined"] += 1
            if why.endswith(f" {REJOIN}") and why.startswith(f"{stretch.camera} "):
                self.counters["same_camera_rejoins"] += 1
        incident.stretches.append(stretch)
        stretch.incident_id = incident.id
        self._emit("incident", **incident.to_record())

    def _open(self, cam: CameraState, t: float, *, kinds: Iterable[str] = (), doorbell: bool = False,
              rules: dict[str, tuple[str, list[LookSummary]]] | None = None) -> Stretch:
        stretch = self._new_stretch(cam, t)
        stretch.doorbell = doorbell
        if cam.window is not None:
            stretch.trigger_source = cam.window.source
        if rules:
            # Before the first record is written, so an open stretch already
            # says which rule and which looks opened it.
            self._note_rule(stretch, rules)
        elif doorbell:
            stretch.open_rule = "doorbell"
        cam.stretch = stretch
        self.counters["stretches_opened"] += 1
        self._group(stretch, t)
        self._emit("stretch", **stretch.to_record())
        return stretch

    def _open_movement(self, cam: CameraState, t: float) -> None:
        s = self.settings
        stretch = self._new_stretch(cam, t, movement=True)
        hour = int(t // 3600)
        rows = cam.movement_rows.get(hour, 0)
        stretch.recorded = rows < s.movement_rows_per_camera_hour
        if stretch.recorded:
            cam.movement_rows = {hour: rows + 1}
            self.counters["movement_opened"] += 1
        else:
            # Watched, but beyond the hourly row cap: keep a trace so the
            # report's Movement share can say how many it leaves out.
            self.counters["movement_unrecorded"] += 1
            self._emit("window", camera=cam.camera, t=t, start=t, outcome="movement_unrecorded")
        cam.stretch = stretch
        stretch.open_rule = "Movement"
        if stretch.recorded:
            self._emit("stretch", **stretch.to_record())
            if self.settings.pictures_enabled:
                chooser = StretchPictures(self.settings, stretch.id, cam.camera, t, movement=True)
                self.pictures[stretch.id] = chooser
                self.records.extend(chooser.open(None, None))

    def _promote(self, cam: CameraState, stretch: Stretch, t: float, *, kinds: Iterable[str],
                 rules: dict[str, tuple[str, list[LookSummary]]] | None = None) -> None:
        """A kind qualified on a Movement stretch: it becomes a normal stretch."""
        if rules:
            self._note_rule(stretch, rules, promoted=True)
        else:
            stretch.open_rule = "Movement promotion (doorbell)"
        stretch.movement = False
        stretch.recorded = True
        stretch.promoted_t = t
        stretch.grouped_t = t
        self.counters["movement_promoted"] += 1
        self.counters["stretches_opened"] += 1
        if stretch.id not in self.pictures and self.settings.pictures_enabled:
            # An unrecorded Movement stretch had no pictures; start them now.
            chooser = StretchPictures(self.settings, stretch.id, cam.camera, t, movement=True)
            self.pictures[stretch.id] = chooser
            self.records.extend(chooser.open(None, None))
        self._group(stretch, t)
        self._emit("stretch", **stretch.to_record())

    def _close(self, cam: CameraState, stretch: Stretch, t: float, reason: str, *, after: LookSummary | None = None) -> None:
        if reason == "bound" and (
            stretch.last_presence_t is None or t - stretch.last_presence_t > self.settings.close_quiet_s
        ):
            # Nothing was seen in the last 30 s before the bound (looks were
            # shed or failed, e.g. the feed stalled): close without "still
            # going" and start no follow-on, rather than chain on blindly.
            reason = "bound_unseen"
        stretch.closed_t = t
        stretch.end_reason = reason
        chooser = self.pictures.pop(stretch.id, None)
        if chooser is not None:
            if after is None and cam.history and cam.history[-1].t >= stretch.opened_t:
                after = cam.history[-1]
            self.records.extend(chooser.close(after, t))
            if chooser.dropped:
                self.counters["pictures_dropped"] += chooser.dropped
        parked = stretch.parked or any(
            cam.spots.status_of(spot_id) == STANDING for spot_id in stretch.vehicle_spot_ids
        )
        for kind, facts in stretch.kinds.items():
            if reason == "bound" and facts.present_now:
                stretch.end_facts[kind] = "still going"
            elif reason == "interrupted":
                stretch.end_facts[kind] = "interrupted"
            elif kind == "vehicle" and parked:
                stretch.end_facts[kind] = "parked"
            elif reason == "quiet" and facts.present_now:
                # Still in view, but it stopped moving (activity, not presence).
                stretch.end_facts[kind] = f"stopped in {facts.last_zone or 'view'}"
            else:
                stretch.end_facts[kind] = f"no longer seen in {facts.last_zone or 'view'}"
            # At the bound only the kinds still present go on into the follow-on.
            facts.present_now = False if reason != "bound" else facts.present_now
        if stretch.recorded and not stretch.movement:
            stretch.would_describe = self._would_describe(cam, stretch)
        cam.stretch = None
        self.counters[f"stretches_closed_{reason}"] += 1
        if stretch.recorded:
            self._emit("stretch", **stretch.to_record())
        if reason == "bound":
            self._follow_on(cam, stretch, t)

    def _would_describe(self, cam: CameraState, stretch: Stretch) -> bool:
        """One AI call per stretch; a same-kinds-same-zones follow-on needs none."""
        signature = (tuple(sorted(stretch.kinds)), tuple(stretch.zones()))
        chain = cam.chains.get(stretch.chain_id)
        closed = stretch.closed_t or stretch.opened_t
        if (
            stretch.follow_on and chain is not None
            and chain["signature"] == signature
            and closed - chain["t"] < self.settings.follow_on_describe_every_s
        ):
            return False
        cam.chains = {k: v for k, v in cam.chains.items() if k == stretch.chain_id}
        cam.chains[stretch.chain_id] = {"signature": signature, "t": closed}
        return True

    def _follow_on(self, cam: CameraState, previous: Stretch, t: float) -> None:
        follow = self._new_stretch(cam, t)
        follow.follow_on = True
        follow.max_s = self.settings.follow_on_max_s
        follow.chain_id = previous.chain_id
        follow.chain_index = previous.chain_index + 1
        follow.incident_id = previous.incident_id
        follow.open_rule = "follow-on"
        cam.stretch = follow
        if self.settings.pictures_enabled:
            chooser = StretchPictures(self.settings, follow.id, cam.camera, t)
            self.pictures[follow.id] = chooser
            self.records.extend(chooser.open(None, None))
        self.counters["follow_ons"] += 1
        incident = self._incident(previous.incident_id)
        if incident is not None:
            incident.has_follow_on = True
            incident.stretches.append(follow)
            self._emit("incident", **incident.to_record())
        self._emit("stretch", **follow.to_record())

    def _spot_event(self, cam: CameraState, event) -> None:
        spot = event.spot
        self.counters[f"spots_{event.kind}"] += 1
        record = {"camera": cam.camera, "t": event.t, "event": event.kind, "spot": spot}
        stretch = cam.stretch
        if event.kind == "departed":
            since = spot.get("became_t") or spot.get("first_seen_t")
            fact = f"the vehicle parked since {clock_text(float(since))} is no longer seen"
            record["fact"] = fact
            if stretch is not None and not stretch.movement:
                stretch.facts.append(fact)
        elif event.kind == "promoted" and spot.get("kind") == "vehicle":
            if stretch is not None and spot.get("id") in stretch.vehicle_spot_ids:
                stretch.parked = True
        self._emit("spot", **record)

    def _incident_close_t(self, incident: Incident, now: float) -> float:
        last_close = max((stretch.closed_t or incident.start_t) for stretch in incident.stretches)
        if now - incident.start_t >= self.settings.incident_join_age_s:
            return max(last_close, min(now, incident.start_t + self.settings.incident_join_age_s))
        expiries = [expires for _a, expires, _c, _w in incident.anchors(self.settings)]
        return max(last_close, min(now, max(expiries))) if expiries else last_close


def replay(records: Iterable[dict[str, Any]], settings: ShadowSettings | None = None) -> ShadowEngine:
    """Run recorded inputs through a fresh engine (inputs sorted by time)."""
    engine = ShadowEngine(settings)
    for record in records:
        kind = record.get("type")
        t = float(record.get("t") or 0.0)
        if kind == "look":
            engine.look(Look.from_record(record))
        elif kind == "trigger":
            engine.trigger(str(record["camera"]), t, str(record.get("source") or ""))
        elif kind == "doorbell":
            engine.doorbell(str(record["camera"]), t)
        elif kind == "tick":
            engine.tick(t)
        elif kind == "restart":
            engine.interrupt_all(t)
        elif kind == "gap":
            end = record.get("end")
            engine.gap(str(record["camera"]), t, float(end) if end is not None else None, str(record.get("reason") or ""))
        elif kind == "gap_end":
            engine.gap_end(str(record["camera"]), t)
    return engine


__all__ = ["ShadowEngine", "Stretch", "KindFacts", "LookSummary", "replay", "LOOK_OK"]
