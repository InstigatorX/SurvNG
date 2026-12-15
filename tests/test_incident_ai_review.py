import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from survng.app.ai_provider_transport import AiProviderTransportError
from survng.app.audit_ai import AuditAiError
from survng.app.config import AuditAiConfig
from survng.app.events import EventStore
from survng.app.incident_ai_review import IncidentAIReviews
from survng.app.incident_queries import IncidentQueryDependencies, IncidentQueryService, create_incident_query_router
from survng.app.security import required_api_scope


RESULT = {"title": "Person walks up the driveway toward the steps", "summary": "A person approaches the steps.", "key_events": ["Person enters the driveway."],
          "cross_camera": "A possible match appears at the gate."}
SCENE = {"incident_id": "example", "revision": 3, "scene_objects": [
    {"label": "private corrected name", "observations": [{"label": "person"}]}]}
CANDIDATE = {"camera": "Gate", "second": 2, "relation": "cross_camera_candidate", "match_strength": "appearance_similarity"}


class Provider:
    def __init__(self):
        self.calls = []

    def complete_json(self, system, prompt, schema, name, *, images):
        self.calls.append((json.loads(prompt), images))
        return json.dumps(RESULT)


def test_scene_and_candidate_images_and_metadata_are_distinguishable_and_cached():
    provider = Provider()
    service = IncidentAIReviews(provider_factory=lambda _: provider)
    def images():
        return [({"camera": "Driveway", "second": 0}, b"incident"), (CANDIDATE, b"candidate")]
    images.cross_camera_available = True
    images.cross_camera_context = [CANDIDATE, {**CANDIDATE, "camera": "Porch"}]
    expected = {**RESULT, "incident_id": "example", "revision": 3, "status": "ready"}
    scene = {**SCENE, "identities": [{"name": "Morgan", "status": "confirmed"}],
             "scene_objects": [{**SCENE["scene_objects"][0], "classifications": [
                 {"classifier_name": "Uniform", "label": "Courier", "status": "automatic"}]}]}
    assert service.generate(scene, None, {}, images) == expected
    assert service.generate(SCENE, None, {}, lambda: pytest.fail("read cached images")) == expected
    assert service.status("example", 4)["status"] == "available"
    (facts, jpegs), = provider.calls
    assert facts["incident_people"] == [{"name": "Morgan", "status": "confirmed"}]
    assert facts["objects"][0]["classifications"] == [{"classifier": "Uniform", "label": "Courier", "status": "automatic"}]
    assert jpegs == [b"incident", b"candidate"]
    assert facts["frames"][1] == CANDIDATE
    assert facts["cross_camera_candidates"] == images.cross_camera_context
    assert facts["cross_camera_trace_available"] is True
    assert "private corrected name" not in str(facts)


@pytest.mark.parametrize("start", [{"start_at": "2026-11-01T01:59:58-04:00"}, {"start_epoch": 1793512798}])
def test_review_clock_times_include_incident_sequence_and_earlier_cross_camera_evidence(start):
    provider = Provider()
    service = IncidentAIReviews(provider_factory=lambda _: provider)
    scene = {**SCENE, **start, "scene_objects": [
        {**SCENE["scene_objects"][0], "id": "subject", "visible_intervals": [
            {"start_at": "2026-11-01T05:59:59Z", "end_at": "2026-11-01T06:00:02Z"}]}],
        "activity": [{"kind": "zone_changed", "object_id": "subject", "captured_at": "2026-11-01T06:00:00Z"}]}

    def images():
        return [({"camera": "Gate", "second": 3}, b"gate")]
    images.cross_camera_context = [{**CANDIDATE, "second": -2}]
    service.generate(scene, None, {}, images)
    (facts, _), = provider.calls
    assert {row["second"]: row["timestamp"] for row in facts["clock_times"]} == {
        -2: "2026-11-01T05:59:56Z", 0: "2026-11-01T05:59:58Z", 1: "2026-11-01T05:59:59Z",
        2: "2026-11-01T06:00:00Z", 3: "2026-11-01T06:00:01Z", 4: "2026-11-01T06:00:02Z"}


def test_candidate_only_images_cannot_establish_a_review():
    service = IncidentAIReviews(provider_factory=lambda _: pytest.fail("no primary incident evidence"))
    assert service.generate({**SCENE, "scene_objects": []}, None, {}, lambda: [(CANDIDATE, b"external")])["status"] == "skipped"


def test_image_rejection_retries_once_with_facts():
    class TextProvider(Provider):
        def complete_json(self, *args, images):
            response = super().complete_json(*args, images=images)
            if images:
                raise AuditAiError("unsupported") from AiProviderTransportError("images unsupported", 400, "image_input_unsupported")
            return response
    provider = TextProvider()
    service = IncidentAIReviews(provider_factory=lambda _: provider)
    assert service.generate(SCENE, None, {}, lambda: [({}, b"incident")])["status"] == "ready"
    assert provider.calls[1][0]["frames"] == []
    assert provider.calls[1][1] == []


def test_pending_requests_deduplicate_evidence_and_failed_requests_can_retry():
    now = [0]
    entered, release = threading.Event(), threading.Event()
    class FlakyProvider(Provider):
        def complete_json(self, *args, **kwargs):
            reply = super().complete_json(*args, **kwargs)
            if len(self.calls) == 1:
                entered.set()
                assert release.wait(5)
                return "{}"
            return reply
    provider = FlakyProvider()
    service = IncidentAIReviews(provider_factory=lambda _: provider, clock=lambda: now[0])
    worker = threading.Thread(target=service.generate, args=(SCENE, None, {}, list))
    worker.start()
    try:
        assert entered.wait(5)
        assert service.status("example", 3)["status"] == "pending"
        assert service.generate(SCENE, None, {}, lambda: pytest.fail("duplicate load"))["status"] == "pending"
    finally:
        release.set()
        worker.join(5)
    assert service.generate(SCENE, None, {}, lambda: pytest.fail("retry too soon"))["status"] == "failed"
    now[0] += 61
    assert service.generate(SCENE, None, {}, list)["status"] == "ready"


def test_global_generation_budget():
    service = IncidentAIReviews(provider_factory=lambda _: Provider(), clock=lambda: 100)
    for n in range(10):
        assert service.generate({**SCENE, "incident_id": str(n)}, None, {}, list)["status"] == "ready"
    assert service.generate(SCENE, None, {}, lambda: pytest.fail("over budget"))["status"] == "busy"


def test_routes_gate_generation_read_cache_resolve_revision_and_honor_opt_in(tmp_path, monkeypatch):
    config = AuditAiConfig(enabled=True, api_key="test")
    store = EventStore(tmp_path)
    store.add_event("door", "motion", objects_json=json.dumps([{"label": "person", "confidence": .9,
                    "temporal_observations": 5, "box": {"x1": 10, "y1": 10, "x2": 20, "y2": 40}}]))
    incident_id = store.list_scene_incidents(summary_only=True)[0]["id"]
    lock = threading.RLock()
    manager = SimpleNamespace(events=store, config=SimpleNamespace(audit_ai=config, cameras=[]))
    def generate(self, *args, **kwargs):
        assert not lock._is_owned(), "provider call is outside the manager lease"
        return json.dumps(RESULT)
    monkeypatch.setattr("survng.app.incident_ai_review.AssistantProvider.complete_json", generate)
    service = IncidentQueryService()
    monkeypatch.setattr(service, "cross_camera_trace", lambda *args, **kwargs: {})
    bundle = create_incident_query_router(IncidentQueryDependencies(lambda: manager, lock), service)
    endpoints = {method: route.endpoint for route in bundle.router.routes
                 if route.path == "/api/incidents/{incident_id}/ai-review" for method in route.methods}
    read, post = endpoints["GET"], endpoints["POST"]
    with monkeypatch.context() as scoped:
        scoped.setattr(store, "scene_incident", lambda _: pytest.fail("status GET should only query the revision"))
        assert read(incident_id)["status"] == "available"
        assert read(incident_id)["auto_generate"] is False
        config.incident_reviews_enabled = True
        assert read(incident_id)["auto_generate"] is True
    assert config.incident_titles_enabled is False
    generated = post(incident_id)
    assert generated["status"] == "ready"
    assert generated["title"] == RESULT["title"]
    title_endpoint = next(r.endpoint for r in bundle.router.routes if r.path.endswith("/title/saved"))
    assert title_endpoint(incident_id)["title"] == generated["title"]
    assert read(incident_id)["key_events"] == RESULT["key_events"]
    assert read(incident_id)["revision"] == store.scene_incident(incident_id)["revision"]
    with pytest.raises(HTTPException) as missing:
        post("missing")
    assert missing.value.status_code == 404
    config.enabled = False
    assert post(incident_id) == read(incident_id) == generated

    scene = store.scene_incident(incident_id)
    corrected = store.correct_scene_incident(incident_id, scene["revision"], {
        "operation": "label", "object_id": scene["scene_objects"][0]["id"], "label": "visitor",
    })
    assert corrected["ai_title"] == generated["title"]
    assert read(incident_id)["status"] == "disabled"
    assert read(incident_id)["previous_review"] == generated
    assert title_endpoint(incident_id)["current"] is False
    config.enabled = True
    refresh = read(incident_id)
    assert refresh["status"] == "available" and refresh["auto_generate"]
    assert refresh["previous_review"] == generated
    updated = post(incident_id)
    assert updated["revision"] == corrected["revision"]
    assert read(incident_id) == updated and "previous_review" not in updated
    assert required_api_scope("POST", "/api/incidents/example/ai-review") == "read"
    assert required_api_scope("POST", "/api/incidents/example/ai-review/reset") == "admin"
    # Retiring the last event also retires the stored review. A warm result
    # in the generator cannot resurrect it, including for an explicit POST.
    with store._connect() as db:
        db.execute("delete from events")
    config.enabled = True
    for endpoint in (read, post):
        with pytest.raises(HTTPException) as orphan:
            endpoint(incident_id)
        assert orphan.value.status_code == 404


def test_fresh_router_reads_saved_artifacts_without_provider_or_scene_images(tmp_path, monkeypatch):
    config = AuditAiConfig(enabled=True, api_key="test", incident_titles_enabled=True)
    store = EventStore(tmp_path)
    store.add_event("door", "motion", objects_json=json.dumps([{"label": "person", "confidence": .9,
                    "temporal_observations": 5, "box": {"x1": 10, "y1": 10, "x2": 20, "y2": 40}}]))
    incident_id = store.list_scene_incidents(summary_only=True)[0]["id"]
    manager = SimpleNamespace(events=store, config=SimpleNamespace(audit_ai=config, cameras=[]))
    service = IncidentQueryService()
    monkeypatch.setattr(service, "cross_camera_trace", lambda *args, **kwargs: {})
    calls = []
    def complete(self, prompt, facts, schema, name, *, images):
        calls.append(name)
        return json.dumps({"title": "Person approaches the steps"} if name == "survng_incident_title" else RESULT)
    monkeypatch.setattr("survng.app.incident_ai_review.AssistantProvider.complete_json", complete)
    def routes():
        bundle = create_incident_query_router(IncidentQueryDependencies(lambda: manager, threading.RLock()), service)
        return {(method, route.path): route.endpoint for route in bundle.router.routes for method in route.methods}
    title = "/api/incidents/{incident_id}/title"
    review = "/api/incidents/{incident_id}/ai-review"
    first = routes()
    assert first["GET", title + "/saved"](incident_id)["status"] == "available"
    generated_title = first["GET", title](incident_id)
    generated_review = first["POST", review](incident_id)
    assert generated_title["status"] == generated_review["status"] == "ready"
    assert generated_review["title"] == generated_title["title"]
    assert calls == ["survng_incident_title", "survng_incident_review"]
    # A fresh store connection and fresh generation services simulate restarting SurvNG.
    manager.events = EventStore(tmp_path)
    monkeypatch.setattr(manager.events, "scene_incident", lambda _: pytest.fail("assembled evidence for a saved result"))
    config.enabled = config.incident_titles_enabled = False
    second = routes()
    assert second["GET", title + "/saved"](incident_id) == second["GET", title](incident_id) == generated_title
    assert second["GET", review](incident_id) == second["POST", review](incident_id) == generated_review
    assert len(calls) == 2


@pytest.mark.parametrize(("path", "method"), [("title", "GET"), ("ai-review", "POST")])
def test_evidence_change_during_generation_cannot_publish_old_output(tmp_path, monkeypatch, path, method):
    store = EventStore(tmp_path)
    event = store.add_event("door", "motion", objects_json='[{"label":"person","confidence":0.9}]')
    incident_id = store.scene_incident(event_id=event["id"])["incident_id"]
    config = AuditAiConfig(enabled=True, api_key="test", incident_titles_enabled=True)
    manager = SimpleNamespace(events=store, config=SimpleNamespace(audit_ai=config, cameras=[]))
    service = IncidentQueryService()
    monkeypatch.setattr(service, "cross_camera_trace", lambda *args, **kwargs: {})
    def provider(self, *args, **kwargs):
        with store._connect() as db:
            store._scene_changed(db, incident_id)
        return json.dumps({"title": "Stale title"} if path == "title" else RESULT)
    monkeypatch.setattr("survng.app.incident_ai_review.AssistantProvider.complete_json", provider)
    bundle = create_incident_query_router(IncidentQueryDependencies(lambda: manager, threading.RLock()), service)
    endpoints = {(m, r.path): r.endpoint for r in bundle.router.routes for m in r.methods}
    base = "/api/incidents/{incident_id}/" + path
    with pytest.raises(HTTPException) as conflict:
        endpoints[method, base](incident_id)
    assert conflict.value.status_code == 409
    assert endpoints["GET", base + ("/saved" if path == "title" else "")](incident_id)["status"] == "available"
