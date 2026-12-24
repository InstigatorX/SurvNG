"""Decide which recorded object a live-only object is.

A live look and the recorded look of the same moment show the same scene, so
the same thing is in the same place in both. The frames closest in time settle
it. Everything one frame holds is stored together: whatever else could claim
the place is known when a pair is judged.

Only an object that was never seen in the recording is moved. Two recorded
histories are never joined here, so a wrong link misplaces live looks and
nothing more.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

LIVE_SOURCES = frozenset({"live_discovery", "live_fast_path", "live_fallback"})
RECORDED_SOURCE = "recorded_main"
# The recording is analyzed every half second around an event, so its nearest
# frame is at most this far from a live look.
LINK_SECONDS = 0.25
LINK_OVERLAP = 0.65
# Another object that covers the place this well makes the match unclear.
RIVAL_OVERLAP = 0.5
# Looks at one live frame carry the same capture time.
SAME_FRAME_SECONDS = 0.001

Overlap = Callable[[dict[str, Any], dict[str, Any]], float]


class Look(NamedTuple):
    object_id: str
    captured: float
    payload: dict[str, Any]


def live_links(looks: Iterable[Look], movable: set[str], overlap: Overlap) -> dict[str, str]:
    """Return ``{live-only object: the recorded object it is}``.

    ``movable`` names the live-only objects to place. ``looks`` holds all of
    theirs and every other look near those. Whatever is unclear stays apart.
    """
    looks = list(looks)
    recorded = [look for look in looks if look.payload.get("frame_source") == RECORDED_SOURCE]
    live = [look for look in looks if look.payload.get("frame_source") in LIVE_SOURCES]
    placed = defaultdict(list)
    for look in live:
        if look.object_id in movable:
            placed[look.object_id].append(_places(look, recorded, overlap))
    links = {}
    for object_id, places in placed.items():
        fits = {target for place in places for target, (score, _) in place.items() if score >= RIVAL_OVERLAP}
        if len(fits) != 1:
            continue
        target = fits.pop()
        seen = [place[target] for place in places if target in place]
        if min(score for score, _ in seen) < RIVAL_OVERLAP or max(score for score, _ in seen) < LINK_OVERLAP:
            continue  # Somewhere else at one of the moments, or a poor match.
        own = [look for look in live if look.object_id == object_id]
        if all(look.payload.get("frame_geometry_trusted") is True for look in own) and not any(
            _rival(look, place[target][1], live, overlap) for look, place in zip(own, places, strict=True) if target in place
        ):
            links[object_id] = target
    return links


def _places(look: Look, recorded: list[Look], overlap: Overlap) -> dict[str, tuple[float, Look]]:
    """Each recorded object near this moment: how well it covers the look, and its closest look."""
    nearest: dict[str, tuple[float, Look]] = {}
    for other in recorded:
        distance = abs(other.captured - look.captured)
        if distance <= LINK_SECONDS and other.payload.get("label") == look.payload.get("label"):
            if other.object_id not in nearest or distance < nearest[other.object_id][0]:
                nearest[other.object_id] = distance, other
    return {object_id: (overlap(look.payload, other.payload), other) for object_id, (_, other) in nearest.items()}


def _rival(look: Look, match: Look, live: list[Look], overlap: Overlap) -> bool:
    """Whether another object in the same live frame could be the recorded one too."""
    return any(
        other.object_id != look.object_id
        and abs(other.captured - look.captured) <= SAME_FRAME_SECONDS
        and other.payload.get("label") == look.payload.get("label")
        and overlap(other.payload, match.payload) >= RIVAL_OVERLAP
        for other in live
    )
