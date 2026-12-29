"""When packets arrived, and the recording times that follow from it."""

from __future__ import annotations

import math
import os
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from survng.app import packet_report
from survng.app.camera_capture import CaptureOpenLimiter, FfmpegCaptureBackend, FfmpegCaptureOptions
from survng.app.config import CameraConfig
from survng.app.event_store.recording_links import RecordingLinks
from survng.app.recording_names import uncertain_recording_time
from survng.app.recording_retention import RecordingRetentionService
from survng.app.packet_report import (
    ArrivalClock,
    PacketReport,
    packet_report_args,
    packet_reports_supported,
)
from survng.app.recording_media import first_cut_epoch, recording_video_lead
from survng.app.recording_process.recorder import Recorder
from survng.app.recording_process.segments import SegmentClock, SegmentPublisher

HEADER = b"#software: Lavf\n#tb 0: 1/90000\n#media_type 0: video\n#tb 1: 1/16000\n"


def _report(audio: bool = False) -> PacketReport:
    report = PacketReport("test", audio=audio, recording_since=0.0)
    report.abandon()  # these tests feed lines directly
    return report


def _feed(report: PacketReport, text: bytes, arrival: float, pipe: int = 0) -> None:
    for line in text.split(b"\n"):
        report._note(line, arrival, report._pipes[pipe])


def _line(pts: int, size: int = 100, checksum: str = "0x1", *, stream: int = 0, key: bool = False) -> bytes:
    return b"%d, %10d, %10d, %8d, %8d, %s%s\n" % (stream, pts, pts, 6000, size, checksum.encode(), b"" if key else b", F=0x0")


# --- Reading the list ---------------------------------------------------------


def test_lines_give_the_clock_and_the_first_written_packets():
    report = _report(audio=True)
    _feed(report, HEADER, 0.0)
    _feed(report, HEADER, 0.0, pipe=1)
    _feed(report, _line(9000, 10, "0xa"), 100.0)
    _feed(report, _line(180000, 20, "0xb", key=True), 102.0)
    _feed(report, _line(0, key=True) + _line(8000, stream=1, key=True), 90.0, pipe=1)
    assert report.first_key_micros == 2_000_000
    assert report.first_audio_micros == 500_000
    assert (report.last_micros, report.last_arrival) == (2_000_000, 102.0)
    assert report.zero() == pytest.approx(99.9)


@pytest.mark.parametrize("line", [
    b"", b"garbage", b"0, 1, 2", b"#tb 0: 1/0", b"0, NOPTS, NOPTS, 1, 2, 0x1",
    b"0, -9223372036854775808, -9223372036854775808, 1, 2, 0x1", b"7, 1, 1, 1, 2, 0x1",
])
def test_unusable_lines_are_ignored(line):
    report = _report()
    _feed(report, HEADER, 0.0)
    report._note(line, 5.0)
    assert report.zero() is None and report.last_micros is None


def test_side_data_fields_after_the_checksum_do_not_hide_a_packet():
    report = _report()
    _feed(report, HEADER, 0.0)
    report._note(b"0, 0, 0, 1, 42, 0xabc, S=1, Quality stats, 8, 0x05ec00be", 5.0)
    assert report.first_key_micros == 0


@pytest.mark.parametrize(("flags", "key"), [("", True), (", F=0x0", False), (", F=0x1", True), (", F=0x3", True), (", F=0x2", False)])
def test_a_damaged_keyframe_is_still_a_keyframe(flags, key):
    report = _report()
    _feed(report, HEADER, 0.0)
    report._note(b"0, 90000, 90000, 1, 42, 0xabc" + flags.encode(), 5.0)
    assert (report.first_key_micros is not None) is key


# --- The clock ----------------------------------------------------------------


def test_a_burst_and_late_packets_do_not_move_the_clock():
    clock = ArrivalClock()
    # Five seconds of packets handed over at once, then real time with delays.
    for index in range(50):
        clock.observe(1005.0, index * 100_000)
    assert clock.zero == pytest.approx(1000.1)
    for index in range(50, 200):
        clock.observe(1000.0 + index / 10 + (0.4 if index % 3 else 0.0), index * 100_000)
    assert clock.zero == pytest.approx(1000.0)


def test_slow_drift_is_measured_even_without_a_clock_reader():
    clock = ArrivalClock()
    for second in range(7200):
        clock.observe(second * 1.0005, second * 1_000_000)
    assert clock.zero == pytest.approx(3.6, abs=0.2)


def test_the_clock_follows_drift_within_its_window():
    clock = ArrivalClock()
    for second in range(3600):
        clock.observe(second * 1.0001, second * 1_000_000)  # a slow camera clock
    assert clock.zero == pytest.approx(0.36, abs=0.035)


@pytest.mark.parametrize("speed", [1.0, 0.9995])
def test_sustained_delivery_delay_does_not_move_recording_labels(speed):
    clock = SegmentClock()
    for second in range(0, 8100, 10):
        delay = 9.0 if 600 <= second < 7800 else 0.0
        drift = second / speed - second
        assert abs(clock.follow(drift + delay, second / speed + delay) - drift) < 1.0


@pytest.mark.parametrize("speed", [1.0, 0.9995])
def test_measured_delay_reaches_publisher_health_without_shifting_labels(tmp_path, speed):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = report = _report()
    publisher.started = 1000.0
    publisher.start_measured = True
    delays = []
    publisher.delayed = delays.append
    _feed(report, HEADER, 1000.0)
    try:
        arrival = 1000.0
        for second in range(8001):
            delay = 9 if 3600 <= second < 7200 else 0
            arrival = max(arrival, 1000 + second / speed + delay)
            report._note(b"0, %d, %d, 90000, 100, 0x1" % (second * 90000, second * 90000), arrival)
            if second and second % 10 == 0:
                publisher.sequence = second // 10
                with patch("time.monotonic", return_value=arrival):
                    publisher._calibrate(second)
                assert abs(second + publisher.clock.shift - second / speed) < 1
                if second == 3800:
                    assert delays and delays[-1] == pytest.approx(9, abs=0.3)
        assert delays[-1] == 0 and delays.count(0) == 1
    finally:
        publisher.close()


def test_small_slip_after_delivery_catches_up_is_still_followed():
    clock = SegmentClock()
    for cut in range(1, 400):
        late = 0 if cut < 10 else 9 if cut < 20 else 0.1 if cut < 30 else 1.17
        clock.follow(late, cut * 10)
    assert abs(clock.shift - 1.17) < 0.25


def test_packet_delay_held_across_smaller_steps():
    clock = ArrivalClock()
    for second in range(3600):
        delay = sum(size for at, size in ((100, 2.9), (500, 1.9), (900, 3.3), (1000, 1.1)) if second >= at)
        clock.observe(second + delay, second * 1_000_000)
        assert abs(clock.zero) < 1


@pytest.mark.parametrize(("onset", "speed", "drain"), [(10, 1.0, 1.0), (600, 0.9995, 1.0), (60, 1.0, 0.02)])
def test_late_live_frames_still_match_the_recorded_cut(onset, speed, drain):
    live, recording = PacketReport("live"), _report()
    live.abandon()
    for report in (live, recording):
        _feed(report, HEADER, 0.0)
    clock = SegmentClock()
    for second in range(8100):
        # Two hours of nine-second delay, then drain the backlog.
        expected = second / speed
        delay = 9 - max(0, second - onset - 7200) * drain
        arrival = expected if second < onset else expected + max(0, delay)
        packet = b"0, %d, %d, 90000, 100, 0x1" % (second * 90000, second * 90000)
        live._note(packet, arrival)
        recording._note(packet, arrival)
        if second and second % 10 == 0:
            zero, offset, gap = recording.recording_cut(second, second - 10)
            assert not gap
            start = offset + clock.follow(zero, arrival)
            event = live.arrival(second * 1_000_000)
            assert abs(start - event) < 1.0
            assert abs(event - expected) < 1.0


@pytest.mark.parametrize("speed", [0.9995, 1.0005])
def test_batched_packets_maintain_clock_rate_through_delivery_delay(speed):
    clock = ArrivalClock()
    for tick in range(81000):
        media = tick / 10
        expected = media / speed
        arrival = expected if media < 600 else max(expected, min(expected + 9, 7800 / speed + 9))
        # The report reader normally wakes every quarter second.
        clock.observe(math.ceil(arrival * 4) / 4, tick * 100000)
        if tick % 100 == 0:
            assert abs(clock.zero + media - expected) < 1.0


@pytest.mark.parametrize("duration", [20, 45])
def test_temporary_slowdown_does_not_forget_an_existing_backlog(duration):
    clock = ArrivalClock()
    for tick in range(15000):
        media = tick / 10
        delay = 9.0 if media >= 600 else 0.0
        # Another 40 ms per second, then drain just that extra delay.
        elapsed = media - 1000
        if 0 <= elapsed < duration + 2:
            delay += min(elapsed * 0.04, (duration + 2 - elapsed) * 0.9)
        clock.observe(math.ceil((media + delay) * 4) / 4, tick * 100000)
        # A longer slowdown can suspend the clock, but must recover.
        if elapsed >= (0 if duration == 20 else duration + 10):
            assert clock.zero == pytest.approx(0, abs=1)


def test_a_stall_does_not_move_the_clock():
    clock = ArrivalClock()
    for tick in range(2000):
        media = tick / 10
        # Nothing for 15 s, then all of it at once.
        clock.observe(115.0 if 100 <= media < 115 else media, round(media * 1e6))
        assert clock.zero == pytest.approx(0.0, abs=1e-6)


def test_times_that_step_back_are_followed_as_soon_as_they_pass_the_last_one():
    clock = ArrivalClock()
    for tick in range(2000):
        media = tick / 10
        # Three seconds back at 100 s. FFmpeg never lists a time before the
        # last one: it adds a tick to that until the stream has caught up.
        held = 99.9 + (tick - 999) * 0.001
        clock.observe(media, round((media if media < 100 else max(held, media - 3)) * 1e6))
        assert clock.zero == pytest.approx(3.0 if tick >= 1030 else 0.0, abs=1e-6)


def test_frames_that_share_one_time_do_not_restart_the_clock():
    clock = ArrivalClock()
    for tick in range(600):
        # Eight frames at a time, all with one timestamp, every other batch late.
        late = 0.3 if tick // 8 % 2 else 0.0
        clock.observe(tick // 8 * 0.8 + late, tick // 8 * 800_000)
        assert clock.zero == pytest.approx(0.0, abs=1e-6)
    assert clock.rollback_at is None


def test_paced_repaired_dts_invalidates_the_clock_before_it_resumes():
    report = _report()
    _feed(report, b"#tb 0: 1/1000", 10)
    for frame in range(80):
        dts = frame * 100
        _feed(report, b"0,%d,%d,100,8,0xab" % (dts, dts), 10 + frame / 10)
    assert report.clock.rollback_at is None
    for i in range(1, 9):
        _feed(report, b"0,%d,%d,100,8,0xab" % (7900 + i, 7900 + i), 17.9 + i / 10)
    assert report.clock.rollback_at == pytest.approx(7.9)
    _feed(report, b"0,8000,8000,100,8,0xab", 26)
    assert report.clock.rollback_at == pytest.approx(7.9)
    assert report.zero() == pytest.approx(18)


def test_video_rollback_revokes_only_affected_cuts_through_replay_and_rediscovery(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    key = ("gate", "main")
    root = recorder._camera_dir(*key)
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    publisher.report = Mock(uncertain_start=False)
    publisher.report.recording_start.return_value = (50.0, 0.0)
    publisher.report.recording_cut.return_value = None
    publisher.clock_fault = recorder._remember_clock_fault
    recorder.processes[key] = (Mock(**{"poll.return_value": None}), threading.Event(), publisher)
    recorder._fragmented_keys.add(key)
    try:
        for seq in (0, 1):
            (publisher.directory / f"{seq:09d}.mp4").write_bytes(bytes([seq]) * 2048)
        publisher.journal.write_text("000000000.mp4,0,10\n")
        with patch("time.monotonic", return_value=50.0):
            publisher.publish()
        first, damaged = publisher.published_paths
        anchor = first_cut_epoch(first)
        rows = recorder._recording_rows_for_files(*key, [first, damaged], writer_closed=True)
        recorder._store_recording_rows(*key, rows)
        assert recorder.recording_at("gate", anchor + 17.901)["path"] == str(damaged)
        recorder._later_cut_results[key] = {damaged: (damaged, anchor + 10, 10)}
        assert recorder.open_recording("gate", anchor + 17.901)
        # The existing lease, stale validated row and closed probe all
        # predate the warning. None may reinstate the rejected clock.
        def invalidate_while_reading(_path):
            publisher.invalidate_clock(17.9)
            return "present"

        with patch.object(recorder, "_file_verdict", side_effect=invalidate_while_reading):
            assert recorder.recording_at("gate", anchor + 17.901) is None
        assert recorder.open_recording("gate", anchor + 17.901) is None
        assert recorder.recording_at("gate", anchor + 4)["path"] == str(first)
        (publisher.directory / "000000002.mp4").write_bytes(b"2" * 2048)
        publisher.journal.write_text("000000000.mp4,0,10\n000000001.mp4,10,20\n")
        publisher.publish(final=True)
        paths = list(publisher.published_paths)
        recorder._store_recording_rows(*key, rows)
        publisher.cleanup()
    finally:
        publisher.close()
    assert not publisher.directory.exists()
    for index in (tmp_path, tmp_path / "rebuilt"):
        reader = Recorder("ffmpeg", tmp_path, index_dir=index, segment_seconds=10)
        if index == tmp_path:
            assert reader.recording_at("gate", anchor + 17.901) is None
        reader._store_recording_rows(*key, reader._recording_rows_for_files(*key, paths, writer_closed=True))
        again = Recorder("ffmpeg", tmp_path, index_dir=index, segment_seconds=10)
        listing = again.recording_rows("gate")
        assert [r.get("timing_uncertain", False) for r in listing] == [False, True, True]
        assert all(r["playable"] and Path(r["path"]).stat().st_size == 2048 for r in listing)
        assert again.recording_at("gate", anchor + 4)["path"] == str(first)
        for t in (10, 17.900, 17.901, 22):
            assert again.recording_at("gate", anchor + t, request_refresh=False) is None
            assert again.recording_for_index_hole("gate", anchor + t) is None
        assert not again.recording_ranges_for_windows("gate", anchor + 12, anchor + 18, [(anchor + 12, anchor + 18)])
        grid = again.recording_grid_availability_between(["gate"], anchor + 10, anchor + 30)
        assert grid["gate"]["main"]["segment_count"] == 0
        assert again.recording_rows_between("gate", anchor + 10, anchor + 30, discover_missing=False) == []


@pytest.mark.parametrize("report_first", [True, False])
@pytest.mark.parametrize("failure", ["none", "media", "index"])
def test_late_rollback_uses_earliest_affected_cut_even_after_an_interrupted_flush(tmp_path, report_first, failure):
    from survng.app.recording_names import read_clock_fault

    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    publisher.report = Mock(uncertain_start=False)
    publisher.report.recording_start.return_value = (50.0, 0.0)
    publisher.report.recording_cut.return_value = None
    publisher.clock_fault = recorder._remember_clock_fault
    publisher.persist_clock = recorder._persist_clock_fault
    for seq in range(3):
        (publisher.directory / f"{seq:09d}.mp4").write_bytes(bytes([seq]) * 2048)
    publisher.journal.write_text("000000000.mp4,0,10\n000000001.mp4,10,20\n")
    with patch("time.monotonic", return_value=50):
        publisher.publish()
    first, second, third = publisher.published_paths
    rows = recorder._recording_rows_for_files("gate", "main", [first, second, third], writer_closed=True)
    recorder._store_recording_rows("gate", "main", rows)
    anchor = first_cut_epoch(first)
    publisher.invalidate_clock(17.9 if report_first else None, first_warning_cut=2)
    publisher.publish()
    publisher.invalidate_clock(None if report_first else 17.9, first_warning_cut=2)
    try:
        if failure == "none" or report_first:
            publisher.publish()
        else:
            broken = (patch("survng.app.recording_process.segments.write_clock_fault", side_effect=OSError("offline"))
                      if failure == "media" else patch.object(recorder, "_index_connection", side_effect=OSError("busy")))
            with broken, pytest.raises(OSError):
                publisher.publish()
    finally:
        publisher.close()
    fresh = Recorder("ffmpeg", tmp_path)
    assert fresh.recording_at("gate", anchor + 17.9) is None
    assert fresh.recording_at("gate", anchor + 4)["path"] == str(first)
    fresh._recover_recording_segments("gate", "main")
    assert not publisher.directory.exists()
    assert read_clock_fault(root, publisher.generation) == 1
    assert third.is_file() and second.is_file()


@pytest.mark.parametrize("stream,damaged", [
    ("vist#0:1/h264", True), ("vost#0:0/copy", True),
    ("aist#0:0/aac", False), ("aost#0:1/copy", False), ("vost#1:0/copy", False),
])
def test_only_video_warnings_from_the_recording_command_revoke_its_clock(tmp_path, stream, damaged):
    recorder = Recorder("ffmpeg", tmp_path)
    publisher = SegmentPublisher.start(tmp_path)
    publisher.clock_fault = recorder._remember_clock_fault
    try:
        lines = [f"[{stream} @ 0x1] DTS {i}, next:999 st:0 invalid dropping\n" for i in range(12)]
        recorder._monitor_ffmpeg_stderr(("gate", "main"), Mock(pid=1, stderr=iter(lines)), publisher=publisher)
        assert (publisher.generation in recorder._clock_faults) is damaged
    finally:
        publisher.close()


@pytest.mark.parametrize(("delayed", "published"), [
    ("report", 5), ("stderr", 5), ("late_warning", 5), ("report", 3), ("stderr", 4),
])
def test_shutdown_accounts_for_both_clock_readers_before_releasing_lease(tmp_path, delayed, published):
    from survng.app.recording_names import read_clock_fault

    recorder = Recorder("ffmpeg", tmp_path)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    publisher.clock_fault = recorder._remember_clock_fault
    publisher.persist_clock = recorder._persist_clock_fault
    publisher.report = Mock(reading=delayed == "report")
    publisher.report.recording_start.return_value = (time.monotonic(), 0.0)
    publisher.report.recording_cut.return_value = None
    for i in range(5):
        (publisher.directory / f"{i:09d}.mp4").write_bytes(bytes([i]) * 2048)
        if i + 1 == published:
            publisher.journal.write_text("".join(f"{j:09d}.mp4,{10*j},{10*j+10}\n" for j in range(i)))
            publisher.publish()
    # FFmpeg can close several more cuts before the publisher next polls.
    publisher.journal.write_text("".join(f"{i:09d}.mp4,{10*i},{10*i+10}\n" for i in range(5)))
    paths = list(publisher.published_paths)
    rows = recorder._recording_rows_for_files("gate", "main", paths, writer_closed=True)
    recorder._store_recording_rows("gate", "main", rows)
    start = first_cut_epoch(paths[0])
    publisher.stderr_reader = Mock()
    publisher.stderr_reader.is_alive.return_value = delayed == "stderr"
    if delayed == "late_warning":
        publisher.stderr_reader.join.side_effect = lambda **kw: publisher.invalidate_clock(None, first_warning_cut=3)
    deferred = Mock()
    process = Mock()
    process.poll.return_value = 0
    publisher.run(process, threading.Event(), 10, Mock(), deferred)
    publisher.report.join.assert_called_once()
    publisher.stderr_reader.join.assert_called_once()
    first = 3 if delayed == "late_warning" else 4
    if published < 5:
        recorder._recover_recording_segments("gate", "main")
        paths = sorted(root.glob("????-??-??/??/*.mp4"))
        assert len(paths) == 5
        rows = recorder._recording_rows_for_files("gate", "main", paths, writer_closed=True)
        recorder._store_recording_rows("gate", "main", rows)
    for reader in (recorder, Recorder("ffmpeg", tmp_path)):
        visible = reader.recording_rows_between("gate", start, start + 50, discover_missing=False)
        assert len(visible) == first
        assert reader.recording_at("gate", start + 10 * first - 1)["path"] == str(paths[first - 1])
        assert reader.recording_at("gate", start + 10 * first + 1) is None
    assert read_clock_fault(root, publisher.generation) == first
    assert Recorder("ffmpeg", tmp_path)._clock_faults[publisher.generation] == first
    assert not list(recorder.index_path.parent.glob(".pending-clock-*"))
    if delayed != "late_warning":
        assert publisher.clock_health["clock_warning"] == "incomplete_reports"
        deferred.assert_called_once()
        if published == 5:
            assert publisher.directory.exists()


def test_clock_marker_retry_syncs_the_directory_and_never_relaxes_a_cutoff(tmp_path):
    from survng.app.recording_names import read_clock_fault, untrusted_recording_path, write_clock_fault

    generation = "b" * 32
    directory = tmp_path / "2026-12-27" / "07"
    directory.mkdir(parents=True)
    path = directory / f"20261227-070000.000000+0000-{generation}-000000002.mp4"
    with patch("os.fsync", side_effect=[None, OSError("directory unavailable")]), pytest.raises(OSError):
        write_clock_fault(tmp_path, generation, 2)
    assert untrusted_recording_path(path)
    with patch("os.fsync", wraps=os.fsync) as sync:
        write_clock_fault(tmp_path, generation, 3)
        sync.assert_called_once()
    assert read_clock_fault(tmp_path, generation) == 2
    assert not untrusted_recording_path(path.with_name(path.name.replace(generation, "c" * 32)))
    assert not list(tmp_path.glob(".clock-*"))
    marker = tmp_path / f".survng-untimed-{generation}"
    marker.write_bytes(b"99")
    assert read_clock_fault(tmp_path, generation) == 0
    marker.unlink()
    marker.mkdir()
    assert untrusted_recording_path(path)


def test_unreadable_marker_suspends_cached_timing_and_a_verified_rescan_restores_it(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    root = recorder._camera_dir("gate", "main")
    generation = "e" * 32
    path = root / "2026-12-27" / "07" / f"20261227-070000.000000+0000-{generation}-000000001.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x" * 2048)
    anchor = recorder.recording_start_epoch(path)

    def scan():
        return recorder._recording_rows_for_files("gate", "main", [path], writer_closed=True)

    def available():
        return recorder.recording_rows_between("gate", anchor, anchor + 5, discover_missing=False)

    recorder._store_recording_rows("gate", "main", scan())
    assert len(available()) == 1
    marker = root / f".survng-untimed-{generation}"
    marker.mkdir()
    assert not scan()
    assert not available()
    marker.rmdir()
    assert scan()
    assert len(available()) == 1


@pytest.mark.parametrize("retry", ["periodic", "range"])
@pytest.mark.parametrize("cutoff", [None, 2])
def test_historical_marker_retry_restores_only_verified_files(tmp_path, retry, cutoff):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    root = recorder._camera_dir("gate", "main")
    directory = root / "2020-01-01" / "07"
    directory.mkdir(parents=True)
    generation = "d" * 32
    for i in range(5):
        name = f"20200101-0700{i}0.000000+0000-{generation}-{i:09d}.mp4"
        (directory / name).write_bytes(b"x" * 2048)
    start = recorder.recording_start_epoch(min(directory.iterdir()))

    def visible(discover=False):
        return recorder.recording_rows_between("gate", start, start + 50, discover_missing=discover)

    recorder.reconcile_storage_index(full=True)
    assert len(visible()) == 5
    marker = root / f".survng-untimed-{generation}"
    marker.mkdir()
    recorder.reconcile_storage_index(full=True)
    assert not visible()
    marker.rmdir()
    if cutoff is not None:
        marker.write_text(f"{cutoff}\n")
    assert not visible()  # An index-only lookup must not poll the volume.
    if retry == "periodic":
        recorder.refresh_recording_index({"gate": Mock(record=True, record_sub=False)}, run_maintenance=False)
    else:
        assert len(visible(discover=True)) == (5 if cutoff is None else cutoff)
    assert len(visible()) == (5 if cutoff is None else cutoff)


@pytest.mark.parametrize("replacement", [False, True])
def test_fourth_rollback_is_deferred_until_budget_recovers_for_the_same_writer(tmp_path, replacement):
    from collections import deque

    recorder = Recorder("ffmpeg", tmp_path)
    key = ("gate", "main")
    wanted = {key: Mock()}
    recorder._timestamp_rollover_history[key] = deque([10.0, 20.0, 30.0])
    recorder.processes[key] = (Mock(pid=101), threading.Event(), Mock())
    with (
        patch("time.monotonic", return_value=35.0) as now,
        patch.object(recorder, "stop") as stop,
        patch.object(recorder, "start") as start,
    ):
        assert recorder._request_timestamp_rollover(key, 101, "compressed_dts")
        assert recorder._request_timestamp_rollover(key, 101, "invalid_dts")
        now.return_value = 309.9
        recorder._apply_timestamp_rollovers(wanted)
        stop.assert_not_called()
        assert recorder.timestamp_health()[key]["rollover_pending"]
        assert recorder.timestamp_health()[key]["rate_limited"] == 1
        if replacement:
            recorder.processes[key] = (Mock(pid=102), threading.Event(), Mock())
        now.return_value = 310.1
        recorder._apply_timestamp_rollovers(wanted)
        recorder._apply_timestamp_rollovers(wanted)
        assert stop.call_count == start.call_count == int(not replacement)
        assert not recorder.timestamp_health()[key]["rollover_pending"]


def test_early_rollback_survives_reconcile_during_process_registration(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    key = ("gate", "main")
    wanted = {key: Mock()}
    recorder._starting.add(key)
    recorder._request_timestamp_rollover(key, 101, "compressed_dts")
    with patch.object(recorder, "stop") as stop, patch.object(recorder, "start") as start:
        recorder._apply_timestamp_rollovers(wanted)
        stop.assert_not_called()
        recorder.processes[key] = (Mock(pid=101), threading.Event(), Mock())
        recorder._starting.clear()
        recorder._apply_timestamp_rollovers(wanted)
        stop.assert_called_once_with("gate", "main")
        start.assert_called_once_with(wanted[key], "main")


def test_late_old_clock_report_cannot_replace_a_live_rollover_request(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    key = ("gate", "main")
    recorder.processes[key] = (Mock(pid=2), threading.Event(), Mock())
    recorder._request_timestamp_rollover(key, 2, "invalid_dts")
    recorder._request_timestamp_rollover(key, 1, "compressed_dts")
    assert recorder._timestamp_rollover_pending[key] == (2, "invalid_dts")


def test_a_stream_that_falls_behind_for_good_is_followed_before_the_window_ends():
    clock = ArrivalClock()
    for tick in range(6000):
        media = tick / 10
        clock.observe(media + (1.07 if media >= 100 else 0.0), round(media * 1e6))
        if 130 < media < 390:
            assert clock.zero == pytest.approx(0.82, abs=0.01)
    assert clock.zero == pytest.approx(1.07, abs=0.01)


@pytest.mark.parametrize(("rate", "usable"), [(0.9995, True), (0.995, True), (0.96, False), (0.4, False)])
def test_a_stream_that_is_not_real_time_gives_no_time(rate, usable):
    clock = ArrivalClock()
    for tick in range(9000):
        clock.observe(tick / 10, round(tick / 10 * rate * 1e6))
        if tick > 200 and usable:
            assert tick / 10 - (clock.zero + tick / 10 * rate) < 0.4
        elif tick > 200:
            assert clock.zero is None


# --- When a recording started -------------------------------------------------


def test_the_start_waits_until_the_clock_has_settled():
    report = _report()
    _feed(report, HEADER, 0.0)
    with patch("survng.app.packet_report.time.monotonic", return_value=100.0) as now:
        assert report.recording_start(seen=99.0, final=False) is None
        _feed(report, _line(0, key=True), 100.0)
        assert report.recording_start(seen=99.0, final=False) is None
        _feed(report, _line(90000), 100.2)
        now.return_value = 101.0
        zero, origin = report.recording_start(seen=99.0, final=False)
    assert (zero, origin) == (pytest.approx(99.2), 0.0)


@pytest.mark.parametrize(("delay", "pause", "uncertain"), [(0, 0, False), (2.4, 0, True), (2.4, 2, True)])
def test_a_step_during_probing_does_not_predate_the_first_packet(delay, pause, uncertain):
    report = _report()
    _feed(report, b"#tb 0: 1/1000", 5.0)
    # The first five seconds arrive in a burst. The camera moved forward
    # two seconds after the first four seconds of real input.
    for frame in range(61):
        pts = frame * 100 + (2000 if frame >= 40 else 0)
        _feed(report, b"0,%d,%d,100,8,0xab" % (pts, pts), delay + pause + max(5.0, frame / 10))
    zero, origin = report.recording_start(seen=5, final=True)
    assert report.uncertain_start is uncertain
    if not uncertain:
        assert zero + origin == pytest.approx(delay)
    shifted, key, jumped = report.recording_cut(4.0, 0.0)
    assert jumped and shifted + key == pytest.approx(delay + pause + 4.0)


@pytest.mark.parametrize("pause", [0.0, 1.0, 2.0])
def test_an_observed_start_distinguishes_wall_gaps_from_skipped_timestamps(pause):
    report = _report()
    _feed(report, b"#tb 0: 1/1000", 100.0)
    for frame in range(61):
        pts = frame * 100 + (2000 if frame >= 40 else 0)
        wall = 100.0 + frame / 10 + (pause if frame >= 40 else 0.0)
        _feed(report, b"0,%d,%d,100,8,0xab" % (pts, pts), wall)
    zero, origin = report.recording_start(seen=100, final=True)
    assert not report.uncertain_start
    assert zero + origin == pytest.approx(100.0)
    shifted, key, jumped = report.recording_cut(4.0, 0.0)
    assert jumped and shifted + key == pytest.approx(104.0 + pause)


@pytest.mark.parametrize("audio_lead", [0, 64])
def test_reordered_keyframes_use_the_csv_time_base(audio_lead):
    report = _report(audio=bool(audio_lead))
    _feed(report, b"#tb 0: 1/1000", 100.0)
    if audio_lead:
        _feed(report, b"#tb 1: 1/1000\n1,0,0,64,8,0xab", 100.0, pipe=1)
    for dts, pts in ((-200, 0), (-100, 300), (7500, 7900), (7600, 7700), (7700, 7800), (9800, 10000)):
        flags = b"" if pts in (0, 10000) else b", F=0x0"
        _feed(report, b"0,%d,%d,100,8,0xab" % (dts + audio_lead, pts + audio_lead) + flags,
              100.0 + (dts + 200 - (2000 if dts == 9800 else 0)) / 1000)
    zero, key, jumped = report.recording_cut(8.2, 0)
    assert jumped and key == pytest.approx(10.2)
    assert zero + key == pytest.approx(108.0 + audio_lead / 1000)


def test_a_silent_report_gives_way_after_three_seconds_or_at_exit():
    report = _report()
    with patch("survng.app.packet_report.time.monotonic", return_value=102.0) as now:
        assert report.recording_start(seen=100.0, final=False) is None
        assert report.recording_start(seen=100.0, final=True) is False
        now.return_value = 103.0
        assert report.recording_start(seen=100.0, final=False) is False


def test_a_long_wait_for_a_keyframe_does_not_fall_back():
    report = _report()
    _feed(report, HEADER, 0.0)
    for tenth in range(90):
        _feed(report, _line(tenth * 9000), 100.0 + tenth / 10)
    with patch("survng.app.packet_report.time.monotonic", return_value=109.0):
        assert report.recording_start(seen=100.0, final=False) is None
        _feed(report, _line(810000, key=True), 109.0)
        zero, origin = report.recording_start(seen=100.0, final=False)
    assert (zero, origin) == (pytest.approx(100.0), 9.0)


@pytest.mark.parametrize(("audio", "origin"), [(True, 0.5), (False, 2.0)])
def test_the_first_file_starts_at_its_first_written_packet(audio, origin):
    report = _report(audio=audio)
    _feed(report, HEADER, 0.0)
    _feed(report, _line(0) + _line(180000, key=True), 100.0)
    if audio:
        _feed(report, HEADER + _line(0) + _line(8000, stream=1, key=True), 100.0, pipe=1)
    with patch("survng.app.packet_report.time.monotonic", return_value=101.0):
        assert report.recording_start(seen=100.0, final=False)[1] == origin


def test_audio_that_was_announced_but_never_comes_costs_three_seconds():
    report = _report(audio=True)
    _feed(report, HEADER, 0.0)
    _feed(report, _line(0) + _line(180000, key=True), 100.0)
    with patch("survng.app.packet_report.time.monotonic", return_value=102.9) as now:
        assert report.recording_start(seen=100.0, final=False) is None
        now.return_value = 103.0
        assert report.recording_start(seen=100.0, final=False)[1] == 2.0


def _published(publisher: SegmentPublisher) -> list[float]:
    return [Recorder.recording_start_epoch(Mock(), path) for path in publisher.published_paths]


def test_only_the_first_name_carries_the_wait_for_a_keyframe(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = Mock()
    publisher.report.recording_cut.side_effect = lambda end, previous: (50.0, end, False)
    publisher.report.recording_start.return_value = None
    names = []
    try:
        first = publisher.directory / "000000000.mp4"
        first.write_bytes(b"first")
        publisher.publish()
        assert not publisher.published_paths and publisher.anchor is None and first.exists()
        publisher.report.recording_start.return_value = (50.0, 1.8)
        with patch("time.time", return_value=1_800_000_000.0), patch("time.monotonic", return_value=52.0):
            publisher.publish()
        assert publisher.started == 50.0
        publisher.journal.write_text("000000000.mp4,0,7.8\n")
        (publisher.directory / "000000001.mp4").write_bytes(b"second")
        publisher.publish()
        names = [path.name for path in publisher.published_paths]
        starts = [first_cut_epoch(publisher.published_paths[0]), publisher._epoch(1, 7.8)]
        assert starts == pytest.approx([1_799_999_998.0 + 1.8, 1_799_999_998.0 + 7.8], abs=1e-6)
    finally:
        publisher.close()
    # A crash now must derive the same names from what is on disk.
    replay = SegmentPublisher(publisher.directory, create=False)
    try:
        assert [replay._destination(0, 0.0).name, replay._destination(1, 7.8).name] == names
    finally:
        replay.close()


def test_later_packets_improve_every_cut_but_the_first(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = Mock()
    publisher.report.recording_start.return_value = (50.0, 1.8)
    names, starts = [], []
    try:
        with patch("time.time", return_value=1_800_000_000.0), patch("time.monotonic", return_value=50.0):
            (publisher.directory / "000000000.mp4").write_bytes(b"cut")
            publisher.publish()
        # An earlier packet by the first cut, a still earlier one by the second.
        for sequence, zero in ((1, 49.94), (2, 49.92), (3, 49.92)):
            publisher.report.recording_cut.side_effect = lambda end, previous, zero=zero: (zero, end, False)
            with publisher.journal.open("a") as journal:
                journal.write(f"{sequence - 1:09d}.mp4,{(sequence - 1) * 10},{sequence * 10}\n")
            (publisher.directory / f"{sequence:09d}.mp4").write_bytes(b"cut")
            with patch("time.monotonic", return_value=50.0 + sequence * 10):
                publisher.publish()
        names = [path.name for path in publisher.published_paths]
        starts = [first_cut_epoch(publisher.published_paths[0]), *(publisher._epoch(i, i * 10) for i in (1, 2, 3))]
        # Updating the first adjustment still leaves a unique record per cut.
        assert [sequence for sequence, _, _ in publisher.adjustments] == [0, 1, 2]
    finally:
        publisher.close()
    assert [start - 1_800_000_000.0 for start in starts] == pytest.approx([1.8, 9.94, 19.92, 29.92], abs=1e-6)
    replay = SegmentPublisher(publisher.directory, create=False)
    try:
        assert [replay._destination(i, i * 10).name for i in range(4)] == names
    finally:
        replay.close()


@pytest.mark.parametrize("cut", [10, 120])
def test_keyframe_after_a_timestamp_gap_anchors_one_cut_even_on_replay(tmp_path, cut):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = report = _report()
    publisher.correct = Mock()
    with patch("time.time", return_value=1_800_000_000.0), patch("time.monotonic", return_value=101.0) as now:
        _feed(report, HEADER + _line(0, key=True), 100.0)
        (publisher.directory / "000000000.mp4").touch()
        publisher.publish()
        # The camera skips two seconds of timestamps, without a wall-clock gap.
        _feed(report, _line((cut - 2) * 90000 - 9000), 100.0 + cut - 2.1)
        _feed(report, _line(cut * 90000, key=True), 100.0 + cut - 2)
        now.return_value = 100.0 + cut
        publisher.journal.write_text(f"000000000.mp4,0,{cut - 2}\n")
        (publisher.directory / "000000001.mp4").touch()
        publisher.publish()
        starts = _published(publisher)
        assert starts[1] - starts[0] == pytest.approx(cut - 2, abs=1e-6)
        _feed(report, _line(2 * cut * 90000 - 9000), 100.0 + 2 * cut - 2.1)
        _feed(report, _line(2 * cut * 90000, key=True), 100.0 + 2 * cut - 2)
        now.return_value = 100.0 + 2 * cut
        with publisher.journal.open("a") as journal:
            journal.write(f"000000001.mp4,{cut},{2 * cut}\n")
        (publisher.directory / "000000002.mp4").touch()
        publisher.publish()
        assert _published(publisher)[2] - starts[1] == pytest.approx(cut, abs=1e-6)
        assert all(path != publisher.published_paths[1] for path, _ in publisher.closed_starts)
    publisher.close()
    replay = SegmentPublisher(publisher.directory, create=False)
    try:
        assert replay.recovered_tail() == list(publisher.published_paths)
    finally:
        replay.close()


def test_a_jump_within_a_cut_does_not_move_earlier_cuts(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = report = _report()
    try:
        with patch("time.time", return_value=1_800_000_000.0), patch("time.monotonic", return_value=101.0) as now:
            _feed(report, HEADER + _line(0, key=True), 100.0)
            (publisher.directory / "000000000.mp4").touch()
            publisher.publish()
            # Both cuts are waiting for the same publisher poll. The camera
            # stepped forward during the second one, before the next keyframe.
            for tenth in range(1, 181):
                pts = tenth if tenth < 150 else tenth + 20
                _feed(report, _line(pts * 9000, key=pts % 10 == 0), 100.0 + tenth / 10)
            now.return_value = 119.0
            publisher.journal.write_text("000000000.mp4,0,10\n000000001.mp4,10,20\n")
            for i in (1, 2):
                (publisher.directory / f"{i:09d}.mp4").touch()
            publisher.publish()
            start, first, second = _published(publisher)
            assert [first - start, second - start] == pytest.approx([10, 18], abs=1e-6)
    finally:
        publisher.close()


def test_uncertain_cut_withholds_only_its_timed_reads(tmp_path, caplog):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=6)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True, exist_ok=True)
    publisher = SegmentPublisher.start(root)
    publisher.report = report = _report()
    key = ("gate", "main")
    recorder.processes[key] = (Mock(**{"poll.return_value": None}), threading.Event(), publisher)
    recorder._fragmented_keys.add(key)
    try:
        _feed(report, b"#tb 0: 1/1000", 7.4)
        for frame in range(61):
            pts = frame * 100 + (2000 if frame >= 40 else 0)
            _feed(report, b"0,%d,%d,100,8,0xab" % (pts, pts), 2.4 + max(5.0, frame / 10))
        (publisher.directory / "000000000.mp4").write_bytes(b"m" * 2048)
        with patch("time.monotonic", return_value=8.5):
            publisher.publish()
            assert "gate/main" in next(
                message for message in caplog.messages if "unresolved clock gap" in message
            )
            first = _published(publisher)[0]
            assert recorder.open_recording("gate", first + 1) is None
            publisher.journal.write_text("000000000.mp4,0,4\n")
            (publisher.directory / "000000001.mp4").write_bytes(b"m" * 2048)
            publisher.publish()
            assert recorder.open_recording("gate", first + 1) is None
            next_row = recorder.open_recording("gate", first + 5)
            assert next_row and next_row["start_epoch"] == pytest.approx(first + 4, abs=1e-6)
            paths = list(publisher.published_paths)
            rows = recorder._recording_rows_for_files(*key, paths, writer_closed=True)
            recorder._store_recording_rows(*key, rows)
            assert len(recorder.recording_rows("gate")) == 2
            timed = recorder.recording_rows_between("gate", first, first + 6, discover_missing=False)
            assert [row["path"] for row in timed] == [str(paths[1])]
            with patch.object(recorder, "request_recording_edge_refresh") as refresh:
                for request in (False, True):
                    assert recorder.recording_at("gate", first + 1, request_refresh=request) is None
                    assert recorder.recording_at("gate", first + 5, request_refresh=request)["path"] == str(paths[1])
                refresh.assert_not_called()
    finally:
        publisher.close()

    # A stopped recorder, a fresh reader and replay all see the same file
    # identity. None can promote approximate media into time evidence.
    del recorder.processes[key]
    replay = SegmentPublisher(publisher.directory, create=False)
    try:
        assert replay.recovered_tail() == paths
        assert replay._destination(0, 0) == paths[0]
    finally:
        replay.close()
    assert uncertain_recording_time(paths[0]) and not uncertain_recording_time(paths[1])
    assert first_cut_epoch(paths[0]) == first
    assert RecordingRetentionService._timing_generation(str(paths[0])) == publisher.generation
    assert RecordingLinks(tmp_path, None, Mock()).reason(Mock(), str(paths[0])) == "unverified"
    for reader in (recorder, Recorder("ffmpeg", tmp_path, segment_seconds=6)):
        listed = reader.recording_rows("gate")
        assert len(listed) == 2 and listed[0]["timing_uncertain"]
        assert paths[0].is_file() and listed[0]["playable"]
        with patch.object(reader, "request_recording_edge_refresh") as refresh:
            assert reader.recording_at("gate", first + 1) is None
            assert reader.recording_at("gate", first + 5)["path"] == str(paths[1])
            refresh.assert_not_called()
        assert reader.recording_for_index_hole("gate", first + 1) is None
        assert reader.recording_rows_between("gate", first, first + 2) == []
        assert not reader.recording_ranges_for_windows("gate", first, first + 2, [(first, first + 2)])
        grid = reader.recording_grid_availability_between(["gate"], first, first + 2)
        assert grid["gate"]["main"]["segment_count"] == 0


def test_recovery_reads_existing_clock_adjustments(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.close()
    header = f"SurvNG segments v1 {publisher.generation}\n1800000000.0".encode()
    publisher.owner.write_bytes(header.ljust(128) + struct.pack(">Qd", 1, -0.06))
    replay = SegmentPublisher(publisher.directory, create=False)
    try:
        assert replay._epoch(1, 10.0) == pytest.approx(1_800_000_009.94, abs=1e-6)
    finally:
        replay.close()


def test_names_stay_bounded_when_the_packet_list_ends(tmp_path):
    """FFmpeg lists nothing more after a camera's clock jumped. The files go on."""
    publisher, now, errors = SegmentPublisher.start(tmp_path), 0.0, []
    publisher.report = report = _report()
    try:
        with patch("time.time", lambda: 1_800_000_000.0 + now), patch("time.monotonic", lambda: now):
            for sequence in range(900):
                offset = sequence * 10
                # A clock 0.05% slow, and 4 s that are missing at ten minutes.
                now = offset * 1.0005 + (4.0 if sequence >= 60 else 0.0)
                if sequence < 60:
                    _feed(report, HEADER + _line(offset * 90000, key=True), now)
                now += 1.5 if not sequence else 0.0
                if sequence:
                    with publisher.journal.open("a") as journal:
                        journal.write(f"{sequence - 1:09d}.mp4,{offset - 10},{offset}\n")
                (publisher.directory / f"{sequence:09d}.mp4").write_bytes(b"cut")
                publisher.publish()
                errors.append(publisher._epoch(sequence, offset) - 1_800_000_000.0 - now)
    finally:
        publisher.close()
    assert max(map(abs, errors[1:60])) < 0.2
    assert -4.5 < min(errors) and errors[-1] > -2.1  # on the way back to one second


@pytest.mark.parametrize("written", [0, 90, 130])
def test_a_failed_start_write_leaves_no_start_behind(tmp_path, written):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = Mock()
    publisher.report.recording_start.return_value = (50.0, 1.8)
    (publisher.directory / "000000000.mp4").write_bytes(b"first")
    real = os.pwrite

    def partial(fd, data, offset):
        if written:
            real(fd, data[:written], offset)
        raise OSError("full")

    try:
        with patch("survng.app.recording_process.segments.os.pwrite", partial), pytest.raises(OSError):
            publisher.publish()
        assert publisher.anchor is None and not publisher.published_paths and not publisher.adjustments
        assert publisher.owner.read_bytes() == publisher.header
        publisher.publish()
        assert list(publisher.adjustments) == [(0, 1.8, 0.0), (1, 0.0, 0.0)]
        assert len(publisher.published_paths) == 1
    finally:
        publisher.close()


def test_a_crash_before_the_second_cut_does_not_shift_later_cuts(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    publisher.report = Mock()
    publisher.report.recording_start.return_value = (50.0, 1.8)
    (publisher.directory / "000000000.mp4").write_bytes(b"first")
    with patch("time.time", return_value=1_800_000_000.0), patch("time.monotonic", return_value=50.0):
        publisher.publish()
    # FFmpeg outlived the publisher by two more cuts.
    publisher.journal.write_text("000000000.mp4,0,11.8\n000000001.mp4,11.8,21.8\n")
    for sequence in (1, 2):
        (publisher.directory / f"{sequence:09d}.mp4").write_bytes(b"later")
    publisher.close()
    queued: list[Path] = []
    SegmentPublisher.recover(tmp_path, verified=lambda _: True, queue=queued.extend)
    starts = sorted(first_cut_epoch(path) or Recorder.recording_start_epoch(Mock(), path) for path in queued)
    assert [start - 1_800_000_000.0 for start in starts] == pytest.approx([1.8, 11.8, 21.8], abs=1e-3)


def test_a_crash_before_the_anchor_uses_when_the_recorder_started(tmp_path):
    publisher = SegmentPublisher.start(tmp_path)
    staged = publisher.directory / "000000000.mp4"
    staged.write_bytes(b"ten seconds of video")
    os.utime(publisher.owner, (1_800_000_000, 1_800_000_000))
    os.utime(staged, (1_800_000_011, 1_800_000_011))
    publisher.close()
    queued: list[Path] = []
    SegmentPublisher.recover(tmp_path, verified=lambda _: True, queue=queued.extend)
    assert [first_cut_epoch(path) for path in queued] == [1_800_000_000.0]
    assert uncertain_recording_time(queued[0])


@pytest.mark.parametrize("source", ["absent", "silent", "crash", "legacy_crash"])
def test_only_a_crash_before_local_observation_leaves_recovered_files_untimed(tmp_path, source):
    recorder = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    root = recorder._camera_dir("gate", "main")
    root.mkdir(parents=True)
    publisher = SegmentPublisher.start(root)
    directory = publisher.directory
    for i in range(2):
        (directory / f"{i:09d}.mp4").write_bytes(bytes([i]) * 2048)
    publisher.journal.write_text("000000000.mp4,0,10\n000000001.mp4,10,20\n")
    if source == "silent":
        publisher.report = _report()
    if source.endswith("crash"):
        publisher.close()
        if source == "legacy_crash":
            publisher.owner.write_bytes(publisher.header.replace(b" v2 ", b" v1 "))
        publisher = SegmentPublisher(directory, create=False)
    untimed = source.endswith("crash")
    # A published link must already identify the clock provenance before the
    # publisher removes the private file or writes its index checkpoint.
    try:
        with patch.object(Path, "unlink", side_effect=OSError("crash after link")), pytest.raises(OSError):
            publisher.publish(final=True)
        first, = root.glob("????-??-??/??/*.mp4")
        assert uncertain_recording_time(first) is untimed
    finally:
        publisher.close()
    queued = []
    SegmentPublisher.recover(root, verified=lambda _: True, queue=queued.extend)
    assert len(queued) == 2 and queued[0] == first
    assert len(list(root.glob("????-??-??/??/*.mp4"))) == 2
    assert all(uncertain_recording_time(path) is untimed for path in queued)
    assert [path.read_bytes() for path in queued] == [bytes([i]) * 2048 for i in range(2)]
    rows = recorder._recording_rows_for_files("gate", "main", queued, writer_closed=True)
    recorder._store_recording_rows("gate", "main", rows)
    start = first_cut_epoch(first)
    reader = Recorder("ffmpeg", tmp_path, segment_seconds=10)
    assert all(bool(r.get("timing_uncertain")) is untimed and r["playable"] for r in reader.recording_rows("gate"))
    assert len(reader.recording_rows("gate")) == 2
    assert len(reader.recording_rows_between("gate", start, start + 20, discover_missing=False)) == (0 if untimed else 2)
    for offset in (1, 3, 5, 9, 11, 19):
        assert (reader.recording_at("gate", start + offset, request_refresh=False) is None) is untimed
        if untimed:
            assert reader.recording_for_index_hole("gate", start + offset) is None


def test_uncertain_provenance_is_not_inferred_from_legacy_recording_names():
    stamp = "20261225-085501.000000+0000"
    suffix = f"-{'f' * 32}-000000001.mp4"
    assert not uncertain_recording_time(stamp + suffix)
    assert not uncertain_recording_time(stamp + "-approximate" + suffix)
    assert not uncertain_recording_time("/tmp/unanchored/" + stamp + suffix)
    assert not uncertain_recording_time("gate-unanchored" + suffix)


# --- The recorder's command ---------------------------------------------------


def test_the_report_only_counts_its_own_timestamp_complaints(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    lines = [f"[vost#1:0/copy @ 0x1] Non-monotonic DTS; previous: {i}, current: 1; changing to {i}.\n" for i in range(50)]
    recorder._monitor_ffmpeg_stderr(("gate", "main"), Mock(pid=1, stderr=iter(lines)))
    assert recorder.timestamp_health() == {}
    lines = [line.replace("vost#1:0", "vost#0:0") for line in lines]
    recorder._monitor_ffmpeg_stderr(("gate", "main"), Mock(pid=1, stderr=iter(lines)))
    assert recorder.timestamp_health()[("gate", "main")]["discontinuities"] == 1


def test_concurrent_camera_starts_share_one_probe_per_executable(monkeypatch):
    monkeypatch.setattr(packet_report, "_supported", {})
    start = threading.Barrier(8)

    def supported(_):
        start.wait(timeout=5)
        return packet_reports_supported("ffmpeg")

    def listing(*args, **kwargs):
        time.sleep(0.05)
        return Mock(stdout=" E fifo\n E framecrc\n -drop")

    with patch("survng.app.packet_report.subprocess.run", side_effect=listing) as run, ThreadPoolExecutor(8) as pool:
        assert all(pool.map(supported, range(8)))
        assert run.call_count == 2


def test_an_ffmpeg_without_the_muxers_is_asked_once_and_not_used(monkeypatch):
    monkeypatch.setattr(packet_report, "_supported", {})
    listing = Mock(stdout="  E  fifo            FIFO queue pseudo-muxer\n  E  uncodedframecrc x\n")
    with patch("survng.app.packet_report.subprocess.run", return_value=listing) as run:
        assert not packet_reports_supported("old-ffmpeg")
        assert not packet_reports_supported("old-ffmpeg")
        assert run.call_count == 2
        listing.stdout += "  E  framecrc        framecrc testing\n"
        listing.stdout += "Bit stream filter noise\n  -amount  <string>\n"
        assert not packet_reports_supported("no-condition-ffmpeg")
        listing.stdout += "  -drop    <string>\n"
        assert packet_reports_supported("new-ffmpeg")


def test_slow_packet_probe_shares_three_seconds_between_checks(monkeypatch):
    monkeypatch.setattr(packet_report, "_supported", {})
    clock = Mock()
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(packet_report, "time", clock)
    timeouts = []

    def probe(*args, timeout, **kwargs):
        timeouts.append(timeout)
        clock.monotonic.return_value = 102.0
        return Mock(stdout=" E fifo\n E framecrc\n -drop")

    with patch("survng.app.packet_report.subprocess.run", side_effect=probe):
        assert packet_reports_supported("starting-ffmpeg") is True
    assert timeouts == pytest.approx([3.0, 1.0])


def test_timed_out_packet_probe_retries_without_blocking_camera_starts(monkeypatch):
    monkeypatch.setattr(packet_report, "_supported", {})
    retrying = threading.Event()
    release = threading.Event()

    def probe(*args, **kwargs):
        if run.call_count == 1:
            assert 2.9 < kwargs["timeout"] <= 3.0
            raise subprocess.TimeoutExpired("ffmpeg", kwargs["timeout"])
        assert kwargs["timeout"] == 5
        retrying.set()
        assert release.wait(3)
        return Mock(stdout=" E fifo\n E framecrc\n -drop")

    with patch("survng.app.packet_report.subprocess.run", side_effect=probe) as run:
        try:
            assert packet_reports_supported("slow-ffmpeg") is None
            assert retrying.wait(1)
            assert packet_reports_supported("slow-ffmpeg") is None
            assert run.call_count == 2
        finally:
            release.set()
        deadline = time.monotonic() + 2
        while packet_reports_supported("slow-ffmpeg") is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert packet_reports_supported("slow-ffmpeg") is True
        assert run.call_count == 3


# --- Real FFmpeg --------------------------------------------------------------


@pytest.fixture(scope="module")
def ffmpeg():
    path = shutil.which("ffmpeg")
    if not path or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg unavailable")
    if not packet_reports_supported(path):
        pytest.skip("ffmpeg cannot list packets")
    return path


@pytest.fixture(scope="module")
def joined_live(ffmpeg, tmp_path_factory):
    """Streams joined 1.2 s into a 2 s GOP, as a recorder joins a camera."""
    root = tmp_path_factory.mktemp("joined")
    full, joined = root / "full.ts", {}
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=14",
        "-f", "lavfi", "-i", "sine=r=16000:duration=14", "-c:v", "libx264", "-preset", "ultrafast",
        "-g", "20", "-bf", "0", "-c:a", "aac", str(full),
    ], check=True, timeout=30)
    for name, maps in (("audio", ["-map", "0"]), ("silent", ["-map", "0:v"])):
        joined[name] = root / f"{name}.nut"
        drop = "noise=drop='lt(pts*tb,1.2+startpts*tb)'"
        subprocess.run([
            ffmpeg, "-v", "error", "-i", str(full), *maps, "-c", "copy", "-copyinkf",
            "-bsf:v", drop, *(["-bsf:a", drop] if name == "audio" else []), str(joined[name]),
        ], check=True, timeout=30)
    return joined


def _recorder(tmp_path, ffmpeg, source, audio):
    recorder = Recorder(ffmpeg, tmp_path, segment_seconds=2)
    camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main")
    patches = (
        patch.object(recorder, "_audio_output_args", return_value=["-map", "0:a:0?", "-c:a", "copy"] if audio else []),
        patch("survng.app.recording_process.recorder.ffmpeg_input_args", return_value=["-re", "-i", str(source)]),
    )
    return recorder, camera, patches


@pytest.mark.parametrize("kind", ["audio", "silent"])
def test_a_recording_is_named_after_when_its_video_arrived(tmp_path, ffmpeg, joined_live, kind):
    recorder, camera, patches = _recorder(tmp_path, ffmpeg, joined_live[kind], kind == "audio")
    with patches[0], patches[1]:
        launched = time.time()
        recorder.start(camera)
        process, _stop, keeper = recorder.processes[("gate", "main")]
        try:
            time.sleep(1.0)
            # The real command line, read back from the process table.
            assert recorder._owned_ffmpeg_recorders({("gate", "main")}) == {("gate", "main"): [process.pid]}
            time.sleep(6.5)
            before = time.monotonic()
        finally:
            recorder.stop("gate")
    assert process.poll() is not None and time.monotonic() - before < 3
    paths = sorted(tmp_path.glob("recordings/gate/main/????-??-??/??/*.mp4"), key=lambda path: path.name[-13:])
    assert len(paths) >= 3
    rows = recorder._recording_rows_for_files("gate", "main", paths, writer_closed=True)
    recorder._store_recording_rows("gate", "main", rows, validate_new=True)
    rows = sorted(recorder.recording_rows("gate"), key=lambda row: row["start_epoch"])
    assert len(rows) == len(paths) and all(row["playable"] for row in rows)
    # The stream's first keyframe is 0.8 s in, with or without earlier audio.
    # ``-re`` hands over the first half second at once, so its clock reads zero
    # that much before FFmpeg is ready.
    zero = rows[0]["start_epoch"] - 0.8
    assert launched - 0.6 < zero < launched + 0.4
    assert recording_video_lead(rows[0]) == pytest.approx(0.8 if kind == "audio" else 0.0, abs=0.07)
    # No hole and no overlap where the first file's special start ends.
    for earlier, later in zip(rows, rows[1:]):
        assert later["start_epoch"] - earlier["end_epoch"] == pytest.approx(0.0, abs=0.11)


@pytest.mark.parametrize("reader", ["stopped", "gone"])
def test_a_recorder_is_not_held_up_when_nobody_reads_the_report(tmp_path, ffmpeg, joined_live, reader):
    recorder, camera, patches = _recorder(tmp_path, ffmpeg, joined_live["audio"], True)

    def start(report):
        for pipe in report._pipes:
            pipe.close_write()
        if reader == "gone":
            report.abandon()

    with patches[0], patches[1], patch.object(PacketReport, "start", start):
        recorder.start(camera)
        process = recorder.processes[("gate", "main")][0]
        try:
            time.sleep(7.0)
            assert recorder.timestamp_health()[("gate", "main")]["clock_warning"] == "local_estimate"
            stopping = time.monotonic()
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
            assert time.monotonic() - stopping < 2
        finally:
            recorder.stop("gate")
    paths = sorted(tmp_path.glob("recordings/gate/main/????-??-??/??/*.mp4"))
    assert len(paths) >= 3
    rows = recorder.recording_rows("gate")
    assert len(rows) == len(paths)
    for row in rows:
        # Cut zero can have audio before the first video frame.
        assert not uncertain_recording_time(row["path"])
        assert recorder.recording_at("gate", row["start_epoch"] + 0.2, request_refresh=False)["path"] == row["path"]
        assert recorder._probe_recording(Path(row["path"]))[1] == ""


def test_a_reader_failure_closes_the_pipe():
    report = PacketReport("test")
    write = os.dup(report.write_fds[0])
    with patch.object(report, "_note", side_effect=RuntimeError("bug")):
        report.start()
        os.write(write, b"0, 0, 0, 1, 1, 0x1\n")
        report.join(2)
    with pytest.raises(BrokenPipeError):
        os.write(write, b"more\n")
    os.close(write)


def test_only_the_audio_list_ends_by_itself():
    assert "-t" not in packet_report_args(9)
    args = packet_report_args(9, audio=True)
    assert args[args.index("-t") + 1] == "12" and args[-1] == "pipe:9"


def test_a_stream_without_packet_times_costs_one_wait():
    handle = FfmpegCaptureBackend(CaptureOpenLimiter(1), FfmpegCaptureOptions()).create_handle()
    handle._report, handle._frame_micros = _report(), 0
    handle._report._thread = Mock()  # reading, but there is nothing to read
    started = time.monotonic()
    assert [handle.captured_at() for _ in range(5)] == [None] * 5
    assert 0.4 < time.monotonic() - started < 0.9


@pytest.mark.parametrize("kind", ["audio", "silent"])
def test_optional_audio_report_lists_only_the_first_audio_packets(ffmpeg, joined_live, kind):
    result = subprocess.run([
        ffmpeg, "-v", "error", "-i", str(joined_live[kind]), "-map", "0:v", "-c", "copy", "-f", "null", "-",
        *packet_report_args(1, audio=True),
    ], capture_output=True, timeout=20, check=True)
    packets = [line for line in result.stdout.splitlines() if not line.startswith(b"#")]
    assert all(line.startswith(b"1,") for line in packets)
    if kind == "audio":
        assert 1 <= len(packets) <= 2
    else:
        assert not packets


def test_missing_audio_does_not_delay_the_clock(ffmpeg, joined_live, tmp_path):
    """The reviewer's case: audio is announced but nothing arrives for seconds."""
    source = tmp_path / "late-audio.nut"
    subprocess.run([
        ffmpeg, "-v", "error", "-i", str(joined_live["audio"]), "-map", "0", "-c", "copy", "-copyinkf",
        "-bsf:a", "noise=drop='lt(pts*tb,9)'", str(source),
    ], check=True, timeout=30)
    report = PacketReport("test", audio=True)
    process = subprocess.Popen([
        ffmpeg, "-v", "error", "-re", "-i", str(source), "-f", "null", "-", *Recorder._report_args(*report.write_fds),
    ], pass_fds=report.write_fds, stderr=subprocess.DEVNULL)
    launched = time.monotonic()
    report.start()
    try:
        time.sleep(3.0)
        zero, _origin = report.recording_start(seen=launched, final=True)
        assert launched - 0.7 < zero < launched + 0.4
    finally:
        process.kill()
        process.wait()
        report.join(2)


def test_lines_are_not_held_until_the_next_packet(ffmpeg, joined_live):
    """At one picture a second, a line one packet late would be 1 s late."""
    report = PacketReport("test")
    process = subprocess.Popen([
        ffmpeg, "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=1",
        "-map", "0:v", "-c:v", "mpeg4", "-g", "1", "-f", "null", "-", *packet_report_args(*report.write_fds),
    ], pass_fds=report.write_fds, stderr=subprocess.DEVNULL)
    launched = time.monotonic()
    report.start()
    try:
        time.sleep(3.2)
        assert launched - 0.7 < report.zero() < launched + 0.3
    finally:
        process.kill()
        process.wait()
        report.join(2)


def test_packets_without_a_time_are_left_out_not_fatal(ffmpeg, tmp_path):
    source = tmp_path / "source.mkv"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=10:duration=2",
        "-c:v", "libx264", "-preset", "ultrafast", str(source),
    ], check=True, timeout=30)
    args = packet_report_args(1)
    at = args.index("-bsf:v") + 1
    for times, lines in (("setts=pts=PTS", 20), ("setts=pts=NOPTS:dts=NOPTS", 0)):
        result = subprocess.run([
            ffmpeg, "-v", "error", "-i", str(source), "-f", "null", "-",
            *args[:at], f"{times},{args[at]}", *args[at + 1:],
        ], capture_output=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert sum(not line.startswith(b"#") for line in result.stdout.splitlines()) == lines


@contextmanager
def _jump_stream(ffmpeg, tmp_path, *, jump_ms, step_ms, pause_ms=0, audio=False, bframes=0):
    """Change only the FLV clock. Pace packets by their original timestamps."""
    source = tmp_path / "source.flv"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=10:duration=20",
        *(["-f", "lavfi", "-i", "sine=r=16000:duration=20", "-c:a", "aac"] if audio else []),
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "10",
        *(["-bf", str(bframes)] if bframes else []), "-flvflags", "no_duration_filesize", str(source),
    ], check=True, timeout=30)
    data = source.read_bytes()
    jumped = threading.Event()
    listener = socket.create_server(("127.0.0.1", 0))

    def relay():
        at = 13
        connection, _ = listener.accept()
        with connection:
            connection.sendall(data[:13])
            started = time.monotonic()
            while at + 11 <= len(data):
                body = data[at + 11:at + 11 + int.from_bytes(data[at + 1:at + 4], "big")]
                wall = int.from_bytes(data[at + 4:at + 7], "big")
                milliseconds = wall
                if wall >= jump_ms:
                    milliseconds += step_ms
                    wall += pause_ms
                time.sleep(max(0.0, started + wall / 1000 - time.monotonic()))
                if milliseconds >= jump_ms:
                    jumped.set()
                header = data[at:at + 4] + (milliseconds & 0xFFFFFF).to_bytes(3, "big") + bytes([milliseconds >> 24]) + bytes(3)
                try:
                    connection.sendall(header + body + (11 + len(body)).to_bytes(4, "big"))
                except OSError:
                    return
                at += 15 + len(body)

    thread = threading.Thread(target=relay, daemon=True)
    thread.start()
    try:
        yield source, f"tcp://127.0.0.1:{listener.getsockname()[1]}", jumped
    finally:
        listener.close()
        thread.join(5)


@pytest.mark.parametrize(("audio", "bframes"), [(False, 0), (True, 0), (False, 2)])
def test_open_and_closed_cuts_return_the_same_frame_across_a_clock_step(ffmpeg, tmp_path, audio, bframes):
    recorder = Recorder(ffmpeg, tmp_path, segment_seconds=10)
    camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main", recording_fragmented=True)

    def pixels(path, offset):
        return subprocess.run([
            ffmpeg, "-v", "error", "-ss", str(offset), "-i", str(path), "-frames:v", "1",
            "-c:v", "rawvideo", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-",
        ], capture_output=True, check=True, timeout=5).stdout

    with _jump_stream(ffmpeg, tmp_path, jump_ms=8000, step_ms=2000, audio=audio, bframes=bframes) as (source, url, _):
        expected = pixels(source, 8.99)
        assert expected
        with (
            patch.object(recorder, "_audio_output_args", return_value=["-map", "0:a:0?", "-c:a", "copy"] if audio else []),
            patch("survng.app.recording_process.recorder.ffmpeg_input_args",
                  return_value=["-fflags", "+genpts", "-dts_error_threshold", "10", "-i", url]),
        ):
            recorder.start(camera)
            process, _stop, keeper = recorder.processes[("gate", "main")]
            try:
                deadline = time.monotonic() + 24
                for count in (2, 3):
                    while len(keeper.published_paths) < count and time.monotonic() < deadline:
                        assert process.poll() is None
                        time.sleep(0.1)
                    assert len(keeper.published_paths) == count
                    epoch = recorder.recording_start_epoch(keeper.published_paths[0]) + 8.99
                    row = recorder.open_recording("gate", epoch)
                    while count == 2 and row and row["duration_seconds"] < 4 and time.monotonic() < deadline:
                        time.sleep(0.1)
                        row = recorder.open_recording("gate", epoch)
                    assert row and row["open"] == (count == 2)
                    assert pixels(row["path"], epoch - row["start_epoch"]) == expected
            finally:
                recorder.stop("gate")


def test_frames_go_by_receipt_after_the_camera_restarts_its_clock(ffmpeg, tmp_path):
    """FFmpeg strips the times of such a stream for good and guesses the frames'."""
    backend = FfmpegCaptureBackend(CaptureOpenLimiter(1), FfmpegCaptureOptions(ffmpeg_path=ffmpeg))
    handle = backend.create_handle()
    before, after = [], []
    with _jump_stream(ffmpeg, tmp_path, jump_ms=7500, step_ms=50000, pause_ms=1500) as (_, url, jumped):
        try:
            assert backend.open(handle, url, lambda: False, open_timeout_ms=10_000)
            started = time.monotonic()
            while time.monotonic() - started < 14 and after[-5:] != [None] * 5:
                assert handle.read()[0], handle.error_detail()
                (after if jumped.is_set() else before).append(handle.captured_at())
        finally:
            handle.close()
    assert len(before) > 3 and None not in before
    assert after[-5:] == [None] * 5
