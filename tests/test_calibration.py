from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from survng.app import main
from survng.app.calibration import (
    apply_calibration_changes,
    build_calibration_report,
    calibration_configuration_fingerprint,
    calibration_configuration_payload,
)
from survng.app.config import AppConfig, CameraConfig
from survng.app.events import EventStore
from survng.app.intelligence_routes import (
    CalibrationApplyRequest,
    CalibrationPreviewRequest,
    CalibrationRollbackRequest,
    CalibrationRunRequest,
)
from survng.app.main_database import forget_startup_recovery


def test_calibration_fingerprint_excludes_camera_credentials() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://secret-user:secret-password@192.0.2.2/stream",
    )])

    payload = calibration_configuration_payload(config)
    encoded = str(payload)

    assert "secret-user" not in encoded
    assert "secret-password" not in encoded
    assert len(calibration_configuration_fingerprint(config)) == 64


def test_calibration_changes_apply_as_one_validated_candidate() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
    )])

    candidate, changes = apply_calibration_changes(config, [
        {
            "scope": "global",
            "setting": "motion.visual_backup_min_score",
            "proposed": 0.76,
        },
        {
            "scope": "camera",
            "camera_id": "gate",
            "setting": "motion.visual_backup_min_consecutive",
            "proposed": 4,
        },
        {
            "scope": "global",
            "setting": "detector.event_confirmation_frames",
            "proposed": 3,
        },
    ])

    assert config.motion_qualification.visual_backup_min_score == 0.70
    assert candidate.motion_qualification.visual_backup_min_score == 0.76
    assert candidate.cameras[0].motion_qualification.visual_backup_min_consecutive == 4
    assert candidate.detector.event_confirmation_frames == 3
    assert len(changes) == 3


def test_calibration_rejects_large_single_step_and_supports_inheritance() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
        motion_qualification={"visual_backup_min_score": 0.75},
    )])

    with pytest.raises(ValueError, match="at most 0.1"):
        apply_calibration_changes(config, [{
            "scope": "global",
            "setting": "motion.visual_backup_min_score",
            "proposed": 0.90,
        }])

    candidate, changes = apply_calibration_changes(config, [{
        "scope": "camera",
        "camera_id": "gate",
        "setting": "motion.visual_backup_min_score",
        "proposed": None,
    }])

    assert changes[0]["before"] == 0.75
    assert changes[0]["after"] is None
    assert candidate.cameras[0].motion_qualification.visual_backup_min_score is None


def test_system_report_keeps_dissenting_cameras_scoped_independently() -> None:
    config = AppConfig(cameras=[
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://192.0.2.2/a"),
        CameraConfig(id="yard", name="Yard", stream_url="rtsp://192.0.2.3/a"),
        CameraConfig(id="porch", name="Porch", stream_url="rtsp://192.0.2.4/a"),
    ])
    common = {
        "setting": "visual_backup_min_score",
        "value": 0.75,
        "support_count": 3,
        "average_confidence": 0.9,
        "reasons": ["Repeated empty rescue attempts."],
        "evidence": [],
    }
    reports = {
        "gate": {"analyzed": 12, "recommendations": [common]},
        "yard": {"analyzed": 12, "recommendations": [common]},
        "porch": {
            "analyzed": 12,
            "recommendations": [{**common, "value": 0.65}],
        },
    }

    report = build_calibration_report(config, reports, mode="standard")

    assert not any(item["scope"] == "global" for item in report["recommendations"])
    assert {
        (item["camera_id"], item["proposed"])
        for item in report["recommendations"]
    } == {("gate", 0.75), ("yard", 0.75), ("porch", 0.65)}


def test_system_report_requires_all_cameras_for_global_recommendation() -> None:
    config = AppConfig(cameras=[
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://192.0.2.2/a"),
        CameraConfig(id="yard", name="Yard", stream_url="rtsp://192.0.2.3/a"),
    ])
    common = {
        "setting": "visual_backup_min_score",
        "value": 0.75,
        "support_count": 3,
        "reasons": ["Repeated empty rescue attempts."],
    }

    partial = build_calibration_report(
        config,
        {"gate": {"analyzed": 12, "recommendations": [common]}},
        mode="standard",
    )
    complete = build_calibration_report(
        config,
        {
            "gate": {"analyzed": 12, "recommendations": [common]},
            "yard": {"analyzed": 12, "recommendations": [common]},
        },
        mode="standard",
    )

    assert not any(item["scope"] == "global" for item in partial["recommendations"])
    assert any(
        item["scope"] == "global" and item["proposed"] == 0.75
        for item in complete["recommendations"]
    )


def test_detection_off_camera_is_excluded_from_site_agreement() -> None:
    config = AppConfig(cameras=[
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://192.0.2.2/a"),
        CameraConfig(id="yard", name="Yard", stream_url="rtsp://192.0.2.3/a"),
    ])
    common = {
        "setting": "visual_backup_min_score",
        "value": 0.75,
        "support_count": 3,
        "reasons": ["Repeated empty rescue attempts."],
    }

    reviewed = build_calibration_report(
        config,
        {"gate": {"analyzed": 12, "recommendations": [common]}},
        mode="system_weekly",
        eligible_camera_ids=["gate"],
    )
    withheld = build_calibration_report(
        config,
        {"gate": {"analyzed": 12, "recommendations": [common]}},
        mode="system_weekly",
        eligible_camera_ids=["gate", "yard"],
    )

    site_wide = [
        item for item in reviewed["recommendations"]
        if item["scope"] == "global" and item["proposed"] == 0.75
    ]
    assert site_wide
    assert set(site_wide[0]["affected_cameras"]) == {"gate", "yard"}
    assert reviewed["excluded_cameras"] == [{"camera_id": "yard", "camera_name": "Yard"}]
    assert not any(item["scope"] == "global" for item in withheld["recommendations"])


def test_global_recommendation_preserves_needed_explicit_override_change() -> None:
    config = AppConfig(cameras=[
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://192.0.2.2/a"),
        CameraConfig(
            id="yard",
            name="Yard",
            stream_url="rtsp://192.0.2.3/a",
            motion_qualification={"visual_backup_min_score": 0.65},
        ),
    ])
    common = {
        "setting": "visual_backup_min_score",
        "value": 0.75,
        "support_count": 3,
        "reasons": ["Repeated empty rescue attempts."],
    }

    report = build_calibration_report(
        config,
        {
            "gate": {"analyzed": 12, "recommendations": [common]},
            "yard": {"analyzed": 12, "recommendations": [common]},
        },
        mode="standard",
    )

    assert any(item["scope"] == "global" for item in report["recommendations"])
    assert any(
        item["scope"] == "camera"
        and item["camera_id"] == "yard"
        and item["proposed"] == 0.75
        for item in report["recommendations"]
    )


def test_calibration_rejects_malformed_class_settings_and_non_finite_values() -> None:
    config = AppConfig()

    with pytest.raises(ValueError, match="valid object class"):
        apply_calibration_changes(config, [{
            "scope": "global",
            "setting": "detector.class_confidence.person.bad",
            "proposed": 0.7,
        }])
    with pytest.raises(ValueError, match="finite"):
        apply_calibration_changes(config, [{
            "scope": "global",
            "setting": "detector.confidence_threshold",
            "proposed": float("nan"),
        }])


def test_calibration_ledger_is_durable_and_contains_inverse_values() -> None:
    with TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        run = store.create_calibration_run(
            mode="quick",
            camera_ids=["gate"],
            configuration_fingerprint="a" * 64,
        )
        store.update_calibration_run(
            int(run["id"]),
            status="completed",
            result={"recommendations": []},
        )
        summary = store.calibration_runs()[0]
        detail = store.get_calibration_run(int(run["id"]))
        change_set = store.create_calibration_change_set(
            run_id=int(run["id"]),
            parent_change_set_id=None,
            action="apply",
            status="collecting",
            evaluation_hours=24,
            configuration_fingerprint_before="a" * 64,
            configuration_fingerprint_after="b" * 64,
            changes=[{
                "id": "1:1",
                "scope": "camera",
                "camera_id": "gate",
                "setting": "motion.visual_backup_min_score",
                "before": None,
                "after": 0.75,
            }],
            apply_result={"apply_mode": "hot"},
        )

        reloaded = EventStore(Path(tmpdir)).get_calibration_change_set(int(change_set["id"]))

        assert reloaded is not None
        assert summary["result"] == {}
        assert detail is not None and detail["result"] == {"recommendations": []}
        assert reloaded["changes"][0]["before"] is None
        assert reloaded["changes"][0]["after"] == 0.75
        assert reloaded["configuration_fingerprint_after"] == "b" * 64


def test_restart_interrupts_cancelling_calibration_run() -> None:
    with TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        store = EventStore(root)
        run = store.create_calibration_run(
            mode="standard", camera_ids=["gate"], configuration_fingerprint="a" * 64,
        )
        store.update_calibration_run(int(run["id"]), status="cancelling")

        forget_startup_recovery()  # simulate a new process
        restored = EventStore(root).get_calibration_run(int(run["id"]))

    assert restored is not None
    assert restored["status"] == "interrupted"
    assert "restarted" in restored["error"]


def test_calibration_history_can_query_system_modes_without_mixed_limit() -> None:
    with TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        weekly = store.create_calibration_run(
            mode="system_weekly", camera_ids=["gate"],
            configuration_fingerprint="a" * 64,
        )
        store.update_calibration_run(int(weekly["id"]), status="completed", result={})
        for index in range(100):
            run = store.create_calibration_run(
                mode="quick", camera_ids=["gate"],
                configuration_fingerprint=f"{index:064x}"[-64:],
            )
            store.update_calibration_run(int(run["id"]), status="completed", result={})

        selected = store.calibration_runs(
            1, mode="system_weekly", statuses={"completed"},
        )

    assert [run["id"] for run in selected] == [weekly["id"]]


def test_calibration_ledger_tracks_individually_rolled_back_changes() -> None:
    with TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        source = store.create_calibration_change_set(
            run_id=None,
            parent_change_set_id=None,
            action="apply",
            status="partially_rolled_back",
            evaluation_hours=24,
            configuration_fingerprint_before="a" * 64,
            configuration_fingerprint_after="b" * 64,
            changes=[],
            apply_result={},
        )
        store.create_calibration_change_set(
            run_id=None,
            parent_change_set_id=int(source["id"]),
            action="rollback",
            status="rolled_back",
            evaluation_hours=24,
            configuration_fingerprint_before="b" * 64,
            configuration_fingerprint_after="a" * 64,
            changes=[{"source_change_id": "source:1"}],
            apply_result={},
        )

        assert store.calibration_rollback_change_ids(int(source["id"])) == {"source:1"}


def test_calibration_apply_accepts_only_persisted_recommendation_ids() -> None:
    config = AppConfig(
        audit_ai={"allow_apply_recommendations": True},
        cameras=[CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://192.0.2.2/stream",
        )],
    )
    fingerprint = calibration_configuration_fingerprint(config)
    recommendation = {
        "id": "approved",
        "scope": "camera",
        "camera_id": "gate",
        "setting": "motion.visual_backup_min_score",
        "current": None,
        "current_effective": 0.70,
        "proposed": 0.76,
    }
    events = SimpleNamespace(
        get_calibration_run=lambda _run_id: {
            "id": 3,
            "status": "completed",
            "configuration_fingerprint": fingerprint,
            "result": {"recommendations": [recommendation]},
        },
        create_calibration_change_set=Mock(return_value={"id": 8, "status": "collecting"}),
    )
    request = CalibrationApplyRequest(
        recommendation_ids=["approved"],
        confirmed=True,
        configuration_fingerprint=fingerprint,
        evaluation_hours=24,
    )

    def apply(candidate: AppConfig):
        main.config = candidate
        return candidate, {
            "apply_mode": "hot",
            "camera_workers_restarted": False,
            "subsystems_restarted": [],
            "hot_updated": ["motion_qualification"],
        }

    with (
        patch.object(main, "config", config),
        patch.object(main, "manager", SimpleNamespace(events=events)),
        patch.object(main, "apply_config_update", side_effect=apply),
    ):
        response = main._intelligence_route_bundle.service.calibration_apply(3, request)

    assert response["ok"] is True
    persisted = events.create_calibration_change_set.call_args.kwargs["changes"]
    assert persisted[0]["before"] is None
    assert persisted[0]["after"] == 0.76


def test_calibration_preview_validates_without_applying() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
    )])
    fingerprint = calibration_configuration_fingerprint(config)
    recommendation = {
        "id": "approved",
        "scope": "camera",
        "camera_id": "gate",
        "setting": "motion.visual_backup_min_score",
        "current": None,
        "current_effective": 0.70,
        "proposed": 0.76,
    }
    events = SimpleNamespace(get_calibration_run=lambda _run_id: {
        "id": 3,
        "status": "completed",
        "configuration_fingerprint": fingerprint,
        "result": {"recommendations": [recommendation]},
    })

    with (
        patch.object(main, "config", config),
        patch.object(main, "manager", SimpleNamespace(events=events)),
        patch.object(main, "apply_config_update") as apply,
    ):
        result = main._intelligence_route_bundle.service.calibration_preview(
            3,
            CalibrationPreviewRequest(
                recommendation_ids=["approved"],
                configuration_fingerprint=fingerprint,
            ),
        )

    assert result["ready"] is True
    assert result["camera_ids"] == ["gate"]
    assert result["changes"][0]["after"] == 0.76
    apply.assert_not_called()


def test_calibration_run_can_be_cancelled_between_cameras() -> None:
    with TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        run = store.create_calibration_run(
            mode="standard",
            camera_ids=["gate"],
            configuration_fingerprint="a" * 64,
        )
        cancel = main._intelligence_route_bundle.service._calibration_cancel_events
        event = main.threading.Event()
        cancel[int(run["id"])] = event
        event.set()
        manager = SimpleNamespace(events=store)

        main._intelligence_route_bundle.service._run_system_calibration(
            int(run["id"]),
            ["gate"],
            "standard",
            AppConfig(cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://192.0.2.2/a")]),
            manager,
            event,
        )

        cancelled = store.get_calibration_run(int(run["id"]))
        assert cancelled is not None
        assert cancelled["status"] == "cancelled"
        assert cancelled["completed_at"]


def test_calibration_keep_requires_completed_evaluation() -> None:
    events = SimpleNamespace(
        get_calibration_change_set=lambda _change_set_id: {"id": 8, "action": "apply", "status": "evaluated"},
        update_calibration_change_set_status=Mock(return_value={"id": 8, "status": "kept"}),
    )
    with patch.object(main, "manager", SimpleNamespace(events=events)):
        result = main._intelligence_route_bundle.service.keep_calibration_changes(8)

    assert result["status"] == "kept"
    events.update_calibration_change_set_status.assert_called_once_with(8, "kept")


def test_calibration_run_records_worker_start_failure() -> None:
    config = AppConfig(
        audit_ai={"enabled": True, "api_key": "configured"},
        cameras=[CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://192.0.2.2/stream",
        )],
    )
    events = SimpleNamespace(
        calibration_runs=lambda _limit: [],
        calibration_change_sets=lambda _limit: [],
        create_calibration_run=Mock(return_value={"id": 11, "status": "queued"}),
        update_calibration_run=Mock(),
    )

    with (
        patch.object(main, "config", config),
        patch.object(main, "manager", SimpleNamespace(events=events)),
        patch("survng.app.main.threading.Thread.start", side_effect=RuntimeError("no threads")),
        pytest.raises(HTTPException) as raised,
    ):
        main._intelligence_route_bundle.service.start_calibration_run(CalibrationRunRequest(camera_ids=["gate"]))

    assert raised.value.status_code == 503
    assert events.update_calibration_run.call_args.kwargs["status"] == "failed"
    assert "calibration" not in main._active_ai_operations()


def test_registered_calibration_worker_holds_reload_lease_for_entire_run() -> None:
    observed: list[dict[str, int]] = []

    def worker() -> None:
        observed.append(main._active_ai_operations())

    thread = main._intelligence_route_bundle.service._start_registered_ai_thread(
        "calibration",
        worker,
        (),
        name="test-calibration-lease",
    )
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert observed == [{"calibration": 1}]
    assert "calibration" not in main._active_ai_operations()


def test_calibration_rollback_reports_newer_value_conflict() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
        motion_qualification={"visual_backup_min_score": 0.80},
    )])
    events = SimpleNamespace(
        calibration_rollback_change_ids=lambda _change_set_id: set(),
        get_calibration_change_set=lambda _change_set_id: {
        "id": 8,
        "run_id": 3,
        "action": "apply",
        "changes": [{
            "id": "3:1",
            "scope": "camera",
            "camera_id": "gate",
            "setting": "motion.visual_backup_min_score",
            "before": None,
            "after": 0.76,
        }],
    })
    request = CalibrationRollbackRequest(confirmed=True)

    with (
        patch.object(main, "config", config),
        patch.object(main, "manager", SimpleNamespace(events=events)),
        pytest.raises(HTTPException) as raised,
    ):
        main._intelligence_route_bundle.service.calibration_rollback(8, request)

    assert raised.value.status_code == 409
    assert raised.value.detail["conflicts"][0]["current"] == 0.80


@pytest.mark.parametrize("with_current_setting", [False, True])
def test_calibration_rollback_skips_settings_this_version_removed(with_current_setting) -> None:
    config = AppConfig(motion_qualification={"visual_backup_min_score": 0.76})
    changes = [{
        "id": "3:1", "scope": "global", "camera_id": "",
        "setting": "detector.tracking.sample_fps", "before": 2.0, "after": 2.5,
    }]
    if with_current_setting:
        changes.append({
            "id": "3:2", "scope": "global", "camera_id": "",
            "setting": "motion.visual_backup_min_score", "before": 0.70, "after": 0.76,
        })
    events = SimpleNamespace(
        calibration_rollback_change_ids=lambda _change_set_id: set(),
        get_calibration_change_set=lambda _change_set_id: {
            "id": 8, "run_id": 3, "action": "apply", "changes": changes,
        },
    )
    service = main._intelligence_route_bundle.service
    persisted = Mock(side_effect=RuntimeError("reached the save step"))

    with (
        patch.object(main, "config", config),
        patch.object(main, "manager", SimpleNamespace(events=events)),
        patch("survng.app.intelligence_routes.apply_calibration_changes", persisted),
    ):
        if with_current_setting:
            with pytest.raises(RuntimeError, match="reached the save step"):
                service.calibration_rollback(8, CalibrationRollbackRequest(confirmed=True))
            assert [item["setting"] for item in persisted.call_args.args[1]] == [
                "motion.visual_backup_min_score",
            ]
        else:
            with pytest.raises(HTTPException) as raised:
                service.calibration_rollback(8, CalibrationRollbackRequest(confirmed=True))
            assert raised.value.status_code == 409
            assert raised.value.detail == "this version no longer has the settings that were changed"
            persisted.assert_not_called()


def test_calibration_evaluation_refuses_confounded_configuration() -> None:
    baseline = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
    )])
    changed = baseline.model_copy(deep=True)
    changed.motion_qualification.visual_backup_min_score = 0.76
    events = SimpleNamespace(
        get_calibration_change_set=lambda _change_set_id: {
            "id": 8,
            "run_id": 3,
            "configuration_fingerprint_after": calibration_configuration_fingerprint(
                baseline
            ),
            "changes": [],
        },
        get_calibration_run=lambda _run_id: {"result": {}},
        update_calibration_evaluation=Mock(),
    )

    with patch.object(main, "config", changed):
        main._intelligence_route_bundle.service._run_calibration_evaluation(
            8,
            changed,
            SimpleNamespace(events=events),
        )

    evaluation = events.update_calibration_evaluation.call_args.args[1]
    assert evaluation["outcome"] == "inconclusive"
    assert evaluation["comparison_basis"] == "configuration_conflict"


def test_automatic_inherit_is_not_offered_when_it_changes_the_effective_value() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
        motion_qualification={"visual_backup_min_score": 0.90},
    )])
    report = build_calibration_report(config, {
        "gate": {
            "analyzed": 4,
            "recommendations": [{
                "setting": "visual_backup_min_score",
                "value": 0.90,
                "support_count": 2,
                "reasons": ["Keep the current score."],
                "evidence": [],
            }],
        },
    }, mode="standard")
    assert all(item.get("proposed") not in (None, "inherit") or item.get("scope") != "camera"
               for item in report["recommendations"])

    with pytest.raises(ValueError, match="at most 0.1"):
        apply_calibration_changes(config, [{
            "scope": "camera",
            "camera_id": "gate",
            "setting": "motion.visual_backup_min_score",
            "proposed": None,
        }])

    inherited = config.model_copy(deep=True)
    inherited.cameras[0].motion_qualification.visual_backup_min_score = None
    restored, changes = apply_calibration_changes(inherited, [{
        "scope": "camera",
        "camera_id": "gate",
        "setting": "motion.visual_backup_min_score",
        "proposed": 0.90,
    }], restore=True)
    assert restored.cameras[0].motion_qualification.visual_backup_min_score == 0.90
    assert changes[0]["after"] == 0.90


def test_inherit_and_site_change_use_the_finished_effective_value() -> None:
    config = AppConfig(cameras=[CameraConfig(
        id="gate",
        name="Gate",
        stream_url="rtsp://192.0.2.2/stream",
        motion_qualification={"visual_backup_min_score": 0.75},
    )])
    orders = (
        [
            {"scope": "global", "setting": "motion.visual_backup_min_score", "proposed": 0.76},
            {"scope": "camera", "camera_id": "gate", "setting": "motion.visual_backup_min_score", "proposed": None},
        ],
        [
            {"scope": "camera", "camera_id": "gate", "setting": "motion.visual_backup_min_score", "proposed": None},
            {"scope": "global", "setting": "motion.visual_backup_min_score", "proposed": 0.76},
        ],
    )
    for changes in orders:
        candidate, _applied = apply_calibration_changes(config, changes)
        assert candidate.cameras[0].motion_qualification.visual_backup_min_score is None
        assert candidate.motion_qualification.visual_backup_min_score == 0.76
