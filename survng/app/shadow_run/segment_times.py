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

Those media times are then given to the clock as it was fixed (it holds a sudden lasting delay apart,
and only follows drift around it), and the labels are corrected by how far the two clocks part from the
first cut it holds. Real delays arrive in steps of 1 to 5 s that add up, some led by smaller ones. The
recorder cannot tell those from jitter, but here the outcome is known: only a generation in which the
fixed clock holds a delay is corrected, and there steps from SMALL_JUMP_S count too. An episode ends with the recorder generation, or once the delay has cleared and the old clock
has stopped walking back. (It stops a little short, by less than the usual lag; that remainder is left
in the labels.) Drift, late starts and everything before a delay are left as the recorder wrote them.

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

SMALL_JUMP_S = 0.5  # a lasting jump in lag that counts once a larger one shows the delivery was delayed
SMALL_OVER_S = 0.3
AROUND = 6  # segments whose lag is taken together: one odd write time does not count
SETTLED_FOR_S = 180.0  # after a delay the clock steps back every minute: this long without one, it is done
MIN_SHIFT_S = 0.01
LEVEL_JUMP_S = 0.6  # a change of lag within a minute that no clock step explains
WRITTEN_AFTER_S = (0.0, 0.2, 0.4, -0.2)  # last write against when the recorder saw the file end
_STEM = re.compile(r"[0-9]{8}-[0-9]{6}\.[0-9]{6}[+-][0-9]{4}-(?P<generation>[0-9a-f]{32})-(?P<seq>[0-9]{9,10})")


@dataclass
class Episode:
    camera: str
    source: str
    generation: str
    start: float  # labelled start of the first corrected segment
    end: float  # labelled end of the last corrected segment
    largest: float  # the largest correction, seconds
    delay: float  # the longest delay behind it

    def to_record(self) -> dict[str, Any]:
        return {"camera": self.camera, "stream": self.source, "generation": self.generation[:8],
                "from": round(self.start, 3), "to": round(self.end, 3),
                "largest_correction_s": round(self.largest, 2), "longest_delay_s": round(self.delay, 2)}


def identity(path: str) -> tuple[str, int] | None:
    match = _STEM.fullmatch(Path(path).stem)
    return (match["generation"], int(match["seq"])) if match else None


class _Clock:
    """No steps: labels stay on the media clock."""

    def __init__(self) -> None:
        self.shift = 0.0
        self.held = 0.0
        self.changed = 0.0
        self.samples: deque[tuple[float, float]] = deque()

    def observe(self, offset: float, elapsed: float) -> None:
        if self.samples and elapsed - self.samples[-1][0] < 1:
            return
        if self.samples and elapsed - self.samples[-1][0] > 600:
            self.samples.clear()
        self.samples.append((elapsed, self.expected(elapsed, elapsed - offset)))
        while len(self.samples) > 6 and self.samples[0][0] < elapsed - 600:
            self.samples.popleft()
        if len(self.samples) >= 6:
            self.step(elapsed, elapsed - self.samples[0][0])

    def expected(self, elapsed: float, error: float) -> float:
        return error

    def step(self, elapsed: float, span: float) -> None:
        pass


class _ClockV31(_Clock):
    """The recorder's clock from 15 Dec, and on v3.1 since."""

    EARLY_S, LATE_S = 0.05, 1.0

    def step(self, elapsed: float, span: float) -> None:
        if elapsed - self.changed < 59:
            return
        errors = sorted(error - self.shift for _, error in self.samples)
        step = min(0.25, max(0.05, span / (len(self.samples) - 1) / 1200))
        if errors[2] < -self.EARLY_S:
            self.shift -= min(step, -errors[2])
            self.changed = elapsed
        elif span >= 480 and errors[0] > self.LATE_S:
            self.shift += step
            self.changed = elapsed


class _ClockV30(_Clock):
    """The recorder's clock on v3.0 from 19 Dec."""

    EARLY_S, LATE_S = 0.04, 0.04

    def step(self, elapsed: float, span: float) -> None:
        if elapsed - self.changed < 29:
            return
        errors = sorted(error - self.shift for _, error in list(self.samples)[-6:])
        since = elapsed - self.samples[-2][0]
        if errors[2] < -self.EARLY_S:
            self.shift -= min(max(0.25, since * 0.002), -errors[2])
            self.changed = elapsed
        elif span >= 240 and errors[0] > self.LATE_S:
            self.shift += min(errors[0], 0.002 * max(29.0, since))
            self.changed = elapsed


class _ReadV31(_ClockV31):
    """v3.1's clock read back from write times. The recorder stops stepping right at its limits, and there a
    write time that differs by a hair would add a step every minute that it never made. (Where none does,
    the clock itself reads its last step too.)"""

    EARLY_S, LATE_S = 0.08, 1.03


class _ReadV30(_ClockV30):
    """The same for v3.0's: write times are too coarse for its 0.04 s."""

    EARLY_S, LATE_S = 0.1, 0.15


class _Holds(_Clock):
    """The fix for delays, as first written for v3.0 and v3.1: a lasting jump in lateness is held apart,
    and until it is over the clock is given the arrivals to expect from the drift before it."""

    JUMP_S, JUMP_DRIFT, CUTS = 1.0, 0.002, 6
    MAX_DRIFT = 0.00002  # the cameras drift about 1 s a day (12 ppm); a steeper history is noise
    OVER_S = 1.0
    DRIFT_ERROR, DRIFT_ERROR_S = 0.00005, 1.5
    HISTORY_S, HISTORY_LEAST_S = 300.0, 1800.0

    def __init__(self, small: bool = False) -> None:
        super().__init__()
        self.jump_s = SMALL_JUMP_S if small else self.JUMP_S
        self.over_s = min(SMALL_OVER_S, self.OVER_S) if small else self.OVER_S
        self.level: tuple[float, float] | None = None
        self.late: deque[float] = deque(maxlen=self.CUTS)
        self.history: deque[tuple[float, float]] = deque(maxlen=72)
        self.drift = 0.0

    def observe(self, offset: float, elapsed: float) -> None:
        super().observe(offset, elapsed)
        if not self.late:
            self.level = min(list(self.samples)[-self.CUTS:], key=lambda sample: sample[1])
            if not self.history or elapsed - self.history[-1][0] >= self.HISTORY_S:
                self.history.append(self.level)

    def expected(self, elapsed: float, error: float) -> float:
        if self.level is None:
            return error
        since = elapsed - self.level[0]
        if not self.held:
            if error - self.level[1] <= self.jump_s + self.JUMP_DRIFT * since:
                self.late.clear()
                return error
            self.late.append(error)
            if len(self.late) < self.CUTS:
                return error
            self.drift = 0.0
            if self.history[-1][0] - self.history[0][0] >= self.HISTORY_LEAST_S:
                slope = statistics.linear_regression(*zip(*self.history, strict=True)).slope
                self.drift = min(self.MAX_DRIFT, max(-self.MAX_DRIFT, slope))
            for index in range(1, min(self.CUTS, len(self.samples) + 1)):
                at, _error = self.samples[-index]
                self.samples[-index] = (at, self.level[1] + self.drift * (at - self.level[0]))
        else:
            self.late.append(error)
        due = self.level[1] + self.drift * since
        if error <= due + self.over_s + min(self.DRIFT_ERROR_S, self.DRIFT_ERROR * since):
            self.held = 0.0
            self.late.clear()
            return error
        self.held = min(self.late) - due
        return due


class _HoldsV31(_Holds, _ReadV31):
    pass


class _HoldsV30(_Holds, _ReadV30):
    OVER_S = 0.2


def _clock_steps(items: list[tuple[int, dict[str, Any]]],
                 lags: list[float]) -> tuple[list[float], type[_Holds] | None, float]:
    """The recorder clock's shift at each segment, relative to the first one here; that clock with the fix
    (None if the labels were never moved); and how much later than the recorder saw them files were written.

    With the right steps added back the lag is flat but for the jumps where delivery changed."""
    best: tuple[float, list[float], type[_Holds] | None, float] | None = None
    trials: list[tuple[type[_Clock], type[_Holds] | None, float]] = [(_Clock, None, 0.0), (_ClockV31, _HoldsV31, 0.0)]
    trials += [(_ReadV31, _HoldsV31, wrote) for wrote in WRITTEN_AFTER_S]
    trials += [(_ReadV30, _HoldsV30, wrote) for wrote in WRITTEN_AFTER_S]
    for old, fixed, wrote in trials:
        # The next file opens when this one closes: that is when the clock looks at its label.
        shifts = [shift for shift, _held in _run(items, old(), wrote)]
        level = [statistics.median(lag + shift for lag, shift in zip(lags[i:i + AROUND], shifts[i:i + AROUND]))
                 for i in range(0, len(lags), AROUND)]
        flat = [0.0]
        for a, b in zip(level, level[1:]):
            flat.append(flat[-1] + (b - a if abs(b - a) < LEVEL_JUMP_S else 0.0))
        unexplained = sum(abs(b - a) for a, b in zip(flat, flat[10:]))  # over about 10 min of 10 s cuts
        if best is None or unexplained < best[0]:
            best = (unexplained, shifts, fixed, wrote)
    assert best is not None
    return best[1], best[2], best[3]


def _run(items: list[tuple[int, dict[str, Any]]], clock: _Clock, wrote: float,
         shifts: list[float] | None = None) -> list[tuple[float, float]]:
    """A clock's (shift, delay held) at each segment. Without the steps that moved the labels (``shifts``),
    the clock's own are taken for them."""
    origin = float(items[0][1]["start_epoch"])
    out = [(0.0, 0.0)]
    for i in range(1, len(items)):
        if items[i][0] == items[i - 1][0] + 1:
            clock.observe(float(items[i][1]["start_epoch"]) - origin - (clock.shift if shifts is None else shifts[i]),
                          float(items[i - 1][1]["modified_at"]) - origin - wrote)
        out.append((clock.shift, clock.held))
    return out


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
        shifts, fixed, wrote = _clock_steps(items, lags)
        if fixed is None:
            continue
        sure = [held > 0 for _shift, held in _run(items, fixed(), wrote, shifts)]
        if not any(sure):
            continue
        steps = _run(items, fixed(small=True), wrote, shifts)
        starts = [float(row["start_epoch"]) for _seq, row in items]

        def settled(i: int, starts: list[float] = starts, shifts: list[float] = shifts) -> bool:
            later = bisect.bisect_left(starts, starts[i] + SETTLED_FOR_S)
            return later < len(starts) and shifts[later] >= shifts[i]

        first = None  # the first segment of the delay under way
        apart = 0.0  # how far the two clocks were apart before it
        for i in range(len(items) + 1):
            if i < len(items):
                shift, held = steps[i]
                creep = shifts[i] - shift - apart
                if first is None:
                    if held:
                        first = i
                    else:
                        apart += creep
                    continue
                if held or not (creep <= MIN_SHIFT_S or settled(i)):
                    continue
            if first is None:
                continue
            moved = {k: creep for k in range(first, i) if (creep := shifts[k] - steps[k][0] - apart) > MIN_SHIFT_S}
            if moved and any(sure[first:i]):
                out.update((str(items[k][1]["path"]), creep) for k, creep in moved.items())
                episodes.append(Episode(camera, source, generation, starts[min(moved)],
                                        float(items[max(moved)][1]["end_epoch"]), max(moved.values()),
                                        max(held for _shift, held in steps[first:i])))
            if i < len(items):
                first, apart = None, shifts[i] - steps[i][0]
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
