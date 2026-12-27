"""Decode recorded frames a GOP run at a time, for any consumer.

A run is the frames ``[start, stop)`` of one file, decoded once from the
keyframe before ``start`` (see ``recording_frame_steps.frame_run``). Timeline
frame stepping encodes them for the browser; face capture searches them. Both
go through the shared recorded-frame decoder for thread limits, process
handling and failure classes.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import numpy as np

from .evidence_work import admission_budget, check_evidence_cancellation, evidence_wait_timeout
from .recorded_decoder import (
    FAILURE_BITSTREAM,
    FAILURE_MISSING_INPUT,
    FAILURE_OTHER,
    FAILURE_SPAWN,
    FAILURE_TIMEOUT,
    FAILURE_UNFINALIZED_INPUT,
    FAILURE_UNREADABLE_INPUT,
    DecodePlan,
    StreamingDecode,
    build_decode_command,
    recorded_decode_plans,
    read_bmp_frames,
    run_decoder,
    warn_decoder_errors,
    warn_decoder_failure,
)
from .recording_frame_steps import (
    FRAME_TIME_TOLERANCE_SECONDS,
    SegmentFrames,
    parse_packet_listing,
    showinfo_times,
)
from .recording_media import recording_decode_seek
from .recording_names import untrusted_recording_path
from .security import redact_secret_text

LOGGER = logging.getLogger(__name__)

# Failures that belong to the file, not to the decoder: another attempt on
# the CPU may still read it, and the GPU stays in use for other files.
STREAM_FAILURES = frozenset({
    FAILURE_BITSTREAM, FAILURE_MISSING_INPUT, FAILURE_UNFINALIZED_INPUT, FAILURE_UNREADABLE_INPUT,
})
FRAME_LIST_TIMEOUT_SECONDS = 8.0
# Decoded frames held while their times are read from stderr.
STREAM_PENDING_BYTES = 64 * 1024 * 1024
# A GPU stream with no first frame by then is hung; the CPU still has the
# decoder's own (longer) first-output budget.
STREAM_HARDWARE_FIRST_OUTPUT_SECONDS = 10.0


class FrameRunError(RuntimeError):
    """No frames: ``failure`` is the recorded-decoder failure class."""

    def __init__(self, failure: str, message: str, *, hardware_failed: bool = False) -> None:
        super().__init__(message)
        self.failure = failure
        self.hardware_failed = hardware_failed


class FrameSequenceChanged(Exception):
    """The recording no longer reproduces a previously decoded sequence."""


FileGeneration = tuple[int, int, int, int, int] | None


def file_generation(path: Path) -> FileGeneration:
    try:
        stat = path.stat()
    except OSError:
        # A missing segment is reported by the decoder. Its disappearance
        # still invalidates a checkpoint made while the file was present.
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass(frozen=True, slots=True)
class FrameRun:
    """Decoded frames as (seconds from the file's start time, BGR image)."""

    frames: list[tuple[float, np.ndarray]]
    # A hardware attempt failed for a reason other than the file; callers
    # that share a GPU back off from it for a while.
    hardware_failed: bool = False


def raw_bgr_frames(stream, size: tuple[int, int]) -> list[np.ndarray]:
    """Whole bgr24 frames of ``size`` from a raw decoder pipe; a partial tail is dropped."""
    width, height = size
    frame_bytes = width * height * 3
    frames: list[np.ndarray] = []
    while True:
        chunks: list[bytes] = []
        remaining = frame_bytes
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining:
            return frames
        frames.append(np.frombuffer(b"".join(chunks), dtype=np.uint8).reshape((height, width, 3)))


def _check_timed_input(path: Path) -> None:
    check_evidence_cancellation()
    if untrusted_recording_path(path):
        raise FrameRunError(FAILURE_UNREADABLE_INPUT, f"{path.name} has no reliable recording clock")


def list_segment_frames(ffprobe_path: str, source_path: Path) -> SegmentFrames:
    """The frames one recording file presents, from its packet index (a demux, not a decode)."""
    _check_timed_input(source_path)
    command = [
        ffprobe_path, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,flags:format=start_time", "-of", "json", str(source_path),
    ]
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=FRAME_LIST_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise FrameRunError(FAILURE_TIMEOUT, f"frame list of {source_path.name} timed out") from exc
    except OSError as exc:
        raise FrameRunError(FAILURE_SPAWN, f"frame list of {source_path.name} failed to start") from exc
    _check_timed_input(source_path)
    frames = parse_packet_listing((result.stdout or b"").decode("utf-8", errors="replace"))
    if result.returncode != 0 or not frames.times:
        error = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        raise FrameRunError(
            FAILURE_OTHER,
            f"frame list of {source_path.name} failed: {redact_secret_text(error[-300:]) or 'no video frames'}",
        )
    return frames


def decode_frame_run(
    ffmpeg_path: str,
    source_path: Path,
    frames: SegmentFrames,
    run_start: int,
    run_stop: int,
    width: int,
    *,
    size: tuple[int, int] | None,
    plans: tuple[DecodePlan, ...],
    consumer: str,
    hardware_timeout: float,
    cpu_timeout: float,
) -> FrameRun:
    """Decode frames ``[run_start, run_stop)`` of ``source_path`` once.

    ``plans`` are tried in order; a hardware plan is followed by the CPU.
    With ``size`` frames come back at that size as raw bgr24; without it the
    CPU scales them to at most ``width`` and they travel as BMP.
    """
    _check_timed_input(source_path)
    count = run_stop - run_start
    # Accurate seek: decoding starts at the keyframe before this time and
    # frames before it are dropped. FFmpeg seeks from the file's start time,
    # and -copyts -start_at_zero reports each frame's PTS from it too: the
    # same origin as the frame list.
    start = max(0.0, frames.times[run_start] - FRAME_TIME_TOLERANCE_SECONDS)
    position = recording_decode_seek(source_path, frames.times[run_start], start)
    seek = f"{position:.6f}"
    result = None
    hardware_failed = False
    for plan in plans:
        if plan.backend == "cpu":
            scale = f"scale={size[0]}:{size[1]}" if size else f"scale='min({width},iw)':-2"
            video_filter = f"{scale},showinfo"
        else:
            video_filter = f"{plan.download_filter},showinfo"
        if position < start:
            video_filter = f"trim=start={start:.6f},{video_filter}"
        command = build_decode_command(
            ffmpeg_path, source_path, plan=plan, loglevel="info", seek=seek, copyts=True,
            start_at_zero=True, first_video_stream=True, video_filter=video_filter,
            passthrough_timestamps=True, frames=count,
            # Raw frames of a known size skip a BMP encode and decode each.
            transport="raw" if size else "bmp",
        )
        on_gpu = plan.backend != "cpu"
        _check_timed_input(source_path)
        result = run_decoder(
            command, backend=plan.backend,
            # A run takes well under a second on the GPU; one that takes this
            # long is hung, and the CPU still has its own budget.
            timeout=hardware_timeout if on_gpu else cpu_timeout,
            stdout_reader=(lambda stream: raw_bgr_frames(stream, size)) if size else read_bmp_frames,
        )
        warn_decoder_errors(consumer, source_path, plan.backend, result.stderr)
        _check_timed_input(source_path)
        if result.ok and result.output and (not on_gpu or len(result.output) >= count):
            break
        if on_gpu:
            if result.ok or result.failure in STREAM_FAILURES:
                # Frames missing, or a problem with this file: the CPU tries
                # it, and the GPU stays in use for other files.
                warn_decoder_failure(consumer, source_path, result)
                continue
            hardware_failed = True
            LOGGER.warning(
                "%s frame run: hardware decode failed for %s, using the CPU: %s",
                consumer, source_path.name, redact_secret_text(result.describe()),
            )
            continue
        warn_decoder_failure(consumer, source_path, result)
    if result is None or not result.ok or not result.output:
        raise FrameRunError(
            result.failure if result is not None else FAILURE_OTHER,
            f"frame run of {source_path.name} failed",
            hardware_failed=hardware_failed,
        )
    decoded = list(zip(showinfo_times(result.stderr), result.output))
    return FrameRun(decoded, hardware_failed)


_SHOWINFO_FRAME = re.compile(rb"Parsed_showinfo[^\r\n]*\bn:\s*(\d+)[^\r\n]*\bpts_time:\s*([-+0-9.eE]+)")


def resumable_frames(
    open_at: Callable[[int], Generator[tuple[float | None, np.ndarray]]],
) -> Iterator[tuple[float | None, np.ndarray]]:
    """Release a stalled consumer's decoder, resuming at the last picture.

    The cursor counts presented pictures from the original window, including
    equal or missing times. Replay one anchor to verify alignment. No image or
    iterator survives the synchronous call.
    """
    budget = admission_budget()
    if budget is None:
        yield from open_at(0)
        return
    count = 0
    anchor = None
    while True:
        frames = open_at(max(0, count - 1))
        released = False

        def release() -> None:
            nonlocal released
            released = True
            frames.close()

        previous = budget.on_blocked
        budget.on_blocked = release
        try:
            if anchor is not None:
                try:
                    replay = next(frames, None)
                except (FrameRunError, OSError) as error:
                    # A lost resume point makes even the prefix unsuitable
                    # for publication as a completed window.
                    raise FrameSequenceChanged("the decoder could not replay its resume position") from error
                if replay is None or replay[0] != anchor[0] or not np.array_equal(replay[1], anchor[1]):
                    raise FrameSequenceChanged("the decoder did not reproduce its resume position")
                anchor = replay = None
            for item in frames:
                count += 1
                yield item
                if released:
                    anchor = item
                    break
            if not released:
                return
        finally:
            budget.on_blocked = previous
            if not released:
                frames.close()


def stream_frames(
    ffmpeg_path: str,
    source_path: Path,
    start_seconds: float,
    end_seconds: float,
    *,
    size: tuple[int, int],
    hardware_acceleration: str | None = None,
    consumer: str,
    on_hardware_failure: Callable[[], None] | None = None,
) -> Iterator[tuple[float | None, np.ndarray]]:
    """Every presented frame in ``[start, end)`` of one file at ``size``, streamed.

    One decoder runs from the keyframe before ``start`` through ``end``, so
    each GOP is decoded once and only a bounded queue of frames is held (up
    to ``STREAM_PENDING_BYTES`` while their times arrive); frame runs suit a
    stepping player, this suits a consumer that wants every frame of a
    window. Times are seconds from the file's start time (accurate seek with
    -copyts -start_at_zero). A frame whose showinfo line was lost or torn
    comes with ``None``, never a neighbour's time. Explicit ``qsv`` or
    ``vaapi`` decodes on the GPU; a GPU attempt that fails or yields nothing
    before its first frame is retried on the CPU (``on_hardware_failure`` is
    told when the failure was not the file's).
    """
    generation = file_generation(source_path)

    def check_source() -> None:
        check_evidence_cancellation()
        if untrusted_recording_path(source_path) or file_generation(source_path) != generation:
            raise FrameSequenceChanged(f"{source_path.name} changed during decode")

    def open_at(skip: int) -> Generator[tuple[float | None, np.ndarray]]:
        check_source()
        with closing(_stream_with_plan(
            ffmpeg_path, source_path, start_seconds, end_seconds, size, plan, consumer, last_pts,
        )) as frames:
            if last_pts is None:
                # No time to trim to. Replay from the original window.
                yield from islice(frames, skip, None)
                return
            ordinal = occurrences[last_pts] - 1
            for item in frames:
                if item[0] != last_pts:
                    continue
                if ordinal:
                    ordinal -= 1
                    continue
                yield item
                yield from frames
                return

    plans = recorded_decode_plans(hardware_acceleration)
    for attempt, plan in enumerate(plans):
        yielded = False
        last_pts = None
        occurrences: dict[float, int] = {}
        try:
            for item in resumable_frames(open_at):
                if not yielded:
                    check_source()
                yielded = True
                last_pts = item[0]
                if last_pts is not None:
                    occurrences[last_pts] = occurrences.get(last_pts, 0) + 1
                yield item
            check_source()
            if not yielded and plan.backend != "cpu" and attempt < len(plans) - 1:
                # A clean GPU exit with no frames: the CPU tries the window,
                # and the GPU stays in use for other files.
                continue
            return
        except FrameRunError as error:
            if yielded or attempt == len(plans) - 1:
                raise
            if error.failure not in STREAM_FAILURES and on_hardware_failure is not None:
                on_hardware_failure()


def _stream_with_plan(
    ffmpeg_path: str, source_path: Path, start_seconds: float, end_seconds: float,
    size: tuple[int, int], plan: DecodePlan, consumer: str, resume_pts: float | None = None,
) -> Generator[tuple[float | None, np.ndarray]]:
    width, height = size
    times: dict[int, float] = {}
    arrived = threading.Condition()
    # showinfo numbers frames from 0 again when FFmpeg rebuilds the filter
    # graph (a resolution or format change mid-file): frames before the
    # rebuild are counted into ``numbering`` so each output frame keeps its
    # own time.
    numbering = {"base": 0, "last": -1}

    def on_line(line: bytes) -> bool:
        match = _SHOWINFO_FRAME.search(line)
        if match is None:
            return b"Parsed_showinfo" in line
        number = int(match.group(1))
        with arrived:
            if number <= numbering["last"]:
                numbering["base"] += numbering["last"] + 1
            numbering["last"] = number
            times[numbering["base"] + number] = float(match.group(2))
            arrived.notify_all()
        return True

    def on_end() -> None:
        with arrived:
            times[-1] = 0.0
            arrived.notify_all()

    # Hardware frames are brought to system memory before showinfo. The
    # scale keeps every raw frame exactly ``size`` even when the decoded size
    # differs from the probed one, so the pipe never falls out of frame.
    download = f"{plan.download_filter}," if plan.download_filter else ""
    # Preserve the original seek for identical decoder history. Trim the
    # prefix by time, not filter frame count (which resets on format changes).
    # Include the anchor's full PTS group despite showinfo rounding.
    trim_start = start_seconds if resume_pts is None else max(start_seconds, resume_pts - FRAME_TIME_TOLERANCE_SECONDS)
    position = recording_decode_seek(source_path, start_seconds, start_seconds - FRAME_TIME_TOLERANCE_SECONDS)
    command = build_decode_command(
        ffmpeg_path, source_path, plan=plan, loglevel="info",
        seek=f"{position:.6f}", copyts=True, start_at_zero=True,
        first_video_stream=True,
        video_filter=(
            f"trim=start={trim_start:.6f}:end={end_seconds:.6f},{download}scale={width}:{height},showinfo"
        ),
        passthrough_timestamps=True, transport="raw",
    )
    frame_bytes = width * height * 3
    try:
        decoder = StreamingDecode(
            command, backend=plan.backend, buffer_bytes=frame_bytes * 2,
            first_output_timeout=None if plan.backend == "cpu" else STREAM_HARDWARE_FIRST_OUTPUT_SECONDS,
            on_stderr_line=on_line, on_stderr_end=on_end,
        )
    except OSError as exc:
        raise FrameRunError(FAILURE_SPAWN, f"decoder for {source_path.name} failed to start") from exc
    # A frame's time arrives on stderr, read by another thread. Waiting for it
    # frame by frame costs a thread handoff each (milliseconds); instead frames
    # wait in a short queue until their time is in, bounded by bytes.
    pending: deque[tuple[int, np.ndarray]] = deque()
    pending_limit = max(1, STREAM_PENDING_BYTES // frame_bytes)

    def ready(index: int) -> bool:
        return index in times or -1 in times

    def release(force: bool) -> Iterator[tuple[float | None, np.ndarray]]:
        deadline = None
        while pending:
            index, frame = pending[0]
            while True:
                with arrived:
                    if ready(index):
                        pts = times.pop(index, None)
                        break
                    if not force and len(pending) < pending_limit:
                        return
                    if deadline is None:
                        deadline = time.monotonic() + 5.0
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        pts = None
                        break
                    arrived.wait_for(lambda: ready(index), timeout=evidence_wait_timeout(remaining))
                check_evidence_cancellation()
            pending.popleft()
            yield pts, frame

    try:
        index = 0
        while True:
            payload = decoder.read_exact(frame_bytes)
            if decoder.stalled or not payload:
                break
            if len(payload) != frame_bytes:
                raise FrameRunError(FAILURE_OTHER, f"decoder returned a partial frame of {source_path.name}")
            pending.append((index, np.frombuffer(payload, dtype=np.uint8).reshape((height, width, 3))))
            index += 1
            yield from release(force=False)
        yield from release(force=True)
        result = decoder.finish()
        warn_decoder_errors(consumer, source_path, plan.backend, result.stderr)
        if not result.ok:
            warn_decoder_failure(consumer, source_path, result)
            raise FrameRunError(result.failure or FAILURE_OTHER, f"decoding {source_path.name} failed")
    finally:
        decoder.close()
