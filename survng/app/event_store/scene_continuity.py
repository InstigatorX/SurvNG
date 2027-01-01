"""Group confirmed activities on one camera using their recorded evidence."""
import json

from ..incident_utils import DEFAULT_INCIDENT_GAP_SECONDS

# A passenger can step out in the same zone, or a subject can cross zones.
# Timing alone cannot override two conflicting labels in disjoint named zones.
HANDOFF_SECONDS = 10.0
# Cap decoding and label lookups under the writer during motion bursts.
MAX_NEARBY_DECISIONS = 16


def _zones(item):
    return {name for name, behavior in zip(item.get("zones") or (), item.get("behaviors") or ())
            if behavior == "incident" and name}


def _subjects(evidence, labels):
    """Pair each qualifying class with its own recorded zones, never the whole scene."""
    spatial = evidence.get("zone_interpretation") or {}
    support = evidence.get("supporting_observation_ids") or []
    if not support:
        if evidence.get("reason") == "admitted_camera_notice" and evidence.get("policy_version") == 1:
            # Legacy camera notices predate recorded zone policies.
            return {(None, None)}
        if not spatial.get("motion_alignment_reliable"):
            return set()
        return {(None, zone) for region in spatial.get("motion_regions") or ()
                if region.get("establishment_eligible") for zone in _zones(region)}

    by_id = {item["observation_id"]: _zones(item) for item in spatial.get("observations") or ()
             if item.get("establishment_eligible") and item.get("observation_id")}
    return {(labels[key], zone) for key in support if key in labels
            for zone in by_id.get(key) or (None,)}


def _handoff(current, previous, *, close, allow_motion):
    """Return the shared fact only for one clear, named pair on each side."""
    if close and (not current or not previous):
        return "context"
    for label, zone in current:
        for other_label, other_zone in previous:
            same_zone = zone and zone == other_zone
            same_label = label and label == other_label
            if allow_motion and same_zone and (label is None or other_label is None):
                return "context"
            if not close:
                continue
            if not zone or not other_zone:
                return "context"
            if same_zone or same_label:
                if label and other_label and len(current) == len(previous) == 1:
                    return "zone" if same_zone else "class"
                return "context"
    return None


def _continuity(conn, decision, incident_id, *, allow_motion=False):
    """Prefer direct evidence even when an intervening handoff is closer."""
    end = decision["activity_epoch"]
    start = decision["evidence"].get("start_epoch") or end
    camera = decision["camera_id"]
    rows = conn.execute("""
        select d.evidence_json, d.activity_epoch, max(:start-d.activity_epoch,
                         coalesce(json_extract(d.evidence_json,'$.start_epoch'),d.activity_epoch)-:end, 0) as gap
        from scene_episodes p join scene_event_membership m on m.episode_id=p.id
        join scene_event_establishment e on e.event_id=m.event_id
        join scene_activity_decisions d on d.id=e.decision_id
        where p.incident_id=:incident and p.camera_id=:camera and p.boundary_locked=0
          and d.verdict='supported' and d.activity_epoch>=:minimum and d.id!=:incoming
          and not exists(select 1 from scene_provisional_establishments v where v.decision_id=d.id)
        order by gap,abs(:end-d.activity_epoch),d.id limit :limit
    """, {"start": start, "end": end, "minimum": start - DEFAULT_INCIDENT_GAP_SECONDS,
          "incident": incident_id, "camera": camera, "incoming": decision["id"], "limit": MAX_NEARBY_DECISIONS})
    nearby = [(row["activity_epoch"], json.loads(row["evidence_json"]))
              for row in rows if row["gap"] <= DEFAULT_INCIDENT_GAP_SECONDS]
    if not nearby:
        return None
    # Track keys are local to one analysis. Read the supporting model labels
    # together, never a presentation name or a parked bystander's label.
    support = set(decision["evidence"].get("supporting_observation_ids") or ())
    for _, evidence in nearby:
        support.update(evidence.get("supporting_observation_ids") or ())
    labels = {key: str(label).strip().casefold() for key, label in conn.execute(
        "select a.id,json_extract(a.payload_json,'$.label') from json_each(?) ids "
        "cross join acquired_observations a where a.id=ids.value and a.camera_id=?",
        (json.dumps(list(support)), camera),
    ) if label}
    current = _subjects(decision["evidence"], labels)
    handoffs = set()
    for epoch, evidence in nearby:
        previous = _subjects(evidence, labels)
        if current & previous:
            return "direct"
        # An empty lead-in must never enlarge the handoff window.
        match = _handoff(current, previous, close=abs(epoch - end) <= HANDOFF_SECONDS, allow_motion=allow_motion)
        if match:
            handoffs.add(match)
    if len(handoffs) > 1:
        return "context"
    return next(iter(handoffs), None)


def continues_activity(conn, decision, incident_id, *, bridge_from=None):
    """Only a newly admitted bridge can establish a short handoff.

    A car at t=0 arriving after a passenger at t=9 and the car at t=22
    must independently match the car as well. Never count the new decision
    itself as that match, or use a later refinement to infer a handoff.
    """
    match = _continuity(conn, decision, incident_id)
    if match in {"zone", "class"} and bridge_from:
        source = _continuity(conn, decision, bridge_from)
        return source == "direct" or {source, match} == {"zone", "class"}
    return match == "direct"


def select_episode(conn, candidates, decision):
    """Allow a handoff only when it points to one incident and no better match exists."""
    if decision is None:
        return next(iter(candidates), None)
    episodes = {}
    for episode in candidates:
        episodes.setdefault(episode["incident_id"], episode)
    handoffs = []
    # Search newest first. A delayed sequence with corroboration on both
    # sides can still reconcile them through the normal overlap path.
    for key, episode in episodes.items():
        match = _continuity(conn, decision, key, allow_motion=len(episodes) == 1)
        if match == "direct":
            return episode
        if match:
            handoffs.append((match, episode))
    if len(handoffs) == 1:
        return handoffs[0][1]
    # A delayed passenger sighting in the arrival zone may link a vehicle
    # there with that class moving into the next zone. Two equal leads
    # remain ambiguous. Reconciliation checks both sides independently.
    if len(handoffs) == 2 and {kind for kind, _ in handoffs} == {"zone", "class"}:
        return next(episode for kind, episode in handoffs if kind == "class")
    return None
