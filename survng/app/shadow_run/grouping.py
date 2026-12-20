"""Stretches into incidents, by change anchors.

An incident claims nothing beyond "about the same time". A new stretch joins
an existing incident only when it opens close to a *change* on another camera
of that incident:

- within ``join_after_open_s`` of that camera opening its stretch or newly
  confirming a kind, or
- within ``join_after_ceased_s`` of that camera's last presence look for a
  kind that is no longer present there (the subject ceasing to be seen).

The same camera never joins its own earlier stretch, with one exception:
a stretch that closed because its subject stopped moving while still in
view ("stopped") lets that camera's next stretch join within
``join_after_ceased_s`` of the close, so a subject that stands still and
then moves on stays one incident.

Long unbroken presence is not a change, so it pulls nobody in. A vehicle
becoming a spot and a close at a bound are not anchors. Grouping is fixed at
open: nothing is merged, split or regrouped later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .settings import ShadowSettings

if TYPE_CHECKING:  # pragma: no cover
    from .engine import Stretch

# The anchor left by a stretch that closed while its subject stood still.
STOPPED = "stopped"


@dataclass
class Incident:
    id: str
    start_t: float
    stretches: list["Stretch"] = field(default_factory=list)
    has_follow_on: bool = False
    closed_t: float | None = None
    last_sound_t: float | None = None
    pending_causes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def cameras(self) -> list[str]:
        seen: list[str] = []
        for stretch in self.stretches:
            if stretch.camera not in seen:
                seen.append(stretch.camera)
        return seen

    def anchors(self, settings: ShadowSettings) -> list[tuple[float, float, str, str]]:
        """``(anchor_t, expires_t, camera, why)`` for every change anchor."""
        result: list[tuple[float, float, str, str]] = []
        for stretch in self.stretches:
            if stretch.follow_on:
                continue
            result.append((stretch.grouped_t, stretch.grouped_t + settings.join_after_open_s, stretch.camera, "opened"))
            for kind, facts in stretch.kinds.items():
                if facts.confirmed_t is not None and facts.confirmed_t > stretch.grouped_t:
                    result.append((facts.confirmed_t, facts.confirmed_t + settings.join_after_open_s, stretch.camera, f"confirmed {kind}"))
                ceased = facts.last_presence_t
                if ceased is not None and (stretch.closed_t is not None or not facts.present_now):
                    if stretch.end_reason != "bound":
                        result.append((ceased, ceased + settings.join_after_ceased_s, stretch.camera, f"ceased {kind}"))
            if stretch.closed_t is not None and stretch.end_reason == "quiet":
                for kind, end in stretch.end_facts.items():
                    if end.startswith("stopped"):
                        result.append((stretch.closed_t, stretch.closed_t + settings.join_after_ceased_s,
                                       stretch.camera, f"{STOPPED} {kind}"))
        return result

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start_t": self.start_t,
            "closed_t": self.closed_t,
            "cameras": self.cameras,
            "stretch_ids": [stretch.id for stretch in self.stretches],
            "stretches": len(self.stretches),
            "follow_ons": sum(1 for stretch in self.stretches if stretch.follow_on),
        }


def choose_incident(
    incidents: list[Incident], *, camera: str, t: float, settings: ShadowSettings,
) -> tuple[Incident | None, str]:
    """The incident a stretch opening on ``camera`` at ``t`` joins, if any."""
    best: tuple[float, Incident, str] | None = None
    for incident in incidents:
        if incident.closed_t is not None or incident.has_follow_on:
            continue
        if t - incident.start_t >= settings.incident_join_age_s:
            continue
        if len(incident.stretches) >= settings.incident_max_stretches:
            continue
        own_camera = camera in incident.cameras
        for anchor_t, expires_t, anchor_camera, why in incident.anchors(settings):
            if anchor_t > t or t > expires_t:
                continue
            stopped_here = anchor_camera == camera and why.startswith(f"{STOPPED} ")
            # The same camera never joins its own earlier stretch, unless that
            # stretch closed because its subject stopped moving in view.
            if (own_camera or anchor_camera == camera) and not stopped_here:
                continue
            if best is None or anchor_t > best[0]:
                best = (anchor_t, incident, f"{anchor_camera} {why}")
    if best is None:
        return None, ""
    return best[1], best[2]


def incident_can_close(incident: Incident, *, now: float, settings: ShadowSettings) -> bool:
    if incident.closed_t is not None:
        return False
    if any(stretch.closed_t is None for stretch in incident.stretches):
        return False
    if now - incident.start_t >= settings.incident_join_age_s:
        return True
    if incident.has_follow_on or len(incident.stretches) >= settings.incident_max_stretches:
        return True
    expiries = [expires for _anchor, expires, _camera, _why in incident.anchors(settings)]
    return not expiries or now > max(expiries)
