"""Durable scene membership. Alert policy never decides what was observed.

All writes share the event transaction. Observations are append-only; object
associations and operator corrections are revisioned projections of that evidence.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from functools import cache, wraps
from itertools import chain
from datetime import datetime, timezone
from .incident_priority import LEVELS as PRIORITY_LEVELS, REJECTED, activity_and_candidates, priority_fields
from ..incident_utils import DEFAULT_INCIDENT_GAP_SECONDS, display_confidence as _display_confidence, incident_subject, portable_media_path
from ..main_database import create_index_logged
from ..perf_samples import ACQUISITION_PROFILE_FIELDS
from ..scene_identity import observation_identity
from .live_links import (
    LINK_OVERLAP, LINK_SECONDS, LIVE_SOURCES, RECORDED_SOURCE, RIVAL_OVERLAP, SAME_FRAME_SECONDS, SAME_LOOK_OVERLAP,
    SAMPLE_SECONDS, LinkContext, Look, contested, live_links, normalized_box, same_live_look,
)
from .object_classes import reconcile_object_ignores, remember_ignored_observations
from .scene_acquisition import insert_rows, packed_rows
from .scene_continuity import CAMERA_EPISODES, CAMERA_GROUP, CAMERA_RUN_SQL, attach_handoff, match_activity
from ..scene_zone_admission import (
    DOORBELL_INCIDENT_REASONS,
    MOTION_INCIDENT_REASONS,
    SPEECH_INCIDENT_REASONS,
    UNCLASSIFIED_INCIDENT_REASONS,
    combined_incident_kind,
)

# Inclusive timings: projection and sample loading can run inside ingestion.
SCENE_PROFILE_FIELDS = (
    "scene_ingest_ms", "scene_ingest_sql_ms", "scene_project_ms", "scene_project_sql_ms",
    "sample_load_ms", "sample_load_sql_ms", "loaded_samples_count", "projection_candidates_count",
)
SCENE_INGEST_PROFILE_FIELDS = SCENE_PROFILE_FIELDS + ACQUISITION_PROFILE_FIELDS


def timed_scene_phase(field, sql_field):
    def decorate(method):
        @wraps(method)
        def measured(self, conn, *args, **kwargs):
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
# Open episodes, newest first. Usually there is none, so an
# unbounded "start_epoch<=?" read every past episode of the camera under the
# shared writer. An episode that started before :earliest can still be open
# only if it is in the long-episode index.
OPEN_EPISODE_SQL = f"""
    select p.* from scene_episodes p join scene_incidents i on i.id=p.incident_id
    where p.rowid in (
        select rowid from scene_episodes
        where camera_id=:camera and start_epoch between :earliest and :latest
        union all
        select rowid from scene_episodes
        where camera_id=:camera and start_epoch<:earliest and {LONG_CONTEXT_EPISODE}
    ) and i.state!='unconfirmed' and p.boundary_locked=0 and p.last_activity_epoch>=:active_after
    order by p.start_epoch desc,p.end_epoch desc,p.rowid desc
"""
SCENE_NOTIFICATION_CACHE_MAX_BYTES = 16 * 1024 * 1024
_NOTIFICATION_READ_BATCH = 4
_ACTIVITY_PAGE_SIZE = 500


# Card cover choices kept in memory, one per incident listed recently.
_CARD_COVER_CACHE_ENTRIES = 4000

# Whether observation ``o`` is not scenery, such as a parked car.
_NOT_SCENERY_SQL = (
    "(coalesce(json_extract(o.payload_json,'$.activity_role'),'')!='scene_context' and "
    "coalesce(json_extract(o.payload_json,'$.cover_scene_context'),0)=0 and "
    "not exists(select 1 from scene_observation_decisions d "
    "where d.observation_id=o.id and json_extract(d.payload_json,'$.eligible')=0 "
    "and exists(select 1 from json_each(d.payload_json,'$.reasons') "
    "where value='stationary_scene_context')))"
)

# Live acquisition can precede activity attribution. The observation's
# stationary decision survives later cover changes. Other alert rejections
# (e.g. motion correlation) do not make a detection a bystander.
_INCIDENT_SUBJECT_SQL = (
    "(coalesce(json_extract(o.payload_json,'$.incident_eligible'),1)!=0 and " + _NOT_SCENERY_SQL + ")"
)

# The same acquisition can belong to two episodes with different rules.
_PRIORITY_JOIN = (
    " left join scene_priority_observations r on r.episode_id=o.episode_id "
    "and r.observation_id=coalesce(nullif(o.source_observation_id,''),o.id) "
)

# display_confidence as SQL, for bounded card/label queries before loading payloads.
_DISPLAY_CONFIDENCE_SQL = (
    "coalesce(json_extract(o.payload_json,'$.confidence_eligible'),1)!=0 and "
    "(json_extract(o.payload_json,'$.confidence_threshold') is null or "
    "cast(json_extract(o.payload_json,'$.confidence') as real)>="
    "cast(json_extract(o.payload_json,'$.confidence_threshold') as real))"
)


class _Instants:
    """Append-only time buckets. Break ties in original insertion order."""

    def __init__(self, tolerance):
        self.tolerance = tolerance
        self.entries = []
        self.buckets = {}

    def add(self, captured, item):
        slot = math.floor(captured / self.tolerance)
        self.buckets.setdefault(slot, []).append(len(self.entries))
        self.entries.append((captured, item))

    def near(self, captured):
        low = math.floor((captured - self.tolerance) / self.tolerance)
        high = math.floor((captured + self.tolerance) / self.tolerance)
        indices = chain.from_iterable(self.buckets.get(slot, ()) for slot in range(low, high + 1))
        for index in sorted(indices):
            at, item = self.entries[index]
            if abs(at - captured) <= self.tolerance:
                yield item


class _ProjectedObservations:
    """What one projection already stored, read once and updated as it writes."""

    def __init__(self, conn, episode_id, looks):
        self.episode_id = episode_id
        self._subjects = {}
        self._derived = {source: "observation-"+hashlib.sha256(_json([source,episode_id]).encode()).hexdigest()[:32]
                         for source in dict.fromkeys(look[4] for look in looks)}
        self._rows = {}
        if looks:
            for observation_id, owner, event_id, snapshot, subject, locked, label in packed_rows(
                conn, "id,episode_id,event_id,snapshot_path,object_id,association_locked,label_override",
                "(select o.id,o.episode_id,o.event_id,o.snapshot_path,o.object_id,s.association_locked,s.label_override "
                "from scene_observations o join scene_objects s on s.id=o.object_id "
                "where o.id in (select value from json_each(?)))",
                (_json([*self._derived, *self._derived.values()]),),
            ):
                self._rows[observation_id] = {
                    "id": observation_id, "episode_id": owner, "event_id": event_id,
                    "snapshot_path": snapshot, "object_id": subject,
                    "association_locked": locked, "label_override": label,
                }
                self._subjects[subject] = (locked, label)
        # track key -> [subject, whether that subject was seen in this episode]
        self.tracks = {}
        keys = list(dict.fromkeys(look[3] for look in looks if look[3]))
        if keys:
            for row in conn.execute(
                "select a.track_key,a.object_id,s.association_locked,s.label_override,exists(select 1 from scene_observations o "
                "where o.object_id=a.object_id and o.episode_id=a.episode_id) as sighted "
                "from scene_track_aliases a left join scene_objects s on s.id=a.object_id where a.episode_id=? and a.track_key in (select value from json_each(?))",
                (episode_id, _json(keys)),
            ):
                self.tracks[row["track_key"]] = [row["object_id"], bool(row["sighted"])]
                self._subjects[row["object_id"]] = (row["association_locked"], row["label_override"])
        # Unlocked, unlabeled subjects seen at the instants of looks not stored
        # yet. The widened range lets the episode/time index seek.
        self._instants = _Instants(0.01)
        new = sorted({look[2] for look in looks if self.identity(look[4]) not in self._rows})
        if new:
            for row in conn.execute(
                "select o.id,o.object_id,o.captured_epoch,o.payload_json,o.recording_path from scene_observations o "
                "join scene_objects s on s.id=o.object_id where s.association_locked=0 and s.label_override is null "
                "and o.rowid in (select n.rowid from json_each(?) t cross join scene_observations n "
                "where n.episode_id=? and n.captured_epoch between t.value-0.02 and t.value+0.02)",
                (_json(new), episode_id),
            ):
                self._instants.add(row["captured_epoch"], dict(row))

    def identifiers(self):
        return list(self._rows)

    def identity(self, source_id):
        owner = self._rows.get(source_id)
        return self._derived[source_id] if owner and owner["episode_id"] != self.episode_id else source_id

    def get(self, observation_id):
        return self._rows.get(observation_id)

    def track(self, key):
        return self.tracks[key][0] if key in self.tracks else None

    def sighted_track(self, key):
        subject, sighted = self.tracks.get(key, (None, False))
        return subject if sighted else None

    def simultaneous(self, captured):
        return self._instants.near(captured)

    def joined(self, retained, duplicate):
        """Repeat ``_scene_join_subjects``, which only joins unlocked, unlabeled subjects."""
        for row in chain(self._rows.values(), (item for _, item in self._instants.entries)):
            if row["object_id"] == duplicate:
                row["object_id"] = retained
        for track in self.tracks.values():
            if track[0] == duplicate:
                track[0] = retained
        sighted = any(track[1] for track in self.tracks.values() if track[0] == retained)
        for track in self.tracks.values():
            if track[0] == retained:
                track[1] = track[1] or sighted

    def add(self, observation_id, object_id, snapshot, track_key, *, captured, payload, recording):
        # A subject not read above is new, or was matched as unlocked and unlabeled.
        locked, label = self._subjects.get(object_id, (0, None))
        self._rows[observation_id] = {
            "id": observation_id, "episode_id": self.episode_id, "snapshot_path": snapshot, "object_id": object_id,
            "association_locked": locked, "label_override": label,
        }
        if not locked and label is None:
            self._instants.add(captured, {"id": observation_id, "object_id": object_id, "captured_epoch": captured,
                                   "payload_json": payload, "recording_path": recording})
        if track_key:
            self.tracks.setdefault(track_key, [object_id, True])
        for track in self.tracks.values():
            if track[0] == object_id:
                track[1] = True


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

_INCIDENT_OBSERVED_SQL = (
    "select 1 from scene_observations o join scene_episodes p on p.id=o.episode_id "
    "where p.incident_id=i.id and " + _DISPLAY_CONFIDENCE_SQL
)

# Whether incident ``i`` is an object incident: a qualifying object
# established it. Anything else established is motion, doorbell or speech.
# Incidents from before establishment fall back to whether they have a
# displayable detection.
_OBJECT_INCIDENT_SQL = (
    "(exists(" + _INCIDENT_SUPPORTED_SQL + " and " + _DECISION_KIND_SQL + "='object') or "
    "(not exists(" + _INCIDENT_SUPPORTED_SQL + " and " + _DECISION_KIND_SQL + " is not null) "
    "and exists(" + _INCIDENT_OBSERVED_SQL + ")))"
)

# Whether observation ``o`` counts on the Activity dashboard. A still person is marked as scene context too but opens incidents by default, so a
# person always counts.
_FOREGROUND_SQL = "(json_extract(o.payload_json,'$.label')='person' or " + _NOT_SCENERY_SQL + ")"

# A confirmed sighting supersedes its preliminary eligibility flag. A
# witnessed person can qualify even when stationary. Keep older evidence
# without individual ranks on the original subject test.
_COVER_SUBJECT_SQL = (
    f"(case when r.priority_rank is null then {_INCIDENT_SUBJECT_SQL} "
    f"when r.priority_rank={REJECTED} then 0 else {_FOREGROUND_SQL} end)"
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



# Sources whose image is the frame the detector analyzed. No build writes
# "tracking" any more; sightings the removed object tracker stored keep it, as
# they keep historical_track_confirmed, track_observations and a
# "track_summary" confidence, which still decide how sure an old incident is.
ANALYZED_FRAME_SOURCES = frozenset({"recorded_main", "live_discovery", "live_fast_path", "tracking"})

# Moving a duplicate subject onto the retained one. Without
# scene_track_alias_object this scanned the whole table under the main write
# lock.
JOIN_SUBJECT_ALIASES_SQL = "update scene_track_aliases set object_id=? where object_id=?"
MERGE_INCIDENT_ALIASES_SQL = "update scene_aliases set incident_id=? where incident_id=?"


# Match isVehicle in activityAnalytics.mjs, including JavaScript whitespace.
_VEHICLE_SEPARATORS = str.maketrans("", "", "_- \t\n\v\f\r\u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff"
                                    + "".join(map(chr, range(0x2000, 0x200B))))


def _activity_vehicle_key(label):
    return label.lower().translate(_VEHICLE_SEPARATORS) if label else None


def _activity_label_match(labels, floor=0.0, *, vehicle=False):
    # Match the effective labels in _activity_episode_details. A background
    # object counts only when no foreground was seen in the entire incident.
    visible = (
        "select 1 from scene_episodes p cross join scene_objects s on s.episode_id=p.id "
        "cross join scene_observations o on o.object_id=s.id where p.incident_id=i.id and "
        + _DISPLAY_CONFIDENCE_SQL
    )
    label = "coalesce(nullif(s.label_override,''),nullif(s.facet_label,''))"
    match = f"activity_vehicle_key({label})" if vehicle else label
    matched = visible + " and " + label + "!='face' and " + match + " in (select value from json_each(?))"
    args = [json.dumps(labels)]
    if floor > 0:
        matched += " and cast(json_extract(o.payload_json,'$.confidence') as real)>=?"
        args.append(floor)
    # Test for foreground once per incident. Nesting this check inside
    # the match would rescan the scene for every sighting of a parked car.
    return ("(exists(" + matched + " and " + _FOREGROUND_SQL + ") or "
            "(not exists(" + visible + " and " + _FOREGROUND_SQL + ") and exists(" + matched + ")))",
            args * 2)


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


def _evidence_epoch(row):
    """The trigger used for source offsets survives an earlier incident start."""
    original = row["evidence_at"] if "evidence_at" in row.keys() else None
    return _epoch(original or row["created_at"])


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


def _cover_rank(row):
    return row["priority_rank"] if row["cover_subject"] and row["priority_rank"] is not None else -1


def _event_cover_priorities(events, observations):
    # A refinement can keep a different frame from the one that raised
    # priority. Only credit the actual image showing that sighting.
    by_path = {}
    for row in observations:
        rank = _cover_rank(row)
        path = row["snapshot_path"]
        if path and rank > by_path.get(path, -1):
            by_path[path] = rank
    return {e["id"]: by_path[e["snapshot_path"]] for e in events if e["snapshot_path"] in by_path}


def _scene_observation_cover(representative, observations, *, cover_priorities, recorded_pixels=None, decoded=None):
    """Return the canonical retained-observation cover, if it outranks the event."""
    from ..incident_presenter import _event_cover_rank
    if representative is None:
        return None
    if decoded is None:
        decoded = [json.loads(row["payload_json"]) for row in observations]
    available = [(row, item) for row, item in zip(observations, decoded, strict=True)
                 if row["snapshot_path"] and _display_confidence(item)]
    if not available:
        return None
    # What a viewer sees on the event's own picture: detections that are on
    # that frame and shown. Off-cover and below-threshold ones draw nothing.
    shown = [
        item for item in _objects(representative["objects_json"])
        if representative["snapshot_path"] and item.get("label") and item.get("snapshot_visible") is not False and _display_confidence(item)
    ]
    current_pixels = max((_scene_pixels(item) for item in shown), default=0)
    if recorded_pixels is None:
        recorded_pixels = max(
            (
                _scene_pixels(item)
                for item in decoded
                if item.get("frame_source") == "recorded_main"
            ),
            default=0,
        )
    # An image of the incident's subject outranks a larger one of a bystander.
    cover, evidence = max(
        available,
        key=lambda pair: (_cover_rank(pair[0]), pair[0]["cover_subject"], _scene_pixels(pair[1]),
                          float(pair[1].get("confidence") or 0)),
    )
    # A recorded main-stream observation larger than any retained image means
    # the picture was promoted to that stream, unless the picture's own
    # detections give its size and it is smaller (a picture kept over an
    # empty refinement frame).
    promoted_cover = (
        bool(representative["snapshot_path"]) and not current_pixels
        and recorded_pixels > _scene_pixels(evidence)
    )
    # The event picture may have no corresponding retained row. Compare
    # subject presence in both directions before comparing resolution.
    if shown:
        shows_subject = any(incident_subject(item) for item in shown)
        retained_subject = bool(cover["cover_subject"])
        current_rank = _event_cover_rank(representative["id"], shown, cover_priorities)
        current = (current_rank, shows_subject)
        retained = (_cover_rank(cover), retained_subject)
        if current > retained:
            return None
        if current == retained and (promoted_cover or _scene_pixels(evidence) <= current_pixels):
            return None
    return {
        "row": cover,
        "objects": [
            {**deepcopy(item), "snapshot_visible": True}
            for row, item in available
            if row["snapshot_path"] == cover["snapshot_path"]
        ],
    }


def _overlap(a, b):
    try:
        ax, ay, ar, ab = normalized_box(a)
        bx, by, br, bb = normalized_box(b)
        area = max(0, min(ar, br) - max(ax, bx)) * max(0, min(ab, bb) - max(ay, by))
        return area / max(1e-10, (ar-ax)*(ab-ay)+(br-bx)*(bb-by)-area)
    except (KeyError, TypeError, ValueError):
        return 0.0


# A visible interval is a run of one object's observations on one camera
# episode. Sampling is sparse, so a longer silence starts a new interval rather
# than drawing presence nobody observed. Consecutive boxes that barely move are
# a stationary stretch of the same interval.
VISIBLE_INTERVAL_MAX_GAP_SECONDS = 60.0
STATIONARY_BOX_OVERLAP = 0.7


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


def _episode_coverage(episodes, historical=False):
    state = "incomplete" if any(p["coverage"]["state"] != "sampled" for p in episodes) else "sampled"
    return {"state": "historical" if historical else state,
            "analyzed_through": max((p["coverage"].get("analyzed_through") or "" for p in episodes), default="") or None,
            "gaps": [gap for p in episodes for gap in p["coverage"].get("gaps", [])]}


def _allows_person_transition(routes, previous, following, gap):
    """Apply the travel policy to one chronological pair of person windows."""
    if gap <= 0:
        return False
    matched = False
    for route in routes:
        if not route.get("enabled", True):
            continue
        direction = route["from_camera"], route["to_camera"]
        if direction != (previous, following) and not (
            route.get("bidirectional") and direction == (following, previous)
        ):
            continue
        matched = True
        if route.get("min_seconds", 0) <= gap <= route.get("max_seconds", DEFAULT_INCIDENT_GAP_SECONDS):
            return True
    return not matched and gap <= DEFAULT_INCIDENT_GAP_SECONDS


def _playback_episodes(episodes, payloads, events):
    """Play automatic same-camera handoffs once, preserving correction boundaries."""
    groups = {}
    for episode, item in zip(episodes, payloads):
        groups.setdefault(episode["camera_group"], []).append(item)
    if len(groups) == len(episodes):
        return None
    # Events are already in (created_at,id) order, including capture ties.
    rank = {event["id"]: index for index, event in enumerate(events)}
    playback = []
    for members in groups.values():
        if len(members) == 1:
            playback.extend(members)
            continue
        by_event = {event: item for item in members for event in item["event_ids"]}
        ordered = sorted(by_event, key=rank.__getitem__)
        anchor = by_event[ordered[0]]
        playback.append(dict(anchor, event_ids=ordered, start_at=members[0]["start_at"],
                             end_at=max(item["end_at"] for item in members),
                             last_activity_at=max(item["last_activity_at"] for item in members),
                             coverage=_episode_coverage(members)))
    return playback


class EventStoreSceneMixin:

    def _init_scene_db(self):
        self._scene_facet_cache = {}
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
                -- Independently reversible episodes attached by a same-camera
                -- handoff. Older stores have no such links to backfill.
                create table if not exists scene_activity_handoffs (
                    episode_id text primary key references scene_episodes(id) on delete cascade,
                    anchor_id text not null references scene_episodes(id) on delete cascade,
                    check(episode_id!=anchor_id)
                ) without rowid;
                create index if not exists scene_activity_handoff_anchor on scene_activity_handoffs(anchor_id);
                -- A mechanical rollover bounds analysis only. Never infer a
                -- continuation from old locked rows, which include user edits.
                create table if not exists scene_alert_rollovers (
                    previous_id text primary key references scene_episodes(id) on delete cascade,
                    next_id text not null unique references scene_episodes(id) on delete cascade,
                    check(previous_id!=next_id)
                ) without rowid;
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
                create trigger if not exists scene_alert_observation_moved
                after update of event_id,object_id,captured_epoch,object_index,id on scene_observations
                when old.event_id is not new.event_id or old.object_id is not new.object_id or old.id is not new.id
                    or old.captured_epoch is not new.captured_epoch or old.object_index is not new.object_index
                begin
                    delete from scene_alert_state where event_id in (old.event_id,new.event_id);
                end;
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
                -- comparison results, the prior generation's migration markers, and
                -- the storage of removed object tracking and re-identification.
                drop table if exists scene_discovery_baselines;
                drop table if exists scene_changes;
                drop table if exists tracking_comparisons;
                drop table if exists scene_migrations;
                drop table if exists scene_acquisition_migrations;
                drop table if exists scene_retrospective_decisions;
                drop table if exists appearance_backfill_jobs;
                drop table if exists appearance_embeddings;
                create table if not exists scene_identities (
                    event_id integer primary key references events(id) on delete cascade, payload_json text not null
                );
                -- Current, reversible route disputes. A direct conflict uses the
                -- destination as its witness. A bypass has a distinct middle event.
                create table if not exists scene_route_conflicts (
                    incident_id text not null references scene_incidents(id) on delete cascade,
                    before_id integer not null references events(id) on delete cascade,
                    after_id integer not null references events(id) on delete cascade,
                    witness_id integer not null references events(id) on delete cascade,
                    primary key(incident_id,before_id,after_id,witness_id)
                ) without rowid;
                create index if not exists scene_route_witness on scene_route_conflicts(witness_id);
                create index if not exists scene_route_before on scene_route_conflicts(before_id);
                create index if not exists scene_route_after on scene_route_conflicts(after_id);
                -- Cascading evidence deletion can invalidate a different
                -- incident's cached review without a call to _scene_changed.
                create trigger if not exists scene_route_evidence_expired after delete on scene_route_conflicts
                when not exists(select 1 from events where id=old.witness_id)
                  or not exists(select 1 from events where id=old.before_id)
                  or not exists(select 1 from events where id=old.after_id)
                begin
                    update scene_incidents set revision=revision+1 where id=old.incident_id;
                    insert into scene_corrections(incident_id,revision,payload_json,created_at)
                    select id,revision,json_object('operation','route_evidence_expired','witness_id',old.witness_id),
                           unixepoch('now') from scene_incidents where id=old.incident_id;
                end;
                create table if not exists scene_expired_snapshots (snapshot_path text primary key);
                create table if not exists scene_snapshot_assets (
                    snapshot_path text primary key,camera_id text not null,created_at text not null,
                    snapshot_size_bytes integer not null default 0
                );
                create index if not exists scene_snapshot_assets_created_at
                    on scene_snapshot_assets(created_at);
            """)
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
            # Settling looks for the few open incidents on every publisher wake.
            create_index_logged(
                conn, "scene_incident_active",
                "create index if not exists scene_incident_active on scene_incidents(id) where state='active'",
            )
            # Merges redirect every alias of the source incident. The primary
            # key only supports resolving an alias in the opposite direction.
            create_index_logged(
                conn, "scene_aliases_incident",
                "create index if not exists scene_aliases_incident on scene_aliases(incident_id)",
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
    def _record_scene_zones(conn, episode_id, sightings):
        """Copy zone names so later card reads do not parse the observation document."""
        displayable: dict[tuple[str, str], int] = {}
        for observation_id, item in sightings:
            zones = item.get("zones")
            for zone in zones if isinstance(zones, list) else ():
                if isinstance(zone, str) and zone:
                    key = (observation_id, zone)
                    displayable[key] = max(displayable.get(key, 0), 1 if _display_confidence(item) else 0)
        # Replayed evidence is unchanged, so it writes nothing.
        insert_rows(
            conn,
            "insert into scene_observation_zones(observation_id,episode_id,zone,displayable) "
            "on conflict(observation_id,zone) do update set displayable=excluded.displayable "
            "where excluded.displayable>scene_observation_zones.displayable",
            [(observation_id, episode_id, zone, shown) for (observation_id, zone), shown in displayable.items()],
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

    @staticmethod
    def _scene_join_subjects(conn, retained, duplicate, *, partial_pairs=()):
        if retained==duplicate:
            return True
        subjects=conn.execute("select id,association_locked,label_override from scene_objects where id in (?,?)",(retained,duplicate)).fetchall()
        if len(subjects)!=2 or any(s["association_locked"] or s["label_override"] for s in subjects):
            return False
        simultaneous=conn.execute(
            "select a.id as left_id,b.id as right_id,a.payload_json as left_payload,b.payload_json as right_payload "
            "from scene_observations a cross join scene_observations b on b.object_id=? "
            "and b.captured_epoch between a.captured_epoch-0.01 and a.captured_epoch+0.01 "
            "and b.camera_id=a.camera_id and abs(b.captured_epoch-a.captured_epoch)<=0.01 "
            "where a.object_id=?",(duplicate,retained))
        if any((pair["left_id"], pair["right_id"]) not in partial_pairs and
               _overlap(json.loads(pair["left_payload"]),json.loads(pair["right_payload"])) < RIVAL_OVERLAP
               for pair in simultaneous):
            # A match that switches between simultaneous people must not turn
            # one shared frame into an association of their entire histories.
            return False
        EventStoreSceneMixin._scene_combine_objects(conn, (retained, duplicate))
        return True

    @staticmethod
    def _scene_combine_objects(conn, object_ids):
        """Automatic checks and explicit corrections share the same state transfer."""
        with reconcile_object_ignores(conn, object_ids):
            for source in object_ids[1:]:
                conn.execute("update scene_observations set object_id=? where object_id=?", (object_ids[0], source))
                conn.execute(JOIN_SUBJECT_ALIASES_SQL, (object_ids[0], source))

    @staticmethod
    def _scene_rebuild_corrected_aliases(conn, object_ids):
        # A separated track can now describe more than one subject. Drop that
        # ambiguous alias rather than allowing replay to undo the correction.
        for object_id in set(object_ids):
            conn.execute("delete from scene_track_aliases where object_id=?",(object_id,))
        for object_id in set(object_ids):
            keys=conn.execute("select distinct episode_id,track_key from scene_observations where object_id=? and track_key!=''",(object_id,)).fetchall()
            for key in keys:
                subjects=conn.execute("select distinct object_id from scene_observations where episode_id=? and track_key=?",
                                      (key["episode_id"],key["track_key"])).fetchall()
                if len(subjects)==1:
                    conn.execute("insert or replace into scene_track_aliases values(?,?,?)",(key["episode_id"],key["track_key"],subjects[0][0]))
                else:
                    conn.execute("delete from scene_track_aliases where episode_id=? and track_key=?",(key["episode_id"],key["track_key"]))

    def _scene_same_source_frame(self, conn, row, item, original):
        recording=self._recordings.portable(item.get("recording_path"))
        # A lost attachment does not change which frame was analyzed.
        source = row["recording_path"]
        if recording and not source:
            # A retry earlier in this projection may have attached the recording
            # and cleared the issue since we cached this observation.
            source = conn.execute(
                "select coalesce(nullif(o.recording_path,''),a.attempted_path,'') "
                "from scene_observations o left join recording_attachment_issues a on a.scene_id=o.id "
                "where o.id=?", (row["id"],),
            ).fetchone()[0]
        return bool(recording and recording==source
                    and original.get("frame_timestamp_exact") and item.get("frame_timestamp_exact"))

    def _scene_merge_shared_objects(self, conn, incident_id, *, sources=None):
        # Keep both episode associations to an acquired frame, but use one
        # subject in the incident unless a correction or simultaneous rival
        # forbids this. Routine projection only looks up newly copied sources.
        if sources is None:
            rows = conn.execute("""
                select o.id,coalesce(json_extract(o.payload_json,'$.source_observation_id'),o.id)
                from scene_observations o join scene_episodes p on p.id=o.episode_id
                where p.incident_id=? order by o.captured_epoch,o.id
            """, (incident_id,))
        else:
            rows = conn.execute("""
                select o.id,o.source_observation_id from json_each(?) keys
                cross join scene_observations o on o.source_observation_id=keys.value
                join scene_episodes p on p.id=o.episode_id where p.incident_id=? order by o.rowid
            """, (_json(sources), incident_id))
        seen = {}
        for observation, source in rows.fetchall():
            first = seen.setdefault(source, observation)
            if first != observation:
                # Previous joins may already have moved either subject.
                objects = conn.execute("select a.object_id,b.object_id from scene_observations a,scene_observations b "
                                       "where a.id=? and b.id=?", (first, observation)).fetchone()
                self._scene_join_subjects(conn, *objects)

    @staticmethod
    def _scene_live_links(conn, episode_id, looks, known):
        """``live_links`` for this batch and what is stored near it.

        Decided before anything is stored, so the first look of a track already
        finds its live look. A track or live look without an object goes by its
        track key or observation id. A live frame may be checked twice: the
        second look at a thing goes by the object of the first.
        """
        batch, movable, reconsider = [], set(), set()
        batch_live = _Instants(SAME_FRAME_SECONDS)
        for _, item, captured, track_key, source_id in looks:
            observation_id = known.identity(source_id)
            if known.get(observation_id):
                continue
            subject = (known.sighted_track(track_key) or track_key) if track_key else observation_id
            look = Look(subject, captured, item, track_key, observation_id)
            if item.get("frame_source") == RECORDED_SOURCE:
                reconsider.add(captured)
                # Extending an existing track may complete the supporting
                # evidence on either side of a partial detection.
                if track_key and subject != track_key:
                    reconsider.update((captured - SAMPLE_SECONDS, captured + SAMPLE_SECONDS))
            elif item.get("frame_source") in LIVE_SOURCES and not track_key:
                stored = (Look(o["object_id"], o["captured_epoch"], json.loads(o["payload_json"]))
                          for o in known.simultaneous(captured))
                nearby = chain(stored, batch_live.near(captured))
                first = next((other for other in nearby if same_live_look(look, other, _overlap)), None)
                if first:
                    look = Look(first.object_id, captured, item, observation_id=observation_id)
                    # A second check may be the first trusted look at a stored
                    # object. Reapply the same eligibility and history checks
                    # as when a recorded frame arrives.
                    if first.object_id not in movable and item.get("frame_geometry_trusted") is True:
                        reconsider.add(captured)
                else:
                    movable.add(subject)
            if item.get("frame_source") in LIVE_SOURCES:
                batch_live.add(captured, look)
            batch.append(look)
        times = set()
        near = ("select n.rowid from json_each(?) t cross join scene_observations n "
                "where n.episode_id=? and n.captured_epoch between t.value-? and t.value+?")
        if reconsider:
            live = "json_extract({0}.payload_json,'$.frame_source') in (" + _sql_strings(LIVE_SOURCES) + ")"
            # Each object once, however many looks it has. Live looks have no
            # track, which the row holds before its payload.
            for row in conn.execute(
                "with near_live as materialized (select distinct l.object_id from scene_observations l "
                "join scene_objects s on s.id=l.object_id where l.rowid in (" + near + " and n.track_key='') "
                "and s.association_locked=0 and s.label_override is null and " + live.format("l") + "), "
                "live_only as materialized (select v.object_id from near_live v where not exists("
                "select 1 from scene_observations x where x.object_id=v.object_id "
                "and (x.track_key!='' or not " + live.format("x") + "))) "
                "select o.object_id,o.captured_epoch from live_only v "
                "cross join scene_observations o on o.object_id=v.object_id",
                (_json(sorted(reconsider)), episode_id, LINK_SECONDS, LINK_SECONDS),
            ):
                movable.add(row["object_id"])
                times.add(row["captured_epoch"])
        if not movable:
            return {}, set(), set()
        times.update(look.captured for look in batch if look.object_id in movable)

        def stored_look(row):
            return Look(row["object_id"], row["captured_epoch"], json.loads(row["payload_json"]), row["track_key"], row["id"])

        select = "select o.id,o.object_id,o.captured_epoch,o.payload_json,o.track_key from scene_observations o "
        batch.extend(stored_look(row) for row in conn.execute(
            select + "where o.rowid in (" + near + ")", (_json(sorted(times)), episode_id, LINK_SECONDS, LINK_SECONDS)))

        neighbors = {}

        def stored_neighbors(match):
            if match.observation_id not in neighbors:
                # Seek just before and after this look on the object/time index.
                scope = select + "where o.object_id=? and o.episode_id=? and o.track_key=? "
                args = (match.object_id, episode_id, match.track_key)
                at = match.captured
                neighbors[match.observation_id] = [stored_look(row) for row in conn.execute(
                    "select * from (" + scope + "and o.captured_epoch between ? and ? order by o.captured_epoch desc limit 1) "
                    "union all select * from (" + scope + "and o.captured_epoch between ? and ? order by o.captured_epoch limit 1)",
                    (*args, at - SAMPLE_SECONDS, at - SAME_FRAME_SECONDS, *args, at + SAME_FRAME_SECONDS, at + SAMPLE_SECONDS))]
            return neighbors[match.observation_id]

        context = LinkContext(stored_neighbors)
        links, apart = live_links(batch, movable, _overlap, context=context)
        if not links:
            return {}, apart | context.withheld, set()
        corrected = {row["id"] for row in conn.execute(
            "select id from scene_objects where id in (select value from json_each(?)) "
            "and (association_locked!=0 or label_override is not null)", (_json(sorted(set(links.values()))),))}
        return {live: target for live, target in links.items() if target not in corrected}, apart | context.withheld, context.partial_pairs

    @staticmethod
    def _scene_decision_row(observation_id, item, *, legacy=False):
        """The policy interpretation to append for one observation, if the item carries any."""
        explicit = "alert_eligible" in item
        if not explicit and not (legacy and "incident_eligible" in item):
            return None
        decision = {"label": item["label"],
                    "eligible": bool(item["alert_eligible"] if explicit else item["incident_eligible"]),
                    "reasons": item.get("alert_reasons", item.get("incident_ineligible_reasons", [])),
                    "zones": item.get("zones", [])}
        source = "explicit" if explicit else "legacy"
        decision_id = hashlib.sha256(_json([observation_id, source, decision]).encode()).hexdigest()
        return decision_id, observation_id, source, _json(decision)

    @staticmethod
    def _scene_record_decisions(conn, rows):
        """Append interpretations without rewriting acquired evidence; return whether any is new.

        Order matters: the alert summary breaks ties toward the newest row.
        """
        return insert_rows(conn, "insert or ignore into scene_observation_decisions",
                           [row for row in rows if row is not None]) > 0

    @staticmethod
    def _scene_candidates(row, objects=None):
        row = dict(row)
        at = _evidence_epoch(row)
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
        """Store the event's alert decisions; return whether they changed.

        Explicit decisions supersede legacy ones for the same subject. One
        alert remains per subject and policy outcome, positioned at its first
        observation and carrying its latest. Decision payloads are canonical
        JSON with exactly label/eligible/reasons/zones, so the payload without
        its label identifies the policy outcome.
        """
        if conn.execute("insert or ignore into scene_alert_state values(?)", (event_id,)).rowcount:
            self._scene_rebuild_alert_entries(conn, event_id)
        rows = packed_rows(conn, "last_observation,object_id,payload_json",
                           "(select e.last_observation,e.object_id,e.payload_json from scene_alert_entries e "
                           "join scene_observation_decisions d on d.id=e.first_decision where e.event_id=? "
                           "order by e.first_epoch,e.first_index,e.first_observation,d.rowid)", (event_id,))
        alerts = [{**json.loads(payload), "object_id":subject, "observation_id":observation}
                  for observation, subject, payload in rows]
        alert_payload = _json({"event_id":event_id,"objects":alerts,"eligible":any(o["eligible"] for o in alerts)})
        return bool(conn.execute(
            "insert into scene_alert_decisions values(?,?) on conflict(event_id) do update "
            "set payload_json=excluded.payload_json where scene_alert_decisions.payload_json is not excluded.payload_json",
            (event_id, alert_payload),
        ).rowcount)

    @staticmethod
    def _scene_rebuild_alert_entries(conn, event_id):
        conn.execute("delete from scene_alert_entries where event_id=?", (event_id,))
        conn.execute("""
            insert into scene_alert_entries
            with policy as (
                select o.event_id,o.object_id,o.captured_epoch epoch,coalesce(o.object_index,2147483647) position,
                       o.id observation_id,d.id decision_id,d.rowid decision_rowid,d.source,d.payload_json,
                       json_remove(d.payload_json,'$.label') outcome
                from scene_observation_decisions d join scene_observations o on o.id=d.observation_id
                where o.event_id=?),
            kept as (
                select *,
                       row_number() over (partition by object_id,outcome
                           order by epoch,position,observation_id,decision_rowid) earliest,
                       row_number() over (partition by object_id,outcome
                           order by epoch desc,position desc,observation_id desc,decision_rowid desc) latest
                from policy
                where source='explicit' or object_id not in (select object_id from policy where source='explicit'))
            select f.event_id,f.object_id,f.outcome,f.source='explicit',
                   f.epoch,f.position,f.observation_id,f.decision_id,
                   l.epoch,l.position,l.observation_id,l.decision_id,l.payload_json
            from kept f join kept l on l.object_id=f.object_id and l.outcome=f.outcome and l.latest=1
            where f.earliest=1""", (event_id,))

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
    def _scene_project(self, conn, row, *, historical=False, notify=True, activity=True, force_revision=False, activity_epoch=None, target_episode_id=None, context_only=False, defer_alerts=False, objects=None, evidence_notify=True, decision=None):
        row = dict(row)
        at = _epoch(row["created_at"])
        event_id, camera_id = int(row["id"]), str(row["camera_id"])
        semantic_media_before = int(conn.execute(
            "select count(*) from scene_observations where event_id=? and snapshot_path!=''",
            (event_id,),
        ).fetchone()[0])
        episode = conn.execute("select p.* from scene_episodes p join scene_event_membership m "
                               "on m.episode_id=p.id where m.event_id=?", (event_id,)).fetchone()
        new_event = episode is None
        if episode is None and target_episode_id is not None:
            episode = conn.execute("select * from scene_episodes where id=?", (target_episode_id,)).fetchone()
        if new_event:
            continued_incident = None
            rollover = None
            handoff = None
            if episode is None:
                candidates = conn.execute(OPEN_EPISODE_SQL, {
                    "camera": camera_id, "latest": at+45, "active_after": at-45,
                    # Rounded outward. The activity bound above stays exact.
                    "earliest": at-45-CONTEXT_SPAN_SECONDS-1,
                })
                if decision is None:
                    episode = next(iter(candidates), None)
                else:
                    match = match_activity(conn, candidates, decision)
                    if match is not None:
                        if match.handoff:
                            # A handoff can be contradicted by earlier or more
                            # precise activity. Keep its evidence addressable.
                            handoff = conn.execute(f"select {CAMERA_GROUP} from {CAMERA_EPISODES} where p.id=?",
                                                   (match.episode["id"],)).fetchone()[0]
                            continued_incident = match.episode["incident_id"]
                        else:
                            episode = match.episode
                if episode is not None and at - float(episode["start_epoch"]) >= MAX_SCENE_EPISODE_SECONDS:
                    conn.execute("update scene_episodes set boundary_locked=1 where id=?", (episode["id"],))
                    rollover = episode["id"]
                    continued_incident, episode = episode["incident_id"], None
            if episode is None:
                incident_id, episode_id = continued_incident or "incident-"+uuid.uuid4().hex, "episode-"+uuid.uuid4().hex
                if continued_incident is None:
                    conn.execute("insert into scene_incidents(id,start_epoch,end_epoch,historical,state) values(?,?,?,?,?)",
                                 (incident_id, at, at, int(historical), "complete" if historical else "active"))
                coverage = {"state": "historical" if historical else "incomplete", "analyzed_through": None,
                            "gaps": [], "reason": "legacy evidence only" if historical else "no detector evidence recorded"}
                conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,coverage_json) "
                             "values(?,?,?,?,?,?,?)", (episode_id,incident_id,camera_id,at,at,activity_epoch if activity_epoch is not None else at,_json(coverage)))
                self._note_scene_camera(conn, camera_id)
                if handoff:
                    attach_handoff(conn, episode_id, handoff)
                if rollover:
                    conn.execute("insert into scene_alert_rollovers(previous_id,next_id) values (?,?)",
                                 (rollover, episode_id))
                episode = conn.execute("select * from scene_episodes where id=?", (episode_id,)).fetchone()
            conn.execute("insert into scene_event_membership values(?,?)", (event_id,episode["id"]))
            conn.execute("insert or ignore into scene_aliases values(?,?)", (f"incident-{camera_id}-{event_id}", episode["incident_id"]))
        episode_id, incident_id = episode["id"], episode["incident_id"]
        objects, candidates, presentation = self._scene_candidates(row, objects)
        conn.count_phase_items("projection_candidates_count", len(candidates))
        changed = new_event or force_revision
        cover_observations = {}
        earliest = latest = at
        evidence_at = _evidence_epoch(row)
        active_at = float(activity_epoch) if activity_epoch is not None else float(episode["last_activity_epoch"])
        looks = []
        for index, item in candidates:
            try:
                confidence = float(item.get("confidence") or 0)
            except (ValueError, TypeError):
                continue
            if not math.isfinite(confidence) or confidence <= 0:
                continue
            absolute = item.get("captured_at_epoch", item.get("frame_captured_at_epoch",item.get("captured_at", item.get("snapshot_captured_at"))))
            captured = _epoch(absolute, evidence_at)
            if absolute is None:
                captured = evidence_at + float(item.get("offset_seconds",item.get("temporal_sample_offset_seconds",0)) or 0)
            track = item.get("scene_track_key")
            looks.append((index, item, captured, f"{event_id}:{track}" if track is not None else "",
                          observation_identity(camera_id, captured, item)))
        # Refinement replays every earlier look, so most of these are stored.
        # Read their state once and keep it current as the loop writes.
        known = _ProjectedObservations(conn, episode_id, looks)
        retryable = (self._recordings.retryable(conn, "scene_id", known.identifiers())
                     if getattr(conn, "recording_verdicts", None) else set())
        zone_sightings, facet_zones, decisions = [], {}, []
        media, reasons, registered, decoded = {}, {}, set(), {}

        def evidence(observed):
            if observed["id"] not in decoded:
                decoded[observed["id"]] = json.loads(observed["payload_json"])
            return decoded[observed["id"]]

        def available(path):
            if path not in media:
                media[path] = self._scene_snapshot_available(conn, path)
            return media[path]

        def register(path, captured, item):
            size = item.get("snapshot_size_bytes")
            if (path, captured, size) not in registered:
                registered.add((path, captured, size))
                self._register_scene_snapshot(conn, path, camera_id, captured, row, item)

        pending, issues, copied = [], [], []
        extending, checked_ignores = set(), set()

        def store_pending():
            """Write buffered observations before SQL that reads or changes them."""
            if extending:
                # A direct attachment need not pass through a join. Anchor
                # older ignores to the observations present before this batch.
                remember_ignored_observations(conn, extending)
                extending.clear()
            insert_rows(conn, "insert into scene_observations(id,event_id,episode_id,object_id,camera_id,"
                        "captured_epoch,track_key,object_index,payload_json,snapshot_path,recording_path,"
                        "source_observation_id)", pending)
            for refused in issues:
                self._recordings.record_issue(conn, "scene_id", *refused)
            pending.clear()
            issues.clear()

        def join(retained, duplicate, *, partial_pairs=()):
            store_pending()
            if not self._scene_join_subjects(conn, retained, duplicate, partial_pairs=partial_pairs):
                return False
            known.joined(retained, duplicate)
            if retained != duplicate:
                merged[duplicate] = retained
            return True

        # Tracks and live looks of this batch get their objects one by one.
        links, apart, partial_pairs = self._scene_live_links(conn, episode_id, looks, known)
        unsettled, merged = {}, {}
        incoming = _Instants(.01)
        for _, item, captured, track_key, source_id in looks:
            observation_id = known.identity(source_id)
            if known.get(observation_id):
                continue
            incoming.add(captured, Look(track_key or observation_id, captured, item))
            if not (track_key and known.sighted_track(track_key)):
                unsettled[track_key or observation_id] = None

        def settled(subject):
            """Its object by now, or ``None``."""
            subject = unsettled.get(subject, subject)
            while subject in merged:
                subject = merged[subject]
            return subject

        # Live-only objects whose recorded object is known but not stored yet.
        waiting, promised = {}, {}
        for live, target in links.items():
            if not (settled(live) and settled(target)):
                waiting.setdefault(target, []).append(live)
                promised[settled(live)] = target
            elif join(target, live, partial_pairs=partial_pairs):
                changed = True

        def not_one(subject, recorded, object_id):
            """Whether the moment two were both seen says that they are not one.

            It says more than a track's first or last look. An object that is
            waiting for its track is not for another track either.
            """
            if object_id in promised and (recorded or (subject, promised[object_id]) in apart):
                return True
            return any(settled(target) == object_id if live == subject else target == subject and settled(live) == object_id
                       for live, target in apart)

        def recorded_place_fits(item, o):
            """Whether a live look is not all that ties a track to a recorded object."""
            if item.get("frame_source") != RECORDED_SOURCE or evidence(o).get("frame_source") not in LIVE_SOURCES:
                return True
            last = conn.execute("select id,payload_json from scene_observations where object_id=? and track_key!='' "
                                "order by captured_epoch desc limit 1", (o["object_id"],)).fetchone()
            return last is None or _overlap(item, evidence(last)) >= LINK_OVERLAP

        def nearby_match(look, nearby):
            """Check both frames before the first incoming object can claim a match."""
            source = look.payload.get("frame_source")
            compare_frame = source == RECORDED_SOURCE or source in LIVE_SOURCES
            places = {}
            for row in nearby:
                if abs(row["captured_epoch"] - look.captured) <= .01 or evidence(row).get("label") != look.payload["label"]:
                    continue
                score = _overlap(look.payload, evidence(row))
                if score < (RIVAL_OVERLAP if compare_frame else LINK_OVERLAP):
                    continue
                obj = row["object_id"]
                if not_one(look.object_id, source == RECORDED_SOURCE, obj):
                    continue
                if score >= LINK_OVERLAP and not recorded_place_fits(look.payload, row):
                    continue
                if obj not in places or score > places[obj][0]:
                    places[obj] = score, row
            if not places:
                return None
            best = max(places, key=lambda obj: places[obj][0])
            score, observed = places[best]
            if score < LINK_OVERLAP or any(contested(score, other) for obj, (other, _) in places.items() if obj != best):
                return None
            if not compare_frame:
                return best
            # A different subject already in this frame cannot be the same
            # one through a later look. Exact duplicates were handled above.
            present = (Look(row["object_id"], row["captured_epoch"], evidence(row))
                       for row in known.simultaneous(look.captured))
            for rival in chain(present, incoming.near(look.captured)):
                if rival.object_id == best:
                    return None
                if rival.object_id == look.object_id or rival.payload.get("label") != look.payload["label"]:
                    continue
                if source in LIVE_SOURCES:
                    if rival.payload.get("frame_source") not in LIVE_SOURCES or same_live_look(look, rival, _overlap):
                        continue
                elif rival.payload.get("frame_source") != source:
                    continue
                if contested(score, _overlap(rival.payload, evidence(observed))):
                    return None
            return best

        for index, item, captured, track_key, source_observation_id in looks:
            earliest = min(earliest, captured)
            latest = max(latest, captured)
            # The same acquired frame may be in overlapping episode windows.
            # Each episode needs its own association to it.
            observation_id = known.identity(source_observation_id)
            item["source_observation_id"] = source_observation_id
            if index is not None:
                cover_observations[index] = observation_id
            existing=known.get(observation_id)
            if existing:
                if observation_id in retryable and self._recordings.retry(conn, "scene_id", observation_id):
                    changed = True
                zone_sightings.append((observation_id, item))
                decisions.append(self._scene_decision_row(observation_id, item, legacy=index is not None))
                if track_key:
                    prior_track=known.track(track_key)
                    if prior_track and prior_track!=existing["object_id"]:
                        changed=join(existing["object_id"],prior_track) or changed
                    if not prior_track and not (existing["association_locked"] or existing["label_override"]):
                        conn.execute("insert or ignore into scene_track_aliases values(?,?,?)",(episode_id,track_key,existing["object_id"]))
                        known.tracks[track_key]=[existing["object_id"],True]
                supporting=portable_media_path(self.storage_dir,str(item.get("snapshot_path") or (row.get("snapshot_path") if index is not None and item.get("snapshot_visible") is not False else "") or ""))
                if supporting and not existing["snapshot_path"] and available(supporting):
                    store_pending()
                    conn.execute("update scene_observations set snapshot_path=? where id=?",(supporting,observation_id))
                    existing["snapshot_path"]=supporting
                    register(supporting, captured, item)
                    changed=True
                continue
            previous = known.sighted_track(track_key) if track_key else None
            shared=[o for o in known.simultaneous(captured)
                    if evidence(o).get("label")==item["label"] and _overlap(item,evidence(o))>=SAME_LOOK_OVERLAP]
            if shared:
                store_pending()
                look=Look(track_key or observation_id,captured,item)
                shared=[o for o in shared if self._scene_same_source_frame(conn,o,item,evidence(o))
                        or same_live_look(look,Look(o["object_id"],o["captured_epoch"],evidence(o)),_overlap)]
            shared_ids={o["object_id"] for o in shared}
            shared_ids.discard(previous)
            if len(shared_ids)==1:
                retained=next(iter(shared_ids))
                if previous is None:
                    previous=retained
                elif join(retained,previous):
                    previous=retained
            subject = track_key or observation_id
            if previous is None and subject in links:
                previous = settled(links[subject])
            elif previous is None:
                store_pending()
                window = 2 if activity else 45
                nearby = conn.execute("select o.* from scene_observations o join scene_objects s on s.id=o.object_id "
                                      "where o.episode_id=? and o.captured_epoch between ? and ? "
                                      "and abs(o.captured_epoch-?)<=? and s.association_locked=0 and s.label_override is null "
                                      "and o.captured_epoch=(select max(n.captured_epoch) from scene_observations n where n.object_id=o.object_id) "
                                      "order by o.captured_epoch desc limit 100",
                                      (episode_id,captured-window-0.01,captured+window+0.01,captured,window)).fetchall()
                previous = nearby_match(Look(subject, captured, item), nearby)
            for live in waiting.pop(subject, ()):
                live_object = settled(live)
                promised.pop(live_object, None)
                if live_object and previous is None:
                    previous = live_object
                elif live_object:
                    join(previous, live_object, partial_pairs=partial_pairs)
            object_id = previous or "object-"+uuid.uuid4().hex
            if subject in unsettled:
                unsettled[subject] = object_id
                if previous is None and subject in links:
                    promised[object_id] = links[subject]
            if previous is None:
                label = str(item.get("label") or "")
                conn.execute("insert into scene_objects(id,episode_id,facet_label) values(?,?,?)",
                             (object_id,episode_id,label))
                self._note_scene_label(conn, label)
            elif object_id not in checked_ignores:
                extending.add(object_id)
            checked_ignores.add(object_id)
            if track_key and not known.track(track_key):
                conn.execute("insert or ignore into scene_track_aliases values(?,?,?)",(episode_id,track_key,object_id))
            explicit_snapshot = str(item.get("snapshot_path") or "")
            snapshot = explicit_snapshot or (str(row.get("snapshot_path") or "") if index is not None and item.get("snapshot_visible") is not False else "")
            snapshot = portable_media_path(self.storage_dir,snapshot)
            if snapshot and not available(snapshot):
                snapshot = ""
            if snapshot:
                register(snapshot, captured, item)
            recording = self._recordings.portable(item.get("recording_path") or row.get("recording_path"))
            # Only a matched presentation box knows the final live role.
            # Shadow mode records no suppression decision. Keep this hint
            # on the scene copy, leaving acquisition and alert policy alone.
            if (index is not None and item.get("activity_role") != "scene_context"
                    and objects[index].get("activity_role") == "scene_context"):
                item["cover_scene_context"] = True
            item.pop("snapshot_path",None)
            item.pop("recording_path",None)
            if recording not in reasons:
                reasons[recording] = self._recordings.reason(conn, recording, event_id=event_id)
            reason = reasons[recording]
            if reason == "unverified":
                # The original acquired observation may own the link instead.
                reason = self._recordings.reason(conn, recording, source_id=source_observation_id)
            payload = _json(item)
            attached = "" if reason else recording
            pending.append((observation_id,event_id,episode_id,object_id,camera_id,captured,track_key,index,payload,snapshot,attached,source_observation_id))
            if observation_id != source_observation_id:
                copied.append(source_observation_id)
            known.add(observation_id, object_id, snapshot, track_key, captured=captured, payload=payload, recording=attached)
            if reason:
                issues.append((observation_id, recording, reason))
            zone_sightings.append((observation_id, item))
            zones = item.get("zones")
            facet_zones.update((zone, None) for zone in (zones if isinstance(zones, list) else ())
                               if isinstance(zone, str) and zone)
            decisions.append(self._scene_decision_row(observation_id, item, legacy=index is not None))
            changed = True
        store_pending()
        if copied:
            self._scene_merge_shared_objects(conn, incident_id, sources=copied)
        self._record_scene_zones(conn, episode_id, zone_sightings)
        insert_rows(conn, "insert or ignore into scene_facet_zones(value)", [(zone,) for zone in facet_zones])
        for index, cover in presentation:
            supporting_id = cover_observations.get(index)
            if (supporting_id is None and cover.get("frame_source") == "live_fast_path"
                    and "alert_eligible" in cover and cover.get("frame_captured_at_epoch") is not None):
                # Live decisions keep the capture clock even when the trigger
                # and frame are seconds apart. Match the exact raw observation
                # without changing which image, if any, represents the event.
                source_id = observation_identity(camera_id, _epoch(cover["frame_captured_at_epoch"]), cover)
                projected = known.get(known.identity(source_id))
                if projected is not None:
                    supporting_id = projected["id"]
            if supporting_id is None:
                absolute = cover.get("captured_at_epoch", cover.get("snapshot_captured_at"))
                captured = (_epoch(absolute, evidence_at) if absolute is not None else
                            evidence_at + float(cover.get("temporal_sample_offset_seconds", 0) or 0))
                matches = conn.execute("select id,payload_json from scene_observations where event_id=? "
                                       "and captured_epoch between ? and ? and abs(captured_epoch-?)<=0.05",
                                       (event_id,captured-0.06,captured+0.06,captured)).fetchall()
                matches = [o for o in matches if _overlap(cover,json.loads(o["payload_json"]))>=0.95]
                if len(matches)==1:
                    supporting_id=matches[0]["id"]
            if supporting_id is not None:
                decisions.append(self._scene_decision_row(supporting_id, cover, legacy=True))
        backfill = []
        # Historical observations may predate the decision table. Only explicit
        # policy annotations qualify; raw confidence/zone metadata is not policy.
        # Later observations record their own decision when inserted above.
        if conn.execute("insert or ignore into scene_event_decision_backfill values(?)", (event_id,)).rowcount:
            for observed in conn.execute("select id,payload_json from scene_observations where event_id=?", (event_id,)):
                backfill.append(self._scene_decision_row(observed["id"], json.loads(observed["payload_json"])))
        if self._scene_record_decisions(conn, decisions):
            changed = True
            # A frame reused by another trigger stays with its original event.
            # Refresh that event's alert summary in the same transaction.
            owners = {
                prior["event_id"] for decision in decisions
                if decision and (prior := known.get(decision[1])) and "event_id" in prior
            }
            for owner in owners - {event_id}:
                self._scene_refresh_alerts(conn, owner)
        self._scene_record_decisions(conn, backfill)
        # A deferring caller already forced this revision and refreshes alerts
        # once after its context projection, which recomputes them anyway.
        if not (defer_alerts and changed):
            changed = self._scene_refresh_alerts(conn, event_id) or changed
        coverage = json.loads(episode["coverage_json"])
        if candidates and not historical and not context_only:
            # Gaps stored by an earlier version keep an old episode incomplete.
            coverage.update(state="incomplete" if coverage["gaps"] else "sampled", analyzed_through=_iso(latest),
                            reason="sampled detector frames; continuous coverage not established")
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
        semantic_media_after = int(conn.execute(
            "select count(*) from scene_observations where event_id=? and snapshot_path!=''",
            (event_id,),
        ).fetchone()[0])
        if not historical and semantic_media_after > semantic_media_before:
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


    def _invalidate_scene_facets(self, incident):
        # Match _scene_query_where's overlap predicate, including one-sided
        # windows and the narrowed zone variants. Replace even an empty cache
        # so that readers already in flight cannot publish stale results.
        self._scene_facet_cache = {
            key: value for key, value in self._scene_facet_cache.copy().items()
            if (key[0] is not None and incident["end_epoch"] < key[0])
            or (key[1] is not None and incident["start_epoch"] >= key[1])
        }

    def _scene_changed(self,conn,incident_id,*,notify=True,facets_changed=True):
        incident_id=self._scene_resolve(conn,incident_id)
        conn.execute("update scene_incidents set revision=revision+1 where id=?",(incident_id,))
        incident = conn.execute("select * from scene_incidents where id=?",(incident_id,)).fetchone()
        if facets_changed:
            self._invalidate_scene_facets(incident)
        if notify and incident["state"] != "unconfirmed":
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
            subject["observations"] = [max(evidence, key=lambda o: (
                o.get("snapshot_available", False),
                bool(o.get("snapshot_available") and o.get("frame_source") == "recorded_main"),
                o.get("confidence", 0),
            ))] if evidence else []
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
    def _scene_incident_kinds(conn, incident_ids, *, semantic_members=None):
        """object / doorbell / speech / motion per incident, from its supported
        establishment decisions. Incidents none of whose decisions say (evidence
        from before establishment or zone policies) are absent; callers fall
        back to whether the incident has labels. When building an alert payload,
        collect the event IDs established by semantic confirmation in this pass."""
        ids = list(incident_ids)
        kinds = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(
                "select p.incident_id,x.event_id,d.reason," + _DECISION_KIND_SQL + " kind from scene_activity_decisions d "
                "join scene_event_establishment x on x.decision_id=d.id "
                "join scene_event_membership m on m.event_id=x.event_id "
                "join scene_episodes p on p.id=m.episode_id "
                f"where p.incident_id in ({placeholders}) and d.verdict='supported'", chunk,
            ):
                if semantic_members is not None and row["reason"] == "semantic_camera_notice_confirmed":
                    semantic_members.add(row["event_id"])
                if row["kind"]:
                    kinds.setdefault(row["incident_id"], set()).add(row["kind"])
        return {incident_id: combined_incident_kind(values) for incident_id, values in kinds.items()}

    def _scene_payload(self, conn, incident_id, *, include_gallery=True):
        from ..incident_presenter import _event_row, _incident_row
        incident_id = self._scene_resolve(conn,incident_id)
        incident = conn.execute(
            "select i.*, json_extract(t.content_json,'$.title') ai_title, t.revision ai_title_revision "
            "from scene_incidents i left join scene_ai_artifacts t on t.incident_id=i.id and t.kind='title' "
            "where i.id=?", (incident_id,),
        ).fetchone()
        if not incident:
            return None
        episodes = conn.execute(
            f"select p.*,q.priority_rank,q.priority_reason,{CAMERA_GROUP} as camera_group from {CAMERA_EPISODES} "
            "left join scene_episode_priorities q on q.episode_id=p.id where p.incident_id=? order by p.start_epoch,p.id",
            (incident_id,),
        ).fetchall()
        rows = [dict(row) for row in conn.execute(
            "select e.*,m.episode_id from events e join scene_event_membership m on m.event_id=e.id "
            "join scene_episodes p on p.id=m.episode_id where p.incident_id=? order by e.created_at,e.id", (incident_id,))]
        if not rows:
            return None
        members = {}
        for row in rows:
            members.setdefault(row.pop("episode_id"), []).append(row["id"])
        observations = conn.execute("select o.*,s.label_override,s.association_locked,r.priority_rank, "
                                    "case when o.snapshot_path!='' then " + _COVER_SUBJECT_SQL + " end as cover_subject "
                                    "from scene_observations o join scene_objects s on s.id=o.object_id "
                                    + _PRIORITY_JOIN +
                                    "join scene_episodes p on p.id=o.episode_id where p.incident_id=? order by o.captured_epoch,o.id",(incident_id,)).fetchall()
        visible, decoded = [], []
        grouped = {}
        cameras = list(dict.fromkeys(p["camera_id"] for p in episodes))
        # A handoff can project one observation into multiple episodes of
        # the same camera run. Those copies share one identity decision.
        runs = {p["id"]: (p["camera_id"], p["camera_group"]) for p in episodes} if len(cameras) > 1 else {}
        identity_support = {}
        for row in observations:
            raw = json.loads(row["payload_json"])
            # An identity join can rely on a sighting hidden by the display
            # threshold. A later revocation must still invalidate that link.
            if runs and not row["association_locked"] and raw.get("label") in {"person", "pedestrian"}:
                participants = identity_support.setdefault(row["object_id"], {})
                participants.setdefault(runs[row["episode_id"]], set()).add(row["event_id"])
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
                                 "analyzed_frame":item.get("frame_source") in ANALYZED_FRAME_SOURCES}
            subject = grouped.setdefault(row["object_id"],{"id":row["object_id"],"observations":[],"label":row["label_override"] or item["label"],
                                                         "first_seen_at":item["captured_at"],"confidence":0.0,"certainty":"possible",
                                                         "association_corrected":bool(row["association_locked"]),"continuity_uncertain":False})
            subject["observations"].append(item)
            subject["last_seen_at"] = item["captured_at"]
            if float(item.get("confidence") or 0) > subject["confidence"]:
                subject.update(confidence=float(item["confidence"]),source_event_id=row["event_id"],object_index=row["object_index"])
            if row["label_override"] or item.get("historical_track_confirmed") or (item.get("confidence_provenance") != "track_summary" and float(item.get("confidence") or 0)>=float(item.get("scene_confirmation_threshold", .45)) and int(item.get("temporal_observations") or item.get("track_observations") or 1)>=2):
                subject["certainty"] = "observed"
        observations = visible
        cover_priorities = _event_cover_priorities(rows, observations)
        payload = _incident_row(rows[0]["camera_id"], [_event_row(r) for r in rows],
                                cover_priorities=cover_priorities)
        episode_by_observation = {row["id"]: row["episode_id"] for row in observations}
        for subject in grouped.values():
            subject["observation_count"]=len(subject["observations"])
            subject["visible_intervals"]=_scene_visible_intervals([(episode_by_observation[o["id"]], o) for o in subject["observations"]])
            strong_times = {o["captured_at"] for o in subject["observations"] if o.get("confidence_provenance") != "track_summary" and float(o.get("confidence") or 0)>=float(o.get("scene_confirmation_threshold", .45))}
            if len(strong_times)>=2:
                subject["certainty"]="observed"
        scene_objects = list(grouped.values())
        # Object classes are worked out on read from the displayed observations
        # (docs/engineering/vehicle-classification-design.md); no score, so a cached
        # notification payload cannot go stale between revisions.
        if scene_objects:
            by_object = {}
            for row in observations:
                by_object.setdefault(row["object_id"], []).append(row)
            classified = self.scene_object_classifications(conn, by_object, {s["id"]: s["label"] for s in scene_objects})
            for subject in scene_objects:
                if subject["id"] in classified:
                    subject["classifications"] = classified[subject["id"]]
        object_classes = sorted({c["value"] for s in scene_objects for c in s.get("classifications", ())})
        # Distinct supported subjects need not mean distinct physical people.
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
                             "event_ids":sorted(members.get(p["id"], [])),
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
            for camera_id, evidence in per_camera.items():
                def note(kind, observation, **extra):
                    activity.append({"kind":kind,"object_id":subject["id"],"label":subject["label"],
                                     "camera_id":camera_id,"captured_at":observation["captured_at"],
                                     "observation_id":observation["id"],**extra})
                note("appeared", evidence[0])
                for previous, current in zip(evidence, evidence[1:]):
                    physical = current.get("source_observation_id", current["id"]) in supported_positions
                    if physical and previous.get("box") and current.get("box") and _overlap(previous,current)<.7:
                        note("changed_position", current)
                    old_zones, new_zones = sorted(previous.get("zones",[])), sorted(current.get("zones",[]))
                    if physical and old_zones != new_zones:
                        note("zone_changed", current, from_zones=old_zones, to_zones=new_zones)
                if len(evidence)>1:
                    note("last_seen", evidence[-1])
        activity.sort(key=lambda item:(item["captured_at"],item["object_id"],item["kind"]))
        uncertain_labels = {s["label"] for s in scene_objects if s["continuity_uncertain"]}
        coverage = _episode_coverage(episode_payloads, incident["historical"])
        playback = _playback_episodes(episodes, episode_payloads, rows)
        if playback:
            payload["playback_episodes"] = playback
        semantic_members = set()
        kinds = self._scene_incident_kinds(conn, [incident_id], semantic_members=semantic_members)
        alerts = []
        current_subjects = {o["id"]:o["object_id"] for o in observations}
        for raw, in conn.execute(
            "select a.payload_json from scene_alert_decisions a join scene_event_membership m on m.event_id=a.event_id "
            "join scene_episodes p on p.id=m.episode_id where p.incident_id=?", (incident_id,),
        ):
            entry = json.loads(raw)
            entry["objects"] = [item for item in entry.get("objects", [])
                                if item.get("observation_id") in current_subjects]
            for item in entry["objects"]:
                item["object_id"] = current_subjects[item["observation_id"]]
            # A confirmed notice can reuse a frame owned by another member.
            # Its empty summary must not give a muted subject a motion alert.
            if entry["objects"] or entry["event_id"] not in semantic_members:
                alerts.append(entry)
        by_event = {r[0]: json.loads(r[1]) for r in conn.execute(
            "select s.event_id,s.payload_json from scene_identities s join scene_event_membership m on m.event_id=s.event_id "
            "join scene_episodes p on p.id=m.episode_id where p.incident_id=?", (incident_id,))}
        identities = [identity for items in by_event.values() for identity in items]
        payload["route_review_required"] = len(cameras) > 1 and conn.execute(
            "select 1 from scene_route_conflicts where incident_id=? limit 1", (incident_id,)
        ).fetchone() is not None
        payload["identity_review_required"] = payload["route_review_required"]
        # An accepted face may be cleared or reassigned after a cross-camera
        # join. Retain the history and aliases but stop claiming continuity.
        if len(cameras) > 1:
            for subject_id, participants in identity_support.items():
                if len({camera for camera, _ in participants}) < 2:
                    continue
                support = [{int(face["identity_id"]) for event in events for face in by_event.get(event, ())}
                           for events in participants.values()]
                if payload["route_review_required"] or any(not ids for ids in support) or len(set.union(*support)) != 1:
                    if subject_id in grouped:
                        grouped[subject_id]["continuity_uncertain"] = True
                    payload["identity_review_required"] = True
        payload["establishment"] = self._scene_establishment(conn, incident_id)
        payload["kind"] = kinds.get(incident_id) or ("object" if labels else "motion")
        payload.update(id=incident_id,incident_id=incident_id,revision=incident["revision"],schema_version=3,state=incident["state"],historical=bool(incident["historical"]),
                       start_at=_iso(incident["start_epoch"]),end_at=_iso(incident["end_epoch"]),start_epoch=incident["start_epoch"],last_epoch=incident["end_epoch"],
                       duration_seconds=incident["end_epoch"]-incident["start_epoch"],event_ids=[r["id"] for r in rows],
                       camera_ids=cameras,scene_objects=scene_objects,episodes=episode_payloads,labels=labels,zones=zones,has_objects=bool(scene_objects),
                       ai_title=incident["ai_title"], ai_title_revision=incident["ai_title_revision"],
                       summary=_incident_display_summary(scene_objects),
                       continuity_uncertain=bool(uncertain_labels or payload["identity_review_required"]),activity=activity,coverage=coverage,alert_decisions=alerts,identities=identities,
                       object_classes=object_classes)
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
            selected = _scene_observation_cover(representative, observations, decoded=decoded,
                                                cover_priorities=cover_priorities)
            if selected is not None:
                cover = selected["row"]
                cover_event = next(row for row in rows if row["id"] == cover["event_id"])
                payload.update(
                    representative_event_id=cover["event_id"], camera_id=cover["camera_id"],
                    evidence_revision=int(cover_event["evidence_revision"] or 0),
                    scene_media_revision=int(cover_event["scene_media_revision"] or 0),
                    created_at=cover_event["created_at"], snapshot_path="available",
                    snapshot_observation_id=cover["id"], snapshot_captured_at=_iso(cover["captured_epoch"]),
                    snapshot_url=f"/api/incidents/observations/{cover['id']}/snapshot",
                    objects=selected["objects"],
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
        if include_gallery:
            payload["evidence_images"] = self._scene_gallery_payload(conn, incident_id)
        return payload

    def scene_episode_for_event(self, event_id, episode_id):
        """Extend media bounds only for the playback anchor. Older episode links stay valid."""
        with self._connect() as conn:
            row = conn.execute(CAMERA_RUN_SQL + """
                select target.*, q.id as first_episode,
                       min(q.start_epoch) over () as first_start, max(q.end_epoch) over () as last_end
                from run target join scene_event_membership request on request.episode_id=target.id
                cross join run q
                join scene_event_membership m on m.episode_id=q.id join events e on e.id=m.event_id
                where target.id=:episode and request.event_id=:event
                order by e.created_at,e.id limit 1
            """, {"episode": episode_id, "event": event_id}).fetchone()
        if not row:
            return None
        result = {key: row[key] for key in row.keys()
                  if key not in ("camera_group", "first_episode", "first_start", "last_end")}
        if row["first_episode"] == row["id"]:
            result.update(start_epoch=row["first_start"], end_epoch=row["last_end"])
        return result

    def scene_episode_windows(self, incident_ids):
        """Per-camera playback windows of listed, confirmed incidents."""
        ids = [str(item) for item in dict.fromkeys(incident_ids or []) if item]
        result = {incident_id: [] for incident_id in ids}
        if not ids:
            return result
        with self._connect() as conn:
            for offset in range(0, len(ids), 500):
                chunk = ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(f"""
                    select p.incident_id,p.camera_id,min(p.start_epoch),max(p.end_epoch)
                    from {CAMERA_EPISODES} join scene_incidents i on i.id=p.incident_id
                    where p.incident_id in ({placeholders}) and i.state not in ('unconfirmed','merged')
                    group by {CAMERA_GROUP} order by min(p.start_epoch)
                """, chunk)
                for row in rows:
                    result[str(row[0])].append((str(row[1]), float(row[2]), float(row[3])))
        return result

    def _overlapping_camera_windows(self, camera_id, start_epoch, end_epoch):
        # Filter by incident bounds before grouping. An instant within a
        # handoff gap may be outside every individual episode. Each run
        # has one camera. Filtering it after grouping keeps SQLite from
        # scanning that camera's entire history before ANALYZE.
        with self._connect() as conn:
            return conn.execute(f"""
                select p.incident_id,min(p.start_epoch),max(p.end_epoch)
                from scene_incidents i cross join {CAMERA_EPISODES}
                where p.incident_id=i.id and i.end_epoch>=:start and i.start_epoch<=:end
                  and i.state not in ('unconfirmed','merged')
                group by {CAMERA_GROUP}
                having p.camera_id=:camera and max(p.end_epoch)>=:start and min(p.start_epoch)<=:end
                order by min(p.start_epoch)
            """, {"camera": str(camera_id), "start": float(start_epoch), "end": float(end_epoch)}).fetchall()

    def scene_episode_windows_overlapping(self, camera_id, start_epoch, end_epoch):
        """Playback windows of confirmed incidents on one camera within a span."""
        rows = self._overlapping_camera_windows(camera_id, start_epoch, end_epoch)
        return [(float(row[1]), float(row[2])) for row in rows]

    def scene_incident_ids_overlapping(self, camera_id, start_epoch, end_epoch):
        """Incident ids whose playback on this camera overlaps a span."""
        rows = self._overlapping_camera_windows(camera_id, start_epoch, end_epoch)
        return list(dict.fromkeys(str(row[0]) for row in rows))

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
    def _scene_query_where(*, start_epoch=None, end_epoch=None, camera_id="", event_type="all", object_label="", zone="", min_confidence=0.0, review="", object_class="", priority="",
                          activity_labels=None, exclude_daylight=(), incident_ids=()):
        clauses=["i.state != 'unconfirmed'", "exists(select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id where p.incident_id=i.id)"]
        args=[]
        if start_epoch is not None:
            clauses.append("i.start_epoch>=?" if activity_labels is not None else "i.end_epoch>=?")
            args.append(start_epoch)
        if incident_ids:
            clauses.append("i.id in (select value from json_each(?))")
            args.append(json.dumps(incident_ids))
        for morning, evening in exclude_daylight:
            clauses.append("(i.start_epoch<? or i.start_epoch>=?)")
            args.extend((morning, evening))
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
        observed=_INCIDENT_OBSERVED_SQL
        if event_type in {"object","motion"}:
            clauses.append(("not " if event_type=="motion" else "")+_OBJECT_INCIDENT_SQL)
        # A confidence floor asks for one displayable observation at or above it.
        # With labels selected, the same observation must satisfy both.
        floor=max(0.0,min(float(min_confidence or 0.0),1.0)) if event_type!="motion" else 0.0
        confident=" and cast(json_extract(o.payload_json,'$.confidence') as real)>=?" if floor>0 else ""
        labels=chosen(object_label)
        if activity_labels:
            clause,values=_activity_label_match(activity_labels,vehicle=activity_labels != ["person"])
            clauses.append(clause)
            args.extend(values)
        if labels and activity_labels is not None:
            clause,values=_activity_label_match(labels,floor)
            clauses.append(clause)
            args.extend(values)
        elif labels:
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
        cache = self._scene_facet_cache
        value = cache.get(key)
        if value is None:
            # A writer invalidates before commit. A concurrent WAL reader
            # can still see the old rows, so skip caching in that case.
            # Never wait for a writer or hold its lock across a query.
            if not self._database_write_lock.acquire(False):
                return query()
            self._database_write_lock.release()
            value = query()
            if len(cache) >= 32:
                cache.clear()
            cache[key] = value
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

    @contextmanager
    def _scene_filter_reader(self):
        """Register the Activity label matcher only on gallery readers."""
        with self._connect() as conn:
            conn.create_function("activity_vehicle_key", 1, _activity_vehicle_key, deterministic=True)
            yield conn

    def scene_incident_start_epochs(self, **filters):
        """When each matching incident starts, for counting them per day."""
        where,args=self._scene_query_where(**filters)
        with self._scene_filter_reader() as conn:
            return [float(row[0]) for row in conn.execute("select i.start_epoch from scene_incidents i where "+where,args)]

    def object_incident_starts(self, start_epoch, end_epoch, *, conn=None):
        """(start, cameras) of each object incident that starts in a window, as Activity counts them."""
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch,event_type="object")
        with self._connect() if conn is None else nullcontext(conn) as reader:
            return [(float(row[0]),json.loads(row[1])) for row in reader.execute(
                "select i.start_epoch,(select json_group_array(distinct p.camera_id) from scene_episodes p "
                "where p.incident_id=i.id and p.camera_id!='') from scene_incidents i where "+where+
                " and i.start_epoch>=?",(*args,start_epoch))]

    def count_scene_incidents(self, **filters):
        where,args=self._scene_query_where(**filters)
        with self._scene_filter_reader() as conn:
            return conn.execute("select count(*) from scene_incidents i where "+where,args).fetchone()[0]

    @staticmethod
    def _activity_episode_details(conn, incidents, episodes):
        """Resolve each label once per episode, using the same snapshot as the headers.

        Scenery (a parked car) and its zones are left out, unless the incident
        shows nothing else.
        """
        shown = {}
        ids = list(episodes)
        for offset in range(0, len(ids), _ACTIVITY_PAGE_SIZE):
            page = ids[offset:offset + _ACTIVITY_PAGE_SIZE]
            slots = ",".join("?" * len(page))
            # A busy episode can have hundreds of objects with the same
            # effective label. Check observation payloads only until one
            # qualifies. Keep the object ids, even for labels shared by both
            # hidden and displayable detections. A correction wins over a face.
            observed = ("exists (select 1 from json_each(candidates.object_ids) j "
                        "cross join scene_observations o on o.object_id=j.value where " + _DISPLAY_CONFIDENCE_SQL)
            for episode_id, label, foreground in conn.execute(
                "with candidates as materialized ("
                "select s.episode_id,coalesce(nullif(s.label_override,''),nullif(s.facet_label,'')) label,"
                "json_group_array(s.id) object_ids "
                f"from scene_objects s where s.episode_id in ({slots}) group by s.episode_id,label"
                ") select episode_id,label," + observed + " and " + _FOREGROUND_SQL + ") from candidates "
                "where label is not null and " + observed + ")",
                page,
            ):
                shown.setdefault(episodes[episode_id], []).append(("labels", label, foreground))
            for episode_id, zone, foreground in conn.execute(
                "with candidates as materialized ("
                "select episode_id,zone,json_group_array(observation_id) observation_ids "
                f"from scene_observation_zones where episode_id in ({slots}) and displayable=1 and zone!='' "
                "group by episode_id,zone"
                ") select episode_id,zone,exists (select 1 from json_each(candidates.observation_ids) j "
                "cross join scene_observations o on o.id=j.value where " + _FOREGROUND_SQL + ") from candidates",
                page,
            ):
                shown.setdefault(episodes[episode_id], []).append(("zones", zone, foreground))
        for incident_id, values in shown.items():
            scenery_only = not any(foreground for _field, _value, foreground in values)
            for field, value, foreground in values:
                if (foreground or scenery_only) and (field, value) != ("labels", "face"):
                    incidents[incident_id][field].add(value)

    def scene_activity_digest(self, *, start_epoch, end_epoch, limit=60000):
        """One compact row per incident in a window, newest first, for Activity.

        It applies the Incidents page's own filters, so a window's count is the
        rail's count, and the rows with ``object`` are its Objects count. Motion,
        doorbell and speech incidents carry only their cameras: the dashboard
        uses them to tell whether a camera has gone silent. Labels and zones
        follow the cards (a corrected label wins, only displayable detections
        count, faces are left out) without scenery such as a parked car, and
        "reviewed" matches the review filter: Reviewed or Nothing here, not Keep. Priority is the highest of its episodes, as on
        the cards. ``truncated`` says the newest ``limit`` were kept.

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
                                  "object":False,"priority_ranks":set(),"cameras":set(),"labels":set(),"zones":set()} for row in rows[:cap]}
            # Resolve only the retained ids. Do not repeat the range scan,
            # membership test and sort for each dimension of the dashboard.
            ids = list(incidents)
            for offset in range(0, len(ids), _ACTIVITY_PAGE_SIZE):
                page = ids[offset:offset + _ACTIVITY_PAGE_SIZE]
                slots = ",".join("?" * len(page))
                for incident_id, in conn.execute(
                    f"select i.id from scene_incidents i where i.id in ({slots}) and " + _OBJECT_INCIDENT_SQL, page,
                ):
                    incidents[incident_id]["object"] = True
                episodes = {}
                for episode_id, incident_id, camera_id, priority_rank in conn.execute(
                    "select p.id,p.incident_id,p.camera_id,q.priority_rank from scene_episodes p "
                    "left join scene_episode_priorities q on q.episode_id=p.id "
                    f"where p.incident_id in ({slots})", page,
                ):
                    if incidents[incident_id]["object"]:
                        episodes[episode_id] = incident_id
                    if priority_rank is not None:
                        incidents[incident_id]["priority_ranks"].add(priority_rank)
                    if camera_id:
                        incidents[incident_id]["cameras"].add(camera_id)
                self._activity_episode_details(conn, incidents, episodes)
            conn.commit()
        normal=PRIORITY_LEVELS.index("normal")
        return {"incidents":[{"id":item["id"],"start_epoch":item["start_epoch"],"reviewed":item["reviewed"],
                              "object":item["object"],
                              "priority":PRIORITY_LEVELS[max(item["priority_ranks"],default=normal)],
                              "cameras":sorted(item["cameras"]),"labels":sorted(item["labels"]),
                              "zones":sorted(item["zones"])} for item in incidents.values()],
                "truncated":truncated}

    def scene_incident_memberships(self, *, limit, offset, **filters):
        """Page incidents for face matching using only the membership index."""
        where, args = self._scene_query_where(**filters)
        with self._scene_filter_reader() as conn:
            rows = conn.execute(
                "with page as materialized (select i.id, i.start_epoch from scene_incidents i where " + where +
                " order by i.start_epoch desc, i.id limit ? offset ?) "
                "select i.id, i.start_epoch, m.event_id from page i "
                "cross join scene_episodes p on p.incident_id=i.id "
                "cross join scene_event_membership m on m.episode_id=p.id "
                "order by i.start_epoch desc, i.id",
                (*args, limit, offset),
            )
            incidents = {}
            for row in rows:
                incident = incidents.setdefault(row[0], {"id": row[0], "start_epoch": row[1], "events": []})
                incident["events"].append({"id": row[2]})
        return list(incidents.values())

    def list_scene_incidents(self,*,start_epoch=None,end_epoch=None,start_at=None,end_at=None,camera_id="",limit=200,offset=0,
                             event_type="all",object_label="",zone="",summary_only=False,min_confidence=0.0,review="",object_class="",priority=""):
        if start_at is not None:
            start_epoch=_epoch(start_at)
        if end_at is not None:
            end_epoch=_epoch(end_at)
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch,camera_id=camera_id,
                                          event_type=event_type,object_label=object_label,zone=zone,min_confidence=min_confidence,review=review,object_class=object_class,priority=priority)
        with self._connect() as conn:
            # The bounded candidate page and its labels must see the same
            # corrections, even if a writer changes owners while we hydrate.
            conn.execute("begin")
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

    def _card_cover_choice(self, members, present, choose, cover_priorities):
        """Cache the cover and each presented event's capture time and trigger.

        Deciding it reads and scores every event of the incident, which is most
        of the work of listing busy incidents, and the gallery lists the same
        incidents again on every refresh, filter change and scroll. The answer
        depends on the stored event rows and the ranks of their current images.
        """
        if not members:
            return None, {}, {}
        # A digest, not the rows: objects_json can run to kilobytes per event.
        digest = hashlib.blake2b(digest_size=16)
        digest.update(repr(sorted(cover_priorities.items())).encode())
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
            # A joined motion request's effective source can differ from its
            # topic. Reuse the detail presenter's decision for every member.
            found = (
                choose(presented, cover_priorities=cover_priorities)["id"],
                {event["id"]: event["snapshot_captured_at"] for event in presented if event.get("snapshot_captured_at")},
                {event["id"]: event["trigger_source"] for event in presented},
            )
            if len(cache) >= _CARD_COVER_CACHE_ENTRIES:
                cache.clear()
            cache[key] = found
        return found[0], dict(found[1]), dict(found[2])

    def list_scene_incident_cards(self,*,start_epoch=None,end_epoch=None,start_at=None,end_at=None,camera_id="",limit=200,offset=0,
                                  event_type="all",object_label="",zone="",min_confidence=0.0,review="",object_class="",priority="",
                                  activity_labels=None, exclude_daylight=(), incident_ids=()):
        """Page rows for the incident rail: cover, labels, and time, without observation history."""
        from ..incident_presenter import _best_incident_event, _event_row
        if start_at is not None:
            start_epoch=_epoch(start_at)
        if end_at is not None:
            end_epoch=_epoch(end_at)
        where,args=self._scene_query_where(start_epoch=start_epoch,end_epoch=end_epoch,camera_id=camera_id,
                                          event_type=event_type,object_label=object_label,zone=zone,min_confidence=min_confidence,review=review,object_class=object_class,priority=priority,
                                          activity_labels=activity_labels,exclude_daylight=exclude_daylight,incident_ids=incident_ids)
        with self._scene_filter_reader() as conn:
            # Keep the filter, revision, cover and names on one snapshot while
            # classifiers and operator corrections can update the same page.
            conn.execute("begin")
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
                "select p.incident_id, coalesce(nullif(s.label_override,''), nullif(s.facet_label,'')) label "
                "from scene_objects s join scene_episodes p on p.id=s.episode_id "
                f"where p.incident_id in ({placeholders}) and exists(select 1 from scene_observations o "
                "where o.object_id=s.id and " + _DISPLAY_CONFIDENCE_SQL + ")", ids).fetchall()
            # Zones were indexed at ingest. Parsing payload_json here retained each
            # observation document for every rail refresh as history grew.
            zone_rows=conn.execute(
                "select p.incident_id, z.zone zone "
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
                "select p.incident_id,e.id,e.camera_id,e.kind,e.topic,e.created_at,e.evidence_at,"
                "e.snapshot_path,e.evidence_revision,e.objects_json "
                "from events e join scene_event_membership m on m.event_id=e.id "
                "join scene_episodes p on p.id=m.episode_id "
                f"where p.incident_id in ({placeholders}) order by e.created_at,e.id", ids).fetchall()
            # Return only rank metadata for event pictures, and load full
            # observations for the single best retained frame per incident.
            ranked_images=conn.execute(f"""
                with images as (
                    select p.incident_id,o.id,o.snapshot_path,o.captured_epoch,r.priority_rank,
                           {_COVER_SUBJECT_SQL} as cover_subject,
                           coalesce(cast(json_extract(o.payload_json,'$.detection_frame_width') as integer),0)*
                           coalesce(cast(json_extract(o.payload_json,'$.detection_frame_height') as integer),0) pixels,
                           coalesce(cast(json_extract(o.payload_json,'$.confidence') as real),0) confidence
                    from scene_observations o join scene_episodes p on p.id=o.episode_id {_PRIORITY_JOIN}
                    where p.incident_id in ({placeholders}) and o.snapshot_path!='' and {_DISPLAY_CONFIDENCE_SQL}
                )
                select * from (
                    select incident_id,snapshot_path,priority_rank,cover_subject,
                           row_number() over(partition by incident_id order by
                               case when cover_subject then coalesce(priority_rank,-1) else -1 end desc,
                               cover_subject desc,pixels desc,confidence desc,captured_epoch,id) rank
                    from images
                ) where rank=1 or (cover_subject and priority_rank>=0)
            """, ids).fetchall()
            cover_rows = [row for row in ranked_images if row["rank"] == 1]
            # Collect only the inputs to the naming rule (named crops and all
            # manual decisions) during the existing per-page resolution scan.
            observation_summary=conn.execute(
                "select p.incident_id,max(coalesce(cast(json_extract(o.payload_json,'$.detection_frame_width') as integer),0)*"
                "coalesce(cast(json_extract(o.payload_json,'$.detection_frame_height') as integer),0)) "
                "filter (where json_extract(o.payload_json,'$.frame_source')='recorded_main' and "
                + _DISPLAY_CONFIDENCE_SQL + ") pixels, "
                "json_group_array(json_array(o.object_id,o.id)) filter (where ("
                "exists(select 1 from object_crop_classes r where r.observation_id=o.id and r.class_key!='') "
                "or exists(select 1 from object_classifier_samples t where t.observation_id=o.id)) "
                "and " + _DISPLAY_CONFIDENCE_SQL + ") classified "
                "from scene_observations o join scene_episodes p on p.id=o.episode_id "
                f"where p.incident_id in ({placeholders}) group by p.incident_id", ids).fetchall()
            classes_by = self.incident_card_classifications(conn, observation_summary)
            observation_rows=[]
            if cover_rows:
                clauses=" or ".join("(p.incident_id=? and o.snapshot_path=?)" for _ in cover_rows)
                cover_args=[value for row in cover_rows for value in (row["incident_id"],row["snapshot_path"])]
                observation_rows=conn.execute(
                    "select p.incident_id,o.id,o.event_id,o.camera_id,o.captured_epoch,o.payload_json,o.snapshot_path, "
                    "r.priority_rank," + _COVER_SUBJECT_SQL + " as cover_subject "
                    "from scene_observations o join scene_episodes p on p.id=o.episode_id " + _PRIORITY_JOIN +
                    "where " + clauses + " order by o.captured_epoch,o.id",
                    cover_args).fetchall()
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
        events_by={}
        for row in event_rows:
            events_by.setdefault(row["incident_id"], []).append(row)
        images_by = {}
        for row in ranked_images:
            images_by.setdefault(row["incident_id"], []).append(row)
        observations_by={}
        for row in observation_rows:
            observations_by.setdefault(row["incident_id"], []).append(row)
        recorded_pixels_by={row["incident_id"]:int(row["pixels"] or 0) for row in observation_summary}
        cards=[]
        for incident_id in ids:
            incident=incidents.get(incident_id)
            if incident is None:
                continue
            members=events_by.get(incident_id, [])
            labels=sorted(labels_by.get(incident_id, ()))
            classifications = classes_by.get(incident_id, [])
            cover_priorities = _event_cover_priorities(members, images_by.get(incident_id, []))
            best_id, captured_by, trigger_by = self._card_cover_choice(
                members, _event_row, _best_incident_event, cover_priorities,
            )
            representative=next(
                (event for event in members if event["id"] == best_id),
                members[-1] if members else None,
            )
            opener=members[0] if members else None
            trigger = trigger_by[opener["id"]] if opener else "camera"
            snapshot_observation_id=None
            snapshot_url=None
            selected = _scene_observation_cover(
                representative, observations_by.get(incident_id, []),
                cover_priorities=cover_priorities,
                recorded_pixels=recorded_pixels_by.get(incident_id, 0),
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
                "incident_classifications": classifications,
                "object_classes": [item["value"] for item in classifications],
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
                    "trigger_source":trigger_by[event["id"]],
                    **({"objects":cover_objects} if cover_event_id is not None and int(event["id"]) == cover_event_id else {}),
                } for event in members],
            })
        return cards

    def record_scene_observations(self,event_id,observations,*,activity=True):
        # Copied as stored JSON before the shared writer is taken.
        observations = json.loads(_json(list(observations)))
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
                self._scene_ingest(conn,row,activity=activity,objects=[
                    *_objects(row["objects_json"]),{"status":"scene_observations","observations":retained}])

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
        conn.execute(MERGE_INCIDENT_ALIASES_SQL, (incident_id, source))
        conn.execute("update scene_incidents set state='merged' where id=?",(source,))
        self._carry_incident_review(conn,source,incident_id)
        conn.execute("delete from scene_notification_outbox where incident_id=?",(source,))
        self._scene_merge_shared_objects(conn,incident_id)

    def _scene_reconcile_lifecycle(self, conn, incident_id, now):
        """Derive the merged state from every retained activity clock."""
        self._scene_recalculate(conn, incident_id)
        conn.execute("""
            update scene_incidents set state=case when historical=0 and exists (
                select 1 from scene_episodes where incident_id=? and last_activity_epoch>?
            ) then 'active' else 'complete' end where id=? and state in ('active','complete')
        """, (incident_id, now - DEFAULT_INCIDENT_GAP_SECONDS, incident_id))

    def update_scene_identities(self, event_id, identities, *, routes=(), notify=True):
        """Attach accepted identity evidence and conservatively connect episodes.

        Appearance candidates never enter this path. Repeated stationary presence
        cannot bridge incidents: an observation must contain measured movement.
        """
        accepted=[dict(i) for i in identities if i.get("status") in {"confirmed","automatic"} and int(i.get("identity_id") or 0)>0]
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            member=conn.execute("select p.* from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
                                "where m.event_id=?",(event_id,)).fetchone()
            if member is None:
                return
            raw=_json(accepted)
            old=conn.execute("select payload_json from scene_identities where event_id=?",(event_id,)).fetchone()
            identity_changed = old is None or old[0] != raw
            connected = False
            conn.execute("insert into scene_identities values(?,?) on conflict(event_id) do update set payload_json=excluded.payload_json",(event_id,raw))
            incident_id=member["incident_id"]
            known = {int(i["identity_id"]) for i in accepted}
            if identity_changed and old and {int(i["identity_id"]) for i in json.loads(old[0])} != known:
                # Changing support for a prior join must invalidate a review
                # even when the number and timestamps of observations agree.
                if conn.execute("select 1 from scene_episodes where incident_id=? and camera_id!=? limit 1",
                                (incident_id, member["camera_id"])).fetchone():
                    conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) "
                                 "select id,revision+1,?,? from scene_incidents where id=?",
                                 (_json({"operation": "identity_changed", "event_id": event_id}), time.time(), incident_id))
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
            @cache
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
            # Include any owner for which this event used to be a witness,
            # even when the face was removed or assigned to someone else.
            affected = {incident_id}
            affected.update(row[0] for row in conn.execute(
                "select distinct incident_id from scene_route_conflicts where witness_id=?", (event_id,)))
            matches = {}
            if len(known) == 1 and current_interval and not member["boundary_locked"] and active(event_id):
                # Trigger time is only an indexed prefilter. Allow the full
                # episode context for delayed notices on either side, then
                # evaluate the route against recorded person intervals.
                margin = search_window + CONTEXT_SPAN_SECONDS
                candidates = conn.execute("""
                    select s.event_id,s.payload_json,p.camera_id,p.incident_id
                    from events e cross join scene_identities s on s.event_id=e.id
                    join scene_event_membership m on m.event_id=e.id join scene_episodes p on p.id=m.episode_id
                    where e.created_at between ? and ? and p.camera_id!=? and p.boundary_locked=0
                      and s.payload_json!='[]' and p.incident_id!=?
                    order by e.created_at desc,e.id desc
                """, (_iso(current_interval[0] - margin), _iso(current_interval[1] + margin),
                      member["camera_id"], incident_id))
                for c in candidates:
                    other_known={int(i["identity_id"]) for i in json.loads(c["payload_json"])}
                    if known != other_known:
                        continue
                    affected.add(c["incident_id"])
                    other_interval = person_interval(c["event_id"])
                    if not other_interval:
                        continue
                    # Conflicting simultaneous sightings do not establish a
                    # transition. Overlapping camera views need human review.
                    if min(current_interval[1],other_interval[1]) >= max(current_interval[0],other_interval[0]):
                        continue
                    transition_gap=max(current_interval[0],other_interval[0])-min(current_interval[1],other_interval[1])
                    # Evidence order, independent of callback order or equal notice times.
                    previous_camera, next_camera = (c["camera_id"], member["camera_id"]) if (
                        other_interval[1] < current_interval[0]
                    ) else (member["camera_id"], c["camera_id"])
                    if not _allows_person_transition(route_values, previous_camera, next_camera, transition_gap):
                        continue
                    if active(c["event_id"]):
                        matches[c["incident_id"]]=c
            # Recheck the active policy before allowing an already disputed
            # owner to absorb any other sighting, even on a silent name sync.
            disputed = set()
            review_changed = False
            for owner in sorted(affected):
                if not conn.execute("select 1 from scene_episodes where incident_id=? "
                                    "group by incident_id having count(distinct camera_id)>1", (owner,)).fetchone():
                    continue
                # A later, unrelated occupant blocks a *new* join but must
                # not erase a dispute on the subject already linked.
                subjects = {}
                for row in self._person_windows(conn, owner, owner):
                    subjects.setdefault(row["object_id"], []).append(row)
                conflicts = set()
                for windows in subjects.values():
                    path = self._scene_person_path(windows, owner, owner)
                    if path and path[2]:
                        conflicts.update(self._route_conflicts(conn, path, route_values, active))
                if conflicts:
                    disputed.add(owner)
                if self._replace_route_conflicts(conn, owner, conflicts):
                    if owner == incident_id:
                        review_changed = True
                    else:
                        self._scene_changed(conn, owner, notify=False, facets_changed=False)

            # Competing accepted identities/episodes require human review.
            if len(matches) == 1 and incident_id not in disputed and disputed.isdisjoint(matches):
                other = next(iter(matches.values()))
                owners = conn.execute(
                    "select id,historical,state from scene_incidents where id in (?,?) order by start_epoch,id",
                    (incident_id, other["incident_id"]),
                ).fetchall()
                # A historical incident must never absorb a live alert.
                if (len(owners) == 2 and owners[0]["historical"] == owners[1]["historical"]
                        and all(o["state"] in ("active", "complete") for o in owners)):
                    survivor, source = (o["id"] for o in owners)
                    anchors = (event_id, other["event_id"]) if incident_id == survivor else (other["event_id"], event_id)
                    connected, pending = self._connect_matching_people(conn, survivor, source, anchors, known, route_values, active)
                    if connected:
                        incident_id = survivor
                        notify = notify or pending
            if identity_changed or connected:
                self._scene_changed(conn, incident_id, notify=notify, facets_changed=connected)
            elif review_changed:
                self._scene_changed(conn, incident_id, notify=False, facets_changed=False)

    @staticmethod
    def _person_windows(conn, survivor, source):
        return conn.execute(f"""
            select p.incident_id,{CAMERA_GROUP} as camera_group,p.boundary_locked,p.camera_id,o.event_id,o.object_id,s.payload_json,
                   min(o.captured_epoch) as started,max(o.captured_epoch) as ended
            from {CAMERA_EPISODES} cross join scene_observations o on o.episode_id=p.id
            left join scene_identities s on s.event_id=o.event_id
            where p.incident_id in (?,?) and json_extract(o.payload_json,'$.label') in ('person','pedestrian')
            group by p.id,o.event_id,o.object_id order by started,ended,o.event_id
        """, (survivor, source))

    @staticmethod
    def _scene_person_path(windows, survivor, source):
        people = {}
        support = {}
        transitions = []
        latest = None
        for row in windows:
            subject = people.setdefault(row["incident_id"], row["object_id"])
            if row["boundary_locked"] or subject != row["object_id"]:
                return None
            if latest and row["camera_id"] != latest["camera_id"]:
                transitions.append((latest, row))
            if latest is None or row["ended"] > latest["ended"]:
                latest = row
            ids = support.setdefault(row["camera_group"], set())
            if row["payload_json"]:
                ids.update(int(i["identity_id"]) for i in json.loads(row["payload_json"]))
        if set(people) != {survivor, source}:
            return None
        known = set().union(*support.values())
        if len(known) != 1 or any(ids != known for ids in support.values()):
            return None
        return people, known, transitions

    @staticmethod
    def _route_conflicts(conn, path, routes, active):
        """Check adjacent camera changes and credible intervening identities.

        A third camera can arrive after the endpoints have been joined.
        Preserve acknowledged evidence until the reviewer resolves the
        conflict or the supporting identity or policy changes.
        """
        _, known, transitions = path
        conflicts = set()
        for earlier, later in transitions:
            start, end = earlier["ended"], later["started"]
            previous, following = earlier["camera_id"], later["camera_id"]
            pair = earlier["event_id"], later["event_id"]
            if not _allows_person_transition(routes, previous, following, end - start):
                conflicts.add((*pair, later["event_id"]))
                continue
            # Trigger clocks can lag their pictures. Use the same indexed
            # context margin as candidate lookup, then compare capture times.
            for event, faces, camera, first, last in conn.execute("""
                select e.id,s.payload_json,p.camera_id,min(o.captured_epoch),max(o.captured_epoch)
                from events e cross join scene_identities s on s.event_id=e.id
                join scene_event_membership m on m.event_id=e.id join scene_episodes p on p.id=m.episode_id
                join scene_incidents i on i.id=p.incident_id
                join scene_observations o on o.event_id=e.id
                where e.created_at between ? and ? and s.payload_json!='[]' and p.boundary_locked=0
                  and p.incident_id not in (?,?) and i.state in ('active','complete')
                  and i.historical=(select historical from scene_incidents where id=?)
                  and json_extract(o.payload_json,'$.label') in ('person','pedestrian')
                group by e.id having count(distinct o.object_id)=1 and min(o.captured_epoch)>? and max(o.captured_epoch)<?
            """, (_iso(start - CONTEXT_SPAN_SECONDS), _iso(end + CONTEXT_SPAN_SECONDS),
                  earlier["incident_id"], later["incident_id"], earlier["incident_id"], start, end)):
                if {int(face["identity_id"]) for face in json.loads(faces)} != known:
                    continue
                blocked = (
                    previous != camera and not _allows_person_transition(routes, previous, camera, first - start)
                    or camera != following and not _allows_person_transition(routes, camera, following, end - last)
                )
                if blocked and active(event):
                    conflicts.add((*pair, event))
        return conflicts

    @staticmethod
    def _replace_route_conflicts(conn, owner, conflicts):
        prior = {tuple(row) for row in conn.execute(
            "select before_id,after_id,witness_id from scene_route_conflicts where incident_id=?", (owner,))}
        if prior == conflicts:
            return False
        conn.execute("delete from scene_route_conflicts where incident_id=?", (owner,))
        conn.executemany("insert into scene_route_conflicts values(?,?,?,?)",
                         ((owner, *events) for events in sorted(conflicts)))
        change = {"operation": "route_review", "added": sorted(conflicts - prior), "removed": sorted(prior - conflicts)}
        conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) "
                     "select id,revision+1,?,? from scene_incidents where id=?", (_json(change), time.time(), owner))
        return True

    def _remove_locked_route_witnesses(self, conn, edited):
        # An operator boundary overrides any automatic link to a moved
        # episode. Keep independent witnesses on the same route intact.
        for owner, in conn.execute("""
            select distinct r.incident_id from scene_episodes p
            join scene_event_membership m on m.episode_id=p.id
            join scene_route_conflicts r on r.witness_id=m.event_id
            where p.incident_id=? and p.boundary_locked=1 and r.incident_id!=?
        """, (edited, edited)).fetchall():
            remaining = {tuple(row) for row in conn.execute("""
                select r.before_id,r.after_id,r.witness_id from scene_route_conflicts r
                join scene_event_membership m on m.event_id=r.witness_id
                join scene_episodes p on p.id=m.episode_id
                where r.incident_id=? and p.boundary_locked=0
            """, (owner,))}
            if self._replace_route_conflicts(conn, owner, remaining):
                self._scene_changed(conn, owner, notify=False, facets_changed=False)

    def _connect_matching_people(self, conn, survivor, source, anchors, known, routes, active):
        # For a new join, require one subject on each side across all
        # events, including people outside the two matching face windows.
        windows = self._person_windows(conn, survivor, source)
        path = self._scene_person_path(windows, survivor, source)
        if not path or path[1] != known or self._route_conflicts(conn, path, routes, active):
            return False, False
        people = path[0]
        if not self._scene_join_subjects(conn, people[survivor], people[source]):
            return False, False
        # The source marker is deleted by the merge. Transfer its publication
        # obligation even if this update itself was a silent name sync.
        pending = conn.execute("select 1 from scene_notification_outbox where incident_id=? limit 1", (source,)).fetchone()
        self._connect_scene_incidents(conn, survivor, source)
        now = time.time()
        evidence = {"operation": "identity_connection", "source_incident_id": source,
                    "event_id": anchors[0], "other_event_id": anchors[1], "identity_id": next(iter(known))}
        conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) "
                     "select id,revision+1,?,? from scene_incidents where id=?", (_json(evidence), now, survivor))
        self._scene_reconcile_lifecycle(conn, survivor, now)
        return True, pending is not None

    def scene_pending_notifications(self,limit=100):
        """Newest snapshot for each incident with an unpublished change.

        Each entry carries the revision it was built at; acknowledging it
        clears every pending revision up to that one.
        """
        entries, orphaned = [], []
        with self._connect() as conn:
            conn.execute("begin")
            try:
                # An incident waiting for a clearer look at a parked subject
                # stays queued and is built once settled; it never takes a
                # place in the page from the incidents behind it.
                rows, after = [], -1
                while len(rows) < limit:
                    page = conn.execute(
                        "select rowid, incident_id, revision from scene_notification_outbox "
                        "where payload_json='' and rowid>? order by rowid limit ?",
                        (after, limit),
                    ).fetchall()
                    if not page:
                        break
                    after = page[-1]["rowid"]
                    rows.extend(row for row in page if not self._scene_establishment_held(conn, str(row["incident_id"])))
                for row in rows[:limit]:
                    incident_id = str(row["incident_id"])
                    payload = (
                        self._scene_notification_payload(conn, incident_id)
                        if self._scene_resolve(conn, incident_id) == incident_id else None
                    )
                    if payload is None:
                        orphaned.append((incident_id, int(row["revision"])))
                        continue
                    zone_alerts = self._pending_zone_alerts(conn, incident_id)
                    if zone_alerts:
                        payload = {**payload, "zone_alerts": zone_alerts}
                    entries.append({"incident_id": incident_id, "revision": int(payload["revision"]), "payload": payload})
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
        quiet=("select i.id from scene_incidents i where state='active' and "
               "exists(select 1 from scene_episodes p where p.incident_id=i.id) and "
               "not exists(select 1 from scene_episodes p where p.incident_id=i.id and p.last_activity_epoch>?)")
        # The publisher asks on every wake. Usually nothing is due, and
        # cameras must not queue behind that answer.
        with self._connect() as conn:
            due=conn.execute("select 1 from scene_provisional_establishments where deadline_epoch<=? limit 1",(now,)).fetchone()
            if due is None and conn.execute(quiet+" limit 1",(now-45,)).fetchone() is None:
                return
        with self._lock,self._connect() as conn:
            self._settle_provisional_establishments(conn, now)
            ids=conn.execute(quiet,(now-45,)).fetchall()
            for row in ids:
                conn.execute("update scene_incidents set state='complete' where id=?",(row[0],))
                historical=conn.execute("select historical from scene_incidents where id=?",(row[0],)).fetchone()[0]
                self._scene_changed(conn,row[0],notify=not historical,facets_changed=False)

    @staticmethod
    def _end_alert_continuations(conn, incident_id):
        # A user correction locks the affected episodes. Rejoining them
        # later must not erase an opportunity for a new alert.
        conn.execute("""
            delete from scene_alert_rollovers
            where previous_id in (select id from scene_episodes where incident_id=?)
               or next_id in (select id from scene_episodes where incident_id=?)
        """, (incident_id, incident_id))

    def _scene_split_subjects(self, conn, incident_id, new_id, *, manual):
        """Keep shared subjects and track aliases independently owned after moving episodes."""
        # Event links follow membership. Canonical bookmarks (including
        # aliases of previously merged owners) still resolve to the survivor.
        conn.execute("""
            update scene_aliases set incident_id=? where incident_id=? and alias in (
                select 'incident-'||p.camera_id||'-'||m.event_id from scene_episodes p
                join scene_event_membership m on m.episode_id=p.id where p.incident_id=?)
        """, (new_id, incident_id, new_id))
        subjects = conn.execute(
            "select distinct o.object_id from scene_observations o join scene_episodes p on p.id=o.episode_id "
            "where p.incident_id=?", (new_id,)).fetchall()
        for subject, in subjects:
            owner = conn.execute("select * from scene_objects where id=?", (subject,)).fetchone()
            moved = conn.execute(
                "select o.id,o.episode_id from scene_observations o join scene_episodes p on p.id=o.episode_id "
                "where p.incident_id=? and o.object_id=?", (new_id, subject)).fetchall()
            remaining = conn.execute(
                "select o.episode_id from scene_observations o join scene_episodes p on p.id=o.episode_id "
                "where p.incident_id=? and o.object_id=? limit 1", (incident_id, subject)).fetchone()
            if remaining:
                cloned = "object-" + uuid.uuid4().hex
                conn.execute("insert into scene_objects(id,episode_id,label_override,association_locked,facet_label) "
                             "values(?,?,?,?,?)", (cloned, moved[0]["episode_id"], owner["label_override"],
                                                  int(manual), owner["facet_label"]))
                self._note_scene_label(conn, owner["label_override"] or owner["facet_label"])
                with reconcile_object_ignores(conn, (subject, cloned)):
                    conn.executemany("update scene_observations set object_id=? where id=?",
                                     [(cloned, o["id"]) for o in moved])
                for episode in {o["episode_id"] for o in moved}:
                    conn.execute("update scene_track_aliases set object_id=? where episode_id=? and object_id=?",
                                 (cloned, episode, subject))
            owner_episode = remaining[0] if remaining else moved[0]["episode_id"]
            conn.execute("update scene_objects set episode_id=?,association_locked=max(association_locked,?) where id=?",
                         (owner_episode, int(manual), subject))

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
            now = time.time()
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
                    self._end_alert_continuations(conn, source)
                    self._replace_route_conflicts(conn, incident_id, set())
                    conn.execute("update scene_episodes set incident_id=?,boundary_locked=1 where incident_id=?",(incident_id,source))
                    conn.execute("insert or replace into scene_aliases values(?,?)",(source,incident_id))
                    conn.execute(MERGE_INCIDENT_ALIASES_SQL, (incident_id, source))
                    conn.execute("update scene_incidents set state='merged' where id=?",(source,))
                    self._carry_incident_review(conn,source,incident_id)
                    self._replace_route_conflicts(conn, source, set())
                    conn.execute("delete from scene_notification_outbox where incident_id=?",(source,))
                self._scene_merge_shared_objects(conn,incident_id)
            elif operation=="split":
                selected=set(correction.get("episode_ids",[]))
                all_ids={r[0] for r in conn.execute("select id from scene_episodes where incident_id=?",(incident_id,))}
                if not selected or not selected<all_ids:
                    raise ValueError("select some, but not all, camera episodes to split")
                new_id="incident-"+uuid.uuid4().hex
                conn.execute("insert into scene_incidents(id,start_epoch,end_epoch,historical,state) values(?,?,?,?,?)",(new_id,current["start_epoch"],current["end_epoch"],current["historical"],current["state"]))
                self._end_alert_continuations(conn, incident_id)
                for episode_id in selected:
                    conn.execute("update scene_episodes set incident_id=?,boundary_locked=1 where id=?",(new_id,episode_id))
                conn.execute("update scene_episodes set boundary_locked=1 where incident_id=?",(incident_id,))
                self._replace_route_conflicts(conn, incident_id, set())
                self._scene_split_subjects(conn, incident_id, new_id, manual=True)
                self._refresh_scene_establishment(conn,new_id)
                self._scene_reconcile_lifecycle(conn, new_id, now)
                self._remove_locked_route_witnesses(conn, new_id)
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
                    self._scene_combine_objects(conn, ids)
                    conn.execute("update scene_objects set association_locked=1 where id=?",(ids[0],))
                else:
                    ids=list(dict.fromkeys(correction.get("observation_ids",[])))
                    if not ids:
                        raise ValueError("select observations to separate")
                    new_object="object-"+uuid.uuid4().hex
                    affected_objects={new_object}
                    owners = [r[0] for r in conn.execute("select object_id from scene_observations "
                              "where id in (select value from json_each(?))", (_json(ids),))]
                    if len(owners) != len(ids) or not set(owners) <= owned:
                        raise ValueError("observation does not belong to this incident")
                    affected_objects.update(owners)
                    row=conn.execute("select episode_id,payload_json from scene_observations where id=?", (ids[0],)).fetchone()
                    separated_label=str(json.loads(row["payload_json"]).get("label") or "")
                    conn.execute("insert into scene_objects(id,episode_id,association_locked,facet_label) values(?,?,1,?)",
                                 (new_object,row["episode_id"],separated_label))
                    self._note_scene_label(conn, separated_label)
                    conn.executemany("update scene_objects set association_locked=1 where id=?", ((obj,) for obj in set(owners)))
                    with reconcile_object_ignores(conn, affected_objects):
                        conn.execute("update scene_observations set object_id=? where id in (select value from json_each(?))",
                                     (new_object, _json(ids)))
                    self._scene_rebuild_corrected_aliases(conn,affected_objects)
            else:
                raise ValueError("unknown correction operation")
            self._refresh_scene_establishment(conn,incident_id)
            if operation in {"split", "merge"}:
                self._remove_locked_route_witnesses(conn, incident_id)
                self._scene_reconcile_lifecycle(conn, incident_id, now)
            else:
                self._scene_recalculate(conn,incident_id)
            conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) values(?,?,?,?)",
                         (incident_id,expected_revision+1,_json(correction),time.time()))
            self._scene_changed(conn,incident_id)
            payload=self._scene_payload(conn,incident_id)
        self.mark_deleted_recordings([payload])
        return payload

    def _scene_recalculate(self,conn,incident_id):
        # Splits and merges can remove an incident from its former window.
        # The new bounds alone cannot tell us which days are affected.
        self._scene_facet_cache = {}
        conn.execute("update scene_incidents set start_epoch=(select min(start_epoch) from scene_episodes where incident_id=?),"
                     "end_epoch=(select max(end_epoch) from scene_episodes where incident_id=?) where id=?",(incident_id,incident_id,incident_id))
