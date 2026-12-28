import cv2
import numpy as np
import pytest

from survng.app.face_capture.pipeline import (
    _StreamSource,
    CaptureCancelled,
    CaptureProgress,
    CapturedFace,
    CaptureSettings,
    capture_event,
    event_window,
    keep_best,
)
from survng.app.inference_runtime.types import InferenceShed, InferenceUnavailable

PERSON = (100.0, 50.0, 300.0, 650.0)
SETTINGS = CaptureSettings(min_norm=13.0, min_size=48.0, faces_per_track=2, margin_seconds=1.0, moment_radius_seconds=0.2)


@pytest.mark.parametrize("filename,lead", [
    (f"19700101-000140.000000+0000-{'a' * 32}-000000000.mp4", 1.5),
    ("legacy.mp4", 0.0),
])
def test_first_cut_face_frames_keep_event_clock(monkeypatch, filename, lead):
    row = {"path": filename, "start_epoch": 101.5}
    source = _StreamSource("main", lambda *_: [row], 102.0, "ffmpeg", None)
    monkeypatch.setattr(source, "_size", lambda _: (16, 16))

    def frames(_ffmpeg, path, start, end, **kwargs):
        assert (start, end) == (lead, lead + 1.5)
        yield lead + 0.75, np.zeros((16, 16, 3), np.uint8)

    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", frames)
    assert [offset for offset, _ in source(-1, 1)] == [0.25]


def _frames(fps=10.0):
    def source(start, end):
        count = int(round((end - start) * fps))
        for index in range(count + 1):
            yield round(start + index / fps, 3), np.zeros((720, 1280, 3), np.uint8)
    return source


def _face(norm, side=60.0):
    return {"box": [10.0, 10.0, 10.0 + side, 10.0 + side], "landmarks": [[20.0, 20.0]] * 5,
            "confidence": 0.9, "norm": norm, "embedding": [0.0] * 512}


@pytest.mark.parametrize("interrupt", [False, True])
def test_equal_pts_in_one_file_preserve_presentation_order_and_partial_answers(tmp_path, monkeypatch, interrupt):
    recording = tmp_path / "segment.mp4"
    recording.touch()
    rows = [{"path": recording, "start_epoch": 100.0}]
    progress = CaptureProgress()
    seen, answered = [], []

    def frames(*args, **kwargs):
        for value in (10, 10, 90):
            yield 1.0, np.full((720, 1280, 3), value, np.uint8)

    def people(frame):
        seen.append(int(frame[0, 0, 0]))
        return [] if seen[-1] == 10 else [PERSON, (400, 50, 600, 650)]

    def faces(crop):
        nonlocal interrupt
        if interrupt and answered:
            interrupt = False
            raise InferenceShed("yield on second person")
        answered.append(int(crop[0, 0, 0]))
        return [_face(20)]

    def attempt():
        source = _StreamSource("main", lambda *_: rows, 101, "ffmpeg", None)
        return capture_event(plan_offsets=[0], main_frames=source, detect_people=people,
                             capture_faces=faces, settings=SETTINGS, progress=progress)

    monkeypatch.setattr(_StreamSource, "_size", lambda *_: (1280, 720))
    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", frames)
    if interrupt:
        with pytest.raises(InferenceShed):
            attempt()
    result = attempt()
    assert seen == [10, 10, 90]
    assert answered == [90, 90]
    assert result.main_frames == 3 and result.candidates == len(result.faces) == 2
    assert result.decoded_moments == [0.0]


@pytest.mark.parametrize("change", ["pixels", "replacement", "shortened"])
def test_a_changed_completed_frame_invalidates_its_checkpoint(tmp_path, monkeypatch, change):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"clip")
    rows = [{"path": path, "start_epoch": 100.0}]
    progress = CaptureProgress()
    resumed = False
    seen = []

    def frames(*args, **kwargs):
        if not resumed or change != "shortened":
            frame = np.zeros((720, 1280, 3), np.uint8)
            if resumed and change == "pixels":
                # Only a pixel outside the crop changed, the detector sees the entire image.
                frame[-1, -1] = 1
            yield 1.0, frame
        yield 1.1, np.full((720, 1280, 3), 2, np.uint8)

    def people(frame):
        value = int(frame[-1, -1, 0])
        if value == 2 and not resumed:
            raise InferenceShed("yield after the first frame")
        seen.append(value)
        return [] if resumed else [PERSON]

    def attempt():
        source = _StreamSource("main", lambda *_: rows, 101, "ffmpeg", None)
        return capture_event(plan_offsets=[0], main_frames=source, detect_people=people,
                             capture_faces=lambda crop: [_face(20)], settings=SETTINGS, progress=progress)

    monkeypatch.setattr(_StreamSource, "_size", lambda *_: (1280, 720))
    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", frames)
    with pytest.raises(InferenceShed):
        attempt()
    if change == "replacement":
        new = tmp_path / "replacement.mp4"
        new.write_bytes(b"clip")
        new.replace(path)
    resumed = True
    result = attempt()
    assert not result.faces and not result.candidates
    assert seen == {"pixels": [0, 1, 2], "replacement": [0, 0, 2], "shortened": [0, 2]}[change]
    assert result.main_frames == (1 if change == "shortened" else 2)


@pytest.mark.parametrize("interrupt", ["person", "face"])
def test_a_missing_interrupted_picture_forces_a_fresh_replay(interrupt):
    progress = CaptureProgress()
    runs = 0

    def frames(*_):
        nonlocal runs
        runs += 1
        yield 0.0, np.zeros((720, 1280, 3), np.uint8)
        if runs != 2:
            yield 0.0, np.full((720, 1280, 3), 50, np.uint8)

    def people(frame):
        if not frame[0, 0, 0]:
            return []
        if runs == 1 and interrupt == "person":
            raise InferenceShed("person")
        return [PERSON]

    def faces(crop):
        if runs == 1:
            raise InferenceShed("face")
        return [_face(20)]

    def attempt():
        return capture_event(plan_offsets=[0], main_frames=frames, detect_people=people,
                             capture_faces=faces, settings=SETTINGS, progress=progress)

    with pytest.raises(InferenceShed):
        attempt()
    resumed = attempt()
    assert runs == 3 and resumed.main_frames == 2 and len(resumed.faces) == 1
    assert resumed.faces[0].crop.mean() == 50


@pytest.mark.parametrize("failure", ["decoder", "io"])
def test_a_failed_decoder_reopen_cannot_publish_just_the_prefix(failure):
    from survng.app.evidence_work import admission_budget, cancellable_evidence_work
    from survng.app.recording_frame_runs import FrameRunError

    runs = 0

    def frames(*_):
        nonlocal runs
        runs += 1
        if runs == 2:
            if failure == "decoder":
                raise FrameRunError("failed", "decoder failed to resume")
            raise OSError("lost recording")
        yield 0.0, np.zeros((720, 1280, 3), np.uint8)
        yield 0.1, np.full((720, 1280, 3), 40, np.uint8)

    def people(frame):
        if runs == 1:
            admission_budget().on_blocked()
        return [PERSON]

    with cancellable_evidence_work(lambda: False, source="face_capture", admission_wait=1):
        result = capture_event(
            plan_offsets=[0], main_frames=frames, detect_people=people, capture_faces=lambda crop: [_face(20)],
            settings=SETTINGS,
        )
    assert runs == 3 and result.main_frames == 2 and result.candidates == 2
    assert not result.errors


@pytest.mark.parametrize("empty", [True, False])
def test_cancellation_between_segments_prevents_the_next_launch(monkeypatch, empty):
    rows = [{"path": name, "start_epoch": 100} for name in ("a.mp4", "b.mp4")]
    source = _StreamSource("main", lambda *_: rows, 101, "ffmpeg", None)
    opened = []

    def frames(_ffmpeg, path, *args, **kwargs):
        opened.append(path.name)
        if not empty:
            raise OSError("broken segment")
        yield from ()

    monkeypatch.setattr(source, "_size", lambda _: (32, 32))
    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", frames)
    with pytest.raises(CaptureCancelled):
        capture_event(plan_offsets=[0], main_frames=source, detect_people=lambda f: [],
                      capture_faces=lambda f: [], settings=SETTINGS, cancelled=lambda: bool(opened))
    assert opened == ["a.mp4"]


def test_window_covers_the_plan_reach_and_margin_and_is_capped():
    assert event_window([-0.5, 0.0, 8.5], 3.0) == (-4.4, 12.4)
    start, end = event_window([0.0, 40.0], 3.0)
    assert end - start == pytest.approx(30.0)


def test_moments_come_from_the_sub_stream_and_faces_pass_both_cuts():
    norms = iter([20.0, 9.0, 16.0, 30.0] * 100)
    result = capture_event(
        plan_offsets=[0.0], main_frames=_frames(), sub_frames=_frames(5.0),
        detect_people=lambda frame: [PERSON],
        capture_faces=lambda crop: [_face(next(norms)), _face(40.0, side=20.0)],
        settings=SETTINGS,
    )
    assert result.moment_source == "sub-stream"
    assert result.sub_frames > 0 and result.main_frames > 0
    # The 20 px face never passes; neither does norm 9; each track keeps two.
    assert all(f.norm >= 13.0 and f.box[2] - f.box[0] >= 48.0 for f in result.faces)
    assert len(result.faces) <= 2 * len({f.track for f in result.faces})
    assert result.candidates > len(result.faces)


def test_without_a_sub_stream_stored_boxes_then_plan_offsets_choose_the_moments():
    common = dict(main_frames=_frames(), detect_people=lambda frame: [], capture_faces=lambda crop: [],
                  settings=SETTINGS)
    stored = capture_event(plan_offsets=[0.0], stored_people=[(0.4, [PERSON]), (0.6, [PERSON])], **common)
    assert stored.moment_source == "stored observations"
    planned = capture_event(plan_offsets=[0.5, 0.0], **common)
    assert planned.moment_source == "plan offsets" and planned.moments == [0.0, 0.5]


def test_a_failed_decode_is_noted_and_capture_goes_on():
    def broken(start, end):
        raise RuntimeError("decoder failed")
        yield  # pragma: no cover

    result = capture_event(plan_offsets=[0.0], main_frames=broken, sub_frames=broken,
                           detect_people=lambda frame: [PERSON], capture_faces=lambda crop: [], settings=SETTINGS)
    assert result.moment_source == "plan offsets"
    assert any("sub-stream" in e for e in result.errors) and any("main stream" in e for e in result.errors)


def test_shed_inference_and_cancellation_stop_the_whole_capture():
    def shed(frame):
        raise InferenceUnavailable("shed for incident inference")

    with pytest.raises(InferenceUnavailable):
        capture_event(plan_offsets=[0.0], main_frames=_frames(), sub_frames=_frames(5.0), detect_people=shed,
                      capture_faces=lambda crop: [], settings=SETTINGS)
    with pytest.raises(CaptureCancelled):
        capture_event(plan_offsets=[0.0], main_frames=_frames(), detect_people=lambda f: [],
                      capture_faces=lambda crop: [], settings=SETTINGS, cancelled=lambda: True)


def test_keep_best_takes_the_highest_norms_spaced_apart_per_track():
    def face(track, offset, norm):
        return CapturedFace(track, offset, (0, 0, 60, 60), [], 0.9, norm, np.zeros(512, np.float32),
                            np.zeros((4, 4, 3), np.uint8))

    kept = keep_best([face(0, 1.0, 20), face(0, 1.1, 19), face(0, 2.0, 18), face(1, 1.0, 14)], per_track=2)
    assert [(f.track, f.offset) for f in kept] == [(0, 1.0), (0, 2.0), (1, 1.0)]


def test_one_person_searched_in_separate_windows_keeps_one_track():
    from survng.app.face_capture.moments import Track
    from survng.app.face_capture.pipeline import UNMATCHED_TRACK_BASE, person_keys

    first = [Track([(t / 5, PERSON) for t in range(0, 30)])]  # 0..5.8 s
    second = [Track([(0.5, PERSON), (0.6, PERSON)]), Track([(5.0, PERSON)]),
              Track([(2.0, (900.0, 50.0, 1100.0, 650.0))])]  # someone else
    assert person_keys(first, second) == [0, 0, UNMATCHED_TRACK_BASE + 2]


def test_two_people_the_first_pass_saw_as_one_keep_separate_tracks():
    from survng.app.face_capture.moments import Track
    from survng.app.face_capture.pipeline import UNMATCHED_TRACK_BASE, person_keys

    merged = (100.0, 50.0, 500.0, 650.0)
    first = [Track([(t / 5, merged) for t in range(0, 10)])]
    left, right = (100.0, 50.0, 300.0, 650.0), (300.0, 50.0, 500.0, 650.0)
    second = [Track([(0.5, left), (0.6, left), (0.7, left)]), Track([(0.5, right), (0.6, right)])]
    assert person_keys(first, second) == [0, UNMATCHED_TRACK_BASE + 1]


def test_skipped_main_stream_segments_are_reported_as_main_stream_errors():
    source = _frames()

    class Frames:
        errors = ["0001.mp4 frames 0-8: decoder timed out"]

        def __call__(self, start, end):
            return source(start, end)

    result = capture_event(plan_offsets=[0.0], main_frames=Frames(), detect_people=lambda frame: [],
                           capture_faces=lambda crop: [], settings=SETTINGS)
    assert result.errors == ["main stream 0001.mp4 frames 0-8: decoder timed out"]


def test_held_candidates_are_bounded_to_the_highest_norms_and_kept_crops_decode(monkeypatch):
    from survng.app.face_capture import pipeline

    crop_bytes = len(cv2.imencode(".jpg", np.zeros((84, 84, 3), np.uint8),
                                  [cv2.IMWRITE_JPEG_QUALITY, pipeline.CANDIDATE_JPEG_QUALITY])[1])
    monkeypatch.setattr(pipeline, "MAX_CANDIDATE_BYTES", 3 * crop_bytes)
    norms = iter(range(14, 200))
    result = capture_event(
        plan_offsets=[0.0], main_frames=_frames(), detect_people=lambda frame: [PERSON],
        capture_faces=lambda crop: [_face(float(next(norms)))],
        settings=CaptureSettings(faces_per_track=10, moment_radius_seconds=0.5),
    )
    assert result.candidates > 3
    assert len(result.faces) <= 3
    assert min(f.norm for f in result.faces) >= result.candidates + 14 - 3 - 1
    assert all(f.crop.ndim == 3 and f.crop.size for f in result.faces)


def test_covered_moments_are_not_decoded_again():
    decoded = []

    def frames(start, end):
        decoded.append((start, end))
        return iter(())

    result = capture_event(plan_offsets=[0.0, 2.0], main_frames=frames, detect_people=lambda frame: [PERSON],
                           capture_faces=lambda crop: [], settings=SETTINGS, covered=lambda moment: moment == 0.0)
    assert result.covered_moments == 1 and result.moments == [2.0]
    assert decoded and all(start > 0.5 for start, _ in decoded)


def test_only_moments_whose_window_was_read_count_as_decoded():
    frame = np.zeros((720, 1280, 3), np.uint8)

    def frames(start, end):
        # Recorded up to +0.1 s only: the window around 0.0 is read, and a
        # window that ends before its moment, or has no recording, is not.
        at = start
        while at <= min(end, 0.1):
            yield at, frame
            at += 0.2

    result = capture_event(plan_offsets=[0.0, 5.0], main_frames=frames, detect_people=lambda frame: [],
                           capture_faces=lambda crop: [], settings=SETTINGS)
    assert result.moments == [0.0, 5.0]
    assert result.decoded_moments == [0.0]
    wide = CaptureSettings(min_norm=13.0, min_size=48.0, faces_per_track=2, margin_seconds=1.0,
                           moment_radius_seconds=0.5)
    cut_short = capture_event(plan_offsets=[0.5], main_frames=frames, detect_people=lambda frame: [],
                              capture_faces=lambda crop: [], settings=wide)
    assert cut_short.main_frames > 0 and cut_short.decoded_moments == []


def test_yield_reopens_only_the_unfinished_window_and_never_commits_a_partial_frame():
    from survng.app.face_capture.pipeline import CaptureProgress
    from survng.app.inference_runtime.types import InferenceShed

    windows = []
    seen = []
    progress = CaptureProgress()
    fail = True

    def frames(start, end):
        windows.append(round(start, 1))
        for offset in [start, end]:
            yield offset, np.zeros((720, 1280, 3), np.uint8)

    def capture(crop):
        nonlocal fail
        seen.append(len(seen))
        if fail and len(seen) == 4:
            fail = False
            raise InferenceShed("busy")
        return [_face(20.0)]

    def attempt(checkpoint):
        return capture_event(
            plan_offsets=[0, 2], main_frames=frames, detect_people=lambda frame: [PERSON],
            capture_faces=capture, settings=SETTINGS, progress=checkpoint,
        )

    with pytest.raises(InferenceShed):
        attempt(progress)
    result = attempt(progress)
    assert windows == [-0.2, 1.8, 1.8]
    assert len(seen) == 5
    expected = attempt(None)
    assert result.candidates == expected.candidates == result.main_frames == 4
    assert result.decoded_moments == expected.decoded_moments
    assert [(f.track, f.offset) for f in result.faces] == [(f.track, f.offset) for f in expected.faces]


def test_main_decode_failure_survives_a_yield_in_a_later_window():
    from survng.app.face_capture.pipeline import CaptureProgress
    from survng.app.inference_runtime.types import InferenceShed

    progress = CaptureProgress()

    class Recording:
        def __init__(self):
            self.errors = []

        def __call__(self, start, end):
            if start < 0:
                self.errors.append("missing segment")
            else:
                yield 2.0, np.zeros((32, 32, 3), np.uint8)

    def busy(frame):
        raise InferenceShed("busy")

    def attempt(detect):
        return capture_event(
            plan_offsets=[0, 2], main_frames=Recording(), detect_people=detect,
            capture_faces=lambda crop: [], settings=SETTINGS, progress=progress,
        )

    with pytest.raises(InferenceShed):
        attempt(busy)
    resumed = attempt(lambda frame: [])
    assert resumed.main_frames == 1
    assert resumed.errors == ["main stream missing segment"]


def test_a_single_admission_per_attempt_makes_progress_across_people_on_one_frame():
    from survng.app.face_capture.pipeline import CaptureProgress
    from survng.app.inference_runtime.types import InferenceShed

    progress = CaptureProgress()
    answered = []
    allowance = 0

    def answer(kind, values):
        nonlocal allowance
        if allowance == 0:
            raise InferenceShed("no more capacity this turn")
        allowance -= 1
        answered.append(kind)
        return values

    def frame(*args):
        yield 0, np.zeros((720, 1280, 3), np.uint8)

    def attempt():
        nonlocal allowance
        allowance = 1
        return capture_event(
            plan_offsets=[0], sub_frames=frame, main_frames=frame,
            detect_people=lambda f: answer("people", [PERSON, (400, 50, 600, 650)]),
            find_faces=lambda f: answer("find", [_face(18)]),
            capture_faces=lambda f: answer("embed", [_face(18)]),
            settings=SETTINGS, progress=progress,
        )

    for _ in range(5):
        with pytest.raises(InferenceShed):
            attempt()
    result = attempt()
    assert answered == ["people", "find", "find", "people", "embed", "embed"]
    assert result.main_frames == result.sub_frames == 1
    assert result.candidates == len(result.faces) == 2


@pytest.mark.parametrize("interrupted", [True, False])
def test_equal_timestamps_on_different_segments_never_share_inference(monkeypatch, interrupted):
    from survng.app.face_capture.pipeline import CaptureProgress
    from survng.app.inference_runtime.types import InferenceShed

    rows = [{"path": "a.mp4", "start_epoch": 100.0}, {"path": "b.mp4", "start_epoch": 100.5}]
    progress = CaptureProgress()
    retry = False

    def frames(ffmpeg, path, *args, **kwargs):
        if path.name == "a.mp4":
            if retry:
                raise OSError("first segment gone")
            yield 1.0, np.full((720, 1280, 3), 100, np.uint8)
        else:
            yield 0.5, np.full((720, 1280, 3), 200, np.uint8)

    def people(frame):
        if frame[0, 0, 0] == 100:
            return [PERSON, (400, 50, 600, 650)] if interrupted else []
        return [] if interrupted else [PERSON]

    def faces(crop):
        if interrupted and calls:
            raise InferenceShed("busy")
        calls.append(1)
        return [_face(20)]

    def attempt():
        source = _StreamSource("main", lambda *_: rows, 101, "ffmpeg", None)
        return capture_event(plan_offsets=[0], main_frames=source, detect_people=people,
                             capture_faces=faces, settings=SETTINGS, progress=progress)

    monkeypatch.setattr(_StreamSource, "_size", lambda *_: (1280, 720))
    monkeypatch.setattr("survng.app.recording_frame_runs.stream_frames", frames)
    calls = []
    if interrupted:
        with pytest.raises(InferenceShed):
            attempt()
        retry = True
        assert not attempt().faces
    else:
        result = attempt()
        assert result.main_frames == 2
        assert len(result.faces) == 1 and result.faces[0].crop.mean() == 200
