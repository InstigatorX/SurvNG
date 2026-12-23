"""Assign incident priority only from the observations that established activity."""
from __future__ import annotations

import json
from datetime import datetime, timezone

LEVELS = ("low", "normal", "high")
# Distinguish a final veto from legacy sightings with no individual rank.
REJECTED = -1
DEFAULT_REASON = "Medium is the default for activity without a matching priority rule."
PREVIEW_WINDOW = 100
PREVIEW_LIMIT = 10


def priority_fields(rows):
    """Episodes keep their peak independently, including after an incident split."""
    winner = max((row for row in rows if row["priority_rank"] is not None),
                 key=lambda row: row["priority_rank"], default=None)
    if winner is None:
        return {"priority": "normal", "priority_reason": DEFAULT_REASON}
    reason = winner["priority_reason"]
    if reason == "Normal is the default for activity without a matching priority rule.":
        reason = DEFAULT_REASON
    return {"priority": LEVELS[winner["priority_rank"]], "priority_reason": reason}


def qualifying_zones(evidence):
    """Map each eligible supporting observation to its own snapshotted incident zones.

    An empty zone set represents qualifying full-frame activity. A parked box
    or a box only visible beside the supporting subject is never a candidate.
    """
    provisional = evidence.get("provisional") or {}
    if provisional and provisional.get("resolution") != "confirmed":
        return {}
    support = set(evidence.get("supporting_observation_ids") or [])
    active = set((evidence.get("physical_evidence") or {}).get("supporting_observation_ids") or [])
    active.update((evidence.get("notice_activity") or {}).get("supporting_observation_ids") or [])
    if provisional and provisional.get("resolved_by") == "deadline":
        # Timeout releases a held notification; it never proves the parked car moved.
        return {}
    if provisional and provisional.get("resolution") == "confirmed":
        active.update(provisional.get("observation_ids") or [])
    spatial = evidence.get("zone_interpretation") or {}
    result = {}
    for item in spatial.get("observations") or []:
        key = item.get("observation_id")
        if (key not in support or not item.get("establishment_eligible")
                or item.get("confidence_admitted") is False
                or (item.get("activity_role") == "scene_context" and not item.get("stationary_person_exempt"))):
            continue
        # A generic camera notice can be corroborated by any temporally present box.
        # Only activity attached to this particular box can assign object priority.
        if key not in active and item.get("activity_role") != "active":
            continue
        result[key] = [name for name, behavior in zip(item.get("zones") or [], item.get("behaviors") or [])
                       if behavior == "incident" and name]
    return result


def activity_and_candidates(decisions, observations):
    """Visit each decision once, linking selectable targets to exact scene observations."""
    by_source = {(row["episode_id"], row["source_observation_id"] or row["id"]): row for row in observations}
    choices = {}
    supporting = set()
    for decision in decisions:
        evidence = json.loads(decision["evidence_json"])
        supporting.update(evidence.get("supporting_observation_ids") or [])
        episode_id = decision["episode_id"]
        for source_id, zones in qualifying_zones(evidence).items():
            row = by_source.get((episode_id, source_id))
            if row is None or row["priority_rank"] == REJECTED or not zones:
                continue
            label = json.loads(row["payload_json"])["label"].strip().lower()
            for zone in zones:
                key = (row["object_id"], row["camera_id"], label, zone)
                choices.setdefault(key, {"object_id": row["object_id"], "observation_id": row["id"],
                                         "camera_id": row["camera_id"], "label": label, "zone": zone})
    return supporting, list(choices.values())


def _supporting_subjects(conn, camera, zones_by_id, *, episode_id=None):
    if not zones_by_id:
        return
    # Drive the lookup from the unique requested IDs. Starting with camera_id
    # can scan the camera's entire history under the event writer lock.
    observations = conn.execute(
        "select a.id,json_extract(a.payload_json,'$.label') label "
        "from json_each(?) as requested cross join acquired_observations as a "
        "where a.id=requested.value and a.camera_id=? and not exists ("
        "select 1 from scene_priority_observations r where r.episode_id=? and r.observation_id=a.id "
        "and r.priority_rank=?) order by a.id",
        (json.dumps(list(zones_by_id)), camera, episode_id, REJECTED),
    )
    for row in observations:
        yield row["id"], row["label"].strip().lower(), zones_by_id[row["id"]]


def _claim_observations(conn, episode_id, source_ids):
    return [row[0] for row in conn.execute(
        "insert or ignore into scene_priority_observations(episode_id,observation_id) "
        "select ?,value from json_each(?) returning observation_id",
        (episode_id, json.dumps(list(source_ids))),
    )]


def _new_priority_sightings(conn, episode_id, decision):
    zones = qualifying_zones(decision["evidence"])
    if not zones:
        return {}
    initialized = conn.execute(
        "select 1 from scene_priority_observations where episode_id=? limit 1", (episode_id,),
    ).fetchone()
    if not initialized:
        # A pre-upgrade episode may receive an update containing its original
        # observations. Mark that earlier activity as seen without applying today's rules.
        previous = conn.execute(
            "select d.evidence_json from scene_activity_admissions a "
            "join scene_activity_decisions d on d.id=a.decision_id where a.episode_id=? and d.id!=?",
            (episode_id, decision["id"]),
        )
        for row in previous:
            _claim_observations(conn, episode_id, qualifying_zones(json.loads(row[0])))
    # The same source can support successive cumulative decisions. Its first
    # confirmed admission owns its priority, even when that was the default.
    return {key: zones[key] for key in _claim_observations(conn, episode_id, zones)}


def record_priority(conn, episode_id, decision, rejected):
    """Freeze each newly confirmed source sighting and update the peak in its admission transaction."""
    zones_by_id = _new_priority_sightings(conn, episode_id, decision)
    if not zones_by_id:
        # Medium is the display fallback until a subject can actually be placed.
        # A generic opener must not prevent later Road activity from earning Low.
        return False
    camera = decision["camera_id"]
    rules = conn.execute(
        "select r.label,r.priority,t.zone from incident_priority_targets t "
        "join incident_priority_rules r on r.id=t.rule_id where t.camera_id=? order by r.id,t.zone", (camera,)
    )
    by_target = {}
    for rule in rules:
        target = (rule["label"], rule["zone"])
        rank = LEVELS.index(rule["priority"])
        by_target[target] = max(rank, by_target.get(target, -1))
    winners = []
    ranks = []
    for source_id, label, zones in _supporting_subjects(conn, camera, zones_by_id):
        if source_id in rejected:
            ranks.append((REJECTED, episode_id, source_id))
            continue
        matches = [(by_target[label, z], z) for z in zones if (label, z) in by_target]
        if matches:
            rank, zone = max(matches)
            reason = f"Matched {label} activity in {zone} on {camera}."
        else:
            rank = LEVELS.index("normal")
            location = f" in {', '.join(zones)}" if zones else ""
            reason = f"Medium by default for {label} activity{location} on {camera}. No priority rule matched."
        ranks.append((rank, episode_id, source_id))
        winners.append((rank, reason))
    conn.executemany(
        "update scene_priority_observations set priority_rank=? where episode_id=? and observation_id=?", ranks)
    if winners:
        rank, reason = max(winners, key=lambda match: match[0])
        conn.execute(
            "insert into scene_episode_priorities(episode_id,priority_rank,priority_reason) values (?,?,?) "
            "on conflict(episode_id) do update set priority_rank=excluded.priority_rank,priority_reason=excluded.priority_reason "
            "where excluded.priority_rank > scene_episode_priorities.priority_rank",
            (episode_id, rank, reason),
        )
    # A new picture can win a tie even if the episode peak did not change.
    return bool(ranks)


def _preview_match(conn, incident_id, rule, cameras, targets):
    decisions = conn.execute(
        "select p.id episode_id,d.camera_id,d.evidence_json from scene_episodes p "
        "join scene_activity_admissions a on a.episode_id=p.id join scene_activity_decisions d on d.id=a.decision_id "
        "where p.incident_id=? and p.camera_id in (select value from json_each(?)) order by d.activity_epoch,d.id",
        (incident_id, json.dumps(cameras)),
    )
    for row in decisions:
        camera = row["camera_id"]
        eligible = qualifying_zones(json.loads(row["evidence_json"]))
        for _, label, zones in _supporting_subjects(conn, camera, eligible, episode_id=row["episode_id"]):
            if label == rule["label"]:
                for zone in zones:
                    if (camera, zone) in targets:
                        return camera, zone
    return None


class IncidentPriorityEvidenceMixin:
    def incident_priority_for_event(self, event_id: int) -> str | None:
        """Read the recorded peak, keeping unranked evidence distinct from Medium."""
        with self._connect() as conn:
            rank = conn.execute(
                "select max(q.priority_rank) from scene_event_membership m "
                "join scene_episodes source on source.id=m.episode_id "
                "join scene_episodes p on p.incident_id=source.incident_id "
                "join scene_episode_priorities q on q.episode_id=p.id where m.event_id=?",
                (event_id,),
            ).fetchone()[0]
        return LEVELS[rank] if rank is not None else None

    def preview_incident_priority(self, rule):
        """Sample recent established incidents without writing rules, revisions, or notifications."""
        targets = {(target["camera_id"], target["zone"]) for target in rule["targets"]}
        cameras = sorted({camera for camera, _ in targets})
        matches = []
        scanned = 0
        with self._connect() as conn:
            conn.execute("begin")
            recent = conn.execute(
                "select i.id,i.start_epoch from scene_incidents i where i.state in ('active','complete') "
                "and exists(select 1 from scene_episodes p join scene_event_membership m on m.episode_id=p.id "
                "where p.incident_id=i.id) order by i.start_epoch desc,i.id limit ?", (PREVIEW_WINDOW,),
            )
            for incident in recent:
                scanned += 1
                found = _preview_match(conn, incident["id"], rule, cameras, targets)
                if found:
                    matches.append({"incident_id": incident["id"], "start_at": datetime.fromtimestamp(
                        incident["start_epoch"], timezone.utc).isoformat(), "camera_id": found[0], "zone": found[1]})
                    if len(matches) == PREVIEW_LIMIT:
                        break
        return {"matches": matches, "scanned": scanned, "limit": PREVIEW_LIMIT}
