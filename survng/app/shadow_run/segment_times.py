"""Replay-only correction of recording labels that crept while delivery was delayed.

The recorder names each segment ``anchor + media offset + shift``. Its clock (SegmentClock in
recording_process/segments.py) moves ``shift`` up while segments keep arriving late against their
labels, because a slow camera clock and delayed delivery look alike: v3.1 by about 0.05 s a minute
beyond 1 s of lateness, v3.0 by up to 0.12 s a minute beyond 0.04 s. When video suddenly arrives
several seconds late but keeps correct media times, the labels therefore creep later than the truth,
by up to the delay, and walk back only slowly after it clears.

The clock's decisions depend only on how late each segment closes against its label, which the index
holds (modified_at, start_epoch). So its steps are read back by running that same clock over the
index. The recordings span builds, so both clocks are kept here as they were (a later recorder's may
differ), and each recorder generation uses the one that explains its index best: with the right steps
added back, the lateness is flat except where delivery really changed. If the labels were never moved,
that explains it best and nothing is corrected. The labels' own differences are not used: a duration in
the index can be a guess taken from the next label, which hides or invents steps.

An episode starts where the lag behind the write time jumps by more than JUMP_S and stays there: a
slow camera clock grows it gradually and is left alone. From there the clock's steps are undone until
the delay has cleared and the clock has stopped walking back, or the recorder generation ends. (It
stops a little short, by less than the usual lag; that remainder is left in the labels.)

A camera clock that itself jumped back leaves the same trace, so a correction must be checked against
live looks before it is trusted (replay_days.prove_corrections). The recordings and the index are
never written, and the recorder is unchanged.
"""

from __future__ import annotations

import bisect
import re
import statistics
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

JUMP_S = 2.0  # a larger, lasting jump in lag starts an episode
AROUND = 6  # segments before and after a jump that must agree on it
CLEARED_S = 1.0  # delay left over that counts as cleared (the clock itself tolerates 1 s)
SETTLED_FOR_S = 180.0  # after a delay the clock steps back every minute: this long without one, it is done
MIN_SHIFT_S = 0.01
_STEM = re.compile(r"[0-9]{8}-[0-9]{6}\.[0-9]{6}[+-][0-9]{4}-(?P<generation>[0-9a-f]{32})-(?P<seq>[0-9]{9,10})")


@dataclass
class Episode:
    camera: str
    source: str
    generation: str
    start: float  # labelled start of the first corrected segment
    end: float  # labelled end of the last corrected segment
    largest: float  # the largest correction, seconds
    lag_jump: float  # the jump in lag that started it

    def to_record(self) -> dict[str, Any]:
        return {"camera": self.camera, "stream": self.source, "generation": self.generation[:8],
                "from": round(self.start, 3), "to": round(self.end, 3),
                "largest_correction_s": round(self.largest, 2), "lag_jump_s": round(self.lag_jump, 2)}


def identity(path: str) -> tuple[str, int] | None:
    match = _STEM.fullmatch(Path(path).stem)
    return (match["generation"], int(match["seq"])) if match else None


class _Clock:
    """No steps: labels stay on the media clock."""

    def __init__(self) -> None:
        self.shift = 0.0
        self.changed = 0.0
        self.samples: deque[tuple[float, float]] = deque()

    def observe(self, offset: float, elapsed: float) -> None:
        if self.samples and elapsed - self.samples[-1][0] < 1:
            return
        if self.samples and elapsed - self.samples[-1][0] > 600:
            self.samples.clear()
        self.samples.append((elapsed, elapsed - offset))
        while len(self.samples) > 6 and self.samples[0][0] < elapsed - 600:
            self.samples.popleft()
        if len(self.samples) >= 6:
            self.step(elapsed, elapsed - self.samples[0][0])

    def step(self, elapsed: float, span: float) -> None:
        pass


class _ClockV31(_Clock):
    """The recorder's clock from 15 Dec, and on v3.1 since."""

    def step(self, elapsed: float, span: float) -> None:
        if elapsed - self.changed < 59:
            return
        errors = sorted(error - self.shift for _, error in self.samples)
        step = min(0.25, max(0.05, span / (len(self.samples) - 1) / 1200))
        if errors[2] < -0.05:
            self.shift -= min(step, -errors[2])
            self.changed = elapsed
        elif span >= 480 and errors[0] > 1.0:
            self.shift += step
            self.changed = elapsed


class _ClockV30(_Clock):
    """The recorder's clock on v3.0 from 19 Dec."""

    LATE_S = 0.04

    def step(self, elapsed: float, span: float) -> None:
        if elapsed - self.changed < 29:
            return
        errors = sorted(error - self.shift for _, error in list(self.samples)[-6:])
        since = elapsed - self.samples[-2][0]
        if errors[2] < -0.04:
            self.shift -= min(max(0.25, since * 0.002), -errors[2])
            self.changed = elapsed
        elif span >= 240 and errors[0] > self.LATE_S:
            self.shift += min(errors[0], 0.002 * max(29.0, since))
            self.changed = elapsed


class _ReadV30(_ClockV30):
    """v3.0's clock read back from write times, which are too coarse for its 0.04 s: taking their noise for
    lateness would add steps the recorder never made."""

    LATE_S = 0.15


def _clock_steps(items: list[tuple[int, dict[str, Any]]], lags: list[float]) -> list[float]:
    """The recorder clock's shift at each segment, relative to the first one here."""
    origin = float(items[0][1]["start_epoch"])
    smooth = [statistics.median(lags[i:i + AROUND]) for i in range(0, len(lags), AROUND)]
    best: tuple[float, list[float]] | None = None
    for clock in (_Clock(), _ClockV31(), _ReadV30()):
        shifts = [0.0]
        for (seq, row), (next_seq, following) in zip(items, items[1:]):
            if next_seq == seq + 1:
                # The next file opens when this one closes: that is when the clock looks at its label.
                clock.observe(float(following["start_epoch"]) - origin - clock.shift,
                              float(row["modified_at"]) - origin)
            shifts.append(clock.shift)
        late = [lag + shift for lag, shift in zip(smooth, shifts[::AROUND])]
        unexplained = sum(abs(b - a) for a, b in zip(late, late[10:]))  # its change over about 10 min of 10 s cuts
        if best is None or unexplained < best[0]:
            best = (unexplained, shifts)
    assert best is not None
    return best[1]


def corrections(rows: Iterable[dict[str, Any]], camera: str = "",
                source: str = "") -> tuple[dict[str, float], list[Episode]]:
    """Seconds to subtract from each segment's labels (by path), and the corrected episodes.

    ``rows`` are one camera's segments of one stream with path, start_epoch, end_epoch and
    modified_at (the file's last write), in any order.
    """
    generations: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for row in rows:
        found = identity(str(row["path"]))
        if found is not None and row.get("modified_at") is not None:
            generations.setdefault(found[0], []).append((found[1], row))
    out: dict[str, float] = {}
    episodes: list[Episode] = []
    for generation, items in generations.items():
        items.sort(key=lambda item: item[0])
        lags = [float(row["modified_at"]) - float(row["end_epoch"]) for _seq, row in items]
        if max(lags) - min(lags) <= JUMP_S:
            continue
        shifts = _clock_steps(items, lags)
        starts = [float(row["start_epoch"]) for _seq, row in items]

        def settled(i: int, starts: list[float] = starts, shifts: list[float] = shifts) -> bool:
            later = bisect.bisect_left(starts, starts[i] + SETTLED_FOR_S)
            return later < len(starts) and shifts[later] >= shifts[i]

        episode: Episode | None = None
        before = base = 0.0  # the clock's shift and the usual lag before the episode
        for i, (_seq, row) in enumerate(items):
            lag = statistics.median(lags[i:i + AROUND])  # one odd write time does not count
            if episode is None:
                if i < AROUND or i + AROUND > len(items):
                    continue
                usual = statistics.median(lags[i - AROUND:i])
                if lags[i] - usual <= JUMP_S or lag - usual <= JUMP_S:
                    continue
                episode = Episode(camera, source, generation, 0.0, 0.0, 0.0, lag - usual)
                before, base = shifts[i - 1], usual
            creep = shifts[i] - before
            if lag + creep - base <= CLEARED_S and (creep <= MIN_SHIFT_S or settled(i)):
                if episode.largest:
                    episodes.append(episode)
                episode = None
                continue
            if creep > MIN_SHIFT_S:
                out[str(row["path"])] = creep
                episode.start = episode.start or float(row["start_epoch"])
                episode.end = float(row["end_epoch"])
                episode.largest = max(episode.largest, creep)
        if episode is not None and episode.largest:
            episodes.append(episode)
    episodes.sort(key=lambda e: e.start)
    return out, episodes


def apply(rows: list[dict[str, Any]], shifts: dict[str, float]) -> list[dict[str, Any]]:
    """Rows with their labels moved back by the corrections (copies; the inputs are left alone)."""
    out = []
    for row in rows:
        shift = shifts.get(str(row["path"]), 0.0)
        if shift:
            row = dict(row, start_epoch=float(row["start_epoch"]) - shift, end_epoch=float(row["end_epoch"]) - shift,
                       label_correction_s=round(shift, 3))
        out.append(row)
    return out


def corrected_spans(rows: Iterable[dict[str, Any]], margin_s: float) -> list[tuple[float, float]]:
    """The times whose content the corrections changed, before or after moving, widened and merged."""
    spans: list[tuple[float, float]] = []
    for row in sorted((r for r in rows if r.get("label_correction_s")), key=lambda r: float(r["start_epoch"])):
        a = float(row["start_epoch"]) - margin_s
        b = float(row["end_epoch"]) + float(row["label_correction_s"]) + margin_s
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    return spans
