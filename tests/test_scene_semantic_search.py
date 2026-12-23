"""Retained observations stay searchable independently of an event cover."""
import json
from datetime import datetime, timezone
from itertools import count
from unittest.mock import Mock, patch

import cv2
import numpy as np
import pytest

from survng.app.config import ImageStorageConfig, SemanticSearchConfig
from survng.app.evidence_gallery import gallery_image
from survng.app.evidence_projection import EvidenceProjection
from survng.app.events import EventStore
from survng.app.image_storage import DurableImageWriter
from survng.app.motion_pipeline.scene_evidence import scene_observation
from survng.app.semantic_search import SemanticIndex, SemanticModelIdentity, SemanticSearchService
from survng.app.state_events import StateEventBroker


class Encoder:
    identity = SemanticModelIdentity("test", "scene-model", "scene-preprocessing", 2)

    def encode_images(self, images):
        return np.array([[1., 0.] for _ in images], dtype=np.float32)


def make_service(tmp_path):
    store = EventStore(tmp_path)
    assert cv2.imwrite(str(tmp_path / "old.png"), np.full((20, 20, 3), 127, dtype=np.uint8))
    assert cv2.imwrite(str(tmp_path / "new.png"), np.full((20, 20, 3), 255, dtype=np.uint8))
    event = store.add_event("gate", "motion", snapshot_path="old.png", objects_json=json.dumps([{
        "label": "person", "confidence": .75, "incident_eligible": False,
        "box": {"x1": 1, "y1": 1, "x2": 19, "y2": 19},
    }]))
    index = SemanticIndex(store.db_path)
    service = SemanticSearchService(SemanticSearchConfig(enabled=True, backfill_pause_seconds=.01), index, tmp_path, {})
    service._event_store = store
    service._storage_dir = tmp_path
    service.encoder = Encoder()
    return store, event, service


def _off_cover_car(tmp_path):
    store = EventStore(tmp_path)
    epoch = 1798052449.3331983
    observation = scene_observation({
        "label": "car", "confidence": .92, "snapshot_visible": False,
        "box": {"x1": 22, "y1": 13, "x2": 270, "y2": 108},
        "detection_frame_width": 320, "detection_frame_height": 180,
    }, captured_at_epoch=epoch, frame_source="recorded_main", frame_timestamp_exact=True,
        recording_path="recordings/gate.mp4", offset_seconds=.5)
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
                            objects_json=json.dumps([{"status": "scene_observations", "observations": [observation]}]))
    image = gallery_image(np.full((180, 320, 3), 127, np.uint8), {
        "camera_id": "gate", "captured_epoch": epoch, "frame_timestamp_exact": True,
        "frame_source": "recorded_main", "recording_path": "recordings/gate.mp4", "role": "gallery",
        "width": 320, "height": 180, "objects": [observation],
    })
    writer = DurableImageWriter(ImageStorageConfig())
    service = SemanticSearchService(SemanticSearchConfig(enabled=True, backfill_pause_seconds=.01),
                                    SemanticIndex(store.db_path), tmp_path, {})
    service._event_store = store
    service._storage_dir = tmp_path
    service.encoder = RecordingEncoder()
    sequence = count()

    def write(data, _at):
        return str(writer.write(tmp_path / "snapshots", f"gallery-{next(sequence)}", data))

    return store, event, service, image, write


@pytest.mark.parametrize("reserved", [False, True])
def test_exact_gallery_detection_supplies_classifier_without_changing_incident_evidence(tmp_path, reserved):
    store, event, service, image, write = _off_cover_car(tmp_path)
    eid = event["id"]
    before = store.scene_incident(event_id=eid)
    [obj] = before["scene_objects"]
    [observation] = obj["observations"]
    oid = observation["id"]
    original = store.scene_observation(oid)
    assert not original["snapshot_path"] and not observation["snapshot_visible"]
    for update in store.pending_evidence_updates():
        assert store.acknowledge_evidence_update(update["id"])
    pending = len(store.scene_pending_notifications())
    reservation = store.reserve_scene_evidence_slots(eid, 1) if reserved else None
    assert store.finish_scene_evidence_reservation(eid, reservation, [image], write) == 1
    after = store.scene_incident(event_id=eid)
    assert after["scene_objects"] == before["scene_objects"]
    assert after.get("snapshot_url") == before.get("snapshot_url")
    assert store.scene_observation(oid) == original
    assert len(store.scene_pending_notifications()) == pending
    [wake] = store.pending_evidence_updates()
    assert wake["payload"]["notify"] is False
    current = store.get(eid)
    assert service.semantic_searchable(current)
    assert not service.projection_current(current)
    assert service.index_event(current) == 1
    assert service.projection_current(current)
    assert service.index_event(current) == 0
    assert service.encoder.batches == [1]
    [crop] = store.object_crops_for_tagging(obj["id"], ["car"], service.encoder.identity.vector_key)
    assert crop["observation_id"] == oid
    assert json.loads(crop["bbox_json"]) == [22, 13, 270, 108]
    assert crop["is_main"]
    assert store.object_crop_image_source(oid)["image_path"] == crop["image_path"]
    # Extra frames can supply a crop, never another search hit. A private
    # photo has no public observation snapshot and can crowd out other visits.
    assert service.index.search([1., 0.], service.encoder.identity) == []
    assert service.index.search([1., 0.], service.encoder.identity, classifier_crops=True) == []
    assert store.acknowledge_evidence_update(wake["id"])
    with store._lock, store._connect() as conn:
        store._clear_snapshot_references(conn, [crop["image_path"]])
    [retire] = store.pending_evidence_updates()
    assert retire["payload"]["notify"] is False
    assert service.index.search([1., 0.], service.encoder.identity, classifier_crops=True) == []
    assert store.object_crops_for_tagging(obj["id"], ["car"], service.encoder.identity.vector_key) == []
    assert store.object_class_visits("delivery_vehicle", [oid]) == []
    assert store.object_crop_image_source(oid) is None
    assert store.object_classifier_crops(service.encoder.identity.vector_key, ["car"]) == []
    assert store.recent_object_crop_vectors(service.encoder.identity.vector_key, ["car"], 30) == []
    current = store.get(eid)
    assert not service.projection_current(current)
    service.index_event(current)
    assert service.projection_current(current)
    assert store.object_crops_for_tagging(obj["id"], ["car"], service.encoder.identity.vector_key) == []


def test_same_detection_retained_twice_has_one_stable_crop_with_scoring_off(tmp_path):
    store, event, service, image, write = _off_cover_car(tmp_path)
    eid = event["id"]
    reservation = store.reserve_scene_evidence_slots(eid, 2)
    assert store.finish_scene_evidence_reservation(eid + 1, reservation, [image], write) == 0
    assert store.finish_scene_evidence_reservation(eid, reservation, [image, image], write) == 2
    assert len(store.classifier_gallery_observations(eid)) == 1
    current = store.get(eid)
    service.config.object_classifiers = False
    assert service.index_event(current) == 1
    assert service.projection_current(current)
    service.config.object_classifiers = True
    assert service.index_event(current) == 0
    assert service.projection_current(current)
    [primary] = store.classifier_gallery_observations(eid)
    with store._lock, store._connect() as conn:
        store._clear_snapshot_references(conn, [primary["snapshot_path"]])
    [remaining] = store.classifier_gallery_observations(eid)
    assert primary["snapshot_path"] != remaining["snapshot_path"]
    assert service.index_event(store.get(eid)) == 1
    assert service.projection_current(store.get(eid))


@pytest.mark.parametrize("direct_first", [False, True])
def test_ineligible_direct_path_does_not_displace_an_exact_gallery_image(tmp_path, direct_first):
    store, event, service, image, write = _off_cover_car(tmp_path)
    eid = event["id"]

    def attach_direct_photo():
        direct = write(image.image, None)
        store.record_scene_observations(eid, [
            {**image.metadata["objects"][0], "snapshot_visible": True, "snapshot_path": direct}])

    if direct_first:
        attach_direct_photo()
    assert store.retain_scene_evidence_images(eid, [image], write) == 1
    assert service.index_event(store.get(eid)) == 1
    [mapped] = store.classifier_gallery_observations(eid)
    if not direct_first:
        attach_direct_photo()
    assert store.scene_observation(mapped["id"])["snapshot_path"]
    service.index_event(store.get(eid))
    assert service.projection_current(store.get(eid))
    assert store.object_crop_image_source(mapped["id"])["image_path"] == mapped["snapshot_path"]


@pytest.mark.parametrize("setting", ["enabled", "index_object_crops"])
def test_gallery_changes_while_indexing_is_off_resume_once_after_restart(tmp_path, setting):
    store, event, service, image, write = _off_cover_car(tmp_path)
    eid = event["id"]
    notify = Mock()
    for update in store.pending_evidence_updates():
        store.acknowledge_evidence_update(update["id"])
    assert store.retain_scene_evidence_images(eid, [image], write) == 1
    [mapped] = store.classifier_gallery_observations(eid)
    for adding in (True, False):
        if not adding:
            with store._lock, store._connect() as conn:
                store._clear_snapshot_references(conn, [mapped["snapshot_path"]])
        setattr(service.config, setting, False)
        paused = EvidenceProjection(store, lambda: service, StateEventBroker(), notify)
        paused.run_once()
        [deferred] = store.pending_evidence_updates()
        assert deferred["publication_done"]
        with patch.object(store, "get", wraps=store.get) as get:
            assert paused.run_once() == 0
            get.assert_not_called()
        setattr(service.config, setting, True)
        active = EvidenceProjection(store, lambda: service, StateEventBroker(), notify)
        if adding:
            with patch.object(service, "queue_event", side_effect=service.index_event) as queue:
                active.run_once()
                queue.assert_called_once()
        assert active.run_once() == 1
        assert not store.pending_evidence_updates()
        assert service.projection_current(store.get(eid))
        assert bool(store.object_crop_image_source(mapped["id"])) == adding
    notify.assert_not_called()


@pytest.mark.parametrize("age, live", [(60, True), (3600, False)])
def test_gallery_class_follows_the_ordinary_live_notification_window(tmp_path, age, live):
    store, event, service, image, write = _off_cover_car(tmp_path)
    for notice in store.scene_pending_notifications():
        store.acknowledge_scene_notification(notice["incident_id"], notice["revision"])
    assert store.retain_scene_evidence_images(event["id"], [image], write) == 1
    assert service.index_event(store.get(event["id"])) == 1
    assert not store.scene_pending_notifications()
    generation = service.encoder.identity.vector_key
    [crop] = store.object_classifier_crops(generation, ["car"])
    [(classifier, _)] = store.object_classifier_rows()
    [change] = store.write_object_crop_results([{
        "observation_id": crop["observation_id"], "classifier_id": classifier["id"], "class_key": "ups",
        "embedding_created_at": crop["created_at"], "model_fingerprint": generation[0],
        "preprocessing_fingerprint": generation[1], "classifier_revision": classifier["revision"],
    }], now_epoch=image.captured_epoch + age)
    assert change["live"] is live
    assert bool(store.scene_pending_notifications()) is live
    assert store.scene_incident(event_id=event["id"])["object_classes"] == ["delivery_vehicle:ups"]
    with store._lock, store._connect() as conn:
        store._clear_snapshot_references(conn, [crop["image_path"]])
    # A silent sweep must not clear a class before semantic removal can
    # wake the normal live path and publish the change.
    assert store.orphaned_object_crop_page(None, limit=10)[0] == []
    service.index_event(store.get(event["id"]))
    removed = store.orphaned_object_crop_results()
    assert removed == [(crop["observation_id"], classifier["id"])]
    [cleared] = store.write_object_crop_results([], removed=removed, now_epoch=image.captured_epoch + age + 1)
    assert cleared["live"] is live
    assert not cleared["after"]


def test_gallery_jpeg_must_have_the_original_frame_dimensions(tmp_path):
    store, event, service, image, write = _off_cover_car(tmp_path)
    wrong = gallery_image(np.full((90, 160, 3), 127, np.uint8), image.metadata)
    assert store.retain_scene_evidence_images(event["id"], [wrong], write) == 1
    current = store.get(event["id"])
    assert service.index_event(current) == 0
    assert service.projection_current(current)
    assert not service.encoder.batches


@pytest.mark.parametrize("change", ["camera", "time", "source", "recording", "key", "dimensions", "box", "hidden", "duplicate"])
def test_untrusted_gallery_picture_cannot_supply_a_crop(tmp_path, change):
    store, event, service, image, write = _off_cover_car(tmp_path)
    eid = event["id"]
    [obj] = store.scene_incident(event_id=eid)["scene_objects"]
    # Caller-supplied trust metadata is never authoritative.
    image.metadata["_classifier_observations"] = [obj["observations"][0]["id"]]
    item = image.metadata["objects"][0]
    if change == "camera":
        image.metadata["camera_id"] = "side"
    elif change == "time":
        image.metadata["frame_timestamp_exact"] = False
    elif change == "source":
        image.metadata["frame_source"] = "live_fast_path"
    elif change == "recording":
        image.metadata["recording_path"] = "recordings/another.mp4"
    elif change == "key":
        item["observation_key"] = "different"
    elif change == "dimensions":
        image.metadata["width"] = 640
    elif change == "box":
        item["box"]["x1"] += 1
    elif change == "hidden":
        item["confidence_eligible"] = False
    else:
        image.metadata["objects"].append(item.copy())
    assert store.retain_scene_evidence_images(eid, [image], write) == 1
    assert not service.semantic_searchable(store.get(eid))
    assert service.index_event(store.get(eid)) == 0
    assert not service.encoder.batches


def test_gallery_expiration_during_inference_cannot_publish_a_vector(tmp_path):
    store, event, service, image, write = _off_cover_car(tmp_path)
    eid = event["id"]
    assert store.retain_scene_evidence_images(eid, [image], write) == 1
    [ready] = store.scene_incident(event_id=eid)["evidence_images"]
    path = store.scene_evidence_image(ready["id"])["snapshot_path"]

    def expire(images):
        assert images[0].shape[:2] == (95, 248)
        with store._lock, store._connect() as conn:
            store._clear_snapshot_references(conn, [path])
        return np.array([[1., 0.]], dtype=np.float32)

    with patch.object(service.encoder, "encode_images", side_effect=expire) as encode:
        assert service.index_event(store.get(eid)) == 0
        encode.assert_called_once()
    assert not service.index.has_event_evidence(eid)


def replace_cover_with_empty_frame(store, event_id):
    """The row an empty refinement wrote before it kept the picture of a detection."""
    store.refine_event_evidence(event_id, snapshot_path="new.png", recording_path="", objects_json="[]")
    assert cv2.imwrite(str(store.storage_dir / "new.png"), np.full((20, 20, 3), 255, dtype=np.uint8))
    with store._connect() as connection:
        connection.execute("update events set snapshot_path='new.png',objects_json='[]' where id=?", (event_id,))
    return store.get(event_id)


class RecordingEncoder(Encoder):
    def __init__(self):
        self.batches = []

    def encode_images(self, images):
        self.batches.append(len(images))
        return super().encode_images(images)


def _multi_object_service(tmp_path, implementation):
    store = EventStore(tmp_path)
    assert cv2.imwrite(str(tmp_path / "frame.png"), np.full((80, 80, 3), 140, dtype=np.uint8))
    objects = []
    for index in range(5):
        origin = 1 + index * 16
        objects.append({
            "label": "person",
            "confidence": .75,
            "incident_eligible": False,
            "box": {"x1": origin, "y1": 1, "x2": origin + 12, "y2": 14},
        })
    event = store.add_event("gate", "motion", snapshot_path="frame.png", objects_json=json.dumps(objects))
    index = SemanticIndex(store.db_path)
    service = SemanticSearchService(
        SemanticSearchConfig(enabled=True, implementation=implementation, backfill_pause_seconds=.01),
        index,
        tmp_path,
        {},
    )
    service._event_store = store
    service._storage_dir = tmp_path
    encoder = RecordingEncoder()
    service.encoder = encoder
    return store, event, service, encoder


def test_ollama_indexes_scene_crops_together(tmp_path):
    store, event, service, encoder = _multi_object_service(tmp_path, "ollama")
    assert len(store.scene_search_observations(event_id=event["id"])) == 5
    assert service.index_event(event) == 11
    assert encoder.batches == [6, 5]


def test_missing_historical_cover_does_not_block_retained_main_crops(tmp_path):
    from survng.app.semantic_search import SemanticMediaUnavailable

    store, event, service, encoder = _multi_object_service(tmp_path, "ollama")
    with store._connect() as conn:
        conn.execute("update events set snapshot_path='absent.png' where id=?", (event["id"],))
        conn.execute("update scene_observations set payload_json="
                     "json_set(payload_json, '$.frame_source', 'recorded_main')")
    queued = service._revision_event(store.get(event["id"]))
    queued["_semantic_revision"].historical = True
    with pytest.raises(SemanticMediaUnavailable, match="event media"):
        service.index_event(queued)
    assert encoder.batches == [5]
    assert not service.projection_current(queued)
    assert len(service.index.indexed_observation_keys(event["id"], encoder.identity)) == 5
    (tmp_path / "absent.png").write_bytes((tmp_path / "frame.png").read_bytes())
    service.index_event(queued)
    assert encoder.batches == [5, 6]
    assert service.projection_current(queued)


def test_missing_scene_image_keeps_healthy_crops_and_recovers_only_the_missing_one(tmp_path):
    from survng.app.semantic_search import SemanticMediaUnavailable

    store, event, service, encoder = _multi_object_service(tmp_path, "ollama")
    observations = store.scene_search_observations(event_id=event["id"])
    missing = observations[2]["id"]
    with store._connect() as conn:
        conn.execute("update scene_observations set snapshot_path='absent.png' where id=?", (missing,))
    queued = service._revision_event(event)
    queued["_semantic_revision"].historical = True
    with pytest.raises(SemanticMediaUnavailable, match=missing) as failure:
        service.index_event(queued)
    assert encoder.batches == [6, 4]
    assert not service.projection_current(queued)
    assert service.index.indexed_observation_keys(event["id"], encoder.identity) == {
        (row["id"], "frame.png") for row in observations if row["id"] != missing
    }
    with patch("survng.app.semantic_search.time.time", return_value=1000) as clock:
        for _ in range(3):
            service.index.record_media_failure(encoder.identity, event["id"], failure.value, event=queued)
        (tmp_path / "absent.png").write_bytes((tmp_path / "frame.png").read_bytes())
        clock.return_value += 900
        service._retry_quarantined_media(store)
    assert encoder.batches == [6, 4, 1]
    assert service.projection_current(queued)
    assert not service.index.has_media_failures(encoder.identity)


def test_missing_image_cannot_inherit_a_skip_from_older_scene_media(tmp_path):
    from survng.app.semantic_search import SemanticMediaUnavailable

    store, event, service, encoder = _multi_object_service(tmp_path, "ollama")
    first, second, *_ = store.scene_search_observations(event_id=event["id"])
    with store._connect() as conn:
        conn.execute("update scene_observations set snapshot_path='lost.png' where id=?", (first["id"],))
    service.index.record_skipped_observations(
        store.get(event["id"]), encoder.identity, {(first["id"], "lost.png")},
    )
    with store._connect() as conn:
        conn.execute("update events set scene_media_revision=scene_media_revision+1 where id=?", (event["id"],))
        conn.execute("update scene_observations set payload_json=json_set(payload_json, '$.box.x1', 95, "
                     "'$.box.x2', 100) where id=?", (second["id"],))
    current = store.get(event["id"])
    with pytest.raises(SemanticMediaUnavailable):
        service._index_scene_observations(current, historical=True)
    assert service.index.skipped_observation_keys(event["id"], encoder.identity, current["scene_media_revision"]) == {
        (second["id"], "frame.png")
    }
    assert service._scene_projection_missing(event["id"], encoder.identity, current)


def test_live_scene_miss_enters_the_same_durable_retry_schedule(tmp_path):
    store, event, service, encoder = _multi_object_service(tmp_path, "ollama")
    observation = store.scene_search_observations(event_id=event["id"])[0]
    with store._connect() as conn:
        conn.execute("update scene_observations set snapshot_path='absent.png' where id=?", (observation["id"],))
    with patch("survng.app.semantic_search.time.time", return_value=1000):
        for _ in range(3):
            assert service.queue_event(event)
            service._queue.put_nowait((1, next(service._queue_sequence), None))
            service._run()
        assert service.index.media_retry_at(encoder.identity, store.get(event["id"])) == 1900
        assert not service.queue_event(event)
    assert encoder.batches == [6, 4]


def test_siglip2_indexes_scene_crops_together(tmp_path):
    _store, event, service, encoder = _multi_object_service(tmp_path, "siglip2")
    assert service.index_event(event) == 11
    assert encoder.batches == [6, 5]


def test_openvino_indexes_scene_crops_one_at_a_time(tmp_path):
    _store, event, service, encoder = _multi_object_service(tmp_path, "mobileclip2_openvino")
    assert service.index_event(event) == 11
    assert encoder.batches == [6, 1, 1, 1, 1, 1]


def test_retained_object_search_survives_cover_replacement_and_empty_current_detection(tmp_path):
    store, event, service = make_service(tmp_path)
    assert service.index_event(event) == 3
    observation = store.scene_search_observations(event_id=event["id"])[0]
    changed = replace_cover_with_empty_frame(store, event["id"])
    assert service.semantic_searchable(changed)
    assert service.index_event(changed) == 0
    hits = service.index.search([1., 0.], service.encoder.identity)
    assert len(hits) == 1
    assert hits[0].observation_id == observation["id"]
    assert hits[0].image_path == "old.png"
    assert (tmp_path / "old.png").exists()


def test_retained_object_search_survives_a_refinement_that_replaces_the_cover(tmp_path):
    store, event, service = make_service(tmp_path)
    assert service.index_event(event) == 3
    observation = store.scene_search_observations(event_id=event["id"])[0]
    changed = store.refine_event_evidence(event["id"], snapshot_path="new.png", recording_path="", objects_json=json.dumps([{
        "label": "car", "confidence": .8, "incident_eligible": False, "box": {"x1": 2, "y1": 2, "x2": 18, "y2": 18},
    }]))
    assert "cover_kept" not in changed
    assert changed["snapshot_path"] == "new.png"
    service.index_event(changed)
    hits = service.index.search([1., 0.], service.encoder.identity)
    assert any(hit.observation_id == observation["id"] and hit.image_path == "old.png" for hit in hits)
    assert (tmp_path / "old.png").exists()


def test_kept_cover_after_an_empty_refinement_stays_indexed_once(tmp_path):
    store, event, service = make_service(tmp_path)
    assert service.index_event(event) == 3
    before = {(hit.image_path, hit.observation_id) for hit in service.index.search([1., 0.], service.encoder.identity)}
    changed = store.refine_event_evidence(event["id"], snapshot_path="new.png", recording_path="", objects_json="[]")
    assert changed["cover_kept"]
    assert service.index_event(changed) == 0
    after = {(hit.image_path, hit.observation_id) for hit in service.index.search([1., 0.], service.encoder.identity)}
    assert after == before
    assert all(path == "old.png" for path, _ in after)


def test_new_index_backfills_old_observation_even_when_current_cover_has_no_objects(tmp_path):
    store, event, service = make_service(tmp_path)
    changed = replace_cover_with_empty_frame(store, event["id"])
    service._backfill(store)
    _, _, queued = service._queue.get_nowait()
    assert queued["id"] == event["id"]
    assert service.index_event(queued) == 1
    assert service.projection_current(changed)


def test_current_projection_checks_observation_ids_without_loading_payloads(tmp_path):
    store, event, service = make_service(tmp_path)
    service.index_event(event)
    calls = {"payloads": 0, "search": 0}
    original_payloads = store.scene_observation_payloads
    original_search = store.scene_search_observations

    def payloads(ids):
        calls["payloads"] += 1
        return original_payloads(ids)

    def search(*args, **kwargs):
        calls["search"] += 1
        return original_search(*args, **kwargs)

    store.scene_observation_payloads = payloads
    store.scene_search_observations = search
    assert service.projection_current(event)
    assert calls["payloads"] == 0
    assert calls["search"] == 0


def test_unindexed_observation_without_a_box_does_not_keep_projection_pending(tmp_path):
    store, event, service = make_service(tmp_path)
    service.index_event(event)
    observation = store.scene_search_observations(event_id=event["id"])[0]
    payload = json.loads(observation["payload_json"])
    payload.pop("box", None)
    with store._connect() as connection:
        connection.execute(
            "insert into scene_observations("
            "id,object_id,episode_id,event_id,camera_id,captured_epoch,track_key,object_index,"
            "snapshot_path,recording_path,payload_json) "
            "select 'extra', object_id, episode_id, event_id, camera_id, captured_epoch, track_key, "
            "object_index, snapshot_path, recording_path, ? from scene_observations where id=?",
            (json.dumps(payload), observation["id"]),
        )
    calls = {"payloads": []}
    original_payloads = store.scene_observation_payloads

    def payloads(ids):
        calls["payloads"].append(list(ids))
        return original_payloads(ids)

    store.scene_observation_payloads = payloads
    assert service.projection_current(event)
    assert calls["payloads"] == [["extra"]]


def test_missing_observation_image_does_not_claim_searchable_vector(tmp_path):
    store, event, service = make_service(tmp_path)
    (tmp_path / "old.png").unlink()
    assert service.index_event(event) == 0
    assert service.index.search([1., 0.], service.encoder.identity) == []
    assert not service.projection_current(event)


@pytest.mark.parametrize("cached", [True, False])
def test_scene_label_correction_changes_search_filter_without_reencoding(tmp_path, cached):
    store, event, service = make_service(tmp_path)
    service.index_event(event)
    observation = store.scene_search_observations(event_id=event["id"])[0]
    with store._connect() as connection:
        connection.execute("update scene_objects set label_override='dog' where id=?", (observation["object_id"],))

    def search(labels):
        if cached:
            return service.index.search([1., 0.], service.encoder.identity, object_labels=labels)
        with patch.object(service.index, "_vector_cache_locked", return_value=None):
            return service.index.search([1., 0.], service.encoder.identity, object_labels=labels)

    hits = search(["dog"])
    assert len(hits) == 1
    assert hits[0].object_label == "dog"
    assert hits[0].observation_id == observation["id"]
    # The stored label no longer matches once corrected, without the cache too.
    assert search(["person"]) == []


def test_search_without_the_cache_reads_vectors_without_per_row_lookups(tmp_path):
    store, event, service = make_service(tmp_path)
    service.index_event(event)
    observation = store.scene_search_observations(event_id=event["id"])[0]
    with store._connect() as connection:
        connection.execute("update scene_objects set label_override='dog' where id=?", (observation["object_id"],))
    executed = []
    connect = service.index._connect

    def traced():
        connection = connect()
        connection.set_trace_callback(executed.append)
        return connection

    with patch.object(service.index, "_vector_cache_locked", return_value=None), \
            patch.object(service.index, "_connect", traced):
        hits = service.index.search([1., 0.], service.encoder.identity, object_labels=["dog"])
    assert [hit.observation_id for hit in hits] == [observation["id"]]
    scans = [
        sql for sql in executed
        if sql.startswith("select id, embedding_size, embedding_blob from semantic_embeddings where model_fingerprint")
    ]
    assert len(scans) == 1
    # Label corrections and current-evidence checks are left to the ranked candidates.
    assert "exists(" not in scans[0]
    assert "semantic_embeddings.observation_id" not in scans[0]
