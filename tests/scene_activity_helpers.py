"""Physical source frames for integration tests that require real activity."""
import json
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from survng.app.scene_activity_evidence import scene_sample_records


def add_recorded_looks(store, event_id, observations, samples=(), *, zone_policy=None):
    """Commit further recorded detector looks at an event, as refinement does.

    Looks an earlier call added are replaced in the event; what they observed
    stays acquired. ``zone_policy`` is stored when the event has none yet.
    """
    objects = [item for item in json.loads(store.get(event_id)["objects_json"] or "[]")
               if not item.get("later_looks")]
    if zone_policy is not None:
        qualified = next((item for item in objects if item.get("status") == "motion_qualification"), None)
        if qualified is None:
            qualified = {"status": "motion_qualification", "motion_qualification": {}}
            objects.append(qualified)
        qualified["motion_qualification"].setdefault("establishment_zone_policy", zone_policy)
    objects.append({"status": "scene_observations", "later_looks": True,
                    "observations": list(observations), "samples": list(samples)})
    return store.refine_event_evidence(event_id, snapshot_path="", recording_path="",
                                       objects_json=json.dumps(objects))


def record_person_motion(store,event_id):
    event=store.get(event_id)
    objects=json.loads(event['objects_json'])
    raw=next((o for o in objects if o.get('label')=='person'),None)
    if raw is None:
        raw=next(o for batch in objects if batch.get('status')=='scene_observations' for o in batch['observations'] if o.get('label')=='person')
    at=datetime.fromisoformat(event['created_at']).timestamp()
    box=raw['box']; width=int(raw.get('detection_frame_width') or max(160,box['x2']+100)); height=int(raw.get('detection_frame_height') or max(100,box['y2']+50))
    source=raw.get('frame_source','legacy')
    observed=[]; samples=[]
    for i in range(2):
        b={k:float(v)+(10*i if k.startswith('x') else 0) for k,v in box.items()}
        item={**raw,'box':b,'captured_at_epoch':at+i,'frame_source':source,
              'detection_frame_width':width,'detection_frame_height':height,
              'scene_track_key':raw.get('scene_track_key','physical-proof')}
        observed.append(item)
        frame=np.zeros((height,width,3),dtype=np.uint8)
        frame[int(b['y1']):int(b['y2']),int(b['x1']):int(b['x2'])]=220
        samples.append(SimpleNamespace(offset=at+i,frame=frame,objects=[item],recording_path='',exact_timestamp=True))
    records=scene_sample_records(samples,observed,0,event['camera_id'],source=source)
    add_recorded_looks(store,event_id,observed,records)
