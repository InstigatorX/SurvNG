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
from dataclasses import dataclass, field
from itertools import chain
from operator import itemgetter
from typing import Any, NamedTuple

LIVE_SOURCES = frozenset({"live_discovery", "live_fast_path", "live_fallback"})
RECORDED_SOURCE = "recorded_main"
# The recording is analyzed every half second around an event, so its nearest
# frame is at most this far from a live look.
LINK_SECONDS = 0.25
# A partial detection needs a full look on either side, at most one
# recording sample apart. These neighbors never compete for the live look.
SAMPLE_SECONDS = 2 * LINK_SECONDS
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
    track_key: str = ""
    observation_id: str = ""


@dataclass
class LinkContext:
    """Additional evidence and constraints for the rest of one projection."""

    stored_neighbors: Callable[[Look], Iterable[Look]]
    withheld: set[tuple[str, str]] = field(default_factory=set)
    partial_pairs: set[tuple[str, str]] = field(default_factory=set)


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


def contested(score: float, rival: float) -> bool:
    """A nearby match must be the only passing edge with room above the runner-up."""
    return rival >= RIVAL_OVERLAP and (rival >= LINK_OVERLAP or score - rival < LINK_OVERLAP - RIVAL_OVERLAP)


def live_links(looks: Iterable[Look], movable: set[str], overlap: Overlap, *,
               context: LinkContext | None = None) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Return ``{live-only object: the recorded object it is}`` and the pairs that are not one.

    ``movable`` names the live-only objects to place. ``looks`` holds all of
    theirs and every other look near those. A pair is not one when the two were
    in different places at a moment they were both seen. A pair in neither
    result is unclear: more than one fits, the overlap is poor, or no look of
    the one is near a look of the other. The context collects contested
    pairs so the nearby rule cannot decide them from a partial frame.
    """
    looks = list(looks)
    recorded = _ByMoment(look for look in looks if look.payload.get("frame_source") == RECORDED_SOURCE)
    live = [look for look in looks if look.payload.get("frame_source") in LIVE_SOURCES]
    rivals = _ByMoment(live)
    competing = set()
    placed: dict[str, dict[str, list[tuple[float, Look, Look]]]] = defaultdict(lambda: defaultdict(list))
    for look in live:
        if look.object_id not in movable:
            continue
        trusted = look.payload.get("frame_geometry_trusted") is True
        if not trusted and context is None:
            continue
        places = _places(look, recorded, overlap, context)
        for target, (score, match) in places.items():
            if score >= RIVAL_OVERLAP:
                # The same track support that admits a partial box must also
                # count for every other subject claiming that box.
                rival = max((_place_score(other, match, recorded, overlap, context)
                             for _, _, other in rivals.near(look, SAME_FRAME_SECONDS)
                             if other.object_id != look.object_id), default=0.0)
                if rival >= RIVAL_OVERLAP:
                    competing.add((look.object_id, target))
                # An exact pair can still be clear to the nearby rule beside
                # a second, weakly overlapping pair.
                if context is not None and (contested(score, rival) or any(
                    contested(score, other) for key, (other, _) in places.items() if key != target
                )):
                    context.withheld.add((look.object_id, target))
            if trusted:
                placed[look.object_id][target].append((score, look, match))
    links, apart = {}, set()
    for object_id, shared in placed.items():
        fits = [target for target, moments in shared.items() if max(moments, key=_score)[0] >= RIVAL_OVERLAP]
        for target, moments in shared.items():
            if min(moments, key=_score)[0] < RIVAL_OVERLAP:
                apart.add((object_id, target))
            elif (len(fits) == 1 and max(moments, key=_score)[0] >= LINK_OVERLAP
                  and (object_id, target) not in competing):
                if context is not None:
                    if (object_id, target) in context.withheld:
                        continue
                    # A later batch can complete the bracket after both
                    # objects have been persisted. Exempt only the exact
                    # observation pair corroborated here from the join veto.
                    for score, look, match in moments:
                        if (score >= LINK_OVERLAP and abs(look.captured - match.captured) <= .01
                                and overlap(look.payload, match.payload) < RIVAL_OVERLAP):
                            context.partial_pairs.add((match.observation_id, look.observation_id))
                links[object_id] = target
    return links, apart


def _score(moment: tuple[float, Look, Look]) -> float:
    return moment[0]


def normalized_box(item: dict[str, Any]) -> list[float]:
    box = item["box"]
    width, height = float(item.get("detection_frame_width") or 1), float(item.get("detection_frame_height") or 1)
    return [float(box[k]) / (width if k.startswith("x") else height) for k in ("x1", "y1", "x2", "y2")]


def _centered_inside(small: dict[str, Any], large: dict[str, Any]) -> bool:
    """A scale change alone: full containment and centers within a tenth of each side."""
    try:
        inner, outer = normalized_box(small), normalized_box(large)
    except (KeyError, TypeError, ValueError):
        return False
    for axis in (0, 1):
        start, end = outer[axis], outer[axis + 2]
        left, right = inner[axis], inner[axis + 2]
        if not (start <= left < right <= end and abs((left + right - start - end) / 2) <= (end - start) * .1):
            return False
    return True


def _partial_score(look: Look, match: Look, recorded: _ByMoment, overlap: Overlap, context: LinkContext | None) -> float:
    """A centered, cropped box needs independent support from the very same track."""
    if (not match.track_key or match.payload.get("frame_timestamp_exact") is not True
            or not _centered_inside(match.payload, look.payload)):
        return 0.0
    # The normal time-index read stops at LINK_SECONDS. Only a contained
    # box on an existing track needs two additional indexed neighbors.
    stored = context.stored_neighbors(match) if context and match.track_key != match.object_id else ()
    nearby = (other for _, _, other in recorded.near(match, SAMPLE_SECONDS))
    neighbors: dict[bool, tuple[float, Look]] = {}
    for other in chain(nearby, stored):
        distance = abs(other.captured - match.captured)
        if (distance <= SAME_FRAME_SECONDS or other.object_id != match.object_id
                or other.track_key != match.track_key):
            continue
        side = other.captured < match.captured
        if side not in neighbors or distance < neighbors[side][0]:
            neighbors[side] = distance, other
    if len(neighbors) != 2 or any(
        other.payload.get("frame_timestamp_exact") is not True or other.payload.get("frame_source") != RECORDED_SOURCE
        or other.payload.get("label") != look.payload.get("label") for _, other in neighbors.values()
    ):
        return 0.0
    support = min(overlap(look.payload, other.payload) for _, other in neighbors.values())
    return support if support >= LINK_OVERLAP else 0.0


def _place_score(look: Look, match: Look, recorded: _ByMoment, overlap: Overlap, context: LinkContext | None) -> float:
    score = overlap(look.payload, match.payload)
    if 0 < score < LINK_OVERLAP and look.payload.get("frame_geometry_trusted") is True:
        return max(score, _partial_score(look, match, recorded, overlap, context))
    return score


def _places(look: Look, recorded: _ByMoment, overlap: Overlap, context: LinkContext | None) -> dict[str, tuple[float, Look]]:
    """Each recorded object near this moment: how well it covers the look, and its closest look."""
    nearest: dict[str, tuple[float, int, Look]] = {}
    for candidate in recorded.near(look, LINK_SECONDS):
        _, _, other = candidate
        if other.object_id not in nearest or candidate < nearest[other.object_id]:
            nearest[other.object_id] = candidate
    return {target: (_place_score(look, match, recorded, overlap, context), match)
            for target, (_, _, match) in nearest.items()}
