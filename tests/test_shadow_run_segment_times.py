"""Replay-only correction of recording labels that crept during delayed delivery.

The labels come from the recorder's clocks as they were (v3.1's and v3.0's, with their 0.5 s and 0.02 s
polls), fed as the publisher feeds them, with the timing noise and guessed durations the index really
holds; the truth is the media time each label should have."""

from __future__ import annotations

import random

import pytest

from survng.app.shadow_run import segment_times as st

T0 = 1_797_768_000.0
HOUR = 3600.0


def _recorded(delay, *, hours=8.0, speed=1.0, generation="a" * 32, t0=T0, guessed=False, seconds=10.0, usual=0.3,
              clock=st._ClockV31, late_start=0.0):
    """(index rows, the true start of each) for media that arrives ``delay(t)`` seconds late.

    A recorder that opened its first file ``late_start`` seconds after filming began labels everything
    that much late, until its clock has walked back."""
    noise = random.Random(7)
    poll = 0.02 if clock is st._ClockV30 else 0.5
    clock = clock()
    rows, truth = [], []
    offset = 0.0
    for k in range(int(hours * HOUR / seconds)):
        real = offset / speed
        if k:
            clock.observe(offset, real - late_start + delay(real) + usual + noise.uniform(0, poll))
        start = t0 + offset + clock.shift
        length = seconds + noise.gauss(0, 0.02)
        offset += length
        closed = offset / speed - late_start + delay(offset / speed) + usual + noise.uniform(0, 0.1)
        rows.append({"path": f"/r/x/20261223-120000.000000-0500-{generation}-{k:09d}.mp4", "start_epoch": start,
                     "end_epoch": start + length, "duration_seconds": length, "modified_at": t0 + closed})
        truth.append(t0 + real - late_start)
    if guessed:  # an unprobed segment's duration is taken from the next label, at most the nominal length
        for a, b in zip(rows, rows[1:]):
            a["duration_seconds"] = min(seconds, b["start_epoch"] - a["start_epoch"])
            a["end_epoch"] = a["start_epoch"] + a["duration_seconds"]
    return rows, truth


def _errors(rows, truth):
    return [abs(r["start_epoch"] - t) for r, t in zip(rows, truth)]


@pytest.mark.parametrize("clock", [st._ClockV31, st._ClockV30])
@pytest.mark.parametrize("guessed", [False, True])
def test_delayed_delivery_is_undone_until_the_labels_are_back(guessed, clock):
    rows, truth = _recorded(lambda t: 9.0 if HOUR <= t < 5 * HOUR else 0.0, guessed=guessed, clock=clock)
    assert max(_errors(rows, truth)) > 7.5  # the recorder's labels really did creep
    before = [dict(r) for r in rows]
    shifts, (episode,) = st.corrections(rows, "gate", "live")
    fixed = st.apply(rows, shifts)
    assert max(_errors(fixed, truth)) < 0.45  # right again, during the delay and the walk back
    assert rows == before  # the index rows themselves are never changed
    assert episode.largest > 7.5 and episode.delay == pytest.approx(9.0, abs=0.5)
    assert episode.camera == "gate" and episode.source == "live"
    assert T0 + HOUR < episode.start < T0 + HOUR + 900  # nothing before the delay is moved
    assert episode.end < T0 + 7.9 * HOUR  # and it ends once the clock has walked back


@pytest.mark.parametrize("clock, usual", [(st._ClockV31, 0.3), (st._ClockV31, 0.8), (st._ClockV30, 0.3)])
def test_each_delay_is_its_own_episode_and_the_hours_between_are_untouched(clock, usual):
    late = lambda t: 9.0 if HOUR <= t % (12 * HOUR) < 4 * HOUR else 0.0  # noqa: E731
    rows, truth = _recorded(late, hours=36, usual=usual, clock=clock)
    shifts, episodes = st.corrections(rows, "gate", "live")
    assert len(episodes) == 3
    clean = [r for r in rows if 8 * HOUR <= (r["start_epoch"] - T0) % (12 * HOUR) < 11.9 * HOUR]
    assert len(clean) > 4000 and not any(r["path"] in shifts for r in clean)
    assert max(_errors(st.apply(rows, shifts), truth)) < usual + 0.45


def _clock_time(text):
    hours, minutes, seconds = map(int, text.split(":"))
    return hours * 3600 + minutes * 60 + seconds


# The gate's sub-stream as its index showed it: the delay arrives in single-cut steps and never goes.
STAIRCASES = {
    "f4c082": ("16:26:00", 1.83, [("16:27:55", 0.9), ("16:33:56", 0.7), ("16:42:09", 1.8), ("16:51:11", 1.9),
                                  ("16:52:21", 1.7), ("17:01:34", 1.3), ("17:03:25", 1.2)]),
    "4b37dd": ("15:28:00", 22.0, [("15:56:37", 2.9), ("17:03:02", 1.9), ("17:42:53", 3.3), ("17:43:54", 1.1)]),
    "d0a702": ("13:27:00", 10.0, [("13:39:34", 2.6), ("14:00:38", 2.0), ("14:15:27", 0.7), ("14:25:02", 3.6)]),
    "afb1de": ("19:04:00", 20.0, [("33:31:44", 1.1), ("33:37:29", 2.7), ("33:41:12", 3.8)]),
}


@pytest.mark.parametrize("late_start", [0.0, 3.0, 5.0])
@pytest.mark.parametrize("clock", [st._ClockV31, st._ClockV30])
@pytest.mark.parametrize("run", STAIRCASES)
def test_a_delay_that_arrives_in_steps_is_undone(run, clock, late_start):
    begin, hours, steps = STAIRCASES[run]
    steps = [(_clock_time(at) - _clock_time(begin), size) for at, size in steps]
    delayed, _truth = _recorded(lambda t: sum(size for at, size in steps if t >= at), hours=hours, clock=clock,
                                late_start=late_start)
    prompt, _truth = _recorded(lambda t: 0.0, hours=hours, clock=clock, late_start=late_start)
    # What the recorder would have written without the delay, a late start and all.
    expected = [r["start_epoch"] for r in prompt]
    assert max(_errors(delayed, expected)) > 2
    shifts, episodes = st.corrections(delayed, "gate", "live")
    assert max(_errors(st.apply(delayed, shifts), expected)) < 0.5
    assert len(episodes) == 1 and episodes[0].start > T0 + steps[0][0] - 60
    assert st.corrections(prompt, "gate", "live") == ({}, [])


@pytest.mark.parametrize("written_after", [0.0, 0.25, 0.4])
def test_files_written_later_than_the_recorder_saw_them_are_read_the_same(written_after):
    """Read back without a margin, the old clock steps on for ever where the recorder's had stopped."""
    noise = random.Random(4)

    def recorded(delay):
        rows, _truth = _recorded(delay, hours=14, late_start=3.0)
        for row in rows:
            row["modified_at"] += written_after + abs(noise.gauss(0, 0.2))
        return rows

    delayed = recorded(lambda t: 3.0 * (t > 3000) + 2.5 * (t > 3600) + 3.0 * (t > 3670))
    prompt = recorded(lambda t: 0.0)
    expected = [r["start_epoch"] for r in prompt]
    assert max(_errors(delayed, expected)) > 7
    shifts, _episodes = st.corrections(delayed)
    assert max(_errors(st.apply(delayed, shifts), expected)) < 0.8
    assert st.corrections(prompt) == ({}, [])


def test_labels_a_later_recorder_kept_on_the_media_clock_are_left_alone():
    rows, truth = _recorded(lambda t: 9.0 if HOUR <= t < 5 * HOUR else 0.0, clock=st._Clock)
    assert max(_errors(rows, truth)) < 0.01 and st.corrections(rows) == ({}, [])


@pytest.mark.parametrize("clock", [st._ClockV31, st._ClockV30])
def test_a_genuinely_slow_camera_clock_is_left_alone(clock):
    rows, truth = _recorded(lambda t: 0.0, speed=0.9995, clock=clock)  # loses 1.8 s an hour: the clock is right to follow
    followed = rows[-1]["start_epoch"] - T0 - sum(r["duration_seconds"] for r in rows[:-1])
    assert followed > 10 and max(_errors(rows, truth)) < 2.5
    assert st.corrections(rows, "gate", "live") == ({}, [])


def test_a_new_recorder_generation_clears_the_correction():
    first, _ = _recorded(lambda t: 9.0 if t >= HOUR else 0.0, hours=3)
    second, truth = _recorded(lambda t: 0.0, hours=2, generation="b" * 32, t0=T0 + 3 * HOUR + 5)
    shifts, episodes = st.corrections(second + first, "gate", "live")
    assert len(episodes) == 1 and shifts and all("a" * 32 in path for path in shifts)
    assert st.apply(second, shifts) == second


def test_a_clean_day_is_unchanged():
    rows, _truth = _recorded(lambda t: 0.0, hours=24)
    shifts, episodes = st.corrections(rows, "gate", "live")
    assert shifts == {} and episodes == [] and st.apply(rows, shifts) == rows


def test_one_late_write_or_a_short_stall_is_not_an_episode():
    rows, _truth = _recorded(lambda t: 9.0 if HOUR <= t < HOUR + 180 else 0.0, hours=3)
    rows[700]["modified_at"] += 30
    rows[800]["modified_at"] -= 8  # indexed before its last write
    assert st.corrections(rows) == ({}, [])


def test_files_without_a_generation_name_are_left_alone():
    rows = [{"path": f"/r/old/20261220-12{m:02d}00.mp4", "start_epoch": T0 + 60 * m, "end_epoch": T0 + 60 * m + 60,
             "duration_seconds": 60.0, "modified_at": T0 + 60 * m + 70} for m in range(30)]
    assert st.corrections(rows) == ({}, [])


def test_corrected_spans_cover_the_old_and_the_new_place_of_moved_segments():
    rows = [{"path": "a", "start_epoch": 100.0, "end_epoch": 110.0},
            {"path": "b", "start_epoch": 106.0, "end_epoch": 116.0, "label_correction_s": 4.0},
            {"path": "c", "start_epoch": 500.0, "end_epoch": 510.0, "label_correction_s": 1.0}]
    assert st.corrected_spans(rows, 2.0) == [(104.0, 122.0), (498.0, 513.0)]


def test_every_reader_gets_corrected_rows_and_the_index_is_not_written(tmp_path):
    import hashlib
    import sqlite3
    from contextlib import closing

    from survng.app.shadow_run.from_recordings import RecordingFrames, ReplaySettings

    rows, truth = _recorded(lambda t: 9.0 if t >= HOUR else 0.0, hours=5)
    index = tmp_path / "recordings.sqlite3"
    with closing(sqlite3.connect(index)) as conn:
        conn.execute("create table recordings (path text, camera_id text, source text, start_epoch real, "
                     "duration_seconds real, end_epoch real, modified_at real)")
        conn.executemany("insert into recordings values (:path,'gate','live',:start_epoch,:duration_seconds,"
                         ":end_epoch,:modified_at)", rows)
        conn.commit()
    before = hashlib.sha256(index.read_bytes()).hexdigest()
    frames = RecordingFrames(index, "ffmpeg", {}, ReplaySettings())
    at = truth[1700]  # nearly five hours in: labelled 8 s late
    (moved,) = frames._rows("gate", at + 4, at + 5)
    (raw,) = frames._rows("gate", at + 4, at + 5, corrected=False)
    assert moved["path"] == rows[1700]["path"] and abs(moved["start_epoch"] - at) < 0.45
    assert raw["path"] == rows[1699]["path"]  # the uncorrected labels lead to the wrong file
    assert frames.correction_at("gate", at + 4) == pytest.approx(rows[1700]["start_epoch"] - at, abs=0.45)
    assert len(frames.corrected_episodes("gate", "live")) == 1 and frames.corrected_episodes("gate", "main") == []
    assert hashlib.sha256(index.read_bytes()).hexdigest() == before
