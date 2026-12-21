"""Regroup an episode's sightings by its tracks once tracking has finished (slice 3).

A durable job per episode is armed when tracking of one of its events
finishes and re-armed by a late untracked sighting. The repair thread takes a
job once no chunk of the episode's analysis job is pending, computes the plan
on a read snapshot outside the events lock, and applies it in one guarded
transaction that never lets an event notify that could not before. See
docs/engineering/subject-association-gate-and-split.md, "Slice 3 design".
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import ExitStack

from ..database_polling import polling_connection
from ..incident_utils import display_confidence
from ..main_database import scene_write_statements
from .scene_alert_policy import may_raise, notifying_subjects, visible_decision
from .scene_association import FINISHED_TRACKING, RepairInput, Sighting, finalize_plan, recording_gap_ends, repair_proposals

# The repair waits for a pending analysis chunk at most this long from when
# its wait began, then runs anyway.
REPAIR_MAX_WAIT_SECONDS = 1200
# Episodes with more stored sightings are not regrouped (owner, question 18):
# a plan of 20,000 sightings takes about 0.7 s of pure Python and slows the
# tracking writes it overlaps. Configurable as scene_repair_max_sightings.
REPAIR_MAX_SIGHTINGS = 5000
# A done or given-up job runs again no sooner than this after its last try.
REPAIR_REARM_SECONDS = 10
REPAIR_MAX_ATTEMPTS = 8
REPAIR_MAX_BACKOFF_SECONDS = 60
# Test applications of a plan before the events still in question are frozen untested.
REPAIR_TEST_ROUNDS = 3
# Marking rounds of the eligibility pin; one is expected to settle it.
PIN_ROUNDS = 3

ARM_REPAIR_SQL = """
insert into scene_subject_repair_jobs(episode_id,state,attempts,next_attempt_at,armed_at,created_at)
values(:episode,'queued',0,:now,:now,:now)
on conflict(episode_id) do update set
    attempts=case when state='queued' then attempts else 0 end,
    next_attempt_at=case when state='queued' then next_attempt_at
                         else max(:now,coalesce(last_attempt_at,0)+:rearm) end,
    armed_at=case when state='queued' then armed_at else :now end,
    state='queued'
"""
REARM_REPAIR_SQL = """
update scene_subject_repair_jobs set
    attempts=case when state='queued' then attempts else 0 end,
    next_attempt_at=case when state='queued' then next_attempt_at
                         else max(:now,coalesce(last_attempt_at,0)+:rearm) end,
    armed_at=case when state='queued' then armed_at else :now end,
    state='queued'
where episode_id=:episode
"""
# A chunk is pending while the episode's analysis job runs with a live lease,
# or while the claim could take it (the claim's own predicate).
_ANALYSIS_PENDING = (
    "exists(select 1 from scene_analysis_jobs a where a.episode_id=j.episode_id and ("
    "(a.state='running' and a.lease_expires>:now) "
    "or (a.state in ('queued','running') and (a.admission='automatic' "
    "or (a.requested_until>:now and a.request_end_epoch>a.start_epoch)))))"
)
_REPAIR_DUE = (
    "j.state='queued' and j.next_attempt_at<=:now "
    "and (j.armed_at<=:now-:wait or not " + _ANALYSIS_PENDING + ")"
)
NEXT_REPAIR_JOB_SQL = (
    "select j.episode_id," + _ANALYSIS_PENDING + " pending from scene_subject_repair_jobs j "
    "where " + _REPAIR_DUE + " order by j.next_attempt_at,j.episode_id limit 1"
)
_REPAIR_SIZE = "select count(*) from scene_observations where episode_id=?"


def _still_due(conn, episode_id, now):
    # A viewer can renew expired demand without changing the job's state.
    return conn.execute("select 1 from scene_subject_repair_jobs j where j.episode_id=:episode and " + _REPAIR_DUE,
                        {"episode": episode_id, "now": now, "wait": REPAIR_MAX_WAIT_SECONDS}).fetchone() is not None


# The first stored tracking state of each member event, as path 8 reads it.
EPISODE_TRACKING_SQL = (
    "select e.id id,(select json_extract(j.value,'$.object_tracking.state') "
    "from json_each(case when json_valid(e.objects_json) and json_type(e.objects_json)='array' "
    "then e.objects_json else '[]' end) j "
    "where j.type='object' and json_extract(j.value,'$.status')='object_tracking' "
    "and json_type(j.value,'$.object_tracking')='object' order by j.key limit 1) state "
    "from events e join scene_event_membership m on m.event_id=e.id where m.episode_id=? order by e.id"
)
EPISODE_LOCKED_SQL = (
    "select distinct s.id from scene_objects s join scene_observations o on o.object_id=s.id "
    "where o.episode_id=? and (s.association_locked or s.label_override is not null) order by s.id"
)
# The guard's inputs, read as one row: the snapshot and the apply compare
# them whole. Read row by row inside the apply, 2,400 sightings were 2,400
# interpreter-lock handovers while the events lock was held.
REPAIR_GUARD_SQL = (
    "select (select incident_id from scene_episodes where id=:episode),"
    "(select json_group_array(json_array(id,object_id,track_key,camera_id,printf('%!.26g',captured_epoch),event_id)) "
    "from (select id,object_id,track_key,camera_id,captured_epoch,event_id from scene_observations "
    "where episode_id=:episode order by captured_epoch,id)),"
    "(select json_group_array(id) from (" + EPISODE_LOCKED_SQL.replace("?", ":episode") + ")),"
    "(select json_group_array(json_array(id,state)) from (" + EPISODE_TRACKING_SQL.replace("?", ":episode") + ")),"
    "(select state from scene_analysis_jobs where episode_id=:episode),"
    "(select coverage_json from scene_episodes where id=:episode),"
    "(select coverage_gaps_json from scene_analysis_jobs where episode_id=:episode)"
)
# The repair will rebuild the affected events' alert entries. Read their
# observation, policy and provenance pages together before taking either
# lock. The actual rebuild still reads the guarded, post-move membership.
REPAIR_PAGES_SQL = """
    select sum(r.decision_id is not null)
    from json_each(?) e cross join scene_observations o on o.event_id=e.value
    cross join scene_observation_decisions d on d.observation_id=o.id
    left join scene_retrospective_decisions r on r.decision_id=d.id
"""
# Resolve the entire round before marking any decision retrospective. Keep
# the outcome as text so relabelled decisions still match the pin exactly.
# Scan each requested event once, probing the set of requested tuples.
PIN_DECISIONS_SQL = """
    with requested as (
        select json_extract(value,'$[0]') event_id,json_extract(value,'$[1]') object_id,
               json_extract(value,'$[2]') explicit,json_extract(value,'$[3]') outcome from json_each(?))
    select json_group_array(json_array(d.id,o.id,d.source,json_remove(d.payload_json,'$.label')||''))
    from scene_observations o join scene_observation_decisions d on d.observation_id=o.id
    where o.event_id in (select event_id from requested)
    and (o.event_id,o.object_id,d.source='explicit',json_remove(d.payload_json,'$.label'))
        in (select event_id,object_id,explicit,outcome from requested)
    and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id)
"""


class SceneRepairError(RuntimeError):
    """A repair that must roll back; ``reason`` is the job's result code."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Snapshot:
    __slots__ = ("episode_id", "incident_id", "digest", "data", "by_id", "_visible")

    def __init__(self, episode_id, incident_id, digest, data):
        self.episode_id, self.incident_id, self.digest, self.data = episode_id, incident_id, digest, data
        self.by_id = {sighting.id: sighting for sighting in data.sightings}
        self._visible = None

    def prepare_visibility(self):
        """Index the immutable snapshot before taking the event and writer locks."""
        if self._visible is None:
            self._visible = {}
            for sighting in self.data.sightings:
                if display_confidence(sighting.payload):
                    self._visible.setdefault(self.data.events[sighting.id], set()).add(sighting.id)

    def visible(self, event_id):
        self.prepare_visibility()
        return self._visible.get(event_id, set())


def _digest(row):
    gaps = list(json.loads(row[5]).get("gaps") or [])
    gaps.extend(json.loads(row[6] or "[]"))
    return (*row[1:5], recording_gap_ends(gaps))


def _eligible(outcome):
    try:
        return json.loads(outcome).get("eligible") is True
    except (TypeError, ValueError, AttributeError):
        return False


class EventStoreSceneRepairMixin:
    # Arming, inside the writer's transaction.

    def _scene_arm_repair(self, conn, event_id):
        """Tracking of ``event_id`` finished: queue its episode's repair."""
        episode = conn.execute("select episode_id from scene_event_membership where event_id=?", (event_id,)).fetchone()
        if episode is not None:
            conn.execute(ARM_REPAIR_SQL, {"episode": episode[0], "now": time.time(), "rearm": REPAIR_REARM_SECONDS})

    def _scene_rearm_repair(self, conn, episode_id):
        """A late untracked sighting: queue the episode's repair again, if it has one."""
        conn.execute(REARM_REPAIR_SQL, {"episode": episode_id, "now": time.time(), "rearm": REPAIR_REARM_SECONDS})

    # The repair thread's entry points.

    def configure_scene_repair(self, *, enabled, max_sightings):
        """The worker's settings, for the drain's size cap and the status entry.

        Turning the repair on starts every queued job's wait again: a job
        armed while it was off would otherwise count that time towards the
        maximum wait and run while its analysis job still has chunks. The
        first setting since the process started counts as turning it on, so
        a switch turned on while the service was down is seen too; it also
        restarts jobs that waited across the restart, which only delays them.
        The switch is recorded once the wait is restarted, so a failed write
        is tried again on the next setting.
        """
        enabled = bool(enabled)
        self._scene_repair_max_sightings = max(1, int(max_sightings))
        if enabled and self._scene_repair_enabled is not True:
            with self._lock, self._connect() as conn:
                conn.execute("begin immediate")
                conn.execute("update scene_subject_repair_jobs set armed_at=? where state='queued'", (time.time(),))
        self._scene_repair_enabled = enabled

    def repair_pending_scene_subjects(self, *, now=None):
        """Repair one due episode; ``None`` when none is due.

        An episode above the size cap is not computed: its job ends as
        ``too_large``. Errors roll the repair back, count an attempt in a
        transaction of their own and are raised for the caller to log.
        """
        now = time.time() if now is None else float(now)
        limit = self._scene_repair_max_sightings
        episode_id = None
        started = time.perf_counter()
        try:
            # Selection, size cap and inputs must see the same recording and
            # lease state. End this read transaction before computing a plan.
            with polling_connection(self.db_path) as conn, conn:
                conn.execute("begin")
                row = conn.execute(NEXT_REPAIR_JOB_SQL, {"now": now, "wait": REPAIR_MAX_WAIT_SECONDS}).fetchone()
                if row is None:
                    return None
                episode_id = row[0]
                size = conn.execute(_REPAIR_SIZE, (episode_id,)).fetchone()[0]
                if size <= limit:
                    snapshot = self._scene_repair_snapshot(episode_id, conn=conn)
            if row[1]:
                self._count_scene_repair(repair_wait_expired=1)
            if size > limit:
                with self._lock, self._connect() as conn:
                    conn.execute("begin immediate")
                    if not _still_due(conn, episode_id, now):
                        return None
                    size = conn.execute(_REPAIR_SIZE, (episode_id,)).fetchone()[0]
                    if size <= limit:
                        return None
                    conn.execute("update scene_subject_repair_jobs set state='done',attempts=0,last_attempt_at=?,"
                                 "result='too_large' where episode_id=?", (now, episode_id))
                self._count_scene_repair(repair_too_large=1)
                return {"episode_id": episode_id, "result": "too_large", "moved": 0, "sightings": int(size)}
            return self._compute_scene_repair(episode_id, snapshot, started, now, queued=True)
        except Exception as error:
            if episode_id is not None:
                self._scene_repair_failed(episode_id, getattr(error, "reason", "error"), now=now)
            raise

    def repair_scene_subjects(self, episode_id, *, now=None):
        """Compute the episode's repair on a snapshot, then apply it under the guard."""
        started = time.perf_counter()
        snapshot = self._scene_repair_snapshot(episode_id)
        return self._compute_scene_repair(episode_id, snapshot, started, now, queued=False)

    def _compute_scene_repair(self, episode_id, snapshot, started, now, *, queued):
        if snapshot is None:
            return {"episode_id": episode_id, "result": "missing", "moved": 0}
        proposals = repair_proposals(snapshot.data)
        plan = finalize_plan(snapshot.data, proposals)
        if plan.moves:
            snapshot.prepare_visibility()
        computed = time.perf_counter()
        result = self._scene_repair_apply(snapshot, proposals, plan, time.time() if now is None else float(now),
                                          queued=queued)
        result.update(compute_seconds=computed - started, apply_seconds=time.perf_counter() - computed)
        return result

    def refresh_scene_repair_gauges(self, *, now=None):
        """Read the job table's gauges; the worker calls this at most once a minute."""
        now = time.time() if now is None else float(now)
        with polling_connection(self.db_path) as conn:
            queued, given_up, oldest = conn.execute(
                "select coalesce(sum(state='queued'),0),coalesce(sum(state='given_up'),0),"
                "min(case when state='queued' then armed_at end) from scene_subject_repair_jobs").fetchone()
            dirty = conn.execute("select count(*) from scene_alert_dirty_events").fetchone()[0]
        self._scene_repair_gauges = {
            "repair_jobs_queued": int(queued), "repair_jobs_given_up": int(given_up),
            "repair_oldest_queued_seconds": int(max(0.0, now - oldest)) if oldest is not None else 0,
            "alert_dirty_events": int(dirty),
        }
        return dict(self._scene_repair_gauges)

    # Snapshot and guard.

    @staticmethod
    def _scene_repair_digest(conn, episode_id):
        row = conn.execute(REPAIR_GUARD_SQL, {"episode": episode_id}).fetchone()
        return None if row[0] is None else (row[0], _digest(row))

    def _scene_repair_snapshot(self, episode_id, *, conn=None):
        if conn is None:
            with self._connect() as reader:
                reader.execute("begin")
                return self._scene_repair_snapshot(episode_id, conn=reader)
        inputs = self._scene_repair_digest(conn, episode_id)
        if inputs is None:
            return None
        incident_id, digest = inputs
        # The guard already has every field except the immutable payloads.
        # Fetch those in one row too. Under CPU contention a fetch per
        # sighting can hold the read snapshot open for tens of seconds.
        observations, locked, tracking, _, gap_ends = digest
        rows = json.loads(observations)
        payloads = json.loads(conn.execute(
            "select json_group_object(id,payload_json) from scene_observations where episode_id=?",
            (episode_id,)).fetchone()[0])
        data = RepairInput(
            sightings=tuple(Sighting(row[0], row[1], row[3], row[4], row[2], payloads[row[0]]) for row in rows),
            events={row[0]: int(row[5]) for row in rows},
            locked=frozenset(json.loads(locked)),
            gap_ends=gap_ends,
            finished=frozenset(int(event_id) for event_id, state in json.loads(tracking) if state in FINISHED_TRACKING),
        )
        return _Snapshot(episode_id, incident_id, digest, data)

    # Apply.

    def _scene_repair_apply(self, snapshot, proposals, plan, now, *, queued):
        counts = {}
        events = snapshot.data.events

        def prefetch(conn):
            if plan.moves:
                affected = sorted({events[observation_id] for observation_id, _ in plan.moves})
                conn.execute(REPAIR_PAGES_SQL, (json.dumps(affected),)).fetchall()

        with self._connect().bulk_writer(self._lock, prefetch) as conn, ExitStack() as writing:
            conn.profile_phases("alert_refresh_ms", "writer_cpu_ms")
            conn.execute("begin immediate")
            conn.prepare_without_authorizer()
            writing.enter_context(scene_write_statements())
            if queued and not _still_due(conn, snapshot.episode_id, now):
                return {"episode_id": snapshot.episode_id, "result": "deferred", "moved": 0}
            current = self._scene_repair_digest(conn, snapshot.episode_id)
            if current != (snapshot.incident_id, snapshot.digest):
                given_up = self._scene_repair_attempt(conn, snapshot.episode_id, now, "guard")
                counts.update(repair_guard_retries=1, repair_given_up=int(given_up))
                result = {"episode_id": snapshot.episode_id, "result": "guard", "moved": 0}
            elif not plan.moves:
                self._scene_repair_done(conn, snapshot, now, "moved=0 new=0 dropped_events=0 capped_events=0")
                counts.update(repair_applied=1, repair_unplaced_sightings=plan.unplaced)
                result = {"episode_id": snapshot.episode_id, "result": "done", "moved": 0, "applications": 0}
            else:
                result = self._scene_repair_rounds(conn, snapshot, proposals, plan, now, counts, events)
        self._count_scene_repair(**counts)
        return result

    def _scene_repair_rounds(self, conn, snapshot, proposals, plan, now, counts, events):
        affected = sorted({events[observation_id] for observation_id, _ in plan.moves})
        # The baseline is what each event allows now, without the repair.
        baseline = self._scene_refresh_alerts_many(conn, affected)
        changed = any(state.changed for state in baseline.values())
        before_stored = {event_id: set(baseline[event_id].outcomes) for event_id in affected}
        visible = self._scene_repair_visible(conn, snapshot, affected)
        before_effective = {event_id: self._scene_effective_subjects(conn, event_id, visible[event_id],
                                                                     baseline[event_id].decision)
                            for event_id in affected}
        after = {}

        def raises(event_id):
            return may_raise(before_effective[event_id], self._scene_effective_subjects(
                conn, event_id, visible[event_id], after[event_id].decision))

        def apply(current):
            pinned, states = self._scene_apply_repair_plan(conn, snapshot, current, before_stored, events)
            after.clear()
            after.update(states)
            return pinned

        def check(current):
            # Every event of an untested application was verified with exactly these moves.
            if any(raises(event_id) for event_id in current.moves_by_event(events)):
                raise SceneRepairError("unexpected_raise")

        frozen, verified, dropped, capped = set(), {}, set(), set()
        applications, pinned, current = 0, 0, plan
        for _ in range(REPAIR_TEST_ROUNDS):
            conn.execute("savepoint scene_repair")
            pinned = apply(current)
            applications += 1
            by_event = current.moves_by_event(events)
            raising = {event_id for event_id in by_event if raises(event_id)}
            verified.update((event_id, moves) for event_id, moves in by_event.items() if event_id not in raising)
            if not raising:
                conn.execute("release scene_repair")
                break
            conn.execute("rollback to scene_repair")
            conn.execute("release scene_repair")
            pinned = 0
            frozen |= raising
            dropped |= raising
            current = finalize_plan(snapshot.data, proposals, frozen)
            if not current.moves:
                break
            by_event = current.moves_by_event(events)
            if all(moves == verified.get(event_id) for event_id, moves in by_event.items()):
                pinned = apply(current)
                applications += 1
                check(current)
                break
        else:
            # The cap: freeze the events still in question untested. Freezing
            # can change other events' moves (followers, the same-instant
            # check), so repeat until the plan stops changing.
            while True:
                by_event = current.moves_by_event(events)
                question = {event_id for event_id, moves in by_event.items() if moves != verified.get(event_id)}
                if not question:
                    break
                frozen |= question
                capped |= question
                current = finalize_plan(snapshot.data, proposals, frozen)
            if current.moves:
                pinned = apply(current)
                applications += 1
                check(current)
        if current.moves or changed:
            self._scene_changed(conn, snapshot.incident_id, notify=False)
        new_subjects = len(current.new_subjects) if current.moves else 0
        self._scene_repair_done(conn, snapshot, now,
                                f"moved={len(current.moves)} new={new_subjects} "
                                f"dropped_events={len(dropped)} capped_events={len(capped)}")
        counts.update(repair_applied=1, repair_moved_sightings=len(current.moves), repair_new_subjects=new_subjects,
                      repair_unplaced_sightings=plan.unplaced, repair_pinned_decisions=pinned,
                      repair_dropped_events=len(dropped), repair_capped_events=len(capped),
                      repair_rounds_max=applications)
        return {"episode_id": snapshot.episode_id, "result": "done", "moved": len(current.moves),
                "new_subjects": new_subjects, "dropped_events": sorted(dropped), "capped_events": sorted(capped),
                "applications": applications, "pinned": pinned, "unplaced": plan.unplaced}

    def _scene_apply_repair_plan(self, conn, snapshot, plan, before_stored, events):
        """Create the plan's subjects, move its sightings, rebuild and pin its events.

        Returns the decisions pinned and the events' alert states.
        """
        ids = {name: "object-" + uuid.uuid4().hex for name, _ in plan.new_subjects}
        if plan.new_subjects:
            conn.execute("insert into scene_objects(id,episode_id,facet_label) "
                         "select json_extract(value,'$[0]'),?,json_extract(value,'$[1]') from json_each(?)",
                         (snapshot.episode_id, json.dumps([[ids[name], str(label or "")]
                                                           for name, label in plan.new_subjects])))
        targets = {observation_id: ids.get(target, target) for observation_id, target in plan.moves}
        moved = self._scene_move_sightings_many(conn, targets, authority="automatic", finish=False)
        # Locks change only through operator corrections, which the guard sees.
        if moved is None or len(moved) != len(targets):
            raise SceneRepairError("refused")
        # One alias rebuild and one embedding remap for all the moves: both
        # read only the final membership.
        sightings = snapshot.by_id
        self._scene_rebuild_key_aliases(
            conn, {(snapshot.episode_id, sightings[observation_id].key) for observation_id, _ in plan.moves}, demote=True)
        self._scene_remap_appearance(
            conn, {sightings[observation_id].subject for observation_id, _ in plan.moves} | set(targets.values()))
        return self._scene_pin_events(conn, sorted(plan.moves_by_event(events)), before_stored)

    def _scene_repair_visible(self, conn, snapshot, events):
        """Each event's sightings in this incident that the page shows (display confidence)."""
        visible = {event_id: set(snapshot.visible(event_id)) for event_id in events}
        others = conn.execute(
            "select json_group_array(json_array(o.event_id,o.id,o.payload_json)) from json_each(?) e "
            "cross join scene_observations o on o.event_id=e.value cross join scene_episodes p on p.id=o.episode_id "
            "where p.incident_id=? and o.episode_id!=?",
            (json.dumps(sorted(events)), snapshot.incident_id, snapshot.episode_id)).fetchone()[0]
        for event_id, observation_id, payload in json.loads(others):
            if display_confidence(json.loads(payload)):
                visible[event_id].add(observation_id)
        return visible

    def _scene_pin_events(self, conn, events, before):
        """Rebuild the events' alert state and mark every eligible outcome the moves made notifying.

        Returns the decisions pinned and the events' alert states. Each event
        is pinned on its own decisions; the events share the statements.
        """
        states = self._scene_refresh_alerts_many(conn, events)
        pinned = 0
        for round_ in range(PIN_ROUNDS + 1):
            new = {}
            for event_id in events:
                found = {outcome: pairs for outcome, pairs in states[event_id].outcomes.items()
                         if _eligible(outcome) and outcome not in before[event_id]}
                if found:
                    new[event_id] = found
            if not new:
                return pinned, states
            if round_ == PIN_ROUNDS:
                raise SceneRepairError("pin_not_settled")
            requested = [[event_id, object_id, int(explicit), outcome]
                         for event_id, outcomes in new.items() for outcome, pairs in outcomes.items()
                         for object_id, explicit in pairs]
            rows = conn.execute(PIN_DECISIONS_SQL, (json.dumps(requested),)).fetchone()[0]
            pinned += conn.execute("insert or ignore into scene_retrospective_decisions "
                                   "select json_extract(value,'$[0]') from json_each(?)", (rows,)).rowcount
            conn.execute("insert or ignore into scene_regrouping_pins "
                         "select json_extract(value,'$[1]'),json_extract(value,'$[2]'),json_extract(value,'$[3]') "
                         "from json_each(?)", (rows,))
            self._scene_regrouping_pins_present = True
            # The state is kept: marks and superseded outcomes are recomputed.
            states.update(self._scene_refresh_alerts_many(conn, sorted(new)))
        return pinned, states

    @staticmethod
    def _scene_effective_subjects(conn, event_id, visible, decision):
        return notifying_subjects(visible_decision(decision, visible))

    # Job state.

    @staticmethod
    def _scene_repair_done(conn, snapshot, now, result):
        conn.execute("update scene_subject_repair_jobs set state='done',attempts=0,last_attempt_at=?,"
                     "applied_revision=(select revision from scene_incidents where id=?),result=? where episode_id=?",
                     (now, snapshot.incident_id, result, snapshot.episode_id))

    @staticmethod
    def _scene_repair_attempt(conn, episode_id, now, reason):
        """Count a failed attempt with backoff; return whether the job gave up."""
        row = conn.execute("select attempts from scene_subject_repair_jobs where episode_id=? and state='queued'",
                           (episode_id,)).fetchone()
        if row is None:
            return False
        attempts = int(row[0]) + 1
        state = "given_up" if attempts >= REPAIR_MAX_ATTEMPTS else "queued"
        conn.execute("update scene_subject_repair_jobs set attempts=?,last_attempt_at=?,next_attempt_at=?,result=?,"
                     "state=? where episode_id=?",
                     (attempts, now, now + min(REPAIR_MAX_BACKOFF_SECONDS, 2 ** (attempts - 1)), reason, state,
                      episode_id))
        return state == "given_up"

    def _scene_repair_failed(self, episode_id, reason, *, now=None):
        """An exception rolled the repair back: count the attempt in a transaction of its own."""
        now = time.time() if now is None else float(now)
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            given_up = self._scene_repair_attempt(conn, episode_id, now, str(reason or "error")[:40])
        self._count_scene_repair(repair_errors=1, repair_given_up=int(given_up))

    def _count_scene_repair(self, **counts):
        totals = self._scene_association_counts
        for name, value in counts.items():
            if name == "repair_rounds_max":
                totals[name] = max(totals.get(name, 0), int(value))
            elif value:
                totals[name] = totals.get(name, 0) + int(value)
