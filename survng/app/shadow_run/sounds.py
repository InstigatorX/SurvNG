"""Would-be sounds: recorded, never sent.

The phone would sound when a kind becomes present on a camera where that
kind has not been present for ``sound_absent_s`` of looked time, and on each
doorbell press that passes the copy, cooldown and rate rules. Sounds within
one incident are spaced; causes waiting when the spacing ends merge into one.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .grouping import Incident
from .settings import ShadowSettings


@dataclass
class DoorbellFilter:
    settings: ShadowSettings
    last_copy_t: float | None = None
    last_sound_t: float | None = None
    sounded: deque[float] = field(default_factory=deque)

    def press(self, t: float) -> str:
        """Classify one press: ``copy``, ``cooldown``, ``rate`` or ``sound``."""
        s = self.settings
        if self.last_copy_t is not None and t - self.last_copy_t < s.doorbell_copy_s:
            self.last_copy_t = t
            return "copy"
        self.last_copy_t = t
        if self.last_sound_t is not None and t - self.last_sound_t < s.doorbell_cooldown_s:
            return "cooldown"
        while self.sounded and t - self.sounded[0] >= s.doorbell_rate_window_s:
            self.sounded.popleft()
        if len(self.sounded) >= s.doorbell_max_presses:
            return "rate"
        self.sounded.append(t)
        self.last_sound_t = t
        return "sound"


def offer_cause(incident: Incident, cause: dict[str, Any], *, t: float, settings: ShadowSettings) -> dict[str, Any] | None:
    """Offer a sound cause to its incident; return a sound record if it sounds now."""
    if incident.last_sound_t is None or t - incident.last_sound_t >= settings.sound_spacing_s:
        incident.last_sound_t = t
        return {"t": t, "incident": incident.id, "causes": [cause]}
    incident.pending_causes.append(cause)
    return None


def release_pending(incident: Incident, *, now: float, settings: ShadowSettings) -> dict[str, Any] | None:
    """Sound the merged waiting causes once the spacing has ended."""
    if not incident.pending_causes or incident.last_sound_t is None:
        return None
    due = incident.last_sound_t + settings.sound_spacing_s
    if now < due:
        return None
    causes, incident.pending_causes = incident.pending_causes, []
    incident.last_sound_t = due
    return {"t": due, "incident": incident.id, "causes": causes}
