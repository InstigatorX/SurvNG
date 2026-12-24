"""Optional retained gallery images. They never participate in cover/admission policy."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections import Counter
from datetime import datetime, timezone

from ..evidence_gallery import MAX_GALLERY_IMAGES, MAX_IMAGE_BYTES, MAX_SHOWN_IMAGES
from ..incident_utils import display_confidence


# Only an observation without a usable direct photograph can use its exact
# detector frame. The gallery never replaces a cover or a public snapshot.
# Resolve each stamped id once, without walking every observation of an event.
CLASSIFIER_GALLERY_SQL = (
    "from scene_evidence_images g cross join json_each(g.payload_json,'$._classifier_observations') ids "
    "cross join scene_observations o on o.id=ids.value and +o.event_id=g.event_id "
    "where g.state='ready' and g.snapshot_path!='' "
    "and (o.snapshot_path='' or json_extract(o.payload_json,'$.snapshot_visible') is 0) "
    # One vector per observation. Keep a second identical reservation usable
    # if the original expires, without alternating photos on every re-index.
    "and not exists(select 1 from scene_evidence_images earlier "
    "cross join json_each(earlier.payload_json,'$._classifier_observations') prior "
    "where earlier.event_id=g.event_id and earlier.rowid<g.rowid and earlier.state='ready' "
    "and earlier.snapshot_path!='' and prior.value=ids.value) "
)


def _gallery_metadata(conn, event_id, image):
    """Stamp only the original, unambiguous detections from this event and image."""
    meta = dict(image.metadata)
    meta.pop("_classifier_observations", None)
    if (meta.get("role") != "gallery" or meta.get("frame_source") != "recorded_main"
            or not meta.get("recording_path") or not meta.get("camera_id")
            or meta.get("frame_timestamp_exact") is not True or meta.get("captured_epoch") != image.captured_epoch):
        return meta
    # scene_observation rounds epoch seconds to six decimals. Its key also
    # incorporates the unrounded time, recording and detector box.
    at = round(image.captured_epoch, 6)
    rows = conn.execute(
        "select id, payload_json from scene_observations where event_id=? "
        "and captured_epoch between ? and ? and camera_id=?",
        (event_id, at - 1e-6, at + 1e-6, meta["camera_id"])).fetchall()
    if not rows:
        return meta
    # Indexing serves manual tagging too. Scoring controls stay downstream.
    labels = {str(label).lower() for row in conn.execute("select labels_json from object_classifiers")
              for label in json.loads(row[0])}
    originals = [(row, json.loads(row["payload_json"])) for row in rows]
    counts = Counter(item.get("observation_key") for _, item in originals)
    offered = meta.get("objects") or []
    occurrences = Counter(item.get("observation_key") for item in offered)
    by_key = {item.get("observation_key"): item for item in offered}
    matches = []
    for row, item in originals:
        key = item.get("observation_key")
        if not key or counts[key] != 1 or occurrences[key] != 1:
            continue
        candidate = by_key[key]
        if (item.get("frame_source") != "recorded_main" or item.get("frame_timestamp_exact") is not True
                or candidate.get("recording_path") != meta["recording_path"]
                or item.get("snapshot_visible") is not False or item.get("captured_at_epoch") != at
                or str(item.get("label") or "").lower() not in labels
                or not display_confidence(item) or not display_confidence(candidate)
                or item.get("detection_frame_width") != meta.get("width")
                or item.get("detection_frame_height") != meta.get("height")
                or any(item.get(k) != candidate.get(k) for k in (
                    "frame_source", "frame_timestamp_exact", "captured_at_epoch", "label", "box", "bbox",
                    "detection_frame_width", "detection_frame_height", "snapshot_visible"))):
            continue
        matches.append(row["id"])
    if matches:
        meta["_classifier_observations"] = matches
    return meta


class EventStoreGalleryMixin:
    @staticmethod
    def _classifier_gallery_rows(conn, event_id, *, media_only=False):
        fields = "o.id, g.snapshot_path, g.id gallery_image_id"
        if not media_only:
            fields += ", o.event_id, o.payload_json, o.camera_id, o.captured_epoch"
        return [dict(row) for row in conn.execute(
            f"select {fields} {CLASSIFIER_GALLERY_SQL} and g.event_id=? order by g.id, o.id", (event_id,))]

    def classifier_gallery_observations(self, event_id):
        with self._connect() as conn:
            return self._classifier_gallery_rows(conn, event_id)

    def _init_gallery_db(self):
        with self._lock, self._connect() as conn:
            conn.executescript('''
                create table if not exists scene_evidence_images (
                    id text primary key,
                    event_id integer not null references events(id) on delete cascade,
                    frame_key text not null,
                    captured_epoch real not null,
                    snapshot_path text not null default '',
                    payload_json text not null,
                    state text not null,
                    lease_token text not null default '',
                    lease_until real not null default 0
                );
                create index if not exists scene_evidence_event on scene_evidence_images(event_id);
                create index if not exists scene_evidence_snapshot on scene_evidence_images(snapshot_path);
            ''')

    @staticmethod
    def _gallery_incident(conn, event_id):
        row = conn.execute('select p.incident_id from scene_event_membership m '
            'join scene_episodes p on p.id=m.episode_id where m.event_id=?', (event_id,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _gallery_rows(conn, incident_id):
        return conn.execute('select g.* from scene_evidence_images g '
            'join scene_event_membership m on m.event_id=g.event_id '
            'join scene_episodes p on p.id=m.episode_id where p.incident_id=? '
            'order by g.captured_epoch,g.id', (incident_id,)).fetchall()

    @staticmethod
    def _gallery_remaining(payloads):
        """Free slots in one incident's gallery."""
        return max(0, MAX_GALLERY_IMAGES - len(payloads))

    def reserve_scene_evidence_slots(self, event_id, count):
        """Occupy slots before a caller encodes, so no other pass can take them.

        The returned pending rows are the caller's capacity. Success converts
        those rows; failure, cancellation, and expiry release only the unused
        ones. Other passes may use whatever this reservation does not hold.
        """
        count = max(0, int(count or 0))
        if count <= 0 or event_id is None:
            return None
        now, token = time.time(), uuid.uuid4().hex
        ids = []
        with self._lock, self._connect() as conn:
            conn.execute('begin immediate')
            incident = self._gallery_incident(conn, event_id)
            if not incident:
                return None
            rows = self._gallery_rows(conn, incident)
            for row in rows:
                if row['state'] == 'pending' and row['lease_until'] <= now:
                    conn.execute('delete from scene_evidence_images where id=?', (row['id'],))
            rows = [row for row in rows if row['state'] != 'pending' or row['lease_until'] > now]
            payloads = [json.loads(row['payload_json']) for row in rows]
            for index in range(count):
                if self._gallery_remaining(payloads) <= 0:
                    break
                image_id = 'gallery-' + uuid.uuid4().hex
                payload = {'reservation': True, 'camera_id': ''}
                conn.execute(
                    'insert into scene_evidence_images '
                    '(id,event_id,frame_key,captured_epoch,payload_json,state,lease_token,lease_until) '
                    'values(?,?,?,?,?,\'pending\',?,?)',
                    (image_id, event_id, f'reservation:{token}:{index}', now, json.dumps(payload), token, now + 300),
                )
                payloads.append(payload)
                ids.append(image_id)
        if not ids:
            return None
        return {'token': token, 'ids': ids, 'event_id': int(event_id)}

    def release_scene_evidence_reservation(self, reservation) -> None:
        if not reservation:
            return
        ids = list(reservation.get('ids') or [])
        token = str(reservation.get('token') or '')
        if not ids or not token:
            return
        with self._lock, self._connect() as conn:
            conn.execute('begin immediate')
            conn.execute(
                f"delete from scene_evidence_images where lease_token=? and state='pending' "
                f"and id in ({','.join('?' for _ in ids)})",
                (token, *ids),
            )

    def finish_scene_evidence_reservation(self, event_id, reservation, images, snapshot_writer) -> int:
        """Turn reserved rows into retained images and release the unused tail."""
        if not reservation:
            return self.retain_scene_evidence_images(event_id, images, snapshot_writer)
        if reservation.get('event_id') != event_id:
            return 0
        ids = list(reservation.get('ids') or [])
        token = str(reservation.get('token') or '')
        saved = 0
        used: list[str] = []
        for image, image_id in zip(images, ids):
            if len(image.image.data) > MAX_IMAGE_BYTES:
                continue
            path = ''
            adopted = False
            try:
                path = snapshot_writer(image.image, datetime.fromtimestamp(image.captured_epoch, timezone.utc))
                with self._lock, self._connect() as conn:
                    conn.execute('begin immediate')
                    retained = self._acquired_media_path(conn, path) if path else ''
                    updated = False
                    if retained:
                        metadata = _gallery_metadata(conn, event_id, image)
                        updated = bool(conn.execute(
                            "update scene_evidence_images set snapshot_path=?, captured_epoch=?, "
                            "payload_json=?, state='ready', lease_until=0 "
                            "where id=? and lease_token=? and event_id=? and state='pending'",
                            (retained, image.captured_epoch, json.dumps(metadata), image_id, token, event_id),
                        ).rowcount)
                    if updated:
                        self._register_acquired_snapshot(
                            conn, retained, image.metadata['camera_id'],
                            image.captured_epoch, len(image.image.data),
                        )
                        conn.execute(
                            'update events set scene_media_revision=scene_media_revision+1 where id=?',
                            (event_id,),
                        )
                        if metadata.get("_classifier_observations"):
                            row = conn.execute("select * from events where id=?", (event_id,)).fetchone()
                            self._evidence_outbox(conn, row, "classifier_gallery_updated", reason="classifier_image_retained",
                                                  notify=False)
                        adopted = True
                    else:
                        conn.execute(
                            "delete from scene_evidence_images where id=? and lease_token=? and state='pending'",
                            (image_id, token),
                        )
                if adopted:
                    saved += 1
                    used.append(image_id)
            finally:
                if not adopted and path:
                    self._delete_snapshot_if_unreferenced(path)
        unused = [image_id for image_id in ids if image_id not in used]
        if unused:
            self.release_scene_evidence_reservation({'token': token, 'ids': unused})
        return saved

    def scene_evidence_capacity(self, event_id=None):
        if event_id is None:
            return {'remaining':self._gallery_remaining([]), 'frames':[]}
        with self._connect() as conn:
            incident = self._gallery_incident(conn, event_id)
            if not incident:
                return {'remaining':0, 'frames':[]}
            rows = self._gallery_rows(conn, incident)
            retained = [json.loads(r['payload_json']) for r in rows
                        if r['state'] != 'pending' or r['lease_until'] > time.time()]
            return {'remaining':self._gallery_remaining(retained), 'frames':retained}

    def retain_scene_evidence_images(self, event_id, images, snapshot_writer):
        """Reserve a durable slot before I/O; finish only our own reservation.

        A crashed writer's slot can be reclaimed after its lease. Ready/expired
        slots are never replenished by refinement retries. No admission is run.
        """
        saved = 0
        for image in images[:MAX_GALLERY_IMAGES]:
            if len(image.image.data) > MAX_IMAGE_BYTES:
                continue
            now, token = time.time(), uuid.uuid4().hex
            with self._lock, self._connect() as conn:
                conn.execute('begin immediate')
                incident = self._gallery_incident(conn, event_id)
                if not incident:
                    break
                rows = self._gallery_rows(conn, incident)
                for row in rows:
                    if row['state'] == 'pending' and row['lease_until'] <= now:
                        conn.execute('delete from scene_evidence_images where id=?', (row['id'],))
                rows = [r for r in rows if r['state'] != 'pending' or r['lease_until'] > now]
                if not self._gallery_remaining(rows):
                    break
                if any(r['frame_key'] == image.key for r in rows):
                    continue
                image_id = 'gallery-' + hashlib.sha256(f'{incident}|{image.key}'.encode()).hexdigest()[:32]
                conn.execute('insert into scene_evidence_images '
                    '(id,event_id,frame_key,captured_epoch,payload_json,state,lease_token,lease_until) '
                    'values(?,?,?,?,?,\'pending\',?,?)',
                    (image_id,event_id,image.key,image.captured_epoch,json.dumps(image.metadata),token,now+60))
            path = ''
            adopted = False
            try:
                path = snapshot_writer(image.image, datetime.fromtimestamp(image.captured_epoch, timezone.utc))
                with self._lock, self._connect() as conn:
                    conn.execute('begin immediate')
                    retained = self._acquired_media_path(conn, path) if path else ''
                    if retained:
                        metadata = _gallery_metadata(conn, event_id, image)
                        updated = bool(conn.execute(
                            "update scene_evidence_images set snapshot_path=?,payload_json=?,state='ready',lease_until=0 "
                            "where id=? and lease_token=? and state='pending'",
                            (retained, json.dumps(metadata), image_id, token)).rowcount)
                    else:
                        updated = False
                    if updated:
                        self._register_acquired_snapshot(conn, retained, image.metadata['camera_id'],
                            image.captured_epoch, len(image.image.data))
                        conn.execute('update events set scene_media_revision=scene_media_revision+1 where id=?', (event_id,))
                        row = conn.execute('select * from events where id=?', (event_id,)).fetchone()
                        kind = "classifier_gallery_updated" if metadata.get("_classifier_observations") else "gallery_updated"
                        self._evidence_outbox(conn, row, kind, reason='gallery_image_retained', notify=False)
                        current_incident = self._gallery_incident(conn, event_id)
                        if current_incident:
                            self._scene_changed(conn, current_incident, notify=False)
                    else:
                        conn.execute('delete from scene_evidence_images where id=? and lease_token=? and state=\'pending\'', (image_id,token))
                adopted = updated
                if adopted:
                    saved += 1
            finally:
                if not adopted:
                    # Also release reservations after an exceptional writer failure.
                    with self._lock, self._connect() as conn:
                        conn.execute('delete from scene_evidence_images where id=? and lease_token=? and state=\'pending\'', (image_id,token))
                    if path:
                        self._delete_snapshot_if_unreferenced(path)
        return saved

    def scene_evidence_image(self, image_id):
        with self._connect() as conn:
            row = conn.execute('select * from scene_evidence_images where id=? and state=\'ready\'', (image_id,)).fetchone()
            return dict(row) if row else None

    def _scene_gallery_payload(self, conn, incident_id):
        images = []
        for row in self._gallery_rows(conn, incident_id):
            if row['state'] != 'ready' or not row['snapshot_path']:
                continue
            metadata = json.loads(row['payload_json'])
            objects = [{**o, 'snapshot_visible':True} for o in metadata.get('objects', [])]
            images.append({'id':row['id'], 'event_id':row['event_id'], 'camera_id':metadata['camera_id'],
                'captured_at':datetime.fromtimestamp(row['captured_epoch'], timezone.utc).isoformat(),
                'captured_epoch':row['captured_epoch'], 'width':metadata['width'], 'height':metadata['height'],
                'frame_timestamp_exact':metadata.get('frame_timestamp_exact', False),
                'snapshot_url':f'/api/incidents/evidence/{row["id"]}/snapshot', 'objects':objects,
                'role':'gallery'})
        return images[:MAX_SHOWN_IMAGES]
