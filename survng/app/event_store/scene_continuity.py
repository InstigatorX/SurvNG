"""Group confirmed camera activities using the evidence and policy of each look."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from itertools import groupby
from sqlite3 import Row

from ..incident_utils import DEFAULT_INCIDENT_GAP_SECONDS
from ..scene_context_memory import normalized_box


HANDOFF_SECONDS = 10.0

# Every handoff references the group's original camera episode directly.
# A manual boundary immediately disables the link, including existing rows.
CAMERA_EPISODES = """
    scene_episodes p
    left join scene_activity_handoffs h on h.episode_id=p.id and p.boundary_locked=0
    left join scene_episodes anchor on anchor.id=h.anchor_id and anchor.boundary_locked=0
        and anchor.incident_id=p.incident_id and anchor.camera_id=p.camera_id
"""
CAMERA_GROUP = "coalesce(anchor.id,p.id)"
CAMERA_RUN_SQL = f"""
    with members as (
        select p.*, {CAMERA_GROUP} as camera_group
        from {CAMERA_EPISODES}
        where p.incident_id=(select incident_id from scene_episodes where id=:episode)
    ), run as (
        select * from members
        where camera_group=(select camera_group from members where id=:episode)
    )
"""


def attach_handoff(conn, episode_id, anchor_id):
    """Attach an independent episode and any of its existing handoffs to one camera run."""
    conn.execute("update scene_activity_handoffs set anchor_id=? where anchor_id=?", (anchor_id, episode_id))
    conn.execute("insert into scene_activity_handoffs(episode_id,anchor_id) values(?,?) "
                 "on conflict(episode_id) do update set anchor_id=excluded.anchor_id", (episode_id, anchor_id))


def _zones(item):
    return {name for name, behavior in zip(item.get("zones") or (), item.get("behaviors") or ())
            if behavior == "incident" and name}


@dataclass(frozen=True)
class _Footprint:
    """Envelope of one track's supporting boxes on the camera's recorded stream."""
    left: float
    top: float
    right: float
    bottom: float
    width: float
    height: float
    latest: float

    def apart(self, other, *, simultaneous):
        # A class change can happen beside the original object. Allow a
        # whole object of clearance along either axis for a nearby handoff.
        x_gap = max(self.left - other.right, other.left - self.right)
        y_gap = max(self.top - other.bottom, other.top - self.bottom)
        if simultaneous:
            return x_gap > 0 or y_gap > 0
        return x_gap > max(self.width, other.width) or y_gap > max(self.height, other.height)


def _footprint(support, observations):
    boxes = []
    times = []
    for key in support:
        _, _, captured, payload = observations[key]
        # The source sample linked to this decision determines timing and damage.
        if (captured is None or payload.get("frame_source") != "recorded_main"
                or payload.get("frame_geometry_trusted") is False):
            return None
        box = normalized_box(payload)
        if not box or min(box) < 0 or max(box) > 1:
            return None
        boxes.append(box)
        times.append(captured)
    return _Footprint(min(b[0] for b in boxes), min(b[1] for b in boxes),
                      max(b[2] for b in boxes), max(b[3] for b in boxes),
                      max(b[2] - b[0] for b in boxes), max(b[3] - b[1] for b in boxes), max(times))


@dataclass(frozen=True)
class _Activity:
    episode: str
    event: int | None
    incident: str
    start: float
    end: float
    subjects: set[tuple[str, str | None]]
    regions: set[str]
    legacy: bool
    single_track: bool
    footprint: _Footprint | None

    def conflicts(self, other):
        # Time alone is not enough. Require two trusted, spatially disjoint
        # single-track sightings at the same recorded capture instant.
        return (self.footprint is not None and other.footprint is not None
                and self.footprint.latest == other.footprint.latest
                and self.footprint.apart(other.footprint, simultaneous=True)
                and self.corroborates(other))

    def distant_handoff(self, other):
        # A subject can cross the frame during an occlusion. Only question
        # a weak link that depends on a shared zone across a class change.
        return (self.footprint is not None and other.footprint is not None
                and self.footprint.apart(other.footprint, simultaneous=False)
                and all(zone and previous_zone and label != previous_label
                        for label, zone in self.subjects for previous_label, previous_zone in other.subjects))

    def corroborates(self, other):
        return bool(self.subjects & other.subjects) or (self.legacy and other.legacy)

    def allows_handoff(self, other):
        # Keep the timing fallback for missing evidence. A known change
        # in both class and zone is evidence against that fallback.
        if not self.subjects or not other.subjects:
            return True
        return any(not zone or not previous_zone or label == previous_label or zone == previous_zone
                   for label, zone in self.subjects for previous_label, previous_zone in other.subjects)

    def shares_motion(self, other):
        return bool(self.regions & (other.regions | {zone for _, zone in other.subjects})
                    or other.regions & {zone for _, zone in self.subjects})


def _activity(episode, event, incident, end, evidence, observations):
    """Match each supporting class to its own recorded zones, never the whole scene."""
    spatial = evidence.get("zone_interpretation") or {}
    support = evidence.get("supporting_observation_ids") or ()
    by_id = {item["observation_id"]: _zones(item) for item in spatial.get("observations") or ()
             if item.get("establishment_eligible") and item.get("observation_id")}
    subjects = {(observations[key][0], zone) for key in support if key in observations
                for zone in by_id.get(key) or (None,)}
    # Track keys identify observations within this analysis only. Two
    # people with the same label and zone are not one witness for a join.
    single_track = bool(subjects) and all(key in observations for key in support) and len({
        observations[key][1] or key for key in support
    }) == 1
    regions = set()
    if not support and spatial.get("motion_alignment_reliable"):
        regions = {zone for region in spatial.get("motion_regions") or ()
                   if region.get("establishment_eligible") for zone in _zones(region)}
    legacy = evidence.get("reason") == "admitted_camera_notice" and evidence.get("policy_version") == 1
    return _Activity(episode, event, incident, evidence.get("start_epoch") or end, end,
                     subjects, regions, legacy, single_track, _footprint(support, observations) if single_track else None)


def _activities(conn, episodes, camera, first, last, *, extra=None):
    """Load a bounded window and resolve its immutable observation IDs in one batch."""
    rows = conn.execute("""
        select d.id,m.episode_id,m.event_id,d.activity_epoch,d.evidence_json
        from json_each(:episodes) ids
        cross join scene_event_membership m on m.episode_id=ids.value
        cross join scene_event_establishment e on e.event_id=m.event_id
        cross join scene_activity_decisions d on d.id=e.decision_id
        where d.verdict='supported' and d.activity_epoch>=:first
          and (d.activity_epoch<=:last or json_extract(d.evidence_json,'$.start_epoch')<=:last)
          and not exists(select 1 from scene_provisional_establishments v where v.decision_id=d.id)
        order by d.activity_epoch,d.id
    """, {"episodes": json.dumps(list(episodes)), "first": first, "last": last})
    records = [(decision, key, event, episodes[key]["incident_id"], epoch, json.loads(payload))
               for decision, key, event, epoch, payload in rows]
    if extra:
        records.append((extra["id"], "", None, "", extra["activity_epoch"], extra["evidence"]))
    keys = {(decision, key) for decision, *_, item in records for key in item.get("supporting_observation_ids") or ()}
    # Track keys belong to one analysis, and presentation labels can change.
    observations = {}
    if keys:
        # Timing belongs to the source sample. A separate analysis of the
        # same box cannot lend (or revoke) precision for this decision.
        for decision, key, captured, raw in conn.execute("""
            select json_extract(ids.value,'$[0]'),a.id,case when (
                select min(case when s.status='complete' and s.source='recorded_main'
                                     and json_type(s.metadata_json,'$.frame_timestamp_exact')='true'
                                     and not coalesce(json_extract(s.metadata_json,'$.decoder_damage'),0)
                                then 1 else 0 end)
                from acquired_sample_observations link
                cross join scene_decision_samples d on d.sample_id=link.sample_id
                    and d.decision_id=json_extract(ids.value,'$[0]')
                cross join acquired_samples s on s.id=link.sample_id
                where link.observation_id=a.id
            ) then a.captured_epoch end, a.payload_json
            from json_each(?) ids
            cross join acquired_observations a where a.id=json_extract(ids.value,'$[1]') and a.camera_id=?
        """, (json.dumps(list(keys)), camera)):
            payload = json.loads(raw)
            label = payload.get("label")
            if label:
                observations.setdefault(decision, {})[key] = (
                    str(label).strip().casefold(), payload.get("scene_track_key"), captured, payload)
    return [_activity(*record, observations.get(decision, {})) for decision, *record in records]


def _bridge(current, close):
    """A late, single-subject look can explain two different adjacent changes."""
    if len(close) < 2 or len(current.subjects) != 1 or not current.single_track:
        return None
    # Repeated confirmations of the same episode and class/zone are one
    # alternative. A second episode, ambiguous track or time tie abstains.
    sides = {}
    for look in close:
        if len(look.subjects) != 1 or not look.single_track or look.end == current.end:
            return None
        prior = sides.setdefault(look.end < current.end, look)
        if prior.episode != look.episode or prior.subjects != look.subjects:
            return None
    before, after = sides.get(True), sides.get(False)
    if not before or not after or before.incident == after.incident:
        return None
    (label, zone), = current.subjects
    (first_label, first_zone), = before.subjects
    (last_label, last_zone), = after.subjects
    if not (first_zone and last_zone and first_zone != last_zone and first_label != last_label):
        return None
    # For example, a passenger appears in the vehicle's zone before
    # crossing to the next zone. Two zone-only or class-only ties abstain.
    if (label, zone) in ((last_label, first_zone), (first_label, last_zone)):
        return before
    return None


def _choose(current, neighbors, *, reconcile=False):
    """Neighbors are ordered nearest first. Only evidence can merge existing incidents."""
    if current.footprint:
        # A repeat of either simultaneous subject is not a bridge back to
        # a different observation in the same owner.
        blocked = {look.incident for look in neighbors if current.conflicts(look)}
        if blocked:
            neighbors = [look for look in neighbors if look.incident not in blocked]
    matches = {}
    for look in neighbors:
        if current.corroborates(look):
            matches.setdefault(look.incident, look)
    if matches:
        return None if reconcile and len(matches) != 1 else next(iter(matches.values()))
    if reconcile:
        return None
    close = [look for look in neighbors if abs(look.end - current.end) <= HANDOFF_SECONDS
             and not current.distant_handoff(look)]
    if close:
        if len({look.incident for look in close}) > 1:
            return _bridge(current, close)
        return next((look for look in close if current.allows_handoff(look)), None)
    # Only activity already present at the time of a motion extension can
    # compete for it. When the new look precedes every other observation,
    # consider the first resulting opportunity for an extension.
    if neighbors:
        cutoff = max(current.end, min(look.end for look in neighbors))
        eligible = [look for look in neighbors if look.end <= cutoff]
        if len({look.incident for look in eligible}) == 1:
            return next((look for look in eligible if current.shares_motion(look)), None)
    return None


@dataclass(frozen=True)
class ActivityMatch:
    episode: Row
    handoff: bool


def match_activity(conn, candidates, decision, *, reconcile_owner=None):
    episodes = {p["id"]: p for p in candidates}
    if not any(p["incident_id"] != reconcile_owner for p in episodes.values()):
        return None
    end = decision["activity_epoch"]
    start = decision["evidence"].get("start_epoch") or end
    gap = DEFAULT_INCIDENT_GAP_SECONDS
    looks = _activities(conn, episodes, decision["camera_id"], start - gap, end + gap, extra=decision)
    current = looks.pop()
    # A later look may corroborate either owner. It cannot undo evidence
    # of two distinct subjects at the same instant in the matched window.
    if reconcile_owner is not None:
        owned = {}
        for look in looks:
            if look.incident == reconcile_owner and look.footprint:
                owned.setdefault(look.footprint.latest, []).append(look)
        blocked = {reconcile_owner}
        for look in looks:
            if look.footprint and any(look.conflicts(peer) for peer in owned.get(look.footprint.latest, ())):
                blocked.add(look.incident)
        looks = [look for look in looks if look.incident not in blocked]
    looks.sort(key=lambda other: abs(other.end - end))
    match = _choose(current, looks, reconcile=reconcile_owner is not None)
    if match is None:
        return None
    handoff = not current.corroborates(match)
    if handoff and current.subjects and decision["reason"] == "semantic_camera_notice_confirmed":
        # A semantic report can confirm a live frame previously retained
        # as context. Its original event owns that exact alert decision.
        # A separate recorded sequence still needs independent admission.
        handoff = bool(conn.execute("""
            select 1 from json_each(?) ids where not exists (
                select 1 from scene_observations o where o.id=ids.value and o.episode_id=?
            ) limit 1
        """, (json.dumps(decision["evidence"]["supporting_observation_ids"]), match.episode)).fetchone())
    # A later object check can overturn a motion-only handoff, even to
    # another notice from the same zone. Keep weak evidence reversible.
    return ActivityMatch(episodes[match.episode], handoff)


def chronological_groups(conn, episodes, decision, event_id, *, new_event):
    """Re-evaluate tentative links when a look arrived out of capture order.

    An episode owns its admitted observations and published alerts permanently.
    Group episodes by their first confirmed look. Later looks contribute to
    continuity from their actual confirmation times, never retroactively.
    """
    end = decision["activity_epoch"]
    gap = DEFAULT_INCIDENT_GAP_SECONDS
    start = decision["evidence"].get("start_epoch") or end
    looks = _activities(conn, episodes, decision["camera_id"], start - gap, end + gap)
    groups = {}
    earlier = []
    for _, simultaneous in groupby(looks, key=lambda look: look.end):
        # An existing subject returning at this instant is present for
        # simultaneous handoffs regardless of event insertion order.
        for look in sorted(simultaneous, key=lambda item: (
            item.episode not in groups, item.start,
            sorted((label, zone or "") for label, zone in item.subjects), sorted(item.regions),
        )):
            if look.end < end:
                # Earlier admissions saw their own full windows. Cropping
                # those windows here must never undo a prior link.
                groups[look.episode] = look.incident
            elif look.episode not in groups:
                prior = [other for other in reversed(earlier) if other.end >= look.start - gap]
                parent = _choose(look, prior)
                groups[look.episode] = parent.incident if parent else look.episode
            earlier.append(replace(look, incident=groups[look.episode]))
    current = next((look for look in looks if look.event == event_id), None)
    corroborated = current is not None and any(
        other.event != event_id and current.corroborates(other) and not current.conflicts(other)
        and groups[other.episode] == groups[current.episode] for other in looks)
    if current is not None and new_event and not corroborated:
        # Recheck both sides against the recorded order. A refinement of
        # an existing member cannot supply a new bridge on timing alone.
        close = [other for other in looks if other.event != event_id
                 and abs(other.end - current.end) <= HANDOFF_SECONDS and not current.distant_handoff(other)]
        corroborated = _bridge(current, close) is not None and all(
            groups[other.episode] == groups[current.episode] for other in close)
    return groups, corroborated
