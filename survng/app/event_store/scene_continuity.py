"""Group confirmed activities on one camera using their recorded evidence."""
import json

from ..incident_utils import DEFAULT_INCIDENT_GAP_SECONDS

# A short handoff can change subject and zone, as when a passenger gets out.
# The longer incident grace period requires corroboration.
HANDOFF_SECONDS = 10.0


def _zones(item):
    return {name for name, behavior in zip(item.get("zones") or (), item.get("behaviors") or ())
            if behavior == "incident" and name}


def _subjects(conn, camera, evidence):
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
    # Track keys are local to one analysis and presentation labels can change.
    rows = conn.execute(
        "select a.id,json_extract(a.payload_json,'$.label') from json_each(?) ids "
        "cross join acquired_observations a where a.id=ids.value and a.camera_id=?",
        (json.dumps(support), camera),
    )
    return {(str(label).strip().casefold(), zone) for key, label in rows if label
            for zone in by_id.get(key) or (None,)}


def continues_activity(conn, decision, incident_id, *, allow_motion=False):
    """Compare the nearest supported decisions in either arrival order."""
    end = decision["activity_epoch"]
    start = decision["evidence"].get("start_epoch") or end
    camera = decision["camera_id"]
    other = conn.execute("""
        select d.id, max(:start-d.activity_epoch,
                         coalesce(json_extract(d.evidence_json,'$.start_epoch'),d.activity_epoch)-:end, 0) as gap
        from scene_episodes p join scene_event_membership m on m.episode_id=p.id
        join scene_event_establishment e on e.event_id=m.event_id
        join scene_activity_decisions d on d.id=e.decision_id
        where p.incident_id=:incident and p.camera_id=:camera and p.boundary_locked=0
          and d.verdict='supported' and d.activity_epoch>=:minimum
          and not exists(select 1 from scene_provisional_establishments v where v.decision_id=d.id)
        order by gap,abs(:end-d.activity_epoch),d.id limit 1
    """, {"start": start, "end": end, "minimum": start - DEFAULT_INCIDENT_GAP_SECONDS,
          "incident": incident_id, "camera": camera}).fetchone()
    if other is None or other["gap"] > DEFAULT_INCIDENT_GAP_SECONDS:
        return False
    previous = conn.execute("select evidence_json from scene_activity_decisions where id=?", (other["id"],)).fetchone()
    a = _subjects(conn, camera, decision["evidence"])
    b = _subjects(conn, camera, json.loads(previous[0]))
    # Motion with no qualifying class can continue activity in the same
    # named zone. Never borrow a class from a parked or ignored bystander.
    if a & b:
        return True
    return allow_motion and any(
        zone and zone == other_zone and (label is None or other_label is None)
        for label, zone in a for other_label, other_zone in b
    )


def select_episode(conn, candidates, decision):
    """Only an unambiguous new event may use a short time-only handoff."""
    if decision is None:
        return next(iter(candidates), None)
    episodes = {}
    for episode in candidates:
        episodes.setdefault(episode["incident_id"], episode)
    # The first sampled frame can be empty. Only confirmed activity clocks
    # can authorize a handoff between different subjects.
    close = [p for p in episodes.values()
             if abs(p["last_activity_epoch"] - decision["activity_epoch"]) <= HANDOFF_SECONDS]
    if len(episodes) == 1 and close:
        return close[0]
    # Search newest first. A delayed sequence with corroboration on both
    # sides can still reconcile them through the normal overlap path.
    for key, episode in episodes.items():
        if continues_activity(conn, decision, key, allow_motion=len(episodes) == 1):
            return episode
    return close[0] if len(close) == 1 else None
