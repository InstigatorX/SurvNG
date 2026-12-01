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
            "raw_displacement_ratio": edge, "raw_path_ratio": edge, "filtered_path_ratio": edge,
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
                                      "raw_displacement_ratio": 0, "raw_path_ratio": 0, "filtered_path_ratio": 0,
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


# Independent review: a box that grows or shrinks steadily with one edge fixed
# is a vehicle arriving, pivoting or leaving, not a cut.
def _history(boxes):
    return [[t, x1 * 1000, y1 * 1000, x2 * 1000, y2 * 1000] for t, x1, y1, x2, y2 in boxes]


def test_a_car_arriving_from_behind_something_onto_the_known_place_is_moving():
    # Its right edge stays at a hedge while the car comes out to the left.
    arriving = [(t, 0.40 + 0.025 * (6 - t), 0.600, 0.579, 0.651) for t in range(7)]
    assert edge_anchored_motion(arriving) is None
    sighting = night_car(0.0, samples=7)
    annotate_box_history_motion(sighting, _history(arriving), width=1000, height=1000)
    admission = judge(parked_overnight(), sighting)
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.attribution.evidence.edge_anchored_motion is False


def test_a_known_car_pivoting_out_of_its_bay_is_moving():
    # Rear and top stay; the front swings out: 12% wider and 18% taller.
    pivot = [(t, 0.400, 0.600, 0.579 + 0.0035 * t, 0.651 + 0.0015 * t) for t in range(7)]
    assert edge_anchored_motion(pivot) is None
    sighting = night_car(0.0, samples=7)
    annotate_box_history_motion(sighting, _history(pivot), width=1000, height=1000)
    assert judge(parked_overnight(), sighting).attribution.role is ObjectActivityRole.ACTIVE


def test_a_sighting_judged_on_its_edges_never_teaches_or_moves_the_memory():
    attributor = parked_overnight()
    before = [(subject.box, list(subject.stable_event_keys)) for _, subject in attributor.memory._subjects]
    admission = judge(attributor, snow_cut_car(0.03, 0.001))
    after = [(subject.box, list(subject.stable_event_keys)) for _, subject in attributor.memory._subjects]
    assert admission.attribution.evidence.edge_anchored_motion is True
    assert after == before


def test_a_known_car_that_leaves_forgets_its_place_by_its_centre():
    # Its edges still read movement (active) but less than the bound at which
    # a place is forgotten; its centre is past it.
    attributor = parked_overnight()
    admission = judge(attributor, snow_cut_car(0.05, 0.012))
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.attribution.evidence.edge_anchored_motion is True
    assert attributor.memory.count(attributor.camera_id) == 0


# Other snow tracks of the parked car on 2026-12-01.
SNOW_CUT_FIRST = [(34.59, 907, 1319, 1079, 1433), (47.39, 905, 1315, 1256, 1456), (48.24, 907, 1301, 1260, 1444),
                  (48.74, 908, 1303, 1241, 1445), (49.24, 907, 1304, 1259, 1443), (53.74, 907, 1303, 1252, 1444)]
SNOW_WIDE_FIRST = [(11.69, 905, 1304, 1264, 1449), (18.09, 908, 1301, 1239, 1445), (18.94, 907, 1311, 1245, 1447),
                   (19.44, 907, 1305, 1240, 1444), (19.94, 905, 1307, 1253, 1445), (24.44, 908, 1301, 1233, 1448)]
SNOW_CUT_LAST = [(5.89, 907, 1311, 1251, 1440), (12.19, 908, 1316, 1244, 1444), (18.49, 905, 1304, 1257, 1444),
                 (24.79, 907, 1304, 1245, 1445), (25.59, 905, 1308, 1249, 1447), (26.09, 908, 1301, 1264, 1447),
                 (26.59, 909, 1309, 1211, 1448)]


@pytest.mark.parametrize("track", [SNOW_CUT_FIRST, SNOW_WIDE_FIRST], ids=["cut-first-09:51", "wide-first-09:52"])
def test_one_odd_frame_at_the_start_of_a_snow_track_still_leaves_it_still(track):
    boxes = normalized(track)
    edge = edge_anchored_motion(boxes)
    assert edge is not None
    assert edge.displacement_ratio < _movement_threshold(boxes[-1][1:])


def test_a_snow_track_that_ends_on_a_cut_box_keeps_its_centre_measure():
    # 09:49Z: indistinguishable from a car leaving behind something.
    assert edge_anchored_motion(normalized(SNOW_CUT_LAST)) is None


def test_a_large_close_vehicle_pivoting_less_than_a_tenth_is_judged_on_its_centre():
    # Box 0.6 x 0.4: its movement threshold is capped at 0.02, so growing 9.5%
    # about a fixed corner moves its centre by 1.7 thresholds. The size change
    # the edges may ignore is bounded by movement thresholds too.
    pivot = [(t, 0.200, 0.400, 0.800 + 0.057 * t / 6, 0.800 + 0.038 * t / 6) for t in range(7)]
    assert edge_anchored_motion(pivot) is None
