"""Learn when each packet of a stream arrived, without touching FFmpeg's real output.

FFmpeg gets one more output that lists packets instead of writing media. A
reader stamps every line as it comes in. The smallest ``arrival - pts`` is the
moment the stream's own clock read zero: probing, decoding and a busy process
can only make a line later, never earlier.

The list is wrapped in FFmpeg's ``fifo`` muxer. A plain list would end the
whole process when its reader went away, and would stall the recording when its
reader stopped. The wrapper drops lines instead.

The list that sets the clock holds video alone. With audio in it, FFmpeg keeps
each video line back until audio arrives, for up to 10 seconds if a camera
announces audio but sends none. What an audio recording starts with comes from
a second list.

For recordings, decode timestamps follow packet delivery. The segment muxer
shifts negative initial decode timestamps to zero. Apply that same shift
to presentation timestamps before matching them to the cut journal.
"""

from __future__ import annotations

import fcntl
import logging
import math
import os
import re
import select
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from typing import Literal, NamedTuple

LOGGER = logging.getLogger(__name__)

# Long enough for real-time packets to follow the burst FFmpeg releases after
# probing (up to 5 s).
START_SECONDS = 12
START_SETTLE_SECONDS = 1.0
START_MISSING_SECONDS = 3.0
START_UNKNOWN_SECONDS = 15.0
# Minutes of lines, for when this process is too busy to read them.
PIPE_BYTES = 256 * 1024
READ_INTERVAL_SECONDS = 0.25
CLOCK_BUCKET_SECONDS = 5.0
CLOCK_WINDOW_SECONDS = 300.0
CLOCK_RECENT_BUCKETS = 5
CLOCK_LAG_SECONDS = 0.25
CLOCK_DELAY_JUMP_SECONDS = 2.0
CLOCK_SLOW_BUCKETS = 4
CLOCK_SLOW_RISE_SECONDS = 0.1
CLOCK_HELD_PACKETS = 5
CLOCK_HELD_SECONDS = 0.5
CLOCK_TICK_MICROS = 1500
# Ignore normal frame rounding and small timing fluctuations.
CUT_GAP_SECONDS = 0.1
CUT_GAP_MICROS = round(CUT_GAP_SECONDS * 1e6)
# A packet can be used before its line is read. One further ahead than this has
# no line: FFmpeg strips the times of a stream that jumped by 10 s, for good.
UNLISTED_SECONDS = 1.0

# Global FFmpeg option for all copied streams, including the segment muxer
# and packet lists. FFmpeg 6 otherwise rounds timestamps to whole frames
# (e.g. a 64 ms video start at 10 fps becomes 100 ms), unlike decoded frames.
COPY_TIME_BASE_ARGS = ("-copytb", "1")

_MUXER_ARGS = (
    "-f", "fifo",
    "-fifo_format", "framecrc",
    "-queue_size", "600",
    "-drop_pkts_on_overflow", "1",
    "-attempt_recovery", "1",
    "-recover_any_error", "1",
)
_TIME_BASE = re.compile(rb"#tb (\d+): (\d+)/(\d+)\s*$")
_PACKET = re.compile(rb"\s*(\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*\d+,\s*0x[0-9a-f]+(.*)$")
_FLAGS = re.compile(rb", F=0x([0-9A-Fa-f]+)")
_NO_PTS = -(2**63)


def media_micros(ticks: int, numerator: int, denominator: int) -> int:
    """One rounding for every FFmpeg time base, so equal times compare equal."""
    return ticks * numerator * 1_000_000 // denominator


def packet_report_args(fd: int | str, *, audio: bool = False) -> list[str]:
    """The extra output. It must be FFmpeg's last, after the real one.

    ``audio`` lists just the first audio packets. Keep a video mapping so
    a silent input always has an output stream. Discard that video before
    muxing. The FIFO and inner muxer interleave by default, so flush the
    first audio packet once a second arrives, even with no video packets.

    ``-copyinkf`` lists packets before the first keyframe as well: the clock
    then settles without waiting for one. A packet without a time would end
    FFmpeg here and is left out. The recorder's own repair for those, ``setts``,
    holds every packet until the next one and would make all lines a frame late.
    """
    if audio:
        return [
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-bsf:v", "noise=drop=1", "-frames:a", "2", "-t", str(START_SECONDS),
            "-max_interleave_delta", "1", *_MUXER_ARGS,
            "-format_opts", "flush_packets=1:max_interleave_delta=1", f"pipe:{fd}",
        ]
    return [
        "-map", "0:v:0",
        "-c", "copy",
        "-copyinkf:v",
        "-bsf:v", "noise=drop=eq(pts\\,nopts)+eq(dts\\,nopts)",
        *_MUXER_ARGS, "-format_opts", "flush_packets=1",
        f"pipe:{fd}",
    ]


def recorder_report_pattern() -> str:
    """Exact report endings for recovering a surviving v1 or v2 recorder."""
    video = packet_report_args("FD")
    # A v1 writer still owns its generation until stopped. Its second
    # report mapped both video and audio for twelve seconds.
    legacy = [
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-copyinkf:v",
        "-bsf:v", "noise=drop=eq(pts\\,nopts)+eq(dts\\,nopts)", "-t", "12",
        *_MUXER_ARGS, "-format_opts", "flush_packets=1", "pipe:FD",
    ]
    return "|".join(
        re.escape(" ".join(video + suffix)).replace("pipe:FD", r"pipe:\d+")
        for suffix in ([], packet_report_args("FD", audio=True), legacy)
    )


_supported: dict[str, Future[bool | None]] = {}
_supported_lock = threading.Lock()


def packet_reports_supported(ffmpeg_path: str) -> bool | None:
    """Return None while support is unknown. Start without reports in that case."""
    key = ffmpeg_path or "ffmpeg"
    with _supported_lock:
        pending = _supported.get(key)
        if pending is None:
            result: Future[bool | None] = Future()
            _supported[key] = result
    if pending is not None:
        return pending.result()
    try:
        supported = _probe_packet_reports(key, deadline=time.monotonic() + 3.0)
    except subprocess.TimeoutExpired:
        # Release all waiting cameras. New starts use the local clock too
        # until the background retry confirms support for this executable.
        result.set_result(None)
        LOGGER.warning("FFmpeg packet check timed out, retrying in the background")
        threading.Thread(target=_retry_packet_reports, args=(key,), daemon=True).start()
        return None
    except OSError:
        result.set_result(None)
        with _supported_lock:
            del _supported[key]
        return None
    except BaseException as error:
        result.set_exception(error)
        with _supported_lock:
            del _supported[key]
        raise
    result.set_result(supported)
    return supported


def _retry_packet_reports(key: str) -> None:
    result: Future[bool | None] = Future()
    try:
        result.set_result(_probe_packet_reports(key))
    except (OSError, subprocess.TimeoutExpired):
        LOGGER.warning("FFmpeg packet check still unavailable, will check again on next start")
    finally:
        with _supported_lock:
            if result.done():
                _supported[key] = result
            else:
                del _supported[key]


def _probe_packet_reports(key: str, *, deadline: float | None = None) -> bool:
    # Camera starts share one deadline. Only the background retry can
    # spend five seconds on each listing.
    muxers, options = (
        subprocess.run(
            [key, "-hide_banner", *listing],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=5 if deadline is None else max(0.0, deadline - time.monotonic()), check=False,
        ).stdout or ""
        for listing in (["-muxers"], ["-h", "bsf=noise"])
    )
    names = {fields[1] for line in muxers.splitlines() if len(fields := line.split(None, 2)) >= 2}
    supported = {"fifo", "framecrc"} <= names and "-drop" in options.split()
    if not supported:
        LOGGER.warning("FFmpeg cannot list packets; frame and recording times use the local clock at hand-over")
    return supported


def delivery_delay(lag: float, held: float) -> float:
    """Remove a sudden backlog, leaving gradual changes to the clock.

    Hold only the step. As queued packets drain, release
    the corresponding delay without moving the origin into the past.
    """
    # Once a backlog is established, smaller additional steps are common.
    jump = 1.0 if held > CLOCK_LAG_SECONDS else CLOCK_DELAY_JUMP_SECONDS
    if lag - held > jump or (held and lag - held < -CLOCK_LAG_SECONDS):
        return max(0.0, lag)
    return held


class ArrivalClock:
    """When the stream's clock read zero, on ``time.monotonic()``.

    That is the earliest of 5 minutes, so late packets are ignored and a camera
    clock that runs slightly fast or slow is followed. An early value can also
    be one the stream has left behind. It may therefore lead the last 20 to
    25 s by a quarter second at most.
    """

    def __init__(self) -> None:
        self._buckets: deque[tuple[float, float]] = deque()
        self._last_micros: int | None = None
        self.zero: float | None = None
        self._previous_zero: float | None = None
        self._delay = 0.0
        self._held = 0
        self._held_since = self._held_until = 0.0
        self._held_at = 0
        self.rollback_at: float | None = None

    def observe(self, arrival: float, micros: int) -> None:
        previous, self._last_micros = self._last_micros, micros
        if previous is not None and micros - previous <= CLOCK_TICK_MICROS:
            # Two frames may share a time. More than that is a stream whose
            # times stepped back: FFmpeg adds one tick (1 ms at most) to the
            # last one, over and over, until the stream has passed it.
            if not self._held:
                self._held_since = arrival
                self._held_at = previous
            self._held_until = arrival
            self._held += 1
            # A sustained run already invalidates wall time. A rollover can
            # close the file before the next advancing timestamp ever arrives.
            if (self.rollback_at is None and self._held >= CLOCK_HELD_PACKETS
                    and arrival - self._held_since >= CLOCK_HELD_SECONDS):
                self.rollback_at = self._held_at / 1e6
            return
        if self._held >= CLOCK_HELD_PACKETS and self._held_until - self._held_since >= CLOCK_HELD_SECONDS:
            self._buckets.clear()
            self.zero = None
            self._delay = 0.0
        self._held = 0
        zero = arrival - micros / 1e6
        if self._buckets and arrival - self._buckets[-1][0] < CLOCK_BUCKET_SECONDS:
            began, best = self._buckets[-1]
            if zero >= best:
                return
            self._buckets[-1] = (began, zero)
        else:
            # A queue can drain over many buckets. Allow 50 ms/min of
            # drift in the reference while the faster decline accumulates.
            if self._delay and self._previous_zero is not None and self.zero is not None:
                self._previous_zero = max(self.zero, self._previous_zero - CLOCK_BUCKET_SECONDS / 1200)
            elif self.zero is not None or not self._delay:
                self._previous_zero = self.zero
            self._buckets.append((arrival, zero))
            while arrival - self._buckets[0][0] > CLOCK_WINDOW_SECONDS:
                self._buckets.popleft()

        # FFmpeg may number a 10 fps MJPEG stream as 25 fps. The
        # resulting steady rise makes that clock unusable.
        best = [zero for _, zero in self._buckets]
        # Once a backlog is known, give a transient slowdown a second
        # window to clear before falling back to frame receipt time.
        slow_buckets = CLOCK_SLOW_BUCKETS * (2 if self._delay else 1)
        latest = best[-slow_buckets:]
        if len(latest) == slow_buckets and all(
            later - earlier > CLOCK_SLOW_RISE_SECONDS for earlier, later in zip(latest, latest[1:])
        ):
            # Withhold this estimate without forgetting a backlog already
            # measured before the slowdown. A timestamp rollback resets both.
            self.zero = None
            return
        # Filter the window estimate, so a burst within a single read
        # cannot look like repeated steps in delivery delay.
        zero = max(min(best), min(best[-CLOCK_RECENT_BUCKETS:]) - CLOCK_LAG_SECONDS)
        if self._previous_zero is not None:
            self._delay = delivery_delay(zero - self._previous_zero, self._delay)
        self.zero = zero - self._delay


class _Pipe:
    def __init__(self) -> None:
        self.pending = b""
        self.time_bases: dict[int, tuple[int, int]] = {}
        self.read_fd, self.write_fd = os.pipe()
        try:
            fcntl.fcntl(self.write_fd, getattr(fcntl, "F_SETPIPE_SZ", 1031), PIPE_BYTES)
        except OSError:
            pass  # An unprivileged service may be limited to the 64 KiB default.

    def close_write(self) -> None:
        if self.write_fd >= 0:
            os.close(self.write_fd)
            self.write_fd = -1

    def close(self) -> None:
        self.close_write()
        if self.read_fd >= 0:
            os.close(self.read_fd)
            self.read_fd = -1


class _PacketGap(NamedTuple):
    previous: int
    current: int
    key: bool
    zero_before: float | None
    skipped: int
    observed_before: bool


class PacketReport:
    """Owns the report pipes: their write ends until FFmpeg starts, then a reader.

    The first pipe lists video and is followed for as long as FFmpeg runs.
    ``audio`` adds a second one, which only tells where the audio starts.
    ``recording_since`` is the earliest possible recording time, on the
    monotonic clock. Only segment writers need the history of gaps.
    """

    def __init__(self, name: str, *, audio: bool = False, recording_since: float | None = None) -> None:
        self.name = name
        self.audio = audio
        self.clock = ArrivalClock()
        self.first_arrival: float | None = None
        self.last_arrival: float | None = None
        self.last_micros: int | None = None
        self.first_key_micros: int | None = None
        self.first_audio_micros: int | None = None
        # Preserve both sides of a clock step for late or batched cuts.
        self._recording_since = recording_since
        self.on_rollback: Callable[[float], None] | None = None
        self.uncertain_start = False
        self.cut_delay = 0.0
        self._gaps: deque[_PacketGap] = deque(maxlen=64)
        self._next_dts: int | None = None
        self._decode_shift = 0
        self._csv_shift = 0
        self._ready = threading.Condition()
        self._thread: threading.Thread | None = None
        self._pipes = [_Pipe()]
        if audio:
            try:
                self._pipes.append(_Pipe())
            except OSError:
                self._pipes[0].close()
                raise

    @property
    def write_fds(self) -> tuple[int, ...]:
        return tuple(pipe.write_fd for pipe in self._pipes)

    def start(self) -> None:
        """Call once FFmpeg holds the write ends."""
        for pipe in self._pipes:
            pipe.close_write()
        self._thread = threading.Thread(target=self._run, name=f"packet-report-{self.name}", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            self.abandon()
            raise

    def abandon(self) -> None:
        """FFmpeg never started, or the reader could not."""
        for pipe in self._pipes:
            pipe.close_write()
            if self._thread is None:
                pipe.close()

    @property
    def reading(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: float) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        reading = {pipe.read_fd: pipe for pipe in self._pipes}
        try:
            poller = select.poll()
            for fd in reading:
                poller.register(fd, select.POLLIN)
            while reading:
                for fd, _event in poller.poll():
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        poller.unregister(fd)
                        reading.pop(fd).close()
                        continue
                    arrival = time.monotonic()
                    pipe = reading[fd]
                    *lines, pending = (pipe.pending + chunk).split(b"\n")
                    pipe.pending = pending[-4096:]
                    with self._ready:
                        for line in lines:
                            self._note(line, arrival, pipe)
                        self._ready.notify_all()
                    if self.on_rollback is not None and self.clock.rollback_at is not None:
                        # Persist once, without holding the clock reader lock.
                        notify, self.on_rollback = self.on_rollback, None
                        offset = self.clock.rollback_at + (self._csv_shift - self._decode_shift) / 1e6
                        notify(offset)
                if self._settled():
                    # Only the clock is wanted. A few looks a second find the
                    # earliest packets as well as one wake-up per packet.
                    time.sleep(READ_INTERVAL_SECONDS)
        except Exception:
            LOGGER.exception("packet report reader failed for %s", self.name)
        finally:
            # A closed pipe is harmless to FFmpeg. An open one nobody reads
            # would keep it from exiting once the pipe is full.
            for pipe in reading.values():
                pipe.close()

    def _note(self, line: bytes, arrival: float, pipe: _Pipe | None = None) -> None:
        pipe = pipe or self._pipes[0]
        header = _TIME_BASE.match(line)
        if header is not None:
            stream, numerator, denominator = map(int, header.groups())
            if denominator > 0:
                pipe.time_bases[stream] = (numerator, denominator)
            return
        match = _PACKET.match(line)
        if match is None:
            return
        stream, ticks = int(match[1]), int(match[3])
        base = pipe.time_bases.get(stream)
        if base is None or ticks == _NO_PTS:
            return
        micros = media_micros(ticks, *base)
        if pipe is not self._pipes[0]:
            if stream == 1 and self.first_audio_micros is None:
                self.first_audio_micros = micros
            return
        # The field is left out for a plain keyframe. Its lowest bit marks one.
        flags = _FLAGS.search(match[5])
        key = flags is None or bool(int(flags[1], 16) & 1)
        if self.first_arrival is None:
            self.first_arrival = arrival
        observed = micros
        if self._recording_since is not None:
            # Decode order is monotone even when a P-frame arrives ahead of
            # its B-frames. Only packets from the first keyframe onward
            # contribute to the muxer's nonnegative timestamp adjustment.
            decode_ticks = int(match[2])
            if decode_ticks == _NO_PTS:
                return
            dts = media_micros(decode_ticks, *base)
            if self._next_dts is None:
                self._decode_shift = max(0, -dts)
            elif dts - self._next_dts > CUT_GAP_MICROS and self.last_micros is not None:
                self._gaps.append(_PacketGap(
                    self.last_micros, micros, key, self.clock.zero, dts - self._next_dts,
                    self.last_arrival is not None and self.last_arrival - self.first_arrival >= CUT_GAP_SECONDS,
                ))
            self._next_dts = dts + max(0, media_micros(int(match[4]), *base))
            if key and self.first_key_micros is None:
                self._csv_shift = max(0, -dts)
            observed = dts + self._decode_shift
        self.last_arrival = arrival
        self.last_micros = micros if self.last_micros is None else max(self.last_micros, micros)
        if key and self.first_key_micros is None:
            self.first_key_micros = micros
        self.clock.observe(arrival, observed)

    def _settled(self) -> bool:
        return self.first_arrival is not None and time.monotonic() - self.first_arrival > START_SECONDS

    def zero(self, timeout: float = 0.0) -> float | None:
        """When the stream's clock read zero. ``timeout`` waits for the first packet."""
        with self._ready:
            if timeout > 0 and self._thread is not None:
                self._ready.wait_for(lambda: self.clock.zero is not None, timeout)
            return self.clock.zero

    def arrival(self, micros: int, timeout: float = 0.0) -> float | None:
        """When what has this presentation time arrived. ``None`` once the list has ended before it."""
        zero = self.zero(timeout)
        if zero is None or self.last_micros is None or micros - self.last_micros > UNLISTED_SECONDS * 1e6:
            return None
        return zero + micros / 1e6

    def recording_cut(self, end: float, previous_end: float) -> tuple[float, float, bool] | None:
        """Media zero, successor start and whether a timestamp gap intervened.

        The segment muxer includes the last packet's duration in its end.
        A jump between that packet and the next keyframe leaves the end in
        the gap. Never apply the new packet clock to that earlier timestamp.
        """
        if self._recording_since is None:
            return None
        with self._ready:
            micros = round(end * 1e6) - self._csv_shift
            previous_micros = round(previous_end * 1e6) - self._csv_shift
            if (self._thread is not None and self.last_micros is not None
                    and 0 < micros - self.last_micros <= UNLISTED_SECONDS * 1e6):
                # The recorder and the report have independent FIFO writers.
                self._ready.wait_for(
                    lambda: self.last_micros is not None and self.last_micros >= micros,
                    timeout=READ_INTERVAL_SECONDS * 2,
                )
            zero = self.clock.zero
            if zero is None or self.last_micros is None or micros - self.last_micros > UNLISTED_SECONDS * 1e6:
                return None
            # Snapshot the delay with the origin under the reader lock.
            self.cut_delay = self.clock._delay
            shift = self._csv_shift / 1e6
            for gap in reversed(self._gaps):
                if gap.previous >= micros:
                    # Startup probing or a stalled disk can leave multiple
                    # cuts ready at once. Never retime one with a later jump.
                    if gap.zero_before is not None:
                        zero = gap.zero_before
                    continue
                if gap.current <= previous_micros:
                    break
                if gap.key and gap.current - micros > CUT_GAP_MICROS:
                    return zero - shift, (gap.current + self._csv_shift) / 1e6, True
                if gap.current <= micros:
                    return zero - shift, end, True
            return zero - shift, end, False

    def recording_start(self, *, seen: float, final: bool) -> tuple[float, float] | None | Literal[False]:
        """(media zero on the monotonic clock, seconds from there to the first file's start).

        ``None`` asks the caller to look again shortly. ``False`` means the
        report cannot tell. ``seen`` is when the first file appeared; ``final``
        that FFmpeg has exited, so nothing more will come.
        """
        now = time.monotonic()
        with self._ready:
            zero = self.clock.zero
            if zero is None or self.first_arrival is None:
                return False if final or now - seen >= START_MISSING_SECONDS else None
            # The first file starts at its first written packet. Video before
            # the first keyframe is not written; audio before it is.
            known = [micros for micros in (self.first_key_micros, self.first_audio_micros) if micros is not None]
            if not final:
                settle = START_SETTLE_SECONDS
                if self.audio and self.first_audio_micros is None:
                    settle = START_MISSING_SECONDS
                if now - self.first_arrival < settle:
                    return None
                if not known and now - seen < START_UNKNOWN_SECONDS:
                    return None
            if not known:
                # The report contains packets but none of them is known to
                # have been written into the file.
                return False
            first = min(known)
            origin = first / 1e6
            if self._recording_since is not None:
                # An entire file can be remuxed in one burst. Without
                # real-time delivery there is no evidence to collapse a
                # gap in its media clock. Use the muxer's own cut times.
                if (final and self.last_arrival is not None
                        and self.last_arrival - self.first_arrival < CUT_GAP_SECONDS
                        and zero + origin < self._recording_since - UNLISTED_SECONDS):
                    return False
                for gap in reversed(self._gaps):
                    if gap.current <= first:
                        break
                    if gap.zero_before is None or gap.zero_before - zero <= CUT_GAP_SECONDS:
                        continue
                    # An existing packet clock distinguishes a true outage
                    # from a timestamp jump, including a mixture of both.
                    # If the entire prefix arrived in one probe burst and
                    # both timelines fit, neither is evidence for a seek.
                    if (not gap.observed_before and zero + origin >= self._recording_since
                            and gap.previous > first):
                        self.uncertain_start = True
                    if gap.previous > first or zero + origin < self._recording_since:
                        zero = min(gap.zero_before, zero + gap.skipped / 1e6)
            shift = self._csv_shift / 1e6
        return (zero - shift, origin + shift) if math.isfinite(zero) else False
