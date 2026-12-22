"""Durable scene membership. Alert policy never decides what was observed.

All writes share the event transaction. Observations are append-only; object
associations and operator corrections are revisioned projections of that evidence.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import time
import uuid
from copy import deepcopy
from functools import wraps
from typing import NamedTuple
from datetime import datetime, timezone
from .scene_alert_policy import visible_decision
from .incident_priority import LEVELS as PRIORITY_LEVELS, activity_and_candidates, priority_fields
from .scene_association import (
    LIVE_CLOCK_SOURCES,
    OTHER_REACH_SECONDS as JOIN_REACH_SECONDS,
    OFF_TRACK as ASSIGNMENT_OFF_TRACK,
    REFUSALS as JOIN_REFUSALS,
    SAME_INSTANT as ASSIGNMENT_SAME_INSTANT,
    Sighting,
    assignment_verdict,
    association_barrier as _association_barrier,
    recording_gap_ends,
    recording_span,
    audit_subjects,
    FINISHED_TRACKING,
    box_between as _box_between,
    clock_class,
    join_verdict,
    kin as _kin,
    normalized_box as _normalized_box,
    overlap as _overlap,
    place as _place,
    same_frame_evidence,
    single as _single,
    tracked as _tracked,
    tracking_pass as _tracking_pass,
    untrusted_live,
)
from ..database_polling import polling_connection
from ..incident_utils import display_confidence as _display_confidence, incident_subject, portable_media_path
from ..main_database import create_index_logged
from ..perf_samples import ACQUISITION_PROFILE_FIELDS, SCENE_WORK_FIELDS
from ..scene_identity import observation_identity
from ..motion_topics import DOORBELL_TOPIC, SPEECH_TOPIC
from ..scene_zone_admission import (
    DOORBELL_INCIDENT_REASONS,
    MOTION_INCIDENT_REASONS,
    SPEECH_INCIDENT_REASONS,
    UNCLASSIFIED_INCIDENT_REASONS,
    combined_incident_kind,
)

LOGGER = logging.getLogger(__name__)

# Inclusive timings: projection and sample loading can run inside ingestion.
SCENE_PROFILE_FIELDS = (
    "scene_ingest_ms", "scene_ingest_sql_ms", "scene_project_ms", "scene_project_sql_ms",
    "sample_load_ms", "sample_load_sql_ms", "loaded_samples_count", "alert_refresh_ms", *SCENE_WORK_FIELDS,
)
SCENE_INGEST_PROFILE_FIELDS = SCENE_PROFILE_FIELDS + ACQUISITION_PROFILE_FIELDS


def timed_scene_phase(field, sql_field=None):
    def decorate(method):
        @wraps(method)
        def measured(self, conn, *args, **kwargs):
            # Alert refresh also accepts a plain sqlite3 connection.
            if not hasattr(conn, "time_phase"):
                return method(self, conn, *args, **kwargs)
            with conn.time_phase(field, sql_field=sql_field):
                return method(self, conn, *args, **kwargs)

        return measured
    return decorate


# Each camera episode's recorded analysis is recomputed from all of its
# observations, so one episode is bounded. Longer activity continues the same
# incident in a new episode.
MAX_SCENE_EPISODE_SECONDS = 900.0
# Fixed schema predicate shared with the context lookup. Long episodes can
# exist after projection updates the bounds of an existing episode.
CONTEXT_SPAN_SECONDS = 900
LONG_CONTEXT_EPISODE = f"last_activity_epoch - start_epoch > {CONTEXT_SPAN_SECONDS}"
# SQLite also accepts legacy text and blobs in REAL columns. These compare
# above a numeric cutoff even when subtraction would coerce them to zero.
_EXTENDED_ACTIVITY = f"({LONG_CONTEXT_EPISODE} or typeof(last_activity_epoch) not in ('integer','real'))"
SCENE_NOTIFICATION_CACHE_MAX_BYTES = 16 * 1024 * 1024
_NOTIFICATION_READ_BATCH = 4
_ACTIVITY_PAGE_SIZE = 500


# Card cover choices kept in memory, one per incident listed recently.
_CARD_COVER_CACHE_ENTRIES = 4000

# Live acquisition can precede activity attribution. The observation's
# stationary decision survives later cover changes. Other alert rejections
# (e.g. motion correlation) do not make a detection a bystander.
_INCIDENT_SUBJECT_SQL = (
    "(coalesce(json_extract(o.payload_json,'$.incident_eligible'),1)!=0 and "
    "coalesce(json_extract(o.payload_json,'$.activity_role'),'')!='scene_context' and "
    "coalesce(json_extract(o.payload_json,'$.cover_scene_context'),0)=0 and "
    "not exists(select 1 from scene_observation_decisions d "
    "where d.observation_id=o.id and json_extract(d.payload_json,'$.eligible')=0 "
    "and exists(select 1 from json_each(d.payload_json,'$.reasons') "
    "where value='stationary_scene_context')))"
)

# display_confidence as SQL, for bounded card/label queries before loading payloads.
_DISPLAY_CONFIDENCE_SQL = (
    "coalesce(json_extract(o.payload_json,'$.confidence_eligible'),1)!=0 and "
    "(json_extract(o.payload_json,'$.confidence_threshold') is null or "
    "cast(json_extract(o.payload_json,'$.confidence') as real)>="
    "cast(json_extract(o.payload_json,'$.confidence_threshold') as real))"
)


def _sql_strings(values) -> str:
    return ",".join("'" + value.replace("'", "''") + "'" for value in sorted(values))


# scene_zone_admission.incident_kind as SQL, over a decision row ``d``.
_DECISION_KIND_SQL = (
    f"(case when d.reason in ({_sql_strings(UNCLASSIFIED_INCIDENT_REASONS)}) then null "
    f"when d.reason in ({_sql_strings(MOTION_INCIDENT_REASONS)}) then 'motion' "
    f"when d.reason in ({_sql_strings(SPEECH_INCIDENT_REASONS)}) then 'speech' "
    f"when d.reason in ({_sql_strings(DOORBELL_INCIDENT_REASONS)}) then "
    "case when json_array_length(coalesce(json_extract(d.evidence_json,'$.supporting_observation_ids'),'[]'))>0 "
    "then 'object' else 'doorbell' end "
    "else 'object' end)"
)

# The supported establishment decisions of incident ``i``.
_INCIDENT_SUPPORTED_SQL = (
    "select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
    "join scene_event_establishment x on x.event_id=m.event_id "
    "join scene_activity_decisions d on d.id=x.decision_id "
    "where p.incident_id=i.id and d.verdict='supported'"
)


def _summary_key(item):
    """What the summary calls an object: its first object class ("FedEx vehicle"), else its label."""
    for classification in item.get("classifications") or ():
        return " ".join(part for part in (classification["label"], classification.get("noun") or "") if part)
    return item["label"]


def _incident_display_summary(objects):
    names = []
    for key in sorted({_summary_key(item) for item in objects if item["label"] != "face"}):
        possible = all(item["certainty"] == "possible" for item in objects if _summary_key(item) == key)
        names.append(("possible " if possible else "") + key.replace("_", " "))
    if not names:
        return "Activity observed"
    text = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
    return text[:1].upper() + text[1:] + " observed"



# Moving a duplicate subject onto the retained one. Both filter on an object
# id; without idx_appearance_scene_object (appearance_index) and
# scene_track_alias_object they scanned whole tables, and the embeddings scan
# held the main write lock for 3-4 s per subject join in production.
JOIN_SUBJECT_ALIASES_SQL = "update scene_track_aliases set object_id=? where object_id=?"
JOIN_SUBJECT_EMBEDDINGS_SQL = "update appearance_embeddings set scene_object_id=? where scene_object_id=?"
# The demoted keys a subject holds a sighting of (scene_observation_object,
# then the markers' primary key).
JOIN_SUBJECT_DEMOTED_KEYS_SQL = (
    "select distinct o.episode_id,o.track_key from scene_observations o join scene_demoted_track_keys d "
    "on d.episode_id=o.episode_id and d.track_key=o.track_key where o.object_id=?"
)
# How many subjects hold each key's sightings in one episode: one statement
# per episode on scene_observation_episode, not one per key.
KEY_SUBJECTS_SQL = (
    "select json_group_array(json_array(track_key,n,subject)) from ("
    "select track_key,count(distinct object_id) n,min(object_id) subject from scene_observations "
    "where episode_id=? and track_key in (select value from json_each(?)) group by track_key)"
)
# After a join, the classifiers the retained subject has a tag for
# (scene_observation_object, object_classifier_samples_observation).
UNITED_MARKS_TAGGED_SQL = (
    "delete from object_classifier_ignored where object_id=? and classifier_id in "
    "(select s.classifier_id from object_classifier_samples s join scene_observations o on o.id=s.observation_id "
    "where o.object_id=?)"
)
# The drain's next queued event, passing over those whose incident just failed.
ALERT_DRAIN_NEXT_SQL = ("select d.event_id from scene_alert_dirty_events d "
                        "where d.event_id not in (select value from json_each(?))")
ALERT_DRAIN_RETRY_SECONDS = 300
ALERT_DRAIN_LOG_SECONDS = 60.0
# The subject repair's status fields (scene_repair.py keeps them).
REPAIR_COUNTERS = (
    "repair_applied", "repair_moved_sightings", "repair_new_subjects", "repair_unplaced_sightings",
    "repair_guard_retries", "repair_given_up", "repair_pinned_decisions", "repair_errors",
    "repair_dropped_events", "repair_capped_events", "repair_rounds_max", "repair_wait_expired", "repair_too_large",
)
REPAIR_GAUGES = ("repair_jobs_queued", "repair_jobs_given_up", "repair_oldest_queued_seconds", "alert_dirty_events")
# The repair worker's settings: the off switch (1 on, 0 off) and the size cap.
REPAIR_SETTINGS = ("repair_enabled", "repair_max_sightings")
# Queued events of one incident, for the drain and operator corrections.
INCIDENT_DIRTY_EVENTS_SQL = (
    "select d.event_id from scene_alert_dirty_events d join scene_event_membership m on m.event_id=d.event_id "
    "join scene_episodes p on p.id=m.episode_id where p.incident_id=? order by d.event_id"
)
# The join check reads each subject where the other was seen too. Both seek
# scene_observation_object: comparing every sighting of one subject with every
# sighting of the other grew with the product of two tracks' lengths.
JOIN_SUBJECT_SPAN_SQL = (
    "select (select min(captured_epoch) from scene_observations where object_id=?),"
    "(select max(captured_epoch) from scene_observations where object_id=?)"
)
JOIN_SUBJECT_SIGHTINGS_SQL = (
    "select id,object_id,camera_id,captured_epoch,track_key,payload_json from scene_observations "
    "where object_id=? and captured_epoch between ? and ?"
)
# Whether a subject holds a sighting that is not on the live stream's clock: a
# live-only subject is judged against a live sighting in the live stream's own
# frame, whatever that frame's geometry.
SUBJECT_NOT_LIVE_SQL = (
    "select 1 from scene_observations where object_id=? "
    "and coalesce(json_extract(payload_json,'$.frame_source'),'') not in (%s) limit 1"
    % ",".join("'%s'" % source for source in sorted(LIVE_CLOCK_SOURCES))
)
# A refused pair is proposed again on every replay of its event, so refusals
# are also counted once a pair and reason. The memory of pairs is bounded:
# when full it starts again, and later pairs may be counted a second time.
JOIN_REFUSED_PAIRS_MAX = 4096
# A single new sighting is refused a subject for its place only (two places at
# one instant, or off the subject's track), also a locked subject's: a lock
# does not refuse it.
ASSIGNMENT_REFUSALS = (ASSIGNMENT_SAME_INSTANT, ASSIGNMENT_OFF_TRACK)

def filter_values(value):
    """The values of a multi-value filter: comma separated, any of them matches.

    Inside a value a comma is written %2C and a percent sign %25. A value sent
    whole and unescaped by an older caller (a zone named "Driveway, left") is
    kept as a candidate too, so it still matches exactly.
    """
    raw=str(value or "").strip()
    pieces=[part.strip() for part in raw.split(",") if part.strip()]
    parts=[part.replace("%2C",",").replace("%25","%") for part in pieces]
    escaped="%2C" in raw or "%25" in raw
    # Unescaped with a comma, or one value whose text only looks escaped.
    if (len(parts)>1 and not escaped) or (len(parts)==1 and escaped):
        parts.append(raw)
    return list(dict.fromkeys(parts))


class SceneConflict(ValueError):
    """A correction was based on an obsolete incident revision."""


class AlertRefresh(NamedTuple):
    """One event's refreshed alert state."""

    changed: bool  # whether its stored alert decision changed
    decision: dict  # the stored alert decision, parsed
    outcomes: dict  # each notifying outcome -> the (subject, explicit) pairs behind it


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _epoch(value, fallback=0.0):
    try:
        result = float(value) if isinstance(value, (float, int)) else datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        return result if math.isfinite(result) else fallback
    except (ValueError, TypeError, OverflowError):
        return fallback


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _objects(raw):
    try:
        value = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _card_cover_objects(raw):
    """Labeled boxes for compact thumbs. Keeps the list card payload small."""
    cover = []
    for item in _objects(raw):
        label = item.get("label")
        box = item.get("box")
        if not label or not isinstance(box, dict) or not _display_confidence(item):
            continue
        try:
            coords = [float(box[key]) for key in ("x1", "y1", "x2", "y2")]
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in coords) or coords[2] <= coords[0] or coords[3] <= coords[1]:
            continue
        entry = {
            "label": label,
            "box": {"x1": coords[0], "y1": coords[1], "x2": coords[2], "y2": coords[3]},
        }
        for key in (
            "confidence",
            "zones",
            "detection_frame_width",
            "detection_frame_height",
            "incident_eligible",
            "track_id",
            "snapshot_visible",
        ):
            if key in item:
                entry[key] = item[key]
        cover.append(entry)
    return cover


def _scene_pixels(item):
    return int(item.get("detection_frame_width") or 0) * int(
        item.get("detection_frame_height") or 0
    )


class _PictureEvidence(NamedTuple):
    shown: bool
    shows_subject: bool
    pixels: int

    @property
    def needs_recorded_size(self):
        return self.shown and not self.pixels


def _picture_evidence(representative):
    # Only detections a viewer sees on the event's own picture contribute to
    # its resolution and subject. Off-cover and below-threshold ones draw nothing.
    if representative is None or not representative["snapshot_path"]:
        return _PictureEvidence(False, False, 0)
    shown = [
        item for item in _objects(representative["objects_json"])
        if item.get("label") and item.get("snapshot_visible") is not False and _display_confidence(item)
    ]
    return _PictureEvidence(bool(shown), any(incident_subject(item) for item in shown),
                            max((_scene_pixels(item) for item in shown), default=0))


def _scene_observation_cover(picture, available, recorded_pixels):
    """Return the canonical retained-observation cover, if it outranks the event."""
    # An image of the incident's subject outranks a larger one of a bystander.
    cover, evidence = max(
        available,
        key=lambda pair: (pair[0]["cover_subject"], _scene_pixels(pair[1]), float(pair[1].get("confidence") or 0)),
    )
    # A recorded main-stream observation larger than any retained image means
    # the picture was promoted to that stream, unless the picture's own
    # detections give its size and it is smaller (a picture kept over an
    # empty refinement frame).
    promoted_cover = picture.needs_recorded_size and recorded_pixels > _scene_pixels(evidence)
    # The event picture may have no corresponding retained row. Compare
    # subject presence in both directions before comparing resolution.
    if picture.shown:
        retained_subject = bool(cover["cover_subject"])
        if picture.shows_subject and not retained_subject:
            return None
        if picture.shows_subject == retained_subject and (promoted_cover or _scene_pixels(evidence) <= picture.pixels):
            return None
    return {
        "row": cover,
        "objects": [
            {**deepcopy(item), "snapshot_visible": True}
            for row, item in available
            if row["snapshot_path"] == cover["snapshot_path"]
        ],
    }


# A visible interval is a run of one object's observations on one camera
# episode. Sampling is sparse, so a longer silence starts a new interval rather
# than drawing presence nobody observed. Consecutive boxes that barely move are
# a stationary stretch of the same interval.
VISIBLE_INTERVAL_MAX_GAP_SECONDS = 60.0
STATIONARY_BOX_OVERLAP = 0.7

# Evidence continues a subject already in its camera episode when the subject
# was in the same place at that time. Sightings this close on either side are
# direct evidence; between two of them the subject's place is interpolated.
SUBJECT_MATCH_OVERLAP = 0.65
SUBJECT_DIRECT_SECONDS = 2.0
SUBJECT_SAME_FRAME_SECONDS = 0.01
# With ``entity_relink_joins_objects`` tracking stamps ``reid_relink`` on a
# tracklet that ReID recognised as an earlier track of its pass. The incident
# lists the two as one only while the earlier object was seen nowhere after
# that track ended, give or take a later sample this close beside its last box.
RELINK_SAMPLE_SECONDS = 1.0
# A subject hidden for a few seconds is expected further along its own path:
# where its recent speed would have carried it, at a comparable size, give or
# take a share of the distance covered and of the box's shorter side. A
# subject that barely moved is so expected where it was, not beside it.
SUBJECT_PATH_SECONDS = 5.0
SUBJECT_PATH_DRIFT = 0.5
SUBJECT_PATH_SLACK = 0.25
SUBJECT_PATH_AREA_RATIO = 1 / 3
# Across a longer silence, up to the incident's quiet window, only a subject
# that was at rest where the evidence now appears is continued, and only by
# evidence that is at rest there too. Moving subjects end and begin at doors
# and frame edges, where a place proves nothing: someone leaving where
# another stood is not the one who stood. New moving evidence is judged so
# within a few hidden seconds; past them, a new subject joins the one that
# rested there once it has itself stayed put for a moment.
SUBJECT_REST_SECONDS = 45.0
# A new subject that joins the one at rest stays within this overlap of where
# it began; the subject at rest, seen meanwhile below this other one, was
# somewhere else.
SUBJECT_SETTLED_OVERLAP = 0.5
SUBJECT_ELSEWHERE_OVERLAP = 0.3
# A dense track explains another subject's sightings when each one lies on the
# track: tracked sightings close on both sides (vehicles move further between
# samples), or one close side at the track's ends, with the box where the
# track was. In the tracking frames around each sighting no other detection
# of that label may be near the track: two objects there would be detected
# twice. Only sightings timed by the main recording qualify; live sightings
# carry the live stream's clock.
EXPLAINED_VEHICLE_SECONDS = 0.6
EXPLAINED_OTHER_SECONDS = 1.0
EXPLAINED_END_SECONDS = 0.3
EXPLAINED_AREA_RATIO = 0.6
EXPLAINED_CENTRE_SHORT_SIDE = 0.25
EXPLAINED_RIVAL_OVERLAP = 0.3
EXPLAINED_VEHICLE_LABELS = frozenset({"car", "truck", "bus", "motorcycle", "bicycle", "vehicle"})
EXPLAINED_MAIN_SOURCES = frozenset({"recorded_main", "tracking"})
# The live stream drives alerts; the main recording is the incident's record
# of what was where. A subject seen only by the live stream is left out of the
# incident's subject list while the main recording shows an object of that
# label within this long of each of its sightings. One the main recording
# does not cover stays listed, so nothing an alert saw disappears.
LIVE_SOURCES = frozenset({"live_fast_path", "live_discovery"})
LIVE_COVER_SECONDS = 1.0
# Where the main recording must show it: the live box near a main box of
# that subject within LIVE_COVER_SECONDS (the streams' clocks differ by a few
# tenths of a second, so the object may have moved): overlapping, or centres
# within this many box widths across and box heights up or down.
LIVE_NEAR_SIDES = 1.0
# Speed is read from two of the subject's own sightings at least this far
# apart; rest also from the furthest one within the longer span.
SUBJECT_HISTORY_MIN_SECONDS = 1.0
SUBJECT_HISTORY_MAX_SECONDS = 10.0


def _box_moved_on(edge, older, travelled):
    """``edge`` carried on at the speed it had since ``older``, or None once out of frame.

    ``travelled`` is the time since ``edge`` as a multiple of the time between
    the two sightings; negative runs the path backwards. The size is kept.
    """
    try:
        last, first = _normalized_box(edge), _normalized_box(older)
    except (KeyError, TypeError, ValueError):
        return None
    dx = ((last[0] + last[2]) - (first[0] + first[2])) / 2 * travelled
    dy = ((last[1] + last[3]) - (first[1] + first[3])) / 2 * travelled
    x1, y1, x2, y2 = last[0] + dx, last[1] + dy, last[2] + dx, last[3] + dy
    if not (0 <= (x1 + x2) / 2 <= 1 and 0 <= (y1 + y2) / 2 <= 1):
        return None
    return {"box": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}}


def _near_expected(item, edge, expected):
    """Whether ``item`` is where ``expected`` puts the subject last sighted at ``edge``."""
    if _overlap(item, expected) >= SUBJECT_MATCH_OVERLAP:
        return True
    try:
        w = float(item.get("detection_frame_width") or 1) or 1.0
        h = float(item.get("detection_frame_height") or 1) or 1.0
        found, left, due = ([n * s for n, s in zip(_normalized_box(box), (w, h, w, h))]
                            for box in (item, edge, expected))
    except (KeyError, TypeError, ValueError):
        return False
    if any(box[2] <= box[0] or box[3] <= box[1] for box in (found, due)):
        return False
    areas = sorted((box[2] - box[0]) * (box[3] - box[1]) for box in (found, due))
    if areas[0] / areas[1] < SUBJECT_PATH_AREA_RATIO:
        return False

    def apart(a, b):
        return math.hypot((a[0] + a[2] - b[0] - b[2]) / 2, (a[1] + a[3] - b[1] - b[3]) / 2)

    slack = SUBJECT_PATH_SLACK * min(due[2] - due[0], due[3] - due[1])
    return apart(found, due) <= SUBJECT_PATH_DRIFT * apart(left, due) + slack


def _visible_state(previous, item):
    # The activity attribution already decided whether this sighting was
    # active or stationary scene context; geometry only fills in when it
    # did not (legacy or indeterminate evidence).
    role = item.get("activity_role")
    if role == "scene_context":
        return "stationary"
    if role == "active":
        return "moving"
    if previous.get("box") and item.get("box") and _overlap(previous, item) >= STATIONARY_BOX_OVERLAP:
        return "stationary"
    return "moving"


def _scene_visible_intervals(evidence):
    """Return per-camera visible intervals for one object.

    ``evidence`` is ``[(episode_id, observation)]`` in capture order; each
    observation carries ``id``, ``camera_id``, ``captured_at`` and optionally
    ``box``/``zones``. States: ``moving``, ``stationary``, or ``observed`` for a
    single sighting whose motion cannot be judged.
    """
    runs = {}
    for episode_id, observation in evidence:
        runs.setdefault((observation["camera_id"], episode_id), []).append(observation)
    intervals = []
    for (camera_id, episode_id), items in runs.items():
        current = None
        for previous, item in zip([None, *items], items):
            epoch = _epoch(item["captured_at"])
            if previous is None or epoch - _epoch(previous["captured_at"]) > VISIBLE_INTERVAL_MAX_GAP_SECONDS:
                # A lone sighting is "observed" unless its attribution already
                # says it was moving or stationary, so an arrival stays visible.
                first_state = {"active": "moving", "scene_context": "stationary"}.get(item.get("activity_role"), "observed")
                current = {"camera_id": camera_id, "episode_id": episode_id, "start_at": item["captured_at"],
                           "end_at": item["captured_at"], "state": first_state, "observation_id": item["id"],
                           "last_observation_id": item["id"], "observation_count": 1, "zones": list(item.get("zones") or [])}
                intervals.append(current)
                continue
            state = _visible_state(previous, item)
            if current["state"] not in {"observed", state}:
                # The state changed: the new stretch continues from the last
                # shared sighting, so the bar has no hole between them.
                current = {"camera_id": camera_id, "episode_id": episode_id, "start_at": previous["captured_at"],
                           "end_at": previous["captured_at"], "state": state, "observation_id": previous["id"],
                           "last_observation_id": previous["id"], "observation_count": 1, "zones": list(previous.get("zones") or [])}
                intervals.append(current)
            current.update(state=state, end_at=item["captured_at"], last_observation_id=item["id"],
                           observation_count=current["observation_count"] + 1)
            current["zones"].extend(zone for zone in item.get("zones") or [] if zone not in current["zones"])
    intervals.sort(key=lambda interval: (_epoch(interval["start_at"]), interval["camera_id"]))
    return intervals


# An alert refresh reads and writes all its events with one statement each,
# the events passed as a JSON array (:events), and reads each result as one
# JSON row. The writer holds the events lock throughout, and every statement
# and every row hands the interpreter lock over; with other Python threads
# busy, each handover can wait several milliseconds.
ALERT_EVENTS = "(select value from json_each(:events))"
REBUILD_ALERT_ENTRIES_SQL = """
    insert into scene_alert_entries
    with policy as (
        select o.event_id,o.object_id,o.captured_epoch epoch,coalesce(o.object_index,2147483647) position,
               o.id observation_id,d.id decision_id,d.rowid decision_rowid,d.source,d.payload_json,
               json_remove(d.payload_json,'$.label') outcome,
               max(d.source='explicit') over (partition by o.event_id,o.object_id) has_explicit
        from scene_observation_decisions d join scene_observations o on o.id=d.observation_id
        where o.event_id in """ + ALERT_EVENTS + """),
    kept as (
        select *,
               row_number() over (partition by event_id,object_id,outcome
                   order by epoch,position,observation_id,decision_rowid) earliest,
               row_number() over (partition by event_id,object_id,outcome
                   order by epoch desc,position desc,observation_id desc,decision_rowid desc) latest
        from policy
        where source='explicit' or not has_explicit)
    select f.event_id,f.object_id,f.outcome,f.source='explicit',
           f.epoch,f.position,f.observation_id,f.decision_id,
           l.epoch,l.position,l.observation_id,l.decision_id,l.payload_json
    from kept f join kept l on l.event_id=f.event_id and l.object_id=f.object_id and l.outcome=f.outcome and l.latest=1
    where f.earliest=1"""
# Each event's alerts in order: positioned at their first observation.
ALERT_ENTRIES_SQL = (
    "select json_group_array(json_array(event_id,rank,object_id,last_observation,outcome,explicit,payload_json)) "
    "from (select e.event_id,e.object_id,e.last_observation,e.outcome,e.explicit,e.payload_json,"
    "row_number() over (partition by e.event_id order by e.first_epoch,e.first_index,e.first_observation,d.rowid) rank "
    "from scene_alert_entries e join scene_observation_decisions d on d.id=e.first_decision "
    "where e.event_id in " + ALERT_EVENTS + ")"
)
ALERT_RETROSPECTIVE_EVENTS_SQL = (
    "select json_group_array(e.value) from json_each(:events) e where exists("
    "select 1 from scene_observations o join scene_observation_decisions d on d.observation_id=o.id "
    "join scene_retrospective_decisions r on r.decision_id=d.id where o.event_id=e.value)"
)
# Every (event, subject, source class, outcome) with a decision that is not
# retrospective: an alert without one was reached only after the fact.
ALERT_LIVE_OUTCOMES_SQL = (
    "select json_group_array(json_array(event_id,object_id,explicit,outcome)) from ("
    "select distinct o.event_id,o.object_id,d.source='explicit' explicit,json_remove(d.payload_json,'$.label') outcome "
    "from scene_observations o join scene_observation_decisions d on d.observation_id=o.id "
    "where o.event_id in " + ALERT_EVENTS + " "
    "and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id))"
)
# Only live legacy decisions compete when every explicit decision for
# this subject came from retrospective analysis. At the newest instant,
# any visible sighting wins. IDs make equal visibility deterministic.
LIVE_SUPERSEDED_EVENTS_SQL = (
    "with explicit_subjects as ("
    "select xo.event_id,xo.object_id,max(r.decision_id is null) live "
    "from scene_observation_decisions x join scene_observations xo on xo.id=x.observation_id "
    "left join scene_retrospective_decisions r on r.decision_id=x.id "
    "where xo.event_id in " + ALERT_EVENTS + " and x.source='explicit' group by xo.event_id,xo.object_id), "
    "superseded as ("
    "select o.event_id,o.object_id,d.payload_json,o.id observation_id,o.captured_epoch last_epoch,"
    "json_remove(d.payload_json,'$.label') outcome,"
    "row_number() over (partition by o.event_id,o.object_id,json_remove(d.payload_json,'$.label') "
    "order by o.captured_epoch desc,(" + _DISPLAY_CONFIDENCE_SQL + ") desc,o.id,d.id) latest "
    "from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
    "join explicit_subjects e on e.event_id=o.event_id and e.object_id=o.object_id and e.live=0 "
    "where o.event_id in " + ALERT_EVENTS + " and d.source!='explicit' "
    "and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id)) "
    "select json_group_array(json_array(event_id,rank,object_id,payload_json,observation_id,outcome)) from ("
    "select *,row_number() over (partition by event_id order by object_id,last_epoch,outcome) rank from superseded where latest=1)"
)



def _rebuild_alert_entries(conn, events):
    """Rebuild the alert entries of the events in the JSON array ``events``."""
    conn.execute("delete from scene_alert_entries where event_id in " + ALERT_EVENTS, {"events": events})
    conn.execute(REBUILD_ALERT_ENTRIES_SQL, {"events": events})


def _live_near(live, main):
    """Whether a live sighting's box is near a main-recording box of the same object."""
    if live.get("frame_geometry_trusted") is False:
        return False
    try:
        a, b = _normalized_box(live), _normalized_box(main)
    except (KeyError, TypeError, ValueError):
        return False
    if _overlap(live, main) > 0:
        return True
    # A person beside another is another person: only overlapping boxes count.
    if live.get("label") not in EXPLAINED_VEHICLE_LABELS:
        return False
    # A vehicle moves further in the streams' clock difference: within a
    # box's width across and its height up or down.
    dx = abs((a[0] + a[2] - b[0] - b[2]) / 2)
    dy = abs((a[1] + a[3] - b[1] - b[3]) / 2)
    return (dx <= LIVE_NEAR_SIDES * max(a[2] - a[0], b[2] - b[0])
            and dy <= LIVE_NEAR_SIDES * max(a[3] - a[1], b[3] - b[1]))


def _matches_event_crop(item, cover):
    """Reject a reused detection slot while allowing cover promotion to move its box."""
    if item.get("track_id") is not None and cover.get("track_id") is not None:
        if str(item["track_id"]) != str(cover["track_id"]):
            return False
    if cover.get("snapshot_presentation_only") or cover.get("snapshot_source") in ("best_cover", "object_tracking"):
        return True
    return _overlap(item, cover) >= 0.95


def _without_covered_live_subjects(subjects, protected):
    """Leave out subjects only the live stream saw, where the main recording shows them.

    A live sighting is covered by a listed subject of the same label on the
    same camera with a main-recording sighting within LIVE_COVER_SECONDS whose
    box is near it. A subject is left out only when every one of its
    sightings is covered. Returns the subjects to list and the ones left out,
    each with ``covered_by``: the subject covering most of its sightings. The
    sightings stay stored and alert decisions keep naming them.
    """
    def epoch(observation):
        return _epoch(observation["captured_at"])

    main = {}
    for subject in subjects:
        for observation in subject["observations"]:
            if observation.get("frame_source") in EXPLAINED_MAIN_SOURCES:
                main.setdefault((subject["label"], observation["camera_id"]), []).append(
                    (epoch(observation), subject["id"], observation))
    for entries in main.values():
        entries.sort(key=lambda entry: entry[0])
    times = {key: [entry[0] for entry in entries] for key, entries in main.items()}
    kept, covered = [], []
    for subject in subjects:
        observations = subject["observations"]
        if (not observations or subject["id"] in protected
                or any(observation.get("frame_source") not in LIVE_SOURCES for observation in observations)):
            kept.append(subject)
            continue
        votes = {}
        for observation in observations:
            key = (subject["label"], observation["camera_id"])
            entries = main.get(key, [])
            at = epoch(observation)
            start = bisect.bisect_left(times.get(key, []), at - LIVE_COVER_SECONDS)
            near = {owner for when, owner, other in entries[start:]
                    if when <= at + LIVE_COVER_SECONDS and owner != subject["id"] and _live_near(observation, other)}
            if not near:
                votes = None
                break
            for owner in near:
                votes[owner] = votes.get(owner, 0) + 1
        if not votes:
            kept.append(subject)
            continue
        covered.append({**subject, "covered_by": max(sorted(votes), key=lambda owner: votes[owner])})
    return kept, covered

def _with_appearance_joins(grouped, stored, protected):
    """List a tracklet that ReID recognised after a gap as the earlier object.

    ``grouped`` maps stored subject ids to the listed subjects, their visible
    observations in time order. ``stored`` maps every stored subject id of
    the incident to all its ``(epoch, payload)`` sightings in time order,
    hidden ones included: position evidence the list does not show still
    counts. Decided on read from what is stored now, so evidence that arrives
    later changes it at once and nothing needs undoing. A subject follows its
    link only when its own first stored sighting carries ``reid_relink`` (no
    position evidence placed it), names one other subject of the same
    tracking pass and label, neither is corrected by an operator, and the
    earlier object was not seen after that track ended, bar a sample within
    RELINK_SAMPLE_SECONDS beside its last box, nor after the tracklet began.
    A joined subject keeps each stored part in ``_parts`` so that its visible
    intervals do not bridge the gap. Returns the subjects to list and the
    joined ids.
    """
    owners, claims = {}, {}
    for subject_id, sightings in stored.items():
        for _, payload in sightings:
            if payload.get("scene_track_key"):
                owners.setdefault(str(payload["scene_track_key"]), set()).add(subject_id)
            if isinstance(payload.get("reid_relink"), dict):
                # Two subjects recognised as one earlier track: neither may claim it.
                claims.setdefault(str(payload["reid_relink"].get("track_key") or ""), set()).add(subject_id)
    candidates = sorted(
        (sightings[0][0], subject_id) for subject_id, sightings in stored.items()
        if subject_id in grouped and grouped[subject_id]["observations"]
        and isinstance(sightings[0][1].get("reid_relink"), dict)
        and subject_id not in protected)
    joined, evidence = {}, {subject_id: list(sightings) for subject_id, sightings in stored.items()}

    def root(subject_id):
        while subject_id in joined:
            subject_id = joined[subject_id]
        return subject_id

    for start, subject_id in candidates:
        subject = grouped[subject_id]
        first = stored[subject_id][0][1]
        relink = first["reid_relink"]
        key, source_key = str(first.get("scene_track_key") or ""), str(relink.get("track_key") or "")
        if (not key.startswith("tracking:") or not source_key.startswith("tracking:") or key == source_key
                or key.rsplit(":", 1)[0] != source_key.rsplit(":", 1)[0]):
            continue
        targets = {root(owner) for owner in owners.get(source_key, ())} - {subject_id}
        if len(targets) != 1 or next(iter(targets)) not in grouped or claims.get(source_key) != {subject_id}:
            continue
        target_id = next(iter(targets))
        target = grouped[target_id]
        if target_id in protected or target["label"] != subject["label"]:
            continue
        track = [(at, payload) for at, payload in evidence[target_id] if payload.get("scene_track_key") == source_key]
        if not track:
            continue
        ended, last = track[-1]
        later = [(at, payload) for at, payload in evidence[target_id] if at > ended]
        if any(at > ended + RELINK_SAMPLE_SECONDS or _overlap(payload, last) < SUBJECT_MATCH_OVERLAP
               for at, payload in later):
            continue
        if start <= max([ended] + [at for at, _ in later]):
            continue
        parts = target.pop("_parts", None) or [target["observations"]]
        target["_parts"] = parts + [subject["observations"]]
        target["observations"] = sorted(target["observations"] + subject["observations"],
                                        key=lambda observation: _epoch(observation["captured_at"]))
        target["first_seen_at"] = target["observations"][0]["captured_at"]
        target["last_seen_at"] = target["observations"][-1]["captured_at"]
        target["confidence"] = max(target["confidence"], subject["confidence"])
        if not isinstance(target.get("object_index"), int) and isinstance(subject.get("object_index"), int):
            # Find similar needs a box on an event's own picture.
            target.update(source_event_id=subject.get("source_event_id"), object_index=subject["object_index"])
        if subject["certainty"] == "observed":
            target["certainty"] = "observed"
        target.setdefault("appearance_joins", []).append({
            "at": subject["observations"][0]["captured_at"], "observation_id": subject["observations"][0]["id"],
            "gap_seconds": float(relink.get("gap_seconds") or 0.0),
            "similarity": float(relink.get("similarity") or 0.0)})
        evidence[target_id] = sorted(evidence[target_id] + evidence[subject_id], key=lambda sighting: sighting[0])
        joined[subject_id] = target_id
    return {subject_id: subject for subject_id, subject in grouped.items() if subject_id not in joined}, \
        {subject_id: root(subject_id) for subject_id in joined}


ALERT_MOVED_TRIGGER = """CREATE TRIGGER scene_alert_observation_moved
after update of event_id,object_id,captured_epoch,object_index,id on scene_observations
when old.event_id is not new.event_id or old.object_id is not new.object_id or old.id is not new.id
    or old.captured_epoch is not new.captured_epoch or old.object_index is not new.object_index
begin
    delete from scene_alert_state where event_id in (old.event_id,new.event_id);
    insert or ignore into scene_alert_dirty_events(event_id) values(old.event_id),(new.event_id);
end"""


def _merge_joined_alerts(conn, retained, duplicate, cached):
    """Merge only already-valid alert summaries after a whole-subject join.

    A split or partial move can expose a formerly suppressed outcome. A
    whole-subject join cannot. Explicit policy wins if either side had it,
    and the first and last sightings must be among the old endpoints.
    The move trigger still queues each affected event for publication.
    """
    if not cached:
        return
    args = {"events": json.dumps([row[0] for row in cached]), "kept": retained, "moved": duplicate}
    # Materialize before replacing the retained rows. The two subjects
    # cannot share an observation ID, so the decision rowid tie has already
    # been resolved within each side. Keep REAL timestamps inside SQLite.
    conn.execute("""
        insert or replace into scene_alert_entries
        with endpoints as materialized (
            select *,
                row_number() over (partition by event_id,outcome
                    order by explicit desc,first_epoch,first_index,first_observation) earliest,
                row_number() over (partition by event_id,outcome
                    order by explicit desc,last_epoch desc,last_index desc,last_observation desc) latest
            from scene_alert_entries where event_id in (select value from json_each(:events))
              and object_id in (:kept,:moved))
        select f.event_id,:kept,f.outcome,f.explicit,
               f.first_epoch,f.first_index,f.first_observation,f.first_decision,
               l.last_epoch,l.last_index,l.last_observation,l.last_decision,l.payload_json
        from endpoints f join endpoints l using(event_id,outcome)
        where f.earliest=1 and l.latest=1""", args)
    conn.execute("""
        delete from scene_alert_entries as e where event_id in (select value from json_each(:events))
        and object_id in (:kept,:moved) and (object_id=:moved or (explicit=0 and exists(
            select 1 from scene_alert_entries x where x.event_id=e.event_id
            and x.object_id=:kept and x.explicit=1)))""", args)
    conn.execute("insert into scene_alert_state select value from json_each(:events)", args)
    # Live outcomes are a set independent of the winning entries. In
    # particular, a live legacy outcome can outlast a retrospective winner.
    live = {}
    for event_id, known, data in cached:
        if known is not None:
            live[event_id] = None if data is None else _json(list(dict.fromkeys(
                (retained if subject == duplicate else subject, explicit, outcome)
                for subject, explicit, outcome in json.loads(data))))
    if live:
        conn.execute("insert into scene_live_outcomes(event_id,outcomes) "
                     "select cast(key as integer),value from json_each(?)", (json.dumps(live),))


def _live_outcomes(conn, ids):
    """Find events containing retrospective decisions and their live outcomes."""
    cached = conn.execute(
        "select event_id,outcomes from scene_live_outcomes where event_id in " + ALERT_EVENTS,
        {"events": json.dumps(ids)},
    ).fetchall()
    present = dict(cached)
    marked = {event for event, data in cached if data is not None}
    live = {(event, *row) for event, data in cached if data is not None for row in json.loads(data)}
    missing = [event for event in ids if event not in present]
    if not missing or not conn.execute("select 1 from scene_retrospective_decisions limit 1").fetchone():
        return marked, live
    found = json.loads(conn.execute(
        ALERT_RETROSPECTIVE_EVENTS_SQL, {"events": json.dumps(missing)}).fetchone()[0])
    if found:
        fresh = {event: [] for event in found}
        rows = conn.execute(ALERT_LIVE_OUTCOMES_SQL, {"events": json.dumps(found)}).fetchone()[0]
        for event, subject, explicit, outcome in json.loads(rows):
            live.add((event, subject, explicit, outcome))
            fresh[event].append((subject, explicit, outcome))
        marked.update(found)
    else:
        fresh = {}
    # Null means the event is entirely live. New live decisions preserve
    # that fact. An empty list means it has only retrospective decisions.
    encoded = json.dumps({event: fresh.get(event) for event in missing})
    conn.execute("insert into scene_live_outcomes(event_id,outcomes) "
                 "select cast(key as integer),value from json_each(?)", (encoded,))
    return marked, live


def _continuing_episode(conn, camera_id, at):
    """Find the last eligible episode in reverse camera-index order."""
    lower = at - 45
    # Only extended episodes can reach into the window from before this
    # padded bound. Any eligible recent start outranks all older ones.
    return conn.execute(
        "select * from scene_episodes where rowid=coalesce("
        "(select p.rowid from scene_episodes p "
        "where p.camera_id=:camera and p.start_epoch between :earliest and :latest "
        "and p.last_activity_epoch>=:lower and p.boundary_locked=0 "
        "and exists(select 1 from scene_incidents i where i.id=p.incident_id and i.state!='unconfirmed') "
        "order by p.start_epoch desc,p.end_epoch desc,p.rowid desc limit 1),"
        "(select p.rowid from scene_episodes p indexed by scene_open_episode_exceptions "
        f"where p.camera_id=:camera and p.start_epoch<:earliest and {_EXTENDED_ACTIVITY} "
        "and p.last_activity_epoch>=:lower and p.boundary_locked=0 "
        "and exists(select 1 from scene_incidents i where i.id=p.incident_id and i.state!='unconfirmed') "
        "order by p.start_epoch desc,p.end_epoch desc,p.rowid desc limit 1))",
        {"camera": camera_id, "earliest": lower - CONTEXT_SPAN_SECONDS - 1,
         "latest": at + 45, "lower": lower},
    ).fetchone()


def _subject_sightings(conn, object_id, low, high):
    # Read short overlaps in one SQLite result, retaining each timestamp
    # and the original payload text for the judge. Avoid building a single
    # large JSON value when two long tracks span the same time.
    args = (object_id, low, high)
    # Both aggregates consume the same rows. JSON escapes NUL, so the
    # original payloads can travel together without a second JSON encoding.
    rows, bodies = conn.execute(
        "select json_group_array(json_array(id,object_id,camera_id,printf('%!.26g',captured_epoch),track_key)),"
        "group_concat(payload_json,char(0)) from (" + JOIN_SUBJECT_SIGHTINGS_SQL + " limit 257)",
        args,
    ).fetchone()
    values = json.loads(rows)
    payloads = bodies.split("\0") if bodies is not None else []
    if len(values) > 256 or len(values) != len(payloads):
        return [Sighting(*row) for row in conn.execute(JOIN_SUBJECT_SIGHTINGS_SQL, args)]
    return [Sighting(*row, body) for row, body in zip(values, payloads, strict=True)]


def _assignment_sightings(conn, object_id, captured):
    return _subject_sightings(conn, object_id, captured - JOIN_REACH_SECONDS, captured + JOIN_REACH_SECONDS)


def _continuation_rows(conn, episode_id, low, high, *, added=None, limit=-1):
    """Fetch the same ordered neighborhood for direct and cached judgments."""
    if added is None:
        source = "from scene_observations o "
        where = "o.captured_epoch between ? and ?"
        args = (episode_id, low, high, limit)
    else:
        source = "from json_each(?) k cross join scene_observations o on o.id=k.value "
        where = "1"
        args = (_json(added), episode_id, limit)
    # Read the trust flag only for untracked rows in this neighborhood.
    # Looking for one untrusted sighting anywhere in the episode first
    # would revisit every older frame on the common all-trusted path.
    # In the episode/time index ties have insertion order. Preserve this for
    # both pre-existing and newly inserted rows. Fetch full payloads on demand.
    values = conn.execute(
        "select json_group_array(json_array(id,object_id,printf('%!.26g',captured_epoch),label,trusted)) "
        "from (select o.id,o.object_id,o.captured_epoch,json_extract(o.payload_json,'$.label') label,"
        "case when o.track_key not like '%:tracking:%' "
        "then json_extract(o.payload_json,'$.frame_geometry_trusted') end trusted "
        + source + "join scene_objects s on s.id=o.object_id "
        "where o.episode_id=? and " + where + " and s.association_locked=0 and s.label_override is null "
        "order by o.captured_epoch,o.rowid limit ?)", args).fetchone()[0]
    return [{"id": oid, "object_id": subject, "captured_epoch": float(epoch), "label": label, "trusted": trust}
            for oid, subject, epoch, label, trust in json.loads(values)]


class _ProjectionHistory:
    """The unlocked neighborhood during the insertion pass of one projection.

    Reuse a bounded chronological slice while judging nearby sightings. A
    join invalidates the slice. Read any new rows with the original lock and
    label predicates before the next judgment. Once claims or settling can
    move sightings independently the caller drops the slice altogether.
    """

    def __init__(self):
        self.added = []
        self.bounds = None
        self.epochs = []
        self.rows = []
        self.too_large = False

    def inserted(self, sightings):
        if self.bounds is not None:
            self.added.extend(row[0] for row in sightings if self.bounds[0] <= row[5] <= self.bounds[1])

    def nearby(self, conn, episode_id, low, high):
        if self.too_large:
            return None
        if self.bounds is None or low < self.bounds[0] or high > self.bounds[1]:
            # Leave a margin for the next frame, including a wider second
            # search for movement. An unusually dense view uses direct SQL.
            self.bounds = low - SUBJECT_HISTORY_MAX_SECONDS, high + SUBJECT_HISTORY_MAX_SECONDS
            self.epochs.clear()
            self.rows.clear()
            self.added.clear()
            rows = _continuation_rows(conn, episode_id, *self.bounds, limit=4097)
        elif self.added:
            rows = _continuation_rows(conn, episode_id, *self.bounds, added=self.added, limit=4097)
            self.added.clear()
        else:
            rows = []
        if len(rows) + len(self.rows) > 4096:
            self.bounds = None
            self.too_large = True
            return None
        for row in rows:
            at = row["captured_epoch"]
            index = bisect.bisect_right(self.epochs, at)
            self.epochs.insert(index, at)
            self.rows.insert(index, row)
        return self.rows[bisect.bisect_left(self.epochs, low):bisect.bisect_right(self.epochs, high)]


class _ExplainedWindow(NamedTuple):
    ordered: str
    members: dict
    low: float
    high: float
    rows: str
    payloads: str


class _ExplainedPlan(NamedTuple):
    episode: str
    event: int
    gaps: tuple
    window: _ExplainedWindow
    decoded: dict
    proposals: list | None


class EventStoreSceneMixin:

    def _init_scene_db(self):
        with self._lock, self._connect() as conn:
            conn.executescript("""
                create table if not exists scene_incidents (
                    id text primary key, revision integer not null default 0,
                    start_epoch real not null, end_epoch real not null,
                    state text not null default 'active', historical integer not null default 0
                );
                create index if not exists scene_incident_time on scene_incidents(start_epoch,end_epoch);
                create index if not exists scene_incident_end on scene_incidents(end_epoch,start_epoch);
                create table if not exists scene_episodes (
                    id text primary key, incident_id text not null references scene_incidents(id),
                    camera_id text not null, start_epoch real not null, end_epoch real not null,
                    last_activity_epoch real not null, coverage_json text not null,
                    boundary_locked integer not null default 0
                );
                create index if not exists scene_episode_camera on scene_episodes(camera_id,start_epoch,end_epoch);
                create index if not exists scene_episode_incident on scene_episodes(incident_id);
                create table if not exists scene_event_membership (
                    event_id integer primary key references events(id) on delete cascade,
                    episode_id text not null references scene_episodes(id)
                );
                create index if not exists scene_members_episode on scene_event_membership(episode_id);
                create table if not exists scene_ai_artifacts (
                    incident_id text not null references scene_incidents(id) on delete cascade,
                    kind text not null check(kind in ('title','review')),
                    revision integer not null, content_json text not null,
                    primary key(incident_id, kind)
                );
                -- A merged source becomes an alias. Its old wording cannot describe the survivor.
                create trigger if not exists scene_ai_artifact_merged after update of state on scene_incidents
                when new.state='merged'
                begin
                    delete from scene_ai_artifacts where incident_id=new.id;
                end;
                -- Removing the final event can leave an empty scene row for historical links.
                create trigger if not exists scene_ai_artifact_orphaned after delete on scene_event_membership
                begin
                    delete from scene_ai_artifacts
                    where incident_id=(select incident_id from scene_episodes where id=old.episode_id)
                    and not exists (select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id
                                    where p.incident_id=scene_ai_artifacts.incident_id);
                end;
                create table if not exists scene_objects (
                    id text primary key, episode_id text not null references scene_episodes(id),
                    label_override text, association_locked integer not null default 0,
                    facet_label text not null default ''
                );
                create index if not exists scene_object_episode on scene_objects(episode_id);
                create table if not exists scene_facet_zones (value text primary key);
                create table if not exists scene_facet_labels (value text primary key);
                create table if not exists scene_facet_cameras (value text primary key);
                create index if not exists scene_object_label_override on scene_objects(label_override);
                create table if not exists scene_track_aliases (
                    episode_id text not null,track_key text not null,object_id text not null,
                    primary key(episode_id,track_key)
                );
                create table if not exists scene_observations (
                    id text primary key, event_id integer not null references events(id) on delete cascade,
                    episode_id text not null references scene_episodes(id),
                    object_id text not null references scene_objects(id), camera_id text not null,
                    captured_epoch real not null, track_key text not null,
                    object_index integer, payload_json text not null,
                    snapshot_path text not null, recording_path text not null
                );
                create index if not exists scene_observation_object on scene_observations(object_id,captured_epoch);
                create index if not exists scene_observation_episode on scene_observations(episode_id,captured_epoch);
                create index if not exists scene_observation_event_time on scene_observations(event_id,captured_epoch);
                -- Zone names for cards and day filters. Reading them from payload_json
                -- parses every observation document on each incident-rail refresh.
                create table if not exists scene_observation_zones (
                    observation_id text not null references scene_observations(id) on delete cascade,
                    episode_id text not null references scene_episodes(id) on delete cascade,
                    zone text not null,
                    displayable integer not null,
                    primary key (observation_id, zone)
                );
                create index if not exists scene_observation_zones_episode
                    on scene_observation_zones(episode_id, displayable);
                create index if not exists scene_observation_zones_zone
                    on scene_observation_zones(zone, episode_id);
                create index if not exists scene_observation_media on scene_observations(snapshot_path);
                create index if not exists scene_observation_recording
                    on scene_observations(recording_path) where recording_path != '';
                create table if not exists scene_alert_decisions (
                    event_id integer primary key references events(id) on delete cascade,
                    payload_json text not null
                );
                create table if not exists scene_observation_decisions (
                    id text primary key,
                    observation_id text not null references scene_observations(id) on delete cascade,
                    source text not null, payload_json text not null
                );
                create index if not exists scene_decision_observation on scene_observation_decisions(observation_id);
                -- Decisions first recorded by analysis the viewer requested after
                -- the fact (a demand scene-analysis job). They update the incident
                -- and its page but never make it notify. A later live commit that
                -- re-projects the same evidence does not clear the mark.
                create table if not exists scene_retrospective_decisions (
                    decision_id text primary key references scene_observation_decisions(id) on delete cascade
                );
                create table if not exists scene_alert_entries (
                    event_id integer not null references events(id) on delete cascade,
                    object_id text not null, outcome text not null, explicit integer not null,
                    first_epoch real not null, first_index integer not null,
                    first_observation text not null, first_decision text not null,
                    last_epoch real not null, last_index integer not null,
                    last_observation text not null, last_decision text not null,
                    payload_json text not null,
                    primary key(event_id,object_id,outcome)
                );
                create table if not exists scene_alert_state (
                    event_id integer primary key references events(id) on delete cascade
                );
                -- Live outcomes of events with retrospective evidence.
                -- NULL means all decisions are live. Moving or editing
                -- evidence drops the existing alert state.
                create table if not exists scene_live_outcomes (
                    event_id integer primary key references scene_alert_state(event_id) on delete cascade,
                    outcomes text
                );
                create trigger if not exists scene_live_state_removed after delete on scene_alert_state
                begin
                    delete from scene_live_outcomes where event_id=old.event_id;
                end;
                create trigger if not exists scene_live_added after insert on scene_observation_decisions
                begin
                    delete from scene_live_outcomes where event_id=(
                        select event_id from scene_observations where id=new.observation_id) and outcomes is not null;
                end;
                create trigger if not exists scene_live_marked after insert on scene_retrospective_decisions
                begin
                    delete from scene_live_outcomes where event_id=(
                        select o.event_id from scene_observation_decisions d join scene_observations o
                        on o.id=d.observation_id where d.id=new.decision_id);
                end;
                create trigger if not exists scene_live_unmarked after delete on scene_retrospective_decisions
                begin
                    delete from scene_live_outcomes where event_id=(
                        select o.event_id from scene_observation_decisions d join scene_observations o
                        on o.id=d.observation_id where d.id=old.decision_id);
                end;
                create trigger if not exists scene_live_remarked after update of decision_id on scene_retrospective_decisions
                begin
                    delete from scene_live_outcomes where event_id in (
                        select o.event_id from scene_observation_decisions d join scene_observations o
                        on o.id=d.observation_id where d.id in (old.decision_id,new.decision_id));
                end;
                -- scene_alert_entries summarizes one event's decisions per subject
                -- and policy outcome while its scene_alert_state row exists. New
                -- decisions fold in here; anything that reorders, reassigns or
                -- removes evidence drops the state so the next refresh rebuilds.
                -- Positions order by (epoch, index, observation, decision rowid).
                -- A new rowid exceeds every existing one, so it only breaks ties
                -- toward the newest decision. Entries never store rowids because
                -- VACUUM may renumber them.
                create trigger if not exists scene_alert_fold after insert on scene_observation_decisions
                when exists(select 1 from scene_observations o join scene_alert_state s on s.event_id=o.event_id
                            where o.id=new.observation_id)
                begin
                    delete from scene_alert_entries where new.source='explicit' and explicit=0
                        and (event_id,object_id)=(select event_id,object_id from scene_observations where id=new.observation_id);
                    insert or ignore into scene_alert_entries
                        select o.event_id,o.object_id,json_remove(new.payload_json,'$.label'),new.source='explicit',
                               o.captured_epoch,coalesce(o.object_index,2147483647),o.id,new.id,
                               o.captured_epoch,coalesce(o.object_index,2147483647),o.id,new.id,new.payload_json
                        from scene_observations o where o.id=new.observation_id
                        and (new.source='explicit' or not exists(select 1 from scene_alert_entries e
                             where e.event_id=o.event_id and e.object_id=o.object_id and e.explicit=1));
                    update scene_alert_entries set first_epoch=o.captured_epoch,first_index=coalesce(o.object_index,2147483647),
                        first_observation=o.id,first_decision=new.id
                        from scene_observations o where o.id=new.observation_id
                        and scene_alert_entries.event_id=o.event_id and scene_alert_entries.object_id=o.object_id
                        and scene_alert_entries.outcome=json_remove(new.payload_json,'$.label')
                        and scene_alert_entries.explicit=(new.source='explicit')
                        and (o.captured_epoch,coalesce(o.object_index,2147483647),o.id)
                            < (scene_alert_entries.first_epoch,scene_alert_entries.first_index,scene_alert_entries.first_observation);
                    update scene_alert_entries set last_epoch=o.captured_epoch,last_index=coalesce(o.object_index,2147483647),
                        last_observation=o.id,last_decision=new.id,payload_json=new.payload_json
                        from scene_observations o where o.id=new.observation_id
                        and scene_alert_entries.event_id=o.event_id and scene_alert_entries.object_id=o.object_id
                        and scene_alert_entries.outcome=json_remove(new.payload_json,'$.label')
                        and scene_alert_entries.explicit=(new.source='explicit')
                        and (o.captured_epoch,coalesce(o.object_index,2147483647),o.id)
                            >= (scene_alert_entries.last_epoch,scene_alert_entries.last_index,scene_alert_entries.last_observation);
                end;
                create trigger if not exists scene_alert_decision_changed after update on scene_observation_decisions
                begin
                    delete from scene_alert_state where event_id in
                        (select event_id from scene_observations where id in (old.observation_id,new.observation_id));
                end;
                create trigger if not exists scene_alert_decision_removed after delete on scene_observation_decisions
                begin
                    delete from scene_alert_state where event_id in
                        (select event_id from scene_observations where id=old.observation_id);
                end;
                -- Events whose sightings changed subject: their alert decisions
                -- are rebuilt by the next refresh, the projection worker's drain
                -- or an operator correction of their incident.
                create table if not exists scene_alert_dirty_events (
                    event_id integer primary key references events(id) on delete cascade
                );
                -- A non-tracking key whose sightings an automatic move left in
                -- two subjects: projection judges its sightings as keyless, so
                -- replay does not join the halves back.
                create table if not exists scene_demoted_track_keys (
                    episode_id text not null references scene_episodes(id) on delete cascade,
                    track_key text not null,
                    created_at real not null,
                    primary key (episode_id, track_key)
                ) without rowid;
                -- One per episode whose tracking finished: the subject repair's
                -- durable job (scene_repair.py). A done row stays, so a late
                -- sighting can re-arm it.
                create table if not exists scene_subject_repair_jobs (
                    episode_id text primary key references scene_episodes(id) on delete cascade,
                    state text not null check (state in ('queued','done','given_up')),
                    attempts integer not null default 0,
                    next_attempt_at real not null,
                    armed_at real not null,
                    last_attempt_at real,
                    applied_revision integer,
                    result text not null default '',
                    created_at real not null
                );
                create index if not exists scene_subject_repair_jobs_due
                    on scene_subject_repair_jobs(state, next_attempt_at);
                -- Outcomes the repair marked retrospective, by observation: a
                -- later decision of the same observation and outcome under
                -- another label is marked too.
                create table if not exists scene_regrouping_pins (
                    observation_id text not null references scene_observations(id) on delete cascade,
                    source text not null,
                    outcome text not null,
                    primary key (observation_id, source, outcome)
                ) without rowid;
                create trigger if not exists scene_alert_observation_removed after delete on scene_observations
                begin
                    delete from scene_alert_state where event_id=old.event_id;
                end;
                create table if not exists scene_event_decision_backfill (
                    event_id integer primary key references events(id) on delete cascade
                );
                create table if not exists scene_aliases (alias text primary key, incident_id text not null);
                create table if not exists scene_corrections (
                    id integer primary key, incident_id text not null, revision integer not null,
                    payload_json text not null, created_at real not null
                );
                create table if not exists scene_notification_outbox (
                    incident_id text not null, revision integer not null, payload_json text not null,
                    primary key(incident_id,revision)
                );
                -- Retired tables no build reads: an incident-revision log, the tracking
                -- comparison results and the prior generation's migration markers.
                drop table if exists scene_discovery_baselines;
                drop table if exists scene_changes;
                drop table if exists tracking_comparisons;
                drop table if exists scene_migrations;
                drop table if exists scene_acquisition_migrations;
                create table if not exists scene_identities (
                    event_id integer primary key references events(id) on delete cascade, payload_json text not null
                );
                create table if not exists scene_expired_snapshots (snapshot_path text primary key);
                create table if not exists scene_snapshot_assets (
                    snapshot_path text primary key,camera_id text not null,created_at text not null,
                    snapshot_size_bytes integer not null default 0
                );
                create index if not exists scene_snapshot_assets_created_at
                    on scene_snapshot_assets(created_at);
            """)
            # Upgrade the pre-queue trigger atomically. Unnecessary DDL changes
            # the schema version and invalidates motion history on every boot.
            conn.execute("begin immediate")
            installed = conn.execute("select sql from sqlite_schema where type='trigger' "
                                     "and name='scene_alert_observation_moved'").fetchone()
            if not installed or installed[0] != ALERT_MOVED_TRIGGER:
                conn.execute("drop trigger if exists scene_alert_observation_moved")
                conn.execute(ALERT_MOVED_TRIGGER)
            conn.commit()
            # The dashboard needs the zone names, including those on faces.
            # Keep the general index for hidden zones and cascading deletes.
            create_index_logged(
                conn, "scene_activity_zones",
                "create index if not exists scene_activity_zones "
                "on scene_observation_zones(episode_id,zone) where displayable=1 and zone!=''",
            )
            create_index_logged(
                conn, "scene_long_episode_camera",
                "create index if not exists scene_long_episode_camera "
                f"on scene_episodes(camera_id,start_epoch) where {LONG_CONTEXT_EPISODE}",
            )
            create_index_logged(
                conn, "scene_open_episode_exceptions",
                "create index if not exists scene_open_episode_exceptions "
                f"on scene_episodes(camera_id,start_epoch,end_epoch) where boundary_locked=0 and {_EXTENDED_ACTIVITY}",
            )
            create_index_logged(
                conn, "scene_incidents_active",
                "create index if not exists scene_incidents_active "
                "on scene_incidents(state) where state='active'",
            )
            self._init_scene_tracking_schema(conn)
            self._init_scene_admission_schema(conn)
            columns = {r[1] for r in conn.execute("pragma table_info(scene_observations)")}
            if "source_observation_id" not in columns:
                conn.execute("alter table scene_observations add column source_observation_id text references acquired_observations(id)")
            conn.execute("create index if not exists scene_object_facet_label on scene_objects(facet_label)")
            conn.execute("create index if not exists scene_observation_source on scene_observations(source_observation_id)")
            create_index_logged(
                conn, "scene_track_alias_object",
                "create index if not exists scene_track_alias_object on scene_track_aliases(object_id)",
            )
            # Review verdicts' evidence mark counts an incident's corrections
            # for every reviewed incident in the queue.
            create_index_logged(
                conn, "scene_corrections_incident",
                "create index if not exists scene_corrections_incident on scene_corrections(incident_id)",
            )
            conn.execute(
                "create index if not exists scene_observation_recording "
                "on scene_observations(recording_path) where recording_path != ''"
            )
    def _note_scene_camera(self, conn, camera_id):
        if isinstance(camera_id, str) and camera_id:
            conn.execute("insert or ignore into scene_facet_cameras(value) values(?)", (camera_id,))

    def _note_scene_label(self, conn, label):
        if isinstance(label, str) and label:
            conn.execute("insert or ignore into scene_facet_labels(value) values(?)", (label,))

    def _forget_unused_scene_label(self, conn, label):
        if not isinstance(label, str) or not label:
            return
        used = conn.execute(
            "select 1 from scene_objects s join scene_episodes p on p.id=s.episode_id "
            "join scene_incidents i on i.id=p.incident_id "
            "where s.label_override=? and i.state!='unconfirmed' limit 1",
            (label,),
        ).fetchone() or conn.execute(
            "select 1 from scene_objects s join scene_episodes p on p.id=s.episode_id "
            "join scene_incidents i on i.id=p.incident_id "
            "where s.facet_label=? and coalesce(s.label_override,'')='' and i.state!='unconfirmed' limit 1",
            (label,),
        ).fetchone()
        if not used:
            conn.execute("delete from scene_facet_labels where value=?", (label,))

    def _forget_unused_scene_camera(self, conn, camera_id):
        if not isinstance(camera_id, str) or not camera_id:
            return
        used = conn.execute(
            "select 1 from scene_episodes p join scene_incidents i on i.id=p.incident_id "
            "where p.camera_id=? and i.state!='unconfirmed' limit 1",
            (camera_id,),
        ).fetchone()
        if not used:
            conn.execute("delete from scene_facet_cameras where value=?", (camera_id,))

    def _scene_facet_values(self, conn, incident_id):
        cameras = [row[0] for row in conn.execute(
            "select distinct camera_id from scene_episodes where incident_id=? and camera_id!=''",
            (incident_id,),
        )]
        labels = [row[0] for row in conn.execute(
            "select distinct coalesce(nullif(s.label_override,''), nullif(s.facet_label,'')) "
            "from scene_objects s join scene_episodes p on p.id=s.episode_id "
            "where p.incident_id=? and coalesce(nullif(s.label_override,''), nullif(s.facet_label,''))!=''",
            (incident_id,),
        )]
        return cameras, labels

    def _release_scene_facets(self, conn, incident_id):
        cameras, labels = self._scene_facet_values(conn, incident_id)
        for camera_id in cameras:
            self._forget_unused_scene_camera(conn, camera_id)
        for label in labels:
            self._forget_unused_scene_label(conn, label)

    def _retain_scene_facets(self, conn, incident_id):
        cameras, labels = self._scene_facet_values(conn, incident_id)
        for camera_id in cameras:
            self._note_scene_camera(conn, camera_id)
        for label in labels:
            self._note_scene_label(conn, label)

    @staticmethod
    def _store_projection_zones(conn, episode_id, facets, zones):
        # Zone membership is only consumed after projection. Multiple passes
        # over a sighting can promote its displayability, never demote it.
        if facets:
            conn.executemany("insert or ignore into scene_facet_zones(value) values(?)",
                             [(zone,) for zone in facets])
        # executemany still steps SQLite once per zone. Keep each multi-row
        # statement under 999 bound parameters, including the episode IDs.
        rows = [(obs, episode_id, zone, visible) for (obs, zone), visible in zones.items()]
        for start in range(0, len(rows), 200):
            page = rows[start:start + 200]
            conn.execute(
                "insert into scene_observation_zones(observation_id,episode_id,zone,displayable) values "
                + ",".join(["(?,?,?,?)"] * len(page)) +
                " on conflict(observation_id,zone) do update set "
                "displayable=excluded.displayable where excluded.displayable>scene_observation_zones.displayable",
                [value for row in page for value in row],
            )

    def _scene_resolve(self, conn, incident_id):
        seen = set()
        while incident_id and incident_id not in seen:
            seen.add(incident_id)
            alias = conn.execute("select incident_id from scene_aliases where alias=?", (incident_id,)).fetchone()
            if not alias:
                return incident_id
            incident_id = alias[0]
        return None

    def _scene_join_subjects(self, conn, retained, duplicate, *, authority="automatic", refusals=None):
        """Move every sighting of ``duplicate`` into ``retained``; return whether they are one subject.

        An automatic join is judged and counted. An operator's join is not:
        the operator's associate writes regardless of locks.
        """
        if retained==duplicate:
            return True
        if authority != "operator" and refusals is not None and (retained, duplicate) in refusals:
            self._scene_count_join(retained, duplicate, refusals[retained, duplicate])
            return False
        subjects=conn.execute("select id,association_locked,label_override from scene_objects where id in (?,?)",(retained,duplicate)).fetchall()
        if len(subjects)!=2:
            return False
        if authority!="operator":
            # A tracker switching between simultaneous people must not turn one
            # shared frame into an association of their entire histories, and a
            # sighting away from the other subject's track is not that object.
            locked=any(s["association_locked"] or s["label_override"] is not None for s in subjects)
            sides=([],[]) if locked else self._scene_join_sides(conn,retained,duplicate)
            refusal=join_verdict(*sides,locked=locked)
            self._scene_count_join(retained,duplicate,refusal)
            if refusal:
                if refusals is not None:
                    refusals[retained, duplicate] = refusal
                return False
        # The duplicate's demoted keys: the join may bring all of a key's
        # sightings into one subject, and the key then gets its alias back.
        demoted=(conn.execute(JOIN_SUBJECT_DEMOTED_KEYS_SQL,(duplicate,)).fetchall()
                 if conn.execute("select 1 from scene_demoted_track_keys limit 1").fetchone() else [])
        # Snapshot only the valid summaries. Moving the sightings invalidates
        # their cache markers and queues the affected events for refresh.
        cached = conn.execute(
            "select s.event_id,l.event_id,l.outcomes from scene_alert_state s "
            "left join scene_live_outcomes l on l.event_id=s.event_id "
            "where s.event_id in (select event_id from scene_observations where object_id=?)",
            (duplicate,),
        ).fetchall() if conn.in_transaction else []
        conn.execute("update scene_observations set object_id=? where object_id=?", (retained, duplicate))
        _merge_joined_alerts(conn, retained, duplicate, cached)
        conn.execute(JOIN_SUBJECT_ALIASES_SQL,(retained,duplicate))
        if conn.execute("select 1 from pragma_table_info('appearance_embeddings') "
                        "where name='scene_object_id'").fetchone():
            conn.execute(JOIN_SUBJECT_EMBEDDINGS_SQL,(retained,duplicate))
        self._scene_unite_classifier_marks(conn,retained,duplicate)
        if demoted:
            self._scene_rebuild_key_aliases(conn,[tuple(row) for row in demoted],demote=False)
        return True

    def _scene_move_sightings(self, conn, observation_ids, target, *, authority, demote=None, finish=True):
        """Move single sightings into ``target``; return the moved ids, or ``None`` when refused.

        An automatic move refuses a locked or relabelled subject on either
        side and asks nothing else: its caller judges the whole result. The
        moved keys' aliases are rebuilt from the result; an automatic move
        demotes a non-tracking key it leaves in two subjects. An operator's
        move locks the target and every source. Classifier ignore marks stay
        with the source subject. A caller making many moves may pass
        ``finish=False`` and rebuild the aliases and remap the embeddings of
        all of them once afterwards: both depend only on the final membership.
        """
        return self._scene_move_sightings_many(conn, dict.fromkeys(observation_ids, target), authority=authority,
                                               demote=demote, finish=finish)

    def _scene_move_sightings_many(self, conn, targets, *, authority, demote=None, finish=True):
        """Move each sighting of ``targets`` (observation id -> subject) into its subject, as ``_scene_move_sightings``.

        The refusal covers the whole call: one locked or relabelled subject
        on either side of any move refuses them all. A fixed number of
        statements serves any number of moves.
        """
        rows=json.loads(conn.execute(
            "select json_group_array(json_array(id,object_id,episode_id,track_key)) from ("
            "select o.id,o.object_id,o.episode_id,o.track_key from json_each(?) m join scene_observations o on o.id=m.key "
            "where o.object_id!=m.value order by o.id)",(json.dumps(targets),)).fetchone()[0])
        if not rows:
            return []
        sources={row[1] for row in rows}
        subjects=sorted(sources|{targets[row[0]] for row in rows})
        if authority!="operator":
            if conn.execute("select 1 from scene_objects where id in (select value from json_each(?)) "
                            "and (association_locked or label_override is not null) limit 1",
                            (json.dumps(subjects),)).fetchone():
                counts=self._scene_association_counts
                counts["refused_move_locked_attempts"]=counts.get("refused_move_locked_attempts",0)+1
                return None
        conn.execute("update scene_observations set object_id=m.value from json_each(?) m "
                     "where scene_observations.id=m.key",(json.dumps({row[0]:targets[row[0]] for row in rows}),))
        if finish:
            self._scene_rebuild_key_aliases(
                conn,{(row[2],row[3]) for row in rows if row[3]},
                demote=(authority!="operator") if demote is None else demote)
            self._scene_remap_appearance(conn,subjects)
        if authority=="operator":
            conn.execute("update scene_objects set association_locked=1 where id in (select value from json_each(?))",
                         (json.dumps(subjects),))
        return [row[0] for row in rows]

    @staticmethod
    def _scene_join_sides(conn, retained, duplicate):
        """Each subject's sightings where the other was seen too: only there can they disagree."""
        spans=[conn.execute(JOIN_SUBJECT_SPAN_SQL,(object_id,object_id)).fetchone() for object_id in (retained,duplicate)]
        if any(span[0] is None for span in spans):
            return [],[]
        low=max(span[0] for span in spans)-JOIN_REACH_SECONDS
        high=min(span[1] for span in spans)+JOIN_REACH_SECONDS
        return tuple(_subject_sightings(conn, object_id, low, high) for object_id in (retained, duplicate))

    def _scene_count_join(self, retained, duplicate, refusal):
        counts=self._scene_association_counts
        name=(refusal+"_attempts") if refusal else "joined"
        counts[name]=counts.get(name,0)+1
        if not refusal:
            return
        # Either subject may be the one proposed as retained.
        pair=(min(retained,duplicate),max(retained,duplicate),refusal)
        if pair in self._scene_refused_pairs:
            return
        if len(self._scene_refused_pairs)>=JOIN_REFUSED_PAIRS_MAX:
            self._scene_refused_pairs.clear()
            counts["pair_resets"]=counts.get("pair_resets",0)+1
        self._scene_refused_pairs.add(pair)
        counts[refusal+"_pairs"]=counts.get(refusal+"_pairs",0)+1

    def _scene_count_assignment(self, refusal):
        # Every verdict that refused a new sighting a subject: the judge runs
        # again for rivals, glimpses and settling, so these are attempts.
        if refusal:
            counts=self._scene_association_counts
            counts["assignment_"+refusal]=counts.get("assignment_"+refusal,0)+1

    def _scene_assignment_refusal(self, conn, object_id, item, captured, camera_id, track_key, judged=None):
        """Why a new sighting may not go to ``object_id``; ``""`` when it may.

        ``judged`` keeps this sighting's verdicts, so a subject proposed by
        more than one path is judged and counted once.
        """
        if judged is not None and object_id in judged:
            return judged[object_id]
        nearby = _assignment_sightings(conn, object_id, captured)
        refusal=assignment_verdict(Sighting(None,None,camera_id,captured,track_key,item),nearby)
        self._scene_count_assignment(refusal)
        if judged is not None:
            judged[object_id]=refusal
        return refusal

    def scene_association_counts(self):
        """Subject joins made and refused, by reason, since this process started.

        ``*_attempts`` counts verdicts: a refused pair is proposed again on
        every replay of its event. ``*_pairs`` counts each pair of subjects
        once a reason, until the bounded memory of pairs starts again
        (``refused_pair_resets``). Both include the verdicts of a transaction
        that later rolls back. ``refused_assignment_*_attempts`` counts new
        sightings refused a subject they were sent to by key, shared frame or
        continuation, including the continuation judge's verdicts for rivals,
        glimpses and settling. ``refused_move_locked_attempts`` counts
        automatic moves of single sightings refused because a subject on
        either side is locked or relabelled. ``alert_drain_failures`` counts
        incidents whose queued alert rebuild failed and rolled back.
        ``repair_*`` count the subject repair since start (scene_repair.py);
        ``repair_jobs_*``, ``repair_oldest_queued_seconds`` and
        ``alert_dirty_events`` are gauges its worker reads from the tables;
        ``repair_enabled`` (1 or 0) and ``repair_max_sightings`` are the
        settings the worker last applied.
        """
        counts=dict(self._scene_association_counts)
        gauges=dict(getattr(self,"_scene_repair_gauges",{}))
        return {"joined":counts.get("joined",0),
                **{"refused_"+reason+kind:counts.get(reason+kind,0) for reason in JOIN_REFUSALS for kind in ("_attempts","_pairs")},
                "refused_pair_resets":counts.get("pair_resets",0),
                **{"refused_assignment_"+reason+"_attempts":counts.get("assignment_"+reason,0)
                   for reason in ASSIGNMENT_REFUSALS},
                "refused_move_locked_attempts":counts.get("refused_move_locked_attempts",0),
                "alert_drain_failures":counts.get("alert_drain_failures",0),
                **{name:counts.get(name,0) for name in REPAIR_COUNTERS},
                **{name:int(gauges.get(name,0)) for name in REPAIR_GAUGES},
                "repair_enabled":int(getattr(self,"_scene_repair_enabled",None) is not False),
                "repair_max_sightings":int(getattr(self,"_scene_repair_max_sightings",0))}

    def scene_subject_audit(self, incident_id):
        """What the incident's unlocked subjects break: two places at one instant, a sighting off its own track.

        Read-only. Every stored sighting is judged, including those the page
        leaves out below the display threshold.
        """
        with self._connect() as conn:
            incident_id=self._scene_resolve(conn,incident_id)
            rows=conn.execute(
                "select o.id,o.object_id,o.camera_id,o.captured_epoch,o.track_key,o.payload_json,"
                "s.association_locked or s.label_override is not null "
                "from scene_observations o join scene_episodes p on p.id=o.episode_id "
                "join scene_objects s on s.id=o.object_id where p.incident_id=?",(incident_id,)).fetchall()
        return audit_subjects([Sighting(*row[:6]) for row in rows],locked={row[1] for row in rows if row[6]})

    @staticmethod
    def _scene_remap_appearance(conn, object_ids):
        ids=sorted(set(object_ids))
        if not ids or conn.execute("select count(*) from pragma_table_info('appearance_embeddings') "
                                   "where name in ('scene_object_id','observation_id')").fetchone()[0]<2:
            return
        conn.execute("update appearance_embeddings set scene_object_id=(select o.object_id from scene_observations o "
                     "where o.id=appearance_embeddings.observation_id) "
                     "where scene_object_id in (select value from json_each(?)) "
                     "and exists(select 1 from scene_observations o where o.id=appearance_embeddings.observation_id)",
                     (json.dumps(ids),))

    @staticmethod
    def _scene_rebuild_key_aliases(conn, episode_keys, *, demote):
        """Point each key's alias at the one subject holding its sightings.

        A key held by two subjects can describe either, so it has no alias:
        replay would otherwise join the halves back. With ``demote`` such a
        non-tracking key is also marked, so projection judges its sightings
        as keyless; a key held by one subject loses its mark.
        """
        by_episode={}
        for episode_id,track_key in episode_keys:
            if track_key:
                by_episode.setdefault(episode_id,set()).add(track_key)
        now=time.time()
        for episode_id,keys in by_episode.items():
            held={key:(count,subject) for key,count,subject in json.loads(conn.execute(
                KEY_SUBJECTS_SQL,(episode_id,json.dumps(sorted(keys)))).fetchone()[0])}
            single={key:held[key][1] for key in sorted(keys) if held.get(key,(0,))[0]==1}
            shared=sorted(keys-set(single))
            demoted=[key for key in shared if demote and held.get(key,(0,))[0]>1 and not _tracked(key)]
            if single:
                conn.execute("insert or replace into scene_track_aliases select ?,key,value from json_each(?)",
                             (episode_id,json.dumps(single)))
                conn.execute("delete from scene_demoted_track_keys where episode_id=? "
                             "and track_key in (select key from json_each(?))",(episode_id,json.dumps(single)))
            if shared:
                conn.execute("delete from scene_track_aliases where episode_id=? "
                             "and track_key in (select value from json_each(?))",(episode_id,json.dumps(shared)))
            if demoted:
                conn.execute("insert or ignore into scene_demoted_track_keys select ?,value,? from json_each(?)",
                             (episode_id,now,json.dumps(demoted)))

    def _scene_unite_classifier_marks(self, conn, retained, duplicate):
        """The retained subject keeps both subjects' ignore marks, except where it now has a tag."""
        if not self._scene_classifier_marks_table:
            # Remembered once found: the table is created after the scene tables.
            self._scene_classifier_marks_table=conn.execute(
                "select 1 from sqlite_master where type='table' and name='object_classifier_ignored'").fetchone() is not None
            if not self._scene_classifier_marks_table:
                return
        if not conn.execute("select 1 from object_classifier_ignored where object_id in (?,?) limit 1",(retained,duplicate)).fetchone():
            return
        conn.execute("insert or ignore into object_classifier_ignored(classifier_id,object_id,created_at) "
                     "select classifier_id,?,created_at from object_classifier_ignored where object_id=?",(retained,duplicate))
        conn.execute("delete from object_classifier_ignored where object_id=?",(duplicate,))
        # A tag is an answer: the subject is no longer ignored by that classifier.
        conn.execute(UNITED_MARKS_TAGGED_SQL,(retained,retained))

    def _scene_shared_detection(self, conn, row, item):
        original=json.loads(row["payload_json"])
        recording=self._recordings.portable(item.get("recording_path"))
        # A lost attachment does not change which frame was analyzed.
        source = row["recording_path"]
        if recording and not source:
            issue = conn.execute("select attempted_path from recording_attachment_issues where scene_id=?",
                                 (row["id"],)).fetchone()
            source = issue[0] if issue else ""
        return bool(recording and recording==source
                    and original.get("frame_timestamp_exact") and item.get("frame_timestamp_exact")
                    and original.get("label") == item["label"] and _overlap(item, original) >= 0.95)

    def _scene_continued_subject(self, conn, episode_id, item, captured, *, activity, elsewhere=(), same_pass=(),
                                 gaps=(), inferred=True, settled=False, camera="", key="",
                                 verdicts=None, history_rows=None, payloads=None):
        """Return the one subject of this episode that ``item`` continues, else None.

        A subject is somewhere else when it is named in ``elsewhere``, when
        ``same_pass`` stored a sighting of it in this frame, or when its
        sighting in this frame is not where ``item`` is. A sighting in this
        frame at the place of ``item`` proves nothing either way: only a
        shared source frame shows one detection reported twice. Otherwise a
        subject matches when it was where ``item`` is at that time. Direct
        evidence is a sighting next to ``item`` in time, or the place between
        two such sightings. With
        ``inferred`` a subject that is not bracketed by its own sightings
        also matches further along its own path after a few hidden seconds,
        or at rest in that place within the quiet window. Nothing is matched
        across the end of a recording gap in ``gaps``. Rest is inferred across
        the whole quiet window only for evidence known to be at rest: without
        ``activity``. ``settled`` judges the first sighting of a subject that
        has since stayed put, and only by rest beyond the hidden seconds.
        Direct evidence
        outranks inference, and two matches of one kind are ambiguous: that
        evidence stays a separate subject.

        The live stream and the main recording stamp frames on two clocks. A
        sighting of the other clock in this frame is only a place seen about
        then, not this frame, except a main-recording sighting judged against
        an untrusted live one (``same_frame_evidence``).

        A live sighting whose geometry is untrusted is not a place in the main
        recording's frame. Judged against a subject that holds any sighting
        not on the live clock, such a sighting is a place only within the
        direct window and is never extended along a path or by rest. For a
        new main-recording sighting it is a place only of a live-only subject
        (the live check saw the object first) with no other place in the
        window. A new untrusted live sighting is matched to such a subject by
        direct evidence only, and only within the direct window of one of its
        sightings not on the live clock: its other live sightings do not
        lengthen it. Between a live sighting and a live-only subject
        everything is in the live stream's own frame, and nothing is
        restricted. A subject the new sighting cannot join
        (``assignment_verdict``, read on ``camera`` with the sighting's
        ``key``; ``verdicts`` keeps those already given) is no candidate: it is
        left out before the ambiguity test.
        """
        untrusted_item = untrusted_live(item)
        live_item = clock_class(item) == "live"
        verdicts = {} if verdicts is None else verdicts
        not_live = {}
        direct = SUBJECT_DIRECT_SECONDS if activity else SUBJECT_REST_SECONDS
        rest_reach = SUBJECT_REST_SECONDS if not activity else SUBJECT_PATH_SECONDS
        barrier = _association_barrier(item)
        payloads = {} if payloads is None else payloads

        def prime(rows, apart):
            # The direct and history checks start at the nearest box on
            # either side of the silence. Read those and the potentially
            # untrusted boxes together, decoding only the ones a rule uses.
            edges = {}
            wanted = set()
            for row in rows:
                subject, at = row["object_id"], row["captured_epoch"]
                if subject in apart:
                    continue
                if abs(at - captured) <= SUBJECT_SAME_FRAME_SECONDS or row["trusted"] == 0:
                    wanted.add(row["id"])
                if row["label"] == item["label"] and at > barrier:
                    if at <= captured:
                        edges[subject, False] = row["id"]
                    else:
                        edges.setdefault((subject, True), row["id"])
                if len(edges) + len(wanted) > 128:
                    return
            wanted.update(edges.values())
            wanted.difference_update(payloads)
            if len(wanted) >= 3 and len(wanted) + len(payloads) <= 4096:
                packed = conn.execute(
                    "select json_group_array(json_array(o.id,o.payload_json)) "
                    "from json_each(?) k cross join scene_observations o on o.id=k.value",
                    (_json(sorted(wanted)),)).fetchone()[0]
                payloads.update(json.loads(packed))

        def payload(row):
            key = row["id"]
            if key not in payloads:
                if len(payloads) >= 4096:
                    payloads.clear()
                payloads[key] = conn.execute(
                    "select payload_json from scene_observations where id=?", (key,)).fetchone()[0]
            if isinstance(payloads[key], str):
                payloads[key] = json.loads(payloads[key])
            return payloads[key]

        def overlaps(other):
            return other is not None and _overlap(item, other) >= SUBJECT_MATCH_OVERLAP

        def known(row):
            # A sighting acquired after a gap says nothing of what came before it.
            return payload(row) if captured > _association_barrier(payload(row)) else None

        def history(edge, further):
            # The sighting next to the silence, with one further from ``item``
            # to read speed from and the furthest one to confirm rest.
            older = far = None
            for row in further:
                spread = abs(row["captured_epoch"] - edge["captured_epoch"])
                if spread > SUBJECT_HISTORY_MAX_SECONDS:
                    break
                if spread >= SUBJECT_HISTORY_MIN_SECONDS:
                    older, far = older or row, row
            return (edge, older, far) if older is not None and known(edge) is not None else None

        def on_path(edge, older, far):
            hidden = captured - edge["captured_epoch"]
            if abs(hidden) > SUBJECT_PATH_SECONDS:
                return False
            expected = _box_moved_on(payload(edge), payload(older),
                                     hidden / (edge["captured_epoch"] - older["captured_epoch"]))
            return expected is not None and _near_expected(item, payload(edge), expected)

        def rested(edge, older, far):
            return overlaps(payload(edge)) and all(
                _overlap(payload(edge), payload(row)) >= STATIONARY_BOX_OVERLAP
                for row in {older["id"]: older, far["id"]: far}.values())

        def sides_of(seen):
            # The nearest sighting on each side, with the ones further out.
            # A sighting of the other clock stamped in this frame counts as before.
            before = [row for row in seen if row["captured_epoch"] <= captured]
            after = [row for row in seen if row["captured_epoch"] > captured]
            return ([(captured - before[-1]["captured_epoch"], before[-1], before[-2::-1])] if before else []), (
                [(after[0]["captured_epoch"] - captured, after[0], after[1:])] if after else [])

        def live_only(object_id):
            if object_id not in not_live:
                not_live[object_id] = conn.execute(SUBJECT_NOT_LIVE_SQL, (object_id,)).fetchone() is not None
            return not not_live[object_id]

        def direct_evidence(sides, limit=direct):
            near = [(gap, found) for gap, row, _ in sum(sides, [])
                    if gap <= limit and (found := known(row)) is not None]
            close = [(gap, found) for gap, found in near if gap <= SUBJECT_DIRECT_SECONDS]
            bracketed = len(close) == 2
            if bracketed:
                # Seen shortly before and after: it was between those two places.
                (gap_before, earlier), (gap_after, later) = close
                return near, True, [_box_between(earlier, later, gap_before / (gap_before + gap_after))]
            return near, False, [found for _, found in near]

        def admissible(object_id):
            if object_id not in verdicts:
                nearby = _assignment_sightings(conn, object_id, captured)
                verdicts[object_id] = assignment_verdict(Sighting(None, None, camera, captured, key, item), nearby)
                self._scene_count_assignment(verdicts[object_id])
            return not verdicts[object_id]

        def matching(reach, infer):
            low, high = captured - reach, captured + reach
            if settled and activity:
                # Settling infers rest only from the past. Subsequent
                # sightings contribute only direct evidence or a same frame.
                high = min(high, captured + SUBJECT_DIRECT_SECONDS + .02)
            rows = history_rows.nearby(conn, episode_id, low, high) if history_rows is not None else None
            if rows is None:
                rows = _continuation_rows(conn, episode_id, low, high)
            sightings, apart, matches, untrusted = {}, set(elsewhere), set(), {}
            if len(rows) >= 3:
                prime(rows, apart)
            for row in rows:
                if row["object_id"] in apart:
                    continue
                if abs(row["captured_epoch"] - captured) <= SUBJECT_SAME_FRAME_SECONDS and (
                        row["id"] in same_pass or same_frame_evidence(item, payload(row))):
                    # One pass reports an object once a frame; another pass may
                    # report the same object in that frame with its own box.
                    if row["id"] in same_pass or row["label"] != item["label"] or not overlaps(payload(row)):
                        apart.add(row["object_id"])
                elif (row["label"] == item["label"] and row["captured_epoch"] > barrier
                      and not (gaps and any((row["captured_epoch"] <= end) != (captured <= end) for end in gaps))):
                    # Only a live sighting carries the flag; the payload confirms it.
                    if row["trusted"] == 0 and untrusted_live(payload(row)) and not (
                            live_item and live_only(row["object_id"])):
                        if abs(row["captured_epoch"] - captured) > SUBJECT_DIRECT_SECONDS:
                            continue
                        untrusted.setdefault(row["object_id"], []).append(row)
                    sightings.setdefault(row["object_id"], []).append(row)
            for object_id, seen in sightings.items():
                if object_id in apart:
                    continue
                # Untrusted live places never hide where the main recording saw
                # the subject, and are never extended along a path or by rest.
                doubtful = untrusted.get(object_id)
                inferable = [row for row in seen if row not in doubtful] if doubtful else seen
                inferable_sides = sides_of(inferable)
                # An untrusted live sighting reaches a subject the main
                # recording saw only by direct evidence.
                direct_only = untrusted_item and not live_only(object_id)
                if direct_only and not any(
                        abs(row["captured_epoch"] - captured) <= SUBJECT_DIRECT_SECONDS
                        and clock_class(payload(row)) != "live" for row in seen):
                    # Only next to where the main recording saw it: a chain of
                    # live boxes never carries that subject further.
                    continue
                near, bracketed, spots = direct_evidence(sides_of(seen) if live_item and doubtful else inferable_sides,
                                                         SUBJECT_DIRECT_SECONDS if direct_only else direct)
                if not near and not live_item and doubtful:
                    # The live check saw it first: a main sighting may attach.
                    first_seen = direct_evidence(sides_of(doubtful))[2]
                    if any(overlaps(spot) for spot in first_seen) and live_only(object_id):
                        spots = first_seen
                if settled and direct_only:
                    continue
                if settled:
                    # Only what the first look could not judge: rest beyond the
                    # hidden seconds. Evidence stored since then decides nothing.
                    # The subject that rested there before this one began.
                    before = inferable_sides[0]
                    paths = [found for gap, row, further in before
                             if SUBJECT_PATH_SECONDS < gap <= SUBJECT_REST_SECONDS
                             and (found := history(row, further)) is not None]
                    if not near and any(rested(*found) for found in paths):
                        matches.add(object_id)
                    continue
                if any(overlaps(spot) for spot in spots):
                    if not infer:
                        matches.add(object_id)
                    continue
                if not infer or bracketed or direct_only:
                    continue
                paths = [(gap, found) for gap, row, further in sum(inferable_sides, [])
                         if gap <= SUBJECT_REST_SECONDS and (found := history(row, further)) is not None]
                if any(on_path(*found) for _, found in paths) or (
                        not near and any(rested(*found) for gap, found in paths if gap <= rest_reach)):
                    matches.add(object_id)
            return {object_id for object_id in matches if admissible(object_id)}

        # Most evidence continues a subject sighted moments ago; the wider
        # search runs only when no sighting says where the subject was.
        matches = set() if settled else matching(direct, False)
        if not matches and inferred:
            matches = matching(max(direct, SUBJECT_REST_SECONDS) + SUBJECT_HISTORY_MAX_SECONDS, True)
        return next(iter(matches)) if len(matches) == 1 else None

    def _scene_settle_subject(self, conn, episode_id, object_id, judge):
        """Join a new subject that has stayed put to the one that rested there.

        Its first sighting is judged again as evidence at rest, once the
        subject has been seen for a moment and every sighting of it is where
        it began, against only the subject that rested there before. Nothing is joined when another subject of
        that label stood in the same place in those seconds (two who came out
        together are not told apart by where one stood), or when the rested
        subject was seen elsewhere meanwhile. A subject that moved, or one an
        operator corrected, is left as it is. ``judge`` returns the subject
        that sighting continues. Returns whether it was joined.
        """
        subject = conn.execute("select association_locked,label_override from scene_objects where id=?",
                               (object_id,)).fetchone()
        if subject is None or subject["association_locked"] or subject["label_override"] is not None:
            return False
        bounds = conn.execute(JOIN_SUBJECT_SPAN_SQL, (object_id, object_id)).fetchone()
        # Judged while the subject is new; its first seconds decide.
        if bounds[0] is None or bounds[1] - bounds[0] < SUBJECT_HISTORY_MIN_SECONDS \
                or bounds[1] - bounds[0] > SUBJECT_REST_SECONDS:
            return False
        first, still = bounds
        # A settled match needs a prior sighting in the episode beyond
        # the path window. Pad the seek and leave exact boundaries to judge.
        if not conn.execute("select 1 from scene_observations where episode_id=? "
                            "and captured_epoch between ? and ? limit 1",
                            (episode_id, first - SUBJECT_REST_SECONDS - .02,
                             first - SUBJECT_PATH_SECONDS + .02)).fetchone():
            return False
        # Every sighting so far must be where it began: one that stood a
        # moment and walked off is not shown to be the one that rested there.
        rows = conn.execute("select episode_id,payload_json from scene_observations "
                            "where object_id=? order by captured_epoch", (object_id,))
        initial = rows.fetchone()
        began = json.loads(initial["payload_json"])
        # A box that jitters stays; one that walks off soon overlaps where it
        # began by less than half.
        if any(_overlap(began, json.loads(row["payload_json"])) < SUBJECT_SETTLED_OVERLAP for row in rows):
            return False
        rested = judge(began, first, object_id)
        if rested is None or rested == object_id:
            return False
        nearby = conn.execute(
            "select object_id,payload_json from scene_observations where episode_id=? "
            "and captured_epoch between ? and ? and object_id!=? "
            "and json_extract(payload_json,'$.label')=?",
            (initial["episode_id"], first - SUBJECT_SAME_FRAME_SECONDS, still + SUBJECT_DIRECT_SECONDS,
             object_id, began.get("label"))).fetchall()
        for row in nearby:
            overlap = _overlap(began, json.loads(row["payload_json"]))
            if row["object_id"] == rested:
                # Seen clearly elsewhere meanwhile; a jittering box is not.
                if overlap < SUBJECT_ELSEWHERE_OVERLAP:
                    return False
            elif overlap >= SUBJECT_MATCH_OVERLAP:
                return False
        return self._scene_join_subjects(conn, rested, object_id)

    @timed_scene_phase("explained_subjects_ms")
    def _scene_absorb_explained_subjects(self, conn, episode_id, event_id, gaps):
        """Join subjects whose every sighting a dense track explains.

        Refinement and other passes are grouped once, as they are stored,
        against the sparse evidence of the moment. Tracking stored later shows
        where its object was at every sample; a subject all of whose
        sightings lie on one track, with that track alone there in the
        tracking frames around them, is that object. Only the track's own
        tracked sightings are judged against, a subject that fits more than
        one track is left as it is, and so is one with a track of its own,
        one an operator corrected. Only sightings timed by the main recording
        are judged: live-stream sightings, on another clock, go along with
        their subject, which needs at least one main-recording sighting. A
        sighting with another detection of its own pass beside it
        in its frame is another object's neighbour, never explained. Judged
        once tracking of ``event_id`` has finished, against that event's
        tracks only, when the other passes' evidence is complete too.
        Returns whether any subject was joined.
        """
        plan = getattr(conn, "explained_plan", None)
        if plan is not None and (episode_id, event_id, gaps) != (plan.episode, plan.event, plan.gaps):
            plan = None
        window = self._explained_window(conn, episode_id, event_id, plan)
        if window is None:
            return False
        proposals = plan.proposals if plan is not None and window is plan.window else None
        if proposals is None:
            proposals = self._explained_proposals(window, gaps, plan.decoded if plan else {})
            if proposals is None:
                raise RuntimeError("a finishing track has a sighting outside its own window")
        joined = False
        for retained, subject, count in proposals:
            # Count outside-window sightings and gate every join against
            # current membership, including moves earlier in this loop.
            total = conn.execute("select count(*) from scene_observations where object_id=?", (subject,)).fetchone()[0]
            if total == count:
                joined = self._scene_join_subjects(conn, retained, subject) or joined
        return joined

    def _prepare_explained_subjects(self, conn, episode_id, event_id, tracking):
        """Plan the finishing pass without either lock. Do not pin a WAL snapshot."""
        if not isinstance(tracking.get("state"), str) or tracking["state"] not in FINISHED_TRACKING:
            return
        row = conn.execute(
            "select p.coverage_json,j.coverage_gaps_json from scene_episodes p "
            "join scene_analysis_jobs j on j.episode_id=p.id where p.id=? "
            "and (select count(*) from scene_observations where episode_id=p.id)<=5000",
            (episode_id,)).fetchall()
        if not row:
            return
        gaps = recording_gap_ends([*(json.loads(row[0][0]).get("gaps") or []), *json.loads(row[0][1]),
                                   *(tracking.get("coverage_gaps") or [])])
        window = self._explained_window(conn, episode_id, event_id)
        if window is None or len(window.payloads.encode("utf-8")) > 16 * 1024 * 1024:
            return
        # A partial final batch normally extends the track. Decode the
        # history here too, but only reuse a payload by its exact JSON text.
        decoded = {raw: json.loads(raw) for raw in window.payloads.split("\0") if raw}
        proposals = None if tracking.get("scene_observations") else self._explained_proposals(window, gaps, decoded)
        conn.explained_plan = _ExplainedPlan(episode_id, event_id, gaps, window, decoded, proposals)

    @staticmethod
    def _explained_window(conn, episode_id, event_id, plan=None):
        # An identity can span cameras and tracking runs. Keep the
        # finishing event's track order, including ties, exactly as stored.
        ordered = conn.execute(
            "select json_group_array(json_array(id,object_id,track_key,printf('%!.26g',captured_epoch))) "
            "from (select o.id,o.object_id,o.track_key,o.captured_epoch "
            "from scene_observations o join scene_objects s on s.id=o.object_id "
            "where o.episode_id=? and o.event_id=? and o.track_key like '%:tracking:%' "
            "and s.association_locked=0 and s.label_override is null order by o.captured_epoch)",
            (episode_id, event_id)).fetchone()[0]
        if plan is not None and plan.window.ordered == ordered:
            members, low, high = plan.window.members, plan.window.low, plan.window.high
        else:
            members = {}
            for observation, subject, key, epoch in json.loads(ordered):
                members.setdefault((subject, key), []).append((float(epoch), observation))
            members = {key: track for key, track in members.items() if len(track) >= 2}
            if not members:
                return None
            low = min(track[0][0] for track in members.values()) - EXPLAINED_OTHER_SECONDS
            high = max(track[-1][0] for track in members.values()) + EXPLAINED_OTHER_SECONDS
        # Both aggregates consume the same rows in the same order. Keep the
        # raw JSON text for comparison, without parsing each payload in
        # SQLite. Revalidate every input while holding the writer.
        rows, payloads = conn.execute(
            "select json_group_array(json_array(o.id,o.object_id,printf('%!.26g',o.captured_epoch),"
            "o.track_key,s.association_locked or s.label_override is not null)),"
            # JSON escapes NUL. Keep the aggregate as text so SQLite
            # also decodes the separator correctly on UTF-16 archives.
            "group_concat(o.payload_json,char(0)) "
            "from scene_observations o join scene_objects s on s.id=o.object_id "
            "where o.episode_id=? and o.captured_epoch between ? and ?", (episode_id, low, high)).fetchall()[0]
        window = _ExplainedWindow(ordered, members, low, high, rows, payloads or "")
        return plan.window if plan is not None and window == plan.window else window

    @staticmethod
    def _explained_proposals(window, gaps, decoded):
        tracks = window.members
        if not window.payloads:
            return None
        # Keep every sighting in the frame index. A dense track may span
        # thousands of frames, but only a few near a candidate need boxes.
        sightings, raw_by_id = [], {}
        for (oid, subject, epoch, key, corrected), raw in zip(
                json.loads(window.rows), window.payloads.split("\0"), strict=True):
            sightings.append((oid, subject, float(epoch), key, bool(corrected)))
            raw_by_id[oid] = raw
        # Read-ahead uses autocommit. An edit between the two reads
        # can remove a track. Only a complete plan can be reused.
        if any(oid not in raw_by_id for track in tracks.values() for _, oid in track):
            return None

        # IDs are stable only within this window. Across the read-ahead and
        # the finishing write reuse a decode only for the exact stored text.
        payloads = {}

        def payload(oid):
            if oid not in payloads:
                raw = raw_by_id[oid]
                payloads[oid] = decoded[raw] if raw in decoded else json.loads(raw)
            return payloads[oid]

        def sample_at(entry):
            return entry[0], payload(entry[1])

        times_by_track = {key: [epoch for epoch, _ in track] for key, track in tracks.items()}
        tracked_subjects = {object_id for object_id, _ in tracks}
        candidates = {}
        for observation_id, object_id, captured, track_key, corrected in sightings:
            if object_id not in tracked_subjects:
                item = payload(observation_id)
                candidates.setdefault(object_id, []).append((captured, track_key, item, corrected, observation_id))
        # Every detection by frame, whichever pass reported it.
        frame_epochs = sorted((captured, index) for index, (_, _, captured, _, _) in enumerate(sightings))

        def in_frame(captured):
            start = bisect.bisect_left(frame_epochs, (captured - SUBJECT_SAME_FRAME_SECONDS, -1))
            for position in range(start, len(frame_epochs)):
                epoch, index = frame_epochs[position]
                if epoch > captured + SUBJECT_SAME_FRAME_SECONDS:
                    break
                oid, subject, _, key, _ = sightings[index]
                yield oid, subject, key, payload(oid)

        # The geometry is shared with the repair (scene_association.py).
        kin, place, tracking_pass = _kin, _place, _tracking_pass

        def alone(object_id, subject, frame_epoch, track_item):
            # Any other detection of the tracking pass near the track there.
            for _, other_id, other_key, other in in_frame(frame_epoch):
                if (other_id in (object_id, subject) or not tracking_pass(other_key, other)
                        or not kin(track_item.get("label"), other.get("label"))):
                    continue
                if _overlap(other, track_item) >= EXPLAINED_RIVAL_OVERLAP:
                    return False
            return True

        def single(observation_id, captured, track_key, item):
            return _single(observation_id, track_key, item,
                           ((other_id, other_key, other) for other_id, _, other_key, other in in_frame(captured)))

        def continuous(captured, item, epoch, sample):
            return (captured > _association_barrier(sample) and epoch > _association_barrier(item)
                    and recording_span(epoch, gaps) == recording_span(captured, gaps))

        def explains(object_id, track, times, subject, seen):
            label = payload(track[0][1]).get("label")
            reach = EXPLAINED_VEHICLE_SECONDS if label in EXPLAINED_VEHICLE_LABELS else EXPLAINED_OTHER_SECONDS
            judged = 0
            for captured, track_key, item, corrected, observation_id in seen:
                if corrected or ":tracking:" in str(track_key or "") or item.get("label") != label:
                    return False
                if item.get("frame_source") not in EXPLAINED_MAIN_SOURCES:
                    # A live sighting goes along only when it is near the
                    # track around its time, allowing for the live clock.
                    index = bisect.bisect_left(times, captured - LIVE_COVER_SECONDS)
                    if not any(abs(epoch - captured) <= LIVE_COVER_SECONDS
                               and continuous(captured, item, epoch, entry) and _live_near(item, entry)
                               for epoch, entry in map(sample_at, track[index:index + 64])):
                        return False
                    continue
                judged += 1
                if not single(observation_id, captured, track_key, item):
                    return False
                index = bisect.bisect_left(times, captured - SUBJECT_SAME_FRAME_SECONDS)
                same = []
                for position in range(index, len(track)):
                    entry = track[position]
                    if entry[0] - captured > SUBJECT_SAME_FRAME_SECONDS:
                        break
                    if abs(entry[0] - captured) <= SUBJECT_SAME_FRAME_SECONDS:
                        same.append(sample_at(entry))
                if same:
                    # The tracking pass reports an object once a frame: its
                    # other detection in that frame is another object.
                    if tracking_pass(track_key, item):
                        return False
                    # Seen in a tracked frame: there, and nowhere else.
                    if not all(continuous(captured, item, epoch, sample) and place(item, sample)
                               for epoch, sample in same):
                        return False
                    if not alone(object_id, subject, same[0][0], same[0][1]):
                        return False
                    continue
                before = sample_at(track[index - 1]) if index > 0 else None
                after = sample_at(track[index]) if index < len(track) else None
                if before is not None and after is not None:
                    if captured - before[0] > reach or after[0] - captured > reach:
                        return False
                    expected = _box_between(before[1], after[1], (captured - before[0]) / (after[0] - before[0]))
                    frames = (before, after)
                else:
                    edge = before or after
                    if edge is None or abs(edge[0] - captured) > EXPLAINED_END_SECONDS:
                        return False
                    expected, frames = edge[1], (edge,)
                if expected is None or not place(item, expected):
                    return False
                if not all(continuous(captured, item, epoch, frame_item)
                           and alone(object_id, subject, epoch, frame_item) for epoch, frame_item in frames):
                    return False
            return judged > 0

        proposals = []
        for subject, seen in candidates.items():
            main = [entry[0] for entry in seen if entry[2].get("frame_source") in EXPLAINED_MAIN_SOURCES]
            if not main:
                continue
            first, last = min(main), max(main)
            fits = [key[0] for key, track in tracks.items()
                    if track[0][0] - EXPLAINED_END_SECONDS <= first
                    and last <= track[-1][0] + EXPLAINED_END_SECONDS
                    and explains(key[0], track, times_by_track[key], subject, seen)]
            if len(fits) == 1:
                proposals.append((fits[0], subject, len(seen)))
        return proposals

    @staticmethod
    def _scene_possible_claims(conn, episode_id, claims):
        """Skip sightings that cannot explain an untracked singleton.

        Joins can remove singletons, never create them. They can only move
        a subject's start earlier. Use those facts to rule out work, leaving
        each possible match to the normal judge in the original order.
        """
        earliest = min(min(since, captured - 2 * SUBJECT_PATH_SECONDS)
                       for _, since, captured, _, _ in claims)
        latest = max(claim[2] for claim in claims)
        rows = conn.execute(
            "select o.captured_epoch,json_extract(o.payload_json,'$.label') from scene_observations o "
            "where o.episode_id=? and o.captured_epoch between ? and ? and o.track_key='' "
            "and not exists (select 1 from scene_observations x where x.object_id=o.object_id and x.id!=o.id) "
            "order by o.captured_epoch limit 257", (episode_id, earliest, latest)).fetchall()
        if not rows:
            return
        if len(rows) > 256:
            # A partial list cannot rule out any claim.
            yield from claims
            return
        by_label = {}
        for epoch, label in rows:
            by_label.setdefault(label, []).append(epoch)
        starts = {}
        for claim in claims:
            observation, since, captured, subject, label = claim
            if not isinstance(label, str):
                yield claim
                continue
            times = by_label.get(label, ())
            stop = bisect.bisect_left(times, captured)
            if not stop:
                continue
            if times[stop - 1] > since:
                yield claim  # Direct evidence between these two sightings.
                continue
            # Only the first seconds of a subject can infer an earlier path.
            # A join may have changed its ID since the claim was enqueued.
            if subject not in starts:
                starts[subject] = conn.execute(
                    "select min(captured_epoch) from scene_observations where object_id="
                    "(select object_id from scene_observations where id=?)", (observation,)).fetchone()[0]
            began = starts[subject]
            if began is None or (captured - began <= SUBJECT_PATH_SECONDS and times[0] < began):
                yield claim

    def _scene_claim_glimpses(self, conn, episode_id, observation_id, since, judge):
        """Join the glimpses a subject's stored sighting shows to be that subject.

        A glimpse is an untracked detection that is a subject by itself.
        Stored before this subject was known to be there, it could not
        continue it then. A glimpse that now falls between this sighting and
        the subject's one before it, at ``since``, is judged again on direct
        evidence. While this subject's path is new, the glimpses in the
        seconds before it began are judged again in full. ``judge`` returns
        the subject a stored sighting continues. Nothing with a track or a
        second sighting is claimed: one sighting next to this subject says
        nothing of where the rest of that one was, or will be.
        """
        sighting = conn.execute("select object_id,captured_epoch,json_extract(payload_json,'$.label') as label "
                                "from scene_observations where id=?", (observation_id,)).fetchone()
        object_id, captured, label = sighting["object_id"], sighting["captured_epoch"], sighting["label"]
        # Only a glimpse within reach of either sighting can be direct evidence.
        windows = [(since, captured, since + SUBJECT_DIRECT_SECONDS, captured - SUBJECT_DIRECT_SECONDS, False)
                   ] if since < captured else []
        began = conn.execute("select min(captured_epoch) from scene_observations where object_id=?",
                             (object_id,)).fetchone()[0]
        if began is not None and SUBJECT_HISTORY_MIN_SECONDS <= captured - began <= SUBJECT_PATH_SECONDS:
            windows.append((began - SUBJECT_PATH_SECONDS, began, began, began, True))
        for start, end, early, late, inferred in windows:
            glimpses = conn.execute(
                "select o.object_id,o.captured_epoch,o.payload_json from scene_observations o "
                "where o.episode_id=? and o.captured_epoch>? and o.captured_epoch<? "
                "and (o.captured_epoch<=? or o.captured_epoch>=?) and o.object_id!=? and o.track_key='' "
                "and json_extract(o.payload_json,'$.label')=? "
                "and not exists(select 1 from scene_observations x where x.object_id=o.object_id and x.id!=o.id) "
                "order by o.captured_epoch desc",
                (episode_id, start, end, early, late, object_id, label)).fetchall()
            for glimpse in glimpses:
                if judge(json.loads(glimpse["payload_json"]), glimpse["captured_epoch"], glimpse["object_id"],
                         inferred) == object_id:
                    self._scene_join_subjects(conn, object_id, glimpse["object_id"])

    def _scene_merge_shared_objects(self, conn, incident_id):
        # Overlapping episode windows may retain separate associations to one
        # acquired frame. Once the incidents merge, that shared frame supports
        # one subject unless an operator correction forbids the association.
        rows=conn.execute("select o.id,o.object_id,coalesce(json_extract(o.payload_json,'$.source_observation_id'),o.id) as source_id "
                          "from scene_observations o join scene_episodes p on p.id=o.episode_id where p.incident_id=? "
                          "order by o.captured_epoch,o.id",(incident_id,)).fetchall()
        # Only a whole-subject join can move sightings in this writer. Keep
        # each original group mapped to its current owner, saving one lookup
        # per sighting. An emptied subject can later receive a different group.
        owners = {row["object_id"]: row["object_id"] for row in rows}
        groups = {owner: [owner] for owner in owners}
        seen, refusals = {}, {}
        for row in rows:
            current = owners[row["object_id"]]
            # The first encounter fixes this source's target, even if that
            # subject subsequently lost all its sightings to another one.
            retained = seen.setdefault(row["source_id"], current)
            if retained == current:
                continue
            if self._scene_join_subjects(conn, retained, current, refusals=refusals):
                for original in groups[current]:
                    owners[original] = retained
                groups[retained].extend(groups[current])
                groups[current].clear()
                # Either side's new history can change even an off-track
                # refusal. Never carry a verdict across a membership change.
                refusals.clear()

    @staticmethod
    def _scene_decision_row(observation_id, item, *, legacy=False, known_decisions=()):
        """Build one policy interpretation without rewriting acquired evidence."""
        explicit = "alert_eligible" in item
        if not explicit and not (legacy and "incident_eligible" in item):
            return None
        decision = {"label": item["label"],
                    "eligible": bool(item["alert_eligible"] if explicit else item["incident_eligible"]),
                    "reasons": item.get("alert_reasons", item.get("incident_ineligible_reasons", [])),
                    "zones": item.get("zones", [])}
        payload = _json(decision)
        source = "explicit" if explicit else "legacy"
        decision_id = hashlib.sha256(_json([observation_id, source, decision]).encode()).hexdigest()
        if decision_id in known_decisions:
            return None
        return decision_id, observation_id, source, payload

    def _scene_record_decision(self, conn, observation_id, item, *, legacy=False, retrospective=False):
        row = self._scene_decision_row(observation_id, item, legacy=legacy)
        return row is not None and self._scene_store_decisions(conn, [row], retrospective)

    def _scene_store_decisions(self, conn, rows, retrospective):
        """Fold decisions in candidate order. Never mark a replayed live decision."""
        changed = False
        for start in range(0, len(rows), 200):
            page = rows[start:start + 200]
            # The insert triggers conservatively invalidate every owner. A
            # pure retrospective append leaves their live sets unchanged.
            # Context observations can belong to events other than the anchor.
            preserved = []
            if retrospective:
                preserved = conn.execute(
                    "select event_id,outcomes from scene_live_outcomes where outcomes is not null and event_id in ("
                    "select o.event_id from json_each(?) k cross join scene_observations o on o.id=k.value)",
                    (_json([row[1] for row in page]),),
                ).fetchall()
            # The alert trigger uses decision rowid to break ties. RETURNING
            # order does not matter, only which IDs were inserted by this pass.
            added = {r[0] for r in conn.execute(
                "insert or ignore into scene_observation_decisions values "
                + ",".join(["(?,?,?,?)"] * len(page)) + " returning id",
                [value for row in page for value in row],
            )}
            if not added:
                continue
            changed = True
            if not retrospective:
                added = {key for key, obs, source, payload in page if key in added
                         and self._scene_regrouping_pinned(conn, obs, source, payload)}
            if added:
                marks = conn.execute("insert or ignore into scene_retrospective_decisions "
                                     "select value from json_each(?)", (_json(sorted(added)),))
                if preserved and marks.rowcount == len(added):
                    conn.executemany(
                        "insert or ignore into scene_live_outcomes(event_id,outcomes) "
                        "select event_id,? from scene_alert_state where event_id=?",
                        [(data, event) for event, data in preserved],
                    )
        return changed

    def _scene_regrouping_pinned(self, conn, observation_id, source, payload):
        """Whether the repair pinned this observation's outcome: a relabelled decision stays marked."""
        if not self._scene_regrouping_pins_present:
            if self._scene_regrouping_pins_present is None:
                self._scene_regrouping_pins_present = conn.execute(
                    "select 1 from scene_regrouping_pins limit 1").fetchone() is not None
            if not self._scene_regrouping_pins_present:
                return False
        return conn.execute("select 1 from scene_regrouping_pins where observation_id=? and source=? "
                            "and outcome=json_remove(?,'$.label')", (observation_id, source, payload)).fetchone() is not None

    @staticmethod
    def _scene_candidates(row, objects=None):
        row = dict(row)
        at = _epoch(row["created_at"])
        objects = _objects(row.get("objects_json")) if objects is None else objects
        candidates = []
        presentation = []
        for index, item in enumerate(objects):
            # A promoted box uses the new picture's coordinates but retains
            # the original detection time. Never acquire or match it again
            # when a later refinement keeps that picture.
            if item.get("label") and not item.get("snapshot_presentation_only"):
                presentation.append((index, dict(item)))
            if item.get("status") == "scene_observations":
                candidates.extend((None, dict(o)) for o in item.get("observations", []) if isinstance(o,dict) and o.get("label"))
            if item.get("status") == "object_tracking" and isinstance(item.get("object_tracking"),dict):
                candidates.extend((None, dict(o)) for o in item["object_tracking"].get("scene_observations",[]) if isinstance(o,dict) and o.get("label"))
        if not candidates:
            candidates=presentation
        else:
            # Raw acquisition owns model observations. A consensus label or
            # cover promotion is interpretation, never an extra detected object.
            # Attach a cover only to a matching source frame and geometry.
            for index, cover in presentation:
                if cover.get("snapshot_visible") is False:
                    continue
                cover_absolute=cover.get("captured_at_epoch",cover.get("snapshot_captured_at"))
                cover_at=_epoch(cover_absolute,at) if cover_absolute is not None else at+float(cover.get("temporal_sample_offset_seconds",0) or 0)
                matches=[]
                for position,(_, candidate) in enumerate(candidates):
                    if candidate.get("snapshot_visible") is False:
                        continue
                    absolute=candidate.get("captured_at_epoch",candidate.get("frame_captured_at_epoch",candidate.get("captured_at")))
                    candidate_at=_epoch(absolute,at) if absolute is not None else at+float(candidate.get("offset_seconds",0) or 0)
                    if abs(candidate_at-cover_at)<=0.05 and _overlap(candidate,cover)>=0.95:
                        matches.append(position)
                # Repeated copies of the same acquisition frame are one
                # match, not ambiguous evidence. Attach its image to each copy.
                matched_frames={(candidates[p][1].get("frame_source","legacy"),
                                 _json({k:float(v) for k,v in candidates[p][1].get("box",{}).items()}),
                                 candidates[p][1].get("captured_at_epoch",candidates[p][1].get("frame_captured_at_epoch",candidates[p][1].get("captured_at"))),
                                 candidates[p][1].get("offset_seconds",0),
                                 candidates[p][1].get("label")) for p in matches}
                if len(matched_frames)==1:
                    for position in matches:
                        candidates[position]=(index,{**candidates[position][1],"snapshot_path":row.get("snapshot_path") or ""})
        return objects, candidates, presentation

    def _scene_refresh_alerts(self, conn, event_id):
        """Store the event's alert decisions; return whether they changed (``_scene_refresh_alerts_many``)."""
        return self._scene_refresh_alerts_many(conn, (event_id,))[int(event_id)].changed

    @timed_scene_phase("alert_refresh_ms")
    def _scene_refresh_alerts_many(self, conn, event_ids):
        """Store the events' alert decisions; return each event's ``AlertRefresh``, by event id.

        Explicit decisions supersede legacy ones for the same subject. One
        alert remains per subject and policy outcome, positioned at its first
        observation and carrying its latest. Decision payloads are canonical
        JSON with exactly label/eligible/reasons/zones, so the payload without
        its label identifies the policy outcome. Each event is computed from
        its own sightings and decisions only; a fixed number of statements
        serves any number of events.
        """
        given = {int(event_id): event_id for event_id in event_ids}
        if not given:
            return {}
        ids = sorted(given)
        events = {"events": json.dumps(ids)}
        # Every refresh takes its events off the queue the subject trigger fills.
        conn.execute("delete from scene_alert_dirty_events where event_id in " + ALERT_EVENTS, events)
        missing = conn.execute("select json_group_array(value) from json_each(:events) "
                               "where value not in (select event_id from scene_alert_state)", events).fetchone()[0]
        if missing != "[]":
            conn.execute("insert or ignore into scene_alert_state select value from json_each(:events)", {"events": missing})
            _rebuild_alert_entries(conn, missing)
        entries = {event_id: [] for event_id in ids}
        for event_id, rank, *entry in json.loads(conn.execute(ALERT_ENTRIES_SQL, events).fetchone()[0]):
            entries[event_id].append((rank, *entry))
        # An outcome only analysis requested after the fact reached is marked:
        # the page shows it, notifications ignore it. Events without such
        # decisions keep their payload byte for byte.
        retrospective, live = _live_outcomes(conn, ids)
        superseded = {}
        if retrospective:
            # A live explicit decision supersedes every legacy outcome for
            # that subject in that event. Only a live legacy decision without
            # one can require the fallback. SQL still checks for retrospective
            # explicit decisions and resolves visibility ties.
            legacy = {(event, subject) for event, subject, explicit, _ in live if not explicit}
            explicit_live = {(event, subject) for event, subject, explicit, _ in live if explicit}
            # The winning entries are explicit for a subject if and only if
            # it has an explicit decision. A legacy subject with no such
            # replacement needs no scan of the event's decision history.
            explicit = {(event, subject) for event, rows in entries.items()
                        for _, subject, _, _, is_explicit, _ in rows if is_explicit}
            candidates = {event for event, _ in (legacy - explicit_live) & explicit}
            if candidates:
                params = {"events": json.dumps(sorted(candidates))}
                rows = conn.execute(LIVE_SUPERSEDED_EVENTS_SQL, params).fetchone()[0]
                for event_id, rank, *row in json.loads(rows):
                    superseded.setdefault(event_id, []).append((rank, *row))
        old = {int(event_id): payload for event_id, payload in json.loads(conn.execute(
            "select json_group_object(event_id,payload_json) from scene_alert_decisions where event_id in " + ALERT_EVENTS,
            events).fetchone()[0]).items()}
        results, writes = {}, {}
        for event_id in ids:
            alerts, outcomes = [], {}
            for _, object_id, last_observation, outcome, explicit, payload in sorted(entries[event_id]):
                alert = {**json.loads(payload), "object_id": object_id, "observation_id": last_observation}
                if event_id in retrospective and (event_id, object_id, explicit, outcome) not in live:
                    alert["retrospective"] = True
                else:
                    outcomes.setdefault(outcome, set()).add((object_id, bool(explicit)))
                alerts.append(alert)
            alert_payload = {"event_id": given[event_id], "objects": alerts,
                             "eligible": any(o["eligible"] for o in alerts)}
            if superseded.get(event_id):
                alert_payload["live_superseded_objects"] = [
                    {**json.loads(payload), "object_id": object_id, "observation_id": observation_id}
                    for _, object_id, payload, observation_id, _ in sorted(superseded[event_id])]
                for _, object_id, _, _, outcome in superseded[event_id]:
                    outcomes.setdefault(outcome, set()).add((object_id, False))
            alert_payload = _json(alert_payload)
            changed = old.get(event_id) != alert_payload
            if changed:
                writes[str(event_id)] = alert_payload
            results[event_id] = AlertRefresh(changed, json.loads(alert_payload), outcomes)
        if writes:
            conn.execute("insert into scene_alert_decisions(event_id,payload_json) "
                         "select cast(key as integer),value from json_each(?) where true "
                         "on conflict(event_id) do update set payload_json=excluded.payload_json", (json.dumps(writes),))
        return results

    def refresh_dirty_scene_alerts(self, *, incidents=4):
        """Rebuild the alert decisions of events whose sightings changed subject; return how many.

        Up to ``incidents`` incidents, each in its own transaction. An
        incident whose decisions changed moves its revision once, without a
        notification: a rebuild is not a new observation. An incident whose
        rebuild fails rolls back and its queued events are passed over for
        ``ALERT_DRAIN_RETRY_SECONDS``, so the others still drain.
        """
        now=time.monotonic()
        passed=self._scene_alert_drain_passed
        for event_id,until in list(passed.items()):
            if until<=now:
                passed.pop(event_id,None)
        skip=json.dumps(sorted(passed))
        # An empty queue, the usual case, takes neither the lock nor the writer.
        with polling_connection(self.db_path) as conn:
            if conn.execute(ALERT_DRAIN_NEXT_SQL+" limit 1",(skip,)).fetchone() is None:
                return 0
        refreshed=0
        for _ in range(max(0,int(incidents))):
            events=[]
            try:
                with self._lock,self._connect() as conn:
                    conn.execute("begin immediate")
                    incident_id=None
                    while incident_id is None:
                        first=conn.execute(ALERT_DRAIN_NEXT_SQL+" order by d.event_id limit 1",(skip,)).fetchone()
                        if first is None:
                            return refreshed
                        events=[first[0]]
                        owner=conn.execute("select p.incident_id from scene_event_membership m join scene_episodes p "
                                           "on p.id=m.episode_id where m.event_id=?",(first[0],)).fetchone()
                        if owner is None:
                            conn.execute("delete from scene_alert_dirty_events where event_id=?",(first[0],))
                            continue
                        incident_id=owner[0]
                    events=[row[0] for row in conn.execute(INCIDENT_DIRTY_EVENTS_SQL,(incident_id,))] or events
                    refreshed+=self._scene_refresh_incident_alerts(conn,incident_id,notify=False)[0]
            except Exception:
                if not events:
                    # No event to blame, such as a busy writer: the worker logs it and polls again.
                    raise
                until=time.monotonic()+ALERT_DRAIN_RETRY_SECONDS
                passed.update((event_id,until) for event_id in events)
                skip=json.dumps(sorted(passed))
                counts=self._scene_association_counts
                counts["alert_drain_failures"]=counts.get("alert_drain_failures",0)+1
                if time.monotonic()>=self._scene_alert_drain_next_log:
                    self._scene_alert_drain_next_log=time.monotonic()+ALERT_DRAIN_LOG_SECONDS
                    LOGGER.exception("alert rebuild failed for %d queued event(s); retrying in %ds",
                                     len(events),ALERT_DRAIN_RETRY_SECONDS)
        return refreshed

    def _scene_refresh_incident_alerts(self, conn, incident_id, *, notify=None):
        """Refresh the incident's queued events; return (events, whether any decisions changed).

        With ``notify`` a bool, a change moves the incident's revision once.
        """
        events=[row[0] for row in conn.execute(INCIDENT_DIRTY_EVENTS_SQL,(incident_id,))]
        changed=False
        for event_id in events:
            changed=self._scene_refresh_alerts(conn,event_id) or changed
        if changed and notify is not None:
            self._scene_changed(conn,incident_id,notify=notify)
        return len(events),changed

    @staticmethod
    def _scene_rebuild_alert_entries(conn, event_id):
        _rebuild_alert_entries(conn, json.dumps([int(event_id)]))

    def _scene_snapshot_available(self, conn, path):
        # An observation may offer its own frame, independently of the
        # top-level event image. Check during the same write transaction.
        return not self._snapshot_deletion_claimed(conn, path) and not conn.execute(
            "select 1 from scene_expired_snapshots where snapshot_path=?", (path,),
        ).fetchone()

    @staticmethod
    def _register_scene_snapshot(conn, path, camera_id, captured, row, item):
        # A retained observation can gain its image on replay. The new
        # reference must extend an existing asset's lifetime too.
        size = max(0, int(item.get("snapshot_size_bytes") or row.get("snapshot_size_bytes") or 0))
        conn.execute(
            "insert into scene_snapshot_assets values(?,?,?,?) on conflict(snapshot_path) do update "
            "set created_at=max(created_at,excluded.created_at),"
            "snapshot_size_bytes=max(snapshot_size_bytes,excluded.snapshot_size_bytes)",
            (path, camera_id, _iso(captured), size),
        )

    @timed_scene_phase("scene_project_ms", "scene_project_sql_ms")
    def _scene_project(self, conn, row, *, historical=False, notify=True, activity=True, force_revision=False,
                       activity_epoch=None, target_episode_id=None, context_only=False, defer_alerts=False,
                       objects=None, evidence_notify=True, retrospective=False, scene=None, inserted=None,
                       episode=None):
        row = dict(row)
        at = _epoch(row["created_at"])
        event_id, camera_id = int(row["id"]), str(row["camera_id"])
        # Projection only adds snapshot links. Track this event's additions
        # here instead of rereading every earlier sighting at both ends.
        semantic_media_added = False
        if episode is None:
            episode = conn.execute("select p.* from scene_episodes p join scene_event_membership m "
                                   "on m.episode_id=p.id where m.event_id=?", (event_id,)).fetchone()
        new_event = episode is None
        if episode is None and target_episode_id is not None:
            episode = conn.execute("select * from scene_episodes where id=?", (target_episode_id,)).fetchone()
        if new_event:
            continued_incident = None
            if episode is None:
                episode = _continuing_episode(conn, camera_id, at)
                if episode is not None and at - float(episode["start_epoch"]) >= MAX_SCENE_EPISODE_SECONDS:
                    conn.execute("update scene_episodes set boundary_locked=1 where id=?", (episode["id"],))
                    continued_incident, episode = episode["incident_id"], None
            if episode is None:
                incident_id, episode_id = continued_incident or "incident-"+uuid.uuid4().hex, "episode-"+uuid.uuid4().hex
                if continued_incident is None:
                    conn.execute("insert into scene_incidents(id,start_epoch,end_epoch,historical,state) values(?,?,?,?,?)",
                                 (incident_id, at, at, int(historical), "complete" if historical else "active"))
                coverage = {"state": "historical" if historical else "incomplete", "analyzed_through": None,
                            "gaps": [], "reason": "legacy evidence only" if historical else "analysis pending"}
                conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,coverage_json) "
                             "values(?,?,?,?,?,?,?)", (episode_id,incident_id,camera_id,at,at,at,_json(coverage)))
                self._note_scene_camera(conn, camera_id)
                episode = conn.execute("select * from scene_episodes where id=?", (episode_id,)).fetchone()
            conn.execute("insert into scene_event_membership values(?,?)", (event_id,episode["id"]))
            conn.execute("insert or ignore into scene_aliases values(?,?)", (f"incident-{camera_id}-{event_id}", episode["incident_id"]))
        episode_id, incident_id = episode["id"], episode["incident_id"]
        # Keys an automatic move left in two subjects: their sightings are
        # judged as keyless, so replay does not join the halves back.
        demoted = {r[0] for r in conn.execute(
            "select track_key from scene_demoted_track_keys where episode_id=?", (episode_id,))}
        objects, candidates, presentation = scene if scene is not None else self._scene_candidates(row, objects)
        conn.count_phase_items("projection_candidates_count", len(candidates))
        changed = new_event or force_revision
        cover_observations = {}
        earliest = latest = at
        active_at = float(activity_epoch) if activity_epoch is not None else float(episode["last_activity_epoch"])
        def captured_epoch(item):
            absolute = item.get("captured_at_epoch", item.get("frame_captured_at_epoch",item.get("captured_at", item.get("snapshot_captured_at"))))
            if absolute is None:
                return at + float(item.get("offset_seconds",item.get("temporal_sample_offset_seconds",0)) or 0)
            return _epoch(absolute, at)

        def scene_track_key(item):
            track = item.get("scene_track_key", item.get("track_id"))
            return f"{event_id}:{track}" if track is not None else ""

        # One pass reports an object once a frame, so the other new sightings
        # of a frame are other subjects, whether stored yet or not. Evidence
        # the event already held came from an earlier pass.
        frames = []
        for position, (_, item) in enumerate(candidates):
            try:
                if float(item.get("confidence") or 0) > 0:
                    frames.append((captured_epoch(item), position, item))
            except (ValueError, TypeError):
                continue
        frames.sort(key=lambda entry: entry[:2])
        frame_epochs = [entry[0] for entry in frames]
        gap_ends, claims, stored, disputed, earlier_pass, rival_subjects = [], [], set(), set(), {}, {}
        settling = []
        late_sighting = False

        # Source ownership and recorded decisions are stable for a projection.
        # A subject join can change aliases, invalidating the replay shortcut.
        sources = {}
        for captured, _, item in frames:
            try:
                sources[id(item)] = observation_identity(camera_id, captured, item)
            except (ValueError, TypeError):
                # Preserve validation in the candidate loop for malformed boxes.
                continue
        owners = {}
        replays = {}
        # Only cache positive lookups for this projection. Several track keys
        # can name the same subject and even a keyless sighting advances it.
        alias_subjects, last_seen = {}, {}

        # Context and on-demand passes can both look back through the
        # rest window. Reuse the same bounded slice during insertion only.
        # Claims, joins and settling can change ownership. Only the original
        # observation payload is immutable across all those judgments.
        payloads = {}
        history_rows = _ProjectionHistory() if (context_only or retrospective) and len(candidates) >= 4 else None

        def invalidate_assignments():
            nonlocal history_rows
            history_rows = None
            replays.clear()
            alias_subjects.clear()
            last_seen.clear()

        if sources:
            rows = conn.execute(
                "select json_group_array(json_array(o.id,o.episode_id,o.snapshot_path!='',o.recording_path!='',"
                "a.track_key,json((select json_group_array(d.id) from scene_observation_decisions d "
                "where d.observation_id=o.id)))) "
                "from json_each(?) k cross join scene_observations o on o.id=k.value "
                "left join scene_track_aliases a on a.episode_id=o.episode_id and a.track_key=o.track_key "
                "and a.object_id=o.object_id", (_json(list(set(sources.values()))),)).fetchone()[0]
            for source, owner, snapshot, recording, alias, decisions in json.loads(rows):
                owners[source] = owner
                if owner == episode_id and (recording or not getattr(conn, "recording_verdicts", None)):
                    replays[source] = (snapshot, alias, decisions)

        facets, zones = set(), {}
        pending_decisions = []

        def note_decision(observation_id, item, index, known=()):
            decision = self._scene_decision_row(observation_id, item, legacy=index is not None, known_decisions=known)
            if decision is not None:
                pending_decisions.append(decision)

        def note_zones(observation_id, item, *, fresh=False):
            names = item.get("zones")
            if not isinstance(names, list) or not names:
                return
            visible = int(bool(_display_confidence(item)))
            for zone in names:
                if isinstance(zone, str) and zone:
                    if fresh:
                        facets.add(zone)
                    key = (observation_id, zone)
                    zones[key] = max(visible, zones.get(key, 0))

        def identify(item, captured):
            source = sources.get(id(item)) or observation_identity(camera_id, captured, item)
            if source in owners and owners[source] != episode_id:
                # The same acquired frame may be in overlapping episode
                # windows. Each episode needs its own association to it.
                return "observation-" + hashlib.sha256(_json([source, episode_id]).encode()).hexdigest()[:32], source
            return source, source

        def held_before(other):
            if id(other) not in earlier_pass:
                try:
                    observation_id = identify(other, captured_epoch(other))[0]
                except (ValueError, TypeError):
                    return False
                earlier_pass[id(other)] = observation_id not in stored and conn.execute(
                    "select 1 from scene_observations where id=?", (observation_id,)).fetchone() is not None
            return earlier_pass[id(other)]

        def others_in_frame(captured, item=None):
            return [other for _, _, other in frames[bisect.bisect_left(frame_epochs, captured - SUBJECT_SAME_FRAME_SECONDS):
                                                    bisect.bisect_right(frame_epochs, captured + SUBJECT_SAME_FRAME_SECONDS)]
                    if other is not item and not held_before(other)]

        def subjects_in_frame(captured, item=None):
            keys = sorted({key for other in others_in_frame(captured, item) if (key := scene_track_key(other))}
                          - {scene_track_key(item) if item is not None else ""})
            return {row[0] for start in range(0, len(keys), 500) for row in conn.execute(
                "select object_id from scene_track_aliases where episode_id=? and track_key in (%s)"
                % ",".join("?" * len(keys[start:start + 500])), (episode_id, *keys[start:start + 500]))}

        tracking = next((o["object_tracking"] for o in objects if o.get("status") == "object_tracking"
                         and isinstance(o.get("object_tracking"), dict)), None)

        def recording_gaps():
            if not gap_ends:
                gaps = list(json.loads(episode["coverage_json"]).get("gaps") or [])
                job = conn.execute("select coverage_gaps_json from scene_analysis_jobs where episode_id=?",
                                   (episode_id,)).fetchone()
                gaps += json.loads(job["coverage_gaps_json"]) if job else []
                # The incoming batch can establish a gap before coverage is saved.
                if tracking:
                    gaps.extend(tracking.get("coverage_gaps") or [])
                gap_ends.append(recording_gap_ends(gaps))
            return gap_ends[0]

        def continued_subject(evidence, captured, elsewhere, **how):
            return self._scene_continued_subject(conn, episode_id, evidence, captured, elsewhere=elsewhere,
                                                 same_pass=stored, gaps=recording_gaps(), camera=camera_id,
                                                 history_rows=history_rows, payloads=payloads, **how)

        def contested(item, captured, track_key, object_id):
            # A new track outranks an untracked detection of its frame, and
            # two new tracks that fit one subject are ambiguous.
            frame = (object_id, bisect.bisect_left(frame_epochs, captured - SUBJECT_SAME_FRAME_SECONDS))
            if frame in disputed:
                return True
            for other in others_in_frame(captured, item):
                key = scene_track_key(other)
                if (not key or key in demoted or key == track_key or other.get("label") != item.get("label")
                        or conn.execute("select 1 from scene_track_aliases where episode_id=? and track_key=?",
                                        (episode_id, key)).fetchone()):
                    continue
                if id(other) not in rival_subjects:
                    # Judged once: each new track of the frame asks this of all the others.
                    rival_subjects[id(other)] = continued_subject(
                        other, captured_epoch(other), subjects_in_frame(captured, other), activity=activity, key=key)
                if rival_subjects[id(other)] == object_id:
                    if track_key:
                        disputed.add(frame)
                    return True
            return False

        def settled_sighting_continues(evidence, captured, object_id):
            return continued_subject(evidence, captured, subjects_in_frame(captured) | {object_id},
                                     activity=True, settled=True)

        def stored_sighting_continues(evidence, captured, object_id, inferred):
            return continued_subject(evidence, captured, subjects_in_frame(captured) | {object_id},
                                     activity=True, inferred=inferred)

        # A repeated tracked alias can be appended without a per-sighting
        # shared-frame query only when no other pass could explain the box.
        # Check existing frames in one indexed pass, allowing for the same
        # timestamp tolerance (and padding) as the authoritative lookup.
        # Retained context can also carry tracked sightings. Use the same
        # shared-frame proof without treating context as tracking progress.
        can_append = bool(tracking) or context_only
        exact = sorted({captured for captured, _, item in frames
                        if can_append and item.get("frame_timestamp_exact")
                        and item.get("recording_path") and _tracked(scene_track_key(item))})
        occupied = {exact[r[0]] for r in conn.execute(
            "select distinct k.key from json_each(?) k cross join scene_observations o "
            "on o.episode_id=? and o.captured_epoch between k.value-0.02 and k.value+0.02",
            (_json(exact), episode_id))} if exact else set()

        def may_share_frame(item, captured):
            if not item.get("frame_timestamp_exact") or not item.get("recording_path"):
                return False
            if captured in occupied:
                return True
            # Include peers inserted earlier in this projection. Their paths
            # may already have been removed from the in-memory payload.
            start = bisect.bisect_left(frame_epochs, captured - 0.02)
            end = bisect.bisect_right(frame_epochs, captured + 0.02)
            try:
                return any(other is not item and other.get("frame_timestamp_exact")
                           and other.get("label") == item.get("label") and _overlap(item, other) >= 0.95
                           for _, _, other in frames[start:end])
            except ArithmeticError:
                # The padded probe may include malformed geometry from a
                # different frame. Defer validation to the exact path below.
                return True

        # Load established tracks in one indexed pass so their first new
        # sightings can use the same append path as later frames. Never
        # cache misses. A join invalidates these entries along with replays.
        if can_append:
            keys = {key for index, item in candidates if index is None
                    and _tracked(key := scene_track_key(item)) and key not in demoted
                    and sources.get(id(item)) not in owners}
            if len(keys) > 1:
                for key, subject, last_epoch in conn.execute(
                    "select a.track_key,a.object_id,(select o.captured_epoch from scene_observations o "
                    "indexed by scene_observation_object where o.object_id=a.object_id "
                    "and o.episode_id=a.episode_id order by o.captured_epoch desc limit 1) "
                    "from json_each(?) k cross join scene_track_aliases a "
                    "on a.episode_id=? and a.track_key=k.value", (_json(sorted(keys)), episode_id)):
                    if last_epoch is not None:
                        alias_subjects[key] = subject
                        last_seen[subject] = last_epoch

        pending_sightings = []

        def flush_sightings():
            if pending_sightings:
                conn.execute(
                    "insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                    "track_key,object_index,payload_json,snapshot_path,recording_path,source_observation_id) values "
                    + ",".join(["(?,?,?,?,?,?,?,?,?,?,?,?)"] * len(pending_sightings)),
                    [value for sighting in pending_sightings for value in sighting],
                )
                if history_rows is not None:
                    history_rows.inserted(pending_sightings)
                pending_sightings.clear()

        for index, item in candidates:
            try:
                confidence = float(item.get("confidence") or 0)
            except (ValueError, TypeError):
                continue
            if not math.isfinite(confidence) or confidence <= 0:
                continue
            captured = captured_epoch(item)
            earliest = min(earliest, captured)
            latest = max(latest, captured)
            track_key = scene_track_key(item)
            # The stored row keeps its key; association decisions use this one.
            association_key = "" if track_key in demoted else track_key
            box = item.get("box")
            if isinstance(box,dict):
                box={k:float(v) for k,v in box.items()}
            observation_id, source_observation_id = identify(item, captured)
            item["source_observation_id"] = source_observation_id
            # Only fresh rows extending a known tracked alias use last_seen
            # without querying their peers. Flush before any other association,
            # including a replay or a possible shared frame in this batch.
            append_only = (can_append and index is None and not item.get("snapshot_path")
                           and _tracked(association_key) and association_key in alias_subjects
                           and source_observation_id not in owners and observation_id not in stored
                           and not may_share_frame(item, captured))
            if not append_only:
                flush_sightings()
            if index is not None:
                cover_observations[index] = observation_id
            # A matching alias needs no reassignment. Missing media, changed
            # keys and cross-episode copies still take the full path below.
            replay = replays.get(observation_id)
            if replay is not None:
                has_snapshot, alias, decisions = replay
                offered = item.get("snapshot_path") or (
                    index is not None and item.get("snapshot_visible") is not False and row.get("snapshot_path"))
                if (not association_key or alias == association_key) and (has_snapshot or not offered):
                    note_zones(observation_id, item)
                    note_decision(observation_id, item, index, decisions)
                    continue
            existing = None
            if source_observation_id in owners or observation_id in stored:
                existing = conn.execute(
                    "select o.event_id,o.snapshot_path,o.object_id,s.association_locked,s.label_override "
                    "from scene_observations o join scene_objects s on s.id=o.object_id where o.id=?",
                    (observation_id,)).fetchone()
            if existing:
                if getattr(conn, "recording_verdicts", None) and self._recordings.retry(conn, "scene_id", observation_id):
                    changed = True
                note_zones(observation_id, item)
                note_decision(observation_id, item, index)
                if association_key:
                    prior_track=conn.execute("select object_id from scene_track_aliases where episode_id=? and track_key=?",(episode_id,association_key)).fetchone()
                    if prior_track and prior_track[0]!=existing["object_id"]:
                        invalidate_assignments()
                        changed=self._scene_join_subjects(conn,existing["object_id"],prior_track[0]) or changed
                    if (prior_track and prior_track[0] != existing["object_id"]) or (
                            not prior_track and not (existing["association_locked"] or existing["label_override"])):
                        conn.execute("insert or ignore into scene_track_aliases values(?,?,?)",(episode_id,association_key,existing["object_id"]))
                supporting=portable_media_path(self.storage_dir,str(item.get("snapshot_path") or (row.get("snapshot_path") if index is not None and item.get("snapshot_visible") is not False else "") or ""))
                if supporting and not existing["snapshot_path"] and self._scene_snapshot_available(conn, supporting):
                    conn.execute("update scene_observations set snapshot_path=? where id=?",(supporting,observation_id))
                    self._register_scene_snapshot(conn, supporting, camera_id, captured, row, item)
                    if existing["event_id"] == event_id:
                        semantic_media_added = True
                    changed=True
                continue
            previous = None
            if association_key in alias_subjects:
                subject = alias_subjects[association_key]
                previous = {"object_id": subject, "captured_epoch": last_seen[subject]}
            elif association_key:
                # Seek the last sighting of this alias directly. Scanning the
                # episode backwards can visit every unrelated sighting per frame.
                previous = conn.execute(
                    "select object_id,captured_epoch from scene_observations indexed by scene_observation_object "
                    "where object_id=(select object_id from scene_track_aliases where episode_id=? and track_key=?) "
                    "and episode_id=? order by captured_epoch desc limit 1",
                    (episode_id, association_key, episode_id)).fetchone()
                if previous is not None:
                    alias_subjects[association_key] = previous["object_id"]
                    last_seen[previous["object_id"]] = previous["captured_epoch"]
            keyless, judged = association_key != track_key, {}
            if previous is not None and not _tracked(association_key) and self._scene_assignment_refusal(
                    conn, previous["object_id"], item, captured, camera_id, association_key, judged):
                # A refinement key groups a few sparse samples and may name two
                # objects. A sighting its subject cannot hold is judged as if
                # it had no key; the alias stays with the subject that holds
                # the key's other sightings. A track is kept whole: until a
                # repair exists, a conflict with a track is the older sighting's.
                previous, keyless = None, True
            # The widened range lets the episode/time index seek; abs() stays exact.
            shared = []
            if not append_only and item.get("frame_timestamp_exact") and item.get("recording_path"):
                shared = conn.execute(
                    "select o.* from scene_observations o join scene_objects s on s.id=o.object_id "
                    "where o.episode_id=? and o.captured_epoch between ? and ? "
                    "and abs(o.captured_epoch-?)<=0.01 and s.association_locked=0 and s.label_override is null",
                    (episode_id, captured-0.02, captured+0.02, captured)).fetchall()
            shared = [o for o in shared if self._scene_shared_detection(conn, o, item)]
            shared_ids={o["object_id"] for o in shared}
            if previous is not None:
                shared_ids.discard(previous["object_id"])
            if len(shared_ids)==1:
                retained=next(iter(shared_ids))
                if previous is not None:
                    invalidate_assignments()
                if (self._scene_join_subjects(conn,retained,previous["object_id"]) if previous is not None
                        else not self._scene_assignment_refusal(conn, retained, item, captured, camera_id,
                                                                association_key, judged)):
                    previous=next(o for o in shared if o["object_id"]==retained)
            claim_since = None
            if previous is None:
                continued = continued_subject(item, captured, subjects_in_frame(captured, item), activity=activity,
                                              key=association_key, verdicts=judged)
                if continued is not None and not contested(item, captured, "" if keyless else association_key, continued):
                    previous = {"object_id": continued}
            elif association_key and not shared_ids:
                claim_since = previous["captured_epoch"]
            object_id = previous["object_id"] if previous else "object-"+uuid.uuid4().hex
            if previous is None:
                label = str(item.get("label") or "")
                conn.execute("insert into scene_objects(id,episode_id,facet_label) values(?,?,?)",
                             (object_id,episode_id,label))
                self._note_scene_label(conn, label)
            if association_key and claim_since is None:
                conn.execute("insert or ignore into scene_track_aliases values(?,?,?)",(episode_id,association_key,object_id))
            explicit_snapshot = str(item.get("snapshot_path") or "")
            snapshot = explicit_snapshot or (str(row.get("snapshot_path") or "") if index is not None and item.get("snapshot_visible") is not False else "")
            snapshot = portable_media_path(self.storage_dir,snapshot)
            if snapshot and not self._scene_snapshot_available(conn, snapshot):
                snapshot = ""
            if snapshot:
                self._register_scene_snapshot(conn, snapshot, camera_id, captured, row, item)
                semantic_media_added = True
            recording = self._recordings.portable(item.get("recording_path") or row.get("recording_path"))
            # Only a matched presentation box knows the final live role.
            # Shadow mode records no suppression decision. Keep this hint
            # on the scene copy, leaving acquisition and alert policy alone.
            if (index is not None and item.get("activity_role") != "scene_context"
                    and objects[index].get("activity_role") == "scene_context"):
                item["cover_scene_context"] = True
            item.pop("snapshot_path",None)
            item.pop("recording_path",None)
            reason = self._recordings.reason(conn, recording, event_id=event_id, source_id=source_observation_id)
            pending_sightings.append((observation_id, event_id, episode_id, object_id, camera_id, captured,
                                      track_key, index, _json(item), snapshot, "" if reason else recording,
                                      source_observation_id))
            # Keep twelve-column rows within SQLite's 999-parameter limit.
            # A recording issue also needs its parent sighting immediately.
            if not append_only or reason or len(pending_sightings) >= 80:
                flush_sightings()
            if reason:
                self._recordings.record_issue(conn, "scene_id", observation_id, recording, reason)
            note_zones(observation_id, item, fresh=True)
            note_decision(observation_id, item, index)
            changed = True
            stored.add(observation_id)
            if object_id in last_seen:
                last_seen[object_id] = max(last_seen[object_id], captured)
            if not late_sighting and not _tracked(track_key) and clock_class(item) == "main":
                late_sighting = True
            settling.append(object_id)
            if claim_since is not None:
                claims.append((observation_id, claim_since, captured, object_id, item.get("label")))
        flush_sightings()
        history_rows = None
        # Association reads sightings and aliases, not their alert decisions.
        # Flush before any presentation decision, backfill or alert refresh.
        changed = self._scene_store_decisions(conn, pending_decisions, retrospective) or changed
        conn.count_phase_items("projected_new_count", len(stored))
        if inserted is not None:
            inserted.update(stored)
        self._store_projection_zones(conn, episode_id, facets, zones)
        # An untracked main sighting stored after tracking finished: the
        # episode is repaired again (no sooner than 10 s after the last try).
        if late_sighting:
            self._scene_rearm_repair(conn, episode_id)
        # Judged once the whole batch is stored, so that no subject is ahead
        # of the others in its frame.
        if claims:
            for observation_id, since, *_ in self._scene_possible_claims(conn, episode_id, claims):
                self._scene_claim_glimpses(conn, episode_id, observation_id, since, stored_sighting_continues)
        for object_id in dict.fromkeys(settling):
            changed = self._scene_settle_subject(conn, episode_id, object_id, settled_sighting_continues) or changed
        if tracking and tracking.get("state") in FINISHED_TRACKING:
            changed = self._scene_absorb_explained_subjects(conn, episode_id, event_id, recording_gaps()) or changed
        for index, cover in presentation:
            supporting_id = cover_observations.get(index)
            if supporting_id is None:
                absolute = cover.get("captured_at_epoch", cover.get("snapshot_captured_at"))
                captured = _epoch(absolute,at) if absolute is not None else at+float(cover.get("temporal_sample_offset_seconds",0) or 0)
                matches = conn.execute("select id,payload_json from scene_observations where event_id=? "
                                       "and captured_epoch between ? and ? and abs(captured_epoch-?)<=0.05",
                                       (event_id,captured-0.06,captured+0.06,captured)).fetchall()
                matches = [o for o in matches if _overlap(cover,json.loads(o["payload_json"]))>=0.95]
                if len(matches)==1:
                    supporting_id=matches[0]["id"]
            if supporting_id is not None:
                changed = self._scene_record_decision(conn, supporting_id, cover, legacy=True,
                                                      retrospective=retrospective) or changed
        # Historical observations may predate the decision table. Only explicit
        # policy annotations qualify; raw confidence/zone metadata is not policy.
        # Later observations record their own decision when inserted above.
        if conn.execute("insert or ignore into scene_event_decision_backfill values(?)", (event_id,)).rowcount:
            for observed in conn.execute("select id,payload_json from scene_observations where event_id=?", (event_id,)):
                self._scene_record_decision(conn, observed["id"], json.loads(observed["payload_json"]))
        # A deferring caller already forced this revision and refreshes alerts
        # once after its context projection, which recomputes them anyway.
        if not (defer_alerts and changed):
            changed = self._scene_refresh_alerts(conn, event_id) or changed
        coverage = json.loads(episode["coverage_json"])
        if isinstance(tracking,dict):
            # A new chunk (or replay) can omit gaps already seen in this episode.
            gaps = list(coverage.get("gaps") or [])
            job = None
            incoming = list(tracking.get("coverage_gaps") or [])
            if isinstance(tracking.get("scene_analysis_job"), dict):
                job = conn.execute("select state,last_error,coverage_gaps_json from scene_analysis_jobs "
                                   "where episode_id=?", (episode_id,)).fetchone()
                if job:
                    incoming.extend(json.loads(job["coverage_gaps_json"]))
            for gap in incoming:
                if gap not in gaps:
                    gaps.append(gap)
            gaps.sort(key=lambda gap: gap.get("start_epoch", 0) if isinstance(gap, dict) else 0)
            sampled = tracking.get("state") in {"complete", "completed"} and not gaps
            coverage = {"state": "sampled" if sampled else "incomplete",
                        "analyzed_through": tracking.get("analyzed_through"), "gaps": gaps,
                        "reason": str(tracking.get("state") or "analysis pending")}
            if job and job["state"] != "complete":
                coverage["state"] = "incomplete"
                coverage["reason"] = job["last_error"] or "recorded analysis queued"
        elif candidates and not historical and not context_only:
            # Recorded analysis that is queued or running keeps its reason: a
            # later detection does not mean the episode was only ever sampled.
            waiting=conn.execute("select 1 from scene_analysis_jobs where episode_id=? and state!='complete'",(episode_id,)).fetchone()
            coverage.update(analyzed_through=_iso(latest))
            if not waiting:
                coverage["reason"]="sampled detector frames; continuous coverage not established"
        coverage_changed = _json(coverage) != episode["coverage_json"]
        conn.execute("update scene_episodes set start_epoch=min(start_epoch,?),end_epoch=max(end_epoch,?), "
                     "last_activity_epoch=max(last_activity_epoch,?),coverage_json=? where id=?",
                     (earliest,latest,active_at if activity else episode["last_activity_epoch"],_json(coverage),episode_id))
        conn.execute("update scene_incidents set start_epoch=min(start_epoch,?),end_epoch=max(end_epoch,?) where id=?",(earliest,latest,incident_id))
        # Reopen settled incidents for fresh activity. Do not resurrect
        # unconfirmed or merged rows — establishment policy owns those states.
        if activity and not historical and active_at>=time.time()-45:
            conn.execute(
                "update scene_incidents set state='active',historical=0 "
                "where id=? and state in ('complete','active')",
                (incident_id,),
            )
        if changed or coverage_changed:
            self._scene_changed(conn,incident_id,notify=notify)
        if not historical and semantic_media_added:
            conn.execute(
                "update events set scene_media_revision=scene_media_revision+1 where id=?",
                (event_id,),
            )
            current = conn.execute("select * from events where id=?", (event_id,)).fetchone()
            if current is not None:
                self._evidence_outbox(
                    conn, current, "evidence_updated", reason="scene_observation_added", notify=evidence_notify
                )
        return incident_id


    def _scene_changed(self,conn,incident_id,*,notify=True):
        incident_id=self._scene_resolve(conn,incident_id)
        conn.execute("update scene_incidents set revision=revision+1 where id=?",(incident_id,))
        self._scene_facet_cache = {}
        if not notify:
            return
        incident = conn.execute("select state,revision from scene_incidents where id=?", (incident_id,)).fetchone()
        if incident["state"] != "unconfirmed":
            # One pending marker per incident. Publication builds the newest
            # snapshot outside this commit, so superseded revisions coalesce.
            conn.execute(
                "delete from scene_notification_outbox where incident_id=? and payload_json=''",
                (incident_id,),
            )
            conn.execute("insert or ignore into scene_notification_outbox values(?,?,'')",(incident_id,incident["revision"]))

    def _scene_notification_payload(self, conn, incident_id):
        # A writer may roll back its revision. Cache only committed reads, and
        # leave explicit read transactions (outbox replay) on their own snapshot.
        if conn.in_transaction:
            return self._build_scene_notification_payload(conn, incident_id)
        with self._scene_notification_cache_lock:
            payload, key = self._read_scene_notification(conn, incident_id)
            if key is not None:
                self._cache_scene_notification(key, payload)
            return payload

    def _read_scene_notification(self, conn, incident_id):
        """Return the payload and a cache key only for a fresh, verified build."""
        incident_id = self._scene_resolve(conn, incident_id)
        # Gallery media can advance an event without changing scene membership.
        # Include every member's monotonic evidence/media counters in the key.
        signature_sql = (
            "select i.revision,coalesce(sum(e.evidence_revision),0),coalesce(sum(e.scene_media_revision),0),"
            "(select revision from scene_ai_artifacts where incident_id=i.id and kind='title') "
            "from scene_incidents i left join scene_episodes p on p.incident_id=i.id "
            "left join scene_event_membership m on m.episode_id=p.id "
            "left join events e on e.id=m.event_id where i.id=? group by i.id"
        )
        row = conn.execute(signature_sql, (incident_id,)).fetchone()
        if row is None:
            return None, None
        signature = tuple(row)
        cached = self._scene_notification_cache.get(incident_id)
        if cached is not None and cached[0] == signature:
            self._scene_notification_cache.move_to_end(incident_id)
            return json.loads(cached[1]), None
        payload = self._build_scene_notification_payload(conn, incident_id)
        # The list reader owns a fresh read transaction. Its signature
        # and every part of the payload see the same committed revision.
        current = row if conn.in_transaction else conn.execute(signature_sql, (incident_id,)).fetchone()
        if payload is not None and current is not None and signature == tuple(current) and signature[0] == payload["revision"]:
            return payload, (incident_id, signature)
        return payload, None

    def _cache_scene_notification(self, key, payload):
        # Keep the bytes we already need for the size bound. Each caller
        # receives its own mutable payload without copying the object graph.
        incident_id, signature = key
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        previous = self._scene_notification_cache.pop(incident_id, None)
        if previous is not None:
            self._scene_notification_cache_bytes -= len(previous[1])
        if len(encoded) <= SCENE_NOTIFICATION_CACHE_MAX_BYTES:
            self._scene_notification_cache[incident_id] = (signature, encoded)
            self._scene_notification_cache_bytes += len(encoded)
        while (len(self._scene_notification_cache) > 256
               or self._scene_notification_cache_bytes > SCENE_NOTIFICATION_CACHE_MAX_BYTES):
            _, evicted = self._scene_notification_cache.popitem(last=False)
            self._scene_notification_cache_bytes -= len(evicted[1])

    def _build_scene_notification_payload(self, conn, incident_id):
        payload = self._scene_payload(conn, incident_id, include_gallery=False)
        if payload is None:
            return None
        payload.pop("priority_candidates", None)
        # Notifications carry the entire roster, with representative
        # evidence per object. The canonical detail owns per-frame history.
        for subject in payload.get("scene_objects",[]):
            evidence=subject["observations"]
            subject["observations"]=[max(evidence,key=lambda o:(o.get("snapshot_available",False),o.get("confidence",0)))] if evidence else []
        # The detail lists what the main recording covered; notifications need none of it.
        payload.pop("covered_live_subjects", None)
        return payload

    @staticmethod
    def _pending_zone_alerts(conn, incident_id):
        alerts = conn.execute(
            "select a.*, p.camera_id from scene_episodes p join scene_zone_alerts a on a.episode_id=p.id "
            "where p.incident_id=? and a.published=0 order by a.confirmed_epoch, a.episode_id, a.zone, a.label",
            (incident_id,),
        )
        return [{
            "alert_id": a["alert_id"],
            "camera_id": a["camera_id"], "zone": a["zone"], "label": a["label"],
            "observed_at": _iso(a["observed_epoch"]), "confirmed_at": _iso(a["confirmed_epoch"]),
            "notifications_enabled": bool(a["notifications_enabled"]),
        } for a in alerts]

    @staticmethod
    def _scene_incident_kinds(conn, incident_ids):
        """object / doorbell / speech / motion per incident, from its supported
        establishment decisions. Incidents none of whose decisions say (evidence
        from before establishment or zone policies) are absent; callers fall
        back to whether the incident has labels."""
        ids = list(incident_ids)
        kinds = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(
                "select p.incident_id," + _DECISION_KIND_SQL + " kind from scene_activity_decisions d "
                "join scene_event_establishment x on x.decision_id=d.id "
                "join scene_event_membership m on m.event_id=x.event_id "
                "join scene_episodes p on p.id=m.episode_id "
                f"where p.incident_id in ({placeholders}) and d.verdict='supported'", chunk,
            ):
                if row["kind"]:
                    kinds.setdefault(row["incident_id"], set()).add(row["kind"])
        return {incident_id: combined_incident_kind(values) for incident_id, values in kinds.items()}

    def _scene_payload(self, conn, incident_id, *, include_gallery=True):
        from ..incident_presenter import _event_row, _incident_row
        from ..incident_utils import semantic_event_object
        incident_id = self._scene_resolve(conn,incident_id)
        incident = conn.execute(
            "select i.*, json_extract(t.content_json,'$.title') ai_title, t.revision ai_title_revision "
            "from scene_incidents i left join scene_ai_artifacts t on t.incident_id=i.id and t.kind='title' "
            "where i.id=?", (incident_id,),
        ).fetchone()
        if not incident:
            return None
        episodes = conn.execute(
            "select p.*,q.priority_rank,q.priority_reason from scene_episodes p "
            "left join scene_episode_priorities q on q.episode_id=p.id where p.incident_id=? order by p.start_epoch,p.id",
            (incident_id,),
        ).fetchall()
        rows = conn.execute("select e.* from events e join scene_event_membership m on m.event_id=e.id "
                            "join scene_episodes p on p.id=m.episode_id where p.incident_id=? order by e.created_at,e.id",(incident_id,)).fetchall()
        if not rows:
            return None
        events = [_event_row(dict(r)) for r in rows]
        payload = _incident_row(rows[0]["camera_id"], events)
        # Stored observations point into the original event array. Search
        # counts only visible labeled detections on the current cover.
        crop_indices = {}
        for event in events:
            visible_objects = ((i, obj) for i, obj in enumerate(event["objects"]) if semantic_event_object(obj))
            for crop_index, (index, obj) in enumerate(visible_objects):
                crop_indices[event["id"], index] = (crop_index, obj)
        observations = conn.execute("select o.*,s.label_override,s.association_locked, "
                                    "case when o.snapshot_path!='' then " + _INCIDENT_SUBJECT_SQL + " end as cover_subject "
                                    "from scene_observations o join scene_objects s on s.id=o.object_id "
                                    "join scene_episodes p on p.id=o.episode_id where p.incident_id=? order by o.captured_epoch,o.id",(incident_id,)).fetchall()
        visible, decoded = [], []
        grouped, stored, anchors = {}, {}, {}
        for row in observations:
            raw = json.loads(row["payload_json"])
            stored.setdefault(row["object_id"], []).append((row["captured_epoch"], raw))
            if not _display_confidence(raw):
                continue
            visible.append(row)
            decoded.append(raw)
            # Cover selection needs the original observation, without the
            # roster's presentation fields or synthesized image metadata.
            item = raw.copy()
            item.update(id=row["id"],event_id=row["event_id"],camera_id=row["camera_id"],captured_at=_iso(row["captured_epoch"]),
                        object_index=row["object_index"],snapshot_available=bool(row["snapshot_path"]),recording_available=bool(row["recording_path"]))
            if not item.get("image"):
                item["image"] = {"width":item.get("detection_frame_width"), "height":item.get("detection_frame_height"),
                                 "source":item.get("frame_source", "legacy"), "captured_at":item["captured_at"],
                                 "analyzed_frame":item.get("frame_source") in {"recorded_main","live_discovery","live_fast_path","tracking"}}
            subject = grouped.setdefault(row["object_id"],{"id":row["object_id"],"observations":[],"label":row["label_override"] or item["label"],
                                                         "first_seen_at":item["captured_at"],"confidence":0.0,"certainty":"possible",
                                                         "association_corrected":bool(row["association_locked"]),"continuity_uncertain":False})
            subject["observations"].append(item)
            subject["last_seen_at"] = item["captured_at"]
            if float(item.get("confidence") or 0) > subject["confidence"]:
                subject["confidence"] = float(item["confidence"])
            # Find similar searches with a box on an event's own picture, so
            # the subject points at its most confident sighting that has one.
            # A more confident refinement or tracking sighting must not take
            # that away; only a subject with no such box points elsewhere.
            crop_index, cover = crop_indices.get((row["event_id"], row["object_index"]), (None, None))
            if cover is not None and not _matches_event_crop(item, cover):
                crop_index = None
            anchor = (crop_index is not None, float(item.get("confidence") or 0))
            if anchor > anchors.get(row["object_id"], (False, 0.0)):
                anchors[row["object_id"]] = anchor
                subject.update(source_event_id=row["event_id"], object_index=crop_index)
            if row["label_override"] or item.get("historical_track_confirmed") or (item.get("confidence_provenance") != "track_summary" and float(item.get("confidence") or 0)>=float(item.get("scene_confirmation_threshold", .45)) and int(item.get("temporal_observations") or item.get("track_observations") or 1)>=2):
                subject["certainty"] = "observed"
        observations = visible
        # A label correction also protects the subject, without implying
        # that the operator manually associated its sightings.
        protected = {r["object_id"] for r in observations if r["association_locked"] or r["label_override"] is not None}
        grouped, appearance_joined = _with_appearance_joins(grouped, stored, protected)
        episode_by_observation = {row["id"]: row["episode_id"] for row in observations}
        for subject in grouped.values():
            subject["observation_count"]=len(subject["observations"])
            parts = subject.pop("_parts", None)
            if parts:
                # A subject joined by appearance was not seen across the gap.
                subject["visible_intervals"]=sorted((interval for part in parts for interval in
                                                     _scene_visible_intervals([(episode_by_observation[o["id"]], o) for o in part])),
                                                    key=lambda interval: _epoch(interval["start_at"]))
            else:
                subject["visible_intervals"]=_scene_visible_intervals([(episode_by_observation[o["id"]], o) for o in subject["observations"]])
            strong_times = {o["captured_at"] for o in subject["observations"] if o.get("confidence_provenance") != "track_summary" and float(o.get("confidence") or 0)>=float(o.get("scene_confirmation_threshold", .45))}
            if len(strong_times)>=2:
                subject["certainty"]="observed"
        scene_objects = list(grouped.values())
        scene_objects, covered_live = _without_covered_live_subjects(scene_objects, protected)
        # Object classes are worked out on read from the displayed observations
        # (docs/engineering/vehicle-classification-design.md); no score, so a cached
        # notification payload cannot go stale between revisions.
        if scene_objects:
            by_object = {}
            for row in observations:
                by_object.setdefault(appearance_joined.get(row["object_id"], row["object_id"]), []).append(row)
            classified = self.scene_object_classifications(conn, by_object, {s["id"]: s["label"] for s in scene_objects})
            for subject in scene_objects:
                if subject["id"] in classified:
                    subject["classifications"] = classified[subject["id"]]
        object_classes = sorted({c["value"] for s in scene_objects for c in s.get("classifications", ())})
        # Distinct supported tracks need not mean distinct physical people.
        # Nonconcurrent sightings with unresolved identity remain accessible,
        # without turning them into a confident count of unique subjects.
        observed_frames = {s["id"]:{(o["camera_id"],round(_epoch(o["captured_at"]),2)) for o in s["observations"]} for s in scene_objects}
        for index, subject in enumerate(scene_objects):
            for other in scene_objects[index+1:]:
                if (subject["label"]==other["label"]
                        and not (subject["association_corrected"] and other["association_corrected"])
                        and not observed_frames[subject["id"]] & observed_frames[other["id"]]):
                    subject["continuity_uncertain"] = other["continuity_uncertain"] = True
        labels = sorted({s["label"] for s in scene_objects})
        zones = sorted({str(z) for s in scene_objects for o in s["observations"] for z in o.get("zones",[])})
        episode_payloads = [{"id":p["id"],"camera_id":p["camera_id"],"start_at":_iso(p["start_epoch"]),"end_at":_iso(p["end_epoch"]),
                             "event_ids":[r[0] for r in conn.execute("select event_id from scene_event_membership where episode_id=? order by event_id",(p["id"],))],
                             "last_activity_at":_iso(p["last_activity_epoch"]),"coverage":json.loads(p["coverage_json"])} for p in episodes]
        activity = []
        decisions = conn.execute(
            "select a.episode_id,d.evidence_json from scene_activity_decisions d join scene_activity_admissions a on a.decision_id=d.id "
            "join scene_episodes p on p.id=a.episode_id where p.incident_id=?", (incident_id,))
        supported_positions, payload["priority_candidates"] = activity_and_candidates(decisions, observations)
        payload.update(priority_fields(episodes))
        for subject in scene_objects:
            per_camera = {}
            for observation in subject["observations"]:
                per_camera.setdefault(observation["camera_id"], []).append(observation)
            rejoined = {join["observation_id"] for join in subject.get("appearance_joins", ())}
            for camera_id, evidence in per_camera.items():
                def note(kind, observation, **extra):
                    activity.append({"kind":kind,"object_id":subject["id"],"label":subject["label"],
                                     "camera_id":camera_id,"captured_at":observation["captured_at"],
                                     "observation_id":observation["id"],**extra})
                note("appeared", evidence[0])
                for previous, current in zip(evidence, evidence[1:]):
                    if current["id"] in rejoined:
                        # Back after a gap nobody saw: it appeared, it did not move there.
                        note("appeared", current)
                        continue
                    physical = current.get("source_observation_id", current["id"]) in supported_positions
                    if physical and previous.get("box") and current.get("box") and _overlap(previous,current)<.7:
                        note("changed_position", current)
                    old_zones, new_zones = sorted(previous.get("zones",[])), sorted(current.get("zones",[]))
                    if physical and old_zones != new_zones:
                        note("zone_changed", current, from_zones=old_zones, to_zones=new_zones)
                if len(evidence)>1:
                    note("last_seen", evidence[-1])
        activity.sort(key=lambda item:(item["captured_at"],item["object_id"],item["kind"]))
        cameras = list(dict.fromkeys(p["camera_id"] for p in episodes))
        uncertain_labels = {s["label"] for s in scene_objects if s["continuity_uncertain"]}
        coverage = {"state":"historical" if incident["historical"] else ("incomplete" if any(p["coverage"]["state"]!="sampled" for p in episode_payloads) else "sampled"),
                    "analyzed_through":max((p["coverage"].get("analyzed_through") or "" for p in episode_payloads),default="") or None,
                    "gaps":[g for p in episode_payloads for g in p["coverage"].get("gaps",[])]}
        alerts = [json.loads(r[0]) for r in conn.execute("select a.payload_json from scene_alert_decisions a join scene_event_membership m on m.event_id=a.event_id "
                                                      "join scene_episodes p on p.id=m.episode_id where p.incident_id=?",(incident_id,))]
        current_subjects = {o["id"]:appearance_joined.get(o["object_id"], o["object_id"]) for o in observations}
        # An alert on a sighting whose subject is left out of the list names
        # the subject the main recording shows there.
        for hidden in covered_live:
            for observation in hidden["observations"]:
                if observation["id"] in current_subjects:
                    current_subjects[observation["id"]] = hidden["covered_by"]
        for event_decision in alerts:
            for decision in event_decision.get("objects",[]):
                if decision.get("observation_id") in current_subjects:
                    decision["object_id"] = current_subjects[decision["observation_id"]]
        identities=[identity for r in conn.execute("select s.payload_json from scene_identities s join scene_event_membership m on m.event_id=s.event_id "
                                                  "join scene_episodes p on p.id=m.episode_id where p.incident_id=?",(incident_id,)) for identity in json.loads(r[0])]
        payload["establishment"] = self._scene_establishment(conn, incident_id)
        payload["kind"] = self._scene_incident_kinds(conn, [incident_id]).get(incident_id) or ("object" if labels else "motion")
        payload.update(id=incident_id,incident_id=incident_id,revision=incident["revision"],schema_version=3,state=incident["state"],historical=bool(incident["historical"]),
                       start_at=_iso(incident["start_epoch"]),end_at=_iso(incident["end_epoch"]),start_epoch=incident["start_epoch"],last_epoch=incident["end_epoch"],
                       duration_seconds=incident["end_epoch"]-incident["start_epoch"],event_ids=[r["id"] for r in rows],
                       camera_ids=cameras,scene_objects=scene_objects,episodes=episode_payloads,labels=labels,zones=zones,has_objects=bool(scene_objects),
                       ai_title=incident["ai_title"], ai_title_revision=incident["ai_title_revision"],
                       summary=_incident_display_summary(scene_objects),
                       continuity_uncertain=bool(uncertain_labels),activity=activity,coverage=coverage,alert_decisions=alerts,identities=identities,
                       object_classes=object_classes, covered_live_subjects=covered_live)
        representative_event = next(
            (event for event in rows if int(event["id"]) == int(payload.get("representative_event_id") or 0)),
            None,
        )
        if representative_event is not None:
            payload["camera_id"] = representative_event["camera_id"]
        if incident["state"] == "unconfirmed":
            payload["summary"] = "Activity was not established from these observations."
        # Media quality is independent of alert admission. Retain the exact
        # detector images and expose a larger analyzed image as separate evidence.
        available = [(row, item) for row, item in zip(observations, decoded, strict=True) if row["snapshot_path"]]
        if available:
            representative = next(
                (row for row in rows if int(row["id"]) == int(payload.get("representative_event_id") or 0)),
                rows[-1],
            )
            visible = [(row, item) for row, item in available if _display_confidence(item)]
            selected = None
            if visible:
                recorded_pixels = max(
                    (_scene_pixels(item) for item in decoded if item.get("frame_source") == "recorded_main"),
                    default=0,
                )
                selected = _scene_observation_cover(_picture_evidence(representative), visible, recorded_pixels)
            if selected is not None:
                cover = selected["row"]
                cover_event = next(row for row in rows if row["id"] == cover["event_id"])
                payload.update(
                    representative_event_id=cover["event_id"], camera_id=cover["camera_id"],
                    created_at=cover_event["created_at"], snapshot_path="available",
                    snapshot_observation_id=cover["id"], snapshot_captured_at=_iso(cover["captured_epoch"]),
                    snapshot_url=f"/api/incidents/observations/{cover['id']}/snapshot",
                    objects=selected["objects"],
                    object_tracking=None,
                )
            main_images = [(row,item) for row,item in available if item.get("frame_source") == "recorded_main"]
            if main_images:
                review, image_item = max(main_images,key=lambda pair:_scene_pixels(pair[1]))
                for subject in scene_objects:
                    for observation in subject["observations"]:
                        if observation["camera_id"] == review["camera_id"] and _scene_pixels(observation) < _scene_pixels(image_item):
                            observation["review_image"] = {"url":f"/api/incidents/observations/{review['id']}/snapshot",
                                "width":image_item.get("detection_frame_width"), "height":image_item.get("detection_frame_height"),
                                "source":"recorded_main", "captured_at":_iso(review["captured_epoch"]), "analyzed_frame":True}
        # The public incident includes event-frame boxes as well as its scene
        # roster. Apply the same confidence rule to both, without rewriting DB rows.
        for event in [payload, *payload.get("events", [])]:
            event["objects"] = [item for item in event.get("objects", []) if _display_confidence(item)]
            if "labels" in event and event is not payload:
                event["labels"] = sorted({item["label"] for item in event["objects"] if item.get("label")})
        visible_ids = {row["id"] for row in observations}
        for decision in payload.get("alert_decisions", []):
            decision.update(visible_decision(decision, visible_ids))
        if include_gallery:
            payload["evidence_images"] = self._scene_gallery_payload(conn, incident_id)
        return payload

    def scene_episode_for_event(self, event_id, episode_id):
        with self._connect() as conn:
            row = conn.execute("select p.* from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
                               "where p.id=? and m.event_id=?", (episode_id, event_id)).fetchone()
            return dict(row) if row else None

    def scene_episode_windows(self, incident_ids):
        """Per-camera episode windows of listed, confirmed incidents.

        Merged incidents hand their episodes to the survivor and unconfirmed
        ones are not shown, so neither contributes windows.
        """
        ids = [str(item) for item in dict.fromkeys(incident_ids or []) if item]
        result = {incident_id: [] for incident_id in ids}
        if not ids:
            return result
        with self._connect() as conn:
            for offset in range(0, len(ids), 500):
                chunk = ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "select p.incident_id, p.camera_id, p.start_epoch, p.end_epoch "
                    "from scene_episodes p join scene_incidents i on i.id=p.incident_id "
                    f"where p.incident_id in ({placeholders}) "
                    "and i.state not in ('unconfirmed','merged') "
                    "order by p.start_epoch",
                    chunk,
                ).fetchall()
                for row in rows:
                    result[str(row[0])].append((str(row[1]), float(row[2]), float(row[3])))
        return result

    def scene_episode_windows_overlapping(self, camera_id, start_epoch, end_epoch):
        """Episode windows of confirmed incidents on one camera within a span."""
        with self._connect() as conn:
            rows = conn.execute(
                "select p.start_epoch, p.end_epoch from scene_episodes p "
                "join scene_incidents i on i.id=p.incident_id "
                "where p.camera_id=? and p.end_epoch>=? and p.start_epoch<=? "
                "and i.state not in ('unconfirmed','merged') "
                "order by p.start_epoch",
                (str(camera_id), float(start_epoch), float(end_epoch)),
            ).fetchall()
        return [(float(row[0]), float(row[1])) for row in rows]

    def scene_incident_ids_overlapping(self, camera_id, start_epoch, end_epoch):
        """Incident ids whose episode on this camera overlaps a span."""
        with self._connect() as conn:
            rows = conn.execute(
                "select distinct p.incident_id from scene_episodes p "
                "join scene_incidents i on i.id=p.incident_id "
                "where p.camera_id=? and p.end_epoch>=? and p.start_epoch<=? "
                "and i.state not in ('unconfirmed','merged') "
                "order by p.start_epoch",
                (str(camera_id), float(start_epoch), float(end_epoch)),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def scene_incident(self,incident_id=None,*,event_id=None):
        with self._connect() as conn:
            if event_id is not None:
                row=conn.execute("select p.incident_id from scene_episodes p join scene_event_membership m on m.episode_id=p.id where m.event_id=?",(event_id,)).fetchone()
                if not row:
                    return None
                incident_id=row[0]
            payload=self._scene_payload(conn,incident_id)
        self.mark_deleted_recordings([payload])
        return payload

    def scene_incident_version(self, incident_id):
        """Resolve the current scene revision without expanding its evidence."""
        with self._connect() as conn:
            canonical_id = self._scene_resolve(conn, incident_id)
            row = conn.execute(
                "select i.id, i.revision from scene_incidents i where i.id=? and i.state!='merged' "
                "and exists(select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
                "where p.incident_id=i.id)", (canonical_id,),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _read_ai_artifact(conn, incident_id, revision, kind, include_previous=False):
        row = conn.execute(
            "select a.content_json, a.revision, t.content_json as title_json "
            "from scene_ai_artifacts a join scene_incidents i on i.id=a.incident_id "
            "left join scene_ai_artifacts t on a.kind='review' and t.kind='title' "
            "and t.incident_id=a.incident_id and t.revision=a.revision "
            "where a.incident_id=? and a.kind=? and i.revision=? and i.state!='merged' "
            "and (a.revision=i.revision or ?)",
            (incident_id, kind, revision, include_previous),
        ).fetchone()
        if row is None:
            return None
        content = json.loads(row["content_json"])
        # Older saved reviews had a separate disclaimer and could predate any title.
        content.pop("limitations", None)
        result = {"incident_id": incident_id, "revision": row["revision"], "status": "ready", **content}
        if kind == "title":
            result["current"] = row["revision"] == revision
        elif row["title_json"]:
            result["title"] = json.loads(row["title_json"])["title"]
        return result

    def incident_ai_artifact(self, incident_id, revision, kind, include_previous=False):
        """Read the current result, or the last saved result when explicitly requested."""
        with self._connect() as conn:
            conn.execute("begin")
            canonical = self._scene_resolve(conn, incident_id)
            return self._read_ai_artifact(conn, canonical, revision, kind, include_previous)

    def save_incident_ai_artifact(self, incident_id, revision, kind, result):
        """Publish completed output only if its original scene still owns that revision."""
        fields = {"title": ("title",), "review": ("summary", "key_events", "cross_camera")}[kind]
        if (result.get("status") != "ready" or result.get("incident_id") != incident_id
                or result.get("revision") != revision or result.get("current") is False):
            return None
        outputs = [(kind, {field: result[field] for field in fields})]
        if kind == "review":
            outputs.append(("title", {"title": result["title"]}))
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            # An alias can point to a different scene with the very same revision number.
            if self._scene_resolve(conn, incident_id) != incident_id:
                return None
            conn.executemany(
                "insert into scene_ai_artifacts(incident_id, kind, revision, content_json) "
                "select id, ?, revision, ? from scene_incidents where id=? and revision=? and state!='merged' "
                "and exists(select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
                "where p.incident_id=scene_incidents.id) "
                "on conflict(incident_id, kind) do update set revision=excluded.revision, content_json=excluded.content_json "
                "where scene_ai_artifacts.revision!=excluded.revision",
                [(output_kind, json.dumps(content, ensure_ascii=False), incident_id, revision)
                 for output_kind, content in outputs],
            )
            return self._read_ai_artifact(conn, incident_id, revision, kind)

    def scene_incident_metadata(self, event_ids):
        """Return canonical incident metadata for events without expanding scenes."""
        normalized = sorted({int(event_id) for event_id in event_ids if int(event_id) > 0})
        if not normalized:
            return {}
        result = {}
        with self._connect() as conn:
            for offset in range(0, len(normalized), 500):
                chunk = normalized[offset:offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "select m.event_id,p.incident_id from scene_event_membership m "
                    "join scene_episodes p on p.id=m.episode_id "
                    f"where m.event_id in ({placeholders})",
                    chunk,
                ).fetchall()
                incident_ids = sorted({str(row["incident_id"]) for row in rows})
                decisions = {}
                if incident_ids:
                    incident_placeholders = ",".join("?" for _ in incident_ids)
                    decision_rows = conn.execute(
                        "select p.incident_id,d.* from scene_activity_decisions d "
                        "join scene_event_establishment x on x.decision_id=d.id "
                        "join scene_event_membership m on m.event_id=x.event_id "
                        "join scene_episodes p on p.id=m.episode_id "
                        f"where p.incident_id in ({incident_placeholders}) "
                        "order by p.incident_id,(d.verdict='supported') desc,d.created_at",
                        incident_ids,
                    ).fetchall()
                    for decision in decision_rows:
                        decisions.setdefault(str(decision["incident_id"]), decision)
                for row in rows:
                    incident_id = str(row["incident_id"])
                    result[int(row["event_id"])] = {
                        "incident_id": incident_id,
                        "establishment": self._scene_establishment_payload(
                            decisions.get(incident_id)
                        ),
                    }
        return result

    @staticmethod
    def _scene_query_where(*, start_epoch=None, end_epoch=None, camera_id="", event_type="all", object_label="", zone="", min_confidence=0.0, review="", object_class="", priority=""):
        clauses=["i.state != 'unconfirmed'", "exists(select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id where p.incident_id=i.id)"]
        args=[]
        if start_epoch is not None:
            clauses.append("i.end_epoch>=?"); args.append(start_epoch)
        if end_epoch is not None:
            clauses.append("i.start_epoch<?"); args.append(end_epoch)
        # Cameras, labels and zones each take several values separated by commas;
        # within one filter any value matches, and the filters combine with "and".
        chosen=filter_values
        priorities = chosen(priority)
        if priorities:
            ranks = [PRIORITY_LEVELS.index(value) for value in priorities if value in PRIORITY_LEVELS]
            clauses.append("coalesce((select max(q.priority_rank) from scene_episodes p "
                           "join scene_episode_priorities q on q.episode_id=p.id where p.incident_id=i.id),1) "
                           "in (select value from json_each(?))")
            args.append(json.dumps(ranks))
        cameras=chosen(camera_id)
        if cameras:
            clauses.append("exists(select 1 from scene_episodes p where p.incident_id=i.id and p.camera_id in ("+",".join("?"*len(cameras))+"))")
            args.extend(cameras)
        observed="select 1 from scene_observations o join scene_episodes p on p.id=o.episode_id where p.incident_id=i.id and " + _DISPLAY_CONFIDENCE_SQL
        if event_type in {"object","motion"}:
            # An object incident has a qualifying object (its establishment
            # says so); anything else established is motion, doorbell or
            # speech. Incidents from before establishment fall back to whether
            # they have a displayable detection.
            object_kind=("(exists("+_INCIDENT_SUPPORTED_SQL+" and "+_DECISION_KIND_SQL+"='object') or "
                         "(not exists("+_INCIDENT_SUPPORTED_SQL+" and "+_DECISION_KIND_SQL+" is not null) "
                         "and exists("+observed+")))")
            clauses.append(("not " if event_type=="motion" else "")+object_kind)
        # A confidence floor asks for one displayable observation at or above it.
        # With labels selected, the same observation must satisfy both.
        floor=max(0.0,min(float(min_confidence or 0.0),1.0)) if event_type!="motion" else 0.0
        confident=" and cast(json_extract(o.payload_json,'$.confidence') as real)>=?" if floor>0 else ""
        labels=chosen(object_label)
        if labels:
            clauses.append("exists(select 1 from scene_observations o join scene_objects s on s.id=o.object_id "
                           "join scene_episodes p on p.id=o.episode_id where p.incident_id=i.id and "+_DISPLAY_CONFIDENCE_SQL+" and "+EventStoreSceneMixin._scene_label_sql()+" in ("+",".join("?"*len(labels))+")"+confident+")")
            args.extend(labels)
            if floor>0:
                args.append(floor)
        elif floor>0 and event_type=="object":
            clauses.append("exists("+observed+confident+")")
            args.append(floor)
        elif floor>0:
            # Objects and motion together: the floor applies to incidents with
            # detections; motion-only incidents have no confidence to compare.
            clauses.append("(not exists("+observed+") or exists("+observed+confident+"))")
            args.append(floor)
        zones=chosen(zone)
        if zones:
            # Start from this incident's episodes (CROSS JOIN fixes the order).
            # Left to choose, the planner walks every row of the zone for each
            # incident, which took over a second per day of incidents.
            clauses.append("exists(select 1 from scene_episodes p "
                           "cross join scene_observation_zones z on z.episode_id=p.id "
                           "where p.incident_id=i.id and z.zone in ("+",".join("?"*len(zones))+"))")
            args.extend(zones)
        object_classes=chosen(object_class)
        if object_classes:
            from .object_classes import object_class_filter_sql
            clause,class_args=object_class_filter_sql(object_classes)
            clauses.append(clause); args.extend(class_args)
        # "reviewed" means a person recorded Reviewed or Nothing here; an incident
        # kept for later still needs looking at.
        if review in {"reviewed","unreviewed"}:
            clauses.append(("" if review=="reviewed" else "not ")+
                           "exists(select 1 from scene_incident_reviews r where r.incident_id=i.id "
                           "and r.verdict in ('reviewed','nothing_here'))")
        return " and ".join(clauses),args

    @staticmethod
    def _scene_label_sql():
        return ("coalesce(s.label_override,(select json_extract(first.payload_json,'$.label') from scene_observations first "
                "where first.object_id=o.object_id order by first.captured_epoch,first.id limit 1))")

    def scene_incident_facets(self, *, start_epoch=None, end_epoch=None, camera_id="", object_label="", object_class=""):
        """Cameras, labels, classes and zones of the incidents in a window.

        Cameras, labels and classes cover the whole window, so a choice never
        hides its alternatives. Zones narrow to the chosen cameras, labels and
        classes: the zones of those cameras, in incidents with those objects.
        """
        bounds = (
            None if start_epoch is None else float(start_epoch),
            None if end_epoch is None else float(end_epoch),
        )
        cameras, labels, classes = tuple(filter_values(camera_id)), tuple(filter_values(object_label)), tuple(filter_values(object_class))
        # The window's facets are kept once; narrowed zones per choice, so a
        # new choice of cameras or objects asks only for its zones.
        result = self._cached_scene_facet(bounds, lambda: self._query_scene_incident_facets(
            start_epoch=start_epoch, end_epoch=end_epoch))
        if cameras or labels or classes:
            result = {**result, "zones": self._cached_scene_facet((*bounds, cameras, labels, classes), lambda: self._query_scene_incident_zones(
                start_epoch=start_epoch, end_epoch=end_epoch, camera_id=camera_id, object_label=object_label, object_class=object_class))}
        return {name: list(values) for name, values in result.items()}

    def _cached_scene_facet(self, key, query):
        cache = getattr(self, "_scene_facet_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._scene_facet_cache = cache
        if key not in cache:
            if len(cache) > 32:
                cache.clear()
            cache[key] = query()
        value = cache[key]
        return {name: list(values) for name, values in value.items()} if isinstance(value, dict) else list(value)

    def _query_scene_incident_facets(self, *, start_epoch=None, end_epoch=None):
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch)
        with self._connect() as conn:
            if start_epoch is not None or end_epoch is not None:
                # Drive from the day's incidents (CROSS JOIN fixes the order). A
                # scan of scene_objects or scene_observation_zones, or of
                # observation JSON, reads the whole history before the date applies.
                scope=("with scoped as materialized (select i.id from scene_incidents i where "+where+") , "
                       "episodes as materialized (select p.id,p.camera_id from scoped cross join scene_episodes p on p.incident_id=scoped.id) ")
                cameras=[r[0] for r in conn.execute(scope+"select distinct camera_id from episodes order by camera_id",args)]
                labels=[r[0] for r in conn.execute(
                    scope+"select distinct coalesce(nullif(s.label_override,''), nullif(s.facet_label,'')) "
                    "from episodes p cross join scene_objects s on s.episode_id=p.id "
                    "where coalesce(nullif(s.label_override,''), nullif(s.facet_label,''))!='' order by 1", args) if r[0]]
                zones=[r[0] for r in conn.execute(
                    scope+"select distinct z.zone from episodes p "
                    "cross join scene_observation_zones z on z.episode_id=p.id "
                    "where z.zone!='' order by z.zone", args) if r[0]]
                classes=self.object_class_facet_values(conn, scope, args)
                return {"camera_ids":cameras,"labels":labels,"zones":zones,"object_classes":classes}
            cameras=[r[0] for r in conn.execute("select value from scene_facet_cameras order by value") if r[0]]
            # The live feed asks for every incident. Display labels live on the
            # object, and zone names are inserted as observations arrive, so this
            # does not walk historical observation payloads.
            labels=[r[0] for r in conn.execute("select value from scene_facet_labels order by value") if r[0]]
            zones=[r[0] for r in conn.execute("select value from scene_facet_zones order by value") if r[0]]
        return {"camera_ids":cameras,"labels":labels,"zones":zones,"object_classes":self.object_class_facet_values()}

    def _query_scene_incident_zones(self, *, start_epoch=None, end_epoch=None, camera_id="", object_label="", object_class=""):
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch,camera_id=camera_id,object_label=object_label,object_class=object_class)
        cameras=filter_values(camera_id)
        # Only the chosen cameras' episodes: a cross-camera incident does not
        # offer the zones of a camera that was not chosen.
        on_camera=(" where p.camera_id in ("+",".join("?"*len(cameras))+")") if cameras else ""
        with self._connect() as conn:
            return [r[0] for r in conn.execute(
                "with scoped as materialized (select i.id from scene_incidents i where "+where+") , "
                "episodes as materialized (select p.id from scoped cross join scene_episodes p on p.incident_id=scoped.id"+on_camera+") "
                "select distinct z.zone from episodes p cross join scene_observation_zones z on z.episode_id=p.id "
                "where z.zone!='' order by z.zone", (*args, *cameras)) if r[0]]

    def scene_incident_start_epochs(self, **filters):
        """When each matching incident starts, for counting them per day."""
        where,args=self._scene_query_where(**filters)
        with self._connect() as conn:
            return [float(row[0]) for row in conn.execute("select i.start_epoch from scene_incidents i where "+where,args)]

    def count_scene_incidents(self, **filters):
        where,args=self._scene_query_where(**filters)
        with self._connect() as conn:
            return conn.execute("select count(*) from scene_incidents i where "+where,args).fetchone()[0]

    @staticmethod
    def _activity_episode_details(conn, incidents, episodes):
        """Resolve each label once per episode, using the same snapshot as the headers."""
        ids = list(episodes)
        for offset in range(0, len(ids), _ACTIVITY_PAGE_SIZE):
            page = ids[offset:offset + _ACTIVITY_PAGE_SIZE]
            slots = ",".join("?" * len(page))
            # A busy episode can have hundreds of objects with the same
            # effective label. Check observation payloads only until one
            # qualifies. Keep the object ids, even for labels shared by both
            # hidden and displayable detections. A correction wins over a face.
            for episode_id, label in conn.execute(
                "with candidates as materialized ("
                "select s.episode_id,coalesce(nullif(s.label_override,''),nullif(s.facet_label,'')) label,"
                "json_group_array(s.id) object_ids "
                f"from scene_objects s where s.episode_id in ({slots}) group by s.episode_id,label"
                ") select episode_id,label from candidates where label!='face' and exists ("
                "select 1 from json_each(candidates.object_ids) j "
                "cross join scene_observations o on o.object_id=j.value where " + _DISPLAY_CONFIDENCE_SQL + ")",
                page,
            ):
                incidents[episodes[episode_id]]["labels"].add(label)
            for episode_id, zone in conn.execute(
                "select distinct episode_id,zone from scene_observation_zones "
                f"where episode_id in ({slots}) and displayable=1 and zone!=''",
                page,
            ):
                incidents[episodes[episode_id]]["zones"].add(zone)

    def scene_activity_digest(self, *, start_epoch, end_epoch, limit=60000):
        """One compact row per incident in a window, newest first, for Activity.

        It applies the Incidents page's own filter, so a window's count is the
        rail's count. Labels follow the cards (a corrected label wins, only
        displayable detections count, faces are left out), zones are the
        displayable ones, and "reviewed" matches the review filter: Reviewed or
        Nothing here, not Keep. ``truncated`` says the newest ``limit`` were kept.

        Only incidents that start in the window are returned (the dashboard
        counts each one on its start time); the extra bound also keeps the
        index scan to the window instead of all history.
        """
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch)
        where+=" and i.start_epoch>=?"
        args=[*args,start_epoch]
        cap=max(1,min(int(limit),100000))
        with self._connect() as conn:
            # One read snapshot for all pages, so an incident merged
            # or added meanwhile cannot leave a row without its cameras or labels.
            conn.execute("begin")
            rows=conn.execute(
                "select i.id,i.start_epoch,exists(select 1 from scene_incident_reviews r where r.incident_id=i.id "
                "and r.verdict in ('reviewed','nothing_here')) reviewed from scene_incidents i where "+where+
                " order by i.start_epoch desc,i.id limit ?",(*args,cap+1)).fetchall()
            truncated=len(rows)>cap
            incidents={row["id"]:{"id":row["id"],"start_epoch":float(row["start_epoch"]),"reviewed":bool(row["reviewed"]),
                                  "cameras":set(),"labels":set(),"zones":set()} for row in rows[:cap]}
            # Resolve only the retained ids. Do not repeat the range scan,
            # membership test and sort for each dimension of the dashboard.
            ids = list(incidents)
            for offset in range(0, len(ids), _ACTIVITY_PAGE_SIZE):
                page = ids[offset:offset + _ACTIVITY_PAGE_SIZE]
                slots = ",".join("?" * len(page))
                episodes = {}
                for episode_id, incident_id, camera_id in conn.execute(
                    f"select id,incident_id,camera_id from scene_episodes where incident_id in ({slots})", page,
                ):
                    episodes[episode_id] = incident_id
                    if camera_id:
                        incidents[incident_id]["cameras"].add(camera_id)
                self._activity_episode_details(conn, incidents, episodes)
            conn.commit()
        return {"incidents":[{**item,"cameras":sorted(item["cameras"]),"labels":sorted(item["labels"]),
                              "zones":sorted(item["zones"])} for item in incidents.values()],
                "truncated":truncated}

    def list_scene_incidents(self,*,start_epoch=None,end_epoch=None,start_at=None,end_at=None,camera_id="",limit=200,offset=0,
                             event_type="all",object_label="",zone="",summary_only=False,min_confidence=0.0,review="",object_class="",priority=""):
        if start_at is not None:
            start_epoch=_epoch(start_at)
        if end_at is not None:
            end_epoch=_epoch(end_at)
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch,camera_id=camera_id,
                                          event_type=event_type,object_label=object_label,zone=zone,min_confidence=min_confidence,review=review,object_class=object_class,priority=priority)
        with self._connect() as conn:
            ids=conn.execute("select i.id,i.start_epoch from scene_incidents i where "+where+" order by i.start_epoch desc,i.id limit ? offset ?",
                             (*args,max(1,min(int(limit),1000)),max(0,int(offset)))).fetchall()
            if summary_only:
                return [{"id":row[0],"start_epoch":row[1],"events":[dict(r) for r in conn.execute(
                    "select e.id,e.camera_id,e.created_at from events e join scene_event_membership m on m.event_id=e.id "
                    "join scene_episodes p on p.id=m.episode_id where p.incident_id=?",(row[0],))]} for row in ids]
            incidents=[self._scene_payload(conn,row[0]) for row in ids]
        self.mark_deleted_recordings(incidents)
        return incidents

    def list_scene_incident_notifications(self,limit=200):
        """Recent incidents in the notification form that lifecycle events carry."""
        where,args=self._scene_query_where()
        with self._connect() as conn:
            ids=conn.execute("select i.id from scene_incidents i where "+where+" order by i.start_epoch desc,i.id limit ?",
                             (*args,max(1,min(int(limit),1000)))).fetchall()
        # Preserve the original list's ordering while releasing the WAL
        # reader between small batches. An incident can change or disappear
        # after enumeration. Never split a single incident across snapshots.
        by_id = {}
        event_owners = {}
        offset = 0
        while offset < len(ids):
            # Do not pin a WAL snapshot while queued behind another list reader.
            with self._scene_notification_cache_lock:
                with self._connect() as conn:
                    conn.execute("begin")
                    for row in ids[offset:offset + _NOTIFICATION_READ_BATCH]:
                        offset += 1
                        payload, key = self._read_scene_notification(conn, row[0])
                        if payload is None:
                            continue
                        # A merge between pages can resolve two IDs to the
                        # same incident. Refresh it in its original position.
                        canonical = payload["id"]
                        # The merge may also have retired an earlier ID
                        # *after* we read it. Only remove a confirmed alias
                        # when we have the new payload carrying its events.
                        prior = {event_owners.get(event_id) for event_id in payload["event_ids"]}
                        for previous in prior:
                            if (previous and previous != canonical and previous in by_id
                                    and self._scene_resolve(conn, previous) == canonical):
                                del by_id[previous]
                        by_id[canonical] = payload
                        for event_id in payload["event_ids"]:
                            event_owners[event_id] = canonical
                        # Batch hits, but release the reader after building a
                        # complete roster. Encode it outside the transaction.
                        if key is not None:
                            break
                if key is not None:
                    self._cache_scene_notification(key, payload)
        incidents = list(by_id.values())
        self.mark_deleted_recordings(incidents)
        return incidents

    def _card_cover_choice(self, members, present, choose):
        """Which event represents an incident on its card, and each event's capture time.

        Deciding it reads and scores every event of the incident, which is most
        of the work of listing busy incidents, and the gallery lists the same
        incidents again on every refresh, filter change and scroll. The answer
        depends only on the stored event rows, so it is kept under a digest of
        those rows: any change to an event is a different key.
        """
        if not members:
            return None, {}
        # A digest, not the rows: objects_json can run to kilobytes per event.
        digest = hashlib.blake2b(digest_size=16)
        for event in members:
            digest.update(repr(tuple(event)).encode("utf-8", "surrogatepass"))
            digest.update(b"\x00")
        key = digest.digest()
        cache = getattr(self, "_card_cover_cache", None)
        if cache is None:
            cache = self._card_cover_cache = {}
        found = cache.get(key)
        if found is None:
            presented = [present(dict(event)) for event in members]
            found = (choose(presented)["id"],
                     {event["id"]: event["snapshot_captured_at"] for event in presented if event.get("snapshot_captured_at")})
            if len(cache) >= _CARD_COVER_CACHE_ENTRIES:
                cache.clear()
            cache[key] = found
        return found[0], dict(found[1])

    def list_scene_incident_cards(self,*,start_epoch=None,end_epoch=None,start_at=None,end_at=None,camera_id="",limit=200,offset=0,
                                  event_type="all",object_label="",zone="",min_confidence=0.0,review="",object_class="",priority=""):
        """Page rows for the incident rail: cover, labels, and time, without observation history."""
        from ..incident_presenter import _best_incident_event, _event_row
        if start_at is not None:
            start_epoch=_epoch(start_at)
        if end_at is not None:
            end_epoch=_epoch(end_at)
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch,camera_id=camera_id,
                                          event_type=event_type,object_label=object_label,zone=zone,min_confidence=min_confidence,review=review,object_class=object_class,priority=priority)
        with self._connect() as conn:
            ids=[row[0] for row in conn.execute(
                "select i.id from scene_incidents i where "+where+" order by i.start_epoch desc,i.id limit ? offset ?",
                (*args,max(1,min(int(limit),1000)),max(0,int(offset))))]
            if not ids:
                return []
            placeholders=",".join("?"*len(ids))
            incidents={row["id"]:row for row in conn.execute(
                "select i.id,i.revision,i.start_epoch,i.end_epoch,json_extract(t.content_json,'$.title') ai_title,"
                "t.revision ai_title_revision from scene_incidents i left join scene_ai_artifacts t "
                f"on t.incident_id=i.id and t.kind='title' where i.id in ({placeholders})", ids)}
            episode_rows=conn.execute(
                "select p.incident_id,p.camera_id,q.priority_rank,q.priority_reason from scene_episodes p "
                "left join scene_episode_priorities q on q.episode_id=p.id "
                f"where p.incident_id in ({placeholders}) order by p.start_epoch,p.id",
                ids).fetchall()
            label_rows=conn.execute(
                "select distinct p.incident_id, coalesce(nullif(s.label_override,''), nullif(s.facet_label,'')) label "
                "from scene_objects s join scene_episodes p on p.id=s.episode_id "
                f"where p.incident_id in ({placeholders}) and exists(select 1 from scene_observations o "
                "where o.object_id=s.id and " + _DISPLAY_CONFIDENCE_SQL + ")", ids).fetchall()
            # Zones were indexed at ingest. Parsing payload_json here retained each
            # observation document for every rail refresh as history grew.
            zone_rows=conn.execute(
                "select distinct p.incident_id, z.zone zone "
                "from scene_episodes p join scene_observation_zones z "
                "on z.episode_id=p.id and z.displayable=1 "
                f"where p.incident_id in ({placeholders})",
                ids,
            ).fetchall()
            # Whether a person has looked at each incident; shown on its card.
            verdict_by={row["incident_id"]:row["verdict"] for row in conn.execute(
                f"select incident_id,verdict from scene_incident_reviews where incident_id in ({placeholders})", ids)}
            kind_by=self._scene_incident_kinds(conn, ids)
            event_rows=conn.execute(
                "select p.incident_id,e.id,e.camera_id,e.kind,e.topic,e.created_at,e.snapshot_path,e.evidence_revision,e.objects_json "
                "from events e join scene_event_membership m on m.event_id=e.id "
                "join scene_episodes p on p.id=m.episode_id "
                f"where p.incident_id in ({placeholders}) order by e.created_at,e.id", ids).fetchall()
            cover_rows=conn.execute(
                "select incident_id,snapshot_path from ("
                "select p.incident_id,o.snapshot_path,row_number() over(partition by p.incident_id order by "
                + _INCIDENT_SUBJECT_SQL + " desc,"
                "coalesce(cast(json_extract(o.payload_json,'$.detection_frame_width') as integer),0)*"
                "coalesce(cast(json_extract(o.payload_json,'$.detection_frame_height') as integer),0) desc,"
                "coalesce(cast(json_extract(o.payload_json,'$.confidence') as real),0) desc,"
                "o.captured_epoch asc,o.id asc) rank "
                "from scene_observations o join scene_episodes p on p.id=o.episode_id "
                f"where p.incident_id in ({placeholders}) and o.snapshot_path!='' and "
                + _DISPLAY_CONFIDENCE_SQL + ") where rank=1", ids).fetchall()
            observation_rows=[]
            if cover_rows:
                clauses=" or ".join("(p.incident_id=? and o.snapshot_path=?)" for _ in cover_rows)
                cover_args=[value for row in cover_rows for value in (row["incident_id"],row["snapshot_path"])]
                observation_rows=conn.execute(
                    "select p.incident_id,o.id,o.event_id,o.camera_id,o.captured_epoch,o.payload_json,o.snapshot_path, "
                    + _INCIDENT_SUBJECT_SQL + " as cover_subject "
                    "from scene_observations o join scene_episodes p on p.id=o.episode_id where "+clauses,
                    cover_args).fetchall()
            events_by = {}
            for row in event_rows:
                events_by.setdefault(row["incident_id"], []).append(row)
            observations_by = {}
            for row in observation_rows:
                item = json.loads(row["payload_json"])
                if row["snapshot_path"] and _display_confidence(item):
                    observations_by.setdefault(row["incident_id"], []).append((row, item))
            choices = {}
            unknown_sizes = []
            for incident_id in ids:
                if incident_id not in incidents:
                    continue
                members = events_by.get(incident_id, [])
                best_id, captured_by = self._card_cover_choice(members, _event_row, _best_incident_event)
                representative = next(
                    (event for event in members if event["id"] == best_id),
                    members[-1] if members else None,
                )
                picture = None
                if representative is not None and incident_id in observations_by:
                    picture = _picture_evidence(representative)
                choices[incident_id] = representative, captured_by, picture
                # Only a visible picture with unknown dimensions can win by
                # promotion. Inspect all recorded frames for those incidents,
                # including observations away from the retained cover.
                if picture is not None and picture.needs_recorded_size:
                    unknown_sizes.append(incident_id)
            recorded_rows = []
            if unknown_sizes:
                marks = ",".join("?" * len(unknown_sizes))
                recorded_rows = conn.execute(
                    "select p.incident_id,max(coalesce(cast(json_extract(o.payload_json,'$.detection_frame_width') as integer),0)*"
                    "coalesce(cast(json_extract(o.payload_json,'$.detection_frame_height') as integer),0)) pixels "
                    "from scene_observations o join scene_episodes p on p.id=o.episode_id "
                    f"where p.incident_id in ({marks}) and json_extract(o.payload_json,'$.frame_source')='recorded_main' "
                    "and " + _DISPLAY_CONFIDENCE_SQL + " group by p.incident_id", unknown_sizes).fetchall()
        cameras_by={}
        episodes_by = {}
        for row in episode_rows:
            episodes_by.setdefault(row["incident_id"], []).append(row)
            cameras_by.setdefault(row["incident_id"], [])
            if row["camera_id"] and row["camera_id"] not in cameras_by[row["incident_id"]]:
                cameras_by[row["incident_id"]].append(row["camera_id"])
        labels_by={}
        for row in label_rows:
            if row["label"]:
                labels_by.setdefault(row["incident_id"], set()).add(row["label"])
        zones_by={}
        for row in zone_rows:
            zones_by.setdefault(row["incident_id"], set()).add(str(row["zone"]))
        recorded_pixels_by={row["incident_id"]:int(row["pixels"] or 0) for row in recorded_rows}
        cards=[]
        for incident_id in ids:
            incident=incidents.get(incident_id)
            if incident is None:
                continue
            members=events_by.get(incident_id, [])
            labels=sorted(labels_by.get(incident_id, ()))
            representative, captured_by, picture = choices[incident_id]
            opener=members[0] if members else None
            raw_trigger=str((opener["topic"] if opener else None) or "camera").lower()
            trigger="ema" if raw_trigger in {"ema","adaptive","visual_backup","adaptive/visual_backup"} else "speech" if raw_trigger==SPEECH_TOPIC else "doorbell" if raw_trigger==DOORBELL_TOPIC else "camera"
            snapshot_observation_id=None
            snapshot_url=None
            selected = None
            if picture is not None:
                selected = _scene_observation_cover(
                    picture, observations_by[incident_id], recorded_pixels_by.get(incident_id, 0),
                )
            if selected is not None:
                cover = selected["row"]
                representative = next(
                    (event for event in members if event["id"] == cover["event_id"]),
                    representative,
                )
                snapshot_observation_id=cover["id"]
                snapshot_url=f"/api/incidents/observations/{snapshot_observation_id}/snapshot"
                snapshot_path="available"
                cover_file=str(cover["snapshot_path"] or "")
                snapshot_captured_at=_iso(cover["captured_epoch"])
                cover_objects=_card_cover_objects(_json(selected["objects"]))
            elif representative is not None and representative["snapshot_path"]:
                snapshot_path="available"
                cover_file=str(representative["snapshot_path"])
                snapshot_captured_at=captured_by.get(representative["id"])
                cover_objects=_card_cover_objects(representative["objects_json"])
            else:
                snapshot_path=""
                cover_file=""
                snapshot_captured_at=None
                cover_objects=[]
            cover_event_id=int(representative["id"]) if representative is not None and snapshot_path else None
            cards.append({
                **priority_fields(episodes_by.get(incident_id, ())),
                "id":incident_id,
                "incident_id":incident_id,
                "ai_title":incident["ai_title"],
                "ai_title_revision":incident["ai_title_revision"],
                "revision":int(incident["revision"] or 0),
                "schema_version":3,
                "camera_id":str(
                    (representative["camera_id"] if representative is not None else "")
                    or (cameras_by.get(incident_id) or [""])[0]
                ),
                "camera_ids":cameras_by.get(incident_id, []),
                "start_at":_iso(incident["start_epoch"]),
                "end_at":_iso(incident["end_epoch"]),
                "start_epoch":incident["start_epoch"],
                "last_epoch":incident["end_epoch"],
                "created_at":representative["created_at"] if representative is not None else _iso(incident["start_epoch"]),
                "representative_event_id":representative["id"] if representative is not None else None,
                "evidence_revision":int(representative["evidence_revision"] or 0) if representative is not None else 0,
                "snapshot_path":snapshot_path,
                "snapshot_url":snapshot_url,
                "snapshot_observation_id":snapshot_observation_id,
                # Where the cover is stored. Private: the caller names the file's
                # version from it and removes it before the card is sent.
                "_cover_file":cover_file,
                **({"snapshot_captured_at":snapshot_captured_at} if snapshot_captured_at else {}),
                "labels":labels,
                "zones":sorted(zones_by.get(incident_id, ())),
                "has_objects":bool(labels),
                "kind":kind_by.get(incident_id) or ("object" if labels else "motion"),
                "trigger_source":trigger,
                "review_verdict":verdict_by.get(incident_id),
                "event_count":len(members),
                "event_ids":[event["id"] for event in members],
                "objects":cover_objects,
                "events":[{
                    "id":event["id"],
                    "camera_id":event["camera_id"],
                    "kind":event["kind"],
                    "created_at":event["created_at"],
                    **({"snapshot_captured_at":captured_by[event["id"]]} if event["id"] in captured_by else {}),
                    "evidence_revision":int(event["evidence_revision"] or 0),
                    "has_objects":bool(labels),
                    "labels":labels,
                    "trigger_source":trigger if event is opener else "camera",
                    **({"objects":cover_objects} if cover_event_id is not None and int(event["id"]) == cover_event_id else {}),
                } for event in members],
            })
        return cards

    def record_scene_observations(self,event_id,observations,*,activity=True):
        observations = list(observations)
        with self._recording_write("", observations) as conn:
            conn.profile_lookup("episode_lookup", phases=SCENE_INGEST_PROFILE_FIELDS)
            conn.execute("begin immediate")
            row=conn.execute("select * from events where id=?",(event_id,)).fetchone()
            if row:
                retained=[]
                for observation in observations:
                    item=dict(observation)
                    if item.get("snapshot_path"):
                        retained_path=self._acquired_media_path(
                            conn,item["snapshot_path"]
                        )
                        item["snapshot_path"]=retained_path
                        if not retained_path:
                            item["snapshot_visible"]=False
                    retained.append(item)
                projected=dict(row)
                projected["objects_json"]=_json([*_objects(row["objects_json"]),{"status":"scene_observations","observations":retained}])
                self._scene_ingest(conn,projected,activity=activity)

    def scene_observation(self,observation_id):
        with self._connect() as conn:
            row=conn.execute("select o.*,s.label_override,s.association_locked from scene_observations o join scene_objects s on s.id=o.object_id where o.id=?",(observation_id,)).fetchone()
            return dict(row) if row else None

    def scene_has_search_observation(self, event_id):
        with self._connect() as conn:
            return conn.execute(
                "select 1 from scene_observations where event_id=? and snapshot_path!='' limit 1",
                (int(event_id),),
            ).fetchone() is not None

    def scene_observation_media(self, event_id):
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "select id, snapshot_path from scene_observations where event_id=? and snapshot_path!=''",
                (int(event_id),),
            )]

    def scene_observation_payloads(self, observation_ids):
        identifiers = [str(item) for item in observation_ids if item]
        if not identifiers:
            return []
        rows = []
        with self._connect() as conn:
            for start in range(0, len(identifiers), 200):
                chunk = identifiers[start:start + 200]
                placeholders = ",".join("?" * len(chunk))
                rows.extend(dict(row) for row in conn.execute(
                    f"select * from scene_observations where id in ({placeholders})", chunk,
                ))
        return rows

    def scene_search_observations(self,event_id=None,after_id="",limit=100):
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "select * from scene_observations where snapshot_path!='' and id>? "
                + ("and event_id=? " if event_id is not None else "") + "order by id limit ?",
                (after_id, *((event_id,) if event_id is not None else ()), max(1,min(int(limit),1000))))]

    def scene_identities_of(self,event_id):
        """The accepted identities the event's scene identities hold now."""
        with self._connect() as conn:
            row=conn.execute("select payload_json from scene_identities where event_id=?",(int(event_id),)).fetchone()
        return list(json.loads(row[0])) if row and row[0] else []

    def _connect_scene_incidents(self, conn, incident_id, source):
        conn.execute("update scene_episodes set incident_id=? where incident_id=?",(incident_id,source))
        conn.execute("insert or replace into scene_aliases values(?,?)",(source,incident_id))
        conn.execute("update scene_aliases set incident_id=? where incident_id=?",(incident_id,source))
        conn.execute("update scene_incidents set state='merged' where id=?",(source,))
        self._carry_incident_review(conn,source,incident_id)
        conn.execute("delete from scene_notification_outbox where incident_id=?",(source,))
        self._scene_merge_shared_objects(conn,incident_id)

    def update_scene_identities(self,event_id,identities,*,routes=()):
        """Attach accepted identity evidence and conservatively connect episodes.

        Appearance candidates never enter this path. Repeated stationary presence
        cannot bridge incidents: an observation must contain measured movement.
        """
        accepted=[dict(i) for i in identities if i.get("status") in {"confirmed","automatic"} and int(i.get("identity_id") or 0)>0]
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            member=conn.execute("select p.*,e.created_at from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
                                "join events e on e.id=m.event_id where e.id=?",(event_id,)).fetchone()
            if member is None:
                return
            raw=_json(accepted)
            old=conn.execute("select payload_json from scene_identities where event_id=?",(event_id,)).fetchone()
            identity_changed = old is None or old[0] != raw
            connected = False
            conn.execute("insert into scene_identities values(?,?) on conflict(event_id) do update set payload_json=excluded.payload_json",(event_id,raw))
            incident_id=member["incident_id"]
            at=_epoch(member["created_at"])
            def person_interval(anchor):
                people = conn.execute(
                    "select count(distinct object_id),min(captured_epoch),max(captured_epoch) from scene_observations "
                    "where event_id=? and json_extract(payload_json,'$.label') in ('person','pedestrian')",(anchor,)).fetchone()
                if people[0] != 1:
                    return None
                return people[1], people[2]
            current_interval = person_interval(event_id)
            route_values = [r.model_dump() if hasattr(r,"model_dump") else r for r in routes]
            search_window = max([45.0, *[float(r.get("max_seconds",45)) for r in route_values if r.get("enabled",True)]])
            def active(anchor):
                # Identity links use the same physical evidence as episode
                # establishment. Detector-box drift and newly-seen flags do
                # not turn a stationary person into a cross-camera bridge.
                decisions = conn.execute("select d.evidence_json from scene_activity_decisions d "
                    "join scene_activity_admissions a on a.decision_id=d.id where a.event_id=?", (anchor,))
                supporting = set()
                for row in decisions:
                    evidence = json.loads(row[0])
                    zone = evidence.get("zone_interpretation")
                    # A recorded zone rejection cannot admit this camera. Decisions
                    # made before zone establishment remain as they were recorded.
                    if isinstance(zone, dict) and zone.get("establishment_eligible") is False:
                        continue
                    supporting.update(evidence.get("supporting_observation_ids") or [])
                for key in supporting:
                    observed = conn.execute("select payload_json from acquired_observations where id=?", (key,)).fetchone()
                    if observed and json.loads(observed[0]).get("label") in {"person","pedestrian"}:
                        return True
                return False
            if len({i["identity_id"] for i in accepted})==1 and current_interval and not member["boundary_locked"] and active(event_id):
                candidates=conn.execute("select s.event_id,s.payload_json,p.*,e.created_at from scene_identities s "
                                        "join events e on e.id=s.event_id join scene_event_membership m on m.event_id=e.id "
                                        "join scene_episodes p on p.id=m.episode_id where p.camera_id!=? and e.created_at>=? and e.created_at<=? "
                                        "and p.boundary_locked=0 order by e.created_at desc",(member["camera_id"],_iso(at-search_window),_iso(at+search_window))).fetchall()
                known={int(i["identity_id"]) for i in accepted}
                matches={}
                for c in candidates:
                    other_known={int(i["identity_id"]) for i in json.loads(c["payload_json"])}
                    other_interval=person_interval(c["event_id"])
                    if known != other_known or not other_interval or c["incident_id"]==incident_id:
                        continue
                    other_at=_epoch(c["created_at"])
                    # Conflicting simultaneous sightings do not establish a
                    # transition. Overlapping camera views need human review.
                    if min(current_interval[1],other_interval[1]) >= max(current_interval[0],other_interval[0]):
                        continue
                    transition_gap=max(current_interval[0],other_interval[0])-min(current_interval[1],other_interval[1])
                    previous_camera,next_camera=(c["camera_id"],member["camera_id"]) if other_at<=at else (member["camera_id"],c["camera_id"])
                    windows=[]
                    for route in route_values:
                        if not route.get("enabled",True):
                            continue
                        if (route["from_camera"],route["to_camera"])==(previous_camera,next_camera) or (route.get("bidirectional") and (route["to_camera"],route["from_camera"])==(previous_camera,next_camera)):
                            windows.append((route.get("min_seconds",0),route.get("max_seconds",45)))
                    if not any(low<=transition_gap<=high for low,high in (windows or [(0,45)])):
                        continue
                    if active(c["event_id"]):
                        matches[c["incident_id"]]=c
                # Competing accepted identities/episodes require human review.
                if len(matches)==1:
                    connected = True
                    source=next(iter(matches))
                    self._connect_scene_incidents(conn, incident_id, source)
                    other_event=matches[source]["event_id"]
                    people=[]
                    for anchor in (other_event,event_id):
                        ids={o["object_id"] for o in conn.execute("select object_id,payload_json from scene_observations where event_id=?",(anchor,)) if json.loads(o["payload_json"]).get("label") in {"person","pedestrian"}}
                        people.append(ids)
                    if all(len(ids)==1 for ids in people) and len(known)==1:
                        self._scene_join_subjects(conn,next(iter(people[0])),next(iter(people[1])))
                    conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) values(?,0,?,?)",
                                 (incident_id,_json({"operation":"identity_connection","source_incident_id":source,"event_id":event_id}),time.time()))
                    self._scene_recalculate(conn,incident_id)
            if identity_changed or connected:
                self._scene_changed(conn,incident_id)

    def _pending_scene_markers(self, conn, limit):
        # A provisional establishment stays queued without taking a place
        # from the ready incidents behind it.
        rows, after = [], -1
        while len(rows) < limit:
            page = conn.execute(
                "select rowid, incident_id, revision from scene_notification_outbox "
                "where payload_json='' and rowid>? order by rowid limit ?",
                (after, max(16, limit)),
            ).fetchall()
            if not page:
                break
            after = page[-1]["rowid"]
            for row in page:
                if not self._scene_establishment_held(conn, str(row["incident_id"])):
                    rows.append(row)
                    if len(rows) == limit:
                        break
        return rows

    def _pending_scene_entry(self, conn, row):
        """Read the marker, roster and unpublished zone facts in one snapshot."""
        incident_id = str(row["incident_id"])
        payload = (
            self._scene_notification_payload(conn, incident_id)
            if self._scene_resolve(conn, incident_id) == incident_id else None
        )
        if payload is None:
            # An orphan can only clear markers up to the revision we observed.
            return {"incident_id": incident_id, "revision": int(row["revision"]), "payload": None}
        zone_alerts = self._pending_zone_alerts(conn, incident_id)
        if zone_alerts:
            payload = {**payload, "zone_alerts": zone_alerts}
        return {"incident_id": incident_id, "revision": int(payload["revision"]), "payload": payload}

    def scene_pending_notifications(self,limit=100):
        """Newest snapshot for each incident with an unpublished change.

        Each entry carries the revision it was built at; acknowledging it
        clears every pending revision up to that one.
        """
        entries, orphaned = [], []
        with self._connect() as conn:
            conn.execute("begin")
            try:
                for row in self._pending_scene_markers(conn, limit):
                    entry = self._pending_scene_entry(conn, row)
                    if entry["payload"] is None:
                        orphaned.append((entry["incident_id"], entry["revision"]))
                    else:
                        entries.append(entry)
            finally:
                conn.rollback()
        for incident_id, revision in orphaned:
            self.acknowledge_scene_notification(incident_id, revision)
        self.mark_deleted_recordings(entry["payload"] for entry in entries)
        return entries

    def acknowledge_scene_notification(self, incident_id, revision, *, zone_alert_ids=()):
        with self._lock,self._connect() as conn:
            if zone_alert_ids:
                # The exact facts that were published can now belong to a
                # different incident after an episode merge or split.
                conn.execute(
                    "update scene_zone_alerts set published=1 where alert_id in (select value from json_each(?))",
                    (_json(zone_alert_ids),),
                )
            conn.execute(
                "delete from scene_notification_outbox where incident_id=? and revision<=? and payload_json=''",
                (incident_id, revision),
            )

    def settle_scene_incidents(self,now=None):
        now=time.time() if now is None else now
        with self._lock,self._connect() as conn:
            self._settle_provisional_establishments(conn, now)
            ids=conn.execute("select i.id from scene_incidents i where state='active' and "
                             "exists(select 1 from scene_episodes p where p.incident_id=i.id) and "
                             "not exists(select 1 from scene_episodes p where p.incident_id=i.id and p.last_activity_epoch>?)",(now-45,)).fetchall()
            for row in ids:
                conn.execute("update scene_incidents set state='complete' where id=?",(row[0],))
                historical=conn.execute("select historical from scene_incidents where id=?",(row[0],)).fetchone()[0]
                self._scene_changed(conn,row[0],notify=not historical)

    def correct_scene_incident(self,incident_id,expected_revision,correction):
        """Optimistic, atomic corrections. Raw model evidence is never rewritten."""
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            incident_id=self._scene_resolve(conn,incident_id)
            current=conn.execute("select * from scene_incidents where id=?",(incident_id,)).fetchone()
            if not current:
                raise LookupError("incident not found")
            if current["revision"]!=expected_revision:
                raise SceneConflict("incident changed; refresh before correcting")
            operation=correction.get("operation")
            if operation=="merge":
                for source in dict.fromkeys(correction.get("incident_ids",[])):
                    source=self._scene_resolve(conn,source)
                    if source==incident_id:
                        continue
                    revision=conn.execute("select revision from scene_incidents where id=?",(source,)).fetchone()
                    if not revision:
                        raise LookupError("merge incident not found")
                    if correction.get("expected_revisions",{}).get(source)!=revision[0]:
                        raise SceneConflict("merge incident changed; refresh before correcting")
                    conn.execute("update scene_episodes set incident_id=?,boundary_locked=1 where incident_id=?",(incident_id,source))
                    conn.execute("insert or replace into scene_aliases values(?,?)",(source,incident_id))
                    conn.execute("update scene_aliases set incident_id=? where incident_id=?",(incident_id,source))
                    conn.execute("update scene_incidents set state='merged' where id=?",(source,))
                    self._carry_incident_review(conn,source,incident_id)
                    conn.execute("delete from scene_notification_outbox where incident_id=?",(source,))
                self._scene_merge_shared_objects(conn,incident_id)
            elif operation=="split":
                selected=set(correction.get("episode_ids",[]))
                all_ids={r[0] for r in conn.execute("select id from scene_episodes where incident_id=?",(incident_id,))}
                if not selected or not selected<all_ids:
                    raise ValueError("select some, but not all, camera episodes to split")
                new_id="incident-"+uuid.uuid4().hex
                conn.execute("insert into scene_incidents(id,start_epoch,end_epoch,historical,state) values(?,?,?,?,?)",(new_id,current["start_epoch"],current["end_epoch"],current["historical"],current["state"]))
                for episode_id in selected:
                    conn.execute("update scene_episodes set incident_id=?,boundary_locked=1 where id=?",(new_id,episode_id))
                conn.execute("update scene_episodes set boundary_locked=1 where incident_id=?",(incident_id,))
                # An association may span camera episodes. After splitting,
                # subjects must be independently owned by each incident.
                subjects=conn.execute("select distinct o.object_id from scene_observations o join scene_episodes p on p.id=o.episode_id where p.incident_id=?",(new_id,)).fetchall()
                for subject in subjects:
                    owner=conn.execute("select * from scene_objects where id=?",(subject[0],)).fetchone()
                    moved=conn.execute("select o.id,o.episode_id from scene_observations o join scene_episodes p on p.id=o.episode_id where p.incident_id=? and o.object_id=?",(new_id,subject[0])).fetchall()
                    remaining=conn.execute("select 1 from scene_observations o join scene_episodes p on p.id=o.episode_id where p.incident_id=? and o.object_id=? limit 1",(incident_id,subject[0])).fetchone()
                    if remaining:
                        cloned="object-"+uuid.uuid4().hex
                        conn.execute("insert into scene_objects(id,episode_id,label_override,association_locked,facet_label) values(?,?,?,1,?)",
                                     (cloned,moved[0]["episode_id"],owner["label_override"],owner["facet_label"]))
                        self._note_scene_label(conn, owner["label_override"] or owner["facet_label"])
                        conn.executemany("update scene_observations set object_id=? where id=?",[(cloned,o["id"]) for o in moved])
                        for moved_episode in {o["episode_id"] for o in moved}:
                            conn.execute("update scene_track_aliases set object_id=? where episode_id=? and object_id=?",(cloned,moved_episode,subject[0]))
                        self._scene_remap_appearance(conn,[subject[0]])
                        original_episode=conn.execute("select episode_id from scene_observations where object_id=? limit 1",(subject[0],)).fetchone()[0]
                        conn.execute("update scene_objects set episode_id=?,association_locked=1 where id=?",(original_episode,subject[0]))
                    else:
                        conn.execute("update scene_objects set episode_id=?,association_locked=1 where id=?",(moved[0]["episode_id"],subject[0]))
                self._scene_recalculate(conn,new_id)
                self._refresh_scene_establishment(conn,new_id)
                self._scene_refresh_incident_alerts(conn,new_id)
                self._scene_changed(conn,new_id)
            elif operation in {"label","associate","separate"}:
                owned={r[0] for r in conn.execute("select s.id from scene_objects s join scene_episodes p on p.id=s.episode_id where p.incident_id=?",(incident_id,))}
                if operation=="label":
                    label=str(correction.get("label") or "").strip()
                    if correction.get("object_id") not in owned or not label or len(label)>100:
                        raise ValueError("a scene object and a label of 1 to 100 characters are required")
                    previous=conn.execute("select label_override,facet_label from scene_objects where id=?",(correction["object_id"],)).fetchone()
                    conn.execute("update scene_objects set label_override=? where id=?",(label,correction["object_id"]))
                    self._note_scene_label(conn, label)
                    if previous:
                        old=previous["label_override"] or previous["facet_label"]
                        if old and old!=label:
                            self._forget_unused_scene_label(conn, old)
                elif operation=="associate":
                    ids=list(dict.fromkeys(correction.get("object_ids",[])))
                    if len(ids)<2 or not set(ids)<=owned:
                        raise ValueError("select at least two objects from this incident")
                    # Every id is a subject of this incident (owned), so each join writes.
                    for source in ids[1:]:
                        self._scene_join_subjects(conn,ids[0],source,authority="operator")
                    # The join moves embeddings by subject; one stored under the
                    # wrong subject takes its observation's here.
                    self._scene_remap_appearance(conn,ids)
                    conn.execute("update scene_objects set association_locked=1 where id=?",(ids[0],))
                else:
                    ids=list(dict.fromkeys(correction.get("observation_ids",[])))
                    if not ids:
                        raise ValueError("select observations to separate")
                    new_object="object-"+uuid.uuid4().hex
                    affected_objects={new_object}
                    for index,observation_id in enumerate(ids):
                        row=conn.execute("select * from scene_observations where id=?",(observation_id,)).fetchone()
                        if row is None or row["object_id"] not in owned:
                            raise ValueError("observation does not belong to this incident")
                        if index==0:
                            separated_label=str(json.loads(row["payload_json"]).get("label") or "")
                            conn.execute("insert into scene_objects(id,episode_id,association_locked,facet_label) values(?,?,1,?)",
                                         (new_object,row["episode_id"],separated_label))
                            self._note_scene_label(conn, separated_label)
                        affected_objects.add(row["object_id"])
                    self._scene_move_sightings(conn,ids,new_object,authority="operator",demote=False)
                    # Every key of the affected subjects, and every key whose
                    # alias names one: a separated track can now describe more
                    # than one subject, and its alias then goes.
                    subjects=sorted(affected_objects)
                    marks=",".join("?"*len(subjects))
                    keys={tuple(key) for key in conn.execute(
                        "select distinct episode_id,track_key from scene_observations "
                        "where object_id in (%s) and track_key!=''" % marks,subjects)}
                    keys|={tuple(key) for key in conn.execute(
                        "select episode_id,track_key from scene_track_aliases where object_id in (%s)" % marks,subjects)}
                    self._scene_rebuild_key_aliases(conn,keys,demote=False)
            else:
                raise ValueError("unknown correction operation")
            self._scene_recalculate(conn,incident_id)
            self._refresh_scene_establishment(conn,incident_id)
            conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) values(?,?,?,?)",
                         (incident_id,expected_revision+1,_json(correction),time.time()))
            # The returned page and the correction's marker see current alert
            # decisions, not those stored before the correction moved sightings.
            self._scene_refresh_incident_alerts(conn,incident_id)
            self._scene_changed(conn,incident_id)
            payload=self._scene_payload(conn,incident_id)
        self.mark_deleted_recordings([payload])
        return payload

    @staticmethod
    def _scene_recalculate(conn,incident_id):
        conn.execute("update scene_incidents set start_epoch=(select min(start_epoch) from scene_episodes where incident_id=?),"
                     "end_epoch=(select max(end_epoch) from scene_episodes where incident_id=?) where id=?",(incident_id,incident_id,incident_id))
