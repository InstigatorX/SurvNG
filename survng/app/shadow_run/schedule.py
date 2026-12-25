"""When to look. Pure: it plans looks from triggers and open stretches.

For a trigger at ``t0`` on a camera with no open stretch: ring frames at
t0-2 s and t0-1 s, live frames at t0, +0.5, +1, +3, +5 and +8 s. A later
trigger extends the window with live looks at +3, +5 and +8 s, kept at least
``chatter_spacing_s`` apart. An open stretch is watched once a second for its
first 20 s, then once every 2 s. On CPU fallback a window is limited to 5
passes and watching to one look every 4 s.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .settings import ShadowSettings

RING = "ring"
LIVE = "live"


@dataclass(order=True)
class PlannedLook:
    due_t: float
    target_t: float = field(compare=False)
    camera: str = field(compare=False)
    kind: str = field(compare=False)  # ring | live
    reason: str = field(compare=False, default="window")


class LookPlanner:
    def __init__(self, settings: ShadowSettings) -> None:
        self.settings = settings
        self.pending: dict[str, list[PlannedLook]] = {}
        self.last_watch: dict[str, float] = {}

    def has_pending(self, camera: str) -> bool:
        return bool(self.pending.get(camera))

    def startup_look(self, camera: str, now: float) -> None:
        self.pending.setdefault(camera, []).append(PlannedLook(now, now, camera, LIVE, "startup"))

    def on_trigger(self, camera: str, t: float, *, window_active: bool, stretch_open: bool, cpu: bool,
                   ring: bool = True) -> int:
        """Plan the looks a trigger buys. Returns how many were added."""
        if stretch_open:
            return 0  # absorbed: the open stretch's watch looks cover it
        s = self.settings
        queue = self.pending.setdefault(camera, [])
        added: list[PlannedLook] = []
        if not window_active:
            # A fresh window, even if an unrelated look (say, the start-up
            # look) is still queued; it only drops looks already planned.
            # A window started by a look that already ran (a sweep) needs no
            # earlier ring frames: they are older than that look's frame.
            for offset in (s.ring_offsets_s if ring else ()):
                added.append(PlannedLook(t, t + offset, camera, RING))
            for offset in s.live_offsets_s:
                added.append(PlannedLook(t + offset, t + offset, camera, LIVE))
            if cpu:
                added = added[: s.cpu_window_max_passes]
            planned = [(item.kind, item.target_t) for item in queue]
            added = [
                item for item in added
                if not any(kind == item.kind and abs(target - item.target_t) < 0.25 for kind, target in planned)
            ]
        else:
            planned_live = [item.target_t for item in queue if item.kind == LIVE]
            for offset in s.extend_offsets_s:
                target = t + offset
                if all(abs(target - other) >= s.chatter_spacing_s for other in planned_live):
                    added.append(PlannedLook(target, target, camera, LIVE, "extend"))
                    planned_live.append(target)
            if cpu:
                room = max(0, s.cpu_window_max_passes - len(queue))
                added = added[:room]
        queue.extend(added)
        queue.sort()
        return len(added)

    def sweep_lookback(self, camera: str, t: float) -> list[PlannedLook]:
        """Recorded frames before a sweep at ``t`` (sweep_followups_s below zero), to look at first.

        Empty with the default setting, so the live sweep is unchanged.
        """
        return [PlannedLook(t, t + offset, camera, RING, "sweep_followup")
                for offset in sorted(self.settings.sweep_followups_s) if offset < 0]

    def on_empty_sweep(self, camera: str, t: float) -> int:
        """A sweep at ``t`` found nothing: plan looks at sweep_followups_s above zero. Returns how many.

        Adds nothing with the default (empty) setting.
        """
        added = [PlannedLook(t + offset, t + offset, camera, LIVE, "sweep_followup")
                 for offset in sorted(self.settings.sweep_followups_s) if offset > 0]
        if added:
            queue = self.pending.setdefault(camera, [])
            queue.extend(added)
            queue.sort()
        return len(added)

    def due(self, camera: str, now: float, *, stretch_opened_t: float | None, cpu: bool) -> list[PlannedLook]:
        """Looks due on ``camera`` now, in order."""
        s = self.settings
        queue = self.pending.get(camera) or []
        ready = [item for item in queue if item.due_t <= now]
        if ready:
            self.pending[camera] = [item for item in queue if item.due_t > now]
        if stretch_opened_t is not None:
            # An open stretch is watched; window looks still planned are dropped
            # once watching starts, so a camera never gets two looks at once.
            if cpu:
                interval = s.cpu_watch_interval_s
            elif now - stretch_opened_t < s.watch_fast_for_s:
                interval = s.watch_fast_interval_s
            else:
                interval = s.watch_slow_interval_s
            last = self.last_watch.get(camera)
            if not ready and (last is None or now - last >= interval * 0.95):
                ready.append(PlannedLook(now, now, camera, LIVE, "watch"))
            if ready:
                self.last_watch[camera] = now
        return ready
