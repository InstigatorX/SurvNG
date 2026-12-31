"""Camera-local timeline markers from a single scene membership snapshot."""

from collections import defaultdict
import sqlite3

from ..incident_presenter import (
    _best_incident_event,
    _event_row,
    _incident_event_payload,
    _recording_grid_incident_payload,
)
from ..incident_utils import display_confidence
from .scenes import (
    _COVER_SUBJECT_SQL,
    _DISPLAY_CONFIDENCE_SQL,
    _PRIORITY_JOIN,
    _event_cover_priorities,
    _scene_observation_cover,
)


def _markers(incident_id, cameras, rows, images, recorded_pixels):
    # Mirror the canonical cover, then choose each lane's representative
    # from that camera's visible event detections, as the detail path does.
    events = [_event_row(dict(row)) for row in rows]
    cover = None
    if images:
        priorities = _event_cover_priorities(rows, images)
        best = _best_incident_event(events, cover_priorities=priorities)
        representative = next(row for row in rows if row["id"] == best["id"])
        cover = _scene_observation_cover(
            representative, images, cover_priorities=priorities, recorded_pixels=recorded_pixels,
        )

    by_camera = defaultdict(list)
    for event in events:
        if event["camera_id"] in cameras:
            item = _incident_event_payload(event)
            item["objects"] = [o for o in item["objects"] if display_confidence(o)]
            by_camera[item["camera_id"]].append(item)

    for camera, members in by_camera.items():
        best = _best_incident_event(members)
        labels = sorted({o["label"] for event in members for o in event["objects"]})
        marker = _recording_grid_incident_payload(best)
        marker.update(
            id=incident_id, incident_id=incident_id, representative_event_id=best["id"],
            camera_id=camera, created_at=best["created_at"],
            start_epoch=min(e["start_epoch"] for e in members),
            last_epoch=max(e["end_epoch"] for e in members),
            labels=labels, has_objects=bool(labels),
            events=[{"id": e["id"]} for e in reversed(members)],
        )
        if cover:
            observation_id = cover["row"]["id"]
            marker.update(snapshot_observation_id=observation_id,
                          snapshot_url=f"/api/incidents/observations/{observation_id}/snapshot")
        yield marker


def timeline_markers(
    conn: sqlite3.Connection, start_at: str, end_at: str, camera_id: str, limit: int,
) -> list[dict]:
    """Find lanes with in-window events, then include their complete episodes."""
    # Match the day routes' existing event caps and ordering. Apply the cap
    # before joining membership, including events without an established scene.
    scope = "and camera_id=?" if camera_id else ""
    order = "created_at" if camera_id else "created_at desc, id desc"
    args = (start_at, end_at, camera_id, limit) if camera_id else (start_at, end_at, limit)
    lanes = defaultdict(set)
    for row in conn.execute(f"""
        with seeds as materialized (
            select id, camera_id from events where created_at>=? and created_at<? {scope}
            order by {order} limit ?
        )
        select distinct p.incident_id, s.camera_id from seeds s
        cross join scene_event_membership m on m.event_id=s.id
        cross join scene_episodes p on p.id=m.episode_id
        cross join scene_incidents i on i.id=p.incident_id
        where i.state not in ('merged','unconfirmed')
    """, args):
        lanes[row[0]].add(row[1])

    markers = []
    ids = list(lanes)
    # Bound the raw evidence kept in memory. No gallery, transcript, identity
    # or recording-link checks are needed to draw a timeline marker.
    for offset in range(0, len(ids), 100):
        page = ids[offset:offset + 100]
        keys = ",".join("?" * len(page))
        members = defaultdict(list)
        for row in conn.execute(f"""
            select p.incident_id, p.start_epoch, p.end_epoch, e.id, e.camera_id, e.created_at,
                   e.evidence_at, e.snapshot_path, e.evidence_revision, e.objects_json
            from scene_episodes p cross join scene_event_membership m on m.episode_id=p.id
            cross join events e on e.id=m.event_id
            where p.incident_id in ({keys}) order by e.created_at, e.id
        """, page):
            members[row["incident_id"]].append(row)
        # An unsaved main-stream observation can still establish the
        # resolution of a promoted cover. Only fetch its dimensions.
        images = defaultdict(list)
        pixels = defaultdict(int)
        for row in conn.execute(f"""
            select p.incident_id, o.id, o.snapshot_path, r.priority_rank,
                   case when o.snapshot_path!='' then o.payload_json end as payload_json,
                   case when o.snapshot_path!='' then {_COVER_SUBJECT_SQL} end as cover_subject,
                   case when json_extract(o.payload_json,'$.frame_source')='recorded_main' then
                       cast(json_extract(o.payload_json,'$.detection_frame_width') as integer) *
                       cast(json_extract(o.payload_json,'$.detection_frame_height') as integer)
                   end as pixels
            from scene_episodes p cross join scene_observations o on o.episode_id=p.id
            {_PRIORITY_JOIN}
            where p.incident_id in ({keys})
              and (o.snapshot_path!='' or json_extract(o.payload_json,'$.frame_source')='recorded_main')
              and {_DISPLAY_CONFIDENCE_SQL}
            order by o.captured_epoch, o.id
        """, page):
            key = row["incident_id"]
            if row["snapshot_path"]:
                images[key].append(row)
            pixels[key] = max(pixels[key], row["pixels"] or 0)
        for key, rows in members.items():
            markers.extend(_markers(key, lanes[key], rows, images[key], pixels[key]))
    return markers
