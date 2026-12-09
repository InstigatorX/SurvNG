import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from survng.app.events import EventStore


def add_scene(store, camera="gate"):
    event = store.add_event(camera, "motion", objects_json='[{"label":"person","confidence":0.9}]')
    scene = store.scene_incident(event_id=event["id"])
    return scene["incident_id"], scene["revision"], event["id"]


def ready(key, revision, **content):
    return {"incident_id": key, "revision": revision, "status": "ready", **content}


def test_existing_database_adds_artifacts_and_reopens_both(tmp_path):
    store = EventStore(tmp_path)
    key, version, _ = add_scene(store)
    with store._connect() as db:
        db.execute("drop trigger scene_ai_artifact_merged")
        db.execute("drop trigger scene_ai_artifact_orphaned")
        db.execute("drop table scene_ai_artifacts")

    store = EventStore(tmp_path)
    assert store.incident_ai_artifact(key, version, "title") is None
    title = ready(key, version, title="Person walks through the gate", current=True)
    review = ready(key, version, summary="The person closes the gate.", key_events=["Gate closes"],
                   cross_camera="", title=title["title"])
    for kind, result in [("title", title), ("review", review)]:
        assert store.save_incident_ai_artifact(key, version, kind, result) == result

    reopened = EventStore(tmp_path)
    assert reopened.incident_ai_artifact(key, version, "title") == title
    assert reopened.incident_ai_artifact(key, version, "review") == review
    assert reopened.scene_incident_version(key)["revision"] == version


def test_first_success_wins_and_old_results_cannot_overwrite_new_revision(tmp_path):
    store = EventStore(tmp_path)
    key, version, _ = add_scene(store)
    second_store = EventStore(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(db.save_incident_ai_artifact, key, version, "title", ready(key, version, title=t))
                   for db, t in [(store, "First request"), (second_store, "Second request")]]
        assert futures[0].result() == futures[1].result()
    with store._connect() as db:
        store._scene_changed(db, key)
    assert store.incident_ai_artifact(key, version, "title") is None
    assert store.incident_ai_artifact(key, version + 1, "title") is None
    new_title = ready(key, version + 1, title="Person returns to the gate", current=True)
    assert store.save_incident_ai_artifact(key, version + 1, "title", new_title) == new_title
    assert store.save_incident_ai_artifact(key, version, "title", ready(key, version, title="Late provider reply")) is None
    assert store.save_incident_ai_artifact(key, version + 1, "title", {"status": "failed"}) is None
    assert store.incident_ai_artifact(key, version + 1, "title") == new_title


def test_artifacts_follow_incident_lifetime_and_late_alias_writes_are_rejected(tmp_path):
    store = EventStore(tmp_path)
    old, version, _ = add_scene(store)
    surviving, survivor_version, event_id = add_scene(store, "porch")
    old_result = ready(old, version, title="Old scene")
    assert store.save_incident_ai_artifact(old, version, "title", old_result)
    with store._connect() as db:
        db.execute("insert into scene_aliases(alias,incident_id) values(?,?)", (old, surviving))
        db.execute("update scene_incidents set state='merged' where id=?", (old,))
        assert db.execute("select count(*) from scene_ai_artifacts").fetchone()[0] == 0
    assert store.save_incident_ai_artifact(old, version, "title", old_result) is None
    title = ready(surviving, survivor_version, title="Current scene", current=True)
    assert store.save_incident_ai_artifact(surviving, survivor_version, "title", title) == title
    assert store.incident_ai_artifact(old, survivor_version, "title") == title
    with store._connect() as db:
        db.execute("delete from events where id=?", (event_id,))
        assert db.execute("select count(*) from scene_ai_artifacts").fetchone()[0] == 0
    assert store.save_incident_ai_artifact(surviving, survivor_version, "title", title) is None


def test_legacy_review_reads_with_or_without_separate_title(tmp_path):
    store = EventStore(tmp_path)
    key, version, _ = add_scene(store)
    content = {"summary": "Person opens gate", "key_events": [], "cross_camera": "", "limitations": "Old disclaimer"}
    with store._connect() as db:
        db.execute("insert into scene_ai_artifacts values (?, 'review', ?, ?)", (key, version, json.dumps(content)))
    review = store.incident_ai_artifact(key, version, "review")
    assert "title" not in review and "limitations" not in review
    assert review["summary"] == content["summary"]
    store.save_incident_ai_artifact(key, version, "title", ready(key, version, title="Person opens gate"))
    assert store.incident_ai_artifact(key, version, "review") == {**review, "title": "Person opens gate"}


def test_review_and_title_rollback_together(tmp_path):
    store = EventStore(tmp_path)
    key, version, _ = add_scene(store)
    with store._connect() as db:
        db.execute("""create trigger reject_title before insert on scene_ai_artifacts when new.kind='title'
                      begin select raise(abort, 'cannot write title'); end""")
    with pytest.raises(sqlite3.IntegrityError, match="cannot write title"):
        store.save_incident_ai_artifact(key, version, "review", ready(key, version, title="Visitor at gate",
                                       summary="Someone approaches.", key_events=[], cross_camera=""))
    assert store.incident_ai_artifact(key, version, "review") is None
    assert store.incident_ai_artifact(key, version, "title") is None


def test_title_projection_and_previous_review_survive_a_correction(tmp_path):
    store = EventStore(tmp_path)
    key, revision, _ = add_scene(store)
    # Warm the notification cache before the AI title is generated.
    assert not store.list_scene_incident_notifications()[0].get("ai_title")
    review = ready(key, revision, title="Visitor opens the gate", summary="A visitor opens the gate.",
                   key_events=[], cross_camera="")
    store.save_incident_ai_artifact(key, revision, "review", review)
    assert store.list_scene_incident_notifications()[0]["ai_title"] == review["title"]
    scene = store.scene_incident(key)
    corrected = store.correct_scene_incident(key, revision, {
        "operation": "label", "object_id": scene["scene_objects"][0]["id"], "label": "person",
    })
    for payload in (scene, corrected, store.list_scene_incident_notifications()[0], store.list_scene_incident_cards()[0]):
        assert payload["ai_title"] == review["title"]
        assert payload["ai_title_revision"] == revision
    current = corrected["revision"]
    assert current > revision
    assert store.incident_ai_artifact(key, current, "review", True) == review
    assert store.incident_ai_artifact(key, current, "review") is None
