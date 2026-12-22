"""Acquisition and verification ownership independent of incident admission."""
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from contextlib import contextmanager, nullcontext
from typing import NamedTuple

from ..database_polling import polling_connection
from ..incident_utils import portable_media_path
from ..main_database import MainDatabaseConnection, create_index_logged, scene_write_statements
from ..perf_samples import ACQUISITION_PROFILE_FIELDS
from ..scene_identity import observation_identity
from ..schema_contracts import DECISION_TRIGGERS

# Five evenly spaced confirmation frames must remain close enough for the
# ten-second physical comparison horizon. Longer activity uses later jobs.
SCENE_CONFIRMATION_MAX_WINDOW_SECONDS = 40.0


class SceneCandidateLeaseExpired(ValueError):
    """The worker no longer owns the candidate it verified; its result is fenced."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _epoch(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("finite timestamp required")
    return value



# Fill missing observation snapshots for one sample. The unary + keeps the
# planner off the snapshot_path index: equality on '' matches every
# observation still without a snapshot, and walking those held the main write
# lock for 19 s in production. The sample's few observation ids drive it.
REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL = (
    "update acquired_observations set snapshot_path=? where +snapshot_path='' and id in "
    "(select observation_id from acquired_sample_observations where sample_id=?)"
)


def _acquisition_phase(conn, phase):
    # The acquisition ledger can also run on a plain SQLite connection.
    if isinstance(conn, MainDatabaseConnection):
        return conn.time_phase(f"acquire_{phase}_ms", sql_field=f"acquire_{phase}_sql_ms")
    return nullcontext()


def _observation_row(camera_id, captured_epoch, raw):
    item = dict(raw)
    at = _epoch(item.get("captured_at_epoch", item.get("frame_captured_at_epoch", captured_epoch)))
    if isinstance(item.get("box"), dict):
        item["box"] = {key: _epoch(value) for key, value in item["box"].items()}
    if not item.get("label"):
        raise ValueError("acquired observation must have a label")
    return observation_identity(camera_id, at, item), at, item


def _measurement_values(sample_id, metadata):
    for witness in (metadata or {}).get("activity_witnesses", []):
        measurement_id = hashlib.sha256(_json([sample_id, witness]).encode()).hexdigest()
        yield measurement_id, sample_id, _json(witness)


class _AcquisitionFrame(NamedTuple):
    metadata: str
    measurements: list
    observations: list


def _acquisition_frame(camera_id, key, captured, metadata, items):
    """Encode only data from the event. Resolve media and stamp inserts at commit."""
    values = []
    for raw in items:
        oid, at, item = _observation_row(camera_id, captured, raw)
        if item.pop("snapshot_path", ""):
            return None
        recording = item.pop("recording_path", "")
        values.append((oid, at, _json(item), recording))
    return _AcquisitionFrame(_json(metadata), list(_measurement_values(key, metadata)), values)


def _fresh_frame_payloads(samples, measurements, observations, links):
    """Build the same payload as a ledger read, only for verified new rows.

    The serialized fields are the values we just inserted. Decode them here
    to preserve JSON normalization and keep the projection free to annotate
    its own copies. Match the ledger's ordering and duplicate witness rules.
    """
    loaded = {}
    for key, camera, captured, source, status, metadata, snapshot, recording, created in samples:
        loaded[key] = {
            "id": key, "camera_id": camera, "captured_epoch": captured, "source": source,
            "status": status, "snapshot_path": snapshot, "recording_path": recording,
            "created_at": created, "metadata": json.loads(metadata),
            "observations": [], "observation_ids": [], "created": True,
        }
    witnesses = {}
    for measurement, sample, payload, _ in measurements:
        witnesses.setdefault(sample, {}).setdefault(measurement, payload)
    for key, values in witnesses.items():
        loaded[key]["metadata"]["activity_witnesses"] = [json.loads(values[mid]) for mid in sorted(values)]

    def order(pair):
        observation, _ = pair
        return observation[2], observation[0]  # captured_epoch, id

    for observation, (key, _) in sorted(zip(observations, links, strict=True), key=order):
        oid, _, _, payload, snapshot, recording = observation
        loaded[key]["observations"].append({
            **json.loads(payload), "id": oid, "snapshot_path": snapshot, "recording_path": recording,
        })
        loaded[key]["observation_ids"].append(oid)
    return loaded


def _insert_rows(conn, statement, rows):
    # Bound parameters preserve exact REAL capture times. Stay under 999
    # variables even for the widest row (nine columns).
    for start in range(0, len(rows), 100):
        page = rows[start:start + 100]
        values = "(" + ",".join("?" * len(page[0])) + ")"
        conn.execute(statement + ",".join([values] * len(page)), [v for row in page for v in row])


class EventStoreSceneAcquisitionMixin:
    # The standalone acquisition ledger has no event store, recording
    # ownership or attachment projection. EventStore overrides this method.
    _recordings = None

    def _observation_recording(self, path):
        if self._recordings is not None:
            return self._recordings.portable(path)
        return portable_media_path(self.storage_dir, path)

    @contextmanager
    def _recording_write(self, path, objects):
        with self._lock, self._connect() as conn:
            yield conn

    def _init_scene_acquisition_db(self):
        with self._lock, self._connect() as conn:
            conn.executescript("""
                create table if not exists acquired_samples (
                    id text primary key, camera_id text not null, captured_epoch real not null,
                    source text not null, status text not null check(status in ('complete','failed')),
                    metadata_json text not null, snapshot_path text not null, recording_path text not null,
                    created_at real not null
                );
                create index if not exists acquired_sample_camera_id on acquired_samples(camera_id,captured_epoch,id);
                create index if not exists acquired_sample_snapshot on acquired_samples(snapshot_path);
                create table if not exists scene_activity_measurements (
                    id text primary key, sample_id text not null references acquired_samples(id),
                    payload_json text not null, created_at real not null
                );
                create index if not exists scene_measurement_sample on scene_activity_measurements(sample_id);
                create table if not exists acquired_observations (
                    id text primary key, camera_id text not null, captured_epoch real not null,
                    payload_json text not null, snapshot_path text not null, recording_path text not null
                );
                create index if not exists acquired_observation_camera on acquired_observations(camera_id,captured_epoch,id);
                create index if not exists acquired_observation_snapshot on acquired_observations(snapshot_path);
                create index if not exists acquired_observation_recording
                    on acquired_observations(recording_path) where recording_path != '';
                create table if not exists acquired_sample_observations (
                    sample_id text not null references acquired_samples(id),
                    observation_id text not null references acquired_observations(id),
                    primary key(sample_id,observation_id)
                );
                -- Database retention keeps an observation while any sample links it.
                create index if not exists acquired_sample_observation_observation
                    on acquired_sample_observations(observation_id);
                create table if not exists acquired_sample_events (
                    sample_id text not null references acquired_samples(id), event_id integer not null,
                    primary key(sample_id,event_id)
                );
                -- No query looks these links up by event.
                drop index if exists acquired_source_event;
                create table if not exists scene_activity_decisions (
                    id text primary key, camera_id text not null, sample_ids_json text not null,
                    verdict text not null check(verdict in ('pending','supported','unsupported','incomplete')),
                    activity_epoch real, reason text not null, policy_version text not null,
                    evidence_json text not null, created_at real not null
                );
                create index if not exists scene_activity_pending on scene_activity_decisions(camera_id,verdict,activity_epoch);
                create table if not exists scene_decision_samples (
                    decision_id text not null references scene_activity_decisions(id) on delete cascade,
                    sample_id text not null,
                    primary key(decision_id,sample_id)
                );
                create index if not exists scene_decision_sample
                    on scene_decision_samples(sample_id,decision_id);
            """ + ";\n".join(DECISION_TRIGGERS) + """;
                create table if not exists scene_activity_admissions (
                    decision_id text primary key references scene_activity_decisions(id),
                    event_id integer not null, episode_id text not null, created_at real not null
                );
                create index if not exists scene_activity_admission_episode
                    on scene_activity_admissions(episode_id,decision_id);
                create table if not exists scene_candidate_jobs (
                    id text primary key, camera_id text not null, start_epoch real not null,
                    end_epoch real not null, seed_sample_ids_json text not null,
                    deadline_epoch real not null, available_at_epoch real not null,
                    state text not null, attempts integer not null default 0,
                    lease_owner text not null default '', lease_token integer not null default 0,
                    lease_expires_at_epoch real, generation integer not null default 1,
                    lease_generation integer not null default 0, reason text not null default '',
                    decision_id text, created_at real not null, updated_at real not null
                );
                create index if not exists scene_candidate_due on scene_candidate_jobs(camera_id,state,available_at_epoch);
                create table if not exists scene_candidate_seeds (
                    sample_id text primary key references acquired_samples(id),
                    candidate_id text not null references scene_candidate_jobs(id)
                );
                create table if not exists scene_candidate_admissions (
                    candidate_id text not null references scene_candidate_jobs(id),
                    generation integer not null, decision_id text not null references scene_activity_decisions(id),
                    event_id integer not null references events(id),
                    primary key(candidate_id,generation)
                );
                -- Foreign-key checks on database-retention deletes look these up.
                create index if not exists scene_candidate_seed_candidate
                    on scene_candidate_seeds(candidate_id);
                create index if not exists scene_candidate_admission_decision
                    on scene_candidate_admissions(decision_id);
                create table if not exists acquired_expired_snapshots (snapshot_path text primary key);
            """)
            create_index_logged(
                conn, "scene_candidate_job_decision",
                "create index if not exists scene_candidate_job_decision "
                "on scene_candidate_jobs(decision_id) where decision_id is not null",
            )

    @staticmethod
    def _sample_payload(conn, sample_id):
        row = conn.execute("select * from acquired_samples where id=?", (sample_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        witnesses = [json.loads(r[0]) for r in conn.execute("select payload_json from scene_activity_measurements where sample_id=? order by id", (sample_id,))]
        if witnesses:
            result["metadata"]["activity_witnesses"] = witnesses
        rows = conn.execute("select o.* from acquired_observations o join acquired_sample_observations a "
                            "on a.observation_id=o.id where a.sample_id=? order by o.captured_epoch,o.id", (sample_id,)).fetchall()
        result["observations"] = [{**json.loads(o["payload_json"]), "id": o["id"],
                                   "snapshot_path": o["snapshot_path"], "recording_path": o["recording_path"]} for o in rows]
        result["observation_ids"] = [o["id"] for o in rows]
        return result

    @staticmethod
    def _sample_payloads(conn, sample_ids):
        """Load a bounded page of samples without per-sample SQL round trips."""
        identifiers = list(dict.fromkeys(str(value) for value in sample_ids if value))
        if not identifiers:
            return []
        # sqlite3 releases the interpreter lock for each column it converts.
        # Transfer the bounded page once, preserving original JSON text, ID
        # order, double precision times and the two independent child orders.
        rows = conn.execute(
            "select json_group_array(json_array(s.id,s.camera_id,printf('%!.26g',s.captured_epoch),"
            "s.source,s.status,s.metadata_json,s.snapshot_path,s.recording_path,printf('%!.26g',s.created_at),"
            "json((select json_group_array(payload_json) from ("
            "select payload_json from scene_activity_measurements where sample_id=s.id order by id))),"
            "json((select json_group_array(json_array(id,payload_json,snapshot_path,recording_path)) from ("
            "select o.id,o.payload_json,o.snapshot_path,o.recording_path "
            "from acquired_sample_observations a join acquired_observations o on o.id=a.observation_id "
            "where a.sample_id=s.id order by o.captured_epoch,o.id))))) "
            "from json_each(?) k cross join acquired_samples s on s.id=k.value", (_json(identifiers),),
        ).fetchone()[0]
        samples = {}
        for key, camera, captured, source, status, metadata, snapshot, movie, created, witnesses, items in json.loads(rows):
            details = json.loads(metadata)
            if witnesses:
                details["activity_witnesses"] = [json.loads(text) for text in witnesses]
            samples[key] = {
                "id": key, "camera_id": camera, "captured_epoch": float(captured), "source": source, "status": status,
                "snapshot_path": snapshot, "recording_path": movie, "created_at": float(created), "metadata": details,
                "observations": [{**json.loads(payload), "id": oid, "snapshot_path": image, "recording_path": path}
                                 for oid, payload, image, path in items],
                "observation_ids": [item[0] for item in items],
            }
        return [samples[key] for key in identifiers if key in samples]

    def _samples_by_id(self, conn, sample_ids):
        ids = list(dict.fromkeys(str(key) for key in sample_ids if key is not None))
        return {s["id"]: s for start in range(0, len(ids), 500)
                for s in self._sample_payloads(conn, ids[start:start + 500])}

    def scene_sample(self, sample_id):
        # Reuse statements, but keep the post-acquisition read independent
        # of any older snapshot still held by a queue probe on this thread.
        with polling_connection(self.db_path, purpose="scene_sample") as conn:
            return self._sample_payload(conn, sample_id)

    _scene_sample = _sample_payload

    def _scene_samples(self, conn, camera_id, start_epoch, end_epoch, *, limit=200, after_id=""):
        rows=conn.execute("select id from acquired_samples where camera_id=? and captured_epoch>=? "
                          "and captured_epoch<=? and id>? order by id limit ?",
                          (camera_id,_epoch(start_epoch),_epoch(end_epoch),after_id,max(1,min(int(limit),1000)))).fetchall()
        return self._sample_payloads(conn, [row[0] for row in rows])

    def scene_acquired_observation(self, observation_id):
        with self._connect() as conn:
            row=conn.execute("select * from acquired_observations where id=?",(observation_id,)).fetchone()
            return dict(row) if row else None

    def _acquired_media_path(self, conn, path):
        path = portable_media_path(self.storage_dir, str(path or ""))
        has_claims = path and conn.execute(
            "select 1 from sqlite_master where type='table' and name='media_deletion_claims'"
        ).fetchone()
        if has_claims and self._snapshot_deletion_claimed(conn, path):
            return ""
        if path and conn.execute("select 1 from acquired_expired_snapshots where snapshot_path=?", (path,)).fetchone():
            return ""
        if path and conn.execute("select 1 from sqlite_master where name='scene_expired_snapshots'").fetchone():
            if conn.execute("select 1 from scene_expired_snapshots where snapshot_path=?", (path,)).fetchone():
                return ""
        return path

    def _register_acquired_snapshot(self, conn, path, camera_id, captured, size_bytes=0):
        if path and conn.execute("select 1 from sqlite_master where name='scene_snapshot_assets'").fetchone():
            from datetime import datetime, timezone
            conn.execute("insert into scene_snapshot_assets values(?,?,?,?) on conflict(snapshot_path) do update "
                         "set created_at=max(created_at,excluded.created_at),snapshot_size_bytes=max(snapshot_size_bytes,excluded.snapshot_size_bytes)",
                         (path, camera_id, datetime.fromtimestamp(captured, timezone.utc).isoformat(),max(0,int(size_bytes or 0))))

    @staticmethod
    def _record_activity_measurements(conn, sample_id, metadata):
        inserted = 0
        for values in _measurement_values(sample_id, metadata):
            inserted += conn.execute("insert or ignore into scene_activity_measurements values(?,?,?,?)",
                                     (*values, time.time())).rowcount
        return inserted

    def _acquire_new_frames(self, conn, frames, camera_id, event_id, recording_path, prepared=None,
                            *, minimum=2):
        """Acquire fresh, independent frames together inside the event writer.

        Existing samples need replay and variant handling. Shared detections,
        snapshots and refused media need the ordinary per-observation path.
        Only write after checking every ID while holding the same writer.
        """
        if len(frames) < minimum or not camera_id:
            return {}
        existing = {r[0] for r in conn.execute(
            "select id from acquired_samples where id in (select value from json_each(?))",
            (_json(list(frames)),))}
        if len(frames) - len(existing) < minimum:
            return {}
        with _acquisition_phase(conn, "media"):
            recording = self._observation_recording(recording_path)
        verified_movies = set()
        samples, observations, links, measurements = [], [], [], []
        seen = set()
        for key, (captured, source, metadata, items) in frames.items():
            if key in existing:
                continue
            captured = _epoch(captured)
            frame = (prepared[key] if prepared is not None else
                     _acquisition_frame(camera_id, key, captured, metadata, items))
            if frame is None:
                return {}
            samples.append((key, camera_id, captured, source, "complete", frame.metadata, "", recording, time.time()))
            with _acquisition_phase(conn, "measurements"):
                measurements.extend((*row, time.time()) for row in frame.measurements)
            for oid, at, body, path in frame.observations:
                if oid in seen:
                    return {}
                seen.add(oid)
                with _acquisition_phase(conn, "media"):
                    movie = self._observation_recording(path or recording)
                    # Same reservation and parent event for the whole batch.
                    if movie and movie not in verified_movies:
                        if self._recordings.reason(conn, movie, event_id=event_id):
                            return {}
                        verified_movies.add(movie)
                observations.append((oid, camera_id, at, body, "", movie))
                links.append((key, oid))
        if seen and conn.execute(
                "select 1 from json_each(?) k cross join acquired_observations o on o.id=k.value limit 1",
                (_json(list(seen)),)).fetchone():
            return {}
        _insert_rows(conn, "insert into acquired_samples values ", samples)
        with _acquisition_phase(conn, "measurements"):
            _insert_rows(conn, "insert or ignore into scene_activity_measurements values ", measurements)
        with _acquisition_phase(conn, "observations"):
            _insert_rows(conn, "insert into acquired_observations values ", observations)
            _insert_rows(conn, "insert into acquired_sample_observations values ", links)
        with _acquisition_phase(conn, "readback"):
            return _fresh_frame_payloads(samples, measurements, observations, links)

    def _acquire_scene_sample(self, conn, *, sample_id, camera_id, captured_epoch, source, status,
                              observations, metadata=None, snapshot_path="", recording_path="",
                              request_confirmation=None, recording_event_id=None, prefetched=None):
        # recording_event_id names the incident this sample is projected
        # from. Its observations may keep that incident's own durable link
        # without a fresh reservation, exactly as its scene observations do.
        if not sample_id or not camera_id or not source or status not in {"complete", "failed"}:
            raise ValueError("sample identity, camera, source and valid status required")
        captured_epoch = _epoch(captured_epoch)
        existing = (prefetched or {}).get(sample_id) or self._sample_payload(conn, sample_id)
        if existing:
            if (existing["camera_id"], existing["captured_epoch"], existing["source"]) != (camera_id, captured_epoch, source):
                raise ValueError("acquisition identity collision")
            with _acquisition_phase(conn, "measurements"):
                refresh = self._record_activity_measurements(conn, sample_id, metadata) > 0
            with _acquisition_phase(conn, "media"):
                snapshot = self._acquired_media_path(conn, snapshot_path)
                if snapshot and not existing["snapshot_path"]:
                    refresh = True
                    conn.execute("update acquired_samples set snapshot_path=? where id=?",
                                 (snapshot, sample_id))
                    conn.execute(REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL, (snapshot, sample_id))
                    self._register_acquired_snapshot(conn, snapshot, camera_id, captured_epoch,
                                                     (metadata or {}).get("snapshot_size_bytes", 0))
            if self._recordings and getattr(conn, "recording_verdicts", None):
                for item in existing["observations"]:
                    if not item["recording_path"] and self._recordings.retry(conn, "acquired_id", item["id"]):
                        refresh = True
            if self._recordings and recording_event_id is not None:
                # An earlier projection of this incident may have refused
                # its own verified link. The loaded rows already show which.
                unlinked = [item["id"] for item in existing["observations"] if not item["recording_path"]]
                inherited = self._observation_recording(recording_path) if unlinked else ""
                refused = self._recordings.restorable(conn, "acquired_id", unlinked, inherited)
                if refused and not self._recordings.reason(conn, inherited, event_id=recording_event_id):
                    for key in refused:
                        if self._recordings.restore(conn, "acquired_id", key, inherited):
                            refresh = True
            if request_confirmation:
                self._enqueue_scene_candidate(conn, camera_id, seed_sample_id=sample_id, **request_confirmation)
            if refresh:
                with _acquisition_phase(conn, "readback"):
                    existing = self._sample_payload(conn, sample_id)
            return {**existing, "created": False}
        if status == "failed" and observations:
            raise ValueError("failed acquisition cannot contain detections")
        with _acquisition_phase(conn, "media"):
            snapshot = self._acquired_media_path(conn, snapshot_path)
            recording = self._observation_recording(recording_path)
        conn.execute("insert into acquired_samples values(?,?,?,?,?,?,?,?,?)",
                     (sample_id,camera_id,captured_epoch,source,status,_json(metadata or {}),snapshot,recording,time.time()))
        with _acquisition_phase(conn, "measurements"):
            self._record_activity_measurements(conn, sample_id, metadata)
        with _acquisition_phase(conn, "media"):
            self._register_acquired_snapshot(conn, snapshot, camera_id, captured_epoch,
                                             (metadata or {}).get("snapshot_size_bytes", 0))
        for raw in observations:
            observation_id, at, item = _observation_row(camera_id, captured_epoch, raw)
            with _acquisition_phase(conn, "media"):
                image = self._acquired_media_path(conn, item.pop("snapshot_path", ""))
                movie = self._observation_recording(item.pop("recording_path", "") or recording)
            with _acquisition_phase(conn, "observations"):
                reason = (self._recordings.reason(conn, movie, event_id=recording_event_id)
                          if self._recordings else "")
                created = conn.execute("insert or ignore into acquired_observations values(?,?,?,?,?,?)",
                                       (observation_id,camera_id,at,_json(item),image,"" if reason else movie))
                if created.rowcount and reason:
                    self._recordings.record_issue(conn, "acquired_id", observation_id, movie, reason)
                elif not created.rowcount and self._recordings and movie and not reason:
                    if not self._recordings.retry(conn, "acquired_id", observation_id):
                        self._recordings.restore(conn, "acquired_id", observation_id, movie)
            # Later media can fill the snapshot on the first retained detection.
            if image:
                with _acquisition_phase(conn, "media"):
                    conn.execute("update acquired_observations set snapshot_path=? where id=? and snapshot_path=''",
                                 (image, observation_id))
                    self._register_acquired_snapshot(conn, image, camera_id, at, item.get("snapshot_size_bytes", 0))
            with _acquisition_phase(conn, "observations"):
                conn.execute("insert into acquired_sample_observations values(?,?) on conflict do nothing",
                             (sample_id, observation_id))
        if request_confirmation:
            self._enqueue_scene_candidate(conn, camera_id, seed_sample_id=sample_id, **request_confirmation)
        with _acquisition_phase(conn, "readback"):
            sample = self._sample_payload(conn, sample_id)
        return {**sample, "created": True}

    def acquire_scene_sample(self, **kwargs):
        kwargs["observations"] = list(kwargs["observations"])
        with self._recording_write(kwargs.get("recording_path") or "", kwargs["observations"]) as conn:
            if isinstance(conn, MainDatabaseConnection):
                conn.profile_phases(*ACQUISITION_PROFILE_FIELDS)
            conn.execute("begin immediate")
            if isinstance(conn, MainDatabaseConnection) and kwargs.get("source") == "recorded_main":
                conn.prepare_without_authorizer()
                with scene_write_statements():
                    return self._acquire_scene_sample(conn, prefetched=None, **kwargs)
            return self._acquire_scene_sample(conn, prefetched=None, **kwargs)

    def scene_acquired_observations(self, camera_id, start_epoch, end_epoch, *, limit=200, after_id=""):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("select * from acquired_observations where camera_id=? "
                        "and captured_epoch>=? and captured_epoch<=? and id>? order by id limit ?",
                        (camera_id,_epoch(start_epoch),_epoch(end_epoch),after_id,max(1,min(int(limit),1000))))]

    @staticmethod
    def _activity_payload(row):
        if row is None:
            return None
        result = dict(row)
        result["sample_ids"] = json.loads(result.pop("sample_ids_json"))
        result["evidence"] = json.loads(result.pop("evidence_json"))
        return result

    def _record_scene_activity_decision(self, conn, *, decision_id, sample_ids, verdict, activity_epoch,
                                        reason, policy_version, evidence=None):
        sample_ids = sorted(set(sample_ids))
        if not decision_id or not sample_ids or verdict not in {"pending","supported","unsupported","incomplete"}:
            raise ValueError("decision identity, source samples and valid verdict required")
        # Overlapping activity can carry thousands of earlier samples. Check
        # them all under this writer without returning one Python row per ID.
        encoded_ids = _json(sample_ids)
        matched, camera, last_camera = conn.execute(
            "select count(camera_id),min(camera_id collate binary),max(camera_id collate binary) "
            "from acquired_samples where id in (select value from json_each(?))", (encoded_ids,),
        ).fetchone()
        if matched != len(sample_ids) or camera != last_camera:
            raise ValueError("decision samples must exist and belong to one camera")
        activity_epoch = _epoch(activity_epoch) if verdict == "supported" else None
        values = (decision_id,camera,encoded_ids,verdict,activity_epoch,str(reason),str(policy_version),_json(evidence or {}))
        previous = conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone()
        if previous and tuple(previous)[:-1] != values:
            raise ValueError("activity decision identity collision")
        conn.execute("insert or ignore into scene_activity_decisions values(?,?,?,?,?,?,?,?,?)",(*values,time.time()))
        return self._activity_payload(conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone())

    def record_scene_activity_decision(self, **kwargs):
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            return self._record_scene_activity_decision(conn, **kwargs)

    def scene_activity_decision(self, decision_id):
        with self._connect() as conn:
            return self._activity_payload(conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone())

    def scene_pending_activity_decisions(self, camera_id="", *, limit=100):
        with self._connect() as conn:
            return [self._activity_payload(row) for row in conn.execute(
                "select d.* from scene_activity_decisions d left join scene_activity_admissions a on a.decision_id=d.id "
                "where a.decision_id is null and d.verdict='supported' " + ("and d.camera_id=? " if camera_id else "") +
                "order by d.activity_epoch,d.id limit ?", (*((camera_id,) if camera_id else ()),max(1,min(int(limit),1000))))]

    @staticmethod
    def _link_scene_acquisitions(conn, *, sample_ids, event_id):
        """Link one batch, validating the whole set before inserting any link."""
        keys = list(dict.fromkeys(sample_ids))
        if not keys:
            return
        encoded = _json(keys)
        if conn.execute("select 1 from json_each(?) k where not exists "
                        "(select 1 from acquired_samples s where s.id=k.value) limit 1", (encoded,)).fetchone():
            raise LookupError("sample not found")
        conn.execute("insert or ignore into acquired_sample_events(sample_id,event_id) "
                     "select value,? from json_each(?)", (event_id, encoded))

    def _admit_scene_activity(self, conn, *, decision_id, event_id, episode_id):
        decision = conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone()
        if decision is None or decision["verdict"] != "supported":
            raise ValueError("only supported activity can be admitted")
        prior = conn.execute("select * from scene_activity_admissions where decision_id=?",(decision_id,)).fetchone()
        if prior and (prior["event_id"],prior["episode_id"]) != (event_id,episode_id):
            raise ValueError("activity already admitted elsewhere")
        conn.execute("insert or ignore into scene_activity_admissions values(?,?,?,?)",(decision_id,event_id,episode_id,time.time()))
        self._link_scene_acquisitions(conn, sample_ids=json.loads(decision["sample_ids_json"]), event_id=event_id)

    @staticmethod
    def _candidate_payload(row):
        if row is None:
            return None
        result = dict(row)
        result["seed_sample_ids"] = json.loads(result.pop("seed_sample_ids_json"))
        return result

    def _enqueue_scene_candidate(self, conn, camera_id, *, seed_sample_id, start_epoch, end_epoch,
                                  deadline_epoch, available_at_epoch=None):
        start_epoch,end_epoch,deadline_epoch = map(_epoch,(start_epoch,end_epoch,deadline_epoch))
        if end_epoch < start_epoch or end_epoch-start_epoch > SCENE_CONFIRMATION_MAX_WINDOW_SECONDS:
            raise ValueError("candidate verification window must span at most 40 seconds")
        sample = conn.execute("select camera_id,captured_epoch,source from acquired_samples where id=?",(seed_sample_id,)).fetchone()
        if sample is None or sample[0] != camera_id:
            raise ValueError("candidate seed must belong to camera")
        if sample["source"] == "live_discovery":
            previous = conn.execute("select captured_epoch from acquired_samples where camera_id=? and captured_epoch<? "
                                    "and source='live_discovery' and status='complete' order by captured_epoch desc limit 1",
                                    (camera_id,sample["captured_epoch"])).fetchone()
            if previous:
                # Include the preceding discovery instant: a person can arrive
                # between samples and then stand still throughout a short
                # near-trigger window. The detector's label change alone is
                # not proof; the recorded baseline allows physical comparison.
                start_epoch = max(end_epoch-SCENE_CONFIRMATION_MAX_WINDOW_SECONDS,min(start_epoch,previous[0]))
        now = time.time()
        duplicate = conn.execute("select j.* from scene_candidate_seeds s join scene_candidate_jobs j on j.id=s.candidate_id "
                                 "where s.sample_id=?",(seed_sample_id,)).fetchone()
        if duplicate:
            return self._candidate_payload(duplicate)
        prior = conn.execute("select * from scene_candidate_jobs where camera_id=? and state in ('pending','running') "
                             "and deadline_epoch>? and start_epoch<=? and end_epoch>=? and max(end_epoch,?)-min(start_epoch,?)<=? "
                             "order by created_at limit 1",(camera_id,now,end_epoch,start_epoch,end_epoch,start_epoch,SCENE_CONFIRMATION_MAX_WINDOW_SECONDS)).fetchone()
        if prior:
            seeds = sorted(set(json.loads(prior["seed_sample_ids_json"])) | {seed_sample_id})
            conn.execute("update scene_candidate_jobs set start_epoch=min(start_epoch,?),end_epoch=max(end_epoch,?),"
                         "seed_sample_ids_json=?,generation=generation+1,updated_at=? where id=?",
                         (start_epoch,end_epoch,_json(seeds),now,prior["id"]))
            job_id = prior["id"]
        else:
            job_id = "candidate-"+uuid.uuid4().hex
            conn.execute("insert into scene_candidate_jobs(id,camera_id,start_epoch,end_epoch,seed_sample_ids_json,"
                         "deadline_epoch,available_at_epoch,state,created_at,updated_at) values(?,?,?,?,?,?,?,'pending',?,?)",
                         (job_id,camera_id,start_epoch,end_epoch,_json([seed_sample_id]),deadline_epoch,
                          now if available_at_epoch is None else _epoch(available_at_epoch),now,now))
        conn.execute("insert into scene_candidate_seeds values(?,?)", (seed_sample_id,job_id))
        return self._candidate_payload(conn.execute("select * from scene_candidate_jobs where id=?",(job_id,)).fetchone())

    def enqueue_scene_candidate(self, camera_id, **kwargs):
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            return self._enqueue_scene_candidate(conn,camera_id,**kwargs)

    def scene_candidate_admission(self, candidate_id, generation):
        """Recover committed admission before replaying any inference or alerts."""
        with self._connect() as conn:
            row = conn.execute("select a.decision_id,e.* from scene_candidate_admissions a "
                               "join events e on e.id=a.event_id where a.candidate_id=? and a.generation=?",
                               (candidate_id,generation)).fetchone()
            return dict(row) if row else None

    def claim_scene_candidate(self, camera_id, *, lease_owner, lease_seconds=60):
        if not lease_owner:
            raise ValueError("lease owner required")
        now=time.time()
        # Idle camera workers must not reserve the shared SQLite writer.
        with polling_connection(self.db_path) as conn:
            due=conn.execute("select 1 from scene_candidate_jobs where camera_id=? and state in ('pending','running') "
                             "and (lease_expires_at_epoch is null or lease_expires_at_epoch<=?) "
                             "and (available_at_epoch<=? or deadline_epoch<=?) limit 1",(camera_id,now,now,now)).fetchone()
        if due is None:
            return None
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            # The probe may have waited for both the event lock and the
            # SQLite writer. Its timestamp cannot authorize a lease.
            now = time.time()
            expired=conn.execute("select * from scene_candidate_jobs where camera_id=? "
                                 "and state in ('pending','running') and deadline_epoch<=? "
                                 "and (lease_expires_at_epoch is null or lease_expires_at_epoch<=?)",(camera_id,now,now)).fetchall()
            for job in expired:
                decision_id=job["id"]+":deadline"
                self._record_scene_activity_decision(conn,decision_id=decision_id,
                    sample_ids=json.loads(job["seed_sample_ids_json"]),verdict="incomplete",
                    activity_epoch=None,reason="verification_deadline",policy_version="verification_lifecycle_v1")
                conn.execute("update scene_candidate_jobs set state='incomplete',reason='verification_deadline',"
                             "decision_id=case when exists(select 1 from scene_activity_admissions a where a.decision_id=scene_candidate_jobs.decision_id) "
                             "then decision_id else ? end,lease_owner='',lease_expires_at_epoch=null,updated_at=? where id=?",(decision_id,now,job["id"]))
            # Recording the expired candidates can itself cross a deadline.
            now = time.time()
            row=conn.execute("select * from scene_candidate_jobs where camera_id=? and state in ('pending','running') "
                             "and available_at_epoch<=? and deadline_epoch>? "
                             "and (lease_expires_at_epoch is null or lease_expires_at_epoch<=?) "
                             "order by available_at_epoch,created_at limit 1",(camera_id,now,now,now)).fetchone()
            # Use one timestamp for eligibility and issuance, including
            # after a clock step while the ordered lookup was running.
            now = time.time()
            if (row is None or not row["available_at_epoch"] <= now < row["deadline_epoch"]
                    or (row["lease_expires_at_epoch"] is not None and row["lease_expires_at_epoch"] > now)):
                return None
            conn.execute("update scene_candidate_jobs set state='running',attempts=attempts+1,lease_owner=?,"
                         "lease_token=lease_token+1,lease_generation=generation,lease_expires_at_epoch=?,updated_at=? where id=?",
                         (lease_owner,min(row["deadline_epoch"],now+max(1,float(lease_seconds))),now,row["id"]))
            return self._candidate_payload(conn.execute("select * from scene_candidate_jobs where id=?",(row["id"],)).fetchone())

    @staticmethod
    def assert_scene_candidate_lease(conn, candidate_id, lease_owner, lease_token):
        row=conn.execute("select * from scene_candidate_jobs where id=? and state='running' and lease_owner=? "
                         "and lease_token=? and lease_expires_at_epoch>?",
                         (candidate_id,lease_owner,lease_token,time.time())).fetchone()
        # The owner and token are protected by the writer. The lease clock
        # can still cross expiry while SQLite fetches the candidate.
        if row is None or row["lease_expires_at_epoch"] <= time.time():
            raise SceneCandidateLeaseExpired("candidate verification lease expired or superseded")
        return dict(row)

    def finish_scene_candidate(self, candidate_id, *, lease_owner, lease_token, decision_id):
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            now = time.time()
            job=conn.execute("select * from scene_candidate_jobs where id=? and state='running' and lease_owner=? "
                             "and lease_token=? and lease_expires_at_epoch>?",(candidate_id,lease_owner,lease_token,now)).fetchone()
            if job is None:
                return False
            decision=conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone()
            if decision is None or decision["camera_id"] != job["camera_id"]:
                raise ValueError("candidate requires a recorded decision from its camera")
            if (job["generation"] == job["lease_generation"] and
                    not set(json.loads(job["seed_sample_ids_json"])) <= set(json.loads(decision["sample_ids_json"]))):
                raise ValueError("decision must reference all claimed candidate evidence")
            now = time.time()
            if job["lease_expires_at_epoch"] <= now:
                return False
            state = "complete" if decision["verdict"] in {"supported","unsupported"} else "incomplete"
            if job["generation"] != job["lease_generation"]:
                state="pending" if now < job["deadline_epoch"] else "incomplete"
            conn.execute("update scene_candidate_jobs set state=?,decision_id=?,reason=?,lease_owner='',"
                         "lease_expires_at_epoch=null,available_at_epoch=?,updated_at=? where id=?",
                         (state,decision_id,decision["reason"],now,now,candidate_id))
            return True

    def defer_scene_candidate(self, candidate_id, *, lease_owner, lease_token, reason, retry_delay_seconds=15):
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            now = time.time()
            return bool(conn.execute("update scene_candidate_jobs set state=case when deadline_epoch<=? then 'incomplete' else 'pending' end,"
                         "reason=?,available_at_epoch=?,lease_owner='',lease_expires_at_epoch=null,updated_at=? "
                         "where id=? and state='running' and lease_owner=? and lease_token=? and lease_expires_at_epoch>?",
                         (now,str(reason),now+max(0,float(retry_delay_seconds)),now,candidate_id,lease_owner,lease_token,now)).rowcount)

    def _expire_acquired_snapshots(self, conn, paths):
        for path in paths:
            conn.execute("insert or ignore into acquired_expired_snapshots values(?)",(path,))
            conn.execute("update acquired_samples set snapshot_path='' where snapshot_path=?",(path,))
            conn.execute("update acquired_observations set snapshot_path='' where snapshot_path=?",(path,))
