"""A parked vehicle whose box snow cuts on one side is not moving.

On front-door (2026-12-01, 09:48-09:52Z) snow at the lens cut the right side
of the parked car's box in some frames. Its centre moved by up to 0.0071
against a movement threshold of 0.0059, so the whole track was judged
credibly moving and raised an incident. Its left, top and bottom edges did
not move.
"""
import pytest

from survng.app.object_activity import ObjectActivityAttributor, ObjectActivityRole, annotate_box_history_motion
from survng.app.object_motion import (
    _movement_threshold,
    edge_anchored_motion,
    estimate_object_motion,
)
from tests.test_object_activity import night_car, parked_overnight

W, H = 2560, 1920
# Event 174347: one track of the parked car; (907-1117) and (904-1211) are cut.
SNOW_TRACK = [
    (45.89, 904, 1312, 1211, 1439), (52.14, 908, 1315, 1237, 1455), (55.39, 907, 1308, 1240, 1447),
    (55.89, 907, 1324, 1117, 1432), (56.39, 908, 1317, 1237, 1443), (58.39, 907, 1324, 1237, 1440),
    (64.64, 905, 1319, 1243, 1443),
]


def normalized(track):
    return [(t, x1 / W, y1 / H, x2 / W, y2 / H) for t, x1, y1, x2, y2 in track]


def centres(boxes):
    return [(t, (x1 + x2) / 2, (y1 + y2) / 2) for t, x1, y1, x2, y2 in boxes]


def test_the_snow_cut_track_moves_by_its_centre_but_not_by_its_edges():
    boxes = normalized(SNOW_TRACK)
    threshold = _movement_threshold(boxes[-1][1:])
    centre = estimate_object_motion(centres(boxes))
    edge = edge_anchored_motion(boxes)
    assert centre.displacement_ratio >= threshold
    assert edge is not None
    assert edge.displacement_ratio < threshold / 2
    assert edge.raw_displacement_ratio < threshold / 2
    assert edge.isolated_points_rejected == 0


def test_a_vehicle_that_moves_moves_its_edges_too():
    boxes = [(t, 0.30 + 0.01 * t, 0.60, 0.45 + 0.01 * t, 0.70) for t in range(6)]
    centre = estimate_object_motion(centres(boxes))
    edge = edge_anchored_motion(boxes)
    assert edge.displacement_ratio == pytest.approx(centre.displacement_ratio)
    assert edge.excursion_ratio == pytest.approx(centre.excursion_ratio)


def test_a_track_that_ends_on_a_cut_box_keeps_its_centre():
    # Indistinguishable from a vehicle leaving behind something or out of
    # the frame: its trailing edge moves while the edge at the obstacle stays.
    leaving = [(0, 0.30, 0.60, 0.45, 0.70), (1, 0.30, 0.60, 0.45, 0.70),
               (2, 0.34, 0.60, 0.45, 0.70), (3, 0.38, 0.60, 0.45, 0.70)]
    assert edge_anchored_motion(leaving) is None
    snow_last = normalized(SNOW_TRACK[:4])
    assert edge_anchored_motion(snow_last) is None


@pytest.mark.parametrize("boxes", [[], [(0, 0.1, 0.1, 0.2, 0.2)], [(0, 0.2, 0.1, 0.1, 0.2), (1, "x", 0, 1, 1)]])
def test_too_little_or_invalid_evidence_has_no_edge_estimate(boxes):
    assert edge_anchored_motion(boxes) is None


def test_live_tracking_records_the_edge_estimate_and_clears_a_stale_one():
    observation = {}
    annotate_box_history_motion(observation, [list(item) for item in SNOW_TRACK], width=W, height=H)
    assert observation["temporal_edge_motion"]["version"] == 2
    annotate_box_history_motion(observation, [list(item) for item in SNOW_TRACK[:4]], width=W, height=H)
    assert "temporal_edge_motion" not in observation


AT = 1000.0 + 8 * 60.0 + 600.0  # eight still sightings, then past the minimum known time


def snow_cut_car(centre: float, edge: float | None, **values):
    sighting = night_car(centre, samples=7, **values)
    if edge is not None:
        sighting["temporal_edge_motion"] = {
            "version": 2, "displacement_ratio": edge, "excursion_ratio": edge,
            "raw_displacement_ratio": edge, "filtered_path_ratio": edge,
            "samples": 7, "isolated_points_rejected": 0,
        }
    return sighting


def judge(attributor, sighting):
    return attributor.admit([sighting], {}, event_key="snow", observed_at_epoch=AT)[0]


def test_a_well_known_parked_car_cut_by_snow_is_scene_context():
    admission = judge(parked_overnight(), snow_cut_car(0.03, 0.001))
    evidence = admission.attribution.evidence
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is False
    assert evidence.edge_anchored_motion is True
    assert evidence.centre_displacement_ratio == pytest.approx(0.03)
    assert evidence.displacement_ratio == pytest.approx(0.001)


def test_a_new_car_is_judged_on_its_centre():
    admission = ObjectActivityAttributor("enforce", "high").admit(
        [snow_cut_car(0.03, 0.001)], {}, event_key="new", observed_at_epoch=AT,
    )[0]
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.attribution.evidence.edge_anchored_motion is False


def test_a_car_seen_only_a_few_times_is_judged_on_its_centre():
    admission = judge(parked_overnight(sightings=3), snow_cut_car(0.03, 0.001))
    assert admission.attribution.role is ObjectActivityRole.ACTIVE


def test_a_known_car_whose_track_ends_cut_is_judged_on_its_centre():
    attributor = parked_overnight()
    admission = judge(attributor, snow_cut_car(0.03, None))
    assert admission.attribution.role is ObjectActivityRole.ACTIVE


def test_a_known_car_that_moves_its_edges_is_moving_and_forgotten_there():
    attributor = parked_overnight()
    admission = judge(attributor, snow_cut_car(0.03, 0.03))
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert attributor.memory.count(attributor.camera_id) == 0


def test_the_edges_never_make_a_car_look_more_still_than_it_moved_elsewhere():
    # A zone entry, or the edge estimate larger than the centre's, changes nothing.
    entering = judge(parked_overnight(), snow_cut_car(0.03, 0.001, temporal_zone_entry=True))
    assert entering.attribution.role is ObjectActivityRole.ACTIVE
    assert entering.attribution.evidence.edge_anchored_motion is False
    larger = judge(parked_overnight(), snow_cut_car(0.001, 0.03))
    assert larger.attribution.evidence.displacement_ratio == pytest.approx(0.001)
    assert larger.attribution.role is ObjectActivityRole.SCENE_CONTEXT


@pytest.mark.parametrize("payload", [None, [], {"version": 1}, {"version": 2, "displacement_ratio": "x"},
                                     {"version": 2, "displacement_ratio": -1, "excursion_ratio": 0,
                                      "raw_displacement_ratio": 0, "filtered_path_ratio": 0,
                                      "samples": 7, "isolated_points_rejected": 0}])
def test_a_malformed_edge_estimate_is_ignored(payload):
    sighting = night_car(0.03, samples=7)
    sighting["temporal_edge_motion"] = payload
    assert judge(parked_overnight(), sighting).attribution.role is ObjectActivityRole.ACTIVE


def test_recorded_refinement_measures_each_track_on_its_frames():
    from types import SimpleNamespace

    import numpy as np

    from survng.app.motion_pipeline.recorded_evidence import _temporal_edge_motion

    frame = np.zeros((H, W, 3), dtype=np.uint8)
    samples = [SimpleNamespace(offset=t, frame=frame) for t, *_ in SNOW_TRACK]
    track = SimpleNamespace(observations={
        index: {"box": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}}
        for index, (_t, x1, y1, x2, y2) in enumerate(SNOW_TRACK)
    })
    measured = _temporal_edge_motion(track, samples)
    expected = edge_anchored_motion(normalized(SNOW_TRACK))
    assert measured == expected
