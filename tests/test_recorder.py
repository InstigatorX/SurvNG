from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from survng.app.config import CameraConfig, MediaStorageConfig, MediaStorageLocationConfig
from survng.app.ffmpeg_input import ffmpeg_input_args, ffmpeg_timestamp_repair_args
from survng.app.go2rtc import Go2RtcError
from survng.app.media_storage import MediaStorageRegistry
from survng.app.recorder import AudioStreamInfo, Recorder


class RecorderTest(unittest.TestCase):
    def setUp(self) -> None:
        # Asking FFmpeg for its muxers would go through the fake launchers
        # below. test_packet_report.py covers recorders that use the report.
        reports = patch("survng.app.recording_process.recorder.packet_reports_supported", return_value=False)
        reports.start()
        self.addCleanup(reports.stop)

    def test_cleanup_replay_rechecks_identities_and_allows_independent_ingest(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts/replay-recording-cleanup.py"
        result = runpy.run_path(str(script))["replay"](latency_ms=0)
        self.assertEqual((result["protected"], result["deleted"], result["ingested"]), (2, 32, 1))
        self.assertEqual(result["calls"]["identity_fetch"], result["deleted"])
        self.assertGreater(result["checkpointed_frames"], 0)

    @staticmethod
    def _age_file(path: Path, seconds: float = 30.0) -> None:
        old_epoch = time.time() - seconds
        os.utime(path, (old_epoch, old_epoch))

    @staticmethod
    def _row(path: Path, start_epoch: float = 1_784_000_000.0) -> dict:
        return {
            "path": str(path),
            "name": path.name,
            "size_bytes": path.stat().st_size,
            "modified_at": path.stat().st_mtime,
            "start_epoch": start_epoch,
            "duration_seconds": 10.0,
            "end_epoch": start_epoch + 10.0,
            "source": "main",
        }

    def test_multiple_recording_locations_are_indexed_and_searched_together(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            registry = MediaStorageRegistry(root / "metadata", MediaStorageConfig(locations=[
                MediaStorageLocationConfig(id="one", path=str(first), roles=["recordings"], reserve_percent=0),
                MediaStorageLocationConfig(id="two", path=str(second), roles=["recordings"], reserve_percent=0),
            ]))
            recorder = Recorder("ffmpeg", root / "metadata", media_storage=registry)
            paths = []
            for location, hour in ((first, "00"), (second, "01")):
                path = location / "recordings" / "gate" / "main" / "2026-08-13" / hour / f"20260813-{hour}0000+0000.mp4"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"recording")
                paths.append(path)

            recorder.refresh_recording_index({"gate": CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate")}, full=True)
            rows = recorder.recording_rows("gate", limit=10)

            self.assertEqual({row["path"] for row in rows}, {str(path) for path in paths})
            self.assertEqual({row["location_id"] for row in rows}, {"one", "two"})

    def test_full_refresh_retains_index_when_a_recording_root_cannot_be_enumerated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            registry = MediaStorageRegistry(root / "metadata", MediaStorageConfig(locations=[
                MediaStorageLocationConfig(id="one", path=str(first), roles=["recordings"], reserve_percent=0),
                MediaStorageLocationConfig(id="two", path=str(second), roles=["recordings"], reserve_percent=0),
            ]))
            recorder = Recorder("ffmpeg", root / "metadata", media_storage=registry)
            first_clip = first / "recordings" / "gate" / "main" / "2026-08-13" / "00" / "20260813-000000+0000.mp4"
            second_clip = second / "recordings" / "gate" / "main" / "2026-08-13" / "01" / "20260813-010000+0000.mp4"
            for clip in (first_clip, second_clip):
                clip.parent.mkdir(parents=True, exist_ok=True)
                clip.write_bytes(b"recording")
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate")
            recorder.refresh_recording_index({"gate": camera}, full=True)

            unavailable_dir = second / "recordings" / "gate" / "main"
            original_glob = Path.glob

            def glob_with_unavailable_root(path: Path, pattern: str):
                if path == unavailable_dir:
                    raise OSError("temporarily unavailable")
                return original_glob(path, pattern)

            with patch.object(Path, "glob", autospec=True, side_effect=glob_with_unavailable_root):
                recorder.refresh_recording_index({"gate": camera}, full=True)

            rows = recorder.recording_rows("gate", limit=10)

        self.assertEqual({row["path"] for row in rows}, {str(first_clip), str(second_clip)})


    def test_rtsp_recording_generates_missing_pts_and_discards_large_regressions(self) -> None:
        camera = CameraConfig(
            id="upper-garage",
            name="Upper Garage",
            stream_url="rtsp://camera/main",
            live_stream_url="rtsp://camera/sub",
        )

        self.assertEqual(
            ffmpeg_input_args(camera, "live"),
            [
                "-fflags",
                "+genpts",
                "-dts_error_threshold",
                "10",
                "-rtsp_transport",
                "tcp",
                "-i",
                "rtsp://camera/sub",
            ],
        )
        repair_args = ffmpeg_timestamp_repair_args(camera)
        self.assertEqual(repair_args[0], "-bsf:v")
        self.assertIn("setts=pts=", repair_args[1])
        self.assertIn("PREV_OUTPTS", repair_args[1])
        self.assertIn("PREV_OUTDTS", repair_args[1])

    def test_persistent_non_monotonic_dts_schedules_epoch_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            process = Mock(
                pid=1234,
                stderr=iter(["Non-monotonic DTS\n"] * 12),
            )
            recorder._monitor_ffmpeg_stderr(("upper-garage", "live"), process)

            health = recorder.timestamp_health()[("upper-garage", "live")]
            self.assertTrue(health["rollover_pending"])
            self.assertEqual(health["discontinuities"], 1)
            self.assertEqual(health["last_reason"], "non_monotonic_dts")
            self.assertTrue(recorder._watchdog_wake.is_set())

    def test_ffmpeg_8_invalid_timestamp_pairs_are_coalesced_into_one_rollover(self) -> None:
        lines = []
        for index in range(20):
            lines.extend([
                f"[vist#0:0/h264 @ 0x1] DTS {index}, next:999 st:0 invalid dropping\n",
                f"[vist#0:0/h264 @ 0x1] PTS {index}, next:999 invalid dropping st:0\n",
            ])
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            process = Mock(pid=4321, stderr=iter(lines))

            with self.assertLogs("survng.app.recorder", level="WARNING") as captured:
                recorder._monitor_ffmpeg_stderr(("gate", "main"), process)

            health = recorder.timestamp_health()[("gate", "main")]

        self.assertEqual(health["discontinuities"], 1)
        self.assertEqual(health["last_reason"], "invalid_dts")
        self.assertEqual(
            sum("scheduling an epoch rollover" in line for line in captured.output),
            1,
        )
        self.assertFalse(any("invalid dropping" in line for line in captured.output))

    def test_ffmpeg_8_pts_only_discontinuity_still_schedules_recovery(self) -> None:
        lines = [
            f"[vist#0:0/h264 @ 0x1] PTS {index}, next:999 invalid dropping st:0\n"
            for index in range(12)
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder._monitor_ffmpeg_stderr(
                ("gate", "main"),
                Mock(pid=4321, stderr=iter(lines)),
            )
            health = recorder.timestamp_health()[("gate", "main")]

        self.assertTrue(health["rollover_pending"])
        self.assertEqual(health["last_reason"], "invalid_pts")

    def test_reconcile_applies_timestamp_rollover_to_only_the_expected_process(self) -> None:
        camera = CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://camera/main",
        )
        key = ("gate", "main")
        old_process = Mock(pid=1234)
        old_process.poll.return_value = None
        replacement = Mock(pid=5678)
        replacement.poll.return_value = None
        item = (old_process, Mock(), Mock())
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder.processes[key] = item
            recorder._request_timestamp_rollover(key, old_process.pid, "invalid_dts")

            def stop(_camera_id, _source):
                recorder.processes.pop(key, None)

            def start(_camera, _source):
                recorder.processes[key] = (replacement, Mock(), Mock())

            with patch.object(recorder, "stop", side_effect=stop) as stop_recorder, patch.object(
                recorder,
                "start",
                side_effect=start,
            ) as start_recorder, patch.object(recorder, "cleanup_duplicate_recorders"):
                recorder.reconcile({camera.id: camera})

            health = recorder.timestamp_health()[key]

        stop_recorder.assert_called_once_with("gate", "main")
        start_recorder.assert_called_once_with(camera, "main")
        self.assertEqual(health["epoch_rollovers"], 1)
        self.assertFalse(health["rollover_pending"])
        self.assertFalse(health["upstream_alert"])

    def test_timestamp_alert_survives_retry_until_replacement_clock_advances(self) -> None:
        key = ("gate", "main")
        camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(Recorder, "cleanup_duplicate_recorders"):
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder._timestamp_rollover_history[key] = deque([time.monotonic()] * 3)
            process = Mock(pid=123)
            process.poll.return_value = None
            recorder.processes[key] = (process, threading.Event(), Mock())
            recorder._request_timestamp_rollover(key, process.pid, "compressed_dts")
            self.assertTrue(recorder.timestamp_health()[key]["upstream_alert"])

            paths = deque()
            replacement = Mock(pid=456)
            replacement.poll.return_value = None
            recorder.processes[key] = (replacement, threading.Event(), SimpleNamespace(published_paths=paths))
            recorder.reconcile({"gate": camera})
            self.assertFalse(recorder.timestamp_health()[key]["rollover_pending"])
            self.assertTrue(recorder.timestamp_health()[key]["upstream_alert"])

            # A quick succession of compressed cuts is not a recovery.
            for seconds in (0, 1, 2):
                paths.append(Path(f"20261231-10250{seconds}+0000.mp4"))
            recorder.reconcile({"gate": camera})
            self.assertTrue(recorder.timestamp_health()[key]["upstream_alert"])
            paths.extend([Path("20261231-102512+0000.mp4"), Path("20261231-102522+0000.mp4")])
            with patch.object(recorder, "recording_time_uncertain", return_value=True):
                recorder.reconcile({"gate": camera})
                self.assertTrue(recorder.timestamp_health()[key]["upstream_alert"])
            recorder.reconcile({"gate": camera})
            self.assertFalse(recorder.timestamp_health()[key]["upstream_alert"])
            self.assertEqual(recorder.timestamp_health()[key]["rate_limited"], 1)

            recorder._request_timestamp_rollover(key, replacement.pid, "compressed_dts")
            self.assertTrue(recorder.timestamp_health()[key]["upstream_alert"])

            def draining(_camera_id):
                live = ("gate", "live")
                recorder.processes[live] = (Mock(pid=789), threading.Event(), Mock())
                recorder._timestamp_rollover_history[live] = deque([time.monotonic()] * 3)
                recorder._request_timestamp_rollover(live, 789, "compressed_dts")
                recorder._apply_timestamp_rollovers({live: camera})

            with patch.object(recorder, "stop", side_effect=draining):
                recorder.set_camera_enabled("gate", False)
            self.assertFalse(recorder.timestamp_health()[key]["upstream_alert"])
            self.assertFalse(recorder.timestamp_health()[("gate", "live")]["upstream_alert"])

    def test_timestamp_alert_when_third_replacement_fails_during_start(self) -> None:
        key = ("gate", "main")
        wanted = {key: CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")}
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir))
            recorder._timestamp_rollover_history[key] = deque([time.monotonic()] * 2)
            recorder.processes[key] = (Mock(pid=123), threading.Event(), Mock())
            recorder._request_timestamp_rollover(key, 123, "compressed_dts")

            def start(_camera, _source):
                replacement = Mock(pid=456)
                replacement.poll.return_value = None
                recorder.processes[key] = (replacement, threading.Event(), Mock())
                recorder._request_timestamp_rollover(key, replacement.pid, "compressed_dts")

            with patch.object(recorder, "stop"), patch.object(recorder, "start", side_effect=start) as restart:
                recorder._apply_timestamp_rollovers(wanted)
                recorder._apply_timestamp_rollovers(wanted)
                recorder._apply_timestamp_rollovers(wanted)
                restart.assert_called_once()
            self.assertTrue(recorder.timestamp_health()[key]["upstream_alert"])
            self.assertTrue(recorder.timestamp_health()[key]["rollover_pending"])

    def test_timestamp_rollovers_are_rate_limited_without_repeating_log_flood(self) -> None:
        key = ("gate", "main")
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder._timestamp_rollover_history[key] = deque([time.monotonic()] * 3)

            with self.assertLogs("survng.app.recorder", level="ERROR") as captured:
                requested = recorder._request_timestamp_rollover(key, 1234, "invalid_dts")
            health = recorder.timestamp_health()[key]

        self.assertTrue(requested)
        self.assertEqual(health["rate_limited"], 1)
        self.assertFalse(health["rollover_pending"])
        self.assertEqual(sum("rate-limited" in line for line in captured.output), 1)

    def test_stale_timestamp_rollover_cannot_restart_a_replacement_process(self) -> None:
        camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
        key = ("gate", "main")
        replacement = Mock(pid=5678)
        replacement.poll.return_value = None
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder.processes[key] = (replacement, Mock(), Mock())
            recorder._timestamp_rollover_pending[key] = (1234, "invalid_dts")

            with patch.object(recorder, "stop") as stop_recorder, patch.object(
                recorder,
                "start",
            ) as start_recorder, patch.object(recorder, "cleanup_duplicate_recorders"):
                recorder.reconcile({camera.id: camera})

        stop_recorder.assert_not_called()
        start_recorder.assert_not_called()

    def test_disabled_camera_is_excluded_from_watchdog_wanted_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = Mock(id="front-door", record=True, record_sub=True, live_stream_url="rtsp://camera/sub", recording_fragmented=False)
            recorder.set_camera_enabled(camera.id, False)

            self.assertEqual(recorder._wanted_keys({camera.id: camera}), {})

            recorder.set_camera_enabled(camera.id, True)
            self.assertEqual(
                set(recorder._wanted_keys({camera.id: camera})),
                {(camera.id, "main"), (camera.id, "live")},
            )

    def test_start_failure_is_nonfatal_and_backed_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(
                id="gate",
                name="Gate",
                stream_url="rtsp://camera/main",
            )
            with patch.object(recorder, "_ensure_recording_dirs", side_effect=OSError(28, "No space left")) as ensure_dirs:
                with patch("survng.app.recording_process.recorder.subprocess.Popen") as popen:
                    recorder.start(camera, "main")
                    recorder.start(camera, "main")

            self.assertEqual(ensure_dirs.call_count, 1)
            popen.assert_not_called()
            self.assertNotIn((camera.id, "main"), recorder.processes)

    def test_recorder_copies_mp4_compatible_aac_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with patch(
                "survng.app.recording_process.recorder.subprocess.Popen",
                side_effect=RuntimeError("capture command"),
            ) as popen, patch.object(
                recorder,
                "_probe_audio_stream",
                return_value=AudioStreamInfo(known=True, codec="aac", sample_rate=8000),
            ):
                recorder.start(camera, "main")

        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("-map") + 1], "0:v:0")
        second_map = command.index("-map", command.index("-map") + 1)
        self.assertEqual(command[second_map + 1], "0:a:0?")
        self.assertEqual(command[command.index("-c:v") + 1], "copy")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-b:a", command)

    def test_recorder_transcodes_incompatible_low_rate_audio_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with patch(
                "survng.app.recording_process.recorder.subprocess.Popen",
                side_effect=RuntimeError("capture command"),
            ) as popen, patch.object(
                recorder,
                "_probe_audio_stream",
                return_value=AudioStreamInfo(known=True, codec="pcm_mulaw", sample_rate=8000),
            ):
                recorder.start(camera, "main")

        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertEqual(command[command.index("-b:a") + 1], "48k")

    def test_recorder_omits_audio_options_when_source_has_no_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with patch(
                "survng.app.recording_process.recorder.subprocess.Popen",
                side_effect=RuntimeError("capture command"),
            ) as popen, patch.object(
                recorder,
                "_probe_audio_stream",
                return_value=AudioStreamInfo(known=True),
            ):
                recorder.start(camera, "main")

        command = popen.call_args.args[0]
        self.assertNotIn("0:a:0?", command)
        self.assertNotIn("-c:a", command)

    def test_audio_probe_recovers_from_transient_go2rtc_metadata_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with (
                patch.object(recorder.go2rtc, "stream", return_value=Mock(host="camera")),
                patch.object(
                    recorder.go2rtc,
                    "audio_stream_info",
                    side_effect=[
                        Go2RtcError("producer is initializing"),
                        {"available": True, "codec": "aac", "sample_rate": 8000},
                    ],
                ) as audio_info,
                patch("survng.app.recording_process.recorder.time.sleep"),
            ):
                info = recorder._probe_audio_stream(camera, "main")

        self.assertEqual(info, AudioStreamInfo(known=True, codec="aac", sample_rate=8000))
        self.assertEqual(audio_info.call_count, 2)

    def test_unknown_url_audio_uses_recoverable_optional_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with patch.object(
                recorder,
                "_probe_audio_stream",
                return_value=AudioStreamInfo(known=False),
            ) as probe:
                first = recorder._audio_output_args(camera, "main")
                second = recorder._audio_output_args(camera, "main")

        self.assertEqual(first, ["-map", "0:a:0?", "-c:a", "copy"])
        self.assertEqual(second, first)
        self.assertEqual(probe.call_count, 2)

    def test_rejected_audio_copy_switches_the_next_start_to_aac(self) -> None:
        """A G.711 camera whose codec go2rtc could not report: copy, fail, transcode."""
        rejected = (
            "[mp4 @ 0x5da8ffab5d40] Could not find tag for codec pcm_alaw in stream #1, "
            "codec not currently supported in container\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with patch.object(
                recorder,
                "_probe_audio_stream",
                return_value=AudioStreamInfo(known=False),
            ):
                self.assertEqual(
                    recorder._audio_output_args(camera, "main"),
                    ["-map", "0:a:0?", "-c:a", "copy"],
                )
                with self.assertLogs("survng.app.recorder", level="WARNING") as captured:
                    recorder._monitor_ffmpeg_stderr(
                        ("gate", "main"),
                        Mock(pid=4321, stderr=iter([rejected, rejected])),
                        recorder._audio_cache_key(camera, "main"),
                    )
                after = recorder._audio_output_args(camera, "main")
                other_source = recorder._audio_output_args(camera, "live")

        self.assertEqual(after, ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "64k"])
        self.assertEqual(other_source, ["-map", "0:a:0?", "-c:a", "copy"])
        self.assertEqual(
            sum("cannot be copied into MP4" in line for line in captured.output),
            1,
        )
        self.assertTrue(recorder._watchdog_wake.is_set())

    def test_rejected_video_stream_does_not_change_audio_handling(self) -> None:
        rejected_video = (
            "[mp4 @ 0x1] Could not find tag for codec mjpeg in stream #0, "
            "codec not currently supported in container\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            with patch.object(
                recorder,
                "_probe_audio_stream",
                return_value=AudioStreamInfo(known=False),
            ):
                with self.assertLogs("survng.app.recorder", level="WARNING"):
                    recorder._monitor_ffmpeg_stderr(
                        ("gate", "main"),
                        Mock(pid=4321, stderr=iter([rejected_video])),
                        recorder._audio_cache_key(camera, "main"),
                    )
                args = recorder._audio_output_args(camera, "main")

        self.assertEqual(args, ["-map", "0:a:0?", "-c:a", "copy"])

    def test_recorder_starts_below_reserve_and_fails_over_only_when_full(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, second = root / "first", root / "second"
            first.mkdir()
            second.mkdir()
            registry = MediaStorageRegistry(root / "metadata", MediaStorageConfig(placement="priority", locations=[
                MediaStorageLocationConfig(id="first", path=str(first), priority=200),
                MediaStorageLocationConfig(id="second", path=str(second)),
            ]))
            recorder = Recorder("ffmpeg", root / "metadata", media_storage=registry)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            free = {first: 140, second: 140}
            processes = [Mock(pid=4321, stderr=iter(())), Mock(pid=4322, stderr=iter(()))]
            for process in processes:
                process.poll.return_value = None
            with (
                patch("survng.app.media_storage.shutil.disk_usage", side_effect=lambda path: SimpleNamespace(total=1000, free=free[path])),
                patch("survng.app.recording_process.recorder.subprocess.Popen", side_effect=processes) as popen,
                patch.object(recorder, "_audio_output_args", return_value=[]),
                patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
                patch.object(recorder, "_kill_pid"),
            ):
                try:
                    recorder.start(camera)
                    self.assertEqual(popen.call_count, 1)
                    self.assertIn(str(first / "recordings"), popen.call_args.args[0][-1])
                    free[first] = 0
                    processes[0].poll.return_value = 1
                    recorder.reconcile({camera.id: camera})
                    self.assertEqual(popen.call_count, 2)
                    self.assertIn(str(second / "recordings"), popen.call_args.args[0][-1])
                finally:
                    recorder.stop(camera.id, "main")

    def test_storage_failure_releases_start_reservation_and_watchdog_retries(self) -> None:
        camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
        key = (camera.id, "main")
        for fail_at in ("selection", "mkdir"):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as tmpdir:
                recorder = Recorder("ffmpeg", Path(tmpdir))
                process = Mock(pid=4321, stderr=iter(()))
                process.poll.return_value = None
                failure = (
                    patch.object(recorder, "_camera_dir", side_effect=OSError("offline"))
                    if fail_at == "selection"
                    else patch.object(Path, "mkdir", side_effect=OSError("offline"))
                )
                with failure, self.assertLogs("survng.app.recorder", level="ERROR"):
                    recorder.start(camera)
                self.assertNotIn(key, recorder._starting)
                self.assertNotIn(key, recorder.processes)
                retry_at = recorder._retry_after[key]
                with (
                    patch("survng.app.recording_process.recorder.time.monotonic", return_value=retry_at + 1),
                    patch("survng.app.recording_process.recorder.subprocess.Popen", return_value=process) as popen,
                    patch.object(recorder, "_audio_output_args", return_value=[]),
                    patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
                    patch.object(recorder, "_kill_pid"),
                ):
                    try:
                        recorder.reconcile({camera.id: camera})
                        popen.assert_called_once()
                        self.assertIs(recorder.processes[key][0], process)
                        self.assertNotIn(key, recorder._starting)
                        self.assertNotIn(key, recorder._retry_after)
                    finally:
                        recorder.stop(camera.id, "main")

    @patch.object(Recorder, "_owned_ffmpeg_recorders", return_value={})
    def test_stop_during_start_cancels_new_recorder_before_registration(self, _owned_recorders) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            process = Mock(pid=4321, stderr=iter(()))
            process.poll.return_value = None

            def popen_and_cancel(*_args, **_kwargs):
                recorder.stop(camera.id, "main")
                return process

            with (
                patch(
                    "survng.app.recording_process.recorder.subprocess.Popen",
                    side_effect=popen_and_cancel,
                ),
                patch.object(
                    recorder,
                    "_probe_audio_stream",
                    return_value=AudioStreamInfo(known=True, codec="aac", sample_rate=8000),
                ),
                patch.object(recorder, "_kill_pid") as kill_pid,
            ):
                recorder.start(camera, "main")

        self.assertNotIn((camera.id, "main"), recorder.processes)
        kill_pid.assert_called_once_with(4321)

    @patch.object(Recorder, "_owned_ffmpeg_recorders", return_value={})
    def test_stopping_one_source_does_not_target_the_other_source(self, owned_recorders) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder.stop("front-door", "main")

        owned_recorders.assert_called_once_with({("front-door", "main")})

    def test_stopping_indexes_final_stable_segments_while_recording_is_disabled(self) -> None:
        for operation in ("disable", "shutdown", "exit"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as tmpdir:
                recorder = Recorder("ffmpeg", Path(tmpdir))
                now = int(time.time())
                camera_id = "gate"
                source = "live" if operation == "disable" else "main"
                key = (camera_id, source)
                files = [
                    recorder._camera_dir(*key) / datetime.fromtimestamp(now - age).astimezone().strftime(
                        "%Y-%m-%d/%H/%Y%m%d-%H%M%S%z.mp4"
                    )
                    for age in (12, 2, 1)
                ]
                process = Mock(pid=4321)
                process.poll.return_value = None
                keeper = Mock()
                keeper.is_alive.return_value = False
                recorder.processes[key] = (process, threading.Event(), keeper)

                def writer_exit(timeout):
                    process.poll.return_value = 0
                    return 0

                def publish(timeout):
                    self.assertEqual(process.poll(), 0)
                    for path, data in zip(files, (b"complete", b"short", b"header"), strict=True):
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data)

                process.wait.side_effect = writer_exit
                keeper.join.side_effect = publish
                with (
                    patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
                    patch("survng.app.recording_process.recorder.os.killpg"),
                    patch.object(recorder, "_probe_recording", side_effect=lambda path: {
                        b"complete": (10.0, ""), b"short": (0.033, ""),
                        b"header": (None, "probe failed: no video"),
                    }[path.read_bytes()]),
                ):
                    if operation == "disable":
                        recorder.set_camera_enabled(camera_id, False)
                        self.assertFalse(recorder.camera_enabled(camera_id))
                    elif operation == "shutdown":
                        recorder.stop_all()
                        recorder._index_stop.clear()
                        recorder._resume_final_index()
                    else:
                        process.poll.return_value = 0
                        recorder.status()
                    recorder.stop(*key)
                rows = recorder.recording_rows(camera_id, source=source)
                self.assertEqual([row["path"] for row in rows], [str(path) for path in files[:2]])
                self.assertEqual([row["duration_seconds"] for row in rows], [10.0, 0.033])
                self.assertEqual(recorder.recording_at(camera_id, now - 1.99, source=source)["path"], str(files[1]))
                # Later on-demand discovery cannot revive the header-only file.
                discovered = recorder.recording_rows_between(camera_id, now - 15, now, source=source)
                self.assertEqual([row["path"] for row in discovered], [str(path) for path in files[:2]])

    def test_shutdown_checkpoints_all_closed_paths_without_starting_slow_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir))
            paths = set()
            for number in range(18):
                key = (f"gate-{number}", "main")
                keeper = Mock(published_paths=deque())
                keeper.is_alive.return_value = False
                process = Mock(pid=4000 + number)
                process.poll.return_value = 0
                recorder.processes[key] = (process, threading.Event(), keeper)
                for i in range(2):
                    path = recorder._camera_dir(*key) / f"2026-12-13/01/20261213-0100{i}0.mp4"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"media")
                    keeper.published_paths.append(path)
                    paths.add(str(path))

            def slow_probe(path):
                time.sleep(0.05)
                return 1.0, ""

            with (
                patch.object(recorder, "_owned_ffmpeg_recorders", return_value={}),
                patch.object(recorder, "_probe_recording", side_effect=slow_probe) as probe,
            ):
                recorder.stop_all()
                probe.assert_not_called()
            self.assertEqual(recorder.indexed_path_subset(paths), set())
            reopened = Recorder("ffmpeg", Path(tmpdir))
            with patch.object(reopened, "_probe_recording", return_value=(1.0, "")):
                reopened._resume_final_index(limit=7)
            self.assertEqual(len(reopened.indexed_path_subset(paths)), 7)
            reopened = Recorder("ffmpeg", Path(tmpdir))
            with patch.object(reopened, "_probe_recording", return_value=(1.0, "")) as probe:
                reopened._resume_final_index()
                reopened._resume_final_index()
                reopened._resume_final_index()
                self.assertEqual(probe.call_count, 29)
            self.assertEqual(reopened.indexed_path_subset(paths), paths)

    def test_late_discovery_cannot_undo_finalization_but_genuine_truncation_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir))
            path = recorder._camera_dir("gate") / "2026-12-13/01/20261213-010000.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"part")
            stale = recorder._recording_rows_for_files("gate", "main", [path])
            path.write_bytes(b"completed")
            with patch.object(recorder, "_probe_recording", return_value=(0.25, "")):
                recorder._index_closed_recording("gate", "main", path)
            recorder._store_recording_rows("gate", "main", stale)
            row = recorder.recording_rows("gate")[0]
            self.assertEqual((row["size_bytes"], row["validated"], row["duration_seconds"]), (9, 1, 0.25))
            path.write_bytes(b"x")
            os.utime(path, (123, 123))
            fresh = recorder._recording_rows_for_files("gate", "main", [path])
            recorder._store_recording_rows("gate", "main", fresh)
            row = recorder.recording_rows("gate")[0]
            self.assertEqual((row["size_bytes"], row["validated"]), (1, 0))

    def test_final_index_waits_for_the_writer_and_retries_a_changing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir))
            key = ("gate", "main")
            path = recorder._camera_dir(*key) / datetime.now().strftime("%Y-%m-%d/%H/%Y%m%d-%H%M%S.mp4")
            path.parent.mkdir(parents=True)
            path.write_bytes(b"first")
            process = Mock()
            process.poll.return_value = None
            keeper = Mock()
            keeper.is_alive.return_value = True
            recorder._index_thread = Mock()
            recorder._index_thread.is_alive.return_value = True

            def growing(_path):
                path.write_bytes(b"changed")
                return 2.0, ""

            with patch.object(recorder, "_probe_recording", side_effect=growing) as probe:
                recorder._queue_final_index(key, (process, threading.Event(), keeper))
                self.assertTrue(recorder._index_wake.is_set())
                recorder._drain_final_index()
                process.poll.return_value = 0
                recorder._drain_final_index()
                probe.assert_not_called()
                keeper.is_alive.return_value = False
                recorder._drain_final_index()
                probe.assert_called_once_with(path)
                self.assertEqual(recorder.recording_rows("gate"), [])
            with patch.object(recorder, "_probe_recording", return_value=(3.0, "")) as probe:
                recorder._drain_final_index()
                recorder._drain_final_index()
                probe.assert_called_once_with(path)
            rows = recorder.recording_rows("gate")
            self.assertEqual([(row["duration_seconds"], row["size_bytes"]) for row in rows], [(3.0, 7)])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_final_index_uses_the_closed_generation_and_exact_video_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir))
            key = ("gate", "live")
            # A delayed writer can publish older media outside the hours
            # currently visible to the periodic scanner.
            now = int(time.time()) - 86400
            clips = [
                recorder._camera_dir(*key) / datetime.fromtimestamp(now - age).astimezone().strftime(
                    "%Y-%m-%d/%H/%Y%m%d-%H%M%S%z.mp4"
                )
                for age in (12, 2, 1)
            ]
            for clip in clips:
                clip.parent.mkdir(parents=True, exist_ok=True)
            for clip, frames in zip(clips[:2], (300, 1), strict=True):
                subprocess.run([
                    "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=30",
                    "-frames:v", str(frames), "-c:v", "mpeg4", "-movflags",
                    "+frag_keyframe+delay_moov+default_base_moof", str(clip),
                ], check=True, timeout=15)
            data = clips[1].read_bytes()
            clips[2].write_bytes(data[:data.index(b"moof") - 4])
            process = Mock()
            process.poll.return_value = 0
            keeper = Mock(published_paths=deque(clips))
            keeper.is_alive.return_value = False
            # Simulate an ordinary discovery that raced the last two closes.
            rows = recorder._recording_rows_for_files(*key, clips[1:])
            recorder._store_recording_rows(*key, rows)
            recorder._index_thread = threading.Thread(target=recorder._recording_index_loop, args=({},))
            done = threading.Event()
            drain = recorder._drain_final_index

            def finish():
                drain()
                done.set()

            with patch.object(recorder, "_drain_final_index", side_effect=finish):
                recorder._index_thread.start()
                try:
                    recorder._queue_final_index(key, (process, threading.Event(), keeper))
                    self.assertTrue(done.wait(10))
                finally:
                    recorder._index_stop.set()
                    recorder._index_wake.set()
                    recorder._index_thread.join(timeout=10)
            self.assertFalse(recorder._index_thread.is_alive())
            self.assertFalse(recorder._final_index_pending)
            rows = recorder.recording_rows("gate", source="live")
            self.assertEqual([row["path"] for row in rows], [str(path) for path in clips[:2]])
            self.assertAlmostEqual(rows[0]["duration_seconds"], 10.0)
            self.assertAlmostEqual(rows[1]["duration_seconds"], 1 / 30, places=5)
            self.assertTrue(all(row["validated"] for row in rows))

    def test_recording_rows_use_configured_segment_duration_from_local_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour_dir = Path(tmpdir) / "recordings" / "back-middle" / "2026-07-11" / "11"
            hour_dir.mkdir(parents=True)
            first = hour_dir / "20260711-113000.mp4"
            second = hour_dir / "20260711-113010.mp4"
            first.write_bytes(b"a")
            second.write_bytes(b"b")

            indexed = recorder._recording_rows_for_files("back-middle", "main", [first, second])
            recorder._store_recording_rows("back-middle", "main", indexed)
            with patch.object(
                recorder,
                "recent_files",
                side_effect=AssertionError("media storage scan"),
            ):
                rows = recorder.recording_rows("back-middle", limit=10)

        self.assertEqual([row["name"] for row in rows], ["20260711-113000.mp4", "20260711-113010.mp4"])
        self.assertEqual(rows[0]["duration_seconds"], 10.0)
        self.assertEqual(rows[1]["duration_seconds"], 10.0)

    def test_timezone_qualified_segment_names_are_unambiguous_across_dst(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            daylight = Path(tmpdir) / "20261101-013000-0400.mp4"
            standard = Path(tmpdir) / "20261101-013000-0500.mp4"

            daylight_epoch = recorder.recording_start_epoch(daylight)
            standard_epoch = recorder.recording_start_epoch(standard)

        self.assertIsNotNone(daylight_epoch)
        self.assertIsNotNone(standard_epoch)
        self.assertEqual(float(standard_epoch) - float(daylight_epoch), 3600.0)

    def test_recording_rows_can_read_sub_stream_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour_dir = Path(tmpdir) / "recordings" / "back-middle" / "live" / "2026-07-11" / "11"
            hour_dir.mkdir(parents=True)
            clip = hour_dir / "20260711-113000.mp4"
            clip.write_bytes(b"sub")

            indexed = recorder._recording_rows_for_files("back-middle", "live", [clip])
            recorder._store_recording_rows("back-middle", "live", indexed)
            rows = recorder.recording_rows("back-middle", limit=10, source="live")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "20260711-113000.mp4")
        self.assertEqual(rows[0]["source"], "live")

    def test_watchdog_survives_transient_reconciliation_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            calls = 0

            def reconcile(_camera_map) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("temporary process listing failure")
                recorder._watchdog_stop.set()

            with patch.object(recorder, "reconcile", side_effect=reconcile):
                recorder._watchdog({}, interval=0.001)

        self.assertEqual(calls, 2)

    def test_stop_item_tolerates_process_that_does_not_reap_after_sigkill(self) -> None:
        process = Mock(pid=4321)
        process.poll.return_value = None
        process.wait.side_effect = [
            __import__("subprocess").TimeoutExpired("ffmpeg", 5),
            __import__("subprocess").TimeoutExpired("ffmpeg", 5),
        ]
        stop_event = Mock()
        keeper = Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with patch("survng.app.recording_process.recorder.os.killpg"):
                recorder._stop_item((process, stop_event, keeper))

        stop_event.set.assert_called_once_with()
        keeper.join.assert_called_once_with(timeout=3)

    def test_stop_item_reaps_ffmpeg_after_sigterm(self) -> None:
        process = Mock(pid=4321)
        process.poll.return_value = None
        process.wait.return_value = 0
        stop_event = Mock()
        keeper = Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with patch("survng.app.recording_process.recorder.os.killpg") as killpg:
                recorder._stop_item((process, stop_event, keeper))

        killpg.assert_called_once_with(4321, __import__("signal").SIGTERM)
        process.wait.assert_called_once_with(timeout=5)
        stop_event.set.assert_called_once_with()
        keeper.join.assert_called_once_with(timeout=3)

    def test_status_cleans_up_stopped_process_without_holding_state_lock(self) -> None:
        process = Mock()
        process.poll.return_value = 1
        stop_event = Mock()
        keeper = Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder.processes[("gate", "main")] = (process, stop_event, keeper)

            status = recorder.status()

        self.assertEqual(status, {})
        stop_event.set.assert_called_once_with()
        keeper.join.assert_called_once_with(timeout=3)

    def test_recording_at_uses_local_index_without_scanning_media_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "recording.mp4"
            clip.write_bytes(b"recording")
            row = self._row(clip)
            recorder._store_recording_rows("gate", "main", [row])

            with patch.object(
                recorder,
                "recent_files",
                side_effect=AssertionError("media storage scan"),
            ):
                result = recorder.recording_at("gate", row["start_epoch"] + 5)

        self.assertIsNotNone(result)
        self.assertEqual(result["path"], str(clip))

    def test_near_live_recording_miss_requests_background_edge_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            event_epoch = time.time() - 2

            with patch.object(
                recorder,
                "recent_files",
                side_effect=AssertionError("media storage scan"),
            ):
                result = recorder.recording_at("gate", event_epoch)

            requests = recorder._take_recording_edge_refreshes()

        self.assertIsNone(result)
        self.assertEqual(requests, {("gate", "main"): event_epoch})
        self.assertTrue(recorder._index_wake.is_set())

    def _indexed_segments(self, recorder: Recorder, root: Path, starts: list[float]) -> list[Path]:
        paths = []
        for index, start in enumerate(starts):
            clip = root / f"segment-{index}.mp4"
            clip.write_bytes(b"recording")
            paths.append(clip)
            recorder._store_recording_rows("gate", "main", [self._row(clip, start_epoch=start)])
        return paths

    def test_an_instant_in_an_index_hole_resolves_to_the_segment_that_follows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            # The second file's name landed a second late: 11 s after the
            # first, whose row is still only 10 s long.
            _first, second, _third = self._indexed_segments(
                recorder, Path(tmpdir), [base, base + 11.0, base + 20.0],
            )

            self.assertIsNone(recorder.recording_at("gate", base + 10.5))
            with patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 10.0)):
                row = recorder.recording_for_index_hole("gate", base + 10.5)
                # The very start of the hole is uncovered too (rows end exclusive).
                at_start = recorder.recording_for_index_hole("gate", base + 10.0)

            self.assertIsNotNone(row)
            self.assertEqual(row["path"], str(second))
            self.assertEqual(row["start_epoch"], base + 11.0)
            self.assertEqual(at_start["path"], str(second))

    def test_unindexed_clocks_need_a_current_fragment_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            key = ("gate", "main")
            first, second = Path(tmpdir, "first.mp4"), Path(tmpdir, "second.mp4")
            published = deque([first, second])
            recorder.processes[key] = (Mock(), threading.Event(), SimpleNamespace(published_paths=published))
            recorder._fragmented_keys.add(key)
            recorder._previous_segments[key] = (first, 1000, 1040, True)
            recorder._open_segments[key] = (second, 1010, 1012)
            clocks = {str(first): 1000, str(second): 1010}
            self.assertTrue(recorder.recording_clocks_current("gate", clocks, fresh=True))
            self.assertFalse(recorder.recording_clocks_current("gate", clocks, fresh=False))
            published.append(Path(tmpdir, "third.mp4"))
            self.assertFalse(recorder.recording_clocks_current("gate", clocks, fresh=True))
            recorder.processes.pop(key)
            self.assertFalse(recorder.recording_clocks_current("gate", {str(second): 1010}, fresh=True))
            first.write_bytes(b"closed")
            recorder._store_recording_rows("gate", "main", [self._row(first, start_epoch=1000)])
            self.assertTrue(recorder.recording_clocks_current("gate", {str(first): 1000}, fresh=False))

    def test_multi_segment_clock_check_seeks_only_the_selected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recorder = Recorder("ffmpeg", root, segment_seconds=10)
            starts = [1000, 1010, 1020]
            paths = self._indexed_segments(recorder, root, starts)
            clocks = {str(path): start for path, start in zip(paths, starts)}
            queries = []
            conn = recorder._index_connection()
            conn.set_trace_callback(queries.append)
            with patch.object(recorder, "_index_connection", return_value=conn):
                self.assertTrue(recorder.recording_clocks_current("gate", clocks, fresh=False))
            query, = [q for q in queries if "from recordings" in q.lower()]
            with recorder._index_connection() as db:
                plan = [row[3] for row in db.execute("explain query plan " + query)]
            self.assertTrue(any("SEARCH recordings" in row and "(path=?)" in row for row in plan), plan)

    def test_conflicting_index_entry_overrides_an_open_clock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recorder = Recorder("ffmpeg", root, segment_seconds=10)
            starts = [1000, 1010, 1020]
            paths = self._indexed_segments(recorder, root, starts)
            clocks = {str(path): start for path, start in zip(paths, starts)}
            key = ("gate", "main")
            recorder.processes[key] = (Mock(), threading.Event(), SimpleNamespace(published_paths=deque(paths[1:])))
            recorder._fragmented_keys.add(key)
            recorder._open_segments[key] = (paths[1], 1010, 1012)
            for camera, source, playable in (("other", "main", 1), ("gate", "live", 1), ("gate", "main", 0)):
                with self.subTest(camera=camera, source=source, playable=playable):
                    with recorder._index_connection() as db:
                        db.execute("update recordings set camera_id=?, source=?, playable=? where path=?",
                                   (camera, source, playable, str(paths[1])))
                    self.assertFalse(recorder.recording_clocks_current("gate", clocks, fresh=True))

    def test_open_fragment_does_not_answer_for_a_packet_timed_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            key = ("gate", "main")
            first, second = (
                Path(tmpdir, f"20261225-0855{seconds}+0000-{'a' * 32}-{i:09d}.mp4")
                for i, seconds in ((1, "00.000000"), (2, "10.300000"))
            )
            start = recorder.recording_start_epoch(first)
            process = Mock()
            process.poll.return_value = None
            recorder.processes[key] = (process, threading.Event(), SimpleNamespace(published_paths=deque([first, second])))
            recorder._fragmented_keys.add(key)
            recorder._previous_segments[key] = (first, start, start + 40, True)
            recorder._open_segments[key] = (second, start + 10.3, start + 12)
            recorder._closed_segment_lengths[key] = (first, 10)
            with patch("time.time", return_value=start + 12), patch.object(recorder, "_open_segment_row", return_value={}):
                self.assertIsNone(recorder.open_recording("gate", start + 10.1))

    def test_packet_timed_cuts_do_not_bridge_a_short_index_gap(self) -> None:
        from survng.app.recording_names import segment_name

        for generation, sequence in (("b", 0), ("a", 7), ("a", 6)):
            with self.subTest(generation=generation, sequence=sequence), tempfile.TemporaryDirectory() as tmpdir:
                recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
                base = 1_784_000_000.0
                for start, owner, number in ((base, "a", 5), (base + 10.3, generation, sequence)):
                    stamp = datetime.fromtimestamp(start).astimezone()
                    path = Path(tmpdir, segment_name(stamp, owner * 32, number, uncertain_start=False))
                    path.write_bytes(b"segment")
                    recorder._store_recording_rows("gate", "main", [self._row(path, start_epoch=start)])
                with patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 10.0)):
                    self.assertIsNone(recorder.recording_for_index_hole("gate", base + 10.1))
                self.assertEqual(recorder.recording_at("gate", base + 10.3)["path"], str(path))

    def test_a_short_outage_or_an_unmeasured_file_is_not_bridged(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            # The recorder restarted: 4 s of video, then a file named 6 s in.
            first, _second = self._indexed_segments(recorder, Path(tmpdir), [base, base + 6.0])
            with recorder._index_connection() as connection:
                connection.execute(
                    "UPDATE recordings SET playback_duration_seconds = 4.0 WHERE path = ?", (str(first),),
                )
            self.assertIsNone(recorder.recording_at("gate", base + 4.5))
            # 2 s without video is an outage, not a late file name.
            self.assertIsNone(recorder.recording_for_index_hole("gate", base + 4.5))

            # A file killed mid-write has no readable length. Its row end is a
            # guess, so the 2 s after it may be the tail of a long outage.
            other = Recorder("ffmpeg", Path(tmpdir) / "other", segment_seconds=10)
            self._indexed_segments(other, Path(tmpdir) / "other", [base, base + 11.0])
            self.assertIsNone(other.recording_for_index_hole("gate", base + 10.5))

    def test_a_file_longer_than_its_row_is_read_to_its_real_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            # A 4 s keyframe interval: the cut came at 12 s, the row says 10.
            first, second = self._indexed_segments(recorder, Path(tmpdir), [base, base + 12.0])

            def measured(path: Path):
                return ("", 12.0 if path == first else 8.0)

            with patch("survng.app.recording_process.index.mp4_playback_metadata", side_effect=measured):
                row = recorder.recording_for_index_hole("gate", base + 11.5)
                # Past the earlier file's real end the next one is right.
                later = recorder.recording_for_index_hole("gate", base + 12.0)

            # The video for that instant is in the earlier file, not at the
            # start of the next one 0.5 s later.
            self.assertEqual(row["path"], str(first))
            self.assertEqual(row["start_epoch"], base)
            self.assertEqual(row["end_epoch"], base + 12.0)
            self.assertIsNone(later)   # base + 12.0 is covered by the second row
            self.assertEqual(recorder.recording_at("gate", base + 12.0)["path"], str(second))

    def test_a_measured_duration_already_in_the_index_extends_the_row_too(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            first, _second = self._indexed_segments(recorder, Path(tmpdir), [base, base + 12.0])
            # The index measures a file's video shortly after it closes and
            # stores that without lengthening the row; this is the usual state.
            with recorder._index_connection() as connection:
                connection.execute(
                    "UPDATE recordings SET playback_duration_seconds = 12.0 WHERE path = ?", (str(first),),
                )

            with patch("survng.app.recording_process.index.mp4_playback_metadata") as measure:
                row = recorder.recording_for_index_hole("gate", base + 11.5)

            self.assertEqual(row["path"], str(first))
            self.assertEqual(row["end_epoch"], base + 12.0)
            measure.assert_not_called()

    def test_the_live_edge_is_not_an_index_hole(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            (first,) = self._indexed_segments(recorder, Path(tmpdir), [base])
            # The file ran to 10.9 s; the segment that owns base+10.5 by name
            # is still being written and has no row. Reading the earlier file
            # now would pick a different frame from the one found once the
            # next segment is indexed.
            with patch(
                "survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 10.9),
            ) as measure:
                self.assertIsNone(recorder.recording_for_index_hole("gate", base + 10.5))
            measure.assert_not_called()
            self.assertTrue(first.exists())

    def test_an_implausible_measured_length_is_capped_and_an_offline_file_is_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            first, second = self._indexed_segments(recorder, Path(tmpdir), [base, base + 100.0])
            with patch(
                "survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 5000.0),
            ) as measure:
                row = recorder.recording_for_index_hole("gate", base + 50.0)
                # Damaged headers can claim hours; a row is never stretched
                # beyond what one segment could plausibly hold.
                self.assertEqual(row["end_epoch"], base + 60.0)
                self.assertIsNone(recorder.recording_for_index_hole("gate", base + 61.0))
                measure.reset_mock()
                with patch.object(recorder, "_file_verdict", return_value="unavailable"):
                    self.assertIsNone(recorder.recording_for_index_hole("gate", base + 50.0))
                # Storage that is not answering is not read to find out.
                measure.assert_not_called()
            self.assertTrue(second.exists())

    def test_a_row_cut_short_by_its_measured_duration_leaves_a_bridged_hole(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            first, second = self._indexed_segments(recorder, Path(tmpdir), [base, base + 10.0])
            with recorder._index_connection() as connection:
                connection.execute(
                    "UPDATE recordings SET playback_duration_seconds = 9.6 WHERE path = ?", (str(first),),
                )
                connection.execute(
                    "UPDATE recordings SET playback_duration_seconds = 7.0 WHERE path = ?", (str(second),),
                )

            # The row still ends at +10, but only 9.6 s of it can be played.
            self.assertIsNone(recorder.recording_at("gate", base + 9.8))
            row = recorder.recording_for_index_hole("gate", base + 9.8)

            self.assertEqual(row["path"], str(second))
            # The row handed back is bounded the same way lookups bound it.
            self.assertEqual(row["end_epoch"], base + 17.0)
            self.assertIsNone(recorder.recording_for_index_hole("gate", base + 9.5))

    def test_a_covered_instant_or_a_real_gap_is_not_an_index_hole(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            base = 1_784_000_000.0
            # A 10 s step, then the recorder was down for 8 s.
            _first, second, third = self._indexed_segments(
                recorder, Path(tmpdir), [base, base + 10.0, base + 28.0],
            )

            self.assertIsNone(recorder.recording_for_index_hole("gate", base + 5.0))
            self.assertIsNone(recorder.recording_for_index_hole("gate", base + 9.99))
            # 1 s before the segment after the outage: still a gap, not a hole.
            self.assertIsNone(recorder.recording_for_index_hole("gate", base + 27.0))
            # Nothing recorded after it yet.
            self.assertIsNone(recorder.recording_for_index_hole("gate", base + 38.5))
            # Before anything was recorded.
            self.assertIsNone(recorder.recording_for_index_hole("gate", base - 0.5))
            # Another camera's segments do not fill this one's hole.
            self.assertIsNone(recorder.recording_for_index_hole("door", base + 10.5))
            # A following segment whose file has gone is not offered.
            fourth = Path(tmpdir) / "segment-late.mp4"
            fourth.write_bytes(b"recording")
            recorder._store_recording_rows(
                "gate", "main", [self._row(fourth, start_epoch=base + 39.0)],
            )
            with patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("", 10.0)):
                self.assertEqual(
                    recorder.recording_for_index_hole("gate", base + 38.5)["path"], str(fourth),
                )
                fourth.unlink()
                self.assertIsNone(recorder.recording_for_index_hole("gate", base + 38.5))
            self.assertTrue(second.exists() and third.exists())

    def test_recording_at_removes_stale_index_row_and_requests_edge_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "missing.mp4"
            clip.write_bytes(b"recording")
            event_epoch = time.time() - 2
            row = self._row(clip, start_epoch=event_epoch - 5)
            recorder._store_recording_rows("gate", "main", [row])
            clip.unlink()

            result = recorder.recording_at("gate", event_epoch)
            requests = recorder._take_recording_edge_refreshes()
            with recorder._index_connection() as connection:
                indexed = connection.execute(
                    "SELECT COUNT(*) FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone()[0]

        self.assertIsNone(result)
        self.assertEqual(indexed, 0)
        self.assertEqual(requests, {("gate", "main"): event_epoch})

    def test_recording_at_keeps_index_row_when_stat_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "retained.mp4"
            clip.write_bytes(b"recording")
            event_epoch = time.time() - 2
            row = self._row(clip, start_epoch=event_epoch - 5)
            recorder._store_recording_rows("gate", "main", [row])

            with patch(
                "survng.app.recording_process.index.path_presence",
                return_value="unknown",
            ):
                result = recorder.recording_at("gate", event_epoch)
            with recorder._index_connection() as connection:
                indexed = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]

        self.assertIsNone(result)
        self.assertEqual(indexed, 1)


    def test_sparse_recording_windows_match_full_availability(self) -> None:
        from survng.app.speech.retention import _covered, _fully_covered

        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with recorder._index_connection() as connection:
                connection.executemany(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, modified_at, "
                    "start_epoch, duration_seconds, end_epoch, playback_duration_seconds, playable) "
                    "VALUES (?, 'gate', ?, 'clip', ?, 0, ?, 10, ?, ?, ?)",
                    [
                        ("long", "main", 2048, -90_000, 20, None, 1),
                        ("left", "main", 2048, 40, 50, None, 1),
                        ("right", "main", 2048, 55, 60, None, 1),
                        ("wide-left", "main", 2048, 80, 90, None, 1),
                        ("wide-right", "main", 2048, 95.001, 100, None, 1),
                        ("main", "main", 2048, 120, 130, None, 1),
                        ("sub", "live", 2048, 134, 138, None, 1),
                        ("clamped", "main", 2048, 150, 180, 3, 1),
                        ("tie", "main", 2048, 150, 155, 1, 1),
                        ("small", "main", 1024, 190, 197, None, 1),
                        ("invalid", "live", 2048, 220, 228, None, 0),
                        ("part-one", "main", 2048, 270, 280, None, 1),
                        ("part-two", "live", 2048, 280, 290, None, 1),
                        ("elsewhere", "main", 2048, 340, 360, None, 1),
                        ("after", "live", 2048, 995, 1010, None, 1),
                    ],
                )
            full = [
                (r["start_epoch"], r["end_epoch"])
                for source in ("main", "live")
                for r in recorder.recording_availability_between(
                    "gate", 10, 1000, source, discover_missing=False,
                )["ranges"]
            ]
            windows = [
                (995, 998), (20, 21), (51, 54), (91, 94), (131, 132), (152, 154), (157, 159),
                (191, 194), (221, 224), (275, 285), (51, 54), (50, 52), (12, 19),
            ]
            sparse = recorder.recording_ranges_for_windows("gate", 10, 1000, windows)
            self.assertIn((10, 20), sparse)
            self.assertIn((995, 1000), sparse)
            self.assertNotIn((340, 360), sparse)
            for start, end in windows:
                for decision in (_covered, _fully_covered):
                    with self.subTest(window=(start, end), decision=decision.__name__):
                        self.assertEqual(decision(start, end, sparse), decision(start, end, full))
            # Legacy zero-length chunks can be covered by an earlier range.
            zero = recorder.recording_ranges_for_windows("gate", 10, 1000, [(500, 500)])
            self.assertEqual(_fully_covered(500, 500, zero), _fully_covered(500, 500, full))

    def test_sparse_recording_windows_reject_unreadable_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with recorder._index_connection() as writer:
                writer.execute(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, modified_at, "
                    "start_epoch, duration_seconds, end_epoch) "
                    "VALUES ('broken', 'gate', 'main', 'clip', 2048, 0, 100, 10, 'unknown')",
                )
            # Speech retention keeps the text on a read error. An unreadable
            # interval must not be mistaken for a known gap.
            with self.assertRaises(ValueError):
                recorder.recording_availability_between("gate", 95, 115, discover_missing=False)
            with self.assertRaises(ValueError):
                recorder.recording_ranges_for_windows("gate", 95, 115, [(101, 103)])

    def test_sparse_recording_windows_require_representable_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with recorder._index_connection() as writer:
                writer.execute(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, modified_at, "
                    "start_epoch, duration_seconds, end_epoch) "
                    "VALUES ('clip', 'gate', 'main', 'clip', 2048, 0, -1e12, 10, 99)",
                )
            errors = (ValueError, OverflowError, OSError)
            with self.assertRaises(errors):
                recorder.recording_availability_between("gate", 96, 108, discover_missing=False)
            with self.assertRaises(errors):
                recorder.recording_ranges_for_windows("gate", 96, 108, [(101, 103)])

            # Only starts are converted to UTC. Far-future ends still clip
            # to the requested bounds in the existing availability reader.
            with recorder._index_connection() as writer:
                writer.execute("UPDATE recordings SET start_epoch=100, end_epoch=1e12")
            full = recorder.recording_availability_between("gate", 96, 108, discover_missing=False)
            sparse = recorder.recording_ranges_for_windows("gate", 96, 108, [(101, 103)])
            self.assertEqual(sparse, [(r["start_epoch"], r["end_epoch"]) for r in full["ranges"]])

    def test_sparse_recording_windows_use_one_snapshot_and_fetch_only_nearby_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            connect = recorder._index_connection
            with connect() as writer:
                writer.executemany(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, modified_at, "
                    "start_epoch, duration_seconds, end_epoch) VALUES (?, 'gate', ?, 'clip', 2048, 0, ?, 10, ?)",
                    ((str(t), "main" if t < 100_000 else "live", t, t + 10) for t in range(0, 200_000, 10)),
                )
                writer.commit()
                fetched = []

                def measured():
                    connection = connect()
                    factory = connection.row_factory

                    def count(cursor, values):
                        names = {c[0] for c in cursor.description}
                        if "start_epoch" in names:
                            fetched.append(names)
                            if len(fetched) == 1:
                                writer.execute("UPDATE recordings SET playable=0 WHERE source='live'")
                                writer.commit()
                        return factory(cursor, values)

                    connection.row_factory = count
                    return connection

                windows = [(12, 13), (199_975, 199_977)]
                with patch.object(recorder, "_index_connection", side_effect=measured) as factory:
                    ranges = recorder.recording_ranges_for_windows("gate", 0, 200_000, windows)
                self.assertEqual(factory.call_count, 1)
                self.assertTrue(0 < len(fetched) <= 10)
                self.assertTrue(all("path" not in names and "stream_fingerprint" not in names for names in fetched))
                self.assertTrue(all(any(a <= low and high <= b for a, b in ranges) for low, high in windows))
                again = recorder.recording_ranges_for_windows("gate", 0, 200_000, windows)
                self.assertFalse(any(a <= 199_975 <= b for a, b in again))

    def test_recording_range_seek_cost_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            # An idle camera's last recording can be far from the current clock.
            first = 1_700_000_000
            last = first + 120_000
            connect = recorder._index_connection
            with connect() as connection:
                connection.executemany(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, "
                    "modified_at, start_epoch, duration_seconds, end_epoch) "
                    "VALUES (?, 'gate', 'main', 'clip', 2048, 0, ?, 10, ?)",
                    ((str(start), start, start + 10) for start in range(first, last, 10)),
                )

            def progress():
                nonlocal steps
                steps += 100
                return 0

            def measured():
                connection = connect()
                connection.set_progress_handler(progress, 100)
                return connection

            for start, end, discover in (
                (first, first + 60, False),
                (last - 60, last, False),
                (last - 900, last, False),
                (last - 60, last, True),
            ):
                with (
                    self.subTest(start=start, discover=discover),
                    patch.object(recorder, "_index_connection", side_effect=measured),
                    patch.object(recorder, "_file_verdict", return_value="present"),
                    patch.object(recorder, "_recording_search_dirs", return_value=[]),
                ):
                    steps = 0
                    rows = recorder.recording_rows_between("gate", start, end, discover_missing=discover)
                    self.assertEqual([row["path"] for row in rows], [str(t) for t in range(start, end, 10)])
                    # Count all queries, including the discovery path check.
                    # Walking the 12,000-row history costs > 80k VM steps.
                    self.assertLess(steps, 10_000)

            # A full day on a part-time camera can have more than 512
            # segments. Seek past old history even when the camera is idle.
            with patch.object(recorder, "_index_connection", side_effect=measured):
                steps = 0
                rows = recorder.recording_rows_between("gate", last - 7000, last + 79400, discover_missing=False)
                self.assertEqual(len(rows), 700)
                self.assertLess(steps, 60_000)

            # The planner's work limit must never truncate actual results.
            for start, end in ((first + 60_000, first + 60_060), (last - 7_000, last)):
                rows = recorder.recording_rows_between("gate", start, end, discover_missing=False)
                self.assertEqual([row["path"] for row in rows], [str(t) for t in range(start, end, 10)])

    def test_recording_range_seek_matches_legacy_overlap_and_ties(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with recorder._index_connection() as connection:
                connection.executemany(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, modified_at, "
                    "start_epoch, duration_seconds, end_epoch, playback_duration_seconds, playable) "
                    "VALUES (?, ?, ?, 'clip', ?, 0, ?, ?, ?, ?, ?)",
                    [
                        ("long", "gate", "main", 2048, 10, 9991, 10001, None, 1),
                        ("touches-start", "gate", "main", 2048, 9990, 10, 10000, None, 1),
                        ("short", "gate", "main", 2048, 9998, 10, 10008, 2, 1),
                        ("first-tie", "gate", "main", 4096, 10001, 10, 10011, None, 1),
                        ("second-tie", "gate", "main", 2048, 10001, 10, 10011, None, 1),
                        ("earlier-end", "gate", "main", 2048, 10001, 8, 10009, None, 1),
                        ("clamped", "gate", "main", 2048, 10005, 10, 10015, 1.5, 1),
                        ("touches-end", "gate", "main", 2048, 10010, 10, 10020, None, 1),
                        ("bad", "gate", "main", 2048, 10001, 10, 10011, None, 0),
                        ("other", "other", "main", 2048, 10001, 10, 10011, None, 1),
                        ("live", "gate", "live", 2048, 10001, 10, 10011, None, 1),
                    ],
                )
            rows = recorder.recording_rows_between("gate", 10000, 10010, discover_missing=False)
            self.assertEqual(
                [row["path"] for row in rows],
                ["long", "earlier-end", "first-tie", "second-tie", "clamped"],
            )
            self.assertEqual(rows[-1]["end_epoch"], 10006.5)
            self.assertEqual(rows[-1]["duration_seconds"], 1.5)
            with recorder._index_connection() as connection:
                connection.execute("DROP INDEX recordings_retention_totals")
            self.assertEqual(
                recorder.recording_rows_between("gate", 10000, 10010, discover_missing=False), rows,
            )

    def test_recording_range_seek_discovery_keeps_indexed_unplayable_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour = Path(tmpdir) / "recordings" / "gate" / "main" / "2026-07-11" / "11"
            hour.mkdir(parents=True)
            clip = hour / "20260711-113000.mp4"
            clip.write_bytes(b"x" * 2048)
            start = recorder.recording_start_epoch(clip)
            self.assertIsNotNone(start)
            recorder._store_recording_rows("gate", "main", [dict(self._row(clip, start), playable=False)])
            with patch.object(recorder, "_recording_rows_for_files", side_effect=AssertionError("rediscovered")):
                self.assertEqual(recorder.recording_rows_between("gate", start, start + 10), [])

    def test_recording_range_removes_missing_index_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "missing.mp4"
            clip.write_bytes(b"recording")
            row = self._row(clip)
            recorder._store_recording_rows("front-door", "main", [row])
            clip.unlink()

            rows = recorder.recording_rows_between(
                "front-door",
                row["start_epoch"] - 1,
                row["end_epoch"] + 1,
            )
            with recorder._index_connection() as connection:
                indexed = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]

        self.assertEqual(rows, [])
        self.assertEqual(indexed, 0)

    def test_recording_range_keeps_rows_when_stat_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "retained.mp4"
            clip.write_bytes(b"recording")
            row = self._row(clip)
            recorder._store_recording_rows("front-door", "main", [row])

            with patch(
                "survng.app.recording_process.index.path_presence",
                return_value="unknown",
            ):
                rows = recorder.recording_rows_between(
                    "front-door",
                    row["start_epoch"] - 1,
                    row["end_epoch"] + 1,
                )
            with recorder._index_connection() as connection:
                indexed = connection.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]

        self.assertEqual(rows, [])
        self.assertEqual(indexed, 1)

    def test_recording_range_discovers_files_missing_from_partial_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour_dir = Path(tmpdir) / "recordings" / "front-door" / "main" / "2026-07-11" / "11"
            hour_dir.mkdir(parents=True)
            first = hour_dir / "20260711-113000.mp4"
            second = hour_dir / "20260711-113010.mp4"
            first.write_bytes(b"x" * 2048)
            second.write_bytes(b"y" * 2048)
            start = recorder.recording_start_epoch(first)
            self.assertIsNotNone(start)
            recorder._store_recording_rows("front-door", "main", [self._row(first, float(start))])

            rows = recorder.recording_rows_between(
                "front-door",
                float(start) - 1,
                float(start) + 21,
            )

        self.assertEqual([row["name"] for row in rows], [first.name, second.name])

    def test_index_only_recording_range_does_not_scan_media_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "indexed.mp4"
            clip.write_bytes(b"x" * 2048)
            row = self._row(clip)
            recorder._store_recording_rows("gate", "main", [row])

            with patch.object(recorder, "_recording_search_dirs", side_effect=AssertionError("media scan")):
                rows = recorder.recording_rows_between(
                    "gate",
                    row["start_epoch"] - 1,
                    row["end_epoch"] + 1,
                    discover_missing=False,
                )

        self.assertEqual([item["path"] for item in rows], [str(clip)])

    def test_playback_lease_temporarily_protects_manifest_recordings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            external = Path(tmpdir) / "recordings" / "incident.mp4"
            external.parent.mkdir(parents=True)
            external.write_bytes(b"incident")
            recorder = Recorder(
                "ffmpeg",
                Path(tmpdir),
                segment_seconds=10,
                protected_recording_paths=lambda: {str(external)},
            )
            clip = Path(tmpdir) / "recordings" / "gate" / "main" / "clip.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"recording")

            with patch("survng.app.recording_process.recorder.time.monotonic", return_value=100.0):
                recorder.lease_recordings_for_playback([{"path": str(clip)}], ttl_seconds=20)
                protected = recorder.retention.protected_paths_provider()
            with patch("survng.app.recording_process.recorder.time.monotonic", return_value=121.0):
                expired = recorder.retention.protected_paths_provider()

        self.assertEqual(protected, {str(external.resolve()), str(clip.resolve())})
        self.assertEqual(expired, {str(external.resolve())})

    def test_playback_lease_rejects_paths_outside_recording_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            outside = Path(tmpdir) / "outside.mp4"

            recorder.lease_recordings_for_playback([{"path": str(outside)}])

            self.assertEqual(recorder.retention.protected_paths_provider(), set())

    def test_retention_delete_guard_is_atomic_with_playback_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "recordings" / "gate" / "main" / "clip.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"recording")
            recorder.lease_recordings_for_playback(
                [{"path": str(clip)}], ttl_seconds=20
            )

            deleted = recorder._delete_recording_for_retention(clip)

            self.assertFalse(deleted)
            self.assertTrue(clip.exists())

    def test_active_playback_lease_is_reference_counted_and_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "recordings" / "gate" / "main" / "clip.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"recording")
            row = {"path": str(clip)}

            first = recorder.acquire_recording_for_playback(row)
            second = recorder.acquire_recording_for_playback(row)
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertNotEqual(second, first)
            recorder.release_recording_playback(first)
            self.assertFalse(recorder._delete_recording_for_retention(clip))
            # A late duplicate release cannot revoke the newer holder.
            recorder.release_recording_playback(first)
            self.assertFalse(recorder._delete_recording_for_retention(clip))
            recorder.release_recording_playback(second)
            self.assertTrue(recorder._delete_recording_for_retention(clip))

    def test_abandoned_active_playback_lease_expires(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "recordings" / "gate" / "main" / "clip.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"recording")
            with patch("survng.app.recording_process.index.time.monotonic", return_value=100.0):
                token = recorder.acquire_recording_for_playback(
                    {"path": str(clip)}, ttl_seconds=60,
                )
            self.assertIsNotNone(token)
            with patch("survng.app.recording_process.index.time.monotonic", return_value=161.0):
                self.assertTrue(recorder._delete_recording_for_retention(clip))

    def test_playback_blocks_retention_in_another_recorder_until_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            clip = root / "recordings" / "segment.mp4"
            clip.parent.mkdir()
            clip.write_bytes(b"video")
            alias = root / "linked"
            alias.symlink_to(clip.parent, target_is_directory=True)
            owner, replacement = Recorder("ffmpeg", root), Recorder("ffmpeg", root)
            token = owner.acquire_recording_for_playback({"path": str(alias / clip.name)})
            self.assertIsNotNone(token)
            try:
                self.assertFalse(replacement._delete_recording_for_retention(clip))
                self.assertTrue(clip.exists())
            finally:
                owner.release_recording_playback(token)
            self.assertTrue(replacement._delete_recording_for_retention(clip))
            self.assertFalse(clip.exists())

    def test_manifest_leases_only_free_segments_and_preserves_overlapping_ttls(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "recordings").mkdir()
            a, b, c = [root / "recordings" / name for name in ("a.mp4", "b.mp4", "c.mp4")]
            for clip in (a, b, c):
                clip.write_bytes(b"video")
            owner, cleaner = Recorder("ffmpeg", root), Recorder("ffmpeg", root)
            now = 100.0
            clock = SimpleNamespace(monotonic=lambda: now)
            with patch("survng.app.recording_process.index.time", clock):
                with cleaner._recording_locks.exclusive([str(c)]):
                    self.assertIsNone(owner.acquire_recording_for_playback({"path": str(c)}))
                    rows = [{"path": str(p)} for p in (a, b, c)]
                    self.assertEqual(owner.lease_recordings_for_playback(rows, require_all=True), [])
                    self.assertFalse(owner.retention.protected_paths_provider())
                    self.assertEqual(owner.lease_recordings_for_playback(rows, ttl_seconds=20), rows[:2])
                    self.assertEqual(owner.lease_recordings_for_playback(rows, ttl_seconds=900, require_all=True), [])
                    self.assertEqual(owner._playback_leases, {str(a): 120.0, str(b): 120.0})
                    self.assertEqual(owner.retention.protected_paths_provider(), {str(a), str(b)})
                    self.assertIs(owner._playback.handles[str(a)], owner._playback.handles[str(b)])
                self.assertTrue(cleaner._delete_recording_for_retention(c))
                now = 110.0
                owner.lease_recordings_for_playback([{"path": str(a)}], ttl_seconds=40)
                now = 121.0
                self.assertEqual(owner.retention.protected_paths_provider(), {str(a)})
                self.assertTrue(cleaner._delete_recording_for_retention(b))
                self.assertFalse(cleaner._delete_recording_for_retention(a))
                now = 151.0
                self.assertEqual(owner.retention.protected_paths_provider(), set())
                self.assertTrue(cleaner._delete_recording_for_retention(a))

    def test_retired_recorder_expires_manifest_and_abandoned_active_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "recordings").mkdir()
            active, manifest = [root / "recordings" / name for name in ("active.mp4", "manifest.mp4")]
            for clip in (active, manifest):
                clip.write_bytes(b"video")
            owner, cleaner = Recorder("ffmpeg", root), Recorder("ffmpeg", root)
            now = 100.0
            with patch("survng.app.recording_process.index.time", SimpleNamespace(monotonic=lambda: now)):
                self.assertIsNotNone(owner.acquire_recording_for_playback({"path": str(active)}, ttl_seconds=60))
                owner.lease_recordings_for_playback([{"path": str(manifest)}], ttl_seconds=60)
                leases = owner._playback
                del owner
                self.assertFalse(cleaner._delete_recording_for_retention(active))
                self.assertFalse(cleaner._delete_recording_for_retention(manifest))
                # Wake the expiry worker after advancing the synthetic clock.
                # No API call on the retired recorder can drive cleanup.
                with leases.changed:
                    now = 161.0
                    leases.changed.notify_all()
                    self.assertTrue(leases.changed.wait_for(lambda: not leases.running, timeout=2.0))
                self.assertTrue(cleaner._delete_recording_for_retention(active))
                self.assertTrue(cleaner._delete_recording_for_retention(manifest))

    def test_manifest_validation_removes_missing_rows_from_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            present = Path(tmpdir) / "recordings" / "gate" / "main" / "present.mp4"
            missing = present.with_name("missing.mp4")
            present.parent.mkdir(parents=True)
            present.write_bytes(b"recording")
            rows = [self._row(present), {**self._row(present), "path": str(missing), "name": missing.name}]
            recorder._store_recording_rows("gate", "main", rows)

            filtered = recorder.discard_missing_recording_rows(rows)
            with recorder._index_connection() as connection:
                indexed = [
                    str(row["path"])
                    for row in connection.execute("SELECT path FROM recordings ORDER BY path")
                ]

        self.assertEqual(filtered, [rows[0]])
        self.assertEqual(indexed, [str(present)])

    def test_manifest_validation_keeps_index_when_stat_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "recordings" / "gate" / "main" / "retained.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"recording")
            rows = [self._row(clip)]
            recorder._store_recording_rows("gate", "main", rows)

            with patch(
                "survng.app.recording_process.index.path_presence",
                return_value="unknown",
            ):
                filtered = recorder.discard_missing_recording_rows(rows)
            with recorder._index_connection() as connection:
                indexed = [
                    str(row["path"])
                    for row in connection.execute("SELECT path FROM recordings")
                ]

        # Unknown presence is withheld from the playlist but must not delete
        # the index row (same contract as an offline recording volume).
        self.assertEqual(filtered, [])
        self.assertEqual(indexed, [str(clip)])

    def test_playback_retains_metadata_during_recording_volume_outage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            recorder = Recorder("ffmpeg", Path(temporary), segment_seconds=10)
            clip = recorder.recordings_dir / "gate" / "main" / "clip.mp4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"recording")
            rows = [self._row(clip)]
            recorder._store_recording_rows("gate", "main", rows)
            offline = recorder.recordings_dir.with_name("offline")
            recorder.recordings_dir.rename(offline)
            self.assertEqual(recorder.discard_missing_recording_rows(rows), [])
            with recorder._index_connection() as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM recordings").fetchone()[0], 1)
            offline.rename(recorder.recordings_dir)
            self.assertEqual(recorder.discard_missing_recording_rows(rows), rows)

    def test_rediscovery_preserves_probed_segment_timing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            recorder = Recorder("ffmpeg", Path(temporary), segment_seconds=10)
            clip = Path(temporary) / "clip.mp4"
            clip.write_bytes(b"recording")
            row = self._row(clip)
            recorder._store_recording_rows("gate", "main", [{**row, "validated": True,
                "duration_seconds": 12.5, "end_epoch": row["start_epoch"] + 12.5}])
            recorder._store_recording_rows("gate", "main", [row])
            with recorder._index_connection() as connection:
                saved = connection.execute("SELECT * FROM recordings").fetchone()
            self.assertEqual(saved["duration_seconds"], 12.5)
            self.assertEqual(saved["end_epoch"], row["start_epoch"] + 12.5)
            self.assertEqual(saved["validated"], 1)

    def test_recording_index_paths_rebase_when_storage_mount_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            old_storage = root / "systemd-media"
            new_storage = root / "docker-media"
            index_dir = root / "index"
            old_recorder = Recorder(
                "ffmpeg",
                old_storage,
                segment_seconds=10,
                index_dir=index_dir,
            )
            relative = Path("gate") / "main" / "2026-07-30" / "00" / "clip.mp4"
            old_clip = old_storage / "recordings" / relative
            old_clip.parent.mkdir(parents=True)
            old_clip.write_bytes(b"recording")
            old_recorder._store_recording_rows("gate", "main", [self._row(old_clip)])
            new_clip = new_storage / "recordings" / relative
            new_clip.parent.mkdir(parents=True)
            new_clip.write_bytes(b"recording")

            new_recorder = Recorder(
                "ffmpeg",
                new_storage,
                segment_seconds=10,
                index_dir=index_dir,
            )
            new_recorder._rebase_recording_index_paths()
            rows = new_recorder.recording_rows_between(
                "gate",
                1_783_999_999.0,
                1_784_000_011.0,
                discover_missing=False,
            )
            with new_recorder._index_connection() as connection:
                recorded_root = connection.execute(
                    "SELECT value FROM recording_index_metadata WHERE key = 'recordings_root'"
                ).fetchone()["value"]

        self.assertEqual([row["path"] for row in rows], [str(new_clip.resolve())])
        self.assertEqual(recorded_root, str(new_recorder.recordings_dir.resolve()))

    def test_recording_index_rebase_is_batched_and_handles_recordings_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "recordings-archive"
            old_storage = root / "recordings" / "systemd-media"
            new_storage = root / "docker-media"
            index_dir = root / "index"
            old_recorder = Recorder(
                "ffmpeg",
                old_storage,
                segment_seconds=10,
                index_dir=index_dir,
            )
            relatives = [
                Path("gate") / "main" / "2026-08-06" / "17" / f"clip-{index}.mp4"
                for index in range(3)
            ]
            old_paths = [old_recorder.recordings_dir / relative for relative in relatives]
            for path in old_paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"recording")
            old_recorder._store_recording_rows(
                "gate",
                "main",
                [self._row(path) for path in old_paths],
            )
            new_recorder = Recorder(
                "ffmpeg",
                new_storage,
                segment_seconds=10,
                index_dir=index_dir,
            )

            with patch("survng.app.recording_process.index.RECORDING_PATH_REBASE_BATCH_SIZE", 1):
                new_recorder._rebase_recording_index_paths()

            with new_recorder._index_connection() as connection:
                stored = {
                    str(row["path"])
                    for row in connection.execute("SELECT path FROM recordings")
                }

        self.assertEqual(
            stored,
            {str(new_recorder.recordings_dir / relative) for relative in relatives},
        )


    def test_owned_recorders_recognizes_named_ffmpeg_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            process_list = (
                " 4321 /run/survng/survng-recorder -f segment "
                f"{recorder.recordings_dir}/gate/main/%Y-%m-%d/%H/clip.mp4\n"
            )

            with patch(
                "survng.app.recording_process.recorder.subprocess.check_output",
                return_value=process_list,
            ):
                owned = recorder._owned_ffmpeg_recorders({("gate", "main")})

        self.assertEqual(owned, {("gate", "main"): [4321]})

    def test_cleanup_only_targets_outputs_in_this_installations_roots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="recorder storage ") as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir))
            second_root = Path(tmpdir) / "second" / "recordings"
            recorder.recording_roots.append(second_root)
            own = recorder.recordings_dir
            template = "%Y-%m-%d/%H/%Y%m%d-%H%M%S%z.mp4"
            paths = {
                4101: own / "gate" / "main" / template,
                4102: own / "gate" / "live" / template,
                4103: own / "gate" / template,  # legacy main output
                4104: second_root / "gate" / "main" / template,
                4201: Path(tmpdir) / "foreign" / "recordings" / "gate" / "main" / template,
                4202: own / "gate-other" / "main" / template,
                4203: Path(str(own) + "-other") / "gate" / "main" / template,
            }
            process_list = "\n".join(
                f"{pid} /run/survng/survng-recorder -f segment {output}"
                for pid, output in paths.items()
            )
            # A reference to our path in an input argument is not ownership.
            process_list += f"\n4204 ffmpeg -i {paths[4101]} -f segment {paths[4201]}"
            with (
                patch("survng.app.recording_process.recorder.subprocess.check_output", return_value=process_list),
                patch.object(recorder, "_kill_pids") as kill,
            ):
                owned = recorder._owned_ffmpeg_recorders({("gate", "main"), ("gate", "live")})
                self.assertEqual(owned, {("gate", "main"): [4101, 4104], ("gate", "live"): [4102]})
                recorder.cleanup_stale_recorders({("gate", "main")})
                kill.assert_called_once_with({4101, 4104})

    def test_stale_recorder_cleanup_terminates_processes_concurrently(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            active = 0
            maximum = 0
            lock = threading.Lock()

            def kill(_pid: int) -> None:
                nonlocal active, maximum
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                time.sleep(0.02)
                with lock:
                    active -= 1

            with (
                patch.object(
                    recorder,
                    "_owned_ffmpeg_recorders",
                    return_value={
                        ("gate", "main"): [101],
                        ("gate", "live"): [102],
                    },
                ),
                patch.object(recorder, "_kill_pid", side_effect=kill),
            ):
                recorder.cleanup_stale_recorders({("gate", "main"), ("gate", "live")})

        self.assertEqual(maximum, 2)

    def test_stale_recorder_cleanup_propagates_termination_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with (
                patch.object(
                    recorder,
                    "_owned_ffmpeg_recorders",
                    return_value={("gate", "main"): [101]},
                ),
                patch.object(
                    recorder,
                    "_kill_pid",
                    side_effect=PermissionError("not owner"),
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "failed to terminate recorder processes: 101",
                ):
                    recorder.cleanup_stale_recorders({("gate", "main")})

    def test_active_recorder_does_not_hide_last_historical_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour_dir = Path(tmpdir) / "recordings" / "front-door" / "main" / "2020-01-02" / "03"
            hour_dir.mkdir(parents=True)
            clips = [hour_dir / "20200102-030000.mp4", hour_dir / "20200102-030010.mp4"]
            for clip in clips:
                clip.write_bytes(b"x")
            process = Mock()
            process.poll.return_value = None
            recorder.processes[("front-door", "main")] = (process, Mock(), Mock())

            rows = recorder._recording_rows_for_files("front-door", "main", clips)

        self.assertEqual([row["name"] for row in rows], [clip.name for clip in clips])

    def test_recording_rows_resolve_storage_location_once_per_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = Mock()
            storage.location_id_for.return_value = "archive"
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder.media_storage = storage
            hour_dir = Path(tmpdir) / "recordings" / "front-door" / "main" / "2020-01-02" / "03"
            hour_dir.mkdir(parents=True)
            clips = [hour_dir / f"20200102-0300{second:02d}.mp4" for second in (0, 10, 20)]
            for clip in clips:
                clip.write_bytes(b"x")
            linked = hour_dir / "20200102-030030.mp4"
            linked.symlink_to(clips[0])

            rows = recorder._recording_rows_for_files("front-door", "main", [*clips, linked])

        self.assertEqual([row["location_id"] for row in rows], ["archive"] * 4)
        self.assertEqual(
            [call.args[0] for call in storage.location_id_for.call_args_list],
            [clips[0], linked],
        )

    def test_active_recorder_hides_segment_started_before_hour_rollover_until_finalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now_epoch = time.time()
            clip_start = now_epoch - 1
            previous_hour = datetime.fromtimestamp(now_epoch - 3600)
            hour_dir = (
                Path(tmpdir) / "recordings" / "front-door" / "live"
                / previous_hour.strftime("%Y-%m-%d") / previous_hour.strftime("%H")
            )
            hour_dir.mkdir(parents=True)
            clip = hour_dir / datetime.fromtimestamp(clip_start).strftime("%Y%m%d-%H%M%S.mp4")
            clip.write_bytes(b"still growing")
            process = Mock()
            process.poll.return_value = None
            recorder.processes[("front-door", "live")] = (process, Mock(), Mock())

            with patch("survng.app.recording_process.index.time.time", return_value=now_epoch):
                rows = recorder._recording_rows_for_files("front-door", "live", [clip])

        self.assertEqual(rows, [])

    def test_recording_availability_merges_segments_but_preserves_gaps(self) -> None:
        rows = [
            {"start_epoch": 100.0, "end_epoch": 110.0},
            {"start_epoch": 110.1, "end_epoch": 120.0},
            {"start_epoch": 140.0, "end_epoch": 150.0},
        ]

        ranges = Recorder._merge_availability_rows(rows, 105.0, 145.0)

        self.assertEqual(ranges, [
            {
                "start_epoch": 105.0,
                "end_epoch": 120.0,
                "duration_seconds": 15.0,
                "segment_count": 2,
            },
            {
                "start_epoch": 140.0,
                "end_epoch": 145.0,
                "duration_seconds": 5.0,
                "segment_count": 1,
            },
        ])

    def test_recording_availability_returns_compact_index_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            rows = []
            for index, start_epoch in enumerate((1_784_000_000.0, 1_784_000_012.0, 1_784_000_040.0)):
                clip = Path(tmpdir) / f"clip-{index}.mp4"
                clip.write_bytes(b"x" * 2048)
                rows.append(self._row(clip, start_epoch=start_epoch))
            recorder._store_recording_rows("front-door", "main", rows)

            availability = recorder.recording_availability_between(
                "front-door",
                1_784_000_000.0,
                1_784_000_060.0,
            )

        self.assertEqual(availability["segment_count"], 3)
        self.assertEqual(len(availability["ranges"]), 2)
        self.assertEqual(availability["ranges"][0]["segment_count"], 2)
        self.assertEqual(availability["ranges"][1]["segment_count"], 1)
        self.assertNotIn("path", availability["ranges"][0])

    def test_known_short_media_bounds_recording_availability_and_epoch_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            first = Path(tmpdir) / "first.mp4"
            second = Path(tmpdir) / "second.mp4"
            for clip in (first, second):
                clip.write_bytes(b"x" * 2048)
            recorder._store_recording_rows(
                "front-door",
                "main",
                [
                    self._row(first, start_epoch=1_784_000_000.0),
                    self._row(second, start_epoch=1_784_000_015.0),
                ],
            )
            with recorder._index_connection() as connection:
                connection.executemany(
                    "UPDATE recordings SET playback_duration_seconds = ? WHERE path = ?",
                    ((2, str(first)), (20, str(second))),
                )

            availability = recorder.recording_availability_between(
                "front-door",
                1_784_000_000.0,
                1_784_000_030.0,
                discover_missing=False,
            )
            rows_after_media = recorder.recording_rows_between(
                "front-door",
                1_784_000_005.0,
                1_784_000_006.0,
                discover_missing=False,
            )
            recording_after_media = recorder.recording_at(
                "front-door",
                1_784_000_005.0,
            )
            with recorder._index_connection() as connection:
                retained = connection.execute(
                    "SELECT COUNT(*) FROM recordings WHERE path = ?",
                    (str(first),),
                ).fetchone()[0]

        self.assertEqual(
            availability["ranges"],
            [
                {
                    "start_epoch": 1_784_000_000.0,
                    "end_epoch": 1_784_000_002.0,
                    "duration_seconds": 2.0,
                    "segment_count": 1,
                },
                {
                    "start_epoch": 1_784_000_015.0,
                    "end_epoch": 1_784_000_025.0,
                    "duration_seconds": 10.0,
                    "segment_count": 1,
                },
            ],
        )
        self.assertEqual(rows_after_media, [])
        self.assertIsNone(recording_after_media)
        self.assertEqual(retained, 1)

    def test_index_only_availability_does_not_touch_recording_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "clip.mp4"
            clip.write_bytes(b"x" * 2048)
            recorder._store_recording_rows(
                "front-door",
                "main",
                [self._row(clip, start_epoch=1_784_000_000.0)],
            )

            with patch.object(Path, "is_file", side_effect=AssertionError("filesystem accessed")):
                availability = recorder.recording_availability_between(
                    "front-door",
                    1_784_000_000.0,
                    1_784_000_020.0,
                    discover_missing=False,
                )

        self.assertEqual(availability["segment_count"], 1)

    def test_grid_availability_reads_all_cameras_and_sources_in_one_index_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            front_main = Path(tmpdir) / "front-main.mp4"
            front_live = Path(tmpdir) / "front-live.mp4"
            gate_live = Path(tmpdir) / "gate-live.mp4"
            for path in (front_main, front_live, gate_live):
                path.write_bytes(b"x" * 2048)
            recorder._store_recording_rows(
                "front-door", "main", [self._row(front_main, start_epoch=1_784_000_000.0)],
            )
            recorder._store_recording_rows(
                "front-door", "live", [self._row(front_live, start_epoch=1_784_000_010.0)],
            )
            recorder._store_recording_rows(
                "gate", "live", [self._row(gate_live, start_epoch=1_784_000_020.0)],
            )

            availability = recorder.recording_grid_availability_between(
                ["front-door", "gate", "missing"],
                1_784_000_000.0,
                1_784_000_040.0,
            )

        self.assertEqual(availability["front-door"]["main"]["segment_count"], 1)
        self.assertEqual(availability["front-door"]["live"]["segment_count"], 1)
        self.assertEqual(availability["gate"]["live"]["segment_count"], 1)
        self.assertEqual(availability["gate"]["main"]["segment_count"], 0)
        self.assertEqual(availability["missing"]["live"]["ranges"], [])

    def test_grid_availability_does_not_scan_history_for_live_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = int(time.time())
            first = now - 120_000
            with recorder._index_connection() as connection:
                connection.executemany(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, "
                    "modified_at, start_epoch, duration_seconds, end_epoch) "
                    "VALUES (?, 'gate', 'main', 'clip', 2048, 0, ?, 10, ?)",
                    ((str(start), start, start + 10) for start in range(first, now, 10)),
                )

            # The most recent and oldest minutes should each cost a small
            # range lookup. Scanning all 12,000 segments takes > 80k VM steps.
            for start, end, budget in (
                (now - 60, now, 10_000),
                (first, first + 60, 10_000),
                (now - 7000, now, 60_000),
            ):
                with self.subTest(start=start):
                    steps = 0

                    def progress():
                        nonlocal steps
                        steps += 100
                        return 0

                    connection = recorder._index_connection()
                    connection.set_progress_handler(progress, 100)
                    with patch.object(recorder, "_index_connection", return_value=connection):
                        grid = recorder.recording_grid_availability_between(["gate"], start, end)
                    self.assertEqual(grid["gate"]["main"]["segment_count"], (end - start) // 10)
                    self.assertLess(steps, budget)

    def test_live_grid_keeps_long_overlaps_and_matches_legacy_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = int(time.time())
            with recorder._index_connection() as connection:
                connection.executemany(
                    "INSERT INTO recordings(path, camera_id, source, name, size_bytes, "
                    "modified_at, start_epoch, duration_seconds, end_epoch, playback_duration_seconds) "
                    "VALUES (?, ?, ?, 'clip', 2048, 0, ?, ?, ?, ?)",
                    [
                        ("long", "gate", "main", now - 7200, 7150, now - 50, None),
                        ("normal", "gate", "main", now - 30, 10, now - 20, None),
                        ("short", "gate", "live", now - 65, 10, now - 55, 2),
                        ("overlap", "yard", "live", now - 3, 10, now + 7, None),
                        ("end", "gate", "main", now, 10, now + 10, None),
                    ],
                )
            cameras = ["gate", "yard", "gate"]
            live = recorder.recording_grid_availability_between(cameras, now - 60, now)
            self.assertEqual(live["gate"]["main"]["segment_count"], 2)
            self.assertEqual(live["gate"]["main"]["ranges"][0]["start_epoch"], now - 60)
            self.assertEqual(live["gate"]["live"]["segment_count"], 0)
            self.assertEqual(live["yard"]["live"]["ranges"][0]["end_epoch"], now)
            with recorder._index_connection() as connection:
                connection.execute("DROP INDEX recordings_retention_totals")
            self.assertEqual(recorder.recording_grid_availability_between(cameras, now - 60, now), live)

    def test_grid_availability_bounds_short_restart_tail_to_playable_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            first = Path(tmpdir) / "first.mp4"
            second = Path(tmpdir) / "second.mp4"
            for clip in (first, second):
                clip.write_bytes(b"x" * 2048)
            recorder._store_recording_rows(
                "front-door",
                "main",
                [
                    self._row(first, start_epoch=1_784_000_000.0),
                    self._row(second, start_epoch=1_784_000_015.0),
                ],
            )
            with recorder._index_connection() as connection:
                connection.execute(
                    "UPDATE recordings SET playback_duration_seconds = 2 WHERE path = ?",
                    (str(first),),
                )

            availability = recorder.recording_grid_availability_between(
                ["front-door"],
                1_784_000_000.0,
                1_784_000_030.0,
            )

        self.assertEqual(
            availability["front-door"]["main"]["ranges"],
            [
                {
                    "start_epoch": 1_784_000_000.0,
                    "end_epoch": 1_784_000_002.0,
                    "duration_seconds": 2.0,
                    "segment_count": 1,
                },
                {
                    "start_epoch": 1_784_000_015.0,
                    "end_epoch": 1_784_000_025.0,
                    "duration_seconds": 10.0,
                    "segment_count": 1,
                },
            ],
        )

    def test_refresh_recording_edge_indexes_only_completed_recent_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = datetime.now()
            hour_dir = (
                Path(tmpdir) / "recordings" / "front-door" / "main"
                / now.strftime("%Y-%m-%d") / now.strftime("%H")
            )
            hour_dir.mkdir(parents=True)
            starts = [now.timestamp() - 40, now.timestamp() - 20, now.timestamp() - 10]
            for start_epoch in starts:
                clip = hour_dir / datetime.fromtimestamp(start_epoch).strftime("%Y%m%d-%H%M%S.mp4")
                clip.write_bytes(b"x" * 2048)
            process = Mock()
            process.poll.return_value = None
            recorder.processes[("front-door", "main")] = (process, Mock(), Mock())

            indexed = recorder.refresh_recording_edge(
                "front-door",
                "main",
                now.timestamp() - 20,
            )
            availability = recorder.recording_availability_between(
                "front-door",
                now.timestamp() - 30,
                now.timestamp(),
            )

        self.assertEqual(indexed, 1)
        self.assertEqual(availability["segment_count"], 1)
        self.assertLessEqual(availability["ranges"][0]["end_epoch"], starts[-1])

    def test_index_discovery_does_not_require_writable_media_location(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = root / "media"
            media.mkdir()
            registry = MediaStorageRegistry(root / "metadata", MediaStorageConfig(locations=[
                MediaStorageLocationConfig(
                    id="primary",
                    path=str(media),
                    roles=["recordings"],
                    reserve_percent=0,
                ),
            ]))
            recorder = Recorder("ffmpeg", root / "metadata", media_storage=registry)
            now = datetime.now()
            hour_dir = (
                media / "recordings" / "new-camera" / "main"
                / now.strftime("%Y-%m-%d") / now.strftime("%H")
            )
            hour_dir.mkdir(parents=True)
            clip = hour_dir / datetime.fromtimestamp(now.timestamp() - 20).strftime(
                "%Y%m%d-%H%M%S.mp4"
            )
            clip.write_bytes(b"x" * 2048)
            self._age_file(clip, 30)
            camera = CameraConfig(id="new-camera", name="New", stream_url="rtsp://cam")

            def refuse_writable(*_args, **_kwargs):
                raise OSError("no writable media location supports recordings (primary: directory is full)")

            with patch.object(registry, "choose", side_effect=refuse_writable):
                recorder.refresh_recording_index(
                    {camera.id: camera},
                    full=False,
                    run_maintenance=False,
                )
                indexed = recorder.refresh_recording_edge(
                    camera.id,
                    "main",
                    now.timestamp() - 10,
                )

            rows = recorder.recording_rows(camera.id, limit=10)
            self.assertGreaterEqual(indexed, 1)
            self.assertEqual({row["path"] for row in rows}, {str(clip)})

    def test_index_exception_logs_are_rate_limited(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with patch("survng.app.recording_process.index.LOGGER") as logger:
                recorder._log_index_exception(
                    "edge:new-camera:main",
                    "Near-live recording index discovery failed for %s/%s",
                    "new-camera",
                    "main",
                )
                recorder._log_index_exception(
                    "edge:new-camera:main",
                    "Near-live recording index discovery failed for %s/%s",
                    "new-camera",
                    "main",
                )

        logger.exception.assert_called_once()
        logger.debug.assert_called_once()

    def test_first_index_exception_is_logged_shortly_after_boot(self) -> None:
        # time.monotonic() counts from boot on Linux; "never logged" must not
        # be treated as monotonic time 0, or the first error within 60 s of
        # boot is demoted to DEBUG.
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with patch(
                "survng.app.recording_process.index.time.monotonic",
                side_effect=[5.0, 6.0],
            ), patch("survng.app.recording_process.index.LOGGER") as logger:
                for _ in range(2):
                    recorder._log_index_exception(
                        "edge:new-camera:main",
                        "Near-live recording index discovery failed for %s/%s",
                        "new-camera",
                        "main",
                    )

        logger.exception.assert_called_once()
        logger.debug.assert_called_once()

    def test_index_loop_starts_with_recent_discovery_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            recorder._index_stop.set()
            with patch.object(recorder, "refresh_recording_index") as refresh:
                recorder._recording_index_loop({})

        refresh.assert_called_once_with({}, full=False, run_maintenance=False)

    def test_start_indexer_restores_missing_maintenance_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            index_thread = Mock(name="existing-index-thread")
            index_thread.is_alive.return_value = True
            recorder._index_thread = index_thread
            maintenance_thread = Mock(name="replacement-maintenance-thread")
            with patch(
                "survng.app.recording_process.index.threading.Thread",
                return_value=maintenance_thread,
            ) as thread_factory:
                recorder.start_indexer([])

        thread_factory.assert_called_once()
        self.assertEqual(
            thread_factory.call_args.kwargs["name"],
            "recording-index-maintenance",
        )
        maintenance_thread.start.assert_called_once_with()

    def test_index_loop_services_requested_near_live_refresh_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            event_epoch = time.time()
            recorder.request_recording_edge_refresh("gate", "main", event_epoch)

            def stop_after_refresh(*_args) -> int:
                recorder._index_stop.set()
                return 1

            with (
                patch.object(recorder, "refresh_recording_index") as refresh_index,
                patch.object(
                    recorder,
                    "refresh_recording_edge",
                    side_effect=stop_after_refresh,
                ) as refresh_edge,
            ):
                recorder._recording_index_loop({})

        refresh_index.assert_called_once_with({}, full=False, run_maintenance=False)
        refresh_edge.assert_called_once_with("gate", "main", event_epoch)

    def test_index_loop_releases_readers_waiting_for_a_requested_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            self.assertEqual(recorder.recording_edge_refresh_ticket("gate"), 0)
            recorder.request_recording_edge_refresh("gate", "main", time.time())
            ticket = recorder.recording_edge_refresh_ticket("gate")
            self.assertEqual(ticket, 1)
            self.assertFalse(recorder.wait_for_recording_edge_refresh("gate", ticket, 0.01))
            released: list[tuple[bool, float]] = []

            def reader() -> None:
                started = time.monotonic()
                done = recorder.wait_for_recording_edge_refresh("gate", ticket, 5.0)
                released.append((done, time.monotonic() - started))

            waiter = threading.Thread(target=reader)
            waiter.start()

            def failing_refresh(*_args) -> int:
                recorder._index_stop.set()
                raise OSError("media location offline")

            with (
                patch.object(recorder, "refresh_recording_index"),
                patch.object(recorder, "refresh_recording_edge", side_effect=failing_refresh),
                patch.object(recorder, "_log_index_exception"),
            ):
                recorder._recording_index_loop({})
            waiter.join(5.0)

            # A failed discovery ends the wait too: the reader retries normally.
            self.assertEqual(len(released), 1)
            self.assertTrue(released[0][0])
            self.assertLess(released[0][1], 2.0)
            # Another camera's discovery does not release this one.
            recorder.request_recording_edge_refresh("door", "main", time.time())
            self.assertFalse(recorder.wait_for_recording_edge_refresh(
                "door", recorder.recording_edge_refresh_ticket("door"), 0.01,
            ))

    def test_a_discovery_already_running_does_not_release_a_later_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            key = ("gate", "main")
            # A timeline page asked first; its discovery is listing the directory.
            recorder.request_recording_edge_refresh("gate", "main", 100.0)
            self.assertEqual(recorder._take_recording_edge_refreshes(), {key: 100.0})
            # Refinement misses a segment that closed after that listing began.
            recorder.request_recording_edge_refresh("gate", "main", 110.0)
            ticket = recorder.recording_edge_refresh_ticket("gate")

            recorder._finish_recording_edge_refresh(key)
            self.assertFalse(recorder.wait_for_recording_edge_refresh("gate", ticket, 0.01))

            self.assertEqual(recorder._take_recording_edge_refreshes(), {key: 110.0})
            recorder._finish_recording_edge_refresh(key)
            self.assertTrue(recorder.wait_for_recording_edge_refresh("gate", ticket, 0.01))

    def test_a_reread_after_discovery_does_not_request_another(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = time.time()
            self.assertIsNone(recorder.recording_at("gate", now, request_refresh=False))
            self.assertEqual(recorder._take_recording_edge_refreshes(), {})
            self.assertIsNone(recorder.recording_at("gate", now))
            self.assertEqual(list(recorder._take_recording_edge_refreshes()), [("gate", "main")])

    def test_recent_index_discovery_defers_media_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = datetime.now()
            hour_dir = (
                Path(tmpdir) / "recordings" / "front-door" / "main"
                / now.strftime("%Y-%m-%d") / now.strftime("%H")
            )
            hour_dir.mkdir(parents=True)
            clip = hour_dir / now.strftime("%Y%m%d-%H%M%S.mp4")
            clip.write_bytes(b"x" * 2048)
            camera = Mock(id="front-door", record=True, record_sub=False, live_stream_url="", recording_fragmented=False)

            with patch.object(recorder, "_probe_recording") as probe:
                recorder.refresh_recording_index(
                    {camera.id: camera},
                    full=False,
                    run_maintenance=False,
                )
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT path, validated FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        probe.assert_not_called()
        self.assertEqual(indexed["path"], str(clip))
        self.assertEqual(indexed["validated"], 0)

    def test_recent_index_discovery_does_not_probe_healthy_recorder_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = datetime.now()
            hour_dir = (
                Path(tmpdir) / "recordings" / "front-door" / "main"
                / now.strftime("%Y-%m-%d") / now.strftime("%H")
            )
            hour_dir.mkdir(parents=True)
            clips = []
            for offset in (30, 20, 10):
                clip = hour_dir / datetime.fromtimestamp(
                    now.timestamp() - offset
                ).strftime("%Y%m%d-%H%M%S.mp4")
                clip.write_bytes(b"x" * 2048)
                clips.append(clip)
            camera = Mock(id="front-door", record=True, record_sub=False, live_stream_url="", recording_fragmented=False)

            with (
                patch.object(recorder, "queue_recording_validation") as queue_validation,
                patch.object(recorder, "_probe_recording") as probe,
            ):
                recorder.refresh_recording_index(
                    {camera.id: camera},
                    full=False,
                    run_maintenance=False,
                )

        queue_validation.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(recorder._validation_pending_set, set())

    def test_source_reconciliation_discovers_history_and_prunes_stale_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour_dir = Path(tmpdir) / "recordings" / "front-door" / "main" / "2026-01-02" / "03"
            hour_dir.mkdir(parents=True)
            clips = [
                hour_dir / "20260102-030000.mp4",
                hour_dir / "20260102-030010.mp4",
            ]
            for clip in clips:
                clip.write_bytes(b"x" * 2048)
            stale = Path(tmpdir) / "stale.mp4"
            stale.write_bytes(b"stale")
            recorder._store_recording_rows("front-door", "main", [self._row(stale)])
            stale.unlink()

            recorder._reconcile_recording_source("front-door", "main")
            with recorder._index_connection() as connection:
                paths = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT path FROM recordings WHERE camera_id = ? AND source = ?",
                        ("front-door", "main"),
                    )
                }

        self.assertEqual(paths, {str(clip) for clip in clips})

    def test_incremental_pruner_removes_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "retained.mp4"
            clip.write_bytes(b"recording")
            recorder._store_recording_rows("front-door", "main", [self._row(clip)])
            clip.unlink()

            removed = recorder._prune_missing_index_rows()

        self.assertEqual(removed, 1)

    def test_full_health_does_not_mark_rows_added_during_storage_walk_as_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            new_segment = Path(tmpdir) / "new-segment.mp4"
            new_segment.write_bytes(b"recording")

            def discover(**_kwargs):
                recorder._store_recording_rows(
                    "front-door",
                    "main",
                    [self._row(new_segment, 200.0)],
                )
                # Simulate a directory that the long walk visited before this
                # segment was finalized and indexed.
                return {}

            with patch.object(recorder, "_recording_files_by_source", side_effect=discover):
                health = recorder.storage_index_health(full=True)

        self.assertEqual(health["missing_index_files"], [])

    def test_full_health_revalidates_before_treating_undiscovered_rows_as_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour = Path(tmpdir) / "recordings" / "gate" / "main" / "2026-01-01" / "00"
            hour.mkdir(parents=True)
            present = hour / "20260101-000000.mp4"
            present.write_bytes(b"segment")
            self._age_file(present, 120)
            recorder._store_recording_rows(
                "gate",
                "main",
                recorder._recording_rows_for_files("gate", "main", [present]),
            )

            with patch.object(recorder, "_recording_files_by_source", return_value={}):
                health = recorder.storage_index_health(full=True)
                repairs = recorder.reconcile_storage_index(full=True, health=health)

            with recorder._index_connection() as connection:
                remaining = {
                    str(row[0]) for row in connection.execute("SELECT path FROM recordings")
                }

        self.assertEqual(health["missing_index_files"], [])
        self.assertEqual(health["index_rows_retained_present"], 1)
        self.assertEqual(repairs["stale_index_rows_removed"], 0)
        self.assertEqual(remaining, {str(present)})

    def test_quick_health_does_not_mark_discovered_paths_stale_on_probe_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now = datetime.now()
            hour = (
                Path(tmpdir)
                / "recordings"
                / "gate"
                / "main"
                / now.strftime("%Y-%m-%d")
                / now.strftime("%H")
            )
            hour.mkdir(parents=True)
            clip = hour / f"{now.strftime('%Y%m%d-%H%M%S')}.mp4"
            clip.write_bytes(b"segment")
            self._age_file(clip, 120)
            recorder._store_recording_rows(
                "gate",
                "main",
                recorder._recording_rows_for_files("gate", "main", [clip]),
            )

            def fail_presence(path):
                if Path(path) == clip:
                    return "unknown"
                from survng.app.media_storage import path_presence as real_presence
                return real_presence(path)

            with patch("survng.app.recording_process.index.path_presence", side_effect=fail_presence):
                health = recorder.storage_index_health(full=False)
                repairs = recorder.reconcile_storage_index(full=False, health=health)

            with recorder._index_connection() as connection:
                remaining = {
                    str(row[0]) for row in connection.execute("SELECT path FROM recordings")
                }

        self.assertEqual(health["missing_index_files"], [])
        self.assertEqual(repairs["stale_index_rows_removed"], 0)
        self.assertEqual(remaining, {str(clip)})

    def test_reconcile_never_deletes_paths_from_same_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            hour = Path(tmpdir) / "recordings" / "gate" / "main" / "2026-01-01" / "00"
            hour.mkdir(parents=True)
            clip = hour / "20260101-000000.mp4"
            clip.write_bytes(b"segment")
            self._age_file(clip, 120)
            rows = recorder._recording_rows_for_files("gate", "main", [clip])
            recorder._store_recording_rows("gate", "main", rows)
            health = {
                "files_by_source": {("gate", "main"): [clip]},
                "unindexed_files": [],
                "missing_index_files": [str(clip)],
                "indexed_recordings": 1,
            }

            repairs = recorder.reconcile_storage_index(full=True, health=health)

            with recorder._index_connection() as connection:
                remaining = {
                    str(row[0]) for row in connection.execute("SELECT path FROM recordings")
                }

        self.assertEqual(repairs["stale_index_rows_removed"], 0)
        self.assertEqual(remaining, {str(clip)})

    def test_prune_ignores_transient_stat_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "retained.mp4"
            clip.write_bytes(b"recording")
            recorder._store_recording_rows("front-door", "main", [self._row(clip)])

            with patch(
                "survng.app.recording_process.index.path_presence",
                return_value="unknown",
            ):
                removed = recorder._prune_missing_index_rows()

            with recorder._index_connection() as connection:
                remaining = connection.execute("SELECT count(*) FROM recordings").fetchone()[0]

        self.assertEqual(removed, 0)
        self.assertEqual(remaining, 1)

    def test_index_can_be_stored_outside_recording_storage(self) -> None:
        with tempfile.TemporaryDirectory() as storage, tempfile.TemporaryDirectory() as index:
            recorder = Recorder(
                "ffmpeg",
                Path(storage),
                segment_seconds=10,
                index_dir=Path(index),
            )

            self.assertEqual(recorder.recordings_dir, Path(storage) / "recordings")
            self.assertEqual(recorder.index_path, Path(index) / "recordings.sqlite3")
            self.assertTrue(recorder.index_path.is_file())

    def test_motion_history_runs_after_index_work_and_stops_with_the_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            calls = []
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10,
                                prepare_motion_history=lambda stopping: calls.append("history") or 0)
            with (
                patch.object(recorder, "_resume_final_index"),
                patch.object(recorder, "_drain_segment_timings"),
                patch.object(recorder, "_validate_index_batch"),
                patch.object(recorder, "_backfill_stream_fingerprints",
                             side_effect=lambda **_: calls.append("recordings")),
                patch.object(recorder._index_stop, "wait", side_effect=[False, True]),
            ):
                recorder._recording_index_maintenance_loop({})
            self.assertEqual(calls, ["recordings", "history"])
            recorder._index_stop.set()
            recorder._recording_index_maintenance_loop({})
            self.assertEqual(calls, ["recordings", "history"])

    def test_periodic_maintenance_does_not_run_full_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            with (
                patch.object(recorder, "_prune_missing_index_rows") as prune,
                patch.object(
                    recorder,
                    "_validate_index_batch",
                    side_effect=lambda limit: recorder._index_stop.set(),
                ) as validate,
                patch.object(recorder, "_backfill_stream_fingerprints"),
                patch.object(recorder, "_reconcile_recording_source") as reconcile,
                patch.object(recorder._index_stop, "wait", return_value=False),
            ):
                recorder._recording_index_maintenance_loop({})

        prune.assert_not_called()
        validate.assert_called_once_with(limit=20)
        reconcile.assert_not_called()

    def test_validation_batch_checks_unvalidated_startup_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "startup.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            row = self._row(clip)
            recorder._store_recording_rows("front-door", "main", [row])
            recorder.queue_recording_validation([row])

            with patch.object(recorder, "_probe_recording", return_value=(9.5, "")) as probe:
                validated = recorder._validate_index_batch()
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT duration_seconds, end_epoch, playable, validated FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(validated, 1)
        probe.assert_called_once_with(clip)
        self.assertEqual(indexed["duration_seconds"], 9.5)
        self.assertEqual(indexed["playable"], 1)
        self.assertEqual(indexed["validated"], 1)

    def test_validation_defers_a_segment_until_ffmpeg_can_finalize_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            now_epoch = time.time()
            clip = Path(tmpdir) / datetime.fromtimestamp(now_epoch - 1).strftime("%Y%m%d-%H%M%S.mp4")
            clip.write_bytes(b"unfinished mp4")
            row = self._row(clip, start_epoch=now_epoch - 1)
            recorder._store_recording_rows("front-door", "main", [row])
            recorder.queue_recording_validation([row])

            with (
                patch("survng.app.recording_process.index.time.time", return_value=now_epoch),
                patch.object(recorder, "_probe_recording") as probe,
            ):
                validated = recorder._validate_index_batch(limit=1)
            with recorder._index_connection() as connection:
                deferred = dict(connection.execute(
                    "SELECT playable, validated, health_error FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())
            deferred_queued = str(clip) in recorder._validation_pending_set

            old_epoch = now_epoch - 30
            os.utime(clip, (old_epoch, old_epoch))
            with (
                patch("survng.app.recording_process.index.time.time", return_value=now_epoch + 15),
                patch.object(recorder, "_probe_recording", return_value=(10.0, "")) as retry_probe,
            ):
                retried = recorder._validate_index_batch(limit=1)
            with recorder._index_connection() as connection:
                restored = dict(connection.execute(
                    "SELECT playable, validated, health_error FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(validated, 0)
        probe.assert_not_called()
        self.assertEqual(deferred["playable"], 1)
        self.assertEqual(deferred["validated"], 0)
        self.assertEqual(deferred["health_error"], "")
        self.assertTrue(deferred_queued)
        self.assertEqual(retried, 1)
        retry_probe.assert_called_once_with(clip)
        self.assertEqual(restored["playable"], 1)
        self.assertEqual(restored["validated"], 1)
        self.assertEqual(restored["health_error"], "")

    def test_transient_playback_failure_is_revalidated_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "recoverable.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            row = self._row(clip)
            row["validated"] = True
            recorder._store_recording_rows("front-door", "main", [row])

            recorder.schedule_revalidation(clip, "temporary remux failure")
            with patch.object(recorder, "_probe_recording", return_value=(9.75, "")):
                recorder._validate_index_batch(limit=1)
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT playable, validated, health_error FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(indexed["playable"], 1)
        self.assertEqual(indexed["validated"], 1)
        self.assertEqual(indexed["health_error"], "")

    def test_validation_and_fingerprint_keep_rows_when_stat_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "retained.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            row = self._row(clip)
            recorder._store_recording_rows("front-door", "main", [row])
            recorder.queue_recording_validation([row])
            recorder.queue_stream_fingerprints([row])

            with (
                patch(
                    "survng.app.recording_process.index.path_presence",
                    return_value="unknown",
                ),
                patch.object(recorder, "_probe_recording") as probe,
                patch("survng.app.recording_process.index.mp4_stream_fingerprint") as fingerprint,
            ):
                validated = recorder._validate_index_batch(limit=1)
                fingerprinted = recorder._backfill_stream_fingerprints(limit=1)
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT playable, validated, fingerprint_checked FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(validated, 0)
        self.assertEqual(fingerprinted, 0)
        probe.assert_not_called()
        fingerprint.assert_not_called()
        self.assertEqual(indexed["playable"], 1)
        self.assertEqual(indexed["validated"], 0)
        self.assertEqual(indexed["fingerprint_checked"], 0)
        self.assertIn(str(clip), recorder._validation_pending_set)
        self.assertIn(str(clip), recorder._fingerprint_pending_set)

    def test_fingerprint_backfill_is_independent_of_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "already-validated.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            row = self._row(clip)
            row["validated"] = True
            recorder._store_recording_rows("front-door", "main", [row])
            recorder.queue_stream_fingerprints(recorder.recording_rows_between(
                "front-door",
                row["start_epoch"] - 1,
                row["end_epoch"] + 1,
            ))

            with patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("stream-v1", 9.75)):
                updated = recorder._backfill_stream_fingerprints(limit=1)
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT stream_fingerprint, fingerprint_checked, validated FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(updated, 1)
        self.assertEqual(indexed["stream_fingerprint"], "stream-v1")
        self.assertEqual(indexed["fingerprint_checked"], 1)
        self.assertEqual(indexed["validated"], 1)

    def test_background_validation_ignores_unqueued_historical_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "unqueued.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            recorder._store_recording_rows("front-door", "main", [self._row(clip)])

            with patch.object(recorder, "_probe_recording") as probe:
                validated = recorder._validate_index_batch(limit=1)

        self.assertEqual(validated, 0)
        probe.assert_not_called()

    def test_manual_maintenance_discovers_unqueued_validation_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "unqueued.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            row = self._row(clip)
            recorder._store_recording_rows("front-door", "main", [row])

            with (
                patch.object(recorder, "_probe_recording", return_value=(9.0, "")),
                patch("survng.app.recording_process.index.mp4_stream_fingerprint", return_value="stream-v2"),
                patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("stream-v2", 8.9)),
            ):
                self.assertEqual(
                    recorder._validate_index_batch(limit=1, discover_unqueued=True),
                    1,
                )
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT validated, fingerprint_checked, stream_fingerprint FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(indexed["validated"], 1)
        self.assertEqual(indexed["fingerprint_checked"], 1)
        self.assertEqual(indexed["stream_fingerprint"], "stream-v2")

    def test_background_fingerprinting_ignores_unqueued_historical_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "fingerprint.mp4"
            clip.write_bytes(b"recording")
            row = self._row(clip)
            row["validated"] = True
            recorder._store_recording_rows("front-door", "main", [row])

            with patch("survng.app.recording_process.index.mp4_stream_fingerprint") as fingerprint:
                updated = recorder._backfill_stream_fingerprints(limit=1)

        self.assertEqual(updated, 0)
        fingerprint.assert_not_called()

    def test_manual_maintenance_discovers_unqueued_fingerprint_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = Recorder("ffmpeg", Path(tmpdir), segment_seconds=10)
            clip = Path(tmpdir) / "fingerprint.mp4"
            clip.write_bytes(b"recording")
            self._age_file(clip)
            row = self._row(clip)
            row["validated"] = True
            recorder._store_recording_rows("front-door", "main", [row])

            with patch("survng.app.recording_process.index.mp4_playback_metadata", return_value=("stream-v3", 9.75)):
                self.assertEqual(
                    recorder._backfill_stream_fingerprints(
                        limit=1,
                        discover_unqueued=True,
                    ),
                    1,
                )
            with recorder._index_connection() as connection:
                indexed = dict(connection.execute(
                    "SELECT validated, fingerprint_checked, stream_fingerprint FROM recordings WHERE path = ?",
                    (str(clip),),
                ).fetchone())

        self.assertEqual(indexed["validated"], 1)
        self.assertEqual(indexed["fingerprint_checked"], 1)
        self.assertEqual(indexed["stream_fingerprint"], "stream-v3")


if __name__ == "__main__":
    unittest.main()
