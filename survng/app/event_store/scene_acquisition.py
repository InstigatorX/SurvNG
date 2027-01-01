"""Acquisition and verification ownership independent of incident admission."""
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from contextlib import contextmanager, nullcontext
from itertools import batched

from ..database_polling import polling_connection
from ..incident_utils import portable_media_path
from ..main_database import MainDatabaseConnection, create_index_logged
from ..perf_samples import ACQUISITION_PROFILE_FIELDS
from ..scene_identity import observation_identity
from ..scene_verification import next_verification_at
from ..schema_contracts import DECISION_TRIGGERS

# Five evenly spaced confirmation frames must remain close enough for the
# ten-second physical comparison horizon. Longer activity uses later jobs.
SCENE_CONFIRMATION_MAX_WINDOW_SECONDS = 40.0
# A speculative attempt may miss a segment that is still being finalized.
# Reserve a turn for the first check and one retry, never an unbounded series.
SCENE_PRIORITY_ATTEMPTS = 2
_PRIORITY_CANDIDATE_FILTER = f"and attempts<{SCENE_PRIORITY_ATTEMPTS} and decision_id is null "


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


def _measurement_rows(sample_id, metadata, known=()):
    now = time.time()
    rows = []
    for witness in (metadata or {}).get("activity_witnesses", []):
        raw = _json(witness)
        if raw not in known:
            rows.append((hashlib.sha256(_json([sample_id,witness]).encode()).hexdigest(),sample_id,raw,now))
    return rows


def _acquisition_phase(conn, phase):
    # The acquisition ledger can also run on a plain SQLite connection.
    if isinstance(conn, MainDatabaseConnection):
        return conn.time_phase(f"acquire_{phase}_ms", sql_field=f"acquire_{phase}_sql_ms")
    return nullcontext()


def packed_rows(conn, columns, source, parameters=()):
    """Read text and integer columns of many rows in one SQLite step.

    SQLite releases the GIL for every row it returns. While detector threads
    are busy, each release can cost the shared writer a whole switch interval.
    Never pack a REAL column: its decimal form may not restore the exact value.
    """
    packed = conn.execute(
        f"select json_group_array(json_array({columns})) from (select {columns} from {source})", parameters,
    ).fetchone()[0]
    return json.loads(packed)


def insert_rows(conn, statement, rows):
    """Insert rows with one statement per page; return how many were written.

    SQLite releases the GIL for every step, so one insert per row lets busy
    detector threads delay the shared writer once per row. Values stay bound,
    which keeps timestamps exact.
    """
    written = 0
    for offset in range(0, len(rows), 200):
        page = rows[offset:offset + 200]
        marks = "(" + ",".join("?" * len(page[0])) + ")"
        head, _, conflict = statement.partition(" on conflict")
        written += max(0, conn.execute(
            head + " values" + ",".join([marks] * len(page)) + (" on conflict" + conflict if conflict else ""),
            [value for row in page for value in row],
        ).rowcount)
    return written


class SampleBatch:
    """Stored samples one event replays, read once instead of once per sample.

    A write to a sample can change observations other samples share, so those
    are forgotten and read again when their turn comes.
    """

    def __init__(self, store, conn, sample_ids, recording, observation_ids=()):
        identifiers = list(dict.fromkeys(sample_ids))
        self.measured = {}
        self._samples = dict.fromkeys(identifiers)
        for sample in store._sample_payloads(conn, identifiers, measured=self.measured):
            self._samples[sample["id"]] = sample
        # The rare attachment repairs, found for every sample together.
        self.retryable, self.refused = set(), set()
        recordings = store._recordings
        observations = {o["id"]: o for s in self._samples.values() if s for o in s["observations"]}
        if recordings and observations:
            if getattr(conn, "recording_verdicts", None):
                self.retryable.update(recordings.retryable(conn, "acquired_id", list(observations)))
            unlinked = [key for key, item in observations.items() if not item["recording_path"]]
            if unlinked:
                self.refused.update(recordings.restorable(
                    conn, "acquired_id", unlinked, store._observation_recording(recording)))
        self._conn = conn
        # Parents before children, each with the phase its time is reported under.
        self._pending = {
            "insert into acquired_samples": ("observations", []),
            "insert or ignore into scene_activity_measurements": ("measurements", []),
            "insert into acquired_observations": ("observations", []),
            "insert or ignore into acquired_sample_observations": ("observations", []),
        }
        self._stored = {}
        if observation_ids:
            self._stored = dict.fromkeys(observation_ids, False)
            self._stored.update((row[0], True) for row in packed_rows(
                conn, "id", "acquired_observations where id in (select value from json_each(?))",
                (_json(list(self._stored)),)))

    def defer(self, sample, measurements, observations, links):
        """Hold a sample of entirely new observations, to insert it with its neighbors."""
        for (_, rows), added in zip(self._pending.values(), ([sample], measurements, observations, links)):
            rows.extend(added)

    def write(self):
        for statement, (phase, rows) in self._pending.items():
            with _acquisition_phase(self._conn, phase):
                insert_rows(self._conn, statement, rows)
            rows.clear()

    def stored_observations(self, identifiers):
        """Which of a new sample's observations another sample already has."""
        unread = [key for key in identifiers if key not in self._stored]
        if unread:
            self.write()
            found = {row[0] for row in packed_rows(
                self._conn, "id", "acquired_observations where id in (select value from json_each(?))", (_json(unread),))}
            self._stored.update((key, key in found) for key in unread)
        retained = {key for key in identifiers if self._stored[key]}
        self._stored.update(dict.fromkeys(identifiers, True))
        return retained

    def knows(self, sample_id):
        return sample_id in self._samples

    def get(self, sample_id):
        return self._samples[sample_id]

    def changed(self, sample_id, observation_ids):
        touched = set(observation_ids)
        self._samples = {
            key: sample for key, sample in self._samples.items()
            if key != sample_id and not (sample and touched.intersection(sample["observation_ids"]))
        }


class SceneCandidateLeaseLost(ValueError):
    """Another claim or the deadline ended this verification attempt."""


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
            # Linking a recognized face reads its event's activity while other
            # writers wait. Without this it reads every admission ever made.
            create_index_logged(
                conn, "scene_activity_admission_event",
                "create index if not exists scene_activity_admission_event "
                "on scene_activity_admissions(event_id,decision_id)",
            )

    @staticmethod
    def _sample_payload(conn, sample_id, *, measured=None):
        samples = EventStoreSceneAcquisitionMixin._sample_payloads(conn, [sample_id], measured=measured)
        return samples[0] if samples else None

    @staticmethod
    def _sample_payloads(conn, sample_ids, *, measured=None):
        """Load a bounded page of samples without per-sample SQL round trips.

        ``measured`` receives each sample's stored measurement documents.
        """
        identifiers = list(dict.fromkeys(str(value) for value in sample_ids if value))
        if not identifiers:
            return []
        placeholders = ",".join("?" for _ in identifiers)
        samples = {
            str(row["id"]): dict(row)
            for row in conn.execute(
                f"select * from acquired_samples where id in ({placeholders})",
                identifiers,
            )
        }
        for sample in samples.values():
            sample["metadata"] = json.loads(sample.pop("metadata_json"))
            sample["observations"] = []
            sample["observation_ids"] = []
        witnesses = {key: [] for key in samples}
        for key, payload in packed_rows(
            conn, "sample_id,payload_json",
            f"scene_activity_measurements where sample_id in ({placeholders}) order by sample_id,id",
            identifiers,
        ):
            if key in witnesses:
                witnesses[key].append(json.loads(payload))
                if measured is not None:
                    measured.setdefault(key, set()).add(payload)
        for key, values in witnesses.items():
            if values:
                samples[key]["metadata"]["activity_witnesses"] = values
        for key, observation_id, payload, snapshot, recording in packed_rows(
            conn, "sample_id,id,payload_json,snapshot_path,recording_path",
            "acquired_sample_observations a join acquired_observations o on o.id=a.observation_id "
            f"where a.sample_id in ({placeholders}) order by a.sample_id,o.captured_epoch,o.id",
            identifiers,
        ):
            sample = samples.get(key)
            if sample is None:
                continue
            sample["observations"].append({
                **json.loads(payload), "id": observation_id, "snapshot_path": snapshot, "recording_path": recording,
            })
            sample["observation_ids"].append(observation_id)
        return [samples[key] for key in identifiers if key in samples]

    def scene_sample(self, sample_id):
        with self._connect() as conn:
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
    def _record_activity_measurements(conn, sample_id, metadata, known=()):
        return insert_rows(conn, "insert or ignore into scene_activity_measurements",
                           _measurement_rows(sample_id, metadata, known))

    def _acquire_scene_sample(self, conn, *, sample_id, camera_id, captured_epoch, source, status,
                              observations, metadata=None, snapshot_path="", recording_path="",
                              request_confirmation=None, recording_event_id=None, batch=None):
        # recording_event_id names the incident this sample is projected
        # from. Its observations may keep that incident's own durable link
        # without a fresh reservation, exactly as its scene observations do.
        # With a SampleBatch, a created or changed sample comes back as its
        # identity only ("stale"); the caller reads those back together.
        if not sample_id or not camera_id or not source or status not in {"complete", "failed"}:
            raise ValueError("sample identity, camera, source and valid status required")
        captured_epoch = _epoch(captured_epoch)
        batched = batch is not None and batch.knows(sample_id)
        measured = batch.measured if batched else {}
        if batch is not None and not batched:
            batch.write()
        existing = batch.get(sample_id) if batched else self._sample_payload(conn, sample_id, measured=measured)
        if existing:
            if (existing["camera_id"], existing["captured_epoch"], existing["source"]) != (camera_id, captured_epoch, source):
                raise ValueError("acquisition identity collision")
            with _acquisition_phase(conn, "measurements"):
                refresh = self._record_activity_measurements(
                    conn, sample_id, metadata, measured.get(sample_id, ())) > 0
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
                pending = (batch.retryable if batched else
                           self._recordings.retryable(conn, "acquired_id", existing["observation_ids"]))
                for key in existing["observation_ids"]:
                    if key in pending and self._recordings.retry(conn, "acquired_id", key):
                        refresh = True
            if self._recordings and recording_event_id is not None:
                # An earlier projection of this incident may have refused
                # its own verified link. The loaded rows already show which.
                unlinked = [item["id"] for item in existing["observations"] if not item["recording_path"]]
                inherited = self._observation_recording(recording_path) if unlinked else ""
                refused = ([key for key in unlinked if key in batch.refused] if batched else
                           self._recordings.restorable(conn, "acquired_id", unlinked, inherited))
                if refused and not self._recordings.reason(conn, inherited, event_id=recording_event_id):
                    for key in refused:
                        if self._recordings.restore(conn, "acquired_id", key, inherited):
                            refresh = True
            if request_confirmation:
                self._enqueue_scene_candidate(conn, camera_id, seed_sample_id=sample_id, **request_confirmation)
            if refresh and batch is not None:
                batch.changed(sample_id, existing["observation_ids"])
                return {"id": sample_id, "observation_ids": existing["observation_ids"], "created": False, "stale": True}
            if refresh:
                with _acquisition_phase(conn, "readback"):
                    existing = self._sample_payload(conn, sample_id)
            return {**existing, "created": False}
        if status == "failed" and observations:
            raise ValueError("failed acquisition cannot contain detections")
        with _acquisition_phase(conn, "media"):
            snapshot = self._acquired_media_path(conn, snapshot_path)
            recording = self._observation_recording(recording_path)
        sample_row = (sample_id,camera_id,captured_epoch,source,status,_json(metadata or {}),snapshot,recording,time.time())
        with _acquisition_phase(conn, "media"):
            self._register_acquired_snapshot(conn, snapshot, camera_id, captured_epoch,
                                             (metadata or {}).get("snapshot_size_bytes", 0))
        # Every observation of one frame usually names the same files.
        images, reasons, registered = {}, {}, set()
        rows = []
        for raw in observations:
            item = dict(raw)
            at = _epoch(item.get("captured_at_epoch", item.get("frame_captured_at_epoch", captured_epoch)))
            box = item.get("box")
            if isinstance(box, dict):
                box = {key: _epoch(value) for key, value in box.items()}
                item["box"] = box
            if not item.get("label"):
                raise ValueError("acquired observation must have a label")
            observation_id = observation_identity(camera_id, at, item)
            with _acquisition_phase(conn, "media"):
                offered = str(item.pop("snapshot_path", "") or "")
                if offered not in images:
                    images[offered] = self._acquired_media_path(conn, offered)
                movie = self._observation_recording(item.pop("recording_path", "") or recording)
            with _acquisition_phase(conn, "observations"):
                if movie not in reasons:
                    reasons[movie] = (self._recordings.reason(conn, movie, event_id=recording_event_id)
                                      if self._recordings else "")
            rows.append((observation_id, at, _json(item), images[offered], movie, reasons[movie],
                         item.get("snapshot_size_bytes", 0)))
        identifiers = [row[0] for row in rows]
        links = [(sample_id, observation_id) for observation_id in identifiers]
        observation_rows = [(observation_id, camera_id, at, payload, image, "" if reason else movie)
                            for observation_id, at, payload, image, movie, reason, _ in rows]
        retained = set()
        if rows:
            with _acquisition_phase(conn, "observations"):
                retained = batch.stored_observations(identifiers) if batch is not None else {
                    row[0] for row in conn.execute(
                        "select id from acquired_observations where id in (select value from json_each(?))",
                        (_json(identifiers),))}
        if (batch is not None and not retained and not request_confirmation
                and len(set(identifiers)) == len(rows) and not any(row[5] for row in rows)):
            # Nothing here depends on a stored row, so it can wait for its neighbors.
            batch.defer(sample_row, _measurement_rows(sample_id, metadata), observation_rows, links)
            for _, at, _, image, _, _, size in rows:
                with _acquisition_phase(conn, "media"):
                    if image and (image, at, size) not in registered:
                        registered.add((image, at, size))
                        self._register_acquired_snapshot(conn, image, camera_id, at, size)
            batch.changed(sample_id, identifiers)
            return {"id": sample_id, "observation_ids": identifiers, "created": True, "stale": True}
        if batch is not None:
            batch.write()
        conn.execute("insert into acquired_samples values(?,?,?,?,?,?,?,?,?)", sample_row)
        with _acquisition_phase(conn, "measurements"):
            self._record_activity_measurements(conn, sample_id, metadata)
        with _acquisition_phase(conn, "observations"):
            insert_rows(conn, "insert or ignore into acquired_observations", observation_rows)
        for observation_id, at, _, image, movie, reason, size in rows:
            created = observation_id not in retained
            retained.add(observation_id)
            with _acquisition_phase(conn, "observations"):
                if created and reason:
                    self._recordings.record_issue(conn, "acquired_id", observation_id, movie, reason)
                elif not created and self._recordings and movie and not reason:
                    if not self._recordings.retry(conn, "acquired_id", observation_id):
                        self._recordings.restore(conn, "acquired_id", observation_id, movie)
            # Later media can fill the snapshot on the first retained detection.
            if image:
                with _acquisition_phase(conn, "media"):
                    if not created:
                        conn.execute("update acquired_observations set snapshot_path=? where id=? and snapshot_path=''",
                                     (image, observation_id))
                    if (image, at, size) not in registered:
                        registered.add((image, at, size))
                        self._register_acquired_snapshot(conn, image, camera_id, at, size)
        with _acquisition_phase(conn, "observations"):
            insert_rows(conn, "insert or ignore into acquired_sample_observations",
                        links)
        if request_confirmation:
            self._enqueue_scene_candidate(conn, camera_id, seed_sample_id=sample_id, **request_confirmation)
        if batch is not None:
            batch.changed(sample_id, identifiers)
            return {"id": sample_id, "observation_ids": identifiers, "created": True, "stale": True}
        with _acquisition_phase(conn, "readback"):
            sample = self._sample_payload(conn, sample_id)
        return {**sample, "created": True}

    def acquire_scene_sample(self, **kwargs):
        kwargs["observations"] = list(kwargs["observations"])
        with self._recording_write(kwargs.get("recording_path") or "", kwargs["observations"]) as conn:
            if isinstance(conn, MainDatabaseConnection):
                conn.profile_phases(*ACQUISITION_PROFILE_FIELDS)
            conn.execute("begin immediate")
            return self._acquire_scene_sample(conn, **kwargs)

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
        found, cameras, camera_id = conn.execute(
            "select count(*),count(distinct camera_id),min(camera_id) from acquired_samples "
            "where id in (select value from json_each(?))", (_json(sample_ids),)).fetchone()
        if found != len(sample_ids) or cameras != 1:
            raise ValueError("decision samples must exist and belong to one camera")
        activity_epoch = _epoch(activity_epoch) if verdict == "supported" else None
        values = (decision_id,camera_id,_json(sample_ids),verdict,activity_epoch,str(reason),str(policy_version),_json(evidence or {}))
        previous = conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone()
        if previous and tuple(previous)[:-1] != values:
            raise ValueError("activity decision identity collision")
        conn.execute("insert or ignore into scene_activity_decisions values(?,?,?,?,?,?,?,?,?)",(*values,time.time()))
        return self._activity_payload(conn.execute("select * from scene_activity_decisions where id=?",(decision_id,)).fetchone())

    def record_scene_activity_decision(self, *, candidate_lease=None, **kwargs):
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            # A quiet look has no subsequent event admission to fence it.
            # Validate the lease with the decision that authorizes learning.
            if candidate_lease is not None:
                self.assert_scene_candidate_lease(conn, **candidate_lease)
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
        """Validate all the IDs under the writer before adding any event links."""
        pages = list(batched(dict.fromkeys(sample_ids), 200))
        for page in pages:
            slots = ",".join("?" * len(page))
            found = conn.execute(f"select count(*) from acquired_samples where id in ({slots})", page)
            if found.fetchone()[0] != len(page):
                raise LookupError("sample not found")
        for page in pages:
            values = ",".join(["(?,?)"] * len(page))
            conn.execute(
                f"insert or ignore into acquired_sample_events(sample_id,event_id) values {values}",
                [value for key in page for value in (key, event_id)],
            )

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

    def _expire_scene_candidates(self, conn, camera_id, now, *, close_reason=None):
        """Record unavailable coverage even when detection stops before the deadline."""
        expired = conn.execute(
            "select id,seed_sample_ids_json from scene_candidate_jobs where camera_id=? "
            "and state in ('pending','running') and (deadline_epoch<=? or ? is not null) "
            "and (lease_expires_at_epoch is null or lease_expires_at_epoch<=?)",
            (camera_id, now, close_reason, now),
        ).fetchall()
        reason = close_reason or "verification_deadline"
        for job in expired:
            decision_id = job["id"] + ":deadline"
            self._record_scene_activity_decision(
                conn, decision_id=decision_id, sample_ids=json.loads(job["seed_sample_ids_json"]),
                verdict="incomplete", activity_epoch=None, reason=reason,
                policy_version="verification_lifecycle_v1",
            )
            conn.execute(
                "update scene_candidate_jobs set state='incomplete',reason=?,"
                "decision_id=case when exists(select 1 from scene_activity_admissions a "
                "where a.decision_id=scene_candidate_jobs.decision_id) then decision_id else ? end,"
                "lease_owner='',lease_expires_at_epoch=null,updated_at=? where id=?",
                (reason, decision_id, now, job["id"]),
            )
        return len(expired)

    def scene_candidate_admission(self, candidate_id, generation):
        """Recover committed admission before replaying any inference or alerts."""
        with self._connect() as conn:
            row = conn.execute("select a.decision_id,e.* from scene_candidate_admissions a "
                               "join events e on e.id=a.event_id where a.candidate_id=? and a.generation=?",
                               (candidate_id,generation)).fetchone()
            return dict(row) if row else None

    def _poll_scene_candidate(self, camera_id, *, priority_only, allow_early):
        """Check durable eligibility without claiming work or probing storage."""
        now = time.time()
        priority_filter = _PRIORITY_CANDIDATE_FILTER if priority_only else ""
        # Idle camera workers must not reserve the shared SQLite writer.
        with polling_connection(self.db_path) as conn:
            due=conn.execute("select 1 from scene_candidate_jobs where camera_id=? and state in ('pending','running') "
                             "and (lease_expires_at_epoch is null or lease_expires_at_epoch<=?) "
                             f"{priority_filter}and (available_at_epoch<=? or deadline_epoch<=?) limit 1",(camera_id,now,now,now)).fetchone()
            early = None
            if due is None and allow_early:
                early = conn.execute(
                    "select j.id,j.generation,j.start_epoch,j.end_epoch,s.captured_epoch "
                    "from scene_candidate_jobs j join acquired_samples s "
                    "on s.id=json_extract(j.seed_sample_ids_json,'$[0]') "
                    "where j.camera_id=? and j.state='pending' and j.attempts=0 and j.generation=1 "
                    "and j.available_at_epoch>? and j.end_epoch<=? and j.deadline_epoch>? "
                    f"{priority_filter}order by j.available_at_epoch limit 1", (camera_id,now,now,now),
                ).fetchone()
        return due is not None, early

    def has_priority_scene_candidate(self, camera_id, *, allow_early):
        """An advisory hint for launching a helper. The claim rechecks everything."""
        due, early = self._poll_scene_candidate(camera_id, priority_only=True, allow_early=allow_early)
        return due or early is not None

    def claim_scene_candidate(self, camera_id, *, lease_owner, lease_seconds=60, early_ready=None,
                              priority_only=False, before_claim=None):
        if not lease_owner:
            raise ValueError("lease owner required")
        due, early = self._poll_scene_candidate(
            camera_id, priority_only=priority_only, allow_early=early_ready is not None,
        )
        # Both recording I/O and waiting for a parallel turn must finish
        # before acquiring a lease, opening a transaction or taking a lock.
        if not due and (early is None or not early_ready(
            early["captured_epoch"], early["start_epoch"], early["end_epoch"],
        )):
            return None
        if before_claim is not None and not before_claim():
            return None
        priority_filter = _PRIORITY_CANDIDATE_FILTER if priority_only else ""
        ordering = "attempts,available_at_epoch,created_at" if priority_only else "available_at_epoch,created_at"
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            now = time.time()
            self._expire_scene_candidates(conn, camera_id, now)
            row=conn.execute("select * from scene_candidate_jobs where camera_id=? and state in ('pending','running') "
                             "and available_at_epoch<=? and deadline_epoch>? "
                             "and (lease_expires_at_epoch is null or lease_expires_at_epoch<=?) "
                             f"{priority_filter}order by {ordering} limit 1",(camera_id,now,now,now)).fetchone()
            # Due jobs always win. A merge or another worker invalidates the probe.
            if row is None and early is not None:
                row = conn.execute(
                    "select * from scene_candidate_jobs where id=? and generation=? "
                    f"and state='pending' and attempts=0 and deadline_epoch>? {priority_filter}",
                    (early["id"], early["generation"], now),
                ).fetchone()
            if row is None:
                return None
            conn.execute("update scene_candidate_jobs set state='running',attempts=attempts+1,lease_owner=?,"
                         "lease_token=lease_token+1,lease_generation=generation,lease_expires_at_epoch=?,updated_at=? where id=?",
                         (lease_owner,min(row["deadline_epoch"],now+max(1,float(lease_seconds))),now,row["id"]))
            job = self._candidate_payload(conn.execute("select * from scene_candidate_jobs where id=?",(row["id"],)).fetchone())
            if row["available_at_epoch"] > now:
                job["early"] = True
            return job

    def renew_scene_candidate(self, candidate_id, *, lease_owner, lease_token, lease_seconds=60):
        """Keep a claim that is still being worked on, never past its deadline."""
        with self._lock,self._connect() as conn:
            # Waiting for either writer can consume the remaining lease.
            conn.execute("begin immediate")
            now = time.time()
            return bool(conn.execute(
                "update scene_candidate_jobs set lease_expires_at_epoch=min(deadline_epoch,?),updated_at=? "
                "where id=? and state='running' and lease_owner=? and lease_token=? "
                "and deadline_epoch>? and lease_expires_at_epoch>?",
                (now+max(1,float(lease_seconds)),now,candidate_id,lease_owner,lease_token,now,now)).rowcount)

    @staticmethod
    def assert_scene_candidate_lease(conn, candidate_id, lease_owner, lease_token):
        row=conn.execute("select * from scene_candidate_jobs where id=? and state='running' and lease_owner=? "
                         "and lease_token=? and lease_expires_at_epoch>?",
                         (candidate_id,lease_owner,lease_token,time.time())).fetchone()
        if row is None:
            raise SceneCandidateLeaseLost("candidate verification lease expired or superseded")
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
            state = "complete" if decision["verdict"] in {"supported","unsupported"} else "incomplete"
            if job["generation"] != job["lease_generation"]:
                state="pending" if now < job["deadline_epoch"] else "incomplete"
            conn.execute("update scene_candidate_jobs set state=?,decision_id=?,reason=?,lease_owner='',"
                         "lease_expires_at_epoch=null,available_at_epoch=?,updated_at=? where id=?",
                         (state,decision_id,decision["reason"],now,now,candidate_id))
            return True

    def defer_scene_candidate(self, candidate_id, *, lease_owner, lease_token, reason,
                              retry_delay_seconds=None, retry_at_epoch=None):
        if retry_delay_seconds is not None and retry_at_epoch is not None:
            raise ValueError("supply a retry delay or an absolute time, not both")
        # Count the delay from the request. Writer contention can consume
        # that delay, and can also cost us the lease before we get to write.
        if retry_at_epoch is None:
            retry_at_epoch = (next_verification_at(time.time()) if retry_delay_seconds is None
                              else time.time() + max(0, float(retry_delay_seconds)))
        with self._lock,self._connect() as conn:
            conn.execute("begin immediate")
            now = time.time()
            available = max(now, _epoch(retry_at_epoch))
            return bool(conn.execute("update scene_candidate_jobs set state=case when deadline_epoch<=? then 'incomplete' else 'pending' end,"
                         "reason=?,available_at_epoch=?,lease_owner='',lease_expires_at_epoch=null,updated_at=? "
                         "where id=? and state='running' and lease_owner=? and lease_token=? and lease_expires_at_epoch>?",
                         (now,str(reason),available,now,candidate_id,lease_owner,lease_token,now)).rowcount)

    def _expire_acquired_snapshots(self, conn, paths):
        for path in paths:
            conn.execute("insert or ignore into acquired_expired_snapshots values(?)",(path,))
            conn.execute("update acquired_samples set snapshot_path='' where snapshot_path=?",(path,))
            conn.execute("update acquired_observations set snapshot_path='' where snapshot_path=?",(path,))
