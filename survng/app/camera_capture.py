"""Replaceable camera capture backend and shared open admission control."""

from __future__ import annotations

import fcntl
import logging
import math
import queue
import re
import select
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Protocol
from urllib.parse import urlsplit

import numpy as np

from .ffmpeg_hw import (
    CaptureDecodePlan,
    hardware_mode,
    main_stream_decode_plan,
    resolve_capture_decode_plans,
)
from .ffmpeg_input import ffmpeg_url_input_args
from .ffmpeg_process import named_ffmpeg_executable
from .main_stream_detection import RecordedTime, RecordingClock, StreamChoice
from .media_sessions import (
    MediaResourceClass,
    MediaSessionAdmissionError,
    MediaSessionKind,
    MediaSessionManager,
    MediaSessionRequest,
)
from .packet_report import (
    PacketReport,
    media_micros,
    packet_report_args,
    packet_reports_supported,
)
from .security import redact_secret_text


CAPTURE_OPEN_TIMEOUT_MS = 3000
CAPTURE_RECONNECT_OPEN_TIMEOUT_MS = 10000
CAPTURE_READ_TIMEOUT_MS = 5000
CAPTURE_OPEN_LOCK_POLL_SECONDS = 0.1
CAPTURE_OPEN_CONCURRENCY = 2
FRAME_STALE_SECONDS = 10.0
MAIN_SOURCE_IDLE_SECONDS = 20.0
CAPTURE_RETRY_INITIAL_SECONDS = 1.0
CAPTURE_RETRY_MAX_SECONDS = 30.0
CAPTURE_FRAME_MAX_BYTES = 256 * 1024 * 1024
CAPTURE_PIPE_READ_CHUNK_BYTES = 64 * 1024
CAPTURE_SHUTDOWN_WAIT_SECONDS = 1.0
CAPTURE_STDERR_JOIN_SECONDS = 1.0
# Width/height only. Deep enough for FFmpeg's filter/muxer lookahead, and
# never a blocking put: blocking the stderr reader deadlocks a frame larger
# than the stdout pipe. Overflow fails the stream instead of growing forever.
CAPTURE_RAW_GEOMETRY_QUEUE_DEPTH = 64

# Main-stream detection. Long enough to match a decoded frame to its packet.
CAPTURE_REPORT_KEEP_SECONDS = 30.0
CAPTURE_MAIN_PIPE_BYTES = 1024 * 1024
# Packets this recent, and still no frame, mean the decoder has stopped.
CAPTURE_PACKETS_FLOWING_SECONDS = 2.0
# The first frame waits this long for the first line of the packet report.
CAPTURE_REPORT_WAIT_SECONDS = 0.5
# A frame can be read before its packet's line. One further ahead than this has
# no line: FFmpeg strips the times of a stream that jumped, and then guesses.
CAPTURE_REPORT_BEHIND_SECONDS = 1.0
# Main-stream detection connects anew when it has been without times this long.
CAPTURE_UNTIMED_SECONDS = 5.0
# Capture times only step back while the packet clock is still settling. Longer
# steps are a changed wall clock and must reach motion analysis, which resets.
CAPTURE_TIME_STEP_SECONDS = 1.0

# Named showinfo instance, checksums disabled. The line is the in-band
# geometry record for rawvideo: stdout is not read until this matches. FFmpeg
# leaves out the "[showinfo@capture ...]" prefix when another thread's message
# has not ended its line yet. This is the process's only showinfo.
_SHOWINFO_FRAME = re.compile(
    rb"\bn:[ \t]*(\d+)[ \t]+pts:[ \t]*(-?\d+|NOPTS)\b.*?\bs:(\d+)x(\d+)\b"
)
_SHOWINFO_TIME_BASE = re.compile(rb"\bconfig in time_base: (\d+)/(\d+)")

LOGGER = logging.getLogger(__name__)


class CaptureHandle(Protocol):
    """Native decoder handle whose successful reads transfer frame ownership."""

    def is_opened(self) -> bool: ...

    def set_buffer_size(self, size: int) -> None: ...

    def read(self) -> tuple[bool, np.ndarray | None]:
        """Return a frame the caller exclusively owns and may retain."""
        ...

    def close(self) -> None: ...


class CaptureBackend(Protocol):
    def create_handle(self) -> CaptureHandle: ...

    def open(
        self,
        handle: CaptureHandle,
        source_url: str,
        cancelled: Callable[[], bool],
        *,
        open_timeout_ms: int | None = None,
        shrink_main: bool = False,
    ) -> bool:
        """``shrink_main``: decode and scale down a main stream for detection."""
        ...


class CaptureOpenLimiter:
    """Bound simultaneous native stream opens across all camera workers."""

    def __init__(self, capacity: int = CAPTURE_OPEN_CONCURRENCY) -> None:
        if capacity < 1:
            raise ValueError("capture open capacity must be positive")
        self.capacity = capacity
        self._semaphore = threading.BoundedSemaphore(capacity)

    def acquire(self, timeout: float) -> bool:
        return self._semaphore.acquire(timeout=timeout)

    def release(self) -> None:
        self._semaphore.release()


@dataclass(frozen=True, slots=True)
class FfmpegCaptureOptions:
    ffmpeg_path: str = "ffmpeg"
    decoder_threads: int = 1
    open_timeout_ms: int = CAPTURE_OPEN_TIMEOUT_MS
    read_timeout_ms: int = CAPTURE_READ_TIMEOUT_MS
    admission_poll_seconds: float = CAPTURE_OPEN_LOCK_POLL_SECONDS
    rtsp_transport: str = "tcp"
    frame_rate: Callable[[], float] | None = None
    frame_transport: str = "rawvideo"
    # Default stays software so tests and the camera.py fallback match Phase 1.
    # The manager passes config.hardware_acceleration, whose default is auto.
    hardware_acceleration: str = "off"
    # The same setting for detection on main streams, which has no CPU path.
    main_hardware_acceleration: Callable[[], str] | None = None


class FfmpegCaptureHandle:
    """One external FFmpeg decoder. Raw BGR is the default stdout transport."""

    def __init__(
        self,
        *,
        read_timeout_ms: int,
        frame_transport: str = "rawvideo",
    ) -> None:
        self._read_timeout_seconds = max(0.001, read_timeout_ms / 1000.0)
        self._frame_transport = frame_transport
        self._process: subprocess.Popen[bytes] | None = None
        self._buffer = bytearray()
        self._prefetched: tuple[np.ndarray, int | None] | None = None
        self._time_base: tuple[int, int] | None = None
        self._report: PacketReport | None = None
        self._report_wait = CAPTURE_REPORT_WAIT_SECONDS
        # Presentation time of the frame the last read() returned.
        self._frame_micros: int | None = None
        self._input_opened = False
        self._decoding_failed = False
        self._stderr = bytearray()
        self._stderr_pending = bytearray()
        self._stderr_thread: threading.Thread | None = None
        self._geometries: queue.Queue[tuple[int, int, int | None]] = queue.Queue(
            maxsize=CAPTURE_RAW_GEOMETRY_QUEUE_DEPTH
        )
        self._transport_failed = threading.Event()
        self._transport_failure = ""
        self._failure_detail = ""
        self._next_showinfo_index = 0
        self.decode_plan = ""
        self._stream_generation = 0
        # Re-entrant: the stderr reader holds this while parsing a header,
        # and that parse also updates the open phase.
        self._stream_lock = threading.RLock()
        # connecting: no frame header yet. frame: a header arrived and the
        # body is still being read. delivered: at least one frame was returned.
        self._open_phase = "connecting"

    def is_opened(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def set_buffer_size(self, size: int) -> None:
        # FFmpeg emits an ordered byte stream; CameraCaptureService already
        # owns the single latest-frame buffer and drops superseded work.
        del size

    def start(
        self,
        command: list[str],
        *,
        decode_plan: str = "cpu",
        report: PacketReport | None = None,
        pipe_bytes: int = 0,
    ) -> None:
        """Run ``command``. ``report`` holds the pipe that its packet list uses."""
        try:
            self._reset_stream_state()
            self.decode_plan = decode_plan or "cpu"
            self._command_path = command[0]
            executable = self._named_executable()
            self._process = subprocess.Popen(
                [executable, *command[1:]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=report.write_fds if report is not None else (),
                start_new_session=True,
            )
        except BaseException:
            if report is not None:
                report.abandon()
            raise
        if report is not None:
            report.start()
        self._report = report
        if pipe_bytes and self._process.stdout is not None:
            try:
                fcntl.fcntl(self._process.stdout, getattr(fcntl, "F_SETPIPE_SZ", 1031), pipe_bytes)
            except OSError:
                pass  # Only fewer, larger reads. The default works too.
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name="ffmpeg-capture-stderr",
            daemon=True,
        )
        self._stderr_thread.start()

    def _reset_stream_state(self) -> None:
        """Drop bytes and geometry from a previous decoder before the next one."""
        with self._stream_lock:
            # A stderr reader blocked in the previous process can wake after
            # this reset. The generation makes those bytes miss this stream.
            self._stream_generation += 1
            self._open_phase = "connecting"
            self._failure_detail = ""
            self._buffer.clear()
            self._prefetched = None
            self._time_base = None
            self._report = None
            self._report_wait = CAPTURE_REPORT_WAIT_SECONDS
            self._frame_micros = None
            self._input_opened = False
            self._decoding_failed = False
            self._stderr.clear()
            self._stderr_pending.clear()
            self._transport_failed.clear()
            self._transport_failure = ""
            self._next_showinfo_index = 0
            while True:
                try:
                    self._geometries.get_nowait()
                except queue.Empty:
                    break

    def _named_executable(self) -> str:
        return named_ffmpeg_executable(self._command_path, "survng-capture")

    def prefetch(
        self,
        timeout_ms: int,
        cancelled: Callable[[], bool],
        *,
        frame_timeout_ms: int | None = None,
    ) -> bool:
        if self._frame_transport == "rawvideo":
            frame = self._prefetch_raw_frame(
                timeout_ms,
                frame_timeout_ms,
                cancelled,
            )
        else:
            frame = self._next_frame(
                max(0.001, timeout_ms / 1000.0),
                cancelled=cancelled,
            )
        if frame is None:
            return False
        with self._stream_lock:
            self._open_phase = "delivered"
        self._prefetched = frame, self._frame_micros
        return True

    def _prefetch_raw_frame(
        self,
        connect_timeout_ms: int,
        frame_timeout_ms: int | None,
        cancelled: Callable[[], bool],
    ) -> np.ndarray | None:
        """Wait out the connect budget for a geometry, then read that frame.

        A 4K raw frame is larger than the stdout pipe. Showinfo can arrive
        while the body is still being written. That is the first frame in
        flight, not a failed open, so the body uses the read budget.
        """
        process = self._process
        if process is None or process.stdout is None:
            return None
        connect_deadline = time.monotonic() + max(0.001, connect_timeout_ms / 1000.0)
        geometry = self._wait_raw_geometry(connect_deadline, cancelled)
        if geometry is None:
            return None
        with self._stream_lock:
            if self._open_phase != "delivered":
                self._open_phase = "frame"
        frame_seconds = (
            self._read_timeout_seconds
            if frame_timeout_ms is None
            else max(0.001, frame_timeout_ms / 1000.0)
        )
        width, height, self._frame_micros = geometry
        frame = np.empty((height, width, 3), dtype=np.uint8)
        view = memoryview(frame).cast("B")
        try:
            completed = self._read_exact(
                process,
                view,
                time.monotonic() + frame_seconds,
                cancelled,
            )
        finally:
            view.release()
        if not completed:
            return None
        return frame

    def read(self) -> tuple[bool, np.ndarray | None]:
        if self._prefetched is not None:
            (frame, self._frame_micros), self._prefetched = self._prefetched, None
            return True, frame
        frame = self._next_frame(self._read_timeout_seconds)
        if frame is not None:
            with self._stream_lock:
                self._open_phase = "delivered"
        return (frame is not None), frame

    def captured_at(self) -> float | None:
        """When the last frame's video arrived, on ``time.monotonic()``.

        Decoding, filtering and FFmpeg's initial look at the stream all come
        later. ``None`` when this FFmpeg or transport cannot tell.
        """
        if self._report is None or self._frame_micros is None:
            return None
        wait, self._report_wait = self._report_wait, 0.0
        zero, listed = self._report.zero(wait), self._report.last_micros
        if zero is None or listed is None or self._frame_micros - listed > CAPTURE_REPORT_BEHIND_SECONDS * 1e6:
            return None
        return zero + self._frame_micros / 1e6

    def recording_clock(self, recorded_time: RecordedTime) -> RecordingClock | None:
        return RecordingClock(self._report, recorded_time) if self._report is not None else None

    @property
    def frame_micros(self) -> int | None:
        return self._frame_micros

    @property
    def decoding_failed(self) -> bool:
        """After ``close()``: the stream arrived but gave no picture."""
        return self._decoding_failed

    def refuse(self, reason: str) -> None:
        """Record why no decoder was started."""
        self._reset_stream_state()
        self._failure_detail = reason
        self._decoding_failed = True

    def _stream_without_picture(self, exited: bool, now: float) -> bool:
        report = self._report
        with self._stream_lock:
            delivered = self._open_phase == "delivered"
            input_opened = self._input_opened
        if exited:
            # After a working period an exit is usually the connection. A
            # broken decoder then shows when the stream is opened again.
            return input_opened and not delivered
        if report is None or report.last_arrival is None:
            return False
        if not delivered:
            return report.first_key_micros is not None
        return now - report.last_arrival < CAPTURE_PACKETS_FLOWING_SECONDS

    def close(self) -> None:
        # Open reports failure after this returns, so keep the detail that was
        # true while the process object still existed.
        if self._process is not None and not self._failure_detail:
            self._failure_detail = self.error_detail()
        process, self._process = self._process, None
        if process is None:
            return
        closing_at = time.monotonic()
        exited = process.poll() is not None
        if not exited:
            process.terminate()
            try:
                process.wait(timeout=CAPTURE_SHUTDOWN_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=CAPTURE_SHUTDOWN_WAIT_SECONDS)
                except subprocess.TimeoutExpired:
                    LOGGER.warning(
                        "FFmpeg capture process did not exit after kill; "
                        "continuing shutdown without waiting for it"
                    )
        # Wait for the stderr reader to observe EOF before closing its file
        # object. Closing it first races a blocking read in _drain_stderr.
        stderr_thread, self._stderr_thread = self._stderr_thread, None
        stderr_reader_stopped = True
        if stderr_thread is not None:
            stderr_thread.join(timeout=CAPTURE_STDERR_JOIN_SECONDS)
            stderr_reader_stopped = not stderr_thread.is_alive()
            if not stderr_reader_stopped:
                LOGGER.warning(
                    "FFmpeg capture stderr reader did not stop during shutdown; "
                    "leaving stderr open to avoid racing its blocking read"
                )
        self._decoding_failed = self._stream_without_picture(exited, closing_at)
        streams = (process.stdout, process.stderr) if stderr_reader_stopped else (process.stdout,)
        for stream in streams:
            if stream is not None:
                stream.close()

    def error_detail(self) -> str:
        process = self._process
        if process is None and self._failure_detail:
            return self._failure_detail
        return_code = process.poll() if process is not None else None
        with self._stream_lock:
            detail = self._stderr_failure_text()
            failure = self._transport_failure.strip()
            phase = self._open_phase
        if failure:
            return f"{failure}: {detail}" if detail else failure
        if return_code is not None:
            outcome = (
                f"FFmpeg exited from signal {-return_code}"
                if return_code < 0
                else f"FFmpeg exited with status {return_code}"
            )
            return f"{outcome}: {detail}" if detail else outcome
        if phase == "delivered":
            message = "timed out reading a frame"
        elif phase == "frame":
            message = "timed out reading the first frame"
        else:
            message = "timed out connecting"
        return f"{message}: {detail}" if detail else message

    def _stderr_failure_text(self) -> str:
        """Stderr that is not the rawvideo geometry header."""
        text = self._stderr.decode("utf-8", errors="replace")
        lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and "showinfo@capture" not in line
        ]
        return " ".join(lines)[-400:]

    def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        with self._stream_lock:
            generation = self._stream_generation
        while True:
            # read() waits until its buffer is full. FFmpeg can block on
            # stdout before stderr reaches that size, so the geometry line
            # would sit unread. read1 returns the bytes already available.
            read1 = getattr(process.stderr, "read1", None)
            if read1 is None:
                chunk = process.stderr.read(CAPTURE_PIPE_READ_CHUNK_BYTES)
            else:
                chunk = read1(CAPTURE_PIPE_READ_CHUNK_BYTES)
            if not chunk:
                return
            with self._stream_lock:
                if generation != self._stream_generation:
                    return
                self._stderr.extend(chunk)
                if len(self._stderr) > 8192:
                    del self._stderr[:-8192]
                if self._frame_transport == "rawvideo":
                    self._consume_stderr_chunk(chunk)

    def _consume_stderr_chunk(self, chunk: bytes) -> None:
        pending = self._stderr_pending
        pending.extend(chunk)
        while True:
            newline = pending.find(b"\n")
            carriage = pending.find(b"\r")
            breaks = [index for index in (newline, carriage) if index >= 0]
            if not breaks:
                break
            index = min(breaks)
            line = bytes(pending[:index])
            del pending[: index + 1]
            self._note_showinfo_line(line)
        if len(pending) > 8192:
            # Encoder SEI and other info records can be long. Drop the head
            # without failing; a real showinfo line is much shorter than this.
            del pending[:-1024]

    def _note_showinfo_line(self, line: bytes) -> None:
        if self._transport_failed.is_set():
            return
        if line.startswith(b"Input #0,"):
            self._input_opened = True
            return
        parsed = _parse_showinfo_frame(line)
        if parsed is None:
            base = _SHOWINFO_TIME_BASE.search(line)
            if base is not None and int(base[2]) > 0:
                self._time_base = int(base[1]), int(base[2])
            return
        index, pts, width, height = parsed
        frame_bytes = width * height * 3
        with self._stream_lock:
            if self._transport_failed.is_set():
                return
            if (
                index != self._next_showinfo_index
                or width <= 0
                or height <= 0
                or frame_bytes > CAPTURE_FRAME_MAX_BYTES
            ):
                self._fail_transport(
                    "FFmpeg capture lost raw frame alignment "
                    f"(showinfo n={index}, expected {self._next_showinfo_index}, "
                    f"{width}x{height})"
                )
                return
            self._next_showinfo_index = index + 1
            # A later header must not relabel a stream that already delivered a
            # frame. Timeouts after that stay "reading a frame".
            if self._open_phase != "delivered":
                self._open_phase = "frame"
            micros = (
                media_micros(pts, *self._time_base)
                if pts is not None and self._time_base is not None
                else None
            )
            try:
                self._geometries.put_nowait((width, height, micros))
            except queue.Full:
                self._fail_transport("FFmpeg capture geometry queue overflow")

    def _fail_transport(self, message: str) -> None:
        if self._transport_failed.is_set():
            return
        self._transport_failure = message
        self._transport_failed.set()

    def _next_frame(
        self,
        timeout_seconds: float,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> np.ndarray | None:
        if self._frame_transport == "rawvideo":
            return self._next_raw_frame(timeout_seconds, cancelled=cancelled)
        return self._next_bmp_frame(timeout_seconds, cancelled=cancelled)

    def _next_raw_frame(
        self,
        timeout_seconds: float,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> np.ndarray | None:
        process = self._process
        if process is None or process.stdout is None:
            return None
        deadline = time.monotonic() + timeout_seconds
        geometry = self._wait_raw_geometry(deadline, cancelled)
        if geometry is None:
            return None
        width, height, self._frame_micros = geometry
        frame = np.empty((height, width, 3), dtype=np.uint8)
        view = memoryview(frame).cast("B")
        try:
            completed = self._read_exact(process, view, deadline, cancelled)
        finally:
            view.release()
        if not completed:
            return None
        return frame

    def _wait_raw_geometry(
        self,
        deadline: float,
        cancelled: Callable[[], bool] | None,
    ) -> tuple[int, int, int | None] | None:
        while True:
            if cancelled is not None and cancelled():
                return None
            process = self._process
            if process is None:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                return self._geometries.get(
                    timeout=min(remaining, CAPTURE_OPEN_LOCK_POLL_SECONDS)
                )
            except queue.Empty:
                if self._transport_failed.is_set():
                    return None
                if process.poll() is not None:
                    return None

    def _read_exact(
        self,
        process: subprocess.Popen[bytes],
        destination: memoryview,
        deadline: float,
        cancelled: Callable[[], bool] | None,
    ) -> bool:
        stdout = process.stdout
        if stdout is None:
            return False
        reader = _raw_stdout(stdout)
        offset = 0
        total = len(destination)
        while offset < total:
            if cancelled is not None and cancelled():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                readable, _, _ = select.select(
                    [reader],
                    [],
                    [],
                    min(remaining, CAPTURE_OPEN_LOCK_POLL_SECONDS),
                )
            except (OSError, ValueError):
                return False
            if not readable:
                continue
            try:
                read = _read_stdout_into(reader, destination[offset:])
            except (OSError, ValueError):
                return False
            if read <= 0:
                return False
            offset += read
        return True

    def _next_bmp_frame(
        self,
        timeout_seconds: float,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> np.ndarray | None:
        process = self._process
        if process is None or process.stdout is None:
            return None
        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancelled is not None and cancelled():
                return None
            frame_size = _bmp_frame_size(self._buffer)
            if frame_size is not None and len(self._buffer) >= frame_size:
                encoded = bytes(self._buffer[:frame_size])
                del self._buffer[:frame_size]
                return _decode_capture_bmp(encoded)
            if len(self._buffer) > CAPTURE_FRAME_MAX_BYTES:
                raise RuntimeError("FFmpeg capture frame exceeded 256 MiB")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            readable, _, _ = select.select(
                [process.stdout], [], [], min(remaining, CAPTURE_OPEN_LOCK_POLL_SECONDS)
            )
            if not readable:
                continue
            chunk = process.stdout.read1(CAPTURE_PIPE_READ_CHUNK_BYTES)
            if not chunk:
                return None
            self._buffer.extend(chunk)


def _raw_stdout(stdout: object) -> object:
    """Return the unbuffered pipe so reads cannot race a buffered select."""
    raw = getattr(stdout, "raw", None)
    if raw is None:
        raw = getattr(getattr(stdout, "buffer", None), "raw", None)
    if raw is not None and hasattr(raw, "readinto") and hasattr(raw, "fileno"):
        return raw
    return stdout


def _read_stdout_into(stdout: object, destination: memoryview) -> int:
    """Copy pipe bytes once, directly into the caller-owned frame."""
    readinto = getattr(stdout, "readinto", None)
    if readinto is not None:
        read = readinto(destination)
        return 0 if read is None else int(read)
    read1 = getattr(stdout, "read1", None)
    if read1 is None:
        chunk = stdout.read(len(destination))
    else:
        chunk = read1(len(destination))
    if not chunk:
        return 0
    destination[: len(chunk)] = chunk
    return len(chunk)


def _parse_showinfo_frame(line: bytes) -> tuple[int, int | None, int, int] | None:
    """Return `(index, pts, width, height)` from one raw-capture showinfo line."""
    match = _SHOWINFO_FRAME.search(line)
    if match is None:
        return None
    pts = None if match[2] == b"NOPTS" else int(match[2])
    return int(match[1]), pts, int(match[3]), int(match[4])


def _bmp_frame_size(buffer: bytearray) -> int | None:
    if len(buffer) < 14:
        return None
    if buffer[:2] != b"BM":
        raise RuntimeError("FFmpeg capture emitted an invalid BMP header")
    size = int.from_bytes(buffer[2:6], "little")
    if size < 54 or size > CAPTURE_FRAME_MAX_BYTES:
        raise RuntimeError("FFmpeg capture emitted an invalid BMP size")
    return size


def _decode_capture_bmp(encoded: bytes) -> np.ndarray:
    """Decode FFmpeg's uncompressed BGR BMP without a video/image decoder."""
    if len(encoded) < 54 or encoded[:2] != b"BM":
        raise RuntimeError("FFmpeg capture emitted an invalid BMP frame")
    offset = int.from_bytes(encoded[10:14], "little")
    dib_size = int.from_bytes(encoded[14:18], "little")
    width = int.from_bytes(encoded[18:22], "little", signed=True)
    height = int.from_bytes(encoded[22:26], "little", signed=True)
    planes = int.from_bytes(encoded[26:28], "little")
    bits_per_pixel = int.from_bytes(encoded[28:30], "little")
    compression = int.from_bytes(encoded[30:34], "little")
    if (
        dib_size < 40
        or width <= 0
        or height == 0
        or planes != 1
        or bits_per_pixel != 24
        or compression != 0
    ):
        raise RuntimeError("FFmpeg capture emitted an unsupported BMP frame")
    row_bytes = width * 3
    row_stride = (row_bytes + 3) & ~3
    rows = abs(height)
    required = offset + row_stride * rows
    if offset < 54 or required > len(encoded):
        raise RuntimeError("FFmpeg capture emitted a truncated BMP frame")
    pixels = np.frombuffer(encoded, dtype=np.uint8, count=row_stride * rows, offset=offset)
    image = pixels.reshape(rows, row_stride)[:, :row_bytes].reshape(rows, width, 3)
    if height > 0:
        image = image[::-1]
    return np.ascontiguousarray(image)


class FfmpegCaptureBackend:
    """External configured-FFmpeg capture with bounded process and pipe I/O."""

    def __init__(
        self,
        limiter: CaptureOpenLimiter,
        options: FfmpegCaptureOptions | None = None,
    ) -> None:
        self.limiter = limiter
        self.options = options or FfmpegCaptureOptions()
        if self.options.rtsp_transport not in {"tcp", "udp"}:
            raise ValueError("rtsp_transport must be tcp or udp")
        if self.options.frame_transport not in {"rawvideo", "bmp"}:
            raise ValueError("frame_transport must be rawvideo or bmp")
        self._hardware_acceleration = hardware_mode(self.options.hardware_acceleration)
        self._credential_warning_lock = threading.Lock()
        self._credential_warning_hosts: set[str] = set()
        self._decode_fallback_lock = threading.Lock()
        self._logged_decode_fallbacks: set[tuple[str, str]] = set()

    def create_handle(self) -> CaptureHandle:
        return FfmpegCaptureHandle(
            read_timeout_ms=self.options.read_timeout_ms,
            frame_transport=self.options.frame_transport,
        )

    def open(
        self,
        handle: CaptureHandle,
        source_url: str,
        cancelled: Callable[[], bool],
        *,
        open_timeout_ms: int | None = None,
        shrink_main: bool = False,
    ) -> bool:
        if not isinstance(handle, FfmpegCaptureHandle):
            raise TypeError("FfmpegCaptureBackend requires FfmpegCaptureHandle")
        packet_times = (
            self.options.frame_transport == "rawvideo"
            and packet_reports_supported(self.options.ffmpeg_path)
        )
        plans: tuple[CaptureDecodePlan, ...] | None = None
        if shrink_main:
            plan = self._main_stream_plan() if packet_times else None
            if plan is None:
                handle.refuse("the graphics chip cannot decode main streams with the current settings")
                return False
            plans = (plan,)
        while not cancelled():
            if not self.limiter.acquire(self.options.admission_poll_seconds):
                continue
            try:
                if cancelled():
                    return False
                timeout_ms = max(
                    1,
                    int(
                        self.options.open_timeout_ms
                        if open_timeout_ms is None
                        else open_timeout_ms
                    ),
                )
                if plans is None:
                    plans = self._decode_plans()
                opened = False
                for index, plan in enumerate(plans):
                    if cancelled():
                        handle.close()
                        return False
                    # Close the failed decoder before the next plan so reconnect
                    # backoff is not used for a bad hardware path.
                    handle.close()
                    command = self._command(source_url, plan)
                    report = None
                    if packet_times:
                        report = PacketReport(
                            "capture", keep_seconds=CAPTURE_REPORT_KEEP_SECONDS if shrink_main else 0.0,
                        )
                        command += packet_report_args(*report.write_fds)
                    handle.start(
                        command,
                        decode_plan=plan.name,
                        report=report,
                        pipe_bytes=CAPTURE_MAIN_PIPE_BYTES if shrink_main else 0,
                    )
                    if cancelled():
                        handle.close()
                        return False
                    if handle.prefetch(
                        timeout_ms,
                        cancelled,
                        frame_timeout_ms=self.options.read_timeout_ms,
                    ):
                        opened = True
                        break
                    if cancelled():
                        handle.close()
                        return False
                    detail = handle.error_detail()
                    handle.close()
                    if index + 1 < len(plans):
                        self._log_decode_fallback(
                            plan.name,
                            plans[index + 1].name,
                            detail,
                        )
                return opened
            finally:
                self.limiter.release()
        return False

    def _main_stream_plan(self) -> CaptureDecodePlan | None:
        mode = self.options.main_hardware_acceleration
        return main_stream_decode_plan(mode() if mode is not None else "off", self.options.ffmpeg_path)

    def _decode_plans(self) -> tuple[CaptureDecodePlan, ...]:
        plans = resolve_capture_decode_plans(
            self._hardware_acceleration,
            self.options.ffmpeg_path,
        )
        requested = self._hardware_acceleration
        if requested in {"qsv", "vaapi"} and all(plan.name != requested for plan in plans):
            self._log_decode_fallback(
                requested,
                "cpu",
                "render node or ffmpeg hwaccel is not available",
            )
        return plans

    def _log_decode_fallback(self, failed: str, next_plan: str, detail: str) -> None:
        with self._decode_fallback_lock:
            if (failed, next_plan) in self._logged_decode_fallbacks:
                return
            self._logged_decode_fallbacks.add((failed, next_plan))
        summary = " ".join(redact_secret_text(detail).split())[:400] if detail else "no frame"
        LOGGER.warning(
            "capture decode plan %s failed; trying %s: %s",
            failed,
            next_plan,
            summary,
        )

    def _command(
        self,
        source_url: str,
        plan: CaptureDecodePlan | None = None,
    ) -> list[str]:
        self._warn_credentialed_process_url(source_url)
        requested_rate = (
            self.options.frame_rate()
            if self.options.frame_rate is not None
            else 5.0
        )
        frame_rate = min(10.0, max(0.5, float(requested_rate)))
        minimum_interval = 1.0 / frame_rate
        rawvideo = self.options.frame_transport == "rawvideo"
        if plan is None:
            plan = CaptureDecodePlan("cpu", (), ())
        # Select before hwdownload so frames the rate limit drops are not
        # copied back to system memory. If select cannot run on the hardware
        # frames, this process exits and the next plan is software decode.
        filters = [
            "select='isnan(prev_selected_t)+"
            f"gte(t-prev_selected_t,{minimum_interval:.6f})'",
            *plan.download_filters,
            "format=bgr24",
        ]
        if rawvideo:
            # FFmpeg 8.1 showinfo: checksum=0 skips the plane scan. The n/s
            # fields on that line are the geometry header for the next raw frame.
            filters.append("showinfo@capture=checksum=0")
        video_filter = ",".join(filters)
        command = [
            self.options.ffmpeg_path,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "info" if rawvideo else "error",
        ]
        if rawvideo:
            command.extend(["-nostats", "-filter_threads", "1"])
        command.extend(
            [
                "-threads:v",
                str(max(1, int(self.options.decoder_threads))),
            ]
        )
        input_args = ffmpeg_url_input_args(
            source_url,
            rtsp_transport=self.options.rtsp_transport,
        )
        input_at = input_args.index("-i")
        command.extend(input_args[:input_at])
        # Hardware decode options must sit immediately before `-i`.
        if plan.input_args:
            command.extend(plan.input_args)
        command.extend(input_args[input_at:])
        command.extend(
            [
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                video_filter,
                "-fps_mode",
                "vfr",
                "-pix_fmt",
                "bgr24",
            ]
        )
        if rawvideo:
            command.extend(["-f", "rawvideo", "pipe:1"])
        else:
            command.extend(
                ["-c:v", "bmp", "-f", "image2pipe", "-vcodec", "bmp", "pipe:1"]
            )
        return command

    def _warn_credentialed_process_url(self, source_url: str) -> None:
        try:
            parsed = urlsplit(source_url)
        except ValueError:
            return
        if parsed.username is None and parsed.password is None:
            return
        host = parsed.hostname or "unknown"
        with self._credential_warning_lock:
            if host in self._credential_warning_hosts:
                return
            self._credential_warning_hosts.add(host)
        LOGGER.warning(
            "camera capture URL for host %s contains credentials that external "
            "FFmpeg exposes in its process arguments; route the camera through "
            "a credential-free go2rtc restream",
            host,
        )


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    """Timestamped frame; shared instances expose a read-only image array."""

    source: str
    image: np.ndarray
    # When the camera's video arrived.
    captured_at_epoch: float
    # When this process had the decoded frame, 0.3 to 1 s later.
    captured_at_monotonic: float
    captured_at_iso: str
    width: int
    height: int
    sequence: int
    generation: int = 0
    # Detection's "live" frame came from the main stream: the recording's own
    # view, at a smaller size.
    from_main: bool = False


@dataclass(frozen=True, slots=True)
class SourceStartResult:
    running: bool
    started: bool


class LatestFrameObserver:
    """Run one potentially slow observer behind a latest-only mailbox."""

    def __init__(
        self,
        *,
        camera_id: str,
        observer: Callable[[CapturedFrame], None],
        on_result: Callable[[str, float, float, BaseException | None], None],
        monotonic_clock: Callable[[], float],
    ) -> None:
        self.camera_id = camera_id
        self._observer = observer
        self._on_result = on_result
        self._monotonic_clock = monotonic_clock
        self._condition = threading.Condition()
        self._stop = False
        # Keep one latest frame per source. A single shared slot allowed a busy
        # main stream to replace the live frame needed by motion analysis (and
        # vice versa) before the observer could route either frame.
        self._pending: dict[str, CapturedFrame] = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                if self._stop:
                    raise RuntimeError(
                        f"capture observer is still stopping for {self.camera_id}"
                    )
                return
            self._stop = False
            self._pending.clear()
            thread = threading.Thread(
                target=self._run,
                name=f"camera-{self.camera_id}-observer",
                daemon=False,
            )
            self._thread = thread
            thread.start()

    def submit(self, frame: CapturedFrame) -> tuple[bool, bool]:
        with self._condition:
            if self._stop or self._thread is None or not self._thread.is_alive():
                return False, False
            replaced = frame.source in self._pending
            self._pending[frame.source] = frame
            self._condition.notify()
            return True, replaced

    def request_stop(self) -> None:
        with self._condition:
            self._stop = True
            self._pending.clear()
            self._condition.notify_all()

    def wait_stopped(self, timeout: float) -> bool:
        with self._condition:
            thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout=max(0.0, timeout))
        stopped = not thread.is_alive()
        if stopped:
            with self._condition:
                if self._thread is thread:
                    self._thread = None
        return stopped

    def running(self) -> bool:
        with self._condition:
            return self._thread is not None and self._thread.is_alive()

    def pending(self) -> bool:
        with self._condition:
            return bool(self._pending)

    def thread(self) -> threading.Thread | None:
        with self._condition:
            return self._thread

    def close(self) -> None:
        if self.running():
            raise RuntimeError(
                f"capture observer is still running for {self.camera_id}"
            )

    def _run(self) -> None:
        try:
            while True:
                with self._condition:
                    while not self._pending and not self._stop:
                        self._condition.wait()
                    if self._stop:
                        return
                    # Dict insertion order provides simple fairness: replacing
                    # one source keeps its position, while a newly pending
                    # source is queued behind sources already waiting.
                    source = next(iter(self._pending))
                    frame = self._pending.pop(source)
                started = self._monotonic_clock()
                wait_ms = max(
                    0.0,
                    (started - frame.captured_at_monotonic) * 1000.0,
                )
                error: BaseException | None = None
                try:
                    self._observer(frame)
                except BaseException as exc:
                    error = exc
                duration_ms = max(
                    0.0,
                    (self._monotonic_clock() - started) * 1000.0,
                )
                self._on_result(frame.source, wait_ms, duration_ms, error)
        finally:
            with self._condition:
                # Preserve the mailbox container across generations. start()
                # clears it before launching the replacement thread.
                self._pending.clear()


class _StreamAttempt:
    """Open a stream on its own thread while the current one is still read."""

    def __init__(
        self,
        name: str,
        handle: CaptureHandle,
        open_stream: Callable[[CaptureHandle, Callable[[], bool]], bool],
    ) -> None:
        self.handle = handle
        self.opened = False
        self._open_stream = open_stream
        self._cancelled = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=False)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.opened = self._open_stream(self.handle, self._cancelled.is_set) and self.handle.is_opened()
        except Exception as error:
            LOGGER.warning("%s failed: %s", self._thread.name, redact_secret_text(error)[:160])

    @property
    def finished(self) -> bool:
        return not self._thread.is_alive()

    def cancel(self) -> None:
        self._cancelled.set()
        self._thread.join()
        self.handle.close()


class CameraCaptureService:
    """Own both capture sources, their latest frames, and native lifecycle."""

    def __init__(
        self,
        *,
        camera_id: str,
        source_url: Callable[[str], str],
        backend: CaptureBackend,
        frame_observer: Callable[[CapturedFrame], None] | None = None,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        stale_seconds: float = FRAME_STALE_SECONDS,
        main_idle_seconds: float = MAIN_SOURCE_IDLE_SECONDS,
        retry_initial_seconds: float = CAPTURE_RETRY_INITIAL_SECONDS,
        retry_max_seconds: float = CAPTURE_RETRY_MAX_SECONDS,
        initial_open_timeout_ms: int = CAPTURE_OPEN_TIMEOUT_MS,
        reconnect_open_timeout_ms: int = CAPTURE_RECONNECT_OPEN_TIMEOUT_MS,
        media_sessions: MediaSessionManager | None = None,
        owner_generation: str | int | None = None,
        detect_main: bool = False,
        recorded_time: RecordedTime | None = None,
    ) -> None:
        """``detect_main`` reads the main stream for the ``live`` source.

        The small stream takes over while main cannot be used.
        ``recorded_time`` finds a packet's time in this camera's recording.
        """
        self.camera_id = camera_id
        self._detect_main = detect_main
        self._recorded_time = recorded_time
        self._live_from_main: bool | None = None
        self._main_reason = ""
        self._main_retry_at: float | None = None
        self._source_url = source_url
        self.backend = backend
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self.stale_seconds = stale_seconds
        self.main_idle_seconds = main_idle_seconds
        self.retry_initial_seconds = retry_initial_seconds
        self.retry_max_seconds = retry_max_seconds
        self.initial_open_timeout_ms = max(1, int(initial_open_timeout_ms))
        self.reconnect_open_timeout_ms = max(
            self.initial_open_timeout_ms,
            int(reconnect_open_timeout_ms),
        )
        self._media_sessions = media_sessions
        self._owner_generation = owner_generation
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._stop.set()
        self._threads: dict[str, threading.Thread] = {}
        self._source_stops: dict[str, threading.Event] = {}
        self._all_threads: dict[
            threading.Thread,
            tuple[str, threading.Event],
        ] = {}
        self._frames: dict[str, CapturedFrame] = {}
        self._last_access: dict[str, float] = {}
        self._errors: dict[str, str] = {}
        self._last_live_error = ""
        self._dimensions: dict[str, dict[str, int]] = {}
        self._frame_times: dict[str, deque[float]] = {
            "live": deque(maxlen=600),
            "main": deque(maxlen=600),
        }
        self._observer_durations_ms: dict[str, deque[float]] = {
            "live": deque(maxlen=600),
            "main": deque(maxlen=600),
        }
        self._observer_waits_ms: dict[str, deque[float]] = {
            "live": deque(maxlen=600),
            "main": deque(maxlen=600),
        }
        self._observer_dispatch = (
            LatestFrameObserver(
                camera_id=camera_id,
                observer=frame_observer,
                on_result=self._record_observer_result,
                monotonic_clock=monotonic_clock,
            )
            if frame_observer is not None
            else None
        )
        self._stats: dict[str, dict[str, int | float]] = {
            source: {
                "frames_received": 0,
                "frames_timed_by_packet": 0,
                "frames_timed_by_recording": 0,
                "stream_switches": 0,
                "frames_out_of_order": 0,
                "capture_delay_last_ms": 0.0,
                "read_failures": 0,
                "open_failures": 0,
                "open_timeout_escalations": 0,
                "last_open_timeout_ms": 0,
                "reconnects": 0,
                "starts": 0,
                "observer_errors": 0,
                "close_failures": 0,
                "frame_copy_count": 0,
                "frame_copy_bytes": 0,
                "frame_transfer_count": 0,
                "frame_transfer_bytes": 0,
                "observer_calls": 0,
                "observer_submissions": 0,
                "observer_frames_replaced": 0,
                "observer_wait_total_ms": 0.0,
                "observer_wait_last_ms": 0.0,
                "observer_wait_max_ms": 0.0,
                "observer_total_ms": 0.0,
                "observer_last_ms": 0.0,
                "observer_max_ms": 0.0,
            }
            for source in ("live", "main")
        }
        self._sequence = 0
        self._generation = 0
        self._decode_plans: dict[str, str] = {}

    @staticmethod
    def _normalize_source(source: str) -> str:
        normalized = str(source).strip().lower()
        if normalized not in {"live", "main"}:
            raise ValueError(f"unsupported camera capture source: {source!r}")
        return normalized

    def start(self) -> bool:
        with self._lock:
            starting_generation = self._stop.is_set()
            if starting_generation:
                lingering = [
                    source
                    for thread, (source, _stop_event) in self._all_threads.items()
                    if thread.is_alive()
                ]
                if lingering:
                    raise RuntimeError(
                        f"cannot restart capture for {self.camera_id} while "
                        f"sources are stopping: {', '.join(sorted(lingering))}"
                    )
                if (
                    self._observer_dispatch is not None
                    and self._observer_dispatch.running()
                ):
                    raise RuntimeError(
                        f"cannot restart capture for {self.camera_id} while "
                        "observer is stopping"
                    )
            self._stop.clear()
            if starting_generation:
                self._generation += 1
        if self._observer_dispatch is not None:
            try:
                self._observer_dispatch.start()
            except BaseException:
                self._stop.set()
                raise
        return self.ensure_source("live").running

    def ensure_source(self, source: str) -> SourceStartResult:
        source = self._normalize_source(source)
        with self._lock:
            if self._stop.is_set():
                return SourceStartResult(False, False)
            thread = self._threads.get(source)
            source_stop = self._source_stops.get(source)
            if (
                thread is not None
                and thread.is_alive()
                and source_stop is not None
                and not source_stop.is_set()
            ):
                return SourceStartResult(True, False)
            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._run_source,
                args=(source, stop_event),
                name=f"camera-{self.camera_id}-{source}",
                daemon=False,
            )
            self._source_stops[source] = stop_event
            self._threads[source] = thread
            self._all_threads[thread] = (source, stop_event)
            try:
                thread.start()
            except BaseException:
                if self._threads.get(source) is thread:
                    self._threads.pop(source, None)
                    self._source_stops.pop(source, None)
                self._all_threads.pop(thread, None)
                raise
        return SourceStartResult(True, True)

    def request_frame(self, source: str) -> CapturedFrame | None:
        source = self._normalize_source(source)
        if self._stop.is_set():
            return None
        with self._lock:
            self._last_access[source] = self._monotonic_clock()
        if not self.ensure_source(source).running:
            return None
        return self.latest(source)

    def latest(self, source: str) -> CapturedFrame | None:
        source = self._normalize_source(source)
        now = self._monotonic_clock()
        with self._lock:
            frame = self._frames.get(source)
            if frame is None or now - frame.captured_at_monotonic > self.stale_seconds:
                return None
        # Published frames are immutable, so retaining the frame reference is
        # safe while the potentially large writable copy happens without
        # blocking capture publication or lifecycle/status access.
        copied_image = frame.image.copy()
        with self._lock:
            self._stats[source]["frame_copy_count"] += 1
            self._stats[source]["frame_copy_bytes"] += int(copied_image.nbytes)
        return CapturedFrame(
            source=frame.source,
            image=copied_image,
            captured_at_epoch=frame.captured_at_epoch,
            captured_at_monotonic=frame.captured_at_monotonic,
            captured_at_iso=frame.captured_at_iso,
            width=frame.width,
            height=frame.height,
            sequence=frame.sequence,
            generation=frame.generation,
            from_main=frame.from_main,
        )

    def request_stop(self) -> None:
        self._stop.set()
        if self._observer_dispatch is not None:
            self._observer_dispatch.request_stop()
        with self._lock:
            stops = tuple(
                stop_event
                for _source, stop_event in self._all_threads.values()
            )
        for stop_event in stops:
            stop_event.set()

    def wait_stopped(self, timeout: float) -> dict[str, threading.Thread]:
        deadline = self._monotonic_clock() + max(0.0, timeout)
        with self._lock:
            threads = tuple(
                (source, thread)
                for thread, (source, _stop_event) in self._all_threads.items()
            )
        for _source, thread in threads:
            thread.join(timeout=max(0.0, deadline - self._monotonic_clock()))
        alive: dict[str, threading.Thread] = {}
        for source, thread in threads:
            if not thread.is_alive():
                continue
            label = source
            suffix = 2
            while label in alive:
                label = f"{source}#{suffix}"
                suffix += 1
            alive[label] = thread
        if (
            self._observer_dispatch is not None
            and not self._observer_dispatch.wait_stopped(
                max(0.0, deadline - self._monotonic_clock())
            )
        ):
            observer_thread = self._observer_dispatch.thread()
            if observer_thread is not None:
                alive["observer"] = observer_thread
        with self._lock:
            for thread, (source, stop_event) in tuple(self._all_threads.items()):
                if thread.is_alive():
                    continue
                self._all_threads.pop(thread, None)
                if (
                    self._threads.get(source) is thread
                    and self._source_stops.get(source) is stop_event
                ):
                    self._threads.pop(source, None)
                    self._source_stops.pop(source, None)
            if not alive:
                self._frames.clear()
                self._last_access.clear()
                self._errors.clear()
                self._last_live_error = ""
                for times in self._frame_times.values():
                    times.clear()
        return alive

    def close(self) -> None:
        with self._lock:
            alive = {
                source: thread
                for thread, (source, _stop_event) in self._all_threads.items()
                if thread.is_alive()
            }
        if alive:
            raise RuntimeError(
                f"capture sources still running for {self.camera_id}: "
                f"{', '.join(sorted(alive))}"
            )
        if self._observer_dispatch is not None:
            self._observer_dispatch.close()

    def status(self) -> dict[str, object]:
        now = self._monotonic_clock()
        with self._lock:
            capture_stats: dict[str, dict[str, int | float]] = {}
            for source in ("live", "main"):
                times = self._frame_times[source]
                while times and now - times[0] > 10.0:
                    times.popleft()
                fps = (
                    (len(times) - 1) / max(0.001, times[-1] - times[0])
                    if len(times) >= 2 and now - times[-1] <= self.stale_seconds
                    else 0.0
                )
                capture_stats[source] = {**self._stats[source], "fps": round(fps, 2)}
                observer_calls = int(capture_stats[source]["observer_calls"])
                capture_stats[source]["observer_average_ms"] = round(
                    float(capture_stats[source]["observer_total_ms"])
                    / max(1, observer_calls),
                    3,
                )
                durations = sorted(self._observer_durations_ms[source])
                capture_stats[source]["observer_p95_ms"] = self._percentile(
                    durations,
                    0.95,
                )
                capture_stats[source]["observer_p99_ms"] = self._percentile(
                    durations,
                    0.99,
                )
                observer_waits = sorted(self._observer_waits_ms[source])
                capture_stats[source]["observer_wait_average_ms"] = round(
                    float(capture_stats[source]["observer_wait_total_ms"])
                    / max(1, observer_calls),
                    3,
                )
                capture_stats[source]["observer_wait_p95_ms"] = self._percentile(
                    observer_waits,
                    0.95,
                )
                capture_stats[source]["observer_wait_p99_ms"] = self._percentile(
                    observer_waits,
                    0.99,
                )
            live = self._frames.get("live")
            main = self._frames.get("main")
            return {
                "live_running": self._thread_running_locked("live"),
                "main_running": self._thread_running_locked("main"),
                "live_frame_at": live.captured_at_iso if live is not None else "",
                "main_frame_at": main.captured_at_iso if main is not None else "",
                "live_frame_monotonic": (
                    live.captured_at_monotonic if live is not None else None
                ),
                "main_frame_monotonic": (
                    main.captured_at_monotonic if main is not None else None
                ),
                "last_error": self._last_live_error,
                "main_error": self._errors.get("main", ""),
                "observer_running": (
                    self._observer_dispatch.running()
                    if self._observer_dispatch is not None
                    else False
                ),
                "observer_pending": (
                    self._observer_dispatch.pending()
                    if self._observer_dispatch is not None
                    else False
                ),
                "stream_dimensions": {
                    source: dict(dimensions)
                    for source, dimensions in self._dimensions.items()
                },
                "capture_stats": capture_stats,
                "detection_stream": self._detection_stream_locked(now),
                "decode_plan": {
                    "live": self._decode_plans.get("live", ""),
                    "main": self._decode_plans.get("main", ""),
                },
            }

    def _detection_stream_locked(self, now: float) -> dict[str, object]:
        """Which stream detection reads, when the camera is set to use main."""
        if not self._detect_main:
            return {}
        return {
            "stream": {None: "", True: "main", False: "small"}[self._live_from_main],
            "reason": self._main_reason,
            "main_retry_seconds": (
                round(max(0.0, self._main_retry_at - now), 1) if self._main_retry_at is not None else None
            ),
        }

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def frame_ready(self, source: str = "live") -> bool:
        """Return freshness without copying the captured image."""
        source = self._normalize_source(source)
        now = self._monotonic_clock()
        with self._lock:
            frame = self._frames.get(source)
            return bool(
                frame is not None
                and now - frame.captured_at_monotonic <= self.stale_seconds
            )

    def source_is_idle(self, source: str) -> bool:
        source = self._normalize_source(source)
        if source == "live":
            return False
        with self._lock:
            return self._source_is_idle_locked(source, self._monotonic_clock())

    def threads(self) -> dict[str, threading.Thread]:
        with self._lock:
            return dict(self._threads)

    def _thread_running_locked(self, source: str) -> bool:
        thread = self._threads.get(source)
        return bool(thread is not None and thread.is_alive())

    def _source_is_idle_locked(self, source: str, now: float) -> bool:
        last_access = self._last_access.get(source)
        return last_access is None or now - last_access >= self.main_idle_seconds

    def _should_exit_for_idle(
        self,
        source: str,
        stop_event: threading.Event,
    ) -> bool:
        if source == "live":
            return False
        with self._lock:
            idle = self._source_is_idle_locked(source, self._monotonic_clock())
            if idle and self._source_stops.get(source) is stop_event:
                # A concurrent request sees this source as stopping and creates
                # a replacement instead of returning a thread about to exit.
                stop_event.set()
            return idle

    def _run_source(self, source: str, stop_event: threading.Event) -> None:
        retry_delay = self.retry_initial_seconds
        consecutive_open_failures = 0
        choice = StreamChoice() if source == "live" and self._detect_main else None
        attempt: _StreamAttempt | None = None
        session = None
        if self._media_sessions is not None:
            session = self._media_sessions.acquire(
                MediaSessionRequest(
                    (
                        MediaSessionKind.CAPTURE_LIVE
                        if source == "live"
                        else MediaSessionKind.CAPTURE_MAIN
                    ),
                    camera_id=self.camera_id,
                    source=source,
                    resources={MediaResourceClass.CAPTURE_PROCESS: 1},
                    owner_generation=self._owner_generation,
                ),
                blocking=False,
            )
            session.cancellation.add_callback(
                lambda _reason: stop_event.set()
            )
        try:
            while not self._cancelled(stop_event):
                if self._should_exit_for_idle(source, stop_event):
                    return
                failure_reason = ""
                handle: CaptureHandle | None = None
                session_received_frame = False
                untimed = False
                # Main is opened here, or beside the small stream below. The
                # small one may fail while an attempt at main is under way.
                if choice is not None and attempt is not None and attempt.finished:
                    attempt = self._try_main_beside(choice, attempt, stop_event)
                    if attempt is not None:
                        handle, attempt = attempt.handle, None
                opened = handle is not None
                from_main = opened or (
                    choice is not None
                    and attempt is None
                    and choice.next_is_main(self._monotonic_clock())
                )
                try:
                    if handle is None:
                        handle = self.backend.create_handle()
                    open_timeout_ms = (
                        self.reconnect_open_timeout_ms
                        # A main stream's first keyframe alone can take seconds.
                        if source == "live" and (consecutive_open_failures > 0 or from_main)
                        else self.initial_open_timeout_ms
                    )
                    if not opened:
                        with self._lock:
                            self._stats[source]["last_open_timeout_ms"] = open_timeout_ms
                            if open_timeout_ms > self.initial_open_timeout_ms:
                                self._stats[source]["open_timeout_escalations"] += 1
                        opened = self._open_stream(
                            source,
                            handle,
                            lambda: self._cancelled(stop_event),
                            open_timeout_ms,
                            from_main,
                        )
                    if self._cancelled(stop_event):
                        return
                    if not opened or not handle.is_opened():
                        consecutive_open_failures += 1
                        failure_reason = self._capture_failure_reason(
                            "failed to open stream",
                            handle,
                        )
                        self._increment(source, "open_failures")
                        self._set_error(source, failure_reason)
                    else:
                        clock = self._stream_opened(source, handle, choice, from_main)
                        timed_at: float | None = None
                        with self._lock:
                            stats = self._stats[source]
                            if stats["frames_received"] > 0:
                                stats["reconnects"] += 1
                            stats["starts"] += 1
                        while not self._cancelled(stop_event):
                            if self._should_exit_for_idle(source, stop_event):
                                return
                            if choice is not None and not from_main:
                                attempt = self._try_main_beside(choice, attempt, stop_event)
                                if attempt is not None and attempt.finished and attempt.opened:
                                    small, handle, attempt = handle, attempt.handle, None
                                    small.close()
                                    from_main = True
                                    clock = self._stream_opened(source, handle, choice, True)
                                    timed_at = None
                            ok, image = handle.read()
                            if not ok or image is None:
                                if self._cancelled(stop_event):
                                    break
                                if not session_received_frame:
                                    consecutive_open_failures += 1
                                failure_reason = self._capture_failure_reason(
                                    "stream read failed",
                                    handle,
                                )
                                self._increment(source, "read_failures")
                                self._set_error(source, failure_reason)
                                break
                            if self._cancelled(stop_event):
                                break
                            arrived_at = self._arrived_at(handle)
                            now = self._monotonic_clock()
                            if arrived_at is not None:
                                timed_at = now
                            elif from_main and timed_at is not None and now - timed_at > CAPTURE_UNTIMED_SECONDS:
                                # Frames can no longer be matched to the recording.
                                # Its recorder connects anew after such a jump too.
                                untimed = True
                                failure_reason = "the main stream's timestamps jumped"
                                self._increment(source, "read_failures")
                                self._set_error(source, failure_reason)
                                break
                            session_received_frame = True
                            consecutive_open_failures = 0
                            retry_delay = self.retry_initial_seconds
                            self._publish_frame(
                                source,
                                image,
                                stop_event,
                                arrived_at,
                                clock=clock,
                                micros=getattr(handle, "frame_micros", None),
                                from_main=from_main,
                            )
                except Exception as exc:
                    if not session_received_frame:
                        consecutive_open_failures += 1
                    failure_reason = f"stream error: {redact_secret_text(exc)[:160]}"
                    self._set_error(source, failure_reason)
                    LOGGER.warning(
                        "camera stream failed for %s/%s: %s",
                        self.camera_id,
                        source,
                        failure_reason,
                    )
                finally:
                    if handle is not None:
                        try:
                            handle.close()
                        except Exception as exc:
                            self._increment(source, "close_failures")
                            LOGGER.warning(
                                "camera stream close failed for %s/%s: %s",
                                self.camera_id,
                                source,
                                redact_secret_text(exc)[:160],
                            )
                if self._cancelled(stop_event) or self._should_exit_for_idle(
                    source, stop_event
                ):
                    break
                wait_delay = retry_delay
                if choice is not None:
                    decoding = not untimed and bool(getattr(handle, "decoding_failed", False))
                    self._stream_failed(choice, from_main, decoding, failure_reason)
                    if from_main and decoding:
                        wait_delay = 0.0  # The small stream is not at fault.
                LOGGER.info(
                    "camera=%s source=%s retry_delay=%s failure_reason=%s",
                    self.camera_id,
                    source,
                    wait_delay,
                    failure_reason,
                )
                if source != "live":
                    with self._lock:
                        last_access = self._last_access.get(source)
                    if last_access is not None:
                        idle_in = max(
                            0.0,
                            self.main_idle_seconds
                            - (self._monotonic_clock() - last_access),
                        )
                        wait_delay = min(wait_delay, idle_in)
                if stop_event.wait(wait_delay):
                    break
                if wait_delay > 0:
                    retry_delay = min(retry_delay * 2.0, self.retry_max_seconds)
        finally:
            if attempt is not None:
                attempt.cancel()
            self._source_finished(source, stop_event)
            if session is not None:
                session.close()

    def _open_stream(
        self,
        source: str,
        handle: CaptureHandle,
        cancelled: Callable[[], bool],
        open_timeout_ms: int,
        from_main: bool,
    ) -> bool:
        """One admitted open. ``from_main``: the main stream, sized for detection."""
        options = {"open_timeout_ms": open_timeout_ms}
        if from_main:
            options["shrink_main"] = True
        url = self._source_url("main" if from_main else source)
        if self._media_sessions is None:
            return self.backend.open(handle, url, cancelled, **options)
        while not cancelled():
            try:
                open_session = self._media_sessions.acquire(
                    MediaSessionRequest(
                        MediaSessionKind.CAPTURE_OPEN,
                        camera_id=self.camera_id,
                        source=source,
                        resources={MediaResourceClass.CAPTURE_OPEN: 1},
                        owner_generation=self._owner_generation,
                    ),
                    timeout=0.1,
                )
            except MediaSessionAdmissionError:
                continue
            with open_session:
                return self.backend.open(handle, url, cancelled, **options)
        return False

    def _stream_opened(
        self,
        source: str,
        handle: CaptureHandle,
        choice: StreamChoice | None,
        from_main: bool,
    ) -> RecordingClock | None:
        handle.set_buffer_size(1)
        decode_plan = str(getattr(handle, "decode_plan", "") or "")
        if decode_plan:
            with self._lock:
                self._decode_plans[source] = decode_plan
        self._set_error(source, "")
        if choice is not None:
            choice.opened(from_main, self._monotonic_clock())
            self._note_choice(choice)
        recording_clock = getattr(handle, "recording_clock", None)
        if not from_main or self._recorded_time is None or not callable(recording_clock):
            return None
        return recording_clock(self._recorded_time)

    def _stream_failed(self, choice: StreamChoice, from_main: bool, decoding: bool, reason: str) -> None:
        choice.failed(from_main, decoding=decoding, now=self._monotonic_clock())
        self._note_choice(choice)
        if from_main and choice.retry_in(self._monotonic_clock()) is not None:
            LOGGER.warning(
                "camera=%s detection cannot use the main stream (%s); using the small stream, next try in %.0f s: %s",
                self.camera_id,
                choice.reason,
                choice.retry_in(self._monotonic_clock()),
                reason,
            )

    def _note_choice(self, choice: StreamChoice) -> None:
        now = self._monotonic_clock()
        retry_in = choice.retry_in(now)
        with self._lock:
            self._main_reason = choice.reason
            self._main_retry_at = None if retry_in is None else now + retry_in

    def _try_main_beside(
        self,
        choice: StreamChoice,
        attempt: _StreamAttempt | None,
        stop_event: threading.Event,
    ) -> _StreamAttempt | None:
        """Start or follow an attempt at main. A finished one has its first frame."""
        if attempt is None:
            if not choice.main_due(self._monotonic_clock()):
                return None
            return _StreamAttempt(
                f"camera-{self.camera_id}-main-attempt",
                self.backend.create_handle(),
                lambda handle, cancelled: self._open_stream(
                    "live",
                    handle,
                    lambda: cancelled() or self._cancelled(stop_event),
                    self.reconnect_open_timeout_ms,
                    True,
                ),
            )
        if not attempt.finished or attempt.opened:
            return attempt
        reason = self._capture_failure_reason("failed to open stream", attempt.handle)
        attempt.handle.close()
        self._stream_failed(choice, True, bool(getattr(attempt.handle, "decoding_failed", False)), reason)
        return None

    @staticmethod
    def _arrived_at(handle: CaptureHandle) -> float | None:
        captured_at = getattr(handle, "captured_at", None)
        return captured_at() if callable(captured_at) else None

    def _cancelled(self, stop_event: threading.Event) -> bool:
        return self._stop.is_set() or stop_event.is_set()

    @staticmethod
    def _capture_failure_reason(summary: str, handle: CaptureHandle) -> str:
        error_detail = getattr(handle, "error_detail", None)
        if not callable(error_detail):
            return summary
        try:
            raw_detail = error_detail()
        except Exception:
            return summary
        if not isinstance(raw_detail, str):
            return summary
        detail = redact_secret_text(raw_detail).strip()
        return f"{summary}: {detail[:400]}" if detail else summary

    def _publish_frame(
        self,
        source: str,
        image: np.ndarray,
        stop_event: threading.Event | None = None,
        captured_at: float | None = None,
        *,
        clock: RecordingClock | None = None,
        micros: int | None = None,
        from_main: bool = False,
    ) -> bool:
        captured_at_epoch = self._wall_clock()
        captured_at_monotonic = self._monotonic_clock()
        delay = 0.0
        recorded = None
        if captured_at is not None:
            received_at_epoch = captured_at_epoch
            delay = max(0.0, captured_at_monotonic - captured_at)
            captured_at_epoch -= delay
            if clock is not None and micros is not None:
                recorded = clock.epoch(micros, arrived=captured_at_epoch, now=received_at_epoch)
            if recorded is not None:
                captured_at_epoch = recorded
                delay = max(0.0, received_at_epoch - recorded)
        captured_at_iso = datetime.fromtimestamp(
            captured_at_epoch, timezone.utc
        ).isoformat()
        with self._lock:
            if self._stop.is_set() or (
                stop_event is not None and stop_event.is_set()
            ):
                return False
            previous = self._frames.get(source)
            if captured_at is not None:
                stats = self._stats[source]
                stats["capture_delay_last_ms"] = round(delay * 1000.0, 3)
                stats["frames_timed_by_recording" if recorded is not None else "frames_timed_by_packet"] += 1
                if (
                    previous is not None
                    and 0.0 <= previous.captured_at_epoch - captured_at_epoch < CAPTURE_TIME_STEP_SECONDS
                ):
                    # Better no frame than one with an invented time.
                    stats["frames_out_of_order"] += 1
                    return False
            if source == "live":
                if self._live_from_main not in (None, from_main):
                    # A different picture of the same scene. Whatever compares
                    # frames must not compare across this.
                    self._generation += 1
                    self._stats[source]["stream_switches"] += 1
                self._live_from_main = from_main
            self._sequence += 1
            # CaptureHandle.read() transfers ownership. Store that allocation
            # directly and make shared access read-only; latest() remains the
            # explicit writable-copy boundary for independent consumers.
            stored_image = image
            stored_image.setflags(write=False)
            frame = CapturedFrame(
                source=source,
                image=stored_image,
                captured_at_epoch=captured_at_epoch,
                captured_at_monotonic=captured_at_monotonic,
                captured_at_iso=captured_at_iso,
                width=int(image.shape[1]),
                height=int(image.shape[0]),
                sequence=self._sequence,
                generation=self._generation,
                from_main=from_main,
            )
            self._frames[source] = frame
            self._dimensions[source] = {
                "width": frame.width,
                "height": frame.height,
            }
            self._frame_times[source].append(captured_at_monotonic)
            self._stats[source]["frames_received"] += 1
            self._stats[source]["frame_transfer_count"] += 1
            self._stats[source]["frame_transfer_bytes"] += int(stored_image.nbytes)
        if self._observer_dispatch is not None:
            accepted, replaced = self._observer_dispatch.submit(frame)
            if accepted:
                with self._lock:
                    self._stats[source]["observer_submissions"] += 1
                    if replaced:
                        self._stats[source]["observer_frames_replaced"] += 1
        return True

    def _record_observer_result(
        self,
        source: str,
        wait_ms: float,
        observer_ms: float,
        error: BaseException | None,
    ) -> None:
        failures = 0
        with self._lock:
            stats = self._stats[source]
            stats["observer_calls"] += 1
            stats["observer_wait_total_ms"] += wait_ms
            stats["observer_wait_last_ms"] = wait_ms
            stats["observer_wait_max_ms"] = max(
                float(stats["observer_wait_max_ms"]),
                wait_ms,
            )
            stats["observer_total_ms"] += observer_ms
            stats["observer_last_ms"] = observer_ms
            stats["observer_max_ms"] = max(
                float(stats["observer_max_ms"]),
                observer_ms,
            )
            self._observer_durations_ms[source].append(observer_ms)
            self._observer_waits_ms[source].append(wait_ms)
            if error is not None:
                stats["observer_errors"] += 1
                failures = int(stats["observer_errors"])
        if error is not None and (failures == 1 or failures % 100 == 0):
            LOGGER.error(
                "capture frame observer failed for %s/%s (failures=%s): %s",
                self.camera_id,
                source,
                failures,
                redact_secret_text(error),
            )

    @staticmethod
    def _percentile(values: list[float], percentile: float) -> float:
        if not values:
            return 0.0
        index = min(len(values) - 1, max(0, int(math.ceil(len(values) * percentile) - 1)))
        return round(float(values[index]), 3)

    def _source_finished(self, source: str, stop_event: threading.Event) -> None:
        current = threading.current_thread()
        with self._lock:
            self._all_threads.pop(current, None)
            if (
                self._threads.get(source) is current
                and self._source_stops.get(source) is stop_event
            ):
                self._threads.pop(source, None)
                self._source_stops.pop(source, None)
                self._last_access.pop(source, None)
                if source != "live":
                    self._frames.pop(source, None)
                    self._errors.pop(source, None)

    def _set_error(self, source: str, message: str) -> None:
        message = redact_secret_text(message)
        with self._lock:
            self._errors[source] = message
            if source == "live":
                self._last_live_error = message

    def _increment(self, source: str, key: str) -> int:
        with self._lock:
            self._stats[source][key] = int(self._stats[source][key]) + 1
            return int(self._stats[source][key])
