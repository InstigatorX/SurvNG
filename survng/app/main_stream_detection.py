"""Detection on a camera's main stream: which stream to read, and its clock.

Reading the stream that is also recorded lets a live frame carry the recorded
time of the identical video packet, instead of an estimate from its arrival.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable

from .packet_report import PacketReport

MAIN_RETRY_INITIAL_SECONDS = 60.0
MAIN_RETRY_MAX_SECONDS = 3600.0
# Main ran this long: its next failure is a new one, not the last one again.
MAIN_STEADY_SECONDS = 60.0
# Main ran this long: its next failure starts over with the short retry.
MAIN_HEALTHY_SECONDS = 600.0

RECORDING_MATCH_WAIT_SECONDS = 1.0
RECORDING_CLOCK_STEP_SECONDS = 0.05
RECORDING_CLOCK_CONFIRMATIONS = 3
# A frame's arrival time is itself seconds off until FFmpeg has released what
# it buffered while connecting.
RECORDING_CLOCK_SETTLE_SECONDS = 5.0
RECORDING_CLOCK_SETTLING_DIFFERENCE_SECONDS = 10.0
RECORDING_CLOCK_DIFFERENCE_SECONDS = 2.0
RECORDING_CLOCK_FUTURE_SECONDS = 0.25

# Identical packet of (size, checksum) received near a monotonic time -> epoch.
RecordedTime = Callable[[int, bytes, float], "float | None"]


class StreamChoice:
    """Decide which stream detection reads. Holds no resources and no clock.

    A stream that arrives but cannot be decoded sends detection to the small
    stream at once. A stream that does not arrive, or ends within a minute,
    gets one more try, then the two take turns, so detection resumes on
    whichever comes back first. From the small stream, main is tried again
    after a minute, then less often.
    """

    def __init__(self) -> None:
        self.reason = ""  # Why main is not in use: "decoding" or "connection".
        self._failures = 0
        self._main_since: float | None = None
        self._retry_delay = MAIN_RETRY_INITIAL_SECONDS
        self._retry_at: float | None = None

    def next_is_main(self, now: float) -> bool:
        """Which stream to open when none is being read."""
        if self._retry_at is None:
            return self._failures < 2 or self._failures % 2 == 1
        if now >= self._retry_at:
            return True
        # Not yet due. But without the small stream there is nothing to lose,
        # unless main cannot be decoded: that would only trouble the chip.
        return self.reason == "connection" and self._failures >= 2 and self._failures % 2 == 0

    def main_due(self, now: float) -> bool:
        """Whether to try main beside the small stream that is being read."""
        return self._retry_at is not None and now >= self._retry_at

    def retry_in(self, now: float) -> float | None:
        return None if self._retry_at is None else max(0.0, self._retry_at - now)

    def opened(self, main: bool, now: float) -> None:
        if main:
            self.reason = ""
            self._main_since = now
            self._retry_at = None
            return
        self._failures = 0
        if self._retry_at is None:
            self._leave_main(now, "connection")

    def failed(self, main: bool, *, decoding: bool, now: float) -> None:
        if not main:
            self._failures += 1
            return
        ran = 0.0 if self._main_since is None else now - self._main_since
        self._main_since = None
        if ran >= MAIN_STEADY_SECONDS:
            self._failures = 0
        if ran >= MAIN_HEALTHY_SECONDS:
            self._retry_delay = MAIN_RETRY_INITIAL_SECONDS
        self.reason = "decoding" if decoding else "connection"
        if decoding or (self._retry_at is not None and now >= self._retry_at):
            self._leave_main(now, self.reason)
        else:
            self._failures += 1

    def _leave_main(self, now: float, reason: str) -> None:
        self.reason = reason
        self._failures = 0
        self._retry_at = now + self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, MAIN_RETRY_MAX_SECONDS)


class RecordingClock:
    """The recorded time of the frames of one main-stream connection.

    Both connections get the same packets with the same spacing. One match
    therefore gives the time of every later frame, until the recording's own
    clock is adjusted or its recorder restarts.
    """

    def __init__(
        self,
        report: PacketReport,
        recorded_time: RecordedTime,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._report = report
        self._recorded_time = recorded_time
        self._monotonic = monotonic
        self._sleep = sleep
        self._started: float | None = None
        self._offset: float | None = None
        self._other: deque[float] = deque(maxlen=RECORDING_CLOCK_CONFIRMATIONS)

    def epoch(self, micros: int, *, arrived: float, now: float) -> float | None:
        """When the recording has this frame. ``None``: go by its arrival.

        ``arrived`` and ``now`` are wall-clock times. The very first frame
        waits a moment for the recorder to report the same packet.
        """
        if self._started is None:
            self._started = self._monotonic()
        self._match(micros)
        while self._offset is None and self._monotonic() - self._started < RECORDING_MATCH_WAIT_SECONDS:
            self._sleep(0.05)
            self._match(micros)
        if self._offset is None:
            return None
        recorded = self._offset + micros / 1e6
        settling = self._monotonic() - self._started < RECORDING_CLOCK_SETTLE_SECONDS
        limit = RECORDING_CLOCK_SETTLING_DIFFERENCE_SECONDS if settling else RECORDING_CLOCK_DIFFERENCE_SECONDS
        if abs(recorded - arrived) > limit or recorded > now + RECORDING_CLOCK_FUTURE_SECONDS:
            # The host's clock was set while recording. The recording keeps its
            # own timeline; frames timed by it would be refused as stale.
            return None
        return recorded

    def _match(self, micros: int) -> None:
        packet = self._report.packet_at(micros)
        zero = self._report.zero()
        if packet is None or zero is None:
            return
        recorded = self._recorded_time(packet.size, packet.checksum, zero + micros / 1e6)
        if recorded is None:
            return
        offset = recorded - micros / 1e6
        if self._offset is None or abs(offset - self._offset) <= RECORDING_CLOCK_STEP_SECONDS:
            self._offset = offset
            self._other.clear()
            return
        # A still scene can repeat a packet exactly. Follow a different time
        # only when several frames in a row agree on it.
        self._other.append(offset)
        if (
            len(self._other) == RECORDING_CLOCK_CONFIRMATIONS
            and max(self._other) - min(self._other) <= RECORDING_CLOCK_STEP_SECONDS
        ):
            self._offset = offset
            self._other.clear()
