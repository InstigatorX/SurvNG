from __future__ import annotations

import logging
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ..config import CameraConfig, RecordingRetentionConfig
from ..ffmpeg_input import ffmpeg_input_args, ffmpeg_timestamp_repair_args
from ..ffmpeg_process import named_ffmpeg_executable
from ..go2rtc import Go2RtcAdapter, Go2RtcError
from ..media_storage import MediaStorageRegistry
from ..packet_report import (
    COPY_TIME_BASE_ARGS,
    PacketReport,
    packet_report_args,
    packet_reports_supported,
    recorder_report_pattern,
)
from ..recording_ownership import recording_locks
from ..security import redact_secret_text
from ..recording_retention import RecordingRetentionService
from .index import PlaybackLeases, RecordingIndexMixin
from .segments import OUTPUT, STAGE, SegmentPublisher


ProcessItem = tuple[subprocess.Popen, threading.Event, threading.Thread]
RecorderKey = tuple[str, str]
LOGGER = logging.getLogger("survng.app.recorder")

DTS_WARNING_WINDOW_SECONDS = 5.0
DTS_WARNING_RESTART_COUNT = 12
# Output stream #1 is the audio: the recorder maps video first (-map 0:v:0).
# What FFmpeg calls the outputs after the recording, the packet reports.
_REPORT_MESSAGE = re.compile(r"\[(?:[vas]ost#[1-9]:|out#[1-9]/|fifo @|framecrc @)")
_UNSUPPORTED_AUDIO_COPY = re.compile(
    r"Could not find tag for codec (\S+) in stream #1\b.*not currently supported in container"
)
TIMESTAMP_ROLLOVER_LIMIT = 3
TIMESTAMP_ROLLOVER_LIMIT_WINDOW_SECONDS = 300.0


@dataclass(frozen=True)
class AudioStreamInfo:
    known: bool
    codec: str = ""
    sample_rate: int = 0


class Recorder(RecordingIndexMixin):
    def __init__(
        self,
        ffmpeg_path: str,
        storage_dir: Path,
        segment_seconds: float = 10.0,
        hardware_acceleration: str = "auto",
        index_dir: Path | None = None,
        go2rtc: Go2RtcAdapter | None = None,
        retention_config: RecordingRetentionConfig | None = None,
        protected_recording_paths: Callable[[], set[str]] | None = None,
        snapshot_retention_plan: Callable[[float], Mapping[str, Any]] | None = None,
        apply_snapshot_retention: Callable[[float, int], Mapping[str, Any]] | None = None,
        migrate_snapshot_sizes: Callable[..., int] | None = None,
        media_storage: MediaStorageRegistry | None = None,
        protected_recording_subset: Callable[[set[str]], set[str] | None] | None = None,
        initial_plan_ready: Callable[[], bool] | None = None,
        prepare_motion_history: Callable[[Callable[[], bool]], int] | None = None,
    ) -> None:
        if protected_recording_subset is not None and protected_recording_paths is None:
            raise ValueError("subset lookup requires a full protection provider")
        self.ffmpeg_path = ffmpeg_path
        self.hardware_acceleration = hardware_acceleration
        self.go2rtc = go2rtc or Go2RtcAdapter(timeout=1.5, cache_seconds=120.0)
        self.segment_seconds = max(2.0, min(300.0, float(segment_seconds or 10.0)))
        self.storage_dir = storage_dir
        self.media_storage = media_storage
        self.recording_roots = (
            media_storage.roots_for("recordings")
            if media_storage is not None
            else [storage_dir / "recordings"]
        )
        if not self.recording_roots:
            raise ValueError("at least one media location must support recordings")
        self.recordings_dir = self.recording_roots[0]
        # Media may be full or disconnected at startup. Create its directories
        # only when starting a recording, inside the existing retry boundary.
        resolved_index_dir = index_dir or storage_dir
        resolved_index_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = resolved_index_dir / "recordings.sqlite3"
        self.processes: dict[RecorderKey, ProcessItem] = {}
        self._starting: set[RecorderKey] = set()
        self._recovery_pending: dict[RecorderKey, None] = {}
        self._recovery_root_after: dict[Path, float] = {}
        self._recovery_warning_after: dict[RecorderKey, float] = {}
        self._retry_after: dict[RecorderKey, float] = {}
        self._audio_stream_cache: dict[tuple[str, str, str], AudioStreamInfo] = {}
        self._audio_probe_unavailable_hosts: set[str] = set()
        self._disabled_cameras: set[str] = set()
        self.owner_token = f"survng-{os.getpid()}"
        self._lock = threading.Lock()
        self._watchdog_stop = threading.Event()
        self._watchdog_wake = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._timestamp_rollover_pending: dict[RecorderKey, tuple[int, str]] = {}
        self._timestamp_rollover_history: dict[RecorderKey, deque[float]] = {}
        self._clock_health: dict[RecorderKey, dict[str, str]] = {}
        self._timestamp_health: dict[RecorderKey, dict[str, object]] = {}
        self._delivery_delays: dict[RecorderKey, dict[str, float]] = {}
        # Keep generations distinct across a rapid disable/re-enable cycle.
        self._final_index_pending: dict[threading.Thread, tuple[RecorderKey, float, ProcessItem]] = {}
        self._index_stop = threading.Event()
        self._index_wake = threading.Event()
        self._index_thread: threading.Thread | None = None
        self._index_maintenance_thread: threading.Thread | None = None
        self._edge_refresh_lock = threading.Lock()
        self._edge_refresh_requests: dict[RecorderKey, float] = {}
        # Cameras whose running recorder writes fragmented segments, and the
        # segment each is writing (path, filename start epoch), found by one
        # directory listing per segment and only when a reader asks.
        self._fragmented_keys: set[RecorderKey] = set()
        # A listing that found nothing is remembered too (path None), so a
        # stalled recorder or slow storage is not listed on every lookup.
        self._open_segments: dict[RecorderKey, tuple[Path | None, float, float]] = {}
        # When each running recorder process started, and a counter that
        # changes on every start, so a listing begun before a restart cannot
        # put the previous process's last file back.
        self._recorder_started_at: dict[RecorderKey, float] = {}
        self._recorder_generation: dict[RecorderKey, int] = {}
        # The segment a recorder closed when it moved to the current one
        # (path, filename start epoch, forget-after epoch, a newer file
        # exists): readable, but not in the index for a few more seconds.
        self._previous_segments: dict[RecorderKey, tuple[Path, float, float, bool]] = {}
        # How far the open file's fragment headers have been read.
        self._open_segment_scans: dict[RecorderKey, tuple[Path, Any]] = {}
        self._closed_segment_lengths: dict[RecorderKey, tuple[Path, float]] = {}
        # Each request gets a ticket; a discovery completes every ticket issued
        # before it started. A reader that missed a just-closed segment waits
        # for its own ticket, not for whichever discovery happens to finish.
        self._edge_refresh_tickets: dict[RecorderKey, int] = {}
        self._edge_refresh_taken: dict[RecorderKey, int] = {}
        self._edge_refresh_done = threading.Condition()
        self._edge_refresh_completed: dict[RecorderKey, int] = {}
        self._index_error_log_at: dict[str, float] = {}
        self._prune_cursor = 0
        self._fingerprint_pending: deque[str] = deque()
        self._fingerprint_pending_set: set[str] = set()
        self._fingerprint_lock = threading.Lock()
        self._validation_pending: deque[str] = deque()
        self._validation_pending_set: set[str] = set()
        self._validation_lock = threading.Lock()
        self._external_protected_recording_paths = protected_recording_paths if protected_recording_paths is not None else set
        self._external_protected_recording_subset = protected_recording_subset
        self._migrate_snapshot_sizes = migrate_snapshot_sizes
        self._prepare_motion_history = prepare_motion_history
        self._recording_locks = recording_locks(storage_dir, self.index_path.parent, media_storage)
        self._playback = PlaybackLeases()
        self._playback_leases = self._playback.manifests
        self._init_recording_index()
        self.retention = RecordingRetentionService(
            self.storage_dir,
            self.recordings_dir,
            self._index_connection,
            retention_config or RecordingRetentionConfig(),
            self._protected_recording_paths,
            snapshot_plan_provider=snapshot_retention_plan,
            snapshot_cleanup_provider=apply_snapshot_retention,
            media_storage=self.media_storage,
            initial_plan_ready=initial_plan_ready,
            recording_locks=self._recording_locks,
            delete_recording_provider=self._delete_fenced_recording,
            unsettled_timings_provider=self._unsettled_recording_timings,
            volume_verdict=self._file_verdict,
            protected_subset_provider=(
                self._protected_recording_subset if protected_recording_subset is not None else None
            ),
        )

    def _defer_segment_recovery(self, key: RecorderKey) -> None:
        with self._lock:
            self._recovery_pending[key] = None

    def _recover_recording_segments(self, camera_id: str, source: str, *, drain: bool = True) -> None:
        key = (camera_id, source)
        with self._lock:
            item = self.processes.get(key)
            active = getattr(item[2], "stage", None) if item else None
            self._recovery_pending.pop(key, None)
        for directory in self._recording_search_dirs(camera_id, source):
            root = directory.parent.parent
            now = time.monotonic()
            with self._lock:
                after = self._recovery_root_after.get(root, 0.0)
            if now < after:
                self._defer_segment_recovery(key)
                continue
            try:
                # An absent mount can expose an empty local directory. Its
                # empty glob must not retire the disabled camera's retry.
                if not root.is_dir() or self._file_verdict(root) in {"unavailable", "unknown"}:
                    with self._lock:
                        self._recovery_root_after[root] = now + 60.0
                    self._defer_segment_recovery(key)
                    continue
                retry = SegmentPublisher.recover(
                    directory.absolute(),
                    verified=lambda owner: self._file_verdict(owner) == "present",
                    queue=lambda paths: self._queue_closed_recordings(camera_id, source, paths),
                    active=active,
                    drain=drain,
                    restore_clock=self._restore_clock_fault,
                    segment_seconds=self.segment_seconds,
                    correct=lambda *args: self._store_segment_timing(camera_id, source, *args),
                )
                if retry:
                    self._defer_segment_recovery(key)
            except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
                self._defer_segment_recovery(key)
                with self._lock:
                    if now < self._recovery_warning_after.get(key, 0.0):
                        continue
                    self._recovery_warning_after[key] = now + 60.0
                LOGGER.warning("Cannot recover %s/%s recordings (%s)", camera_id, source, type(error).__name__)

    def start(self, camera: CameraConfig, source: str = "main") -> None:
        source = camera.normalized_source(source, default="main")
        key = (camera.id, source)
        with self._lock:
            if camera.id in self._disabled_cameras:
                return
            if time.monotonic() < self._retry_after.get(key, 0):
                return
            existing = self.processes.get(key)
            if existing is not None and existing[0].poll() is None:
                return
            if key in self._starting:
                return
            if existing is not None:
                self.processes.pop(key, None)
                self._end_delivery_delay_locked(key, "the recorder exited")
            self._starting.add(key)

        if existing is not None:
            self._stop_item(existing)
            self._queue_final_index(key, existing)
        stop_event = threading.Event()
        keeper: threading.Thread | None = None
        process: subprocess.Popen | None = None
        publisher: SegmentPublisher | None = None
        report: PacketReport | None = None
        try:
            camera_dir = self._camera_dir(camera.id, source).absolute()
            camera_dir.mkdir(parents=True, exist_ok=True)
            if self.media_storage is None:
                self._volume_gate().store.note_mounted(self.recordings_dir)
            self._ensure_recording_dirs(camera_dir)
            self._recover_recording_segments(camera.id, source, drain=False)
            audio_args = self._audio_output_args(camera, source)
            publisher = SegmentPublisher.start(camera_dir)
            publisher.clock_fault = self._remember_clock_fault
            publisher.persist_clock = self._persist_clock_fault
            publisher.correct = lambda *args: self._store_segment_timing(camera.id, source, *args)
            output = str(publisher.directory).replace("%", "%%") + "/" + OUTPUT
            if packet_reports_supported(self.ffmpeg_path):
                report = PacketReport(f"{camera.id}-{source}", audio=bool(audio_args), recording_since=time.monotonic())
                publisher.report = report
            command = [
                self.ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "warning",
                *COPY_TIME_BASE_ARGS,
                *ffmpeg_input_args(camera, source),
                "-map",
                "0:v:0",
                *audio_args,
                "-metadata",
                f"survng_owner={self.owner_token}",
                "-metadata",
                f"survng_camera={camera.id}",
                "-metadata",
                f"survng_source={source}",
                "-c:v",
                "copy",
                *ffmpeg_timestamp_repair_args(camera),
                "-f",
                "segment",
                "-segment_time",
                f"{self.segment_seconds:g}",
                "-segment_list_type",
                "csv",
                "-segment_list",
                str(publisher.journal),
                "-reset_timestamps",
                "1",
                "-segment_format",
                "mp4",
                *self._segment_layout_args(camera),
                output,
                *(self._report_args(*report.write_fds) if report is not None else ()),
            ]
            executable = named_ffmpeg_executable(
                self.ffmpeg_path,
                "survng-recorder",
            )
            # Taken before the process exists: its first file cannot be named
            # earlier than this.
            spawned_at = time.time()
            process = subprocess.Popen(
                [executable, *command[1:]],
                stderr=subprocess.PIPE,
                pass_fds=(publisher.fd, *(report.write_fds if report is not None else ())),
                start_new_session=True,
            )
            pid = process.pid
            publisher.delayed = lambda seconds: self._note_delivery_delay(key, pid, seconds)
            if report is not None:
                def rollback(offset: float) -> None:
                    publisher.invalidate_clock(offset)
                    self._request_timestamp_rollover(key, process.pid, "compressed_dts")

                report.on_rollback = rollback
                report.start()
            keeper = threading.Thread(
                target=publisher.run,
                args=(process, stop_event, self.segment_seconds,
                      lambda paths: self._queue_closed_recordings(camera.id, source, paths),
                      lambda: self._defer_segment_recovery(key)),
                name=f"recorder-publish-{camera.id}-{source}", daemon=True,
            )
            keeper.stage = publisher.directory
            keeper.published_paths = publisher.published_paths
            keeper.closed_starts = publisher.closed_starts
            keeper.drain_timings = publisher.drain_timings
            keeper.settled_sequence_limit = publisher.settled_sequence_limit
            keeper.publication_wake = publisher.wake
            publisher.stderr_reader = threading.Thread(
                target=self._monitor_ffmpeg_stderr,
                args=(key, process, self._audio_cache_key(camera, source), publisher),
                name=f"recorder-stderr-{camera.id}-{source}",
                daemon=True,
            )
            publisher.stderr_reader.start()
            keeper.start()
            with self._lock:
                keep_process = key in self._starting and camera.id not in self._disabled_cameras
                if keep_process:
                    self.processes[key] = (process, stop_event, keeper)
                    self._clock_health[key] = publisher.clock_health
                    self._retry_after.pop(key, None)
                    # A restarted recorder begins a new file mid-segment.
                    self._open_segments.pop(key, None)
                    self._previous_segments.pop(key, None)
                    self._closed_segment_lengths.pop(key, None)
                    self._first_cut_results.pop(key, None)
                    self._later_cut_results.pop(key, None)
                    self._open_segment_scans.pop(key, None)
                    self._recorder_started_at[key] = spawned_at
                    self._recorder_generation[key] = self._recorder_generation.get(key, 0) + 1
                    if camera.recording_fragmented:
                        self._fragmented_keys.add(key)
                    else:
                        self._fragmented_keys.discard(key)
            if not keep_process:
                stop_event.set()
                publisher.wake.set()
                if process.poll() is None:
                    self._kill_pid(process.pid)
                keeper.join(timeout=1)
                return
        except Exception as error:
            stop_event.set()
            if publisher is not None:
                publisher.wake.set()
            if process is not None and process.poll() is None:
                self._kill_pid(process.pid)
            if report is not None:
                report.abandon()
            if keeper is not None and keeper.ident is not None:
                keeper.join(timeout=1)
            elif publisher is not None:
                publisher.close()
            with self._lock:
                self._retry_after[key] = time.monotonic() + 60
            LOGGER.error("Recorder start failed for %s/%s: %s", camera.id, source, error)
            return
        finally:
            with self._lock:
                self._starting.discard(key)
                pending = self._timestamp_rollover_pending.get(key)
                current = self.processes.get(key)
                if pending and (current is None or pending[0] != current[0].pid):
                    self._timestamp_rollover_pending.pop(key, None)
        self.cleanup_duplicate_recorders({key})

    @staticmethod
    def _audio_cache_key(camera: CameraConfig, source: str) -> tuple[str, str, str]:
        return (camera.id, source, camera.source_url(source))

    def audio_stream_info(self, camera: CameraConfig, source: str) -> AudioStreamInfo:
        """Cached go2rtc audio metadata; ``known=False`` when it cannot be read."""
        cache_key = self._audio_cache_key(camera, source)
        with self._lock:
            info = self._audio_stream_cache.get(cache_key)
        if info is None:
            info = self._probe_audio_stream(camera, source)
            if info.known:
                with self._lock:
                    self._audio_stream_cache[cache_key] = info
        return info

    def _audio_output_args(self, camera: CameraConfig, source: str) -> list[str]:
        info = self.audio_stream_info(camera, source)
        if info.known and not info.codec:
            return []
        if (info.known and info.codec == "aac") or not info.known:
            return ["-map", "0:a:0?", "-c:a", "copy"]
        bitrate_kbps = 64
        if info.sample_rate > 0:
            bitrate_kbps = max(24, min(64, info.sample_rate * 6 // 1000))
        return ["-map", "0:a:0?", "-c:a", "aac", "-b:a", f"{bitrate_kbps}k"]

    def _probe_audio_stream(self, camera: CameraConfig, source: str) -> AudioStreamInfo:
        probe_host = ""
        try:
            stream_ref = self.go2rtc.stream(camera, source)
            probe_host = stream_ref.host
            with self._lock:
                if probe_host in self._audio_probe_unavailable_hosts:
                    return AudioStreamInfo(known=False)
            stream: dict = {}
            for attempt in range(2):
                try:
                    stream = self.go2rtc.audio_stream_info(camera, source)
                    if stream.get("available"):
                        break
                except Go2RtcError:
                    if attempt:
                        raise
                time.sleep(0.1)
            if not stream.get("available"):
                return AudioStreamInfo(known=False)
            return AudioStreamInfo(
                known=True,
                codec=str(stream.get("codec") or "").strip().lower(),
                sample_rate=int(stream.get("sample_rate") or 0),
            )
        except Go2RtcError as error:
            if probe_host:
                with self._lock:
                    self._audio_probe_unavailable_hosts.add(probe_host)
                LOGGER.warning(
                    "Recorder audio metadata unavailable from go2rtc host %s: %s",
                    probe_host,
                    error,
                )
            return AudioStreamInfo(known=False)
        except (ValueError, TypeError):
            return AudioStreamInfo(known=False)

    def _monitor_ffmpeg_stderr(
        self,
        key: RecorderKey,
        process: subprocess.Popen,
        audio_cache_key: tuple[str, str, str] | None = None,
        publisher: SegmentPublisher | None = None,
    ) -> None:
        if process.stderr is None:
            return
        dts_warnings: deque[float] = deque()
        video_warnings: deque[tuple[float, int]] = deque()
        rollover_requested = False
        last_invalid_dts_at: float | None = None
        for raw_line in process.stderr:
            line = (
                raw_line.decode("utf-8", errors="replace").strip()
                if isinstance(raw_line, bytes)
                else raw_line.strip()
            )
            if not line:
                continue
            if _REPORT_MESSAGE.match(line):
                # FFmpeg repeats a timestamp complaint for every output. Only
                # the recording's own may count toward a rollover.
                LOGGER.debug("Recorder packet report %s/%s: %s", key[0], key[1], redact_secret_text(line))
                continue
            warning_kind = self._timestamp_warning_kind(line)
            if warning_kind is not None:
                # FFmpeg 8 normally reports one DTS line and one paired PTS line.
                # Count the DTS as the packet signal and suppress its immediate
                # PTS twin. A PTS-only stream still remains eligible for recovery.
                now = time.monotonic()
                if (
                    warning_kind == "invalid_pts"
                    and last_invalid_dts_at is not None
                    and now - last_invalid_dts_at < 0.25
                ):
                    continue
                if warning_kind == "invalid_dts":
                    last_invalid_dts_at = now
                stream = re.search(r"\[([av])(?:i|o)st#", line)
                video = stream[1] == "v" if stream else not re.search(r"(?:stream|#)\s*0:1\b", line)
                if publisher is not None and video:
                    # This callback belongs to the actual writer. A delayed
                    # stderr drain must never revoke the replacement process.
                    video_warnings.append((now, max(0, publisher.sequence - 1)))
                    while video_warnings and now - video_warnings[0][0] > DTS_WARNING_WINDOW_SECONDS:
                        video_warnings.popleft()
                    if len(video_warnings) == DTS_WARNING_RESTART_COUNT:
                        publisher.invalidate_clock(None, first_warning_cut=video_warnings[0][1])
                        publisher = None
                if rollover_requested:
                    continue
                dts_warnings.append(now)
                while dts_warnings and now - dts_warnings[0] > DTS_WARNING_WINDOW_SECONDS:
                    dts_warnings.popleft()
                if len(dts_warnings) >= DTS_WARNING_RESTART_COUNT:
                    rollover_requested = self._request_timestamp_rollover(
                        key,
                        process.pid,
                        warning_kind,
                    )
                continue
            LOGGER.warning(
                "Recorder FFmpeg %s/%s: %s",
                key[0],
                key[1],
                redact_secret_text(line),
            )
            if audio_cache_key is not None:
                self._note_rejected_audio_copy(key, audio_cache_key, line)

    def _note_rejected_audio_copy(
        self,
        key: RecorderKey,
        audio_cache_key: tuple[str, str, str],
        line: str,
    ) -> None:
        """Learn that copied audio cannot go into MP4 and transcode from the next start.

        Unknown audio is copied, since most cameras send AAC. G.711
        (pcm_alaw/pcm_mulaw) cannot be muxed into MP4: FFmpeg fails the
        segment header and exits, and the watchdog restarts the recorder,
        which then finds the codec in the cache and transcodes to AAC.
        """
        match = _UNSUPPORTED_AUDIO_COPY.search(line)
        if match is None:
            return
        codec = match.group(1).strip().lower()
        with self._lock:
            cached = self._audio_stream_cache.get(audio_cache_key)
            if cached is not None and cached.known and cached.codec == codec:
                return
            self._audio_stream_cache[audio_cache_key] = AudioStreamInfo(
                known=True,
                codec=codec,
            )
        LOGGER.warning(
            "Recorder %s/%s: audio codec %s cannot be copied into MP4; "
            "transcoding it to AAC from the next recorder start",
            key[0],
            key[1],
            codec,
        )
        self._watchdog_wake.set()

    @staticmethod
    def _timestamp_warning_kind(line: str) -> str | None:
        if "Non-monotonic DTS" in line:
            return "non_monotonic_dts"
        if " invalid dropping" not in line:
            return None
        if "] DTS " in line:
            return "invalid_dts"
        if "] PTS " in line:
            return "invalid_pts"
        return None

    def _timestamp_health_entry(self, key: RecorderKey) -> dict[str, Any]:
        """This recorder's health, made on first use. Call with the lock held."""
        return self._timestamp_health.setdefault(
            key,
            {
                "discontinuities": 0,
                "epoch_rollovers": 0,
                "rollover_failures": 0,
                "rate_limited": 0,
                "last_discontinuity_at": None,
                "last_rollover_at": None,
                "last_reason": "",
                "delivery_delay_seconds": 0.0,
                "delivery_delayed_since": None,
                "delivery_delays": 0,
            },
        )

    def _note_delivery_delay(self, key: RecorderKey, pid: int, seconds: float) -> None:
        """Show how late one stream's video arrives, and log when that starts and ends."""
        with self._lock:
            item = self.processes.get(key)
            if item is None or item[0].pid != pid:
                return
            if not seconds:
                self._end_delivery_delay_locked(key, "deliveries caught up")
                return
            health = self._timestamp_health_entry(key)
            health["delivery_delay_seconds"] = round(seconds, 2)
            episode = self._delivery_delays.get(key)
            if episode is not None:
                episode["most"] = max(episode["most"], seconds)
                return
            self._delivery_delays[key] = {"since": time.monotonic(), "most": seconds}
            health["delivery_delays"] = int(health["delivery_delays"]) + 1
            health["delivery_delayed_since"] = datetime.now(timezone.utc).isoformat()
        LOGGER.warning("Recorder %s/%s video is arriving %.1f s late", key[0], key[1], seconds)

    def _end_delivery_delay_locked(self, key: RecorderKey, how: str) -> None:
        # Clear the episode while detaching its owner, before a replacement can start.
        episode = self._delivery_delays.pop(key, None)
        if episode is None:
            return
        health = self._timestamp_health[key]
        health["delivery_delay_seconds"] = 0.0
        health["delivery_delayed_since"] = None
        LOGGER.warning(
            "Recorder %s/%s delivery delay ended after %.0f s, at most %.1f s late (%s)",
            key[0], key[1], time.monotonic() - episode["since"], episode["most"], how,
        )

    def _rollover_limited_locked(self, key: RecorderKey) -> bool:
        history = self._timestamp_rollover_history.setdefault(key, deque())
        now = time.monotonic()
        while history and now - history[0] >= TIMESTAMP_ROLLOVER_LIMIT_WINDOW_SECONDS:
            history.popleft()
        return len(history) >= TIMESTAMP_ROLLOVER_LIMIT

    def _request_timestamp_rollover(
        self,
        key: RecorderKey,
        process_pid: int,
        reason: str,
    ) -> bool:
        now_iso = datetime.now(timezone.utc).isoformat()
        limited = False
        with self._lock:
            running = self.processes.get(key)
            if running is not None and running[0].pid != process_pid:
                return True
            existing = self._timestamp_rollover_pending.get(key)
            if existing is not None and existing[0] == process_pid:
                return True
            health = self._timestamp_health_entry(key)
            health["discontinuities"] = int(health["discontinuities"]) + 1
            health["last_discontinuity_at"] = now_iso
            health["last_reason"] = reason
            if self._rollover_limited_locked(key):
                health["rate_limited"] = int(health["rate_limited"]) + 1
                limited = True
            # Both packet readers report a rollback only once. Keep the
            # original request until the oldest restart leaves the window.
            if not limited or running is not None or key in self._starting:
                self._timestamp_rollover_pending[key] = (process_pid, reason)
        if limited:
            LOGGER.error(
                "Recorder %s/%s timestamp recovery rate-limited after %d rollovers in %.0f seconds",
                key[0],
                key[1],
                TIMESTAMP_ROLLOVER_LIMIT,
                TIMESTAMP_ROLLOVER_LIMIT_WINDOW_SECONDS,
            )
            return True
        LOGGER.warning(
            "Recorder %s/%s detected persistent timestamp discontinuity (%s); scheduling an epoch rollover",
            key[0],
            key[1],
            reason,
        )
        self._watchdog_wake.set()
        return True

    def timestamp_health(self) -> dict[RecorderKey, dict[str, object]]:
        with self._lock:
            pending = set(self._timestamp_rollover_pending)
            health = {
                key: {**values, "rollover_pending": key in pending}
                for key, values in self._timestamp_health.items()
            }
            for key, clock in self._clock_health.items():
                if clock:
                    health.setdefault(key, {}).update(clock)
            return health

    def _camera_dir(self, camera_id: str, source: str = "main") -> Path:
        source = "main" if source == "main" else "live"
        if self.media_storage is None:
            root = self.recordings_dir
        else:
            assignment = f"{camera_id}:{source}"
            root = self.media_storage.directory("recordings", assignment)
        return root / camera_id / source

    def _recording_search_dirs(self, camera_id: str, source: str) -> list[Path]:
        normalized = "main" if source == "main" else "live"
        directories: list[Path] = []
        for root in self.recording_roots:
            directories.append(root / camera_id / normalized)
        return directories

    def _ensure_recording_dirs(self, camera_dir: Path) -> None:
        now = datetime.now()
        for hours_ahead in range(3):
            target = now + timedelta(hours=hours_ahead)
            (camera_dir / target.strftime("%Y-%m-%d") / target.strftime("%H")).mkdir(parents=True, exist_ok=True)

    def stop(self, camera_id: str, source: str | None = None) -> None:
        sources = ("main", "live") if source is None else (source,)
        stopped_keys: set[RecorderKey] = set()
        for raw_source in sources:
            normalized = "main" if raw_source == "main" else "live"
            key = (camera_id, normalized)
            stopped_keys.add(key)
            with self._lock:
                item = self.processes.pop(key, None)
                self._end_delivery_delay_locked(key, "the recorder stopped")
                self._timestamp_rollover_pending.pop(key, None)
                self._starting.discard(key)
            if item is not None:
                self._stop_item(item)
                self._queue_final_index(key, item)
        for pids in self._owned_ffmpeg_recorders(stopped_keys).values():
            for pid in pids:
                self._kill_pid(pid)

    def set_camera_enabled(self, camera_id: str, enabled: bool) -> None:
        with self._lock:
            if enabled:
                self._disabled_cameras.discard(camera_id)
            else:
                self._disabled_cameras.add(camera_id)
        if not enabled:
            self.stop(camera_id)

    def camera_enabled(self, camera_id: str) -> bool:
        with self._lock:
            return camera_id not in self._disabled_cameras

    def _stop_item(self, item: ProcessItem) -> None:
        process, stop_event, keeper = item
        try:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        # Allow the directory keeper to finish publishing after FFmpeg closes.
        stop_event.set()
        wake = getattr(keeper, "publication_wake", None)
        if wake is not None:
            wake.set()
        keeper.join(timeout=3)

    def status(self, keys: set[RecorderKey] | None = None) -> dict[RecorderKey, bool]:
        stopped_items: list[tuple[RecorderKey, ProcessItem]] = []
        with self._lock:
            stopped = [
                key
                for key, (process, _stop_event, _keeper) in self.processes.items()
                if process.poll() is not None
            ]
            for key in stopped:
                item = self.processes.pop(key, None)
                self._end_delivery_delay_locked(key, "the recorder stopped")
                self._timestamp_rollover_pending.pop(key, None)
                if item is not None:
                    stopped_items.append((key, item))
            tracked = {key: True for key in self.processes}

        # Keeper joins may block. Never hold the recorder state lock while
        # cleaning up a process that has already exited.
        for key, item in stopped_items:
            self._stop_item(item)
            self._queue_final_index(key, item)

        if keys:
            for key, pids in self._owned_ffmpeg_recorders(keys).items():
                if pids:
                    tracked[key] = True
        return tracked

    def stop_all(self) -> None:
        self.retention.stop()
        self._index_stop.set()
        self._index_wake.set()
        for thread_name in ("_index_thread", "_index_maintenance_thread"):
            thread = getattr(self, thread_name)
            if thread is not None:
                thread.join(timeout=10)
                if thread.is_alive():
                    LOGGER.error("Recorder worker %s did not stop", thread.name)
                else:
                    setattr(self, thread_name, None)
        self._watchdog_stop.set()
        self._watchdog_wake.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=2)
            if self._watchdog_thread.is_alive():
                LOGGER.error("Recorder watchdog did not stop")
            else:
                self._watchdog_thread = None
        with self._lock:
            stopped_keys = set(self.processes)
            items = dict(self.processes)
            for key in stopped_keys:
                self._end_delivery_delay_locked(key, "the recorder stopped")
            self.processes.clear()
            self._starting.clear()
        shutdowns = [
            threading.Thread(
                target=self._stop_item,
                args=(item,),
                name=f"stop-recorder-{item[0].pid}",
                daemon=False,
            )
            for item in items.values()
        ]
        for thread in shutdowns:
            thread.start()
        for thread in shutdowns:
            thread.join()
        for pids in self._owned_ffmpeg_recorders(stopped_keys).values():
            for pid in pids:
                self._kill_pid(pid)

        for key, item in items.items():
            self._queue_final_index(key, item)
        # The shared index worker has already stopped. Drain pending camera
        # disables as well as the writers just stopped in parallel.
        self._drain_final_index()

    def start_watchdog(self, cameras: list[CameraConfig], interval: float = 15.0) -> None:
        self._watchdog_stop.clear()
        self._watchdog_wake.clear()
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        camera_map = {camera.id: camera for camera in cameras if camera.record or camera.record_sub}
        self._watchdog_thread = threading.Thread(target=self._watchdog, args=(camera_map, interval), daemon=True)
        self._watchdog_thread.start()

    def _wanted_keys(self, camera_map: dict[str, CameraConfig]) -> dict[RecorderKey, CameraConfig]:
        wanted: dict[RecorderKey, CameraConfig] = {}
        with self._lock:
            disabled_cameras = set(self._disabled_cameras)
        for camera_id, camera in camera_map.items():
            if camera_id in disabled_cameras:
                continue
            if camera.record:
                wanted[(camera_id, "main")] = camera
            if camera.record_sub and camera.live_stream_url:
                wanted[(camera_id, "live")] = camera
        return wanted

    def _watchdog(self, camera_map: dict[str, CameraConfig], interval: float) -> None:
        while not self._watchdog_stop.is_set():
            self._watchdog_wake.wait(interval)
            self._watchdog_wake.clear()
            if self._watchdog_stop.is_set():
                break
            try:
                self.reconcile(camera_map)
            except Exception:
                LOGGER.exception("Recorder watchdog reconciliation failed")

    def reconcile(self, camera_map: dict[str, CameraConfig]) -> None:
        with self._lock:
            pending = list(self._recovery_pending)
        wanted = self._wanted_keys(camera_map)
        self._apply_timestamp_rollovers(wanted)
        with self._lock:
            active_items = dict(self.processes)
        for key, item in active_items.items():
            process = item[0]
            if key not in wanted:
                self.stop(key[0], key[1])
            elif process.poll() is not None:
                self.stop(key[0], key[1])
                self.start(wanted[key], key[1])
        with self._lock:
            active_keys = set(self.processes)
        for key, camera in wanted.items():
            if key not in active_keys:
                self.start(camera, key[1])
        self.cleanup_duplicate_recorders(set(wanted))
        for key in pending:
            self._recover_recording_segments(*key, drain=False)

    def _apply_timestamp_rollovers(self, wanted: dict[RecorderKey, CameraConfig]) -> None:
        with self._lock:
            pending = list(self._timestamp_rollover_pending.items())
        for key, (expected_pid, reason) in pending:
            camera = wanted.get(key)
            with self._lock:
                if self._timestamp_rollover_pending.get(key) != (expected_pid, reason):
                    continue
                item = self.processes.get(key)
                current_pid = item[0].pid if item is not None else None
                # Readers can report buffered warnings before start() has
                # registered the writer. Its finally block clears failures.
                if camera is not None and item is None and key in self._starting:
                    continue
                if camera is None or current_pid != expected_pid:
                    self._timestamp_rollover_pending.pop(key, None)
                    continue
                if self._rollover_limited_locked(key):
                    continue
                self._timestamp_rollover_pending.pop(key, None)
            LOGGER.info(
                "Recorder %s/%s beginning controlled timestamp epoch rollover (%s)",
                key[0],
                key[1],
                reason,
            )
            self.stop(key[0], key[1])
            self.start(camera, key[1])
            now_monotonic = time.monotonic()
            now_iso = datetime.now(timezone.utc).isoformat()
            with self._lock:
                history = self._timestamp_rollover_history.setdefault(key, deque())
                history.append(now_monotonic)
                health = self._timestamp_health[key]
                replacement = self.processes.get(key)
                recovered = replacement is not None and replacement[0].poll() is None
                if recovered:
                    health["epoch_rollovers"] = int(health["epoch_rollovers"]) + 1
                    health["last_rollover_at"] = now_iso
                else:
                    health["rollover_failures"] = int(health["rollover_failures"]) + 1
            if recovered:
                LOGGER.info(
                    "Recorder %s/%s completed timestamp epoch rollover",
                    key[0],
                    key[1],
                )
            else:
                LOGGER.error(
                    "Recorder %s/%s could not start its replacement after timestamp epoch rollover",
                    key[0],
                    key[1],
                )

    def cleanup_duplicate_recorders(self, keys: set[RecorderKey]) -> None:
        owned = self._owned_ffmpeg_recorders(keys)
        with self._lock:
            tracked_pids = {item[0].pid for item in self.processes.values()}
        extras: set[int] = set()
        for key, pids in owned.items():
            key_extras = [pid for pid in pids if pid not in tracked_pids]
            if len([pid for pid in pids if pid in tracked_pids]) > 1:
                key_extras.extend(
                    sorted(pid for pid in pids if pid in tracked_pids)[1:]
                )
            extras.update(key_extras)
        self._kill_pids(extras)

    def cleanup_stale_recorders(self, keys: set[RecorderKey]) -> None:
        stale_pids = {
            pid
            for pids in self._owned_ffmpeg_recorders(keys).values()
            for pid in pids
        }
        self._kill_pids(stale_pids)

    def _kill_pids(self, pids: set[int]) -> None:
        """Terminate independent recorder processes within one shared wait window."""
        failures: list[tuple[int, Exception]] = []
        failures_lock = threading.Lock()

        def kill(pid: int) -> None:
            try:
                self._kill_pid(pid)
            except Exception as exc:
                with failures_lock:
                    failures.append((pid, exc))

        threads = [
            threading.Thread(
                target=kill,
                args=(pid,),
                name=f"cleanup-recorder-{pid}",
                daemon=False,
            )
            for pid in sorted(pids)
            if pid != os.getpid()
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if failures:
            failed_pids = ", ".join(str(pid) for pid, _exc in failures)
            raise RuntimeError(
                f"failed to terminate recorder processes: {failed_pids}"
            ) from failures[0][1]

    def _owned_ffmpeg_recorders(self, keys: set[RecorderKey]) -> dict[RecorderKey, list[int]]:
        result: dict[RecorderKey, list[int]] = {key: [] for key in keys}
        # A camera ID is not an installation boundary. Match the terminal output
        # under an exact configured root and current stream layout. Only our own
        # packet report may follow it.
        reports = recorder_report_pattern()
        outputs = {
            key: [
                re.compile(
                    r"(?:^| )(?:" + re.escape(str(directory.absolute()))
                    + r"/%Y-%m-%d/%H/[^/\s]+\.mp4|"
                    + re.escape(str(directory.absolute()).replace("%", "%%"))
                    + rf"/{STAGE}/{re.escape(OUTPUT)}(?: (?:{reports}))?)$"
                )
                for directory in self._recording_search_dirs(*key)
            ]
            for key in keys
        }
        try:
            # The output path is near the end of a long line. Never let ps cut
            # it to a terminal width inherited from the environment.
            output = subprocess.check_output(["ps", "-ww", "-eo", "pid=,command="], text=True)
        except (OSError, subprocess.SubprocessError):
            return result
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            pid_text, _, command = stripped.partition(" ")
            try:
                pid = int(pid_text)
            except ValueError:
                continue
            executable = command.split(" ", 1)[0]
            if not ("ffmpeg" in executable or Path(executable).name == "survng-recorder"):
                continue
            for key, patterns in outputs.items():
                if any(pattern.search(command) for pattern in patterns):
                    result[key].append(pid)
                    break
        return result

    def _kill_pid(self, pid: int) -> None:
        if pid == os.getpid():
            return
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                return
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            threading.Event().wait(0.1)
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @staticmethod
    def _report_args(video_fd: int | str, audio_fd: int | str | None = None) -> list[str]:
        """List the video packets, to know when the recording began and to stay on time.

        They must stay the command's last outputs. FFmpeg finalizes outputs in
        order, so the recording is complete before these can hold anything up.
        ``_owned_ffmpeg_recorders`` accepts exactly this after the output path.
        """
        args = packet_report_args(video_fd)
        if audio_fd is not None:
            args += packet_report_args(audio_fd, audio=True)
        return args

    @staticmethod
    def _segment_layout_args(camera: CameraConfig) -> list[str]:
        """Muxer options for the camera's segment layout; plain MP4 needs none.

        A fragment starts at each keyframe and offsets are relative to each
        fragment, so every completed fragment is readable while FFmpeg is still
        writing the segment. ``delay_moov`` writes the index with the first
        fragment rather than before it: only then does FFmpeg know each
        track's start offset, and without that (``empty_moov``) B-frame video
        and audio start late or early in every segment, which shows as a held
        frame at each join. ``flush_packets`` hands each finished fragment to
        the file at once: FFmpeg otherwise holds up to 256 KiB, which on a
        low-bitrate stream keeps the newest seconds unreadable for several
        seconds. The muxer still writes once per fragment, not per packet.
        """
        if not camera.recording_fragmented:
            return []
        return [
            "-segment_format_options",
            "movflags=+frag_keyframe+delay_moov+default_base_moof:flush_packets=1",
        ]

    def reconfigure_runtime(
        self,
        *,
        ffmpeg_path: str,
        hardware_acceleration: str,
        segment_seconds: float,
    ) -> None:
        """Update recorder process settings after active recorders are stopped."""
        with self._lock:
            if self.processes or self._starting:
                raise RuntimeError("active recorders must be stopped before reconfiguration")
            self.ffmpeg_path = ffmpeg_path
            self.hardware_acceleration = hardware_acceleration
            self.segment_seconds = max(2.0, min(300.0, float(segment_seconds or 10.0)))
            self._retry_after.clear()
            self._audio_stream_cache.clear()
            self._audio_probe_unavailable_hosts.clear()
