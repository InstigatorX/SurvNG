from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from survng.app.config import ObjectTrackingConfig
from survng.app.incident_queries import IncidentQueryService
from survng.app.security import required_api_scope


def manager_for_analysis(*, enabled=True, accepting=True, recorded=False, mode="on_demand"):
    status = {"camera_id": "gate", "status": "deferred", "episodes": [{"camera_id": "gate", "admission": "deferred", "status": "deferred"}], "remaining": 1}
    events = Mock()
    events.incident_analysis_status.return_value = status
    events.request_incident_analysis.return_value = {**status, "status": "queued"}
    worker = SimpleNamespace(
        tracking_lifecycle=SimpleNamespace(
            enabled=lambda: enabled, accepting=lambda: accepting, recorded_available=lambda: recorded,
        ),
        motion_incidents=SimpleNamespace(notify_scene_analysis_requested=Mock()),
    )
    return SimpleNamespace(events=events, workers={"gate": worker}, config=SimpleNamespace(
        detector=SimpleNamespace(tracking=ObjectTrackingConfig(analysis_mode=mode, enabled=enabled))))


def test_mode_defaults_eager_and_rejects_unknown_values():
    assert ObjectTrackingConfig().analysis_mode == "eager"
    with pytest.raises(ValidationError):
        ObjectTrackingConfig(analysis_mode="sometimes")


def test_status_reads_never_admit_work():
    manager = manager_for_analysis()
    assert IncidentQueryService.analysis(manager, "incident")["status"] == "deferred"
    manager.events.request_incident_analysis.assert_not_called()
    manager.workers["gate"].motion_incidents.notify_scene_analysis_requested.assert_not_called()


def test_explicit_request_admits_without_waiting_for_worker():
    manager = manager_for_analysis()
    assert IncidentQueryService.analysis(manager, "incident", request=True)["status"] == "queued"
    manager.events.request_incident_analysis.assert_called_once_with("incident", camera_ids={"gate"})
    manager.workers["gate"].motion_incidents.notify_scene_analysis_requested.assert_called_once_with()


def test_advisory_wake_failure_does_not_hide_durable_request(caplog):
    manager = manager_for_analysis()
    manager.workers["gate"].motion_incidents.notify_scene_analysis_requested.side_effect = (
        RuntimeError("wake failed")
    )
    assert IncidentQueryService.analysis(manager, "incident", request=True)["status"] == "queued"
    assert "incident analysis wake failed for camera gate" in caplog.text


@pytest.mark.parametrize("enabled,accepting,removed", [(False, True, False), (True, False, False), (True, True, True)])
def test_disabled_or_missing_camera_does_not_queue_forever(enabled, accepting, removed):
    manager = manager_for_analysis(enabled=enabled, accepting=accepting)
    if removed:
        manager.workers.clear()
    result = IncidentQueryService.analysis(manager, "incident", request=True)
    assert result["status"] == "unavailable"
    assert result["enabled"] is False
    manager.events.request_incident_analysis.assert_not_called()


def test_cached_results_still_available_when_detection_off():
    manager = manager_for_analysis(accepting=False)
    manager.events.incident_analysis_status.return_value["status"] = "complete"
    manager.events.incident_analysis_status.return_value["episodes"][0]["status"] = "complete"
    assert IncidentQueryService.analysis(manager, "incident")["status"] == "complete"


def test_explicit_open_can_review_deferred_history_after_opting_out():
    manager = manager_for_analysis(mode="eager")
    assert IncidentQueryService.analysis(manager, "incident", request=True)["status"] == "queued"


def test_eager_automatic_only_incident_has_no_extra_viewer_work():
    manager = manager_for_analysis(mode="eager")
    manager.events.incident_analysis_status.return_value["episodes"][0]["admission"] = "automatic"
    assert IncidentQueryService.analysis(manager, "incident", request=True)["enabled"] is False
    manager.events.request_incident_analysis.assert_not_called()


def test_disabled_first_camera_does_not_prevent_review_of_other_episodes():
    manager = manager_for_analysis()
    status = manager.events.incident_analysis_status.return_value
    status["camera_id"] = "offline"
    status["episodes"].insert(0, {"camera_id": "offline", "admission": "deferred", "status": "deferred"})
    result = IncidentQueryService.analysis(manager, "incident", request=True)
    assert result["enabled"] is True
    assert result["episodes"][0]["status"] == "unavailable"
    manager.events.request_incident_analysis.assert_called_once_with("incident", camera_ids={"gate"})


def test_unknown_incident_returns_404():
    manager = manager_for_analysis()
    manager.events.incident_analysis_status.side_effect = KeyError("missing")
    with pytest.raises(HTTPException) as caught:
        IncidentQueryService.analysis(manager, "missing", request=True)
    assert caught.value.status_code == 404
    manager.events.request_incident_analysis.assert_not_called()


def test_viewer_can_request_only_exact_bounded_analysis_endpoint():
    assert required_api_scope("POST", "/api/incidents/abc/analysis") == "read"
    for path in ("/api/incidents/abc/corrections", "/api/incidents/abc/analysis/reset",
                 "/api/incidents/abc/episodes/analysis", "/api/incidents//analysis"):
        assert required_api_scope("POST", path) == "admin"
    assert required_api_scope("DELETE", "/api/incidents/abc/analysis") == "admin"


def test_saved_evidence_can_be_requested_with_live_detection_off():
    manager = manager_for_analysis(accepting=False, recorded=True)
    result = IncidentQueryService.analysis(manager, "incident", request=True)
    assert result["enabled"] is True
    assert result["status"] == "queued"
    assert "message" not in result
    manager.events.request_incident_analysis.assert_called_once_with("incident", camera_ids={"gate"})


def test_completed_analysis_does_not_warn_about_current_camera_state():
    manager = manager_for_analysis(accepting=False)
    status = manager.events.incident_analysis_status.return_value
    status["status"] = status["episodes"][0]["status"] = "complete"
    assert "message" not in IncidentQueryService.analysis(manager, "incident")



def unanalyzed_manager(**options):
    manager = manager_for_analysis(mode="eager", **options)
    manager.events.incident_analysis_status.return_value = {
        "camera_id": "gate", "status": "unavailable", "remaining": 0,
        "episodes": [{"camera_id": "gate", "admission": None, "status": "unavailable", "startable": True}]}
    manager.events.incident_unanalyzed_views.return_value = [
        {"episode_id": "episode", "camera_id": "gate", "event_id": 7, "last_activity_epoch": 1767225700}]
    manager.events.get.return_value = {"id": 7, "created_at": "2026-01-01T00:00:00+00:00"}
    manager.workers["gate"].tracking_lifecycle.bookmark_scene_view = Mock(return_value=True)
    return manager


def test_starting_gives_an_unanalyzed_view_its_first_job_then_admits_it():
    manager = unanalyzed_manager()
    status = IncidentQueryService.analysis(manager, "incident")
    assert status["enabled"] is False and status["episodes"][0]["can_start"] is True
    # Reopening, or an ordinary request, creates nothing.
    assert IncidentQueryService.analysis(manager, "incident", request=True)["status"] == "unavailable"
    manager.events.incident_unanalyzed_views.assert_not_called()
    manager.events.request_incident_analysis.assert_not_called()
    IncidentQueryService.analysis(manager, "incident", request=True, start=True)
    manager.events.incident_unanalyzed_views.assert_called_once_with("incident", camera_ids={"gate"})
    bookmarked = manager.workers["gate"].tracking_lifecycle.bookmark_scene_view
    assert bookmarked.call_args.args[0] == 7 and bookmarked.call_args.args[1].timestamp() == 1767225600
    assert bookmarked.call_args.args[2] == 1767225700
    manager.events.request_incident_analysis.assert_called_once_with("incident", camera_ids={"gate"})
    manager.workers["gate"].motion_incidents.notify_scene_analysis_requested.assert_called_once_with()


def test_nothing_is_started_where_the_work_cannot_be_done():
    manager = unanalyzed_manager(accepting=False)
    assert IncidentQueryService.analysis(manager, "incident")["episodes"][0]["can_start"] is False
    IncidentQueryService.analysis(manager, "incident", request=True, start=True)
    manager.events.incident_unanalyzed_views.assert_not_called()
    manager.events.request_incident_analysis.assert_not_called()
    # A lifecycle that declines (tracking off, shutting down) leaves nothing to admit.
    declined = unanalyzed_manager()
    declined.workers["gate"].tracking_lifecycle.bookmark_scene_view.return_value = False
    IncidentQueryService.analysis(declined, "incident", request=True, start=True)
    declined.events.request_incident_analysis.assert_not_called()
    # Declined because another request made the job first: the fresh status is admitted and reported.
    raced = unanalyzed_manager()
    raced.workers["gate"].tracking_lifecycle.bookmark_scene_view.return_value = False
    made = {"camera_id": "gate", "status": "deferred", "remaining": 1,
            "episodes": [{"camera_id": "gate", "admission": "deferred", "status": "deferred", "startable": False}]}
    raced.events.incident_analysis_status.side_effect = [raced.events.incident_analysis_status.return_value, made]
    assert IncidentQueryService.analysis(raced, "incident", request=True, start=True)["status"] == "queued"
    raced.events.request_incident_analysis.assert_called_once_with("incident", camera_ids={"gate"})
    # A waiting on-demand view can be started the usual way.
    waiting = manager_for_analysis()
    assert IncidentQueryService.analysis(waiting, "incident")["episodes"][0]["can_start"] is True


def test_a_start_that_finds_the_job_already_made_admits_it_and_a_removed_incident_is_not_found():
    # Another request made the job between this one's first read and its listing of views.
    manager = unanalyzed_manager()
    manager.events.incident_unanalyzed_views.return_value = []
    made = {"camera_id": "gate", "status": "deferred", "remaining": 1,
            "episodes": [{"camera_id": "gate", "admission": "deferred", "status": "deferred", "startable": False}]}
    manager.events.incident_analysis_status.side_effect = [manager.events.incident_analysis_status.return_value, made]
    assert IncidentQueryService.analysis(manager, "incident", request=True, start=True)["status"] == "queued"
    manager.workers["gate"].tracking_lifecycle.bookmark_scene_view.assert_not_called()
    manager.events.request_incident_analysis.assert_called_once_with("incident", camera_ids={"gate"})
    # Removed while the request was being served.
    gone = unanalyzed_manager()
    gone.events.incident_unanalyzed_views.side_effect = KeyError("incident")
    with pytest.raises(HTTPException) as missing:
        IncidentQueryService.analysis(gone, "incident", request=True, start=True)
    assert missing.value.status_code == 404
