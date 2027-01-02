"""The boundary between immutable acquisition and a human activity episode.

Only a recorded activity decision can create membership or advance activity.
Associating an object, changing a cover, and changing alert policy cannot.
"""
from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass
from itertools import batched

from .incident_priority import IncidentPriorityEvidenceMixin, record_priority
from .scenes import (
    CONTEXT_SPAN_SECONDS, LONG_CONTEXT_EPISODE, MAX_SCENE_EPISODE_SECONDS, SCENE_PROFILE_FIELDS,
    _display_confidence, _epoch, _evidence_epoch, _json, _objects, timed_scene_phase,
)
from .scene_acquisition import SampleBatch, insert_rows, packed_rows
from .scene_continuity import (
    CAMERA_EPISODES, CAMERA_GROUP, attach_handoff, chronological_groups, match_activity,
)
from ..camera_semantics import semantic_label_compatible
from ..incident_utils import DEFAULT_INCIDENT_GAP_SECONDS
from ..scene_identity import analysis_observation_ids, observation_identity
from ..scene_zone_admission import (
    PARKED_DOUBLE_CHECK_WITHDRAWN,
    evaluate_scene_establishment,
    incident_kind,
    resolve_provisional_support,
    withdrawn_provisional_result,
)


# Publishing an alert follows the continuing visit, even if its analysis
# had to roll over. A locked predecessor is usable only when we recorded
# the rollover. Keep the graph local to the current camera and owner.
# Each episode contributes at most one handoff and one rollover. UNION
# visits each ID once, including when a later handoff connects two runs.
ALERT_RUN_SQL = """
    with recursive members(id) as materialized (
        select p.id from scene_episodes root
        cross join scene_episodes p indexed by scene_episode_incident
            on p.incident_id=root.incident_id and p.camera_id=root.camera_id
        where root.id=:episode and (p.boundary_locked=0 or exists (
            select 1 from scene_alert_rollovers r where r.previous_id=p.id
        ))
    ), links(src,dst) as (
        select m.id,h.anchor_id from members m
        cross join scene_activity_handoffs h on h.episode_id=m.id
        union all
        select m.id,r.next_id from members m
        cross join scene_alert_rollovers r on r.previous_id=m.id
    ), edges(src,dst) as (
        select src,dst from links
        union all
        select dst,src from links
    ), run(id) as (
        select id from members where id=:episode
        union
        select e.dst from run p join edges e on e.src=p.id
        join members m on m.id=e.dst
    )
"""


# The two start ranges are disjoint. An episode starting before the
# ordinary window can match only if it is in the long-episode index.
# Preserve the original start-index traversal order for overlapping matches.
_EPISODE_CONTEXT_SQL = f"""
    select p.*, {CAMERA_GROUP} as camera_group from {CAMERA_EPISODES} join scene_incidents i on i.id=p.incident_id
    where p.rowid in (
        select rowid from scene_episodes
        where camera_id=:camera and start_epoch between :earliest and :captured
        union all
        select rowid from scene_episodes
        where camera_id=:camera and start_epoch<:earliest and {LONG_CONTEXT_EPISODE}
    ) and (:include_locked or p.boundary_locked=0) and i.state!='unconfirmed'
      and p.last_activity_epoch+:gap>=:captured
    order by p.start_epoch,p.end_epoch,p.rowid
"""


def _context_episodes(conn, camera_id, captured, *, include_locked):
    episodes = conn.profiled_fetchall(
        "association_lookup" if include_locked else "episode_lookup",
        _EPISODE_CONTEXT_SQL,
        {
            "camera": camera_id, "captured": captured, "include_locked": include_locked,
            "gap": DEFAULT_INCIDENT_GAP_SECONDS,
            # Round the search window outward. The activity predicate above
            # decides the exact (including fractional) boundaries.
            "earliest": captured - DEFAULT_INCIDENT_GAP_SECONDS - CONTEXT_SPAN_SECONDS - 1,
        },
    )
    if len(episodes) < 2:
        return episodes
    # Retain genuine overlapping evidence in each episode. In the grace
    # period after a handoff, one projection per camera run is enough.
    # If an earlier episode extends later it backfills its own samples.
    newest = {}
    for episode in episodes:
        key = episode["camera_group"]
        if key not in newest or episode["last_activity_epoch"] >= newest[key]["last_activity_epoch"]:
            newest[key] = episode
    return [p for p in episodes if p["end_epoch"] >= captured or newest[p["camera_group"]] is p]


def _overlapping_activity(conn, episode, decision):
    """Compare confirmed sample windows, even when the later event was admitted first.

    A qualifying sequence can start during the previous quiet interval and finish
    after it. Recording padding and context projections never supply these times.
    """
    end = decision["activity_epoch"]
    if end is None or episode["boundary_locked"]:
        return None
    start = decision["evidence"].get("start_epoch") or end
    gap = DEFAULT_INCIDENT_GAP_SECONDS
    if conn.execute("select 1 from scene_provisional_establishments where decision_id=?",
                    (decision["id"],)).fetchone():
        return None
    candidates = conn.execute("""
        select p.*
        from scene_episodes p join scene_incidents i on i.id=p.incident_id
        where p.camera_id=:camera
          and p.start_epoch between :earliest and :latest and p.last_activity_epoch>=:minimum
          and i.state in ('active','complete') and i.historical=0 and p.boundary_locked=0
    """, {"camera": episode["camera_id"],
          "earliest": start - gap - MAX_SCENE_EPISODE_SECONDS, "latest": end + gap, "minimum": start - gap})
    match = match_activity(conn, candidates, decision, reconcile_owner=episode["incident_id"])
    if match is None:
        return None
    # Refinement can extend the older incident past the newer one's last activity.
    # Use the incident start across all its episodes, with a stable tie-break.
    return tuple(row[0] for row in conn.execute(
        "select id from scene_incidents where id in (?,?) order by start_epoch, id",
        (episode["incident_id"], match.episode["incident_id"]),
    ))


def _identity(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()[:32]


def _event_observation_epoch(item, event_epoch):
    absolute = item.get("captured_at_epoch", item.get("frame_captured_at_epoch", item.get("captured_at", item.get("snapshot_captured_at"))))
    if absolute is None:
        time_offset = item.get("offset_seconds", item.get("temporal_sample_offset_seconds", 0))
        return event_epoch + float(time_offset or 0)
    return _epoch(absolute, event_epoch)


def _presentation_sources(camera_id, at, item):
    """Off-cover detections lack an image index. Acquisition rounds to microseconds."""
    captured = _event_observation_epoch(item, at)
    return {observation_identity(camera_id, epoch, item) for epoch in {captured, round(captured, 6)}}


def _alert_observation(item):
    """A recorded source may carry the decision only with its own intact evidence."""
    return (
        item.get("frame_source") == "recorded_main"
        and item.get("incident_eligible") is True and item.get("confidence_eligible") is True
        and item.get("alert_eligible") is not False and item.get("frame_timestamp_exact") is True
        and not item.get("decoder_damage") and not item.get("auxiliary_detection")
        and not item.get("depth_zone_filtered")
    )


def _confirmed_zone_source(decision, observed):
    """Validate a temporal decision against its original detector score.

    Ordinary confirmations and observations admitted in the zone are two
    different counts. The representative carries a median for display only.
    """
    votes = decision.get("temporal_confirming_observations")
    required = decision.get("temporal_required_observations")
    admitted = decision.get("temporal_incident_observations")
    median = decision.get("semantic_median_confidence")
    return (
        decision.get("temporal_eligible") is True and decision.get("temporal_consensus") is True
        and decision.get("alert_eligible") is True
        and type(required) is int and type(votes) is int and 0 < required <= votes
        and type(admitted) is int and admitted > 0
        and type(median) in (int, float) and 0 <= median <= 1 and decision.get("confidence") == median
        and observed.get("confidence_threshold") is not None
        and observed["confidence_threshold"] == decision.get("confidence_threshold")
        and bool(observed.get("scene_track_key"))
        and decision.get("scene_track_key", observed["scene_track_key"]) == observed["scene_track_key"]
        and set(observed.get("zones") or ()) == set(decision.get("zones") or ())
        and _alert_observation(decision) and _alert_observation(observed)
        and _display_confidence(observed)
    )


def _zone_alert_permitted(item):
    return item.get("alert_eligible", item.get("incident_eligible")) is True and _display_confidence(item)


def _legacy_zone_permission(item, supporting):
    """Only a supporting source can inherit incident permission or defer to raw evidence."""
    if supporting:
        if "alert_eligible" not in item and "incident_eligible" not in item:
            return None
        return _zone_alert_permitted(item)
    return (item.get("alert_eligible") is True and item.get("incident_eligible") is True
            and item.get("temporal_consensus") is True and _display_confidence(item))


def _zone_alert_sources(camera_id, at, candidates, presentation, supporting):
    """Bind each presentation to one source before applying the activity support set."""
    raw = {}
    denied = set()
    for index, item in candidates:
        captured = _event_observation_epoch(item, at)
        source = observation_identity(camera_id, captured, item)
        prior = raw.setdefault(source, (index, item, captured))[1]
        if item.get("alert_eligible") is False:
            denied.add(source)
        if prior is item:
            continue
        # These flags use strict boolean checks. A missing permission
        # can inherit a verdict, while explicit null cannot.
        flags = ("alert_eligible", "confidence_eligible", "incident_eligible", "frame_timestamp_exact")
        if any(prior.get(key, ...) is not item.get(key, ...) for key in flags) or any(
            prior.get(key) != item.get(key) for key in (
                "confidence", "confidence_threshold", "decoder_damage", "auxiliary_detection",
                "depth_zone_filtered", "scene_track_key", "zones",
            )
        ):
            denied.add(source)

    # An explicit veto wins regardless of input order. A thumbnail attached
    # by overlap alone must never confer a different observation's permission.
    temporal_indices = set()
    direct = {}
    confirmed = {}
    legacy = {}
    for index, item in presentation:
        sources = _presentation_sources(camera_id, at, item)
        if item.get("alert_eligible") is False:
            denied.update(sources)
        if (item.get("frame_source") == "recorded_main" and item.get("semantic_tier") == "standard"
                and "temporal_confirming_observations" in item):
            temporal_indices.add(index)
            matches = sources & raw.keys()
            # _scene_candidates falls back to presentation itself for
            # legacy events without raw observations. A decision cannot
            # supply its own detector score.
            if candidates is presentation or len(matches) != 1:
                denied.update(sources)
                continue
            source = next(iter(matches))
            _, observed, captured = raw[source]
            if not _confirmed_zone_source(item, observed):
                denied.add(source)
                continue
            if source in supporting:
                direct[source] = (observed, captured)
            else:
                confirmed[source] = (item, True)
        else:
            for source in sources:
                permission = _legacy_zone_permission(item, source in supporting)
                previous, prior = legacy.setdefault(source, (permission, item))
                if previous is not permission or prior.get("zones") != item.get("zones"):
                    legacy[source] = (False, prior)

    # A counted decision owns its raw source. Older projections can only
    # supply missing decisions and must agree on permission in either order.
    for source, (permission, item) in legacy.items():
        if source in direct or source in confirmed:
            continue
        if permission is False:
            denied.add(source)
        elif permission is None:
            continue
        elif source in supporting:
            direct[source] = (item, _event_observation_epoch(item, at))
        else:
            confirmed[source] = (item, False)

    def track_key(item):
        return item.get("scene_track_key"), item["label"], item.get("model_version")

    # A different raw frame can support a confirmed subject, but only
    # within the same model generation, label, track and authorized zones.
    confirmed_zones = {}
    recorded_zones = {}
    for source, (decision, recorded) in confirmed.items():
        if source in denied or source not in raw:
            continue
        observed = raw[source][1]
        if observed.get("scene_track_key"):
            track = track_key(observed)
            if recorded:
                zones = recorded_zones.setdefault((track, decision["confidence_threshold"]), set())
            else:
                zones = confirmed_zones.setdefault(track, set())
            zones.update(decision.get("zones") or ())

    for source in sorted(supporting - denied):
        if source in direct:
            yield direct[source]
            continue
        if source not in raw:
            continue
        index, item, captured = raw[source]
        if index in temporal_indices:
            continue
        if "alert_eligible" in item or (index is not None and "incident_eligible" in item):
            yield item, captured
        elif (item.get("incident_eligible") is True and item.get("frame_timestamp_exact") is True
              and not item.get("decoder_damage") and not item.get("auxiliary_detection")
              and not item.get("depth_zone_filtered")):
            track = track_key(item)
            allowed = confirmed_zones.get(track, set())
            if _alert_observation(item):
                allowed = allowed | recorded_zones.get((track, item.get("confidence_threshold")), set())
            zones = [zone for zone in item.get("zones") or [] if zone in allowed]
            if zones:
                yield {**item, "zones": zones}, captured


# Separate live triggers must agree closely on both the event and receipt
# clocks. The longer recorded verification window belongs to a single trigger.
_LIVE_NOTICE_SECONDS = 3.0


@dataclass(frozen=True)
class _LiveLook:
    row: dict
    objects: list
    qualification: dict
    capture_session: str
    sample_id: str
    source: str
    epoch: float


def _live_look(conn, row, objects):
    """Only independent, unfinished live looks can corroborate each other."""
    capture_session = next((o.get("live_capture_session") for o in objects if o.get("status") == "scene_observations"), None)
    if not capture_session or row["evidence_revision"] != 1:
        return None
    q = next((o["motion_qualification"] for o in objects if o.get("motion_qualification")), {})
    policy = q.get("camera_notice_admission") or {}
    if (not isinstance(policy, dict) or policy.get("version") != 1
            or q.get("historical") or q.get("route_occurrence_id") or q.get("scene_discovery") or q.get("scene_confirmation")
            or not isinstance(q.get("establishment_zone_policy"), dict)):
        return None
    trigger = q.get("trigger_source")
    kind = policy.get("trigger_class")
    if trigger == "camera" and kind == "semantic_camera" and not q.get("scene_evidence_present"):
        # A combined admission can carry a later peer's classes but only the
        # original trigger's receipt clock. Use independent corroboration
        # only when both clocks belong to the affirmative notice itself.
        notices = (q.get("motion_evidence") or {}).get("camera", ())
        if q.get("trigger_count", 1) != 1:
            return None
        if notices:
            event_at = _epoch(row["created_at"])
            claims = [n for n in notices if n.get("classes")]
            matching = [n for n in notices if n["topic"] == row["topic"] and abs(n["event_at"] - event_at) <= 1e-6]
            if len(claims) != 1 or matching != claims:
                return None
        source = "event_notice"
    elif q.get("alert_eligible") and (
        (trigger == "camera" and kind == "generic_camera")
        or (trigger in {"visual_backup", "active_followup"} and kind == "adaptive")
    ):
        source = "live_fast_path"
    else:
        return None
    # An unconfirmed notice has an establishment decision even when it
    # belongs to no episode. Its one acquisition is still a valid source.
    sample = conn.execute(
        "select s.id,s.captured_epoch,d.verdict,d.reason from scene_event_establishment x "
        "join scene_activity_decisions d on d.id=x.decision_id "
        "join acquired_samples s on s.id=json_extract(d.sample_ids_json,'$[0]') "
        "where x.event_id=? and json_array_length(d.sample_ids_json)=1 "
        "and s.source=? and s.status='complete'", (row["id"], source),
    ).fetchone()
    if not sample or (sample["verdict"] == "supported" and incident_kind(sample["reason"]) != "motion"):
        return None
    return _LiveLook(dict(row), objects, q, capture_session, sample["id"], source, sample["captured_epoch"])


class EventStoreSceneAdmissionMixin(IncidentPriorityEvidenceMixin):
    def _init_scene_admission_schema(self, conn):
        conn.executescript("""
            create table if not exists acquired_sample_episodes (
                sample_id text not null references acquired_samples(id), episode_id text not null references scene_episodes(id),
                primary key(sample_id,episode_id)
            );
            create table if not exists scene_event_establishment (
                event_id integer primary key references events(id) on delete cascade,
                decision_id text not null references scene_activity_decisions(id)
            );
            -- Foreign-key checks on database-retention deletes look this up.
            create index if not exists scene_event_establishment_decision
                on scene_event_establishment(decision_id);
            create table if not exists scene_priority_observations (
                episode_id text not null references scene_episodes(id) on delete cascade,
                observation_id text not null,
                priority_rank integer,
                primary key(episode_id, observation_id)
            ) without rowid;
            create table if not exists scene_episode_priorities (
                episode_id text primary key references scene_episodes(id) on delete cascade,
                priority_rank integer not null check(priority_rank between 0 and 2),
                priority_reason text not null
            );
            create table if not exists scene_zone_alerts (
                episode_id text not null references scene_episodes(id) on delete cascade,
                zone text not null,
                label text not null,
                alert_id text not null unique,
                observed_epoch real not null,
                confirmed_epoch real not null,
                notifications_enabled integer not null,
                published integer not null default 0,
                primary key(episode_id, zone, label)
            );
            -- Supported decisions that rest only on a remembered parked
            -- subject looking different: held until a later look settles them
            -- or their deadline passes (see _settle_provisional_establishments).
            create table if not exists scene_provisional_establishments (
                decision_id text primary key references scene_activity_decisions(id) on delete cascade,
                event_id integer not null references events(id) on delete cascade,
                deadline_epoch real not null
            );
            create index if not exists scene_provisional_establishments_deadline
                on scene_provisional_establishments(deadline_epoch);
            create index if not exists scene_provisional_establishments_event
                on scene_provisional_establishments(event_id);
            create table if not exists scene_context_projection_jobs (
                episode_id text primary key references scene_episodes(id) on delete cascade,
                anchor_event_id integer not null references events(id) on delete cascade,
                context_start real not null, context_end real not null,
                created_at real not null
            );
        """)
        columns = {row[1] for row in conn.execute("pragma table_info(scene_context_projection_jobs)")}
        if "notify" not in columns:
            conn.execute("alter table scene_context_projection_jobs add column notify integer not null default 1")
        # Older sightings have a recorded episode peak but no individual rank.
        # Leave them NULL rather than replaying today's rules on old evidence.
        if "priority_rank" not in {r[1] for r in conn.execute("pragma table_info(scene_priority_observations)")}:
            conn.execute("alter table scene_priority_observations add column priority_rank integer")

    def _preserve_cover_priority(self, conn, row, objects, target):
        """Carry a verified promotion's own rank across the change of frame and box."""
        if "snapshot_priority_rank" in target:
            return
        # Resolve the old geometry before the writer replaces it. Another
        # subject in this event may have earned a different priority.
        index = next(i for i, item in enumerate(objects) if item is target)
        _, candidates, _ = self._scene_candidates(row, objects)
        at = _evidence_epoch(row)
        sources = {observation_identity(row["camera_id"], _event_observation_epoch(item, at), item)
                   for position, item in candidates if position == index}
        if not sources:
            expected = _presentation_sources(row["camera_id"], at, target)
            sources = expected.intersection(
                observation_identity(row["camera_id"], _event_observation_epoch(item, at), item)
                for _, item in candidates)
        if len(sources) != 1:
            return
        rank = conn.execute(
            "select r.priority_rank from scene_event_membership m "
            "join scene_priority_observations r on r.episode_id=m.episode_id "
            "where m.event_id=? and r.observation_id=? and r.priority_rank>=0",
            (row["id"], sources.pop()),
        ).fetchone()
        if rank is not None:
            target["snapshot_priority_rank"] = rank[0]

    def _rejected_priority_sources(self, row, objects):
        """Resolve final detector vetoes back to the raw observations of this pass."""
        def rejected_detection(item):
            if item.get("snapshot_presentation_only"):
                return False
            # Alert settings and a single ineligible frame on a confirmed
            # track are independent of the detector's final decision.
            return item.get("semantic_final_admission") == "rejected" or (
                item.get("incident_eligible") is False and item.get("temporal_consensus") is False
                and "temporal_unconfirmed" in (item.get("incident_ineligible_reasons") or []))

        rejected = {i for i, item in enumerate(objects) if rejected_detection(item)}
        if not rejected:
            return set()
        _, candidates, _ = self._scene_candidates(row, objects)
        at = _evidence_epoch(row)
        vetoes = set()
        for index in rejected:
            vetoes.update(_presentation_sources(row["camera_id"], at, objects[index]))
        # Consensus can relabel an outlier and reject that frame while
        # confirming the same track on another, off-cover frame.
        confirmed = set()
        for item in objects:
            if (item.get("temporal_consensus") is True and item.get("incident_eligible") is True
                    and not item.get("snapshot_presentation_only")):
                confirmed.update(_presentation_sources(row["camera_id"], at, item))
        rejected_tracks, confirmed_tracks = set(), set()
        sources = []
        for index, item in candidates:
            source = observation_identity(row["camera_id"], _event_observation_epoch(item, at), item)
            track = item.get("scene_track_key")
            if index in rejected or source in vetoes:
                vetoes.add(source)
                if track:
                    rejected_tracks.add(track)
            elif source in confirmed and track:
                confirmed_tracks.add(track)
            sources.append((source, track))
        rejected_tracks.difference_update(confirmed_tracks)
        vetoes.update(source for source, track in sources if track in rejected_tracks)
        return vetoes

    def _acquire_event_samples(self, conn, row, objects=None):
        """Compatibility sources also acquire before incident projection."""
        row = dict(row)
        at = _evidence_epoch(row)
        objects, candidates, _ = self._scene_candidates(row, objects)
        groups = {}
        for index, original in candidates:
            item = dict(original)
            captured = _event_observation_epoch(item, at)
            item["captured_at_epoch"] = captured
            if index is not None and item.get("snapshot_visible") is not False:
                item.setdefault("snapshot_path", row.get("snapshot_path") or "")
            groups.setdefault((captured, str(item.get("frame_source") or "legacy")), []).append(item)
        # A successful notice with no retained detections is still a source
        # record. It is not proof of an analyzed empty frame.
        if not groups:
            groups[(at, "event_notice")] = []
        samples = []
        frame_metadata = {}
        # Saved scene_observations samples carry observation_refs instead of
        # copies (scene_sample_refs); from any sample, only identity, time,
        # source, status and metadata are read here.
        for item in objects:
            batches = item.get("samples", []) if item.get("status") == "scene_observations" else []
            for sample in batches:
                metadata = dict(sample.get("metadata") or {})
                source = str(metadata.get("source") or sample.get("source") or "recorded_main")
                frame_metadata[(float(sample["captured_epoch"]), source)] = (sample, metadata)
                groups.setdefault((float(sample["captured_epoch"]), source), [])
        planned = []
        for (captured, source), observations in groups.items():
            batch, metadata = frame_metadata.get((captured, source), ({}, {}))
            sample_id = batch.get("id") or "sample-event-" + _identity([row["id"], captured, source, observations])
            identities = tuple(observation_identity(row["camera_id"], captured, item) for item in observations)
            planned.append((sample_id, captured, source, observations, batch, metadata, identities))
        # An event replays every look it has had. Most are already stored.
        stored = SampleBatch(
            self, conn, [plan[0] for plan in planned], row.get("recording_path") or "",
            {key for *_, identities in planned for key in identities},
        )
        for sample_id, captured, source, observations, batch, metadata, identities in planned:
            # A failed retry must not inherit detections from earlier successful
            # analyses. Retain those separately below without erasing the failure.
            sample = self._acquire_scene_sample(
                conn, sample_id=sample_id, camera_id=row["camera_id"], captured_epoch=captured,
                source=source, status=batch.get("status", "complete"),
                observations=[] if batch.get("status") == "failed" else observations,
                metadata={"legacy_event_id": row["id"], "analysis_unknown": source in {"legacy", "event_notice"}, **metadata},
                recording_path=row.get("recording_path") or "", recording_event_id=row["id"], batch=stored,
            )
            samples.append(sample)
            # Retained events can reference an earlier analysis of this capture
            # while a later analysis contributes more detections. Preserve the
            # original acquisition and append the extra analysis explicitly.
            # This also supports replay of sample IDs persisted by older code.
            retained = set(sample["observation_ids"])
            additional = [item for key, item in zip(identities, observations) if key not in retained]
            if additional:
                variant_id = "sample-analysis-" + _identity([
                    sample_id, analysis_observation_ids(row["camera_id"], captured, additional)])
                variant = self._acquire_scene_sample(
                    conn, sample_id=variant_id, camera_id=row["camera_id"], captured_epoch=captured,
                    source=source, status="complete", observations=additional,
                    metadata={"source":source,"analysis_of_sample_id":sample_id},
                    recording_path=row.get("recording_path") or "", recording_event_id=row["id"], batch=stored,
                )
                samples.append(variant)
        stored.write()
        stale = [sample["id"] for sample in samples if sample.get("stale")]
        with conn.time_phase("acquire_readback_ms", sql_field="acquire_readback_sql_ms"):
            written = {sample["id"]: sample for sample in self._sample_payloads(conn, stale)}
        samples = [{**written[sample["id"]], "created": sample["created"]} if sample.get("stale") else sample
                   for sample in samples]
        # Even an event that never establishes an episode owns its acquisitions.
        self._link_scene_acquisitions(conn, sample_ids=(s["id"] for s in samples), event_id=row["id"])
        return samples

    def _mark_pending_look(self, samples, objects):
        """A coverage state of pending is work still running on this look.

        It is read from the event, not stored on the sample. A finished look
        must not stay pending because an earlier pass recorded the flag.
        A pending batch can omit its samples, as detect_initial() does while
        refinement is still running. That look still covers the samples this
        event acquired, including the synthetic notice for an empty frame.
        An unavailable initial frame has no scene batch at all. The decision
        handler records that with face_evidence_pending, and that marker is
        the same unfinished look.
        """
        pending = set()
        settled = set()
        pending_without_samples = False
        face_pending = any(
            isinstance(item, dict) and item.get("status") == "face_evidence_pending"
            for item in objects or []
        )
        for item in objects or []:
            if not isinstance(item, dict) or item.get("status") != "scene_observations":
                continue
            batch = [sample for sample in item.get("samples") or [] if isinstance(sample, dict)]
            keys = set()
            for sample in batch:
                if sample.get("id"):
                    keys.add(str(sample["id"]))
                metadata = sample.get("metadata") or {}
                source = str(metadata.get("source") or sample.get("source") or "recorded_main")
                try:
                    keys.add((round(float(sample["captured_epoch"]), 6), source))
                except (KeyError, TypeError, ValueError):
                    continue
            if (item.get("coverage") or {}).get("state") == "pending":
                if batch:
                    pending.update(keys)
                else:
                    pending_without_samples = True
            else:
                settled.update(keys)
        if not pending and not pending_without_samples and not face_pending:
            return samples
        marked = []
        for sample in samples:
            if not isinstance(sample, dict):
                marked.append(sample)
                continue
            metadata = sample.get("metadata") or {}
            source = str(metadata.get("source") or sample.get("source") or "")
            try:
                key = (round(float(sample.get("captured_epoch") or 0), 6), source)
            except (TypeError, ValueError):
                key = None
            sample_id = str(sample.get("id") or "")
            named = sample_id in pending or key in pending
            # A pending batch with no sample list, or a face-evidence marker
            # with no batch, still owns this look. Samples an explicit finished
            # batch already identified are left alone.
            covered = (
                (pending_without_samples or face_pending)
                and sample_id not in settled
                and key not in settled
            )
            if named or covered:
                metadata = dict(metadata)
                metadata["look_pending"] = True
                sample = {**sample, "metadata": metadata}
            marked.append(sample)
        return marked

    def _mark_pending_confirmation(self, conn, samples):
        """Copy an open confirmation job onto the samples establishment reads.

        The job table is the pending work. A box that could have been confirmed
        is not, unless a job for that sample is still pending or running.
        """
        ids = [str(sample.get("id")) for sample in samples if isinstance(sample, dict) and sample.get("id")]
        if not ids:
            return samples
        placeholders = ",".join("?" for _ in ids)
        pending = {
            str(row[0])
            for row in conn.execute(
                "select s.sample_id from scene_candidate_seeds s "
                "join scene_candidate_jobs j on j.id=s.candidate_id "
                f"where s.sample_id in ({placeholders}) and j.state in ('pending','running')",
                ids,
            )
        }
        if not pending:
            return samples
        marked = []
        for sample in samples:
            if isinstance(sample, dict) and str(sample.get("id") or "") in pending:
                metadata = dict(sample.get("metadata") or {})
                metadata["confirmation_pending"] = True
                sample = {**sample, "metadata": metadata}
            marked.append(sample)
        return marked

    def _record_scene_zone_alerts(self, conn, row, episode_id, objects, evidence):
        """Freeze alert facts from the detector input that supported this admission."""
        supporting = set(evidence.get("supporting_observation_ids") or [])
        if not supporting or self._zone_alert_rules is None:
            return False
        camera_id = row["camera_id"]
        rules = self._zone_alert_rules(camera_id)
        if not rules:
            return False
        _, candidates, presentation = self._scene_candidates(row, objects)
        at = _evidence_epoch(row)
        eligible = _zone_alert_sources(camera_id, at, candidates, presentation, supporting)
        confirmed = time.time()
        changed = False
        for item, captured in sorted(eligible, key=lambda hit: hit[1]):
            if not _zone_alert_permitted(item):
                continue
            for zone in item.get("zones") or []:
                if isinstance(zone, str) and zone in rules:
                    alert_id = "zone-alert-" + _identity([episode_id, zone, item["label"]])
                    # A reversible episode shares the run's published
                    # facts. Keep independently queued alerts and their
                    # frozen mute settings intact across joins and splits.
                    inserted = conn.execute(f"""
                        insert into scene_zone_alerts
                            (episode_id,zone,label,alert_id,observed_epoch,confirmed_epoch,notifications_enabled)
                        select :episode,:zone,:label,:alert,:observed,:confirmed,:enabled
                        where not exists (
                            {ALERT_RUN_SQL}
                            select 1 from run p cross join scene_zone_alerts a on a.episode_id=p.id
                            where a.zone=:zone and a.label=:label and a.notifications_enabled=:enabled
                        )
                        on conflict(episode_id,zone,label) do nothing
                    """, {"episode": episode_id, "zone": zone, "label": item["label"], "alert": alert_id,
                          "observed": captured, "confirmed": confirmed, "enabled": int(rules[zone])})
                    changed = bool(inserted.rowcount) or changed
        return changed

    def _ordered_scene_samples(self, conn, sample_ids):
        # Batch immutable payloads only. Each projection can change the episode
        # bounds for the next input, even for a repeated sample ID.
        for page in batched(sample_ids, 200):
            with conn.time_phase("sample_load_ms", sql_field="sample_load_sql_ms"):
                loaded = {sample["id"]: sample for sample in self._sample_payloads(conn, page)}
            for key in page:
                sample = loaded.get(str(key)) if key else None
                if sample is not None:
                    yield sample

    def _assess_scene_samples(self, conn, row, objects, qualification, samples):
        at = _epoch(row["created_at"])
        policy = qualification.get("establishment_zone_policy")
        notice = None
        if not qualification.get("scene_discovery") and not qualification.get("scene_confirmation"):
            trigger_source = qualification.get("trigger_source", "camera")
            notice = {"source": trigger_source if trigger_source in {"camera", "speech", "doorbell"} else "motion", "epoch": at}
            # Motion regions place an unexplained notice against the zones
            # even when no motion-correlation policy was recorded.
            notice["features"] = qualification.get("features") if isinstance(qualification.get("features"), dict) else {}
            if isinstance(qualification.get("notice_activity_policy"), dict):
                notice["activity_policy"] = qualification["notice_activity_policy"]
            if isinstance(qualification.get("camera_semantics"), dict):
                notice["camera_semantics"] = qualification["camera_semantics"]
            if isinstance(qualification.get("camera_notice_admission"), dict):
                notice["camera_admission"] = qualification["camera_notice_admission"]

        memory = None
        if callable(getattr(type(self), "scene_context_snapshot", None)):
            memory = self.scene_context_snapshot(conn, str(row.get("camera_id") or ""))
        created = row.get("created_at")
        event_key = created.isoformat() if hasattr(created, "isoformat") else str(created or "")
        samples = self._mark_pending_look(samples, objects)
        samples = self._mark_pending_confirmation(conn, samples)
        assessment = evaluate_scene_establishment(
            samples,
            policy=policy if isinstance(policy, dict) else None,
            notice=notice,
            scene_context_memory=memory,
            event_key=event_key,
            observed_at_epoch=at,
        )
        return assessment, samples, notice

    def _confirm_live_notice(self, conn, row, objects):
        """Join one affirmative camera claim and one existing live observation.

        Run only on initial admission under the event writer. Keep the original
        object event as owner of its observation, presentation and alert facts.
        """
        current = _live_look(conn, row, objects)
        if current is None:
            return
        is_notice = current.source == "event_notice"
        source = "live_fast_path" if is_notice else "event_notice"
        # Context links also attach an unused look to an open episode. Only
        # establishment decisions identify its owner and prior confirmation.
        peers = conn.execute(
            "select e.*,s.id as sample_id from acquired_samples s "
            "cross join scene_decision_samples link on link.sample_id=s.id "
            "cross join scene_event_establishment x on x.decision_id=link.decision_id "
            "cross join events e on e.id=x.event_id and e.camera_id=s.camera_id "
            "where s.camera_id=? and s.captured_epoch between ? and ? and s.source=? and e.evidence_revision=1 "
            "and not exists (select 1 from scene_decision_samples used "
            "join scene_activity_decisions d on d.id=used.decision_id where used.sample_id=s.id "
            "and d.verdict='supported' and d.reason='semantic_camera_notice_confirmed') "
            "order by abs(s.captured_epoch-?),s.id",
            (row["camera_id"], current.epoch - _LIVE_NOTICE_SECONDS, current.epoch + _LIVE_NOTICE_SECONDS,
             source, current.epoch),
        )
        assessments = 0
        for peer in peers:
            other = _live_look(conn, peer, _objects(peer["objects_json"]))
            if other is None or other.sample_id != peer["sample_id"] or other.capture_session != current.capture_session:
                continue
            report, sighting = (current, other) if is_notice else (other, current)
            received = _epoch(report.qualification.get("trigger_received_at_epoch"))
            if (abs(sighting.epoch - received) > _LIVE_NOTICE_SECONDS
                    or report.qualification["establishment_zone_policy"] != sighting.qualification["establishment_zone_policy"]):
                continue
            # Acquisition precedes final attribution and EMA correlation.
            # Count only compatible, eligible observations toward the limit.
            labels = report.qualification["camera_notice_admission"].get("compatible_labels") or ()
            eligible = set()
            for item in sighting.objects:
                if (item.get("alert_eligible") is True and item.get("frame_geometry_trusted") is True
                        and item.get("frame_source") == "live_fast_path"
                        and semantic_label_compatible(item.get("label"), labels)):
                    eligible.update(_presentation_sources(row["camera_id"], sighting.epoch, item))
            if not eligible:
                continue
            if assessments >= 4:
                break
            assessments += 1
            samples = self._sample_payloads(conn, [report.sample_id, sighting.sample_id])
            # The live decision can veto one subject without vetoing another.
            # Keep all boxes as context and apply that veto only to assessment
            # copies. The complete acquisition still goes to the episode.
            candidates = [
                {**sample, "observations": [
                    dict(item) if item["id"] in eligible else
                    {**item, "incident_eligible": False, "incident_ineligible_reasons": ["object_not_incident_eligible"]}
                    for item in sample["observations"]
                ]}
                for sample in samples
            ]
            assessment, _, _ = self._assess_scene_samples(
                conn, report.row, report.objects, report.qualification, candidates,
            )
            if assessment["status"] != "supported" or assessment["reason"] != "semantic_camera_notice_confirmed":
                continue
            supporting = set(assessment["supporting_observation_ids"])
            if not supporting or not supporting <= eligible:
                continue
            assessment["camera_notice_event_id"] = report.row["id"]
            self._scene_ingest(conn, sighting.row, objects=sighting.objects, zone_alert_objects=sighting.objects,
                               live_confirmation=(assessment, samples))
            return

    def _route_confirmation_epoch(self, conn, candidate, proposed):
        """An earlier check must establish activity under its own frozen policy."""
        objects = _objects(candidate["objects_json"])
        saved = next((o for o in objects
                      if "motion_qualification" in o or o.get("status") == "motion_qualification"), None)
        if saved is None:
            # Legacy store callers pass an already verified instant directly.
            return proposed
        qualification = saved.get("motion_qualification")
        if not isinstance(qualification, dict):
            return None
        trigger = _epoch(candidate["created_at"])
        acquired = self._acquire_event_samples(conn, candidate, objects)
        # The acquisition key identifies a box, independent of score and
        # timing quality. A previous analysis of the same box cannot supply
        # those facts for the check being assessed.
        _, candidates, _ = self._scene_candidates(candidate, objects)
        current = {}
        for _, item in candidates:
            at = _event_observation_epoch(item, trigger)
            key = observation_identity(candidate["camera_id"], at, item)
            current[key] = {**item, "id": key, "captured_at_epoch": at}
        # Acquisition retains even failed slots and their extra analyses.
        # Neither those frames nor detections at a nominal seek offset are
        # evidence of an earlier sighting.
        failed = {s["id"] for s in acquired
                  if s["status"] == "failed" or s["metadata"].get("decoder_damage")}
        # A localized arrival references its empty comparison frame. Sample
        # IDs do not encode timing quality, so verify it on this pass too.
        baselines = set()
        if isinstance(qualification.get("establishment_zone_policy"), dict):
            for batch in objects:
                if batch.get("status") != "scene_observations":
                    continue
                for frame in batch.get("samples") or ():
                    metadata = frame.get("metadata") or {}
                    if (frame.get("status") == "complete" and metadata.get("frame_timestamp_exact") is True
                            and not metadata.get("decoder_damage")
                            and not frame.get("observations") and not frame.get("observation_refs")):
                        baselines.add(frame.get("id"))
        samples = []
        for sample in acquired:
            if sample["id"] in failed or sample["metadata"].get("analysis_of_sample_id") in failed:
                continue
            clean = [current[key] for key in sample["observation_ids"] if key in current
                     and not current[key].get("decoder_damage") and current[key].get("frame_timestamp_exact") is True]
            if clean or (sample["id"] in baselines and sample["source"] == "recorded_main"
                         and not sample["observation_ids"]):
                samples.append({**sample, "observations": clean, "observation_ids": [o["id"] for o in clean]})
        if not samples:
            return None
        assessment, samples, _ = self._assess_scene_samples(conn, candidate, objects, qualification, samples)
        if assessment["status"] != "supported":
            return None
        supporting = set(assessment.get("supporting_observation_ids") or ())
        instants = (max(trigger, sample["captured_epoch"]) for sample in samples
                    if supporting.intersection(sample["observation_ids"]))
        return min((at for at in instants if at >= proposed), default=None)

    @staticmethod
    def _activity_regrouping_allowed(conn, owner):
        # An operator or identity link can join subjects across episodes.
        # Reconsider only our own independent, automatic placements.
        return not conn.execute("""
            select 1 from scene_corrections where incident_id=?
                and json_extract(payload_json,'$.operation') not in
                    ('activity_handoff','activity_overlap','establishment_reassessment')
            union all
            select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id
            join scene_identities s on s.event_id=m.event_id
            where p.incident_id=? and s.payload_json!='[]'
            union all
            select 1 from scene_episodes p join scene_objects s on s.episode_id=p.id
            where p.incident_id=? and (s.association_locked or s.label_override is not null) limit 1
        """, (owner, owner, owner)).fetchone()

    def _separate_handoff(self, conn, owner, moving, event_id, notify):
        new_id = "incident-" + uuid.uuid4().hex
        conn.execute("delete from scene_activity_handoffs where episode_id=?", (moving[0],))
        for child in moving[1:]:
            attach_handoff(conn, child, moving[0])
        conn.execute(
            "insert into scene_incidents(id,start_epoch,end_epoch,historical,state) "
            "select ?,start_epoch,end_epoch,historical,state from scene_incidents where id=?", (new_id, owner))
        conn.execute("update scene_episodes set incident_id=? where id in (select value from json_each(?))",
                     (new_id, _json(moving)))
        self._scene_split_subjects(conn, owner, new_id, manual=False)
        conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) values(?,0,?,?)",
                     (new_id, _json({"operation": "activity_handoff", "source_incident_id": owner,
                                     "reassigned": moving, "event_id": event_id}), time.time()))
        now = time.time()
        for key in (owner, new_id):
            self._refresh_scene_establishment(conn, key)
            self._scene_reconcile_lifecycle(conn, key, now)
            self._scene_changed(conn, key, notify=notify)
        return new_id

    def _reassess_handoffs(self, conn, episode, decision, event_id, notify, *, upgrading):
        """An earlier confirmation may change which incidents qualified at a handoff."""
        if episode["boundary_locked"] or self._held_provisional(decision):
            return episode
        end = decision["activity_epoch"]
        start = decision["evidence"].get("start_epoch") or end
        gap = DEFAULT_INCIDENT_GAP_SECONDS
        candidates = conn.execute(f"""
            select p.*, {CAMERA_GROUP} as camera_group from {CAMERA_EPISODES}
            join scene_incidents i on i.id=p.incident_id where p.camera_id=? and p.boundary_locked=0 and p.start_epoch between ? and ?
              and p.last_activity_epoch>=? and i.historical=0 and i.state in ('active','complete') order by p.rowid
        """, (episode["camera_id"], start-gap-MAX_SCENE_EPISODE_SECONDS, end+gap, start-gap))
        episodes = {p["id"]: p for p in candidates}
        if len(episodes) < 2 or episode["id"] not in episodes:
            return episode
        if not upgrading and not any(p["last_activity_epoch"] >= end for p in episodes.values()
                                    if p["id"] != episode["id"]) and episode["last_activity_epoch"] <= end:
            return episode
        groups, corroborated = chronological_groups(conn, episodes, decision, event_id, new_event=not upgrading)
        if episode["id"] not in groups:
            return episode
        # Decide all partitions against the same snapshot before moving
        # anything. The first admitted episode keeps the public incident ID.
        cohorts = {}
        for key, p in episodes.items():
            if key in groups:
                cohorts.setdefault(p["camera_group"], {}).setdefault(groups[key], []).append(key)
        for anchor, partitions in cohorts.items():
            if len(partitions) <= 1:
                continue
            # A long running camera group can outlive its first episode.
            # In that case the established partition still owns the group.
            first = next(iter(partitions.values()))[0]
            owner = episodes[first]["incident_id"]
            retained = groups.get(anchor, owner if owner in partitions else groups[first])
            if not self._activity_regrouping_allowed(conn, owner):
                continue
            for cohort, moving in partitions.items():
                if cohort == retained:
                    continue
                new_id = self._separate_handoff(conn, owner, moving, event_id, notify)
                for key in moving:
                    episodes[key] = dict(episodes[key], incident_id=new_id, camera_group=moving[0])
        episode = episodes[episode["id"]]
        owners = {episodes[key]["incident_id"] for key in groups if groups[key] == groups[episode["id"]]}
        if len(owners) == 2 and corroborated:
            # The new look both corroborates its episode and supplies the
            # missing handoff. Timing alone never joins existing incidents.
            pair = tuple(row[0] for row in conn.execute(
                "select id from scene_incidents where id in (?,?) order by start_epoch,id", tuple(owners)))
            linked = {episodes[key]["camera_group"] for key in groups if groups[key] == groups[episode["id"]]}
            owner = self._join_camera_activity(conn, pair, event_id, time.time(), notify)
            if owner is None:
                return episode
            for key in linked - {episode["camera_group"]}:
                attach_handoff(conn, key, episode["camera_group"])
            episode = dict(episode, incident_id=owner)
        return episode

    @timed_scene_phase("scene_ingest_ms", "scene_ingest_sql_ms")
    def _scene_ingest(self, conn, row, *, historical=False, notify=True, activity=True, force_revision=False,
                      objects=None, zone_alert_objects=None, live_confirmation=None):
        """``objects`` is the decoded ``row["objects_json"]`` when the caller has it; it is only read."""
        from ..scene_activity import evaluate_scene_activity

        row = dict(row)
        objects = _objects(row.get("objects_json")) if objects is None else objects
        qualification = next((o.get("motion_qualification", {}) for o in objects if o.get("status") == "motion_qualification"), {})
        if live_confirmation is not None:
            assessment, samples = live_confirmation
        else:
            sample_ids = qualification.get("scene_sample_ids") or []
            samples = list(self._ordered_scene_samples(conn, sample_ids))
            with conn.time_phase("sample_load_ms", sql_field="sample_load_sql_ms"):
                samples.extend(self._acquire_event_samples(conn, row, objects))
        conn.count_phase_items("loaded_samples_count", len(samples))
        sample_ids = list(dict.fromkeys(s["id"] for s in samples))
        at = _epoch(row["created_at"])
        decision_id = qualification.get("scene_activity_decision_id")
        decision = self._activity_payload(conn.execute("select * from scene_activity_decisions where id=?", (decision_id,)).fetchone()) if decision_id else None
        membership = conn.execute("select p.* from scene_episodes p join scene_event_membership m on m.episode_id=p.id where m.event_id=?", (row["id"],)).fetchone()
        previous_row = conn.execute("select d.* from scene_activity_decisions d join scene_event_establishment x on x.decision_id=d.id where x.event_id=?", (row["id"],)).fetchone()
        previous = self._activity_payload(previous_row) if previous_row else None
        if previous and (decision is None or (previous.get("activity_epoch") or 0) >= (decision.get("activity_epoch") or 0)):
            decision = previous
            decision_id = decision["id"]
        notice = None
        if historical:
            # Historical import keeps the decision recorded with the evidence.
            # Today's zone configuration must not reopen or reject those episodes.
            assessment = evaluate_scene_activity(samples)
            if assessment["status"] != "supported" and not qualification.get("scene_discovery") and not qualification.get("scene_confirmation"):
                assessment = {"status": "supported", "reason": "admitted_camera_notice",
                              "summary": "Historical camera activity; original verification is unavailable.", "activity_epoch": at,
                              "supporting_observation_ids": [], "policy_version": 1,
                              "evidence_kind": "camera_reported", "historical_unverified": True}
            if qualification.get("scene_discovery") and assessment["status"] == "pending":
                assessment.update(status="incomplete", reason="historical_activity_unverified",
                                  summary="Activity could not be established from retained historical observations.")
        elif live_confirmation is None:
            assessment, samples, notice = self._assess_scene_samples(conn, row, objects, qualification, samples)
        # A qualifying object found after motion established the event makes
        # it an object incident, whatever the times of the two looks: motion
        # is often placed before the recorded pass finds who moved.
        kind_upgrade = bool(
            assessment["status"] == "supported" and decision is not None and decision["verdict"] == "supported"
            and incident_kind(str(assessment.get("reason") or ""), assessment) == "object"
            and incident_kind(str(decision.get("reason") or ""), decision.get("evidence")) == "motion"
        )
        # The same motion trigger can be slightly later than the frame it
        # captured. Replaying its motion placement cannot undo independent
        # camera confirmation of that frame. Keep both original clocks.
        repeated_motion = (
            assessment.get("incident_kind") == "motion" and decision is not None
            and decision["evidence"].get("camera_notice_event_id") is not None
        )
        newer_activity = assessment["status"] == "supported" and not repeated_motion and (
            decision is None or decision["verdict"] != "supported" or kind_upgrade
            or (assessment.get("activity_epoch") or 0) > (decision.get("activity_epoch") or 0))
        # A neighboring incident may arrive after this refinement. Preserve both
        # ends of overlapping confirmed sequences, keeping the latest activity's
        # supporting observations and the samples that establish the wider span.
        # Each decision carries only the capture at its start forward. The ones
        # in between stay linked to the event and to their own decisions.
        # Repeating them here made every decision link the whole incident.
        decision_samples = sample_ids
        earlier_start = False
        if (activity and not historical and decision and decision["verdict"] == "supported"
                and assessment["status"] == "supported" and not kind_upgrade
                and not self._held_provisional(decision) and not assessment.get("provisional")):
            old_start = decision["evidence"].get("start_epoch") or decision["activity_epoch"]
            new_start = assessment.get("start_epoch") or assessment["activity_epoch"]
            earlier_start = new_start < old_start
            if earlier_start and old_start <= assessment["activity_epoch"] <= decision["activity_epoch"]:
                if assessment["activity_epoch"] < decision["activity_epoch"]:
                    assessment = dict(decision["evidence"], start_epoch=new_start)
                newer_activity = True
                decision_samples = sorted(set(sample_ids + decision["sample_ids"]))
            elif newer_activity and old_start < new_start <= decision["activity_epoch"]:
                assessment = dict(assessment, start_epoch=old_start)
                # One moment can hold several captures, such as another model's
                # or a read that failed. A failed one is evidence of nothing.
                captures = conn.execute(
                    "select id,captured_epoch from acquired_samples "
                    "where status='complete' and id in (select value from json_each(?)) "
                    "order by abs(captured_epoch-?),captured_epoch", (_json(decision["sample_ids"]), old_start),
                ).fetchall()
                decision_samples = sorted({*sample_ids, *(
                    row["id"] for row in captures if row["captured_epoch"] == captures[0]["captured_epoch"])})
        # A provisional decision still waiting for a clearer look, and one a
        # clearer look already withdrew. The same shaky look again does not
        # bring a withdrawn decision back: only support beyond its hold does.
        # On first ingest the held decision may be the qualification's own.
        held_source = previous if previous is not None else decision
        held = None if historical or not activity else self._held_provisional(held_source)
        withdrawn = (decision or {}).get("evidence", {}).get("provisional") if (
            decision is not None and decision["verdict"] != "supported"
            and decision.get("reason") == PARKED_DOUBLE_CHECK_WITHDRAWN) else None
        provisional = assessment.get("provisional") if isinstance(assessment.get("provisional"), dict) else None
        # A look at the subject leaving, seen in this pass's own frames.
        departed = provisional is not None and provisional.get("resolution") == "confirmed"
        if held is None and provisional is not None and not departed and decision is not None and decision["verdict"] == "supported":
            # A shaky look never replaces a decision already established
            # without one (nor one already confirmed); it adds no activity.
            newer_activity = False
        if held is not None:
            if isinstance(assessment.get("provisional"), dict):
                # More shaky looks at the same parked subject settle the held
                # decision below; they do not restart its hold.
                newer_activity = False
            elif assessment["status"] == "supported":
                # Real activity replaces the hold at once.
                newer_activity = True
            if not newer_activity:
                # The held decision stays the event's decision until settled.
                decision = held_source
        if newer_activity and isinstance(withdrawn, dict) and provisional is not None and not departed:
            try:
                ended = float(withdrawn["support_epoch"]) + float(withdrawn["hold_seconds"])
                newer_activity = float(assessment["provisional"]["support_epoch"]) > ended
            except (KeyError, TypeError, ValueError):
                pass
        # Speech waits while refinement runs. A finished pass, including one
        # that attributes the speech to an ignored person, replaces that wait.
        # A supported decision is never replaced by a later rejection.
        speech_finished = (
            isinstance(notice, dict)
            and notice.get("source") == "speech"
            and decision is not None
            and decision.get("verdict") == "pending"
            and assessment["status"] in {"supported", "unsupported"}
        )
        if decision is None or ((newer_activity or speech_finished) and activity and not historical):
            decision_id = "activity-event-" + _identity([row["id"], assessment, decision_samples])
            decision = self._record_scene_activity_decision(
                conn, decision_id=decision_id, sample_ids=decision_samples, verdict=assessment["status"],
                activity_epoch=assessment.get("activity_epoch"), reason=assessment["reason"],
                policy_version=assessment.get("policy_version", 1), evidence=assessment,
            )
        elif held is not None:
            # A later pass of the same event: settle the held decision from
            # the frames after its support. This is the one case where a
            # supported decision is replaced by a rejection.
            # This pass's own frames may already show the subject leaving.
            outcome = "confirm" if departed else resolve_provisional_support(held, samples)
            if outcome == "withdraw":
                evidence = withdrawn_provisional_result(decision["evidence"], held)
                decision = self._record_scene_activity_decision(
                    conn, decision_id="activity-event-" + _identity([row["id"], evidence, sample_ids]),
                    sample_ids=sample_ids, verdict="unsupported", activity_epoch=None,
                    reason=PARKED_DOUBLE_CHECK_WITHDRAWN, policy_version=decision["policy_version"], evidence=evidence,
                )
            elif outcome == "confirm":
                decision = self._confirm_provisional(conn, decision, resolved_by="later_pass")
        decision_id = decision["id"]
        if not historical:
            self._track_provisional(conn, row["id"], decision)
        if decision["camera_id"] != row["camera_id"]:
            raise ValueError("activity decision belongs to another camera")
        candidate = None
        if qualification.get("scene_candidate_id") and membership is None and not historical:
            candidate = self.assert_scene_candidate_lease(conn, qualification["scene_candidate_id"],
                lease_owner=qualification["scene_candidate_lease_owner"], lease_token=qualification["scene_candidate_lease_token"])
        supported = decision["verdict"] == "supported"
        if not supported and previous is not None and previous["verdict"] == "supported":
            self._release_route_admission(conn, row["id"])
        if membership is None and not supported:
            # Existing raw event links may exist from older deployments; they
            # remain queryable acquisitions without manufacturing an episode.
            # Observations that fall inside an already-open episode stay in that
            # scene, but ineligible activity does not move its activity clock.
            conn.execute("insert into scene_event_establishment values(?,?) on conflict(event_id) do update set decision_id=excluded.decision_id", (row["id"], decision_id))
            self._attach_open_episode_context(conn, row, samples)
            return None
        if supported:
            prior = conn.execute("select * from scene_activity_admissions where decision_id=?", (decision_id,)).fetchone()
            if prior and prior["event_id"] != row["id"]:
                raise ValueError("activity decision already has an event")
        previous_revision = conn.execute("select revision from scene_incidents where id=?", (membership["incident_id"],)).fetchone()[0] if membership else 0
        incident_id = self._scene_project(
            conn, row, historical=historical, notify=False, activity=supported and activity,
            activity_epoch=decision.get("activity_epoch") if supported and activity else None,
            force_revision=force_revision, defer_alerts=force_revision, objects=objects,
            evidence_notify=notify, decision=decision if supported and activity and not historical else None,
        )
        alerts_pending = force_revision
        episode = conn.execute("select p.* from scene_episodes p join scene_event_membership m on m.episode_id=p.id where m.event_id=?", (row["id"],)).fetchone()
        conn.execute("insert into scene_event_establishment values(?,?) on conflict(event_id) do update set decision_id=excluded.decision_id", (row["id"], decision_id))
        priority_changed = False
        if supported:
            self._admit_scene_activity(conn, decision_id=decision_id, event_id=row["id"], episode_id=episode["id"])
            if not historical and activity and (prior is None or held is not None):
                detector_objects = zone_alert_objects if zone_alert_objects is not None else objects
                priority_changed = record_priority(
                    conn, episode["id"], decision, self._rejected_priority_sources(row, detector_objects))
            if candidate:
                conn.execute("insert into scene_candidate_admissions values(?,?,?,?)",
                             (candidate["id"],candidate["lease_generation"],decision_id,row["id"]))
                conn.execute("update scene_candidate_jobs set decision_id=? where id=?", (decision_id,candidate["id"]))
        self._link_scene_acquisitions(conn, sample_ids=sample_ids, event_id=row["id"])
        # The complete bounded scene joins the episode, regardless of whether
        # these observations helped establish it or qualify for an alert.
        context_start = min(episode["start_epoch"], min(s["captured_epoch"] for s in samples))
        context_end = max(episode["end_epoch"], max(s["captured_epoch"] for s in samples))
        with conn.time_phase("sample_load_ms", sql_field="sample_load_sql_ms"):
            ids = [key for key, in packed_rows(
                conn, "id",
                "acquired_samples s where s.camera_id=? and s.captured_epoch>=? and s.captured_epoch<=? "
                "and not exists(select 1 from acquired_sample_episodes a where a.sample_id=s.id and a.episode_id=?) "
                "order by s.captured_epoch,s.id limit 200", (row["camera_id"],context_start,context_end,episode["id"]),
            )]
            # This event's own looks are already in memory.
            loaded = {sample["id"]: sample for sample in samples}
            loaded.update((sample["id"], sample) for sample in self._sample_payloads(
                conn, [key for key in ids if key not in loaded]))
            context_samples = [loaded[key] for key in ids]
        conn.count_phase_items("loaded_samples_count", len(context_samples))
        if ids:
            if self._project_acquired_context(conn, episode, row, context_samples, notify=notify):
                alerts_pending = False
        if len(ids) == 200:
            conn.execute(
                "insert into scene_context_projection_jobs "
                "(episode_id,anchor_event_id,context_start,context_end,created_at,notify) "
                "values(?,?,?,?,?,?) "
                "on conflict(episode_id) do update set "
                "context_start=min(context_start,excluded.context_start),"
                "context_end=max(context_end,excluded.context_end),"
                "anchor_event_id=excluded.anchor_event_id,"
                "notify=max(notify,excluded.notify)",
                (episode["id"], row["id"], context_start, context_end, time.time(), int(notify)),
            )
        if alerts_pending:
            self._scene_refresh_alerts(conn, row["id"])
        if supported and activity and not historical and (membership is None or kind_upgrade or earlier_start):
            episode = self._reassess_handoffs(conn, episode, decision, row["id"], notify, upgrading=membership is not None)
            incident_id = episode["incident_id"]
        zone_alerts_added = False
        if zone_alert_objects and supported and activity and notify and not historical and not qualification.get("historical"):
            evidence = assessment if assessment["status"] == "supported" else decision["evidence"]
            zone_alerts_added = self._record_scene_zone_alerts(conn, row, episode["id"], zone_alert_objects, evidence)
        state_before = conn.execute("select state from scene_incidents where id=?", (incident_id,)).fetchone()
        self._refresh_scene_establishment(conn, incident_id)
        if (
            isinstance(withdrawn, dict) and state_before is not None and state_before[0] == "unconfirmed"
            and supported and activity and not historical
            and (decision.get("activity_epoch") or 0) >= time.time() - 45
        ):
            # Fresh activity re-established an incident only the double-check
            # had made unconfirmed (it was held, never published): it is
            # ongoing, as _scene_project reopens a settled one. Other
            # unconfirmed incidents are restored only to complete.
            conn.execute("update scene_incidents set state='active',historical=0 where id=? and state='complete'",
                         (incident_id,))
        if decision["verdict"] != "supported" and decision.get("reason") == PARKED_DOUBLE_CHECK_WITHDRAWN:
            # Nothing else established the incident: the alerts the shaky look
            # recorded were never sent and must not be sent with later activity.
            state = conn.execute("select state from scene_incidents where id=?", (incident_id,)).fetchone()
            if state is not None and state[0] == "unconfirmed":
                conn.execute(
                    "delete from scene_zone_alerts where published=0 and episode_id in "
                    "(select id from scene_episodes where incident_id=?)", (incident_id,))
        revision = conn.execute("select revision from scene_incidents where id=?", (incident_id,)).fetchone()[0]
        if (live_confirmation is not None and kind_upgrade) or priority_changed or zone_alerts_added or revision != previous_revision:
            self._scene_changed(conn, incident_id, notify=notify and supported)
        if supported and activity and not historical:
            if prior is None or held is not None:
                return self._reconcile_activity_overlap(conn, episode, decision, row["id"], time.time(), notify)
            # Refinement may reveal an earlier start without advancing the
            # activity clock. Check that sequence without replacing the latest decision.
            if earlier_start:
                earlier = dict(decision, evidence=assessment, activity_epoch=assessment["activity_epoch"])
                return self._reconcile_activity_overlap(conn, episode, earlier, row["id"], time.time(), notify)
        return incident_id

    def _reconcile_activity_overlap(self, conn, episode, decision, event_id, now, notify):
        pair = _overlapping_activity(conn, episode, decision)
        if not pair:
            return episode["incident_id"]
        return self._join_camera_activity(conn, pair, event_id, now, notify) or episode["incident_id"]

    def _join_camera_activity(self, conn, pair, event_id, now, notify):
        # A protected handoff cannot be detached. An overlap with one
        # member must not move the entire edited incident instead.
        if not all(self._activity_regrouping_allowed(conn, owner) for owner in pair):
            return None
        incident_id, source = pair
        self._connect_scene_incidents(conn, incident_id, source)
        # Keep the episodes and their existing clocks. Late processing must
        # never grant another 45 seconds to activity that already expired.
        self._scene_reconcile_lifecycle(conn, incident_id, now)
        conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) values(?,0,?,?)",
                     (incident_id, _json({"operation": "activity_overlap", "source_incident_id": source,
                                          "event_id": event_id}), now))
        self._scene_changed(conn, incident_id, notify=notify)
        return incident_id

    def project_pending_scene_context(self) -> int:
        """Project one durable context page without monopolizing the DB lock."""
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            job = conn.execute(
                "select * from scene_context_projection_jobs order by created_at,episode_id limit 1"
            ).fetchone()
            if job is None:
                return 0
            episode = conn.execute(
                "select * from scene_episodes where id=?", (job["episode_id"],),
            ).fetchone()
            anchor = conn.execute(
                "select * from events where id=?", (job["anchor_event_id"],),
            ).fetchone()
            if episode is None or anchor is None:
                conn.execute(
                    "delete from scene_context_projection_jobs where episode_id=?",
                    (job["episode_id"],),
                )
                return 0
            ids = conn.execute(
                "select s.id from acquired_samples s where s.camera_id=? "
                "and s.captured_epoch>=? and s.captured_epoch<=? and not exists("
                "select 1 from acquired_sample_episodes a where a.sample_id=s.id and a.episode_id=?) "
                "order by s.captured_epoch,s.id limit 200",
                (episode["camera_id"], job["context_start"], job["context_end"], episode["id"]),
            ).fetchall()
            before = int(conn.execute(
                "select revision from scene_incidents where id=?", (episode["incident_id"],),
            ).fetchone()[0])
            if ids:
                self._project_acquired_context(
                    conn, episode, anchor,
                    self._sample_payloads(conn, [row[0] for row in ids]),
                    notify=bool(job["notify"]),
                )
            if len(ids) < 200:
                conn.execute(
                    "delete from scene_context_projection_jobs where episode_id=?",
                    (episode["id"],),
                )
            self._refresh_scene_establishment(conn, episode["incident_id"])
            after = int(conn.execute(
                "select revision from scene_incidents where id=?", (episode["incident_id"],),
            ).fetchone()[0])
            if after != before:
                self._scene_changed(conn, episode["incident_id"], notify=bool(job["notify"]))
            return len(ids)

    def _project_acquired_context(self, conn, episode, anchor, samples, *, notify=True):
        evidence = []
        identifiers = _json([sample["id"] for sample in samples])
        joined = {row[0] for row in conn.execute(
            "select sample_id from acquired_sample_episodes "
            "where episode_id=? and sample_id in (select value from json_each(?))", (episode["id"], identifiers))}
        # Keep the first of a repeated sample, in input order.
        samples = list({sample["id"]: sample for sample in samples if sample["id"] not in joined}.values())
        if not samples:
            return False
        insert_rows(conn, "insert into acquired_sample_episodes", [(sample["id"], episode["id"]) for sample in samples])
        self._link_scene_acquisitions(conn, sample_ids=(s["id"] for s in samples), event_id=anchor["id"])
        for sample in samples:
            for observation in sample["observations"]:
                # Capture clocks may retain more precision than a detector's
                # timestamp. Source identity belongs to the retained observation;
                # projection must not replace that timestamp with the sample's.
                evidence.append({**observation, "captured_at_epoch": observation.get("captured_at_epoch",
                                 observation.get("frame_captured_at_epoch", sample["captured_epoch"])),
                                 "image": sample.get("metadata", {}).get("image")})
        if evidence:
            self._scene_project(conn, anchor, activity=False, notify=False, target_episode_id=episode["id"], context_only=True,
                                evidence_notify=notify, objects=[{"status": "scene_observations", "observations": evidence}])
        return bool(evidence)

    @staticmethod
    def _context_runs(conn, samples, *, include_locked, camera_id=""):
        """Yield consecutive samples of the same episodes, with each episode's anchor event.

        Projecting a run together reads and settles its episode once. The
        caller projects each run before the next lookup: evidence older than
        an episode moves that episode's start, which can admit the next sample.
        """
        anchors = {}
        keys, episodes, members = [], [], []

        def run():
            for episode in episodes:
                if episode["id"] not in anchors:
                    # Membership and the anchor's source media stay fixed for this transaction.
                    anchors[episode["id"]] = conn.execute(
                        "select e.id,e.camera_id,e.created_at,e.recording_path,e.snapshot_path,e.snapshot_size_bytes "
                        "from scene_event_membership m join events e on e.id=m.event_id "
                        "where m.episode_id=? order by m.event_id limit 1", (episode["id"],),
                    ).fetchone()
                if anchors[episode["id"]]:
                    yield episode, anchors[episode["id"]], members

        for sample in samples:
            captured = sample.get("captured_epoch")
            if captured is None:
                continue
            found = _context_episodes(conn, sample.get("camera_id") or camera_id, captured, include_locked=include_locked)
            if members and [episode["id"] for episode in found] != keys:
                yield from run()
                members = []
            if not found:
                continue
            keys, episodes = [episode["id"] for episode in found], found
            members.append(sample)
            start = max(episode["start_epoch"] for episode in found)
            if any(_event_observation_epoch(item, captured) < start for item in sample.get("observations", ())):
                yield from run()
                members = []
        if members:
            yield from run()

    def _attach_open_episode_context(self, conn, row, samples):
        """Keep in-window observations without prolonging the episode."""
        for episode, anchor, members in self._context_runs(
            conn, samples, include_locked=False, camera_id=row["camera_id"],
        ):
            self._project_acquired_context(conn, episode, anchor, members)

    def associate_scene_samples(self, sample_ids):
        """Attach context to existing bounds; never create or extend activity."""
        updates = {}
        with self._lock, self._connect() as conn:
            conn.profile_lookup("association_lookup", phases=SCENE_PROFILE_FIELDS)
            conn.execute("begin immediate")
            samples = list(self._ordered_scene_samples(conn, sample_ids))
            conn.count_phase_items("loaded_samples_count", len(samples))
            for episode, anchor, members in self._context_runs(conn, samples, include_locked=True):
                revision = "select revision from scene_incidents where id=?"
                before = conn.execute(revision, (episode["incident_id"],)).fetchone()[0]
                self._project_acquired_context(conn, episode, anchor, members)
                after = conn.execute(revision, (episode["incident_id"],)).fetchone()[0]
                if after != before:
                    updates[episode["incident_id"]] = {
                        "incident_id": episode["incident_id"], "revision": after,
                        "event_id": anchor["id"], "camera_id": episode["camera_id"],
                    }
        return list(updates.values())

    @staticmethod
    def _held_provisional(decision):
        """The provisional part of a supported decision still waiting to be settled."""
        if decision is None or decision.get("verdict") != "supported":
            return None
        provisional = (decision.get("evidence") or {}).get("provisional")
        if isinstance(provisional, dict) and not provisional.get("resolution"):
            return provisional
        return None

    def _track_provisional(self, conn, event_id, decision):
        """Keep the held-decision index in step with the event's current decision."""
        conn.execute("delete from scene_provisional_establishments where event_id=?", (event_id,))
        held = self._held_provisional(decision)
        if held is not None:
            conn.execute(
                "insert or replace into scene_provisional_establishments(decision_id,event_id,deadline_epoch) values(?,?,?)",
                (decision["id"], event_id, float(held.get("deadline_epoch") or 0.0)),
            )

    def _confirm_provisional(self, conn, decision, *, resolved_by):
        """The held decision stands: no clearer look showed the subject still in its place."""
        evidence = dict(decision.get("evidence") or {})
        evidence["provisional"] = {**(evidence.get("provisional") or {}), "resolution": "confirmed", "resolved_by": resolved_by}
        conn.execute("update scene_activity_decisions set evidence_json=? where id=?", (_json(evidence), decision["id"]))
        conn.execute("delete from scene_provisional_establishments where decision_id=?", (decision["id"],))
        return self._activity_payload(conn.execute("select * from scene_activity_decisions where id=?", (decision["id"],)).fetchone())

    def _settle_provisional_establishments(self, conn, now):
        """Confirm held decisions whose deadline passed with no clearer look.

        Their incidents were kept from publishing (_scene_establishment_held);
        a new revision lets them notify now.
        """
        rows = conn.execute(
            "select decision_id, event_id from scene_provisional_establishments where deadline_epoch<=? order by deadline_epoch",
            (now,),
        ).fetchall()
        for decision_id, event_id in rows:
            decision = self._activity_payload(
                conn.execute("select * from scene_activity_decisions where id=?", (decision_id,)).fetchone())
            if decision is None:
                conn.execute("delete from scene_provisional_establishments where decision_id=?", (decision_id,))
                continue
            decision = self._confirm_provisional(conn, decision, resolved_by="deadline")
            episode = conn.execute(
                "select p.* from scene_event_membership m join scene_episodes p on p.id=m.episode_id "
                "where m.event_id=?", (event_id,)).fetchone()
            if episode is not None:
                self._scene_changed(conn, episode["incident_id"], notify=True)
                self._reconcile_activity_overlap(conn, episode, decision, event_id, now, notify=True)
        return len(rows)

    @staticmethod
    def _scene_establishment_held(conn, incident_id):
        """An incident established only by decisions still waiting for a clearer look."""
        return conn.execute(
            "select 1 from scene_provisional_establishments v "
            "join scene_event_membership m on m.event_id=v.event_id "
            "join scene_episodes p on p.id=m.episode_id where p.incident_id=? "
            "and not exists(select 1 from scene_event_establishment x "
            "join scene_event_membership m2 on m2.event_id=x.event_id "
            "join scene_episodes p2 on p2.id=m2.episode_id "
            "join scene_activity_decisions d on d.id=x.decision_id "
            "where p2.incident_id=? and d.verdict='supported' "
            "and not exists(select 1 from scene_provisional_establishments w where w.decision_id=d.id)) limit 1",
            (incident_id, incident_id),
        ).fetchone() is not None

    def _refresh_scene_establishment(self, conn, incident_id):
        supported = conn.execute("select 1 from scene_event_establishment x join scene_event_membership m on m.event_id=x.event_id "
                                 "join scene_episodes p on p.id=m.episode_id join scene_activity_decisions d on d.id=x.decision_id "
                                 "where p.incident_id=? and d.verdict='supported' limit 1", (incident_id,)).fetchone()
        if not supported:
            legacy_notice = conn.execute("select 1 from events e join scene_event_membership m on m.event_id=e.id join scene_episodes p on p.id=m.episode_id "
                "where p.incident_id=? and e.topic!='scene/discovery' and not exists(select 1 from scene_event_establishment x where x.event_id=e.id) limit 1", (incident_id,)).fetchone()
            if legacy_notice:
                return
            before = conn.execute("select state,revision from scene_incidents where id=?", (incident_id,)).fetchone()
            conn.execute("update scene_incidents set state='unconfirmed' where id=?", (incident_id,))
            conn.execute("delete from scene_notification_outbox where incident_id=?", (incident_id,))
            if before and before["state"] != "unconfirmed":
                conn.execute("insert into scene_corrections(incident_id,revision,payload_json,created_at) values(?,?,?,?)",
                    (incident_id,before["revision"]+1,_json({"operation":"establishment_reassessment", "previous_state":before["state"], "state":"unconfirmed", "policy_version":1}),time.time()))
                self._release_scene_facets(conn, incident_id)
        else:
            restored = conn.execute(
                "update scene_incidents set state='complete' where id=? and state='unconfirmed'",
                (incident_id,),
            ).rowcount
            if restored:
                self._retain_scene_facets(conn, incident_id)

    def _scene_establishment_payload(self, row):
        if row is None:
            return {"status": "unverified", "reason": "legacy_evidence", "summary": "Historical evidence; activity verification is unavailable.", "supporting_observation_ids": []}
        decision = self._activity_payload(row); evidence = decision["evidence"]
        return {"status": "unverified" if evidence.get("historical_unverified") else {"supported":"established", "unsupported":"not_established", "pending":"unverified", "incomplete":"incomplete"}[decision["verdict"]],
                "reason": decision["reason"], "summary": evidence.get("summary") or "Activity was not established from these observations.",
                "supporting_observation_ids": evidence.get("supporting_observation_ids", []), "policy_version": decision["policy_version"],
                "zone_interpretation": evidence.get("zone_interpretation"),
                "physical_evidence": evidence.get("physical_evidence")}

    def _scene_establishment(self, conn, incident_id):
        row = conn.execute("select d.* from scene_activity_decisions d join scene_event_establishment x on x.decision_id=d.id "
                           "join scene_event_membership m on m.event_id=x.event_id join scene_episodes p on p.id=m.episode_id "
                           "where p.incident_id=? order by (d.verdict='supported') desc,d.created_at limit 1", (incident_id,)).fetchone()
        return self._scene_establishment_payload(row)
