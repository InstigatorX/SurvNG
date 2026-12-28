from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import struct
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from survng.app import main
from survng.app.media_sessions import MediaResourceClass
from survng.app.incident_presenter import _event_row, _incident_row, _recording_grid_incident_payload
from survng.app.recording_mp4 import offset_fmp4_timestamps
from survng.app.recording_process.recorder import Recorder
from survng.app.recording_routes import (
    MediaExportBatchRequest,
    MediaExportMetadataRequest,
    MediaExportProtectionRequest,
    MediaExportRequest,
)


class RecordingApiTest(unittest.TestCase):
    _first_cut = "19700101-000140.000000+0000-" + "a" * 32 + "-000000000.mp4"

    def test_corrected_wall_clock_invalidates_exact_preview_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / self._first_cut.replace("-000000000.mp4", "-000000001.mp4")
            source.write_bytes(b"fixture")
            manager = SimpleNamespace(database_dir=root, recorder=SimpleNamespace(recordings_dir=root))
            runtime = main._recording_media_runtime

            def create_preview(command, **kwargs):
                Path(command[-1]).write_bytes(b"jpeg")
                return SimpleNamespace(returncode=0, stderr=b"[showinfo@preview] pts_time:0.000\n")

            with (
                patch("survng.app.recording_media_runtime.subprocess.run", side_effect=create_preview),
                patch.object(runtime, "_maintain_recording_preview_cache"),
            ):
                for start in [100.0, 102.0]:
                    row = dict(path=str(source), start_epoch=start, end_epoch=start + 10)
                    preview = runtime._recording_preview_path(row, start + 1, exact=True, active_manager=manager)
                    metadata = json.loads(preview.with_suffix(".json").read_text())
                    self.assertEqual(metadata["actual_epoch"], start + 1)

    def test_first_cut_concat_stops_between_probes(self):
        from survng.app.media_exports import MediaExportManager

        exports = object.__new__(MediaExportManager)
        exports._ffmpeg_path = lambda: "ffmpeg"
        exports._stop = threading.Event()

        for action in ["shutdown", "cancel"]:
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                cancel = threading.Event()
                exports._stop.clear()
                row = dict(path=str(root / self._first_cut), start_epoch=100.8, duration_seconds=3)

                def stop(*args, **kwargs):
                    (exports._stop if action == "shutdown" else cancel).set()
                    return SimpleNamespace(stdout=b"0.0")

                with patch("survng.app.recording_media.subprocess.run", side_effect=stop) as probe:
                    with self.assertRaises(InterruptedError):
                        exports._write_concat([row, row], root / "clip.ffconcat", cancel=cancel)
                    probe.assert_called_once()

    def test_first_cut_preview_has_one_precise_seek_and_cache_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / self._first_cut
            source.write_bytes(b"fixture")
            manager = SimpleNamespace(database_dir=root, recorder=SimpleNamespace(recordings_dir=root))
            row = dict(path=str(source), start_epoch=100.800333, end_epoch=103.800333)
            runtime = main._recording_media_runtime
            seeks = []

            def create_preview(command, **kwargs):
                seeks.append(command[command.index("-ss") + 1])
                Path(command[-1]).write_bytes(b"jpeg")
                return SimpleNamespace(returncode=0, stderr=b"[showinfo@preview] pts_time:0.009\n")

            with (
                patch("survng.app.recording_media_runtime.subprocess.run", side_effect=create_preview),
                patch.object(runtime, "_maintain_recording_preview_cache"),
            ):
                a, b, again = [
                    runtime._recording_preview_path(row, epoch, exact=True, active_manager=manager)
                    for epoch in (100.800333, 100.8007334, 100.8007334)
                ]
            self.assertNotEqual(a, b)
            self.assertEqual(b, again)
            self.assertEqual(seeks, ["0.800333", "0.800733"])
            self.assertAlmostEqual(json.loads(b.with_suffix(".json").read_text())["actual_epoch"],
                                   100.809733, places=8)

    def test_hevc_preview_decodes_history_without_shifting_source_pts(self):
        from tests.test_recording_media import recording_file, video_entry

        runtime = main._recording_media_runtime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / self._first_cut
            source.write_bytes(recording_file(video_entry(b"hev1", b"config")))
            manager = SimpleNamespace(database_dir=root, recorder=SimpleNamespace(recordings_dir=root))
            row = dict(path=str(source), start_epoch=100.800333, end_epoch=103.800333)

            def create_preview(command, **kwargs):
                self.assertEqual(command[command.index("-ss") + 1], "0.800333")
                self.assertIn("trim=start=1.000000,showinfo@preview", command[command.index("-vf") + 1])
                Path(command[-1]).write_bytes(b"jpeg")
                return SimpleNamespace(returncode=0, stderr=b"[showinfo@preview] pts_time:1.009\n")

            with (
                patch("survng.app.recording_media_runtime.subprocess.run", side_effect=create_preview),
                patch.object(runtime, "_maintain_recording_preview_cache"),
            ):
                preview = runtime._recording_preview_path(row, 101.800333, exact=True, active_manager=manager)
            self.assertAlmostEqual(json.loads(preview.with_suffix(".json").read_text())["actual_epoch"],
                                   101.809333, places=8)

    def test_first_cut_clip_revision_includes_measurement_without_start_change(self):
        runtime = main._recording_media_runtime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / self._first_cut
            source.write_bytes(b"fixture")
            manager = SimpleNamespace(storage_dir=root, recorder=SimpleNamespace(recordings_dir=root))
            row = dict(path=str(source), start_epoch=100.0, end_epoch=103.0, duration_seconds=3)
            event = {"id": 1, "camera_id": "gate", "created_at": "1970-01-01T00:01:40+00:00",
                     "_recording_rows": [row]}

            def clip():
                return runtime._ensure_event_clip(
                    event, before=0, after=3, active_manager=manager, defer_build=True,
                )

            with patch.object(runtime, "_hardware_acceleration_mode", return_value="off"):
                old = clip().path
                old.write_bytes(b"previous clip")
                row["playback_duration_seconds"] = 3
                fresh = clip()
                self.assertNotEqual(fresh, old)
                self.assertNotEqual(fresh.path, old)

    def test_first_cut_concat_uses_absolute_container_timestamps(self):
        from survng.app.media_exports import MediaExportManager
        from survng.app.recording_media import recording_concat_input_args

        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg unavailable")
        runtime = main._recording_media_runtime
        exports = object.__new__(MediaExportManager)
        exports._ffmpeg_path = lambda: ffmpeg
        exports._stop = threading.Event()

        def frames(*args):
            listing = subprocess.check_output([
                ffmpeg, "-v", "error", *args, "-map", "0:v:0", "-fps_mode", "passthrough",
                "-f", "framemd5", "-",
            ], timeout=15)
            return [line.split(b",")[-1].strip() for line in listing.splitlines() if not line.startswith(b"#")]

        for delay, bframes in [(0, 0), (.8, 2)]:
            with self.subTest(delay=delay), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                manager = SimpleNamespace(recorder=SimpleNamespace(recordings_dir=root))
                source = root / self._first_cut
                subprocess.run([
                    ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=20:d=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4.5",
                    "-vf", f"setpts=PTS+{delay}/TB", "-fps_mode", "passthrough", "-c:v", "libx264",
                    "-bf", str(bframes), "-g", "60", "-threads", "1", "-c:a", "aac",
                    "-output_ts_offset", "2", str(source),
                ], check=True, timeout=15)
                info = json.loads(subprocess.check_output([
                    ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                    "-show_entries", "format=start_time:packet=pts_time", "-of", "json", str(source),
                ], timeout=10))
                origin = float(info["format"]["start_time"])
                self.assertGreater(origin, 1.9)
                lead = float(info["packets"][0]["pts_time"]) - origin
                row = dict(path=str(source), start_epoch=100 + lead, duration_seconds=3,
                           playback_duration_seconds=3, end_epoch=103 + lead)
                rows = [row, row]
                concat = runtime._write_concat_file(rows, active_manager=manager)
                self.addCleanup(concat.unlink, missing_ok=True)
                manifest = exports._write_concat(rows, root / "export.ffconcat")
                self.assertEqual(concat.read_bytes(), manifest.read_bytes())
                args = [*recording_concat_input_args(rows), "-f", "concat", "-safe", "0", "-i", str(concat)]
                expected = frames("-i", str(source))
                self.assertEqual(len(expected), 60)
                self.assertEqual(frames(*args, "-t", "6"), expected * 2)
                audio = subprocess.check_output([
                    ffprobe, "-v", "error", "-select_streams", "a:0", "-f", "concat", "-safe", "0",
                    "-i", str(concat), "-show_entries", "packet=pts_time", "-of", "csv=p=0",
                ], timeout=10)
                pts = [float(value.split(b",")[0]) for value in audio.splitlines() if value]
                self.assertAlmostEqual(max(pts), 6, delta=.04)
                self.assertLess(max(b - a for a, b in zip(pts, pts[1:])), .05)

    @staticmethod
    def _box(box_type: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", len(payload) + 8, box_type) + payload

    def test_fragment_timestamp_offset_updates_media_in_place(self) -> None:
        tkhd = bytearray(16)
        struct.pack_into(">I", tkhd, 12, 1)
        mdhd = bytearray(16)
        struct.pack_into(">I", mdhd, 12, 1000)
        init_data = self._box(
            b"moov",
            self._box(b"trak", self._box(b"tkhd", bytes(tkhd)) + self._box(b"mdia", self._box(b"mdhd", bytes(mdhd)))),
        )
        tfhd = bytes(4) + struct.pack(">I", 1)
        tfdt = bytes(4) + struct.pack(">I", 100)
        media_data = self._box(b"moof", self._box(b"traf", self._box(b"tfhd", tfhd) + self._box(b"tfdt", tfdt)))
        with tempfile.TemporaryDirectory() as tmpdir:
            init_path = Path(tmpdir) / "init.mp4"
            media_path = Path(tmpdir) / "media.m4s"
            init_path.write_bytes(init_data)
            media_path.write_bytes(media_data)

            offset_fmp4_timestamps(init_path, media_path, 2.0)
            updated = media_path.read_bytes()

        tfdt_position = updated.index(b"tfdt") + 8
        self.assertEqual(struct.unpack_from(">I", updated, tfdt_position)[0], 2100)

    def test_recording_range_rejects_non_finite_and_out_of_bounds_epochs(self) -> None:
        with self.assertRaises(HTTPException) as non_finite:
            main._validate_recording_range(float("nan"), 100.0, 90_000, "invalid range")
        self.assertEqual(non_finite.exception.status_code, 400)

        with self.assertRaises(HTTPException) as out_of_bounds:
            main._validate_recording_range(0.0, 100_000.0, 90_000, "invalid range")
        self.assertEqual(out_of_bounds.exception.status_code, 400)

    def test_direct_fragment_lookup_validates_range_before_scanning_recordings(self) -> None:
        manager = SimpleNamespace(camera=lambda _camera_id: object())
        with patch.object(main, "manager", manager), patch.object(
            main._recording_media_runtime, "_recording_day_rows"
        ) as recording_rows:
            with self.assertRaises(HTTPException) as invalid:
                main._recording_media_runtime._recording_day_fmp4_paths(
                    "gate",
                    "segment.mp4",
                    100.0,
                    float("inf"),
                )

        self.assertEqual(invalid.exception.status_code, 400)
        recording_rows.assert_not_called()

    def test_native_segment_lookup_uses_indexed_epoch_and_validates_its_path(self) -> None:
        recorder = Mock()
        recorder.recording_rows_between.return_value = [{
            "path": "/recordings/gate/segment.mp4",
            "start_epoch": 100.0,
            "end_epoch": 110.0,
        }]
        recorder.acquire_recording_for_playback.return_value = "lease-1"
        manager = SimpleNamespace(
            camera=lambda camera_id: object() if camera_id == "gate" else None,
            recorder=recorder,
        )
        expected = Path("/validated/segment.mp4")
        with patch.object(
            main._recording_media_runtime,
            "_recording_storage_path",
            return_value=expected,
        ) as storage_path:
            result = main._recording_media_runtime._recording_segment_path(
                "gate", 105.0, "live", active_manager=manager
            )

        self.assertEqual(result.path, expected)
        self.assertEqual(result.lease_token, "lease-1")
        recorder.recording_rows_between.assert_called_once_with(
            "gate", 104.999, 105.001, "live", discover_missing=False, approximate_clips=None
        )
        recorder.acquire_recording_for_playback.assert_called_once_with(
            recorder.recording_rows_between.return_value[0]
        )
        storage_path.assert_called_once_with(
            "/recordings/gate/segment.mp4", active_manager=manager
        )

    def test_approximate_start_clip_is_playable_only_by_explicit_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recorder = Recorder("ffmpeg", root, segment_seconds=10)
            camera_dir = recorder._camera_dir("gate", "live")
            folder = camera_dir / "1970-01-01" / "00"
            folder.mkdir(parents=True)
            clip = folder / self._first_cut.replace("+0000-", "+0000-approximate-")
            old = folder / self._first_cut.replace("+0000-", "+0000-unanchored-").replace("a" * 32, "b" * 32)
            for path in (clip, old):
                path.write_bytes(b"v" * 2048)
            rows = recorder._recording_rows_for_files("gate", "live", [clip, old], writer_closed=True)
            for row in rows:
                row.update(duration_seconds=10, end_epoch=110)
            recorder._store_recording_rows("gate", "live", rows)
            manager = SimpleNamespace(camera=lambda _: object(), recorder=recorder,
                                      events=SimpleNamespace(for_camera_range=lambda *a, **kw: []))
            routes = main._recording_route_bundle.handlers
            with patch.object(main, "manager", manager), patch.object(recorder, "request_recording_edge_refresh"):
                day = routes["recording_day"]("gate", 90, 120, "live")
                updates = routes["recording_updates"]("gate", 90, 120, 100, "live")
                for payload in (day, updates):
                    self.assertEqual(payload["availability"], [])
                    self.assertEqual(payload["approximate_clips"], [
                        {"source": "live", "name": clip.name, "start_epoch": 100, "end_epoch": 110},
                    ])
                self.assertEqual(day["available_sources"], [])
                segment = routes["recording_segment"]
                for options in ({}, {"approximate": old.name}, {"approximate": clip.name, "mobile": True}):
                    with self.assertRaises(HTTPException):
                        segment("gate", 100, "live", **options)
                with self.assertRaises(HTTPException):
                    segment("gate", 101, "live", approximate=clip.name)
                response = segment("gate", 100, "live", approximate=clip.name)
                self.assertEqual(response.path, clip.resolve())
                response.background.func(*response.background.args)
                # A closing probe finds video starting after the initial audio.
                # The link issued before the probe must still open the same file.
                corrected = next(row for row in rows if row["name"] == clip.name)
                corrected.update(start_epoch=100.8, duration_seconds=9.2)
                recorder._store_recording_rows("gate", "live", [corrected], closed_timing=True)
                for epoch in (100, 100.8):
                    response = segment("gate", epoch, "live", approximate=clip.name)
                    self.assertEqual(response.path, clip.resolve())
                    response.background.func(*response.background.args)
                marker = camera_dir / (".survng-untimed-" + "a" * 32)
                marker.write_text("0\n")
                with self.assertRaises(HTTPException):
                    segment("gate", 100, "live", approximate=clip.name)
                recorder._remember_clock_fault("a" * 32, 0)
                self.assertFalse(routes["recording_day"]("gate", 90, 120, "live")["approximate_clips"])

    def test_native_segment_lookup_rejects_missing_index_row(self) -> None:
        recorder = Mock()
        recorder.recording_rows_between.return_value = []
        manager = SimpleNamespace(camera=lambda _camera_id: object(), recorder=recorder)

        with self.assertRaises(HTTPException) as missing:
            main._recording_media_runtime._recording_segment_path(
                "gate", 105.0, active_manager=manager
            )

        self.assertEqual(missing.exception.status_code, 404)

    def test_event_clip_cache_key_preserves_explicit_zero_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = SimpleNamespace(storage_dir=Path(tmpdir))
            with patch.object(main, "manager", manager):
                path = main._recording_media_runtime._event_clip_path(
                    {"id": 42, "camera_id": "Front Door"},
                    before=0.0,
                    after=2.0,
                )

        self.assertTrue(path.name.startswith("42-0-2000-a3-"))
        self.assertIn("front-door", path.parts)

    def test_recording_day_reads_both_sources_from_index_only(self) -> None:
        recorder = Mock()
        clip = {"name": self._first_cut.replace("+0000-", "+0000-approximate-"),
                "source": "live", "start_epoch": 100, "end_epoch": 110}
        recorder.recording_availability_between.side_effect = (
            lambda _camera_id, _start, _end, source, **_kwargs: {
                "ranges": [{"start_epoch": 100.0, "end_epoch": 110.0}] if source == "main" else [],
                "segment_count": 1 if source == "main" else 0,
                "approximate_clips": [clip] if source == "live" else [],
            }
        )
        manager = SimpleNamespace(
            camera=lambda _camera_id: object(),
            recorder=recorder,
            events=SimpleNamespace(for_camera_range=lambda *_args, **_kwargs: []),
        )

        with patch.object(main, "manager", manager):
            payload = main._recording_route_bundle.handlers["recording_day"]("gate", 100.0, 200.0, "main")

        self.assertEqual(payload["available_sources"], ["main"])
        self.assertEqual(payload["approximate_clips"], [clip])
        self.assertEqual(recorder.recording_availability_between.call_count, 2)
        for call in recorder.recording_availability_between.call_args_list:
            self.assertIs(call.kwargs["discover_missing"], False)

    def test_recording_grid_day_aggregates_cameras_from_local_index_only(self) -> None:
        recorder = Mock()
        available = {"ranges": [{"start_epoch": 100.0, "end_epoch": 110.0}], "segment_count": 1}
        unavailable = {"ranges": [], "segment_count": 0}
        recorder.recording_grid_availability_between.return_value = {
            "gate": {"main": unavailable, "live": available},
            "garage": {"main": available, "live": unavailable},
        }
        events = SimpleNamespace(between_compact=Mock(return_value=[]))
        manager = SimpleNamespace(
            recorder=recorder,
            events=events,
        )
        config = SimpleNamespace(
            cameras=[
                SimpleNamespace(id="gate", name="Gate"),
                SimpleNamespace(id="garage", name="Garage"),
            ],
        )

        with patch.object(main, "manager", manager), patch.object(main, "config", config):
            payload = main._recording_route_bundle.handlers["recording_grid_day"](100.0, 200.0, "live")

        self.assertEqual(payload["view"], "all_cameras")
        self.assertEqual(payload["available_sources"], ["live", "main"])
        self.assertEqual(len(payload["cameras"]), 2)
        self.assertEqual(payload["cameras"][0]["recording_count"], 1)
        self.assertEqual(payload["cameras"][1]["recording_count"], 0)
        self.assertEqual(payload["recordings"][0]["camera_id"], "gate")
        self.assertEqual(
            {(item["camera_id"], item["source"]) for item in payload["recordings"]},
            {("gate", "live"), ("garage", "main")},
        )
        events.between_compact.assert_called_once()
        recorder.recording_grid_availability_between.assert_called_once_with(
            ["gate", "garage"], 100.0, 200.0,
        )
        recorder.recording_availability_between.assert_not_called()

    def test_recording_grid_updates_uses_bounded_index_and_event_overlap(self) -> None:
        recorder = Mock()
        available = {"ranges": [{"start_epoch": 130.0, "end_epoch": 150.0}], "segment_count": 2}
        unavailable = {"ranges": [], "segment_count": 0}
        recorder.recording_grid_availability_between.return_value = {
            "gate": {"main": unavailable, "live": available},
        }
        events = SimpleNamespace(between_compact=Mock(return_value=[]))
        manager = SimpleNamespace(recorder=recorder, events=events)
        config = SimpleNamespace(cameras=[SimpleNamespace(id="gate", name="Gate")])

        with patch.object(main, "manager", manager), patch.object(main, "config", config):
            payload = main._recording_route_bundle.handlers["recording_grid_updates"](100.0, 200.0, 190.0, "live")

        self.assertEqual(payload["start_epoch"], 100.0)
        self.assertEqual(payload["availability"][0]["camera_id"], "gate")
        recorder.recording_grid_availability_between.assert_called_once_with(
            ["gate"], 100.0, 200.0,
        )
        event_start = datetime.fromisoformat(events.between_compact.call_args.args[0]).timestamp()
        self.assertEqual(event_start, 100.0)
        recorder.request_recording_edge_refresh.assert_not_called()

    def test_recording_grid_updates_rejects_non_finite_cursor(self) -> None:
        with self.assertRaises(HTTPException) as invalid:
            main._recording_route_bundle.handlers["recording_grid_updates"](100.0, 200.0, float("nan"), "live")
        self.assertEqual(invalid.exception.status_code, 400)

    def test_recording_grid_incident_payload_omits_investigation_details(self) -> None:
        payload = _recording_grid_incident_payload({
            "id": "incident-gate-1",
            "camera_id": "gate",
            "representative_event_id": 2,
            "snapshot_path": "snapshots/gate/2.webp",
            "has_objects": True,
            "labels": ["car"],
            "start_epoch": 100.0,
            "events": [{"id": 1}, {"id": 2}],
            "objects": [{"label": "car", "box": [0, 0, 1, 1]}],
            "object_tracking": {"tracks": [{"id": 1}]},
        })

        self.assertEqual(payload["labels"], ["car"])
        self.assertEqual(payload["representative_event_id"], 2)
        self.assertNotIn("events", payload)
        self.assertNotIn("objects", payload)
        self.assertNotIn("object_tracking", payload)

    def test_recording_day_groups_events_into_thumbnail_incidents(self) -> None:
        recorder = Mock()
        recorder.recording_availability_between.return_value = {
            "ranges": [{"start_epoch": 100.0, "end_epoch": 200.0}],
            "segment_count": 10,
        }
        events = [
            {
                "id": 8,
                "camera_id": "gate",
                "kind": "object",
                "created_at": "1970-01-01T00:02:10+00:00",
                "snapshot_path": "snapshots/gate/8.jpg",
                "objects_json": '[{"label":"car","confidence":0.91}]',
            },
            {
                "id": 7,
                "camera_id": "gate",
                "kind": "motion",
                "created_at": "1970-01-01T00:02:00+00:00",
                "snapshot_path": "snapshots/gate/7.jpg",
                "objects_json": "[]",
            },
        ]
        manager = SimpleNamespace(
            camera=lambda _camera_id: object(),
            recorder=recorder,
            events=SimpleNamespace(
                for_camera_range=lambda *_args, **_kwargs: events,
                scene_incident=lambda **_kwargs: {
                    **_incident_row("gate", [_event_row(event) for event in events]),
                    "id": "scene-1", "incident_id": "scene-1",
                },
            ),
        )

        with patch.object(main, "manager", manager):
            payload = main._recording_route_bundle.handlers["recording_day"]("gate", 100.0, 200.0, "main")

        self.assertEqual(len(payload["events"]), 2)
        self.assertEqual(len(payload["incidents"]), 1)
        self.assertTrue(payload["incidents"][0]["has_objects"])
        self.assertEqual(payload["incidents"][0]["labels"], ["car"])
        self.assertEqual(payload["incidents"][0]["representative_event_id"], 8)

    def test_create_media_export_uses_shared_manager_and_configured_source(self) -> None:
        export_manager = Mock()
        export_manager.create.return_value = {
            "id": "job-1",
            "status": "queued",
            "download_url": "",
        }
        manager = SimpleNamespace(camera=lambda camera_id: object() if camera_id == "gate" else None)
        request = MediaExportRequest(
            kind="timelapse",
            camera_id="gate",
            source="live",
            start_epoch=100.0,
            end_epoch=400.0,
            sample_interval_seconds=10,
            output_fps=24,
            width=1920,
            height=1080,
        )

        with patch.object(main, "manager", manager), patch.object(main._recording_media_runtime, "_media_export_manager", return_value=export_manager):
            payload = main._recording_route_bundle.handlers["create_media_export"](request)

        self.assertEqual(payload["id"], "job-1")
        export_manager.create.assert_called_once_with({
            "kind": "timelapse",
            "camera_id": "gate",
            "source": "live",
            "start_epoch": 100.0,
            "end_epoch": 400.0,
            "options": {
                "sample_interval_seconds": 10.0,
                "output_fps": 24,
                "height": 1080,
            },
            "label": "",
            "origin": "manual",
        })

    def test_media_export_rejects_overlong_clip_before_queueing(self) -> None:
        export_manager = Mock()
        manager = SimpleNamespace(camera=lambda _camera_id: object())
        request = MediaExportRequest(
            kind="recording",
            camera_id="gate",
            start_epoch=100.0,
            end_epoch=100.0 + 24 * 60 * 60 + 1,
        )

        with patch.object(main, "manager", manager), patch.object(main._recording_media_runtime, "_media_export_manager", return_value=export_manager):
            with self.assertRaises(HTTPException) as invalid:
                main._recording_route_bundle.handlers["create_media_export"](request)

        self.assertEqual(invalid.exception.status_code, 400)
        export_manager.create.assert_not_called()

    def test_timelapse_api_keeps_legacy_width_when_height_is_not_supplied(self) -> None:
        export_manager = Mock()
        export_manager.create.return_value = {"id": "legacy-width", "status": "queued"}
        manager = SimpleNamespace(camera=lambda _camera_id: object())
        request = MediaExportRequest(
            kind="timelapse",
            camera_id="gate",
            start_epoch=100.0,
            end_epoch=400.0,
            width=1920,
        )

        with patch.object(main, "manager", manager), patch.object(
            main._recording_media_runtime, "_media_export_manager", return_value=export_manager
        ):
            main._recording_route_bundle.handlers["create_media_export"](request)

        options = export_manager.create.call_args.args[0]["options"]
        self.assertEqual(options["width"], 1920)
        self.assertNotIn("height", options)

    def test_public_media_export_applies_proxy_base_path_to_download(self) -> None:
        with patch.object(main.config, "base_path", "/survng"):
            payload = main._recording_route_bundle.handlers["_public_media_export"]({
                "id": "job-1",
                "status": "completed",
                "download_url": "/api/exports/job-1/download",
                "media_url": "/api/exports/job-1/media",
            })

        self.assertEqual(payload["download_url"], "/survng/api/exports/job-1/download")
        self.assertEqual(payload["media_url"], "/survng/api/exports/job-1/media")

    def test_export_library_api_applies_filters_and_reports_total(self) -> None:
        export_manager = Mock()
        export_manager.list.return_value = [{"id": "job-1", "download_url": ""}]
        export_manager.count.return_value = 7

        with patch.object(main._recording_media_runtime, "_media_export_manager", return_value=export_manager):
            payload = main._recording_route_bundle.handlers["list_media_exports"](
                limit=25,
                offset=5,
                camera_id="gate",
                kind="timelapse",
                status="completed",
                protected=True,
            )

        expected_filters = {
            "camera_id": "gate",
            "kind": "timelapse",
            "status": "completed",
            "protected": True,
        }
        export_manager.list.assert_called_once_with(25, offset=5, **expected_filters)
        export_manager.count.assert_called_once_with(**expected_filters)
        self.assertEqual(payload["total"], 7)
        self.assertEqual(payload["offset"], 5)

    def test_export_protection_api_updates_manager(self) -> None:
        export_manager = Mock()
        export_manager.set_protected.return_value = {
            "id": "job-1", "protected": True, "download_url": "",
        }

        with patch.object(main._recording_media_runtime, "_media_export_manager", return_value=export_manager):
            payload = main._recording_route_bundle.handlers["protect_media_export"](
                "job-1", MediaExportProtectionRequest(protected=True)
            )

        export_manager.set_protected.assert_called_once_with("job-1", True)
        self.assertTrue(payload["protected"])

    def test_export_protection_conflict_is_visible_to_individual_and_batch_requests(self) -> None:
        from survng.app.media_exports import MediaExportManager

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            exports = MediaExportManager(root / "storage", root / "database", lambda: None,
                                         lambda: "ffmpeg", lambda: "cpu")
            job = exports.store.create(dict(kind="recording", camera_id="gate", source="main",
                                            start_epoch=100, end_epoch=110))
            key = str(job["id"])
            exports.store.update(key, status="failed", phase="Rollback pending")
            self.assertIsNotNone(exports.store.claim_rollback(key))
            with patch.object(main._recording_media_runtime, "_media_export_manager", return_value=exports):
                with self.assertRaises(HTTPException) as conflict:
                    main._recording_route_bundle.handlers["protect_media_export"](
                        key, MediaExportProtectionRequest(protected=True)
                    )
                self.assertEqual(conflict.exception.status_code, 409)
                batch = main._recording_route_bundle.handlers["batch_media_exports"](
                    MediaExportBatchRequest(ids=[key], action="protect")
                )
                self.assertEqual(batch["results"], [])
                self.assertEqual(batch["errors"], [{"id": key, "error": conflict.exception.detail}])

    def test_export_metadata_and_summary_apis_use_shared_manager(self) -> None:
        export_manager = Mock()
        export_manager.set_label.return_value = {
            "id": "job-1", "label": "Gate delivery", "download_url": "",
        }
        export_manager.summary.return_value = {
            "total": 3, "bytes": 1024, "protected": 1,
        }

        with patch.object(main._recording_media_runtime, "_media_export_manager", return_value=export_manager):
            renamed = main._recording_route_bundle.handlers["update_media_export_metadata"](
                "job-1", MediaExportMetadataRequest(label=" Gate delivery ")
            )
            summary = main._recording_route_bundle.handlers["media_export_summary"]()

        export_manager.set_label.assert_called_once_with("job-1", " Gate delivery ")
        self.assertEqual(renamed["label"], "Gate delivery")
        self.assertEqual(summary["protected"], 1)

    def test_export_batch_api_rewrites_public_media_urls(self) -> None:
        export_manager = Mock()
        export_manager.batch.return_value = {
            "action": "protect",
            "results": [{
                "id": "job-1",
                "protected": True,
                "download_url": "/api/exports/job-1/download",
                "media_url": "/api/exports/job-1/media",
            }],
            "errors": [],
        }

        with patch.object(main.config, "base_path", "/survng"), patch.object(
            main._recording_media_runtime, "_media_export_manager", return_value=export_manager
        ):
            payload = main._recording_route_bundle.handlers["batch_media_exports"](MediaExportBatchRequest(
                ids=["job-1"], action="protect"
            ))

        export_manager.batch.assert_called_once_with(["job-1"], "protect")
        self.assertEqual(
            payload["results"][0]["media_url"],
            "/survng/api/exports/job-1/media",
        )

    def test_protected_export_delete_requires_force(self) -> None:
        export_manager = Mock()
        export_manager.cancel_or_delete.side_effect = PermissionError("job-1")

        with patch.object(main._recording_media_runtime, "_media_export_manager", return_value=export_manager):
            with self.assertRaises(HTTPException) as protected:
                main._recording_route_bundle.handlers["delete_media_export"]("job-1")

        self.assertEqual(protected.exception.status_code, 409)
        export_manager.cancel_or_delete.assert_called_once_with("job-1", force=False)

    def test_recording_updates_requests_async_edge_refresh_then_reads_index_only(self) -> None:
        recorder = Mock()
        recorder.recording_availability_between.return_value = {
            "ranges": [{"start_epoch": 180.0, "end_epoch": 200.0}],
            "segment_count": 2,
        }
        events = Mock()
        events.for_camera_range.return_value = []
        manager = SimpleNamespace(
            camera=lambda _camera_id: object(),
            recorder=recorder,
            events=events,
        )

        with patch.object(main, "manager", manager):
            payload = main._recording_route_bundle.handlers["recording_updates"]("gate", 100.0, 200.0, 190.0, "main")

        recorder.request_recording_edge_refresh.assert_called_once_with(
            "gate",
            "main",
            190.0,
        )
        recorder.refresh_recording_edge.assert_not_called()
        self.assertEqual(payload["availability"], [{"start_epoch": 180.0, "end_epoch": 200.0}])
        self.assertIs(
            recorder.recording_availability_between.call_args.kwargs["discover_missing"],
            False,
        )
        event_start = datetime.fromisoformat(events.for_camera_range.call_args.args[1]).timestamp()
        self.assertEqual(event_start, 100.0)

    def test_recording_updates_keep_five_minute_overlap_for_late_incidents(self) -> None:
        recorder = Mock()
        recorder.recording_availability_between.return_value = {
            "ranges": [], "segment_count": 0,
        }
        events = Mock()
        events.for_camera_range.return_value = []
        manager = SimpleNamespace(
            camera=lambda _camera_id: object(), recorder=recorder, events=events,
        )

        with patch.object(main, "manager", manager):
            main._recording_route_bundle.handlers["recording_updates"]("gate", 100.0, 1000.0, 900.0, "main")

        event_start = datetime.fromisoformat(events.for_camera_range.call_args.args[1]).timestamp()
        self.assertEqual(event_start, 600.0)

    def test_recording_preview_uses_quantized_local_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recordings_dir = root / "recordings"
            recordings_dir.mkdir()
            source_path = recordings_dir / "segment.mp4"
            source_path.write_bytes(b"recording")
            manager = SimpleNamespace(
                database_dir=root / "database",
                recorder=SimpleNamespace(recordings_dir=recordings_dir),
            )

            def create_preview(command: list[str], **_kwargs: object) -> SimpleNamespace:
                Path(command[-1]).write_bytes(b"jpeg")
                return SimpleNamespace(
                    returncode=0,
                    stderr=(
                        b"[showinfo@preview] n: 0 pts: 810 "
                        b"pts_time:0.009 checksum:AAAA\n"
                    ),
                )

            row = {
                "path": str(source_path),
                "start_epoch": 100.0,
                "end_epoch": 110.0,
            }
            with (
                patch.object(main, "manager", manager),
                patch(
                    "survng.app.recording_media_runtime.subprocess.run",
                    side_effect=create_preview,
                ) as run,
                patch.object(
                    main._recording_media_runtime,
                    "_maintain_recording_preview_cache",
                ),
            ):
                first = main._recording_media_runtime._recording_preview_path(row, 107.9)
                second = main._recording_media_runtime._recording_preview_path(row, 109.8)

            self.assertEqual(first, second)
            self.assertEqual(first.read_bytes(), b"jpeg")
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-ss") + 1], "5.000")
            before_input = command[:command.index("-i")]
            after_input = command[command.index("-i") + 2:]
            self.assertEqual(before_input[before_input.index("-threads:v") + 1], "2")
            self.assertEqual(before_input[before_input.index("-filter_threads") + 1], "1")
            self.assertEqual(after_input[after_input.index("-threads:v") + 1], "1")
            self.assertIn(str(manager.database_dir / "recording-preview-cache"), str(first))

    def test_recording_preview_strip_holds_one_frame_a_second_and_is_built_once(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recordings_dir = root / "recordings"
            recordings_dir.mkdir()
            source_path = recordings_dir / "segment.mp4"
            # 4.5 s, a keyframe every 2 s: frames exist for seconds 0 to 4.
            subprocess.run([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc2=size=160x120:rate=10:duration=4.5", "-c:v", "libx264", "-g", "20",
                "-bf", "0", "-y", str(source_path),
            ], check=True, capture_output=True, timeout=60)
            manager = SimpleNamespace(
                database_dir=root / "database",
                recorder=SimpleNamespace(recordings_dir=recordings_dir),
                config=SimpleNamespace(ffmpeg_path=ffmpeg),
            )
            row = {"path": str(source_path), "start_epoch": 100.0, "end_epoch": 104.5}
            runtime = main._recording_media_runtime
            real_run = subprocess.run
            with (
                patch.object(main, "manager", manager),
                patch("survng.app.recording_media_runtime.subprocess.run", side_effect=real_run) as run,
                patch.object(runtime, "_maintain_recording_preview_cache"),
                # The CPU path; the GPU has its own test.
                patch.object(runtime, "_hardware_acceleration_mode", return_value="off"),
            ):
                strip, layout = runtime._recording_preview_strip(row, width=160)
                again, cached_layout = runtime._recording_preview_strip(row, width=160)
                small_command = run.call_args_list[0].args[0]
                # A large frame costs most of its time in the decoder: only
                # its keyframes are decoded, and the grid has the same tiles.
                with patch(
                    "survng.app.recording_media_runtime.mp4_video_dimensions",
                    return_value=(2560, 1920),
                ):
                    _wide, wide_layout = runtime._recording_preview_strip(row, width=200)
                large_command = run.call_args_list[-1].args[0]

            self.assertEqual(run.call_count, 2)
            self.assertEqual((again, cached_layout), (strip, layout))
            self.assertEqual(
                layout,
                {
                    "count": 5, "columns": 6, "rows": 2, "step_seconds": 1,
                    "keyframes_only": False, "hardware": False,
                },
            )
            self.assertNotIn("-skip_frame", small_command)
            self.assertEqual(large_command[large_command.index("-skip_frame") + 1], "nokey")
            self.assertLess(large_command.index("-skip_frame"), large_command.index("-i"))
            self.assertEqual(wide_layout["count"], 5)
            self.assertTrue(wide_layout["keyframes_only"])
            # Bounded decoder threads, as for every other recorded-frame read.
            before_input = small_command[:small_command.index("-i")]
            self.assertEqual(before_input[before_input.index("-threads:v") + 1], "2")
            import cv2

            image = cv2.imread(str(strip))
            # Six tiles of 160x120 across, two rows; unused tiles are blank.
            self.assertEqual(image.shape[:2], (240, 960))
            tiles = [image[0:120, index * 160:(index + 1) * 160] for index in range(6)]
            self.assertTrue(all(float(tile.mean()) > 20 for tile in tiles[:5]))
            self.assertLess(float(tiles[5].mean()), 5)
            # testsrc2 moves: consecutive seconds are different pictures.
            self.assertGreater(float(cv2.absdiff(tiles[0], tiles[1]).mean()), 1.0)
            self.assertIn(str(manager.database_dir / "recording-preview-cache"), str(strip))

    def _strip_fixture(self, root: Path, name: str, lavfi: str, *extra: str) -> Path:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg unavailable")
        recordings_dir = root / "recordings"
        recordings_dir.mkdir(exist_ok=True)
        source_path = recordings_dir / name
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", lavfi,
            "-c:v", "libx264", "-qp", "0", "-g", "20", "-bf", "0", "-pix_fmt", "yuv420p",
            *extra, "-y", str(source_path),
        ], check=True, capture_output=True, timeout=120)
        return source_path

    def _strip_manager(self, root: Path) -> SimpleNamespace:
        return SimpleNamespace(
            database_dir=root / "database",
            recorder=SimpleNamespace(recordings_dir=root / "recordings"),
            config=SimpleNamespace(ffmpeg_path=shutil.which("ffmpeg")),
        )

    @staticmethod
    def _tile_seconds(strip: Path, layout: dict, tile_width: int = 160, tile_height: int = 120) -> list[float]:
        """The source second each tile shows, from a clip whose brightness is its time."""
        import cv2

        image = cv2.imread(str(strip), 0)
        seconds = []
        for index in range(layout["count"]):
            x = (index % layout["columns"]) * tile_width
            y = (index // layout["columns"]) * tile_height
            seconds.append(round((float(image[y:y + tile_height, x:x + tile_width].mean()) - 20) / 40, 1))
        return seconds

    def test_recording_preview_strip_tiles_show_the_frame_at_their_own_second(self) -> None:
        # Brightness encodes time: luma = 20 + 40 * seconds.
        clock = "color=c=black:size=160x120:rate=10:duration=4.5,format=gray,geq=lum='T*40+20'"
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            plain = self._strip_fixture(root, "plain.mp4", clock)
            # The same video starting 0.3 s into the file, as when audio
            # arrives before the first video keyframe.
            late = root / "recordings" / "late.mp4"
            subprocess.run([
                shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-itsoffset", "0.3",
                "-i", str(plain), "-f", "lavfi", "-i", "sine=frequency=440:duration=4.8",
                "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-y", str(late),
            ], check=True, capture_output=True, timeout=120)
            manager = self._strip_manager(root)
            runtime = main._recording_media_runtime

            def strip(path: Path, end: float, *, large: bool = False):
                row = {"path": str(path), "start_epoch": 100.0, "end_epoch": end}
                dimensions = (2560, 1920) if large else (160, 120)
                with (
                    patch.object(main, "manager", manager),
                    patch.object(runtime, "_maintain_recording_preview_cache"),
                    patch.object(runtime, "_hardware_acceleration_mode", return_value="off"),
                    patch("survng.app.recording_media_runtime.mp4_video_dimensions", return_value=dimensions),
                ):
                    # A width of its own: the cache does not know how a
                    # strip was decoded, which a real file never changes.
                    # Tiles are never wider than the 160 px source.
                    path, layout = runtime._recording_preview_strip(row, width=200 if large else 160)
                return self._tile_seconds(path, layout)

            # Tile i is the last frame at or before second i, not one from
            # the second after it.
            for shown, second in zip(strip(plain, 104.5), range(5), strict=True):
                self.assertAlmostEqual(shown, second, delta=0.15)
            # Keyframes only (every 2 s): the keyframe before each second.
            for shown, keyframe in zip(strip(plain, 104.5, large=True), (0, 0, 2, 2, 4), strict=True):
                self.assertAlmostEqual(shown, keyframe, delta=0.15)
            # A late video track does not shift the tiles: tile 0 has the
            # first frame there is, tile i the frame at or before file
            # second i (video time i - 0.3).
            shown = strip(late, 104.8)
            self.assertAlmostEqual(shown[0], 0.0, delta=0.15)
            for index in range(1, len(shown)):
                self.assertAlmostEqual(shown[index], index - 0.3, delta=0.15)
            self.assertEqual(len(shown), 5)

    def test_recording_preview_strip_thins_a_long_segment(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = self._strip_fixture(root, "long.mp4", "testsrc2=size=160x120:rate=2:duration=150")
            manager = self._strip_manager(root)
            runtime = main._recording_media_runtime
            row = {"path": str(source), "start_epoch": 100.0, "end_epoch": 250.0}
            with (
                patch.object(main, "manager", manager),
                patch.object(runtime, "_maintain_recording_preview_cache"),
                patch.object(runtime, "_hardware_acceleration_mode", return_value="off"),
            ):
                _path, layout = runtime._recording_preview_strip(row, width=160)
            # 150 s at one tile every 3 s: 50 tiles, never one a second.
            self.assertEqual(layout["step_seconds"], 3)
            self.assertEqual(layout["count"], 50)
            self.assertGreaterEqual(layout["columns"] * layout["rows"], layout["count"])

    def test_recording_preview_strip_releases_its_session_and_spares_transcodes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = self._strip_fixture(root, "segment.mp4", "testsrc2=size=160x120:rate=10:duration=2")
            manager = self._strip_manager(root)
            requests: list = []
            entered: list[str] = []

            class Lease:
                def __enter__(self):
                    entered.append("enter")
                    return self

                def __exit__(self, *_exc):
                    entered.append("exit")
                    return False

            def acquire(request, **_kwargs):
                requests.append(request)
                return Lease()

            manager.media_sessions = SimpleNamespace(acquire=acquire)
            runtime = main._recording_media_runtime
            row = {"path": str(source), "start_epoch": 100.0, "end_epoch": 102.0}

            def strip(width: int):
                with (
                    patch.object(main, "manager", manager),
                    patch.object(runtime, "_maintain_recording_preview_cache"),
                    patch.object(runtime, "_hardware_acceleration_mode", return_value="off"),
                ):
                    return runtime._recording_preview_strip(row, width=width)

            strip(160)
            # A resource of its own: not a transcode slot (two strips at once
            # would take both, and event clips, exports and HomeKit share
            # those), and not a JPEG encoder, which live MJPEG streams hold.
            self.assertEqual(dict(requests[0].resources), {MediaResourceClass.PREVIEW_PROCESS: 1})
            self.assertEqual(entered, ["enter", "exit"])
            # A build that fails still gives the session and the build slot back.
            entered.clear()
            with patch(
                "survng.app.recording_media_runtime.subprocess.run",
                side_effect=OSError("cannot start ffmpeg"),
            ), self.assertRaises(HTTPException) as failed:
                strip(200)
            self.assertEqual(failed.exception.status_code, 500)
            self.assertEqual(entered, ["enter", "exit"])
            # A failure before the session is taken leaves none behind: a
            # session that is taken and never entered is never released.
            entered.clear()
            taken = len(requests)
            with patch.object(Path, "mkdir", side_effect=OSError("read-only")), self.assertRaises(OSError):
                strip(240)
            self.assertEqual(entered, [])
            self.assertEqual(len(requests), taken)
            self.assertTrue(runtime.recording_strip_build_limiter.acquire(blocking=False))
            self.assertTrue(runtime.recording_strip_build_limiter.acquire(blocking=False))
            runtime.recording_strip_build_limiter.release()
            runtime.recording_strip_build_limiter.release()

    def test_recording_preview_strip_uses_the_gpu_for_large_frames_and_falls_back(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recordings_dir = root / "recordings"
            recordings_dir.mkdir()
            source_path = recordings_dir / "segment.mp4"
            subprocess.run([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc2=size=160x120:rate=10:duration=3", "-c:v", "libx264", "-g", "10",
                "-bf", "0", "-y", str(source_path),
            ], check=True, capture_output=True, timeout=60)
            manager = SimpleNamespace(
                database_dir=root / "database",
                recorder=SimpleNamespace(recordings_dir=recordings_dir),
                config=SimpleNamespace(ffmpeg_path=ffmpeg),
            )
            row = {"path": str(source_path), "start_epoch": 100.0, "end_epoch": 103.0}
            runtime = main._recording_media_runtime
            real_run = subprocess.run
            commands: list[list[str]] = []

            def run(command, **kwargs):
                commands.append(list(command))
                if "-hwaccel" in command:
                    # No such device here: what a GPU that cannot be opened does.
                    return SimpleNamespace(returncode=1, stderr=b"Failed to initialise VAAPI connection")
                return real_run(command, **kwargs)

            def strip(width: int, mode: str = "auto") -> dict:
                with (
                    patch.object(main, "manager", manager),
                    patch("survng.app.recording_media_runtime.subprocess.run", side_effect=run),
                    patch.object(runtime, "_maintain_recording_preview_cache"),
                    patch.object(runtime, "_hardware_acceleration_mode", return_value=mode),
                    patch.object(
                        runtime, "_ffmpeg_vaapi_info",
                        return_value={"available": True, "device": "/dev/dri/renderD128"},
                    ),
                    patch(
                        "survng.app.recording_media_runtime.mp4_video_dimensions",
                        return_value=(2560, 1920),
                    ),
                ):
                    return runtime._recording_preview_strip(row, width=width)[1]

            self.addCleanup(setattr, runtime, "recording_strip_hardware_retry_at", 0.0)
            runtime.recording_strip_hardware_retry_at = 0.0
            with self.assertLogs("survng.app.recording_media_runtime", level="WARNING"):
                first = strip(160)
            # The GPU was tried, with the frames scaled there, then the CPU.
            self.assertEqual(len(commands), 2)
            hardware_command, cpu_command = commands
            self.assertEqual(hardware_command[hardware_command.index("-hwaccel") + 1], "vaapi")
            self.assertEqual(hardware_command[hardware_command.index("-vaapi_device") + 1], "/dev/dri/renderD128")
            self.assertLess(hardware_command.index("-hwaccel"), hardware_command.index("-i"))
            self.assertIn("-skip_frame", hardware_command)
            hardware_filter = hardware_command[hardware_command.index("-vf") + 1]
            self.assertIn("scale_vaapi=w=160:h=-2", hardware_filter)
            self.assertLess(hardware_filter.index("hwdownload"), hardware_filter.index("showinfo@strip"))
            self.assertNotIn("-hwaccel", cpu_command)
            self.assertEqual(first["count"], 3)
            self.assertFalse(first["hardware"])
            # A GPU that just failed is not tried again for every strip.
            commands.clear()
            self.assertFalse(strip(200)["hardware"])
            self.assertEqual(len(commands), 1)
            self.assertNotIn("-hwaccel", commands[0])
            # Hardware turned off in the configuration is never tried.
            runtime.recording_strip_hardware_retry_at = 0.0
            commands.clear()
            strip(240, mode="off")
            self.assertEqual(len(commands), 1)
            self.assertNotIn("-hwaccel", commands[0])

            # A GPU build that cannot even start falls back the same way.
            def unstartable(command, **kwargs):
                commands.append(list(command))
                if "-hwaccel" in command:
                    raise OSError("cannot allocate memory")
                return real_run(command, **kwargs)

            def gpu_strip(width: int, side_effect, dimensions=(2560, 1920)) -> dict:
                with (
                    patch.object(main, "manager", manager),
                    patch("survng.app.recording_media_runtime.subprocess.run", side_effect=side_effect),
                    patch.object(runtime, "_maintain_recording_preview_cache"),
                    patch.object(runtime, "_hardware_acceleration_mode", return_value="auto"),
                    patch.object(
                        runtime, "_ffmpeg_vaapi_info",
                        return_value={"available": True, "device": "/dev/dri/renderD128"},
                    ),
                    patch("survng.app.recording_media_runtime.mp4_video_dimensions", return_value=dimensions),
                ):
                    return runtime._recording_preview_strip(row, width=width)[1]

            runtime.recording_strip_hardware_retry_at = 0.0
            commands.clear()
            with self.assertLogs("survng.app.recording_media_runtime", level="WARNING"):
                layout = gpu_strip(260, unstartable)
            self.assertEqual(len(commands), 2)
            self.assertEqual(layout["count"], 3)
            self.assertFalse(layout["hardware"])
            # A frame of unknown size is not sent to the GPU: its scaler
            # would be told a width with nothing to compare it to.
            runtime.recording_strip_hardware_retry_at = 0.0
            commands.clear()
            layout = gpu_strip(300, run, dimensions=None)
            self.assertEqual(len(commands), 1)
            self.assertNotIn("-hwaccel", commands[0])
            self.assertTrue(layout["keyframes_only"])

            # A GPU that hangs is cut short, and the CPU still makes the strip.
            def hung(command, **kwargs):
                commands.append(list(command))
                if "-hwaccel" in command:
                    raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
                return real_run(command, **kwargs)

            run_before = run
            runtime.recording_strip_hardware_retry_at = 0.0
            commands.clear()
            with (
                patch.object(main, "manager", manager),
                patch("survng.app.recording_media_runtime.subprocess.run", side_effect=hung) as hung_run,
                patch.object(runtime, "_maintain_recording_preview_cache"),
                patch.object(runtime, "_hardware_acceleration_mode", return_value="auto"),
                patch.object(
                    runtime, "_ffmpeg_vaapi_info",
                    return_value={"available": True, "device": "/dev/dri/renderD128"},
                ),
                patch("survng.app.recording_media_runtime.mp4_video_dimensions", return_value=(2560, 1920)),
                self.assertLogs("survng.app.recording_media_runtime", level="WARNING"),
            ):
                layout = runtime._recording_preview_strip(row, width=280)[1]
            self.assertIs(run_before, run)
            self.assertEqual(len(commands), 2)
            self.assertLess(hung_run.call_args_list[0].kwargs["timeout"], 10)
            self.assertEqual(layout["count"], 3)
            self.assertFalse(layout["hardware"])
            self.assertGreater(runtime.recording_strip_hardware_retry_at, 0.0)

    def test_recording_preview_can_extract_an_exact_display_frame(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recordings_dir = root / "recordings"
            recordings_dir.mkdir()
            source_path = recordings_dir / "segment.mp4"
            source_path.write_bytes(b"recording")
            manager = SimpleNamespace(
                database_dir=root / "database",
                recorder=SimpleNamespace(recordings_dir=recordings_dir),
            )

            def create_preview(command: list[str], **_kwargs: object) -> SimpleNamespace:
                Path(command[-1]).write_bytes(b"jpeg")
                return SimpleNamespace(
                    returncode=0,
                    stderr=(
                        b"[showinfo@preview] n: 0 pts: 810 "
                        b"pts_time:0.009 checksum:AAAA\n"
                    ),
                )

            row = {
                "path": str(source_path),
                "start_epoch": 100.0,
                "end_epoch": 110.0,
            }
            with (
                patch.object(main, "manager", manager),
                patch(
                    "survng.app.recording_media_runtime.subprocess.run",
                    side_effect=create_preview,
                ) as run,
                patch.object(
                    main._recording_media_runtime,
                    "_maintain_recording_preview_cache",
                ),
            ):
                preview = main._recording_media_runtime._recording_preview_path(
                    row,
                    107.9,
                    width=1280,
                    exact=True,
                )

            self.assertEqual(preview.read_bytes(), b"jpeg")
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-ss") + 1], "7.900")
            self.assertIn("min(1280,iw)", command[command.index("-vf") + 1])
            actual_epoch, source = (
                main._recording_media_runtime._recording_preview_timestamp(preview)
            )
            self.assertAlmostEqual(actual_epoch or 0.0, 107.909, places=6)
            self.assertEqual(source, "source_pts")

    def test_native_training_frame_preserves_resolution_and_reuses_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            recordings_dir = root / "recordings"
            recordings_dir.mkdir()
            source_path = recordings_dir / "segment.mp4"
            source_path.write_bytes(b"recording")
            manager = SimpleNamespace(
                database_dir=root / "database",
                recorder=SimpleNamespace(recordings_dir=recordings_dir),
            )

            def create_preview(command: list[str], **_kwargs: object) -> SimpleNamespace:
                Path(command[-1]).write_bytes(b"jpeg")
                return SimpleNamespace(
                    returncode=0,
                    stderr=(
                        b"[showinfo@preview] n: 0 pts: 810 "
                        b"pts_time:0.009 checksum:AAAA\n"
                    ),
                )

            row = {
                "path": str(source_path),
                "start_epoch": 100.0,
                "end_epoch": 110.0,
            }
            with (
                patch.object(main, "manager", manager),
                patch(
                    "survng.app.recording_media_runtime.subprocess.run",
                    side_effect=create_preview,
                ) as run,
                patch.object(
                    main._recording_media_runtime,
                    "_maintain_recording_preview_cache",
                ),
            ):
                preview = main._recording_media_runtime._recording_preview_path(
                    row,
                    107.9,
                    width=1280,
                    exact=True,
                    native_resolution=True,
                )

                cached = main._recording_media_runtime._recording_preview_path(
                    row, 107.9, exact=True, native_resolution=True)
                self.assertEqual(preview, cached)
                run.assert_called_once()
                scaled = main._recording_media_runtime._recording_preview_path(
                    row, 107.9, width=1280, exact=True)
                self.assertNotEqual(preview, scaled)
                native_command = run.call_args_list[0].args[0]

            self.assertEqual(preview.read_bytes(), b"jpeg")
            command = native_command
            self.assertEqual(command[command.index("-ss") + 1], "7.900")
            self.assertEqual(command[command.index("-vf") + 1], "showinfo@preview")
            actual_epoch, source = (
                main._recording_media_runtime._recording_preview_timestamp(preview)
            )
            self.assertAlmostEqual(actual_epoch or 0.0, 107.909, places=6)
            self.assertEqual(source, "source_pts")

    def test_recording_preview_reports_index_gap_without_storage_scan(self) -> None:
        recorder = Mock()
        recorder.recording_rows_between.return_value = []
        manager = SimpleNamespace(
            camera=lambda _camera_id: object(),
            recorder=recorder,
        )
        with patch.object(main, "manager", manager):
            with self.assertRaises(HTTPException) as missing:
                main._recording_route_bundle.handlers["recording_preview"]("gate", 100.0, "main")

        self.assertEqual(missing.exception.status_code, 404)
        recorder.recording_rows_between.assert_called_once_with(
            "gate",
            99.999,
            100.001,
            "main",
            discover_missing=False,
        )

    def test_fresh_recording_rows_bypass_stale_cache_and_lease_result(self) -> None:
        stale = [{"path": "/recordings/stale.mp4", "size_bytes": 2048}]
        current = [{"path": "/recordings/current.mp4", "size_bytes": 4096}]
        recorder = Mock()
        recorder.lease_recordings_for_playback.side_effect = lambda rows: rows
        recorder.recording_rows_between.return_value = current
        recorder.discard_missing_recording_rows.return_value = current
        manager = SimpleNamespace(recorder=recorder)
        cache_key = ("gate", "main", 100, 200)

        with (
            patch.object(main, "manager", manager),
            patch.object(
                main._recording_media_runtime,
                "recording_day_cache",
                {cache_key: (100.0, stale)},
            ),
            patch("survng.app.recording_media_runtime.time.monotonic", return_value=101.0),
        ):
            rows = main._recording_media_runtime._recording_day_rows(
                "gate",
                100.0,
                200.0,
                "main",
                fresh=True,
            )

        self.assertEqual(rows, current)
        recorder.recording_rows_between.assert_called_once_with(
            "gate",
            100.0,
            200.0,
            "main",
            discover_missing=False,
        )
        recorder.discard_missing_recording_rows.assert_called_once_with(current)
        recorder.lease_recordings_for_playback.assert_called_once_with(current)

    def test_day_rows_omit_busy_segments_without_caching_the_gap(self) -> None:
        runtime = main._recording_media_runtime
        current = [{"path": name, "size_bytes": 4096} for name in ("a.mp4", "b.mp4")]
        recorder = Mock(segment_seconds=10.0)
        recorder.recording_rows_between.return_value = current
        recorder.lease_recordings_for_playback.side_effect = [current[:1], current, current[1:]]
        manager = SimpleNamespace(recorder=recorder)
        with patch.object(runtime, "recording_day_cache", {}):
            def read():
                return runtime._recording_day_rows("gate", 100, 200, "main", active_manager=manager)
            self.assertEqual(read(), current[:1])
            self.assertFalse(runtime.recording_day_cache)
            self.assertEqual(read(), current)
            self.assertEqual(read(), current[1:])
            self.assertEqual(recorder.recording_rows_between.call_count, 2)

    def test_near_live_recording_rows_expire_cache_quickly(self) -> None:
        stale: list[dict] = []
        current = [{"path": "/recordings/current.mp4", "size_bytes": 4096}]
        recorder = Mock(segment_seconds=10.0)
        recorder.lease_recordings_for_playback.side_effect = lambda rows: rows
        recorder.recording_rows_between.return_value = current
        manager = SimpleNamespace(recorder=recorder)
        cache_key = ("gate", "live", 100, 200)

        with (
            patch.object(main, "manager", manager),
            patch.object(
                main._recording_media_runtime,
                "recording_day_cache",
                {cache_key: (100.0, stale)},
            ),
            patch("survng.app.recording_media_runtime.time.monotonic", return_value=103.0),
            patch("survng.app.recording_media_runtime.time.time", return_value=190.0),
        ):
            rows = main._recording_media_runtime._recording_day_rows("gate", 100.0, 200.0, "live")

        self.assertEqual(rows, current)
        recorder.recording_rows_between.assert_called_once()
        recorder.lease_recordings_for_playback.assert_called_once_with(current)

    def test_recording_day_cache_evicts_oldest_entries_at_cap(self) -> None:
        runtime = main._recording_media_runtime
        recorder = Mock(segment_seconds=10.0)
        recorder.lease_recordings_for_playback.side_effect = lambda rows: rows
        recorder.recording_rows_between.return_value = [
            {"path": "/recordings/current.mp4", "size_bytes": 4096}
        ]
        manager = SimpleNamespace(recorder=recorder)
        previous_cap = runtime.recording_day_cache_max_entries
        previous_cache = runtime.recording_day_cache
        runtime.recording_day_cache_max_entries = 3
        runtime.recording_day_cache = {
            ("gate", "main", 1, 2): (10.0, []),
            ("gate", "main", 3, 4): (20.0, []),
            ("gate", "main", 5, 6): (30.0, []),
        }

        try:
            with (
                patch.object(main, "manager", manager),
                patch("survng.app.recording_media_runtime.time.monotonic", return_value=40.0),
                patch("survng.app.recording_media_runtime.time.time", return_value=1_000.0),
            ):
                runtime._recording_day_rows("gate", 7.0, 8.0, "main")

            self.assertEqual(len(runtime.recording_day_cache), 3)
            self.assertNotIn(("gate", "main", 1, 2), runtime.recording_day_cache)
            self.assertIn(("gate", "main", 7, 8), runtime.recording_day_cache)
        finally:
            runtime.recording_day_cache_max_entries = previous_cap
            runtime.recording_day_cache = previous_cache


if __name__ == "__main__":
    unittest.main()
