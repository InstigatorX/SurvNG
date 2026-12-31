"""Storage and read-time projection of user-trained object classifiers.

Design: docs/engineering/vehicle-classification-design.md. Crop results and tagged samples
are stored per scene observation; an object's class is worked out when it is
read, from its displayable observations, so subject joins, splits and moves
need no bookkeeping here (those paths bump the incident revision already).
"""
from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from itertools import batched, groupby, islice
from operator import itemgetter
from typing import Any, NamedTuple

from ..object_classes.model import (
    DELIVERY_CLASSES,
    DELIVERY_CLASSIFIER,
    OTHER,
    builtin_measured_fingerprints,
    resolve_object_class,
)

# Tags are never evicted (they are the operator's decisions); training uses
# the newest MAX_TRAINING_SAMPLES_PER_CLASS of each class (service.py).
LIVE_SECONDS = 30 * 60.0

# The retention transaction can finish before semantic reconciliation.
# Do not offer an expired crop in that interval, even if indexing is paused.
_RETAINED_CROP_SQL = "not exists(select 1 from scene_expired_snapshots x where x.snapshot_path=e.image_path)"

# Probe idx_semantic_observation, never a generation for every result.
# One predicate for discovery and the final check under the writer lock.
_BACKING_CROP_SQL = (
    "select 1 from semantic_embeddings e where e.observation_id=r.observation_id "
    "and +e.model_fingerprint=r.model_fingerprint and +e.preprocessing_fingerprint=r.preprocessing_fingerprint "
    "and e.source_kind='object_crop'"
)
# A vector is physically orphaned only after the semantic worker's deletion
# wakes live reconciliation. The silent sweep must not race that publication.
_ORPHAN_CROP_SQL = f"not exists({_BACKING_CROP_SQL})"
_CURRENT_HINT_SQL = ("and r.model_fingerprint=? and r.preprocessing_fingerprint=? "
                     f"and exists({_BACKING_CROP_SQL} and {_RETAINED_CROP_SQL}) ")

_SCHEMA = """
create table if not exists object_classifiers (
  id integer primary key, key text unique not null, name text not null,
  enabled integer not null default 1, labels_json text not null, noun text not null,
  other_prompts_json text not null, background text not null,
  min_side integer not null default 64,
  revision integer not null default 0, updated_at text not null
);
create table if not exists object_classifier_classes (
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  key text not null, label text not null, prompts_json text not null,
  measured_fingerprint text not null default '',
  archived integer not null default 0, position integer not null,
  primary key (classifier_id, key)
);
create table if not exists object_classifier_samples (
  id integer primary key,
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  class_key text not null, observation_id text,
  camera_id text not null, captured_epoch real not null,
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  embedding_blob blob not null, crop_jpeg blob, created_at text not null
);
create index if not exists object_classifier_samples_observation on object_classifier_samples(observation_id);
create index if not exists object_classifier_samples_class on object_classifier_samples(classifier_id, class_key, created_at);
create table if not exists object_classifier_models (
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  trained_revision integer not null, weights_blob blob not null,
  classes_json text not null, trained_at text not null,
  primary key (classifier_id, model_fingerprint, preprocessing_fingerprint)
);
create table if not exists object_crop_classes (
  observation_id text not null,
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  class_key text not null, embedding_created_at text not null,
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  classifier_revision integer not null, scored_at text not null,
  hint_class text not null default '', hint_score real not null default 0,
  primary key (observation_id, classifier_id)
);
create index if not exists object_crop_classes_class on object_crop_classes(classifier_id, class_key);
-- The incident rail checks for a name on each observation in the page.
-- Keep the much more numerous abstentions out of that lookup.
create index if not exists object_crop_classes_named on object_crop_classes(observation_id) where class_key!='';
create table if not exists object_classifier_cursor (
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  last_embedding_id integer not null,
  primary key (model_fingerprint, preprocessing_fingerprint)
);
create table if not exists object_classifier_meta (key text primary key, value text not null);
create table if not exists object_classifier_logos (
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  class_key text not null, content_type text not null, image blob not null, updated_at text not null,
  primary key (classifier_id, class_key)
);
create table if not exists object_classifier_ignored (
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  object_id text not null, created_at text not null,
  primary key (classifier_id, object_id)
);
-- A scene join reconciles only these objects, across all classifiers.
create index if not exists object_classifier_ignored_object on object_classifier_ignored(object_id);
-- Preserve the observation membership at the time of the operator's answer.
-- Deleting the ignore (including by tagging) ends its provenance too.
create table if not exists object_classifier_ignore_origins (
  object_id text not null, classifier_id integer not null,
  observation_id text not null references scene_observations(id) on delete cascade,
  created_at text not null,
  primary key (object_id, classifier_id, observation_id),
  foreign key (classifier_id, object_id) references object_classifier_ignored(classifier_id, object_id) on delete cascade
);
create index if not exists object_classifier_ignore_observation on object_classifier_ignore_origins(observation_id);
"""


def remember_ignored_observations(conn, object_ids: Iterable[str]) -> None:
    """Capture each answer once, before a direct attachment, join or split."""
    conn.execute(
        "insert into object_classifier_ignore_origins(object_id,classifier_id,observation_id,created_at) "
        "select g.object_id,g.classifier_id,o.id,g.created_at from object_classifier_ignored g "
        "cross join scene_observations o on o.object_id=g.object_id "
        "where g.object_id in (select value from json_each(?)) and not exists("
        "select 1 from object_classifier_ignore_origins h where h.object_id=g.object_id and h.classifier_id=g.classifier_id)",
        (json.dumps(list(object_ids)),))


@contextmanager
def reconcile_object_ignores(conn, object_ids: Iterable[str]):
    """Move ignores with their evidence in the scene correction's transaction."""
    object_ids = list(object_ids)
    subjects = (json.dumps(object_ids),)
    if not conn.execute("select 1 from object_classifier_ignored where object_id in "
                        "(select value from json_each(?)) limit 1", subjects).fetchone():
        yield
        return
    # Older databases have per-object ignores without observation provenance.
    remember_ignored_observations(conn, object_ids)
    yield
    # Create every destination before moving the foreign keys. Two ignored
    # subjects can share one visible answer but keep independent timestamps.
    conn.execute(
        "insert into object_classifier_ignored(classifier_id,object_id,created_at) "
        "select h.classifier_id,o.object_id,max(h.created_at) from object_classifier_ignore_origins h "
        "cross join scene_observations o on o.id=h.observation_id "
        "where h.object_id in (select value from json_each(?)) group by h.classifier_id,o.object_id "
        "on conflict(classifier_id,object_id) do update set created_at=excluded.created_at "
        "where created_at!=excluded.created_at", subjects)
    conn.execute(
        "update object_classifier_ignore_origins as h set object_id="
        "(select o.object_id from scene_observations o where o.id=h.observation_id) "
        "where h.object_id in (select value from json_each(?)) and h.object_id!="
        "(select o.object_id from scene_observations o where o.id=h.observation_id)", subjects)
    # Probe only affected observations, never the classifier's tag history.
    conn.execute(
        "delete from object_classifier_ignored as g where g.object_id in (select value from json_each(?)) and ("
        "not exists(select 1 from object_classifier_ignore_origins h "
        "where h.object_id=g.object_id and h.classifier_id=g.classifier_id) or exists("
        "select 1 from scene_observations o cross join object_classifier_samples t on t.observation_id=o.id "
        "where o.object_id=g.object_id and t.classifier_id=g.classifier_id))", subjects)


def _display_sql(alias: str) -> str:
    from .scenes import _DISPLAY_CONFIDENCE_SQL
    return _DISPLAY_CONFIDENCE_SQL.replace("o.payload_json", f"{alias}.payload_json")


def _main_stream_sql(alias: str) -> str:
    """Rank recorded main above live and legacy observations, including missing sources."""
    return f"(json_extract({alias}.payload_json,'$.frame_source') is 'recorded_main')"


def _effective_label_sql(objects_alias: str) -> str:
    """An object's label, lowercase: its override, else the label of its first
    shown observation (what the incident page calls it), else its first
    observation's. The one definition every classifier path uses."""
    first = (f"(select json_extract(f.payload_json,'$.label') from scene_observations f where f.object_id={objects_alias}.id "
             f"order by ({_display_sql('f')}) desc, f.captured_epoch, f.id limit 1)")
    return f"lower(coalesce(nullif({objects_alias}.label_override,''), {first}))"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ranked_crops(rows, labels: Sequence[str], min_side: int = 0) -> list[dict]:
    """The pictures offered for review should be the ones a tag would train on."""
    crops = []
    for row in rows:
        try:
            x1, y1, x2, y2 = map(float, json.loads(row["bbox_json"]))
        except (ValueError, TypeError, OverflowError):
            continue
        width, height = x2 - x1, y2 - y1
        if not (math.isfinite(width) and math.isfinite(height) and min(width, height) > 0):
            continue
        crops.append({**dict(row), "area": width * height, "min_side": min(width, height),
                      "width": round(width), "height": round(height)})
    # A hand-relabelled object can have no detector label matching its
    # corrected one. Keep that object's own pictures in that case.
    wanted = {str(label).lower() for label in labels}
    crops = [crop for crop in crops if str(crop["object_label"] or "").lower() in wanted] or crops
    crops = [crop for crop in crops if crop["min_side"] >= min_side] or crops
    crops.sort(key=lambda item: (item["is_main"], item["area"]), reverse=True)
    return crops


def object_class_filter_sql(values: Sequence[str]) -> tuple[str, list[Any]]:
    """SQL (over incident alias ``i``) matching incidents with an object of any
    of the ``classifier:class`` values, under the read-time rule."""
    clauses: list[str] = []
    args: list[Any] = []
    for value in values:
        classifier_key, _, class_key = str(value).partition(":")
        if not classifier_key or not class_key:
            clauses.append("0")
            continue
        k = "(select id from object_classifiers where key=? and enabled=1)"
        own = _display_sql("x")
        # The object's newest tag for this classifier, over displayable observations.
        newest_tag = (
            "(select t.class_key from object_classifier_samples t join scene_observations x on x.id=t.observation_id "
            f"where x.object_id=o.object_id and +t.classifier_id={k} and {own} order by t.created_at desc, t.id desc limit 1)"
        )
        any_tag = (
            "exists(select 1 from object_classifier_samples t join scene_observations x on x.id=t.observation_id "
            f"where x.object_id=o.object_id and +t.classifier_id={k} and {own})"
        )
        # Only a named crop of equal or higher priority can veto this candidate.
        # A matching main crop can drive the filter itself even when live crops disagree.
        conflicting = (
            "exists(select 1 from scene_observations x join object_crop_classes r on r.observation_id=x.id "
            f"where x.object_id=o.object_id and +r.classifier_id={k} and r.class_key not in ('', ?) and {own} "
            f"and {_main_stream_sql('x')} >= {_main_stream_sql('o')})"
        )
        # Incidents with any crop result or tag of the class: a short indexed
        # list, so the object rule below runs only on those.
        candidates = (
            "i.id in (select p.incident_id from object_crop_classes r join scene_observations x on x.id=r.observation_id "
            f"join scene_episodes p on p.id=x.episode_id where r.classifier_id={k} and r.class_key=? "
            "union select p.incident_id from object_classifier_samples t join scene_observations x on x.id=t.observation_id "
            f"join scene_episodes p on p.id=x.episode_id where t.classifier_id={k} and t.class_key=?)"
        )
        label_ok = (
            f"{_effective_label_sql('s')} in "
            f"(select lower(value) from json_each((select labels_json from object_classifiers where id={k})))"
        )
        class_ok = f"exists(select 1 from object_classifier_classes cc where cc.classifier_id={k} and cc.key=? and cc.archived=0)"
        r0 = f"exists(select 1 from object_crop_classes r0 where r0.observation_id=o.id and r0.classifier_id={k} and r0.class_key=?)"
        # Unary + on the classifier keeps the tag lookups on the object's own
        # observations (the observation index), not a walk of every sample of
        # the classifier per candidate: tags are never evicted.
        t0 = f"exists(select 1 from object_classifier_samples t0 where t0.observation_id=o.id and +t0.classifier_id={k} and t0.class_key=?)"
        # Drive from this incident's displayable observations that carry the
        # class (a crop result or a tag), then apply the object rule. Without
        # any tag the class is automatic, and then the driving observation's
        # own crop result is the one that names it.
        clauses.append(
            f"({candidates} and exists(select 1 from scene_observations o join scene_episodes p on p.id=o.episode_id "
            "join scene_objects s on s.id=o.object_id "
            f"where p.incident_id=i.id and {class_ok} and ({r0} or {t0}) and {_display_sql('o')} and {label_ok} "
            f"and ({newest_tag}=? or ({r0} and not {any_tag} and not {conflicting}))))"
        )
        # Parameter order follows the placeholders above.
        args.extend([
            classifier_key, class_key, classifier_key, class_key,  # candidates
            classifier_key, class_key,                      # class_ok
            classifier_key, class_key,                      # r0
            classifier_key, class_key,                      # t0
            classifier_key,                                 # label_ok
            classifier_key, class_key,                      # newest_tag = ?
            classifier_key, class_key,                      # r0 (automatic)
            classifier_key,                                 # any_tag
            classifier_key, class_key,                      # conflicting
        ])
    return "(" + " or ".join(clauses) + ")", args


class _Answer(NamedTuple):
    tag: str | None
    ignored: bool

    @property
    def answered(self) -> bool:
        # An empty tag is the explicit "other" answer.
        return self.ignored or self.tag is not None


class EventStoreObjectClassMixin:
    def _init_object_class_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Earlier builds kept a deleted classifier's rescore state and reused its
            # id: never hand out an id that has state, and drop state with no classifier.
            state_ids = [int(key.split(":", 1)[1]) for (key,) in conn.execute(
                "select key from object_classifier_meta where key like 'rescore:%'") if key.split(":", 1)[1].isdigit()]
            if state_ids:
                used = conn.execute("select value from object_classifier_meta where key='last_classifier_id'").fetchone()
                highest = max(max(state_ids), int(used[0]) if used else 0)
                conn.execute("insert into object_classifier_meta values('last_classifier_id', ?) on conflict(key) "
                             "do update set value=excluded.value", (str(highest),))
                conn.execute("delete from object_classifier_meta where key like 'rescore:%' "
                             "and cast(substr(key, 9) as integer) not in (select id from object_classifiers)")
            seeded = conn.execute("select 1 from object_classifier_meta where key='delivery_seeded'").fetchone()
            if seeded is None:
                # Created once because it was asked for; a deleted classifier
                # is not recreated at the next start.
                if conn.execute("select 1 from object_classifiers where key=?", (DELIVERY_CLASSIFIER["key"],)).fetchone() is None:
                    fingerprints = builtin_measured_fingerprints()
                    self._insert_object_classifier(conn, {
                        **DELIVERY_CLASSIFIER,
                        "classes": [{"key": key, "label": label, "prompts": list(prompts),
                                     "measured_fingerprint": fingerprints[key]}
                                    for key, label, prompts in DELIVERY_CLASSES],
                    })
                conn.execute("insert into object_classifier_meta values('delivery_seeded', ?)", (_now(),))

    # Classifiers -----------------------------------------------------------

    @staticmethod
    def _insert_object_classifier(conn, definition: Mapping[str, Any]) -> int:
        # Ids are never reused (SQLite would hand out a deleted highest id
        # again): the job's rescore state and in-flight results of a deleted
        # classifier must not pass for a new one.
        used = conn.execute("select value from object_classifier_meta where key='last_classifier_id'").fetchone()
        highest = conn.execute("select coalesce(max(id),0) from object_classifiers").fetchone()[0]
        new_id = max(int(used[0]) if used else 0, int(highest)) + 1
        conn.execute("insert into object_classifier_meta values('last_classifier_id', ?) on conflict(key) "
                     "do update set value=excluded.value", (str(new_id),))
        cursor = conn.execute(
            "insert into object_classifiers(id,key,name,enabled,labels_json,noun,other_prompts_json,background,min_side,revision,updated_at) "
            "values(?,?,?,?,?,?,?,?,?,0,?)",
            (new_id, definition["key"], definition["name"], int(bool(definition.get("enabled", True))),
             json.dumps(list(definition["labels"])), definition.get("noun") or definition["labels"][0],
             json.dumps(list(definition.get("other_prompts") or [])), definition.get("background", "tagged"),
             int(definition.get("min_side") or 64), _now()),
        )
        classifier_id = int(cursor.lastrowid)
        for position, item in enumerate(definition.get("classes") or []):
            conn.execute(
                "insert into object_classifier_classes(classifier_id,key,label,prompts_json,measured_fingerprint,archived,position) "
                "values(?,?,?,?,?,0,?)",
                (classifier_id, item["key"], item["label"], json.dumps(list(item.get("prompts") or [])),
                 item.get("measured_fingerprint", ""), position),
            )
        return classifier_id

    def object_classifier_rows(self, *, include_disabled: bool = True) -> list[tuple[dict, list[dict]]]:
        with self._connect() as conn:
            classifiers = [dict(row) for row in conn.execute(
                "select * from object_classifiers" + ("" if include_disabled else " where enabled=1") + " order by id")]
            classes = [dict(row) for row in conn.execute("select * from object_classifier_classes order by classifier_id, position, key")]
        return [(item, [c for c in classes if c["classifier_id"] == item["id"]]) for item in classifiers]

    def object_classifier_labels(self, key: str, *, connection=None) -> list[str] | None:
        """Resolve a classifier's label scope on the caller's search snapshot."""
        with (self._connect() if connection is None else nullcontext(connection)) as conn:
            row = conn.execute("select labels_json from object_classifiers where key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def create_object_classifier(self, definition: Mapping[str, Any]) -> int:
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            if conn.execute("select 1 from object_classifiers where key=?", (definition["key"],)).fetchone():
                raise ValueError("a classifier with this key exists")
            return self._insert_object_classifier(conn, definition)

    def update_object_classifier(self, key: str, changes: Mapping[str, Any]) -> bool:
        columns = {"name": "name", "enabled": "enabled", "labels": "labels_json", "noun": "noun",
                   "other_prompts": "other_prompts_json", "min_side": "min_side"}
        sets, args = [], []
        for name, column in columns.items():
            if name in changes and changes[name] is not None:
                value = changes[name]
                if name in {"labels", "other_prompts"}:
                    value = json.dumps(list(value))
                elif name == "enabled":
                    value = int(bool(value))
                sets.append(f"{column}=?")
                args.append(value)
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute("select id from object_classifiers where key=?", (key,)).fetchone()
            if row is None:
                return False
            conn.execute(
                "update object_classifiers set " + ",".join([*sets, "revision=revision+1", "updated_at=?"]) + " where id=?",
                (*args, _now(), row["id"]),
            )
            self._touch_classified_incidents(conn, int(row["id"]))
            if changes.get("labels") is not None:
                # The rescore walks only crops under the new labels: results on
                # crops of a dropped label would never be replaced, and would
                # still count in the page's numbers, review queue and facets.
                # Only named or hinted rows count anywhere, and the class and hint
                # indexes find just those: most rows are empty results.
                stale = ("not exists(select 1 from semantic_embeddings e "
                         "where e.observation_id=object_crop_classes.observation_id and e.source_kind='object_crop' "
                         "and lower(e.object_label) in (select lower(value) from json_each(?)))")
                labels_json = json.dumps(list(changes["labels"]))
                conn.execute(f"delete from object_crop_classes where classifier_id=? and class_key!='' and {stale}",
                             (row["id"], labels_json))
                conn.execute(f"delete from object_crop_classes where classifier_id=? and hint_class!='' and {stale}",
                             (row["id"], labels_json))
        return True

    def delete_object_classifier(self, key: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute("select id from object_classifiers where key=?", (key,)).fetchone()
            if row is None:
                return False
            self._touch_classified_incidents(conn, int(row["id"]))
            conn.execute("delete from object_classifiers where id=?", (row["id"],))
            conn.execute("delete from object_classifier_meta where key=?", (f"rescore:{int(row['id'])}",))
        return True

    def add_object_classifier_class(self, key: str, item: Mapping[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute("select id from object_classifiers where key=?", (key,)).fetchone()
            if row is None:
                return False
            existing = conn.execute(
                "select archived from object_classifier_classes where classifier_id=? and key=?", (row["id"], item["key"])).fetchone()
            if existing is not None and not existing["archived"]:
                raise ValueError("a class with this key exists")
            position = conn.execute(
                "select coalesce(max(position)+1,0) from object_classifier_classes where classifier_id=?", (row["id"],)).fetchone()[0]
            conn.execute(
                "insert into object_classifier_classes(classifier_id,key,label,prompts_json,measured_fingerprint,archived,position) "
                "values(?,?,?,?,'',0,?) on conflict(classifier_id,key) do update set label=excluded.label, "
                # The stored fingerprint stays: is_measured checks it against
                # the prompts, so an archived built-in class can be restored.
                "prompts_json=excluded.prompts_json, archived=0",
                (row["id"], item["key"], item["label"], json.dumps(list(item.get("prompts") or [])), position),
            )
            conn.execute("update object_classifiers set revision=revision+1, updated_at=? where id=?", (_now(), row["id"]))
            self._touch_classified_incidents(conn, int(row["id"]))
        return True

    def update_object_classifier_class(self, key: str, class_key: str, changes: Mapping[str, Any], *, archive: bool = False) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute("select id from object_classifiers where key=?", (key,)).fetchone()
            if row is None or conn.execute(
                    "select 1 from object_classifier_classes where classifier_id=? and key=?", (row["id"], class_key)).fetchone() is None:
                return False
            if archive:
                conn.execute("update object_classifier_classes set archived=1 where classifier_id=? and key=?", (row["id"], class_key))
            for name, column in (("label", "label"), ("prompts", "prompts_json"), ("position", "position")):
                if changes.get(name) is not None:
                    value = json.dumps(list(changes[name])) if name == "prompts" else changes[name]
                    conn.execute(f"update object_classifier_classes set {column}=? where classifier_id=? and key=?",
                                 (value, row["id"], class_key))
            # The stored fingerprint stays; a prompt edit no longer matches it,
            # so the class stops counting as measured (model.is_measured).
            conn.execute("update object_classifiers set revision=revision+1, updated_at=? where id=?", (_now(), row["id"]))
            self._touch_classified_incidents(conn, int(row["id"]))
        return True

    def set_object_class_logo(self, key: str, class_key: str, content_type: str | None, image: bytes | None) -> bool:
        """Store (or with None remove) a class's logo; False if the class is unknown."""
        with self._lock, self._connect() as conn:
            row = conn.execute("select c.classifier_id from object_classifier_classes c join object_classifiers k "
                               "on k.id=c.classifier_id where k.key=? and c.key=?", (key, class_key)).fetchone()
            if row is None:
                return False
            if image is None:
                conn.execute("delete from object_classifier_logos where classifier_id=? and class_key=?", (row[0], class_key))
            else:
                conn.execute("insert into object_classifier_logos(classifier_id,class_key,content_type,image,updated_at) "
                             "values(?,?,?,?,?) on conflict(classifier_id,class_key) do update set "
                             "content_type=excluded.content_type, image=excluded.image, updated_at=excluded.updated_at",
                             (row[0], class_key, content_type, image, _now()))
        return True

    def object_class_logo(self, key: str, class_key: str) -> tuple[str, bytes, str] | None:
        """(content type, image, updated at) of a class's logo."""
        with self._connect() as conn:
            row = conn.execute("select g.content_type, g.image, g.updated_at from object_classifier_logos g "
                               "join object_classifiers k on k.id=g.classifier_id where k.key=? and g.class_key=?",
                               (key, class_key)).fetchone()
        return None if row is None else (str(row[0]), bytes(row[1]), str(row[2]))

    def object_class_logo_versions(self) -> dict[int, dict[str, str]]:
        """classifier id -> class key -> when its logo changed (a cache key for the page)."""
        result: dict[int, dict[str, str]] = {}
        with self._connect() as conn:
            for row in conn.execute("select classifier_id, class_key, updated_at from object_classifier_logos"):
                result.setdefault(int(row[0]), {})[str(row[1])] = str(row[2])
        return result

    def _touch_classified_incidents(self, conn, classifier_id: int) -> None:
        """Bump, silently, every incident whose objects this classifier names."""
        incidents = [r[0] for r in conn.execute(
            "select distinct p.incident_id from scene_observations o join scene_episodes p on p.id=o.episode_id "
            "where o.id in (select observation_id from object_crop_classes where classifier_id=? and class_key!='' "
            "union select observation_id from object_classifier_samples where classifier_id=? and observation_id is not null)",
            (classifier_id, classifier_id))]
        for incident_id in incidents:
            self._scene_changed(conn, incident_id, notify=False)

    # Samples and probes ---------------------------------------------------

    def object_classifier_samples(self, classifier_id: int, generation: tuple[str, str]) -> list[dict]:
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "select class_key, observation_id, camera_id, captured_epoch, embedding_blob, created_at "
                "from object_classifier_samples where classifier_id=? and model_fingerprint=? and preprocessing_fingerprint=? "
                "order by created_at, id", (classifier_id, *generation))]

    def object_classifier_sample_counts(self) -> dict[int, dict[str, list[float]]]:
        """classifier id -> class key -> capture epochs (for visit counts)."""
        result: dict[int, dict[str, list[float]]] = {}
        with self._connect() as conn:
            for row in conn.execute("select classifier_id, class_key, captured_epoch from object_classifier_samples"):
                result.setdefault(int(row[0]), {}).setdefault(str(row[1]), []).append(float(row[2]))
        return result

    def object_class_examples(self) -> dict[int, dict[str, str]]:
        """Pick a saved main-stream example first, keeping older samples usable."""
        result: dict[int, dict[str, str]] = {}
        with self._connect() as conn:
            for row in conn.execute(
                    "select classifier_id, class_key, observation_id from (select t.classifier_id, t.class_key, t.observation_id, "
                    f"row_number() over (partition by t.classifier_id, t.class_key order by {_main_stream_sql('o')} desc, "
                    "length(t.crop_jpeg) desc, t.id desc) n from object_classifier_samples t "
                    "left join scene_observations o on o.id=t.observation_id "
                    "where t.crop_jpeg is not null and t.observation_id is not null) where n=1"):
                result.setdefault(int(row[0]), {})[str(row[1])] = str(row[2])
        return result

    def object_crops_for_tagging(self, object_id: str, labels: Sequence[str], generation: tuple[str, str]) -> list[dict]:
        """Displayable crops with vectors, recorded main first, then largest by area."""
        with self._connect() as conn:
            rows = conn.execute(
                "select o.id observation_id, o.camera_id, o.captured_epoch, e.embedding_blob, e.bbox_json, e.image_path, "
                f"e.object_label, {_main_stream_sql('o')} is_main "
                "from scene_observations o join semantic_embeddings e on e.observation_id=o.id "
                "where o.object_id=? and e.source_kind='object_crop' and +e.model_fingerprint=? and +e.preprocessing_fingerprint=? "
                f"and {_display_sql('o')} and {_RETAINED_CROP_SQL}",
                (object_id, *generation)).fetchall()
        return _ranked_crops(rows, labels)

    def tag_scene_object_class(
        self, incident_id: str, expected_revision: int | None, object_id: str, classifier_key: str,
        class_key: str | None, samples: Sequence[Mapping[str, Any]], generation: tuple[str, str],
    ) -> tuple[str, int]:
        """Replace the object's tags for one classifier.

        Returns (outcome, revision): ok | conflict | missing. Like any incident
        correction, a tag publishes the incident's new revision.
        ``expected_revision`` None skips the check (Classifier page bulk tags).
        """
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            resolved = self._scene_resolve(conn, incident_id)
            incident = conn.execute("select revision from scene_incidents where id=?", (resolved,)).fetchone()
            if incident is None:
                return "missing", 0
            if expected_revision is not None and int(incident["revision"]) != int(expected_revision):
                return "conflict", int(incident["revision"])
            owner = conn.execute(
                "select 1 from scene_observations o join scene_episodes p on p.id=o.episode_id where o.object_id=? and p.incident_id=? limit 1",
                (object_id, resolved)).fetchone()
            classifier = conn.execute("select id from object_classifiers where key=?", (classifier_key,)).fetchone()
            if owner is None or classifier is None:
                return "missing", int(incident["revision"])
            classifier_id = int(classifier["id"])
            if class_key and conn.execute(
                    "select 1 from object_classifier_classes where classifier_id=? and key=? and archived=0",
                    (classifier_id, class_key)).fetchone() is None:
                return "missing", int(incident["revision"])
            if class_key is not None and not self._classifier_applies(conn, classifier_id, object_id):
                return "not_applicable", int(incident["revision"])
            conn.execute(
                "delete from object_classifier_samples where classifier_id=? and observation_id in "
                "(select id from scene_observations where object_id=?)", (classifier_id, object_id))
            now = _now()
            if class_key is not None:
                # A tag is an answer: the object is no longer ignored.
                conn.execute("delete from object_classifier_ignored where classifier_id=? and object_id=?",
                             (classifier_id, object_id))
                for sample in samples:
                    conn.execute(
                        "insert into object_classifier_samples(classifier_id,class_key,observation_id,camera_id,captured_epoch,"
                        "model_fingerprint,preprocessing_fingerprint,embedding_blob,crop_jpeg,created_at) values(?,?,?,?,?,?,?,?,?,?)",
                        (classifier_id, class_key or OTHER, sample["observation_id"], sample["camera_id"],
                         float(sample["captured_epoch"]), generation[0], generation[1],
                         sample["embedding_blob"], sample.get("crop_jpeg"), now))
            self._scene_changed(conn, resolved)
            revision = conn.execute("select revision from scene_incidents where id=?", (resolved,)).fetchone()[0]
        return "ok", int(revision)

    # Classifier page ---------------------------------------------------------
    # A visit is an incident with the classifier's objects in it: the unit the
    # page shows and tags. Unconfirmed incidents were never shown, so they are
    # left out.

    def object_class_review(self, classifier_key: str, limit: int, offset: int, *,
                            generation: tuple[str, str] | None = None) -> dict | None:
        """Almost-named visits, most likely first: objects with a hint, no named crop and no tag."""
        with self._connect() as conn:
            conn.execute("begin")
            classifier = conn.execute("select id from object_classifiers where key=?", (classifier_key,)).fetchone()
            if classifier is None:
                return None
            k = int(classifier["id"])
            pending = (
                "with hinted as (select o.object_id, p.incident_id, "
                f"coalesce(max(r.hint_score) filter (where {_main_stream_sql('o')}), max(r.hint_score)) score "
                "from object_crop_classes r join scene_observations o on o.id=r.observation_id "
                "join scene_episodes p on p.id=o.episode_id "
                "where r.classifier_id=? and r.hint_class!='' and r.hint_class in "
                "(select key from object_classifier_classes where classifier_id=? and archived=0) "
                # Only shown crops: a tag needs one, and only they name an object on read.
                f"and {_display_sql('o')} "
                f"{_CURRENT_HINT_SQL if generation else ''}"
                "group by o.object_id), "
                "pending as (select h.* from hinted h join scene_incidents i on i.id=h.incident_id "
                "join scene_objects s on s.id=h.object_id "
                "where i.state!='unconfirmed' "
                # Only objects the classifier applies to: the page lists no others.
                f"and {_effective_label_sql('s')} in (select lower(value) from json_each("
                "(select labels_json from object_classifiers where id=?))) "
                "and not exists(select 1 from scene_observations x join object_crop_classes n on n.observation_id=x.id "
                # Unary + keeps these on the object's observations, not a walk of
                # every result or sample of the classifier.
                f"where x.object_id=h.object_id and +n.classifier_id=? and n.class_key!='' and {_display_sql('x')}) "
                "and not exists(select 1 from scene_observations x join object_classifier_samples t "
                "on t.observation_id=x.id where x.object_id=h.object_id and +t.classifier_id=?) "
                "and not exists(select 1 from object_classifier_ignored g where g.classifier_id=? and g.object_id=h.object_id)) ")
            args = (k, k, *(generation or ()), k, k, k, k)
            total = conn.execute(pending + "select count(distinct incident_id) from pending", args).fetchone()[0]
            page = conn.execute(
                pending + "select incident_id, group_concat(object_id) objects from pending group by incident_id "
                "order by max(score) desc, incident_id limit ? offset ?", (*args, int(limit), int(offset))).fetchall()
            groups = [(row["incident_id"], str(row["objects"]).split(",")) for row in page]
            return {"total": int(total), "has_more": int(offset) + len(groups) < int(total),
                    "visits": self._class_visits(conn, k, classifier_key, groups, generation=generation)}

    @staticmethod
    def _object_answers(conn, classifier_id: int, object_ids: Iterable[str], *,
                        labels_json: str | None = None) -> dict[str, _Answer]:
        """Operator decisions for a page, optionally restricted to applicable labels."""
        applicable = (f"and {_effective_label_sql('s')} in (select lower(value) from json_each(?))"
                      if labels_json is not None else "")
        args = () if labels_json is None else (labels_json,)
        answers: dict[str, _Answer] = {}
        for chunk in batched(object_ids, 500):
            # Start from each object's observations, even for a classifier with
            # many samples. Only the latest sample determines its manual tag.
            rows = conn.execute(
                "select s.id, (select t.class_key from scene_observations o "
                "cross join object_classifier_samples t on t.observation_id=o.id "
                "where o.object_id=s.id and t.classifier_id=? order by t.created_at desc, t.id desc limit 1) tag, "
                "exists(select 1 from object_classifier_ignored g where g.classifier_id=? and g.object_id=s.id) ignored "
                f"from scene_objects s where s.id in ({','.join('?' * len(chunk))}) {applicable}",
                (classifier_id, classifier_id, *chunk, *args))
            answers.update((row["id"], _Answer(row["tag"], bool(row["ignored"]))) for row in rows)
        return answers

    def _visit_hits(
        self, conn, observation_ids: Sequence[str], classifier_id: int, labels_json: str, seen: set[str],
    ) -> tuple[dict[tuple[str, str], str], dict[str, _Answer]]:
        """First visible hit for each (incident, object) pair, still in global search order."""
        ids = list(dict.fromkeys(observation_ids))
        places = {}
        for chunk in batched(ids, 500):
            for row in conn.execute(
                    "select o.id, o.object_id, p.incident_id from scene_observations o "
                    "join scene_episodes p on p.id=o.episode_id join scene_incidents i on i.id=p.incident_id "
                    f"where o.id in ({','.join('?' * len(chunk))}) and i.state!='unconfirmed' and {_display_sql('o')}", chunk):
                places[row["id"]] = (row["incident_id"], row["object_id"])
        fresh = {obj for _, obj in places.values()} - seen
        seen.update(fresh)
        answers = self._object_answers(conn, classifier_id, fresh, labels_json=labels_json)
        hits: dict[tuple[str, str], str] = {}
        for observation_id in ids:
            if observation_id in places:
                incident_id, object_id = places[observation_id]
                if object_id in answers:
                    hits.setdefault((incident_id, object_id), observation_id)
        return hits, answers

    def object_class_search(self, classifier_key: str, observation_ids: Iterable[str], limit: int = 100, *,
                            generation: tuple[str, str] | None = None, connection=None) -> dict | None:
        """The visits of these Smart Search hits that are still to be tagged, best hit first.

        A visit shows the object of its best hit that has no answer yet, whatever
        its picture's size: another vehicle beside it is not what was searched
        for. ``hidden`` counts visits whose inspected hits are all answered.
        Consume a supplied list in full. On the index's snapshot, stop the
        ranked walk once a page of distinct, usable visits has been found.
        """
        with (self._connect() if connection is None else nullcontext(connection)) as conn:
            if connection is None:
                conn.execute("begin")
            classifier = conn.execute("select id, labels_json from object_classifiers where key=?", (classifier_key,)).fetchone()
            if classifier is None:
                return None
            k = int(classifier["id"])
            winners, selected_answers, crops, hidden = self._ranked_visits(
                conn, k, classifier["labels_json"], observation_ids, limit, generation,
                ranked_stream=connection is not None,
            )
            visits = self._class_visits(conn, k, classifier_key, list(winners.items()), answers=selected_answers,
                                        generation=generation, crops=crops)
            return {"visits": visits, "hidden": hidden}

    def _ranked_visits(self, conn, k: int, labels_json: str, observation_ids: Iterable[str], limit: int,
                       generation: tuple[str, str] | None, *, ranked_stream: bool) -> tuple[dict, dict, dict, int]:
        """Release walk state before hydrating the selected visits on the same snapshot."""
        seen, answered_visits, pending_visits = set(), set(), set()
        winners: dict[str, list[str]] = {}
        crops, selected_answers = {}, {}
        for page in batched(observation_ids, max(100, limit)):
            hits, answers = self._visit_hits(conn, page, k, labels_json, seen)
            # A high-ranked answered hit cannot lend its rank to a
            # different vehicle, even across ranked batch boundaries.
            answered_visits.update(incident for incident, obj in hits if answers[obj].answered)
            pending = [key for key in hits if not answers[key[1]].answered]
            pending_visits.update(incident for incident, _ in pending)
            # Stale crops and additional hits in a chosen visit do not
            # consume the last slot. Keep the more expensive crop reads
            # proportional to the requested page and reuse them below.
            for group in batched(pending, max(8, limit)):
                if len(winners) >= limit:
                    break
                objects = {obj for incident, obj in group if incident not in winners}
                if not objects:
                    continue
                retained = self._visit_crops(conn, k, objects, 4, generation=generation)
                for incident, obj in group:
                    if incident not in winners and obj in retained:
                        winners[incident] = [obj]
                        crops[obj] = retained[obj]
                        selected_answers[obj] = answers[obj]
                        if len(winners) == limit:
                            break
            if ranked_stream and len(winners) >= limit:
                break
        return winners, selected_answers, crops, len(answered_visits - pending_visits)

    def object_class_tagged(self, classifier_key: str, class_key: str, limit: int, offset: int) -> dict | None:
        """Visits with objects tagged ``class_key`` ("" = "Not any of these"), newest tag first."""
        with self._connect() as conn:
            conn.execute("begin")
            classifier = conn.execute("select id from object_classifiers where key=?", (classifier_key,)).fetchone()
            if classifier is None:
                return None
            k = int(classifier["id"])
            tagged = (
                "with tagged as (select o.object_id, p.incident_id, max(t.created_at) at from object_classifier_samples t "
                "join scene_observations o on o.id=t.observation_id join scene_episodes p on p.id=o.episode_id "
                "join scene_incidents i on i.id=p.incident_id "
                "where t.classifier_id=? and t.class_key=? and i.state!='unconfirmed' group by o.object_id) ")
            total = conn.execute(tagged + "select count(distinct incident_id) from tagged", (k, class_key)).fetchone()[0]
            page = conn.execute(
                tagged + "select incident_id, group_concat(object_id) objects from tagged group by incident_id "
                "order by max(at) desc, incident_id limit ? offset ?", (k, class_key, int(limit), int(offset))).fetchall()
            groups = [(row["incident_id"], str(row["objects"]).split(",")) for row in page]
            # A tag stays listed after a label change, so it can still be removed.
            return {"total": int(total), "has_more": int(offset) + len(groups) < int(total),
                    "visits": self._class_visits(conn, k, classifier_key, groups, saved_tags=True)}

    def object_class_ignored(self, classifier_key: str, limit: int, offset: int) -> dict | None:
        """Visits with objects the user chose to ignore (no tag, no training), newest first."""
        with self._connect() as conn:
            conn.execute("begin")
            classifier = conn.execute("select id from object_classifiers where key=?", (classifier_key,)).fetchone()
            if classifier is None:
                return None
            k = int(classifier["id"])
            ignored = (
                "with ignored as (select g.object_id, (select p.incident_id from scene_observations o "
                "join scene_episodes p on p.id=o.episode_id where o.object_id=g.object_id "
                "order by o.captured_epoch desc limit 1) incident_id, g.created_at at "
                "from object_classifier_ignored g where g.classifier_id=?), "
                "listed as (select n.* from ignored n join scene_incidents i on i.id=n.incident_id "
                "where i.state!='unconfirmed') ")
            total = conn.execute(ignored + "select count(distinct incident_id) from listed", (k,)).fetchone()[0]
            page = conn.execute(
                ignored + "select incident_id, group_concat(object_id) objects from listed group by incident_id "
                "order by max(at) desc, incident_id limit ? offset ?", (k, int(limit), int(offset))).fetchall()
            groups = [(row["incident_id"], str(row["objects"]).split(",")) for row in page]
            return {"total": int(total), "has_more": int(offset) + len(groups) < int(total),
                    "visits": self._class_visits(conn, k, classifier_key, groups)}

    def object_class_ignored_visits(self) -> dict[int, int]:
        """Visits with an ignored object, per classifier id: counted like
        object_class_ignored lists them (the object's newest incident, not unconfirmed)."""
        with self._connect() as conn:
            rows = conn.execute(
                "with ignored as (select g.classifier_id, (select p.incident_id from scene_observations o "
                "join scene_episodes p on p.id=o.episode_id where o.object_id=g.object_id "
                "order by o.captured_epoch desc limit 1) incident_id from object_classifier_ignored g) "
                "select n.classifier_id, count(distinct n.incident_id) from ignored n "
                "join scene_incidents i on i.id=n.incident_id where i.state!='unconfirmed' "
                "group by n.classifier_id").fetchall()
        return {int(row[0]): int(row[1]) for row in rows}

    def set_object_class_ignored(self, classifier_key: str, object_id: str, ignored: bool) -> bool:
        """Reject a stale ignore request if the object disappeared or acquired a new tag."""
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            # A merged object can survive as an alias with no observations.
            # Also reject a tag added after the caller cleared the old answer.
            classifier = conn.execute(
                "select c.id from object_classifiers c where c.key=? "
                "and exists(select 1 from scene_observations where object_id=?) "
                "and (?=0 or not exists(select 1 from scene_observations o "
                "cross join object_classifier_samples t on t.observation_id=o.id "
                "where o.object_id=? and t.classifier_id=c.id))",
                (classifier_key, object_id, int(ignored), object_id),
            ).fetchone()
            if classifier is None:
                return False
            if ignored:
                conn.execute("insert or ignore into object_classifier_ignored(classifier_id,object_id,created_at) values(?,?,?)",
                             (int(classifier["id"]), object_id, _now()))
                remember_ignored_observations(conn, (object_id,))
            else:
                conn.execute("delete from object_classifier_ignored where classifier_id=? and object_id=?",
                             (int(classifier["id"]), object_id))
        return True

    def object_class_tag(self, classifier_key: str, object_id: str) -> str | None:
        """The object's newest tag for the classifier ("" = "Not any of these"), or None."""
        with self._connect() as conn:
            row = conn.execute(
                "select t.class_key from object_classifier_samples t join scene_observations o on o.id=t.observation_id "
                "where o.object_id=? and +t.classifier_id=(select id from object_classifiers where key=?) "
                "order by t.created_at desc, t.id desc limit 1", (object_id, classifier_key)).fetchone()
        return None if row is None else str(row[0])

    def scene_object_incident(self, object_id: str) -> tuple[str, str] | None:
        """(incident id, incident state) of an object."""
        with self._connect() as conn:
            row = conn.execute(
                "select p.incident_id, i.state from scene_observations o join scene_episodes p on p.id=o.episode_id "
                "join scene_incidents i on i.id=p.incident_id "
                "where o.object_id=? order by o.captured_epoch desc limit 1", (object_id,)).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    def object_crop_image_source(self, observation_id: str, *, generation: tuple[str, str] | None = None) -> dict | None:
        """Where an observation's crop comes from: a stored sample crop, else its snapshot and box."""
        with self._connect() as conn:
            sample = conn.execute(
                "select crop_jpeg from object_classifier_samples where observation_id=? and crop_jpeg is not null "
                "order by id desc limit 1", (observation_id,)).fetchone()
            if sample is not None:
                return {"crop_jpeg": bytes(sample[0])}
            row = conn.execute(
                "select image_path, bbox_json from semantic_embeddings e where observation_id=? and source_kind='object_crop' "
                f"and {_RETAINED_CROP_SQL} "
                "order by (model_fingerprint=? and preprocessing_fingerprint=?) desc, id desc limit 1",
                (observation_id, *(generation or ("", "")))).fetchone()
        return {"image_path": row["image_path"], "bbox_json": row["bbox_json"]} if row else None

    def _class_visits(self, conn, classifier_id: int, classifier_key: str,
                      groups: Sequence[tuple[str, Sequence[str]]], *, answers: Mapping[str, _Answer] | None = None,
                      generation: tuple[str, str] | None = None, saved_tags: bool = False,
                      crops: dict[str, list[dict]] | None = None) -> list[dict]:
        """Hydrate a page on its selection snapshot, retaining the caller's visit and object order.

        Review and search have already filtered by effective label. Tagged and
        ignored lists deliberately include corrected objects so users can undo.
        """
        object_ids = list(dict.fromkeys(obj for _, members in groups for obj in members))
        if not object_ids:
            return []
        incidents = self._visit_incidents(conn, classifier_id, (incident_id for incident_id, _ in groups))
        if answers is None:
            answers = self._object_answers(conn, classifier_id, object_ids)
        if crops is None:
            crops = self._visit_crops(conn, classifier_id, object_ids, 4, generation=generation, saved_tags=saved_tags)
        hints = self._visit_hints(conn, classifier_id, crops, generation)
        classes = self._object_classes(conn, list(crops))
        visits = []
        for incident_id, members in groups:
            incident = incidents.get(incident_id)
            if incident is None:
                continue
            objects: list[dict[str, Any]] = []
            for object_id in members:
                answer = answers[object_id]
                # Keep manual answers removable even after their pictures expire.
                if object_id not in crops and not answer.answered:
                    continue
                hint, score = hints.get(object_id, (None, 0.0))
                class_key, status = classes.get(object_id, {}).get(classifier_key, (None, None))
                objects.append({
                    "object_id": object_id, "crops": crops.get(object_id, []),
                    "tag": answer.tag, "ignored": answer.ignored,
                    "class": class_key, "status": status,
                    "hint": hint, "hint_score": score,
                })
            if not objects:
                continue
            best = max(objects, key=lambda item: item["hint_score"])
            visits.append({
                "incident_id": incident_id,
                "start_epoch": float(incident["start_epoch"]), "end_epoch": float(incident["end_epoch"]),
                "camera_ids": sorted({crop["camera_id"] for item in objects for crop in item["crops"]}),
                "hint": best["hint"], "hint_score": best["hint_score"],
                "answered": bool(incident["answered"]),
                "objects": objects,
            })
        return visits

    @staticmethod
    def _visit_incidents(conn, classifier_id: int, incident_ids: Iterable[str]) -> dict:
        # A tag or ignore on a different object in the visit prevents bulk
        # selection, even when that object isn't shown among the search hits.
        incidents: dict[str, Any] = {}
        for chunk in batched(incident_ids, 500):
            rows = conn.execute(
                "select i.id, i.start_epoch, i.end_epoch, exists("
                "select 1 from scene_episodes p join scene_observations o on o.episode_id=p.id "
                "where p.incident_id=i.id and ("
                "exists(select 1 from object_classifier_samples t where t.observation_id=o.id and t.classifier_id=?) "
                "or exists(select 1 from object_classifier_ignored g where g.classifier_id=? and g.object_id=o.object_id)"
                ")) answered "
                f"from scene_incidents i where i.id in ({','.join('?' * len(chunk))})",
                (classifier_id, classifier_id, *chunk))
            incidents.update((row["id"], row) for row in rows)
        return incidents

    @staticmethod
    def _visit_hints(conn, classifier_id: int, object_ids: Iterable[str],
                     generation: tuple[str, str] | None) -> dict[str, tuple[str, float]]:
        hints: dict[str, tuple[str, float]] = {}
        for chunk in batched(object_ids, 500):
            rows = conn.execute(
                "select o.object_id, r.hint_class, r.hint_score from scene_observations o "
                "cross join object_crop_classes r on r.observation_id=o.id "
                f"where o.object_id in ({','.join('?' * len(chunk))}) and r.classifier_id=? and r.hint_class!='' "
                "and r.hint_class in (select key from object_classifier_classes where classifier_id=? and archived=0) "
                f"{_CURRENT_HINT_SQL if generation else ''}"
                f"and {_display_sql('o')} order by o.object_id, {_main_stream_sql('o')} desc, r.hint_score desc",
                (*chunk, classifier_id, classifier_id, *(generation or ())))
            for row in rows:
                hints.setdefault(row["object_id"], (str(row["hint_class"]), float(row["hint_score"])))
        return hints

    @staticmethod
    def _visit_crops(conn, classifier_id: int, object_ids: Iterable[str], count: int, *,
                     generation: tuple[str, str] | None = None, saved_tags: bool = False) -> dict[str, list[dict]]:
        """Use tagging's label, size and source order, streaming one object's rows at a time."""
        classifier = conn.execute("select min_side, labels_json from object_classifiers where id=?", (classifier_id,)).fetchone()
        labels, min_side = json.loads(classifier["labels_json"]), int(classifier["min_side"])
        current = "and +e.model_fingerprint=? and +e.preprocessing_fingerprint=?" if generation else ""
        crops = {}
        for chunk in batched(object_ids, 500):
            rows = conn.execute(
                "select o.object_id, o.id observation_id, o.camera_id, o.captured_epoch, e.bbox_json, e.object_label, "
                "json_extract(o.payload_json,'$.frame_source') frame_source, "
                f"{_main_stream_sql('o')} is_main from scene_observations o "
                "cross join semantic_embeddings e on e.observation_id=o.id "
                f"where o.object_id in ({','.join('?' * len(chunk))}) and e.source_kind='object_crop' "
                f"and {_display_sql('o')} and {_RETAINED_CROP_SQL} {current} order by o.object_id",
                (*chunk, *(generation or ())))
            for object_id, images in groupby(rows, itemgetter("object_id")):
                chosen: dict[str, dict] = {}
                for row in _ranked_crops(images, labels, min_side):
                    chosen.setdefault(row["observation_id"], {
                        "observation_id": row["observation_id"], "camera_id": row["camera_id"],
                        "epoch": float(row["captured_epoch"]), "frame_source": row["frame_source"],
                        "width": row["width"], "height": row["height"],
                    })
                    if len(chosen) >= count:
                        break
                if chosen:
                    crops[object_id] = list(chosen.values())
            # Retention can remove the source vector and picture while a
            # saved sample remains available to view and undo.
            if saved_tags:
                missing = [obj for obj in chunk if obj not in crops]
                if not missing:
                    continue
                rows = conn.execute(
                    "select o.object_id, o.id observation_id, o.camera_id, o.captured_epoch epoch, "
                    "json_extract(o.payload_json,'$.frame_source') frame_source "
                    "from scene_observations o cross join object_classifier_samples t on t.observation_id=o.id "
                    f"where o.object_id in ({','.join('?' * len(missing))}) and t.classifier_id=? and t.crop_jpeg is not null "
                    f"order by o.object_id, {_main_stream_sql('o')} desc, t.id desc", (*missing, classifier_id))
                for object_id, samples in groupby(rows, itemgetter("object_id")):
                    crops[object_id] = [{k: row[k] for k in row.keys() if k != "object_id"} for row in islice(samples, count)]
        return crops

    @staticmethod
    def _classifier_applies(conn, classifier_id: int, object_id: str) -> bool:
        """Whether the object's effective label is one of the classifier's labels."""
        row = conn.execute(f"select {_effective_label_sql('s')} from scene_objects s where s.id=?", (object_id,)).fetchone()
        labels = conn.execute("select labels_json from object_classifiers where id=?", (classifier_id,)).fetchone()
        return bool(row and row[0] and labels) and str(row[0]).lower() in {
            str(item).lower() for item in json.loads(labels[0])}

    def save_object_classifier_probe(self, classifier_id: int, generation: tuple[str, str], revision: int,
                                     blob: bytes | None, classes_json: str) -> None:
        with self._lock, self._connect() as conn:
            if blob is None:
                conn.execute("delete from object_classifier_models where classifier_id=? and model_fingerprint=? "
                             "and preprocessing_fingerprint=?", (classifier_id, *generation))
                return
            conn.execute(
                "insert into object_classifier_models values(?,?,?,?,?,?,?) on conflict(classifier_id,model_fingerprint,"
                "preprocessing_fingerprint) do update set trained_revision=excluded.trained_revision, "
                "weights_blob=excluded.weights_blob, classes_json=excluded.classes_json, trained_at=excluded.trained_at",
                (classifier_id, *generation, int(revision), blob, classes_json, _now()))

    def object_classifier_probe(self, classifier_id: int, generation: tuple[str, str]) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("select * from object_classifier_models where classifier_id=? and model_fingerprint=? "
                               "and preprocessing_fingerprint=?", (classifier_id, *generation)).fetchone()
        return dict(row) if row else None

    # Crop results ---------------------------------------------------------

    def object_classifier_progress(self, generation: tuple[str, str]) -> tuple[int | None, int, int | None]:
        """Scanned id, last eligible crop id and interrupted silent archive boundary."""
        with self._connect() as conn:
            row = conn.execute(
                "select last_embedding_id, (select value from object_classifier_meta where key=?) "
                "from object_classifier_cursor where model_fingerprint=? and preprocessing_fingerprint=?",
                ("walk:" + json.dumps(generation), *generation)).fetchone()
        if row is None:
            return None, 0, None
        # Cursors written before sparse paging always pointed to an eligible crop.
        eligible, archive = json.loads(row[1]) if row[1] else (row[0], None)
        return int(row[0]), int(eligible), archive

    def object_classifier_cursor(self, generation: tuple[str, str]) -> int | None:
        return self.object_classifier_progress(generation)[0]

    def set_object_classifier_cursor(
        self, generation: tuple[str, str], value: int, *, eligible: int | None = None, archive: int | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            # Never advance the scan without preserving the corresponding
            # replay anchor and first-enable publication boundary.
            conn.execute("begin immediate")
            conn.execute("insert into object_classifier_cursor values(?,?,?) on conflict(model_fingerprint,"
                         "preprocessing_fingerprint) do update set last_embedding_id=excluded.last_embedding_id",
                         (*generation, int(value)))
            conn.execute("insert into object_classifier_meta(key,value) values(?,?) on conflict(key) "
                         "do update set value=excluded.value", ("walk:" + json.dumps(generation),
                         json.dumps([value if eligible is None else eligible, archive])))

    def object_classifier_recovery_page(self, first: int, last: int, *, limit: int) -> list[int]:
        """Seek real event ids, including events whose last crop has been deleted."""
        with self._connect() as conn:
            return [int(row[0]) for row in conn.execute(
                "select id from events where id between ? and ? order by id limit ?", (first, last, limit))]

    def defer_object_classifier_wakes(
        self, generation: tuple[str, str] | None, event_ids: Sequence[int],
    ) -> None:
        """Coalesce only the events which did not fit in the worker's memory queue."""
        prefix = "wake:" + json.dumps(generation) + ":"
        # The semantic write has committed and released its locks. Use the
        # main database writer directly, without taking the camera event mutex.
        with self._connect() as conn:
            conn.executemany(
                "insert into object_classifier_meta(key,value) values(?,hex(randomblob(16))) "
                "on conflict(key) do update set value=excluded.value",
                ((prefix + str(event_id),) for event_id in event_ids))

    def object_classifier_wake_page(
        self, generation: tuple[str, str], *, limit: int,
    ) -> list[tuple[int, str, str]]:
        """Read a bounded page. Event deletions without a generation apply to all models."""
        result = []
        with self._connect() as conn:
            for owner in (None, generation):
                prefix = "wake:" + json.dumps(owner) + ":"
                rows = conn.execute(
                    "select key,value from object_classifier_meta where key>=? and key<? order by key limit ?",
                    (prefix, prefix + "~", limit - len(result)))
                result.extend((int(key[len(prefix):]), key, version) for key, version in rows)
                if len(result) == limit:
                    break
        return result

    def acknowledge_object_classifier_wakes(self, page: Sequence[tuple[int, str, str]]) -> None:
        # A rewrite during scoring replaces the version and must run again.
        with self._connect() as conn:
            conn.executemany("delete from object_classifier_meta where key=? and value=?",
                             ((key, version) for _, key, version in page))

    def object_classifier_crops(
        self, generation: tuple[str, str], labels: Iterable[str], *, event_ids: Sequence[int] | None = None,
        after_id: int | None = None, limit: int = 500,
    ) -> list[dict]:
        """Observation-linked object crops of a generation, by event or by id page."""
        with self._connect() as conn:
            return self._classifier_crops(conn, generation, labels, event_ids, after_id, limit)

    def object_classifier_crop_page(
        self, generation: tuple[str, str], labels: Iterable[str], *, after_id: int, limit: int,
        through_id: int | None = None, scan_rows: int | None = None,
    ) -> tuple[list[dict], int, int]:
        """Read at most limit matches in a bounded rowid window. Return crops, progress and sweep end.

        Limiting only matches makes an empty page scan the entire suffix on
        every wake. Bound the rowid walk before filtering, in the same snapshot.
        """
        span = limit if scan_rows is None else scan_rows
        if limit < 1 or span < 1:
            raise ValueError("crop page size must be positive")
        with self._connect() as conn:
            conn.execute("begin")
            # Freeze the end once so busy indexing cannot starve queued rewrites.
            end = through_id
            if end is None:
                end = conn.execute("select max(id) from semantic_embeddings").fetchone()[0] or 0
            if end <= after_id:
                return [], after_id, end
            last = end
            if end > after_id + span:
                # Seek over gaps. OFFSET would walk a whole window even when
                # the first few rows already fill the inference batch.
                first = conn.execute(
                    "select min(id) from semantic_embeddings where id>? and id<=?", (after_id, end)).fetchone()[0]
                if first is None:
                    return [], end, end
                last = min(end, first + span - 1)
            crops = self._classifier_crops(conn, generation, labels, None, after_id, limit, through_id=last)
            if len(crops) == limit:
                last = int(crops[-1]["id"])  # more eligible rows may remain in this window
            return crops, last, end

    @staticmethod
    def _classifier_crops(
        conn: Any, generation: tuple[str, str], labels: Iterable[str], event_ids: Sequence[int] | None,
        after_id: int | None, limit: int, *, through_id: int | None = None,
    ) -> list[dict]:
        labels = sorted({str(label).lower() for label in labels})
        if not labels:
            return []
        # By id page, the unary + keeps SQLite on the rowid range (it stops at
        # the limit); by event, the generation/event index is the short path.
        fingerprint = "" if event_ids is not None else "+"
        where = ["e.source_kind='object_crop'", "e.observation_id!=''", _RETAINED_CROP_SQL, f"{fingerprint}e.model_fingerprint=?",
                 f"{fingerprint}e.preprocessing_fingerprint=?", f"e.object_label in ({','.join('?' * len(labels))})"]
        args: list[Any] = [*generation, *labels]
        if event_ids is not None:
            if not event_ids:
                return []
            where.append(f"e.event_id in ({','.join('?' * len(event_ids))})")
            args.extend(int(item) for item in event_ids)
        if after_id is not None:
            where.append("e.id>?")
            args.append(int(after_id))
        if through_id is not None:
            where.append("e.id<=?")
            args.append(through_id)
        sql = ("select e.id, e.event_id, e.observation_id, e.object_label, e.bbox_json, e.image_path, e.created_at, "
               "e.embedding_blob from semantic_embeddings e where " + " and ".join(where) + " order by e.id")
        if event_ids is None:
            sql += " limit ?"
            args.append(int(limit))
        return [dict(row) for row in conn.execute(sql, args)]

    def object_crop_results(
        self, observation_ids: Sequence[str], *, classifier_ids: Iterable[int] | None = None,
    ) -> dict[tuple[str, int], dict]:
        """Prior results, optionally limited to classifiers in the scoring batch."""
        if not observation_ids:
            return {}
        restriction = ""
        classes: list[int] = []
        if classifier_ids is not None:
            classes = sorted({int(item) for item in classifier_ids})
            if not classes:
                return {}
            restriction = f" and classifier_id in ({','.join('?' * len(classes))})"
        result = {}
        for start in range(0, len(observation_ids), 500):
            chunk = observation_ids[start:start + 500]
            with self._connect() as conn:
                rows = conn.execute(
                    f"select * from object_crop_classes where observation_id in ({','.join('?' * len(chunk))})"
                    + restriction, (*chunk, *classes)).fetchall()
            for row in rows:
                result[(row["observation_id"], int(row["classifier_id"]))] = dict(row)
        return result

    def object_crop_results_for_events(
        self, event_ids: Sequence[int], *, require_vector: bool = False,
    ) -> list[dict]:
        """Keep every classifier, optionally leaving missing vectors to the silent sweep."""
        guard = f" and not ({_ORPHAN_CROP_SQL})" if require_vector else ""
        result: list[dict] = []
        ids = [int(item) for item in event_ids]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            with self._connect() as conn:
                rows = conn.execute(
                    "select r.* from object_crop_classes r join scene_observations o on o.id=r.observation_id "
                    f"where o.event_id in ({','.join('?' * len(chunk))}){guard}", chunk).fetchall()
            result.extend(dict(row) for row in rows)
        return result

    def orphaned_object_crop_results(self, limit: int = 500) -> list[tuple[str, int]]:
        """Results whose crop vector of that generation is gone (retention, purge)."""
        with self._connect() as conn:
            return [(str(row[0]), int(row[1])) for row in conn.execute(
                "select r.observation_id, r.classifier_id from object_crop_classes r "
                f"where {_ORPHAN_CROP_SQL} order by r.rowid limit ?", (int(limit),))]

    def orphaned_object_crop_page(
        self, cursor: tuple[int, int] | None, *, limit: int,
    ) -> tuple[list[tuple[str, int]], tuple[int, int] | None]:
        """Check at most limit results, returning orphans and (last rowid, sweep end).

        LIMIT on missing vectors alone can probe the entire embedding archive
        just to return zero rows. Project existence instead, so even a page of
        live results advances. Each page releases its own read snapshot.
        """
        if limit < 1:
            raise ValueError("crop sweep page size must be positive")
        with self._connect() as conn:
            if cursor is None:
                conn.execute("begin")
                end = conn.execute("select max(rowid) from object_crop_classes").fetchone()[0]
                if end is None:
                    return [], None
                where, args = "r.rowid<=?", (end,)
            else:
                after, end = cursor
                where, args = "r.rowid>? and r.rowid<=?", (after, end)
            rows = conn.execute(
                f"select r.rowid, r.observation_id, r.classifier_id, {_ORPHAN_CROP_SQL} "
                f"from object_crop_classes r where {where} order by r.rowid limit ?", (*args, limit)).fetchall()
        more = (rows[-1][0], end) if len(rows) == limit and rows[-1][0] < end else None
        return [(str(oid), int(cid)) for _, oid, cid, orphan in rows if orphan], more

    def recent_object_crop_vectors(self, generation: tuple[str, str], labels: Iterable[str], limit: int) -> list[dict]:
        """Newest observation-linked crops of a generation (auto background pool)."""
        labels = sorted({str(label).lower() for label in labels})
        if not labels:
            return []
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "select e.id, e.observation_id, e.bbox_json, e.embedding_blob from semantic_embeddings e "
                "where e.source_kind='object_crop' and e.observation_id!='' and +e.model_fingerprint=? "
                f"and +e.preprocessing_fingerprint=? and e.object_label in ({','.join('?' * len(labels))}) "
                f"and {_RETAINED_CROP_SQL} "
                "order by e.id desc limit ?", (*generation, *labels, int(limit)))]

    def semantic_embedding_id_range(self, generation: tuple[str, str]) -> tuple[int, int] | None:
        """Lowest id of a generation's vectors and the newest id of any, for a
        rescore's progress (counting the crops left is too slow to poll)."""
        with self._connect() as conn:
            low = conn.execute("select min(id) from semantic_embeddings where model_fingerprint=? "
                               "and preprocessing_fingerprint=?", generation).fetchone()[0]
            high = conn.execute("select max(id) from semantic_embeddings").fetchone()[0]
        return None if low is None or high is None else (int(low), int(high))

    def object_class_named_counts(self, classifier_id: int) -> dict[str, int]:
        """Count each automatically named object once, before manual tags."""
        with self._connect() as conn:
            # Start with the indexed nonempty scores. The first and last
            # names agree iff the preferred source group has a single class.
            rows = conn.execute(
                f"""
                with names as (
                    select o.object_id,
                           coalesce(min(r.class_key) filter (where {_main_stream_sql('o')}), min(r.class_key)) first_name,
                           coalesce(max(r.class_key) filter (where {_main_stream_sql('o')}), max(r.class_key)) last_name
                    from object_crop_classes r join scene_observations o on o.id=r.observation_id
                    where r.classifier_id=:classifier and r.class_key>'' and {_display_sql('o')}
                    group by o.object_id
                )
                select n.first_name, count(*) from names n
                join scene_objects s on s.id=n.object_id
                join object_classifier_classes c on c.classifier_id=:classifier and c.key=n.first_name
                where n.first_name=n.last_name and c.archived=0
                  and {_effective_label_sql('s')} in (select lower(value) from json_each(
                      (select labels_json from object_classifiers where id=:classifier)))
                group by n.first_name
                """, {"classifier": int(classifier_id)}).fetchall()
        return {str(key): int(count) for key, count in rows}

    def object_classifier_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("select value from object_classifier_meta where key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_object_classifier_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("insert into object_classifier_meta values(?,?) on conflict(key) do update set value=excluded.value",
                         (key, value))

    def write_object_crop_results(
        self, rows: Sequence[Mapping[str, Any]], *, removed: Sequence[tuple[str, int]] = (),
        now_epoch: float | None = None, silent: bool = False, only_if_orphaned: bool = False,
    ) -> list[dict]:
        """Store crop results; bump each incident whose object classes changed.

        Recheck removal candidates against their own generation. A live
        reconciliation also removes a crop whose label is no longer eligible.

        Returns one entry per object whose class changed, with the incident,
        its camera and whether the change was published live: the incident is
        not historical, ended at most LIVE_SECONDS ago, and ``silent`` is off.
        """
        observation_ids = sorted({str(row["observation_id"]) for row in rows} | {item[0] for item in removed})
        if not observation_ids:
            return []
        now_epoch = time.time() if now_epoch is None else now_epoch
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            # The job scores with the classifiers it last loaded: one deleted
            # since then has no row left, and its results would fail the
            # foreign key and with it every other classifier's results.
            # Likewise a result on a crop whose label the classifier no longer
            # covers: the label edit removed those, and the rescore never walks
            # them again. Other results of an older revision are kept: they are
            # live news now, and the edit's rescore replaces them.
            known = {int(row[0]): {str(label).lower() for label in json.loads(row[1])}
                     for row in conn.execute("select id, labels_json from object_classifiers")}
            rows = [row for row in rows if int(row["classifier_id"]) in known and (
                row.get("object_label") is None or str(row["object_label"]).lower() in known[int(row["classifier_id"])])]
            removed = [item for item in removed if int(item[1]) in known]
            # Only a named result, written or replaced, can change an object's
            # class: an empty ("none of these") result over an empty or missing
            # one cannot. Most crops are ordinary cars, so this keeps the write
            # lock short on archive walks and rescores.
            existing: dict[tuple[str, int], str] = {}
            for start in range(0, len(observation_ids), 500):
                chunk = observation_ids[start:start + 500]
                for row in conn.execute(
                        "select observation_id, classifier_id, class_key from object_crop_classes "
                        f"where observation_id in ({','.join('?' * len(chunk))})", chunk):
                    existing[(str(row[0]), int(row[1]))] = str(row[2])
            relevant = sorted(
                {str(row["observation_id"]) for row in rows
                 if row["class_key"] or existing.get((str(row["observation_id"]), int(row["classifier_id"])))}
                | {observation_id for observation_id, classifier_id in removed
                   if existing.get((str(observation_id), int(classifier_id)))})
            objects = self._objects_of_observations(conn, relevant)
            before = self._object_classes(conn, objects)
            stamp = _now()
            for row in rows:
                conn.execute(
                    "insert into object_crop_classes(observation_id,classifier_id,class_key,embedding_created_at,"
                    "model_fingerprint,preprocessing_fingerprint,classifier_revision,scored_at,hint_class,hint_score) "
                    "values(?,?,?,?,?,?,?,?,?,?) on conflict(observation_id,classifier_id) "
                    "do update set class_key=excluded.class_key, embedding_created_at=excluded.embedding_created_at, "
                    "model_fingerprint=excluded.model_fingerprint, preprocessing_fingerprint=excluded.preprocessing_fingerprint, "
                    "classifier_revision=excluded.classifier_revision, scored_at=excluded.scored_at, "
                    "hint_class=excluded.hint_class, hint_score=excluded.hint_score",
                    (row["observation_id"], int(row["classifier_id"]), row["class_key"], row["embedding_created_at"],
                     row["model_fingerprint"], row["preprocessing_fingerprint"], int(row["classifier_revision"]), stamp,
                     row.get("hint_class", OTHER), float(row.get("hint_score", 0.0))))
            # A wake may have scored only part of an event under a new
            # model, or skipped disabled classifiers. Keep their old scores
            # until superseded or their own eligible vector actually goes away.
            for observation_id, classifier_id in removed:
                guard = _ORPHAN_CROP_SQL
                labels: tuple[str, ...] = ()
                if not only_if_orphaned:
                    labels = tuple(known[int(classifier_id)])
                    guard = f"not exists({_BACKING_CROP_SQL} and e.object_label in ({','.join('?' * len(labels))}))"
                conn.execute("delete from object_crop_classes as r where observation_id=? and classifier_id=? "
                             f"and {guard}", (observation_id, int(classifier_id), *labels))
            after = self._object_classes(conn, objects)
            changes = []
            touched: dict[str, bool] = {}
            hints_changed = bool(removed) or any(
                row["class_key"] != existing.get((str(row["observation_id"]), int(row["classifier_id"])), "")
                for row in rows
            )
            for object_id in objects:
                unchanged = before.get(object_id, {}) == after.get(object_id, {})
                if unchanged and not hints_changed:
                    continue
                place = conn.execute(
                    "select p.incident_id, o.camera_id, o.event_id, i.historical, i.start_epoch, i.end_epoch, i.state from scene_observations o "
                    "join scene_episodes p on p.id=o.episode_id join scene_incidents i on i.id=p.incident_id "
                    "where o.object_id=? order by o.captured_epoch desc limit 1", (object_id,)).fetchone()
                if place is None:
                    continue
                if unchanged:
                    # Crop hints can change even when a manual tag wins.
                    self._invalidate_scene_facets(place)
                    continue
                # An unconfirmed incident was never published: nothing to update.
                live = (not silent and not place["historical"] and place["state"] != "unconfirmed"
                        and now_epoch - float(place["end_epoch"]) <= LIVE_SECONDS)
                touched[place["incident_id"]] = touched.get(place["incident_id"], False) or live
                changes.append({"object_id": object_id, "incident_id": place["incident_id"], "camera_id": place["camera_id"],
                                "event_id": int(place["event_id"]), "live": live,
                                "before": before.get(object_id, {}), "after": after.get(object_id, {})})
            for incident_id, live in touched.items():
                self._scene_changed(conn, incident_id, notify=live)
        return changes

    @staticmethod
    def _objects_of_observations(conn, observation_ids: Sequence[str]) -> list[str]:
        objects: set[str] = set()
        for start in range(0, len(observation_ids), 500):
            chunk = list(observation_ids[start:start + 500])
            objects.update(r[0] for r in conn.execute(
                f"select distinct object_id from scene_observations where id in ({','.join('?' * len(chunk))})", chunk))
        return sorted(objects)

    def _object_classes(self, conn, object_ids: Sequence[str]) -> dict[str, dict[str, tuple[str, str]]]:
        """object id -> classifier key -> (class key, status), by the read-time rule."""
        if not object_ids:
            return {}
        # A page may contain long tracks. Keep only the IDs needed for class
        # resolution and the first shown label. Drive the join from the time
        # index so SQLite only needs to sort ties, not a page of raw payloads.
        from .scenes import _display_confidence
        grouped: dict[str, list[dict]] = {}
        labels: dict[str, str] = {}
        for chunk in batched(object_ids, 500):
            for row in conn.execute(
                    "select o.id, o.object_id, o.payload_json, s.label_override from scene_observations o "
                    f"cross join scene_objects s on s.id=o.object_id where o.object_id in ({','.join('?' * len(chunk))}) "
                    "order by o.object_id, o.captured_epoch, o.id", chunk):
                payload = json.loads(row["payload_json"])
                if _display_confidence(payload):
                    object_id = row["object_id"]
                    labels.setdefault(object_id, str(row["label_override"] or payload.get("label") or ""))
                    grouped.setdefault(object_id, []).append({"id": row["id"]})
        return self._resolve_object_classes(conn, grouped, labels)

    def _resolve_object_classes(
        self, conn, observations_by_object: Mapping[str, Sequence[Mapping[str, Any]]], labels: Mapping[str, str],
    ) -> dict[str, dict[str, tuple[str, str]]]:
        classifiers = [
            (int(row["id"]), str(row["key"]), {str(item).lower() for item in json.loads(row["labels_json"])})
            for row in conn.execute("select id, key, labels_json from object_classifiers where enabled=1")
        ]
        if not classifiers or not observations_by_object:
            return {}
        active = {(int(row[0]), str(row[1])) for row in conn.execute(
            "select classifier_id, key from object_classifier_classes where archived=0")}
        ids = [str(row["id"]) for rows in observations_by_object.values() for row in rows]
        crops: dict[str, list[tuple[int, str, bool]]] = {}
        tags: dict[str, list[tuple[int, str, str]]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for row in conn.execute(
                    f"select r.observation_id, r.classifier_id, r.class_key, {_main_stream_sql('o')} "
                    "from object_crop_classes r join scene_observations o on o.id=r.observation_id "
                    f"where r.observation_id in ({marks}) and r.class_key!=''", chunk):
                crops.setdefault(row[0], []).append((int(row[1]), str(row[2]), bool(row[3])))
            for row in conn.execute(f"select observation_id, classifier_id, class_key, created_at, id from object_classifier_samples "
                                    f"where observation_id in ({marks})", chunk):
                tags.setdefault(row[0], []).append((int(row[1]), str(row[2]), f"{row[3]}#{int(row[4]):012d}"))
        result: dict[str, dict[str, tuple[str, str]]] = {}
        for object_id, rows in observations_by_object.items():
            label = str(labels.get(object_id) or "").lower()
            for cid, classifier_key, applicable in classifiers:
                if label not in applicable:
                    continue
                object_tags = [(created, key) for row in rows for c, key, created in tags.get(str(row["id"]), []) if c == cid]
                # Retain all scores so a late main result, split or removal can
                # change the choice without rescoring. Empty results never veto a name.
                main: list[str] = []
                fallback: list[str] = []
                for row in rows:
                    for c, key, is_main in crops.get(str(row["id"]), []):
                        if c == cid:
                            (main if is_main else fallback).append(key)
                resolved = resolve_object_class(object_tags, main or fallback)
                if resolved is not None and (cid, resolved[0]) in active:
                    result.setdefault(object_id, {})[classifier_key] = resolved
        return result

    def scene_object_classifications(
        self, conn, observations_by_object: Mapping[str, Sequence[Mapping[str, Any]]], labels: Mapping[str, str],
    ) -> dict[str, list[dict]]:
        """Payload entries per object: classifier, class and status (no score)."""
        resolved = self._resolve_object_classes(conn, observations_by_object, labels)
        if not resolved:
            return {}
        names = {str(row["key"]): (str(row["name"]), str(row["noun"])) for row in conn.execute(
            "select key, name, noun from object_classifiers")}
        class_labels = {(str(row[0]), str(row[1])): str(row[2]) for row in conn.execute(
            "select k.key, c.key, c.label from object_classifier_classes c join object_classifiers k on k.id=c.classifier_id")}
        result: dict[str, list[dict]] = {}
        for object_id, by_classifier in resolved.items():
            for classifier_key, (class_key, status) in sorted(by_classifier.items()):
                name, noun = names.get(classifier_key, (classifier_key, ""))
                result.setdefault(object_id, []).append({
                    "classifier": classifier_key, "classifier_name": name, "class": class_key,
                    "label": class_labels.get((classifier_key, class_key), class_key), "noun": noun,
                    "status": status, "value": f"{classifier_key}:{class_key}",
                })
        return result

    def incident_card_classifications(self, conn, summaries: Sequence) -> dict[str, list[dict]]:
        """Use the detail view's naming rule without loading the page's detection histories."""
        observations: dict[str, list[dict]] = {}
        owner = {}
        for row in summaries:
            for object_id, observation_id in json.loads(row["classified"]):
                owner[object_id] = row["incident_id"]
                observations.setdefault(object_id, []).append({"id": observation_id})
        if not observations:
            return {}
        labels = {}
        ids = list(observations)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            labels.update(conn.execute(
                f"select s.id, {_effective_label_sql('s')} from scene_objects s "
                f"where s.id in ({','.join('?' * len(chunk))})", chunk))
        by_incident: dict[str, dict[str, dict]] = {}
        for object_id, names in self.scene_object_classifications(conn, observations, labels).items():
            unique = by_incident.setdefault(owner[object_id], {})
            for name in names:
                if name["value"] not in unique or name["status"] == "confirmed":
                    unique[name["value"]] = name
        return {key: [names[value] for value in sorted(names)] for key, names in by_incident.items()}

    def object_class_facet_values(self, conn=None, scope: str = "", args: Sequence[Any] = ()) -> list[str]:
        """Classes with a crop result or tag, as classifier:class.

        With ``scope`` (the facet query's ``episodes`` CTE) only observations of
        those episodes count. A facet is a crop-level hint: an object whose
        crops disagree is not counted by the filter, so a value can match none.
        """
        if scope:
            # Probe each active class, skipping the many unclassified crops.
            # Match on rowid within this statement so both observation lookups
            # use covering indexes. Reading id by episode from the table would
            # fetch the large observation rows twice for the entire window.
            # Try recent crops first, then manual tags. The reverse index
            # walks usually find today's matches early. LIMIT -1 preserves
            # that order through the join without excluding older evidence.
            sql = (scope + """
                select distinct k.key||':'||c.key
                from object_classifier_classes c join object_classifiers k on k.id=c.classifier_id
                where k.enabled=1 and c.archived=0 and c.key!='' and exists(select 1 from episodes)
                and exists (
                    select 1 from (
                        select observation_id from (
                            select observation_id from object_crop_classes
                            where classifier_id=k.id and class_key=c.key order by rowid desc limit -1
                        )
                        union all
                        select observation_id from (
                            select observation_id from object_classifier_samples
                            where classifier_id=k.id and class_key=c.key order by created_at desc limit -1
                        )
                    ) x cross join scene_observations o on o.id=x.observation_id
                    where o.rowid in (
                        select w.rowid from episodes p cross join scene_observations w on w.episode_id=p.id
                    )
                ) order by 1
            """)
            return [row[0] for row in conn.execute(sql, list(args))]
        with self._connect() as own:
            # One indexed probe per class instead of a walk over every result.
            return [row[0] for row in own.execute(
                "select k.key||':'||c.key from object_classifier_classes c join object_classifiers k on k.id=c.classifier_id "
                "where k.enabled=1 and c.archived=0 and (exists(select 1 from object_crop_classes r where r.classifier_id=k.id "
                "and r.class_key=c.key) or exists(select 1 from object_classifier_samples t where t.classifier_id=k.id "
                "and t.class_key=c.key)) order by 1")]
