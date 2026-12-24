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

A camera that sends B-frames is listed by when they are shown, which FFmpeg's
own cut times trail by the reordering delay. Names are off by that much.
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
from typing import NamedTuple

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
CLOCK_SLOW_BUCKETS = 4
CLOCK_SLOW_RISE_SECONDS = 0.1
CLOCK_HELD_PACKETS = 5
CLOCK_HELD_SECONDS = 0.5
CLOCK_TICK_MICROS = 1500
# A packet can be used before its line is read. One further ahead than this has
# no line: FFmpeg strips the times of a stream that jumped by 10 s, for good.
UNLISTED_SECONDS = 1.0
# How far apart two connections can place the same packet. A connection that
# is still starting is seconds off; that only matters if a packet occurs twice.
MATCH_SECONDS = 6.0
MATCH_REPEATED_SECONDS = 0.5

_MUXER_ARGS = (
    "-f", "fifo",
    "-fifo_format", "framecrc",
    "-queue_size", "600",
    "-drop_pkts_on_overflow", "1",
    "-attempt_recovery", "1",
    "-recover_any_error", "1",
    "-format_opts", "flush_packets=1",
)
_TIME_BASE = re.compile(rb"#tb (\d+): (\d+)/(\d+)\s*$")
_PACKET = re.compile(rb"\s*(\d+),\s*(-?\d+),\s*(-?\d+),\s*-?\d+,\s*(\d+),\s*(0x[0-9a-f]+)(.*)$")
_FLAGS = re.compile(rb", F=0x([0-9A-Fa-f]+)")
_NO_PTS = -(2**63)


class Packet(NamedTuple):
    micros: int  # presentation time on FFmpeg's output clock
    key: bool
    size: int
    checksum: bytes
    arrival: float  # time.monotonic()


def media_micros(ticks: int, numerator: int, denominator: int) -> int:
    """One rounding for every FFmpeg time base, so equal times compare equal."""
    return ticks * numerator * 1_000_000 // denominator


def packet_report_args(fd: int | str, *, audio: bool = False) -> list[str]:
    """The extra output. It must be FFmpeg's last, after the real one.

    ``audio`` lists audio as well, for the first seconds only.

    ``-copyinkf`` lists packets before the first keyframe as well: the clock
    then settles without waiting for one. A packet without a time would end
    FFmpeg here and is left out. The recorder's own repair for those, ``setts``,
    holds every packet until the next one and would make all lines a frame late.
    """
    return [
        "-map", "0:v:0",
        *(("-map", "0:a:0?") if audio else ()),
        "-c", "copy",
        "-copyinkf:v",
        "-bsf:v", "noise=drop=eq(pts\\,nopts)+eq(dts\\,nopts)",
        *(("-t", str(START_SECONDS)) if audio else ()),
        *_MUXER_ARGS,
        f"pipe:{fd}",
    ]


_supported: dict[str, bool] = {}
_supported_lock = threading.Lock()


def packet_reports_supported(ffmpeg_path: str) -> bool:
    """Whether this FFmpeg has all the parts. Without them it would not start."""
    key = ffmpeg_path or "ffmpeg"
    with _supported_lock:
        if key in _supported:
            return _supported[key]
    try:
        muxers, options = (
            subprocess.run(
                [key, "-hide_banner", *listing],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=5, check=False,
            ).stdout or ""
            for listing in (["-muxers"], ["-h", "bsf=noise"])
        )
    except (OSError, subprocess.TimeoutExpired):
        # Not remembered: a busy moment must not disable this until a restart.
        return False
    names = {fields[1] for line in muxers.splitlines() if len(fields := line.split(None, 2)) >= 2}
    supported = {"fifo", "framecrc"} <= names and "-drop" in options.split()
    if not supported:
        LOGGER.warning("FFmpeg cannot list packets; frame and recording times use the local clock at hand-over")
    with _supported_lock:
        _supported[key] = supported
    return supported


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
        self._held = 0
        self._held_since = self._held_until = 0.0

    def observe(self, arrival: float, micros: int) -> None:
        previous, self._last_micros = self._last_micros, micros
        if previous is not None and micros - previous <= CLOCK_TICK_MICROS:
            # Two frames may share a time. More than that is a stream whose
            # times stepped back: FFmpeg adds one tick (1 ms at most) to the
            # last one, over and over, until the stream has passed it.
            if not self._held:
                self._held_since = arrival
            self._held_until = arrival
            self._held += 1
            return
        if self._held >= CLOCK_HELD_PACKETS and self._held_until - self._held_since >= CLOCK_HELD_SECONDS:
            self._buckets.clear()
        self._held = 0
        zero = arrival - micros / 1e6
        if self._buckets and arrival - self._buckets[-1][0] < CLOCK_BUCKET_SECONDS:
            began, best = self._buckets[-1]
            if zero < best:
                self._buckets[-1] = (began, zero)
        else:
            self._buckets.append((arrival, zero))
            while arrival - self._buckets[0][0] > CLOCK_WINDOW_SECONDS:
                self._buckets.popleft()

    @property
    def zero(self) -> float | None:
        """``None`` also for a stream whose times are not real time.

        FFmpeg numbers the pictures of an MJPEG stream as if there were 25 a
        second. With 10 a second they fall behind by 0.6 s every second.
        """
        if not self._buckets:
            return None
        best = [zero for _, zero in self._buckets]
        latest = best[-CLOCK_SLOW_BUCKETS:]
        if len(latest) == CLOCK_SLOW_BUCKETS and all(
            later - earlier > CLOCK_SLOW_RISE_SECONDS for earlier, later in zip(latest, latest[1:])
        ):
            return None
        return max(min(best), min(best[-CLOCK_RECENT_BUCKETS:]) - CLOCK_LAG_SECONDS)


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


class PacketReport:
    """Owns the report pipes: their write ends until FFmpeg starts, then a reader.

    The first pipe lists video and is followed for as long as FFmpeg runs.
    ``audio`` adds a second one, which only tells where the audio starts.
    ``keep_seconds`` remembers that many seconds of packets.
    """

    def __init__(self, name: str, *, audio: bool = False, keep_seconds: float = 0.0) -> None:
        self.name = name
        self.audio = audio
        self.keep_seconds = keep_seconds
        self.clock = ArrivalClock()
        self.first_arrival: float | None = None
        self.last_arrival: float | None = None
        self.last_micros: int | None = None
        self.first_key_micros: int | None = None
        self.first_audio_micros: int | None = None
        self._ready = threading.Condition()
        self._packets: deque[Packet] = deque()
        self._by_time: dict[int, Packet] = {}
        self._by_content: dict[tuple[int, bytes], deque[Packet]] = {}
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
                if not self.keep_seconds and self._settled():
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
        flags = _FLAGS.search(match[6])
        key = flags is None or bool(int(flags[1], 16) & 1)
        packet = Packet(micros, key, int(match[4]), match[5], arrival)
        if self.first_arrival is None:
            self.first_arrival = arrival
        self.last_arrival = arrival
        self.last_micros = micros if self.last_micros is None else max(self.last_micros, micros)
        if key and self.first_key_micros is None:
            self.first_key_micros = micros
        self.clock.observe(arrival, micros)
        if self.keep_seconds:
            self._keep(packet)

    def _keep(self, packet: Packet) -> None:
        self._packets.append(packet)
        # Some cameras send two frames with one timestamp. FFmpeg's frame
        # selection keeps the first, so the first packet owns the time.
        self._by_time.setdefault(packet.micros, packet)
        self._by_content.setdefault((packet.size, packet.checksum), deque()).append(packet)
        while self._packets and packet.arrival - self._packets[0].arrival > self.keep_seconds:
            old = self._packets.popleft()
            if self._by_time.get(old.micros) is old:
                del self._by_time[old.micros]
            same = self._by_content[(old.size, old.checksum)]
            same.popleft()
            if not same:
                del self._by_content[(old.size, old.checksum)]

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

    def packet_at(self, micros: int, timeout: float = 0.0) -> Packet | None:
        """The packet behind a decoded frame. Its line can trail the frame briefly."""
        with self._ready:
            if timeout > 0 and self._thread is not None:
                self._ready.wait_for(lambda: micros in self._by_time, timeout)
            return self._by_time.get(micros)

    def find(self, size: int, checksum: bytes, near: float) -> Packet | None:
        """The packet another connection received too, for its clock at ``near``.

        Times are compared by the streams' clocks, not by when either process
        got round to reading.
        """
        with self._ready:
            same = self._by_content.get((size, checksum))
            zero = self.clock.zero
            if not same or zero is None:
                return None
            nearest = min(same, key=lambda packet: abs(zero + packet.micros / 1e6 - near))
            limit = MATCH_SECONDS if len(same) == 1 else MATCH_REPEATED_SECONDS
            return nearest if abs(zero + nearest.micros / 1e6 - near) <= limit else None

    def recording_start(self, *, seen: float, final: bool) -> tuple[float, float] | None | bool:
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
            origin = min(known, default=0) / 1e6
        return (zero, origin) if math.isfinite(zero) else False
