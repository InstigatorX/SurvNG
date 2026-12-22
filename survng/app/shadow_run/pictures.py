"""Which frames a stretch keeps as pictures (the design's picture rule).

Pure: it chooses among looks the engine has already judged, and emits
``picture`` records. Each record carries an opaque ``payload`` (the encoded
frame, supplied by the runtime; ``None`` in replay) which the runtime writes
to disk. Nothing here decodes, tracks or compares pictures.

Slots, at most seven per stretch:

- **Before**: the newest earlier look at least 2 s ahead of the first subject
  frame with no in-zone subject of that kind (absent if none exists).
- **First**: the first confirmed frame; for a doorbell press, the look frame
  at press time.
- **Middle** (three): the best frame of the windows ending 10 s and 60 s after
  opening; an unused slot takes the window ending 240 s. Each would-be sound
  moment and each count rise reserves the best frame of the 3 s after it,
  overwriting a time-window pick when no slot is free.
- **Last**: one rolling slot, the best frame of the final 5 s of presence,
  rewritten in place, frozen at close.
- **After**: the look frame at close.

Ranking inside a window: kind first (person, then animal, then vehicle), then
confidence x capped box area x sharpness. Things at spots score nothing, so
every picture except Before, After and a doorbell First shows a present,
non-spot subject. Movement stretches keep three (First, one Middle, After).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .settings import ShadowSettings

KIND_RANK = {"person": 3, "animal": 2, "vehicle": 1}

BEFORE = "before"
FIRST = "first"
MIDDLE = "middle"
LAST = "last"
AFTER = "after"


def picture_rank(summary: Any) -> tuple[int, int, float]:
    """(kind rank, normal pass, score) of a look's best active (else present), non-spot subject; zeros if none.

    Within a kind, a subject the normal (full-frame) pass saw ranks above one
    only the crop pass saw, whatever their scores.

    In a stretch only the kinds active on the look count, so a kind in view
    that is not moving (a detector error sitting still) never wins a picture.
    """
    best = (0, 0, 0.0)
    active = getattr(summary, "active", None)
    for kind in (active if active is not None else getattr(summary, "present", ())) or ():
        kl = summary.kinds.get(kind)
        if kl is None or not kl.boxes:
            continue
        full = float(getattr(kl, "best_score_full", kl.best_score))
        candidate = (KIND_RANK.get(kind, 0), 1, full) if full > 0 else (KIND_RANK.get(kind, 0), 0, float(kl.best_score))
        if candidate > best:
            best = candidate
    return best


@dataclass
class _Pick:
    rank: tuple[int, int, float]
    summary: Any
    # The frame is kept with the pick: the engine drops frames from older
    # look summaries to bound memory, so a pick must not rely on them.
    payload: Any = None

    def __post_init__(self) -> None:
        if self.payload is None:
            self.payload = getattr(self.summary, "payload", None)


@dataclass
class _Window:
    start: float
    end: float
    reason: str
    kind: str  # window | spare | reserve | movement
    best: _Pick | None = None

    def offer(self, pick: _Pick) -> None:
        if self.start < pick.summary.t <= self.end and (self.best is None or pick.rank > self.best.rank):
            self.best = pick


@dataclass
class _Middle:
    key: str
    kind: str


@dataclass
class StretchPictures:
    settings: ShadowSettings
    stretch_id: str
    camera: str
    opened_t: float
    movement: bool = False
    first_pending: bool = False
    first_doorbell: bool = False
    windows: list[_Window] = field(default_factory=list)
    middles: list[_Middle] = field(default_factory=list)
    recent: list[_Pick] = field(default_factory=list)
    last_seq: int | None = None
    last_t: float | None = None
    have_first: bool = False
    dropped: int = 0
    closed: bool = False

    def __post_init__(self) -> None:
        self._plan_windows(self.opened_t)

    def _plan_windows(self, start: float) -> None:
        s = self.settings
        self.windows = [w for w in self.windows if w.kind == "reserve"]
        if self.movement:
            self.windows.append(_Window(start, start + s.movement_picture_middle_s, "movement", "movement"))
            return
        previous = start
        for end in s.picture_middle_windows_s:
            self.windows.append(_Window(previous, start + end, f"{end:g} s", "window"))
            previous = start + end
        spare = s.picture_spare_window_s
        self.windows.append(_Window(previous, start + spare, f"{spare:g} s", "spare"))

    # ----------------------------------------------------------- records
    def _record(self, slot: str, key: str, reason: str, summary: Any, *, replace: bool = False,
                payload: Any = None) -> dict[str, Any]:
        return {
            "type": "picture",
            "stretch_id": self.stretch_id,
            "camera": self.camera,
            "slot": slot,
            "key": key,
            "reason": reason,
            "replace": replace,
            "t": summary.t,
            "seq": summary.seq,
            "source": summary.source,
            "width": int(getattr(summary, "width", 0) or 0),
            "height": int(getattr(summary, "height", 0) or 0),
            "light": summary.light,
            "detections": list(getattr(summary, "frame_dets", ()) or ()),
            "payload": payload if payload is not None else getattr(summary, "payload", None),
        }

    # ------------------------------------------------------------- events
    def open(self, first: Any | None, before: Any | None) -> list[dict[str, Any]]:
        """A stretch opened on look ``first`` (None: the next look is First)."""
        out: list[dict[str, Any]] = []
        if before is not None:
            out.append(self._record(BEFORE, BEFORE, "before", before))
        if first is None:
            self.first_pending = True
        else:
            out.append(self._record(FIRST, FIRST, "confirmed", first))
            self.have_first = True
        return out

    def doorbell_first(self, at_press: Any | None) -> list[dict[str, Any]]:
        """First for a doorbell press: the look at press time, else the next look."""
        if self.have_first:
            return []
        if at_press is not None:
            self.have_first = True
            return [self._record(FIRST, FIRST, "doorbell", at_press)]
        self.first_pending = True
        self.first_doorbell = True
        return []

    def promote(self, summary: Any) -> list[dict[str, Any]]:
        """A Movement stretch became a normal one on ``summary``."""
        self.movement = False
        self.windows = [w for w in self.windows if w.kind == "reserve"]
        self._plan_windows(summary.t)
        return self._add_middle(_Pick(picture_rank(summary), summary), "confirmed", "reserve")

    def reserve(self, t: float, reason: str) -> None:
        if self.movement or self.closed:
            return
        self.windows.append(_Window(t - 1e-6, t + self.settings.picture_reserve_s, reason, "reserve"))

    def look(self, summary: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.closed:
            return out
        rank = picture_rank(summary)
        # A doorbell or Movement First may show nobody; any other First (a
        # follow-on's) waits for a look with a present subject.
        if self.first_pending and (self.first_doorbell or self.movement or rank > (0, 0, 0.0)):
            self.first_pending = False
            self.have_first = True
            reason = "doorbell" if self.first_doorbell else ("movement" if self.movement else "confirmed")
            out.append(self._record(FIRST, FIRST, reason, summary))
        if self.movement:
            pick = _Pick((1 if summary.motion else 0, 0, summary.t), summary)
            for window in self.windows:
                window.offer(pick)
        elif rank > (0, 0, 0.0):
            pick = _Pick(rank, summary)
            for window in self.windows:
                window.offer(pick)
            out.extend(self._roll_last(pick))
        out.extend(self.resolve(summary.t))
        return out

    def _roll_last(self, pick: _Pick) -> list[dict[str, Any]]:
        s = self.settings
        self.recent.append(pick)
        self.recent = [p for p in self.recent if pick.summary.t - p.summary.t <= s.picture_last_window_s]
        best = max(self.recent, key=lambda p: p.rank)
        if best.summary.seq == self.last_seq:
            return []
        if self.last_t is not None and pick.summary.t - self.last_t < s.picture_last_every_s:
            return []
        return [self._write_last(best)]

    def _write_last(self, best: _Pick) -> dict[str, Any]:
        replace = self.last_seq is not None
        self.last_seq = best.summary.seq
        self.last_t = best.summary.t
        return self._record(LAST, LAST, "final 5 s", best.summary, replace=replace, payload=best.payload)

    def resolve(self, now: float, *, closing: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        keep: list[_Window] = []
        for window in sorted(self.windows, key=lambda w: w.end):
            if window.end > now and not closing:
                keep.append(window)
                continue
            if window.best is None:
                continue
            if window.kind == "spare" and len(self.middles) >= 3:
                continue
            kind = "reserve" if window.kind == "reserve" else "window"
            out.extend(self._add_middle(window.best, window.reason, kind))
        self.windows = keep
        return out

    def _add_middle(self, pick: _Pick, reason: str, kind: str) -> list[dict[str, Any]]:
        if self.movement and self.middles:
            return []
        if len(self.middles) < 3:
            key = f"{MIDDLE}-{len(self.middles) + 1}"
            self.middles.append(_Middle(key, kind))
            return [self._record(MIDDLE, key, reason, pick.summary, payload=pick.payload)]
        if kind == "reserve":
            for slot in reversed(self.middles):
                if slot.kind == "window":
                    slot.kind = "reserve"
                    return [self._record(MIDDLE, slot.key, reason, pick.summary, replace=True, payload=pick.payload)]
        self.dropped += 1
        return []

    def close(self, after: Any | None, now: float) -> list[dict[str, Any]]:
        out = self.resolve(now, closing=True)
        if self.recent:
            best = max(self.recent, key=lambda p: p.rank)
            if best.summary.seq != self.last_seq:
                out.append(self._write_last(best))
        if after is not None:
            out.append(self._record(AFTER, AFTER, "close", after))
        self.closed = True
        return out
