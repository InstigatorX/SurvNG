"""When packets arrived, and the recording times that follow from it."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from survng.app import packet_report
from survng.app.camera_capture import CaptureOpenLimiter, FfmpegCaptureBackend, FfmpegCaptureOptions
from survng.app.config import CameraConfig
from survng.app.packet_report import (
    ArrivalClock,
    PacketReport,
    packet_report_args,
    packet_reports_supported,
)
from survng.app.recording_media import first_cut_epoch, recording_video_lead
from survng.app.recording_process.recorder import Recorder
from survng.app.recording_process.segments import SegmentPublisher

HEADER = b"#software: Lavf\n#tb 0: 1/90000\n#media_type 0: video\n#tb 1: 1/16000\n"


def _report(keep_seconds: float = 0.0, audio: bool = False) -> PacketReport:
    report = PacketReport("test", keep_seconds=keep_seconds, audio=audio)
    report.abandon()  # these tests feed lines directly
    return report


def _feed(report: PacketReport, text: bytes, arrival: float, pipe: int = 0) -> None:
    for line in text.split(b"\n"):
        report._note(line, arrival, report._pipes[pipe])


def _line(pts: int, size: int = 100, checksum: str = "0x1", *, stream: int = 0, key: bool = False) -> bytes:
    return b"%d, %10d, %10d, %8d, %8d, %s%s\n" % (stream, pts, pts, 6000, size, checksum.encode(), b"" if key else b", F=0x0")


# --- Reading the list ---------------------------------------------------------


def test_lines_give_time_identity_and_the_first_written_packets():
    report = _report(keep_seconds=60, audio=True)
    _feed(report, HEADER, 0.0)
    _feed(report, HEADER, 0.0, pipe=1)
    _feed(report, _line(9000, 10, "0xa"), 100.0)
    _feed(report, _line(180000, 20, "0xb", key=True), 102.0)
    _feed(report, _line(0, key=True) + _line(8000, stream=1, key=True), 90.0, pipe=1)
    assert report.first_key_micros == 2_000_000
    assert report.first_audio_micros == 500_000
    assert report.packet_at(100_000).size == 10
    found = report.find(20, b"0xb", 102.0)
    assert (found.micros, found.key, found.arrival) == (2_000_000, True, 102.0)
    assert report.zero() == pytest.approx(99.9)


@pytest.mark.parametrize("line", [
    b"", b"garbage", b"0, 1, 2", b"#tb 0: 1/0", b"0, NOPTS, NOPTS, 1, 2, 0x1",
    b"0, -9223372036854775808, -9223372036854775808, 1, 2, 0x1", b"7, 1, 1, 1, 2, 0x1",
])
def test_unusable_lines_are_ignored(line):
    report = _report(keep_seconds=60)
    _feed(report, HEADER, 0.0)
    report._note(line, 5.0)
    assert report.zero() is None and not report._packets


def test_side_data_fields_after_the_checksum_do_not_hide_a_packet():
    report = _report(keep_seconds=60)
    _feed(report, HEADER, 0.0)
    report._note(b"0, 0, 0, 1, 42, 0xabc, S=1, Quality stats, 8, 0x05ec00be", 5.0)
    assert report.find(42, b"0xabc", 5.0).key


@pytest.mark.parametrize(("flags", "key"), [("", True), (", F=0x0", False), (", F=0x1", True), (", F=0x3", True), (", F=0x2", False)])
def test_a_damaged_keyframe_is_still_a_keyframe(flags, key):
    report = _report()
    _feed(report, HEADER, 0.0)
    report._note(b"0, 90000, 90000, 1, 42, 0xabc" + flags.encode(), 5.0)
    assert (report.first_key_micros is not None) is key


def test_the_first_of_two_packets_with_one_timestamp_owns_the_frame():
    report = _report(keep_seconds=60)
    _feed(report, HEADER, 0.0)
    _feed(report, _line(9000, 1, "0x1") + _line(9000, 2, "0x2"), 1.0)
    assert report.packet_at(100_000).size == 1
    assert report.find(2, b"0x2", 1.0).micros == 100_000


def test_identical_packets_are_told_apart_by_the_stream_clock():
    report = _report(keep_seconds=60)
    _feed(report, HEADER, 0.0)
    _feed(report, _line(0, 7, "0x7"), 10.0)
    # A connection still starting may be seconds off. One candidate is enough.
    assert report.find(7, b"0x7", 14.0).micros == 0
    assert report.find(7, b"0x7", 17.0) is None
    # Read late by this process: that must not matter.
    _feed(report, _line(900000, 7, "0x7"), 21.5)
    assert report.find(7, b"0x7", 10.4).micros == 0
    assert report.find(7, b"0x7", 19.8).micros == 10_000_000
    assert report.find(7, b"0x7", 14.0) is None


def test_old_packets_are_forgotten_everywhere():
    report = _report(keep_seconds=5)
    _feed(report, HEADER, 0.0)
    for second in range(20):
        _feed(report, _line(second * 90000, 7, "0x7"), float(second))
    assert len(report._packets) == len(report._by_time) == 6
    assert [len(same) for same in report._by_content.values()] == [6]
    assert report.packet_at(0) is None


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


def test_the_clock_follows_drift_within_its_window():
    clock = ArrivalClock()
    for second in range(3600):
        clock.observe(second * 1.0001, second * 1_000_000)  # a slow camera clock
    assert clock.zero == pytest.approx(0.36, abs=0.035)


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
    publisher.report.arrival.side_effect = lambda micros: 50.0 + micros / 1e6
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
            publisher.report.arrival.side_effect = lambda micros, zero=zero: zero + micros / 1e6
            with publisher.journal.open("a") as journal:
                journal.write(f"{sequence - 1:09d}.mp4,{(sequence - 1) * 10},{sequence * 10}\n")
            (publisher.directory / f"{sequence:09d}.mp4").write_bytes(b"cut")
            with patch("time.monotonic", return_value=50.0 + sequence * 10):
                publisher.publish()
        names = [path.name for path in publisher.published_paths]
        starts = [first_cut_epoch(publisher.published_paths[0]), *(publisher._epoch(i, i * 10) for i in (1, 2, 3))]
        # Builds before the packet report accept one record for each cut.
        assert [sequence for sequence, _ in publisher.adjustments] == [0, 1, 2]
    finally:
        publisher.close()
    assert [start - 1_800_000_000.0 for start in starts] == pytest.approx([1.8, 9.94, 19.92, 29.92], abs=1e-6)
    replay = SegmentPublisher(publisher.directory, create=False)
    try:
        assert [replay._destination(i, i * 10).name for i in range(4)] == names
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
        assert list(publisher.adjustments) == [(0, 1.8), (1, 0.0)]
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


# --- The recorder's command ---------------------------------------------------


def test_the_report_only_counts_its_own_timestamp_complaints(tmp_path):
    recorder = Recorder("ffmpeg", tmp_path)
    lines = [f"[vost#1:0/copy @ 0x1] Non-monotonic DTS; previous: {i}, current: 1; changing to {i}.\n" for i in range(50)]
    recorder._monitor_ffmpeg_stderr(("gate", "main"), Mock(pid=1, stderr=iter(lines)))
    assert recorder.timestamp_health() == {}
    lines = [line.replace("vost#1:0", "vost#0:0") for line in lines]
    recorder._monitor_ffmpeg_stderr(("gate", "main"), Mock(pid=1, stderr=iter(lines)))
    assert recorder.timestamp_health()[("gate", "main")]["discontinuities"] == 1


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
    with patch("survng.app.packet_report.subprocess.run", side_effect=subprocess.TimeoutExpired("x", 5)) as run:
        assert not packet_reports_supported("busy-ffmpeg")
        assert not packet_reports_supported("busy-ffmpeg")
        assert run.call_count == 2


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
            stopping = time.monotonic()
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
            assert time.monotonic() - stopping < 2
        finally:
            recorder.stop("gate")
    paths = sorted(tmp_path.glob("recordings/gate/main/????-??-??/??/*.mp4"))
    assert len(paths) >= 3
    for path in paths:
        assert recorder._probe_recording(path)[1] == ""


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


def test_frames_go_by_receipt_after_the_camera_restarts_its_clock(ffmpeg, tmp_path):
    """FFmpeg strips the times of such a stream for good and guesses the frames'."""
    source = tmp_path / "source.flv"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=10:duration=20",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "10",
        "-flvflags", "no_duration_filesize", str(source),
    ], check=True, timeout=30)
    data, at, frame, jump = source.read_bytes(), 13, 0, 75  # FFmpeg looks at the stream for 5 s first
    listener = socket.create_server(("127.0.0.1", 0))

    def relay():
        nonlocal at, frame
        connection, _ = listener.accept()
        with connection:
            connection.sendall(data[:13])
            started = time.monotonic()
            while at + 11 <= len(data):
                body = data[at + 11:at + 11 + int.from_bytes(data[at + 1:at + 4], "big")]
                milliseconds = wall = frame * 100
                if frame >= jump:  # 1.5 s without video, then unrelated times
                    milliseconds, wall = milliseconds + 50_000, wall + 1500
                if data[at] == 9 and body[1:2] != b"\0":
                    time.sleep(max(0.0, started + wall / 1000 - time.monotonic()))
                    frame += 1
                header = data[at:at + 4] + (milliseconds & 0xFFFFFF).to_bytes(3, "big") + bytes([milliseconds >> 24]) + bytes(3)
                try:
                    connection.sendall(header + body + (11 + len(body)).to_bytes(4, "big"))
                except OSError:
                    return
                at += 15 + len(body)

    thread = threading.Thread(target=relay)
    thread.start()
    backend = FfmpegCaptureBackend(CaptureOpenLimiter(1), FfmpegCaptureOptions(ffmpeg_path=ffmpeg))
    handle = backend.create_handle()
    before, after = [], []
    try:
        assert backend.open(handle, f"tcp://127.0.0.1:{listener.getsockname()[1]}", lambda: False, open_timeout_ms=10_000)
        started = time.monotonic()
        while time.monotonic() - started < 14 and after[-5:] != [None] * 5:
            assert handle.read()[0], handle.error_detail()
            (before if frame < jump else after).append(handle.captured_at())
    finally:
        handle.close()
        listener.close()
        thread.join(5)
    assert len(before) > 3 and None not in before
    assert after[-5:] == [None] * 5
