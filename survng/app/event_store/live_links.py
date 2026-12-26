"""Decide which recorded object a live-only object is.

A live look and the recorded look of the same moment show the same scene, so
the same thing is in the same place in both. The frames closest in time settle
it. Everything one frame holds is stored together: whatever else could claim
the place is known when a pair is judged.

Only an object that was never seen in the recording is moved, and only by
looks whose place in the recorded picture is known. What cannot be judged here
is left to the rule for nearby looks.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable
from operator import itemgetter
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
# Two looks at one frame that agree this well are one look, found twice.
SAME_LOOK_OVERLAP = 0.95

Overlap = Callable[[dict[str, Any], dict[str, Any]], float]


class Look(NamedTuple):
    object_id: str
    captured: float
    payload: dict[str, Any]


class _ByMoment:
    """Index one source by label and time, preserving input order to break ties."""

    def __init__(self, looks: Iterable[Look]):
        self._labels: dict[str | None, list[tuple[float, int, Look]]] = defaultdict(list)
        for order, look in enumerate(looks):
            self._labels[look.payload.get("label")].append((look.captured, order, look))
        for entries in self._labels.values():
            entries.sort()

    def near(self, look: Look, seconds: float) -> Iterable[tuple[float, int, Look]]:
        entries = self._labels.get(look.payload.get("label"))
        if not entries:
            return
        first = bisect_left(entries, look.captured - seconds, key=itemgetter(0))
        end = bisect_right(entries, look.captured + seconds, key=itemgetter(0))
        for i in range(first, end):
            captured, order, other = entries[i]
            distance = abs(captured - look.captured)
            if distance <= seconds:
                yield distance, order, other


def same_live_look(look: Look, other: Look, overlap: Overlap) -> bool:
    """Whether two checks of one live frame found the same thing."""
    return (
        abs(other.captured - look.captured) <= SAME_FRAME_SECONDS
        and look.payload.get("frame_source") in LIVE_SOURCES
        and other.payload.get("frame_source") in LIVE_SOURCES
        and other.payload.get("label") == look.payload.get("label")
        and overlap(look.payload, other.payload) >= SAME_LOOK_OVERLAP
    )


def live_links(looks: Iterable[Look], movable: set[str], overlap: Overlap) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Return ``{live-only object: the recorded object it is}`` and the pairs that are not one.

    ``movable`` names the live-only objects to place. ``looks`` holds all of
    theirs and every other look near those. A pair is not one when the two were
    in different places at a moment they were both seen. A pair in neither
    result is unclear: more than one fits, the overlap is poor, or no look of
    the one is near a look of the other.
    """
    looks = list(looks)
    recorded = _ByMoment(look for look in looks if look.payload.get("frame_source") == RECORDED_SOURCE)
    live = [look for look in looks if look.payload.get("frame_source") in LIVE_SOURCES]
    rivals = _ByMoment(live)
    placed: dict[str, dict[str, list[tuple[float, Look, Look]]]] = defaultdict(lambda: defaultdict(list))
    for look in live:
        if look.object_id in movable and look.payload.get("frame_geometry_trusted") is True:
            for target, (score, match) in _places(look, recorded, overlap).items():
                placed[look.object_id][target].append((score, look, match))
    links, apart = {}, set()
    for object_id, shared in placed.items():
        fits = [target for target, moments in shared.items() if max(moments, key=_score)[0] >= RIVAL_OVERLAP]
        for target, moments in shared.items():
            if min(moments, key=_score)[0] < RIVAL_OVERLAP:
                apart.add((object_id, target))
            elif len(fits) == 1 and max(moments, key=_score)[0] >= LINK_OVERLAP and not any(
                _rival(look, match, rivals, overlap) for _, look, match in moments
            ):
                links[object_id] = target
    return links, apart


def _score(moment: tuple[float, Look, Look]) -> float:
    return moment[0]


def _places(look: Look, recorded: _ByMoment, overlap: Overlap) -> dict[str, tuple[float, Look]]:
    """Each recorded object near this moment: how well it covers the look, and its closest look."""
    nearest: dict[str, tuple[float, int, Look]] = {}
    for candidate in recorded.near(look, LINK_SECONDS):
        _, _, other = candidate
        if other.object_id not in nearest or candidate < nearest[other.object_id]:
            nearest[other.object_id] = candidate
    return {object_id: (overlap(look.payload, other.payload), other) for object_id, (_, _, other) in nearest.items()}


def _rival(look: Look, match: Look, live: _ByMoment, overlap: Overlap) -> bool:
    """Whether another object in the same live frame could be the recorded one too."""
    return any(
        other.object_id != look.object_id and overlap(other.payload, match.payload) >= RIVAL_OVERLAP
        for _, _, other in live.near(look, SAME_FRAME_SECONDS)
    )
