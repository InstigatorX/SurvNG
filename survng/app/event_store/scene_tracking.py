"""Lease-backed recorded scene analysis, independently of trigger lifetime."""
from __future__ import annotations

from datetime import datetime
import json
import math
import time

from ..database_polling import polling_connection
from .scenes import MAX_SCENE_EPISODE_SECONDS

DEMAND_VIEW_SECONDS = 60.0
DEMAND_REQUEST_EPISODES = 8


class EventStoreSceneTrackingMixin:
    def _scene_tracking_extent(self, conn, episode_id, start_epoch, end_epoch, *, pending=False, deferred=False):
        episode = conn.execute("select * from scene_episodes where id=?", (episode_id,)).fetchone()
        if episode is None:
            return
        coverage = json.loads(episode["coverage_json"])
        if pending:
            coverage.update(state="incomplete", reason="recorded analysis deferred until viewed" if deferred else "recorded analysis queued")
        changed = (start_epoch < episode["start_epoch"] or end_epoch > episode["end_epoch"]
                   or coverage != json.loads(episode["coverage_json"]))
        if not changed:
            return
        conn.execute("update scene_episodes set start_epoch=min(start_epoch,?),end_epoch=max(end_epoch,?),coverage_json=? where id=?",
                     (start_epoch,end_epoch,json.dumps(coverage,sort_keys=True,separators=(",",":")),episode_id))
        conn.execute("update scene_incidents set start_epoch=min(start_epoch,?),end_epoch=max(end_epoch,?) where id=?",
                     (start_epoch,end_epoch,episode["incident_id"]))
        self._scene_changed(conn,episode["incident_id"],notify=False)

    @staticmethod
    def _init_scene_tracking_schema(conn):
        conn.execute("""create table if not exists scene_analysis_jobs (
            episode_id text primary key references scene_episodes(id) on delete cascade,
            event_id integer not null references events(id) on delete cascade,
            camera_id text not null, event_epoch real not null,
            start_epoch real not null, end_epoch real not null, cursor_epoch real,
            state text not null default 'queued', lease_owner text not null default '',
            lease_expires real not null default 0, retry_at real not null default 0,
            attempts integer not null default 0, last_error text not null default ''
        )""")
        columns={r[1] for r in conn.execute("pragma table_info(scene_analysis_jobs)")}
        if "analyzed_epoch" not in columns:
            conn.execute("alter table scene_analysis_jobs add column analyzed_epoch real")
        if "coverage_gaps_json" not in columns:
            conn.execute("alter table scene_analysis_jobs add column coverage_gaps_json text not null default '[]'")
        # Set while the camera's detection is off: recorded analysis does not
        # extend past the time it turned off.
        if "end_limit_epoch" not in columns:
            conn.execute("alter table scene_analysis_jobs add column end_limit_epoch real")
        for name, declaration in (
            ("admission", "text not null default 'automatic'"),
            ("requested_until", "real not null default 0"),
            ("request_end_epoch", "real"),
        ):
            if name not in columns:
                conn.execute(f"alter table scene_analysis_jobs add column {name} {declaration}")
        conn.execute("create index if not exists scene_analysis_jobs_camera on scene_analysis_jobs(camera_id,state,retry_at)")
        conn.execute("create index if not exists scene_analysis_jobs_demand_running "
                     "on scene_analysis_jobs(lease_expires) where admission='demand' and state='running'")
        EventStoreSceneTrackingMixin._defer_lapsed_demand(conn, time.time())

    @staticmethod
    def _defer_lapsed_demand(conn, now):
        """Return queued demand work nobody is viewing any more to deferred.

        Claims and status already ignore it once its view lapses; a chunk that
        finishes after the lapse is deferred the same way. This also covers
        work that never started (viewers clicking through several incidents)
        or stopped between chunks, so it does not read as queued.
        """
        conn.execute("update scene_analysis_jobs set state='deferred' "
                     "where admission='demand' and state='queued' and requested_until<=?", (now,))

    def enqueue_scene_tracking(self, event_id, start_epoch, end_epoch, *, deferred=False):
        if not (math.isfinite(start_epoch) and math.isfinite(end_epoch) and start_epoch < end_epoch):
            raise ValueError("invalid scene analysis window")
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            event = conn.execute("select e.*,m.episode_id from events e join scene_event_membership m "
                                 "on m.event_id=e.id where e.id=?", (event_id,)).fetchone()
            if event is None:
                return None
            event_epoch = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00")).timestamp()
            conn.execute("""insert into scene_analysis_jobs
                (episode_id,event_id,camera_id,event_epoch,start_epoch,end_epoch,state,admission)
                values(?,?,?,?,?,?,?,?) on conflict(episode_id) do update set
                start_epoch=min(start_epoch,excluded.start_epoch),
                end_epoch=coalesce(min(max(end_epoch,excluded.end_epoch),max(start_epoch,end_limit_epoch)),
                                   max(end_epoch,excluded.end_epoch)),
                cursor_epoch=case when excluded.start_epoch<start_epoch then null else cursor_epoch end,
                lease_owner=case when excluded.start_epoch<start_epoch then '' else lease_owner end,
                lease_expires=case when excluded.start_epoch<start_epoch then 0 else lease_expires end,
                state=case when state='running' and excluded.start_epoch>=start_epoch then state
                    when state='complete' and excluded.start_epoch>=start_epoch and excluded.end_epoch<=end_epoch then state
                    when admission!='automatic' and (requested_until<=? or state='complete') then 'deferred'
                    when excluded.start_epoch<start_epoch then 'queued'
                    when state='running' then state
                    when cursor_epoch>=excluded.end_epoch then 'complete' else 'queued' end,
                retry_at=case when excluded.end_epoch>end_epoch then 0 else retry_at end
                """, (event["episode_id"],event_id,event["camera_id"],event_epoch,start_epoch,end_epoch,
                       "deferred" if deferred else "queued", "deferred" if deferred else "automatic", time.time()))
            job = dict(conn.execute("select * from scene_analysis_jobs where episode_id=?", (event["episode_id"],)).fetchone())
            self._scene_tracking_extent(conn,job["episode_id"],job["start_epoch"],job["end_epoch"],
                                        pending=job["state"]!="complete", deferred=job["state"]=="deferred")
            return job

    def is_demand_scene_tracking(self, identity, *, conn=None):
        """Validate demand provenance against the currently owned durable lease."""
        if not isinstance(identity, dict):
            return False
        if conn is None:
            with self._connect() as owned:
                return self.is_demand_scene_tracking(identity, conn=owned)
        return conn.execute(
            "select 1 from scene_analysis_jobs where episode_id=? and lease_owner=? "
            "and state='running' and admission='demand'",
            (identity.get("episode_id"), identity.get("lease_owner")),
        ).fetchone() is not None

    def _incident_analysis_rows(self, conn, incident_id):
        canonical = self._scene_resolve(conn, incident_id)
        if not conn.execute("select 1 from scene_incidents where id=?", (canonical,)).fetchone():
            raise KeyError(incident_id)
        return conn.execute(
            "select p.id as scene_episode_id,p.camera_id as scene_camera_id,j.* from scene_episodes p "
            "left join scene_analysis_jobs j on j.episode_id=p.id "
            "where p.incident_id=? order by p.start_epoch,p.id", (canonical,),
        ).fetchall()

    @staticmethod
    def _incident_analysis_job_status(job, now):
        if job["episode_id"] is None:
            return "unavailable"
        if job["state"] == "complete":
            if json.loads(job["coverage_gaps_json"]) or job["last_error"]:
                return "partial" if job["analyzed_epoch"] is not None else "unavailable"
            return "complete"
        if job["state"] == "running" and job["lease_expires"] > now:
            return "running"
        if job["state"] == "deferred" or (job["admission"] != "automatic" and job["requested_until"] <= now):
            return "deferred"
        return "queued"

    @staticmethod
    def _incident_analysis_restartable(job):
        """Whether a person may ask for this view's recorded analysis from the start.

        True where there is nothing to wait for: no job was ever made, or one
        ended with an error or with gaps. A clean result is kept, pending work
        is left to run, and a view cut off by the window limit would only be
        cut off again.
        """
        if job["episode_id"] is None:
            return True
        if job["state"] != "complete" or job["last_error"] == "analysis_window_limit":
            return False
        return bool(job["last_error"] or json.loads(job["coverage_gaps_json"]))

    def _incident_analysis_status(self, conn, incident_id):
        now = time.time()
        episodes = [{"episode_id": row["scene_episode_id"],
                     "camera_id": row["scene_camera_id"], "admission": row["admission"],
                     "status": self._incident_analysis_job_status(row, now),
                     "restartable": self._incident_analysis_restartable(row)}
                    for row in self._incident_analysis_rows(conn, incident_id)]
        states = {item["status"] for item in episodes}
        status = next((state for state in ("running", "queued", "deferred", "partial") if state in states),
                      "partial" if "complete" in states and "unavailable" in states else
                      "complete" if states == {"complete"} else "unavailable")
        return {"status": status, "episodes": episodes,
                "camera_id": episodes[0]["camera_id"] if episodes else None,
                "remaining": sum(item["status"] == "deferred" for item in episodes)}

    def incident_analysis_status(self, incident_id):
        with self._connect() as conn:
            return self._incident_analysis_status(conn, incident_id)

    def request_incident_analysis(self, incident_id, *, camera_ids=None, restart=False):
        """Renew shared demand and admit at most eight finite episode windows.

        ``restart`` is a person asking outright: it also starts views that have
        no job and reruns, from the beginning, ones that ended with an error or
        gaps. Reopening an incident never does that by itself.
        """
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            jobs = self._incident_analysis_rows(conn, incident_id)
            admitted = sum(
                job["admission"] == "demand" and job["state"] in {"queued", "running"}
                and (camera_ids is None or job["scene_camera_id"] in camera_ids
                     or job["requested_until"] > now
                     or (job["state"] == "running" and job["lease_expires"] > now))
                for job in jobs
            )
            for job in jobs:
                if camera_ids is not None and job["scene_camera_id"] not in camera_ids:
                    continue
                if restart and self._incident_analysis_restartable(job):
                    if admitted < DEMAND_REQUEST_EPISODES and self._restart_scene_analysis(conn, job, now):
                        admitted += 1
                    continue
                if job["episode_id"] is None or job["admission"] == "automatic" or job["state"] == "complete":
                    continue
                # Renew the same target while it is pending. A running chunk
                # remains owned even if its viewers briefly disconnect.
                pending = job["state"] in {"queued", "running"} and job["request_end_epoch"] is not None
                if not pending and admitted >= DEMAND_REQUEST_EPISODES:
                    continue
                target = job["request_end_epoch"] if pending else min(job["end_epoch"], now, job["start_epoch"] + MAX_SCENE_EPISODE_SECONDS)
                if target <= job["start_epoch"]:
                    continue
                admitted += int(not pending)
                state = "running" if job["state"] == "running" else "queued"
                conn.execute("update scene_analysis_jobs set admission='demand',requested_until=?,"
                             "request_end_epoch=?,state=? where episode_id=?",
                             (now + DEMAND_VIEW_SECONDS, target, state, job["episode_id"]))
            # After renewing this incident, so its own lapsed work resumes as before.
            self._defer_lapsed_demand(conn, now)
            return self._incident_analysis_status(conn, incident_id)

    def _restart_scene_analysis(self, conn, job, now):
        """Queue one view's recorded analysis from its start, as demand work."""
        episode_id = job["scene_episode_id"]
        episode = conn.execute("select start_epoch,end_epoch from scene_episodes where id=?", (episode_id,)).fetchone()
        start = job["start_epoch"] if job["episode_id"] is not None else episode["start_epoch"]
        end = job["end_epoch"] if job["episode_id"] is not None else episode["end_epoch"]
        target = min(end, now, start + MAX_SCENE_EPISODE_SECONDS)
        if target <= start:
            return False
        if job["episode_id"] is None:
            event = conn.execute("select e.id,e.created_at from events e join scene_event_membership m "
                                 "on m.event_id=e.id where m.episode_id=? order by e.id limit 1", (episode_id,)).fetchone()
            if event is None:
                return False
            event_epoch = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00")).timestamp()
            conn.execute("insert into scene_analysis_jobs(episode_id,event_id,camera_id,event_epoch,start_epoch,end_epoch,"
                         "state,admission,requested_until,request_end_epoch) values(?,?,?,?,?,?,'queued','demand',?,?)",
                         (episode_id, event["id"], job["scene_camera_id"], event_epoch, start, end, now + DEMAND_VIEW_SECONDS, target))
        else:
            # The same reset an earlier start gives a job: no cursor, no lease.
            conn.execute("update scene_analysis_jobs set admission='demand',requested_until=?,request_end_epoch=?,state='queued',"
                         "cursor_epoch=null,analyzed_epoch=null,lease_owner='',lease_expires=0,retry_at=0,attempts=0,"
                         "last_error='',coverage_gaps_json='[]' where episode_id=?",
                         (now + DEMAND_VIEW_SECONDS, target, episode_id))
        self._scene_tracking_extent(conn, episode_id, start, end, pending=True)
        return True

    def claim_scene_tracking(self, camera_id, lease_owner, lease_seconds=60.0, end_limit=None,
                             demand_lease_seconds=None, demand_only=False):
        """Lease recorded work; drain limits apply only to automatic windows."""
        now = time.time()
        # Idle recovery runs once per second per camera. It must not take the
        # shared writer just to discover there is no claimable work. Draining
        # still enters the transaction to cap/finish queued windows first.
        if end_limit is None:
            with polling_connection(self.db_path) as conn:
                due = conn.execute(
                    "select 1 from scene_analysis_jobs where camera_id=? and "
                    "((state='queued' and retry_at<=?) or (state='running' and lease_expires<=?)) "
                    "and (admission='automatic' or (requested_until>? and request_end_epoch>start_epoch)) "
                    "and (?=0 or admission='demand') limit 1", (camera_id, now, now, now, int(demand_only)),
                ).fetchone()
            if due is None:
                return None
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            if end_limit is not None:
                conn.execute("update scene_analysis_jobs set end_limit_epoch=?,end_epoch=max(start_epoch,min(end_epoch,?)) "
                             "where camera_id=? and state='queued' and admission='automatic' "
                             "and (end_limit_epoch is null or end_limit_epoch!=? or end_epoch>?)",
                             (end_limit,end_limit,camera_id,end_limit,end_limit))
                ended = [r[0] for r in conn.execute("select episode_id from scene_analysis_jobs where camera_id=? "
                         "and state='queued' and admission='automatic' and (cursor_epoch>=end_epoch or end_epoch<=start_epoch)", (camera_id,))]
                self._end_scene_tracking(conn, ended, "", "recorded analysis ended when detection turned off")
            if conn.execute("select 1 from scene_analysis_jobs where camera_id=? and state='running' "
                            "and lease_expires>? limit 1",(camera_id,now)).fetchone():
                return None
            job = conn.execute("""select * from scene_analysis_jobs where camera_id=? and
                ((state='queued' and retry_at<=?) or (state='running' and lease_expires<=?))
                and (admission='automatic' or (requested_until>? and request_end_epoch>start_epoch
                    and not exists(select 1 from scene_analysis_jobs active where active.admission='demand'
                        and active.state='running' and active.lease_expires>?)))
                and (?=0 or admission='demand')
                order by (admission!='automatic'),start_epoch,episode_id limit 1""", (camera_id,now,now,now,now,int(demand_only))).fetchone()
            if job is None:
                return None
            if job["admission"] == "demand" and demand_lease_seconds is not None:
                lease_seconds = max(lease_seconds, demand_lease_seconds)
            conn.execute("update scene_analysis_jobs set state='running',lease_owner=?,lease_expires=?,"
                         "attempts=attempts+1 where episode_id=?",
                         (lease_owner,now+max(30.0,lease_seconds),job["episode_id"]))
            claimed = dict(conn.execute("select * from scene_analysis_jobs where episode_id=?",(job["episode_id"],)).fetchone())
            if claimed["admission"] == "demand":
                claimed["end_epoch"] = min(claimed["end_epoch"], claimed["request_end_epoch"])
            return claimed

    @staticmethod
    def _scene_tracking_lease_valid(conn, event_id, tracking):
        identity = tracking.get("scene_analysis_job")
        if not isinstance(identity,dict):
            return True
        return conn.execute("select 1 from scene_analysis_jobs where episode_id=? and event_id=? "
                            "and lease_owner=? and state='running'",
                            (identity.get("episode_id"),event_id,identity.get("lease_owner"))).fetchone() is not None

    def _checkpoint_scene_tracking(self, conn, event_id, tracking):
        identity = tracking.get("scene_analysis_job")
        if not isinstance(identity,dict):
            return
        job = conn.execute("select * from scene_analysis_jobs where episode_id=? and event_id=? "
                           "and lease_owner=? and state='running'",
                           (identity.get("episode_id"),event_id,identity.get("lease_owner"))).fetchone()
        if job is None:
            return
        activity = conn.execute("select last_activity_epoch from scene_episodes where id=?",
                                (job["episode_id"],)).fetchone()
        # Measured activity extends analysis even when no further trigger or
        # notification was generated. Compute chunks retain their finite end.
        requested_end = job["end_epoch"]
        demand = job["admission"] == "demand"
        if demand:
            requested_end = min(requested_end, job["request_end_epoch"])
        elif activity and float(activity[0]) > job["event_epoch"]:
            requested_end = max(requested_end,min(float(activity[0])+45.0,
                                                  job["start_epoch"]+MAX_SCENE_EPISODE_SECONDS))
        if job["end_limit_epoch"] is not None:
            requested_end = min(requested_end,max(job["start_epoch"],job["end_limit_epoch"]))
        cursor = job["cursor_epoch"]
        raw = tracking.get("analyzed_through")
        if raw is not None:
            try:
                analyzed = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            except (TypeError,ValueError,OverflowError):
                analyzed = None
            if analyzed is not None and math.isfinite(analyzed):
                analyzed=min(analyzed,requested_end)
                if "scene_cursor_epoch" not in tracking:
                    cursor = max(cursor if cursor is not None else job["start_epoch"],analyzed)
                conn.execute("update scene_analysis_jobs set analyzed_epoch=max(coalesce(analyzed_epoch,?),?) where episode_id=?",(analyzed,analyzed,job["episode_id"]))
        scan_cursor=tracking.get("scene_cursor_epoch")
        if (isinstance(scan_cursor,(int,float)) and math.isfinite(scan_cursor)
                and scan_cursor >= job["start_epoch"]):
            cursor=max(cursor if cursor is not None else job["start_epoch"],min(scan_cursor,requested_end))
        gaps=json.loads(job["coverage_gaps_json"])
        for gap in tracking.get("coverage_gaps",[]):
            if gap not in gaps:
                gaps.append(gap)
        conn.execute("update scene_analysis_jobs set coverage_gaps_json=? where episode_id=?",(json.dumps(gaps),job["episode_id"]))
        status = str(tracking.get("state") or "")
        finished = status in {"complete","interrupted","failed","skipped_capacity"}
        # A successfully consumed finite sample window can end just before its
        # requested boundary. Only that explicit completion closes this chunk.
        consumed = status == "complete" and float(tracking.get("window_end_epoch") or 0) >= requested_end
        state = "complete" if consumed else "queued" if finished else "running"
        reason = str(tracking.get("coverage_interruption") or tracking.get("completion_reason") or status)
        if demand and finished:
            if consumed and requested_end < job["end_epoch"]:
                if requested_end >= job["start_epoch"] + MAX_SCENE_EPISODE_SECONDS:
                    state, reason = "complete", "analysis_window_limit"
                    consumed = False
                else:
                    state = "deferred"
            elif status == "failed":
                # Terminal failures remain visible and do not repeat whenever
                # an incident is reopened. Progress and gaps are retained.
                state = "complete"
            elif not consumed and job["requested_until"] <= time.time():
                state = "deferred"
        continuing = status == "complete" or reason == "processing_budget_exhausted"
        delay = min(60.0,2.0 ** min(int(job["attempts"]),5)) if finished and not consumed and not continuing else 0
        conn.execute("update scene_analysis_jobs set cursor_epoch=?,end_epoch=?,state=?,lease_expires=?,retry_at=?,"
                     "lease_owner=?,last_error=? where episode_id=?",
                     (cursor,job["end_epoch"] if demand else requested_end,state,
                      max(job["lease_expires"] if demand else 0, time.time()+60) if not finished else 0,time.time()+delay,
                      job["lease_owner"] if not finished else "",reason if not consumed else "",job["episode_id"]))
        if requested_end > job["end_epoch"]:
            self._scene_tracking_extent(conn,job["episode_id"],job["start_epoch"],requested_end,pending=True)
            return True
        return False

    def scene_track_resume(self, event_id: int) -> dict | None:
        """Last confirmed tracks from a scene job, so the next claim keeps their ids."""
        row = self.get(int(event_id))
        if row is None:
            return None
        try:
            objects = json.loads(str(row.get("objects_json") or "[]"))
        except (TypeError, ValueError):
            return None
        if not isinstance(objects, list):
            return None
        for item in objects:
            if not isinstance(item, dict) or item.get("status") != "object_tracking":
                continue
            tracking = item.get("object_tracking")
            if not isinstance(tracking, dict):
                tracking = item
            resume = tracking.get("scene_track_resume")
            if not isinstance(resume, dict):
                resume = {}
            prior_tracks = [
                track for track in tracking.get("tracks") or []
                if isinstance(track, dict)
            ]
            if not resume.get("tracks") and not prior_tracks:
                return None
            carried = dict(resume)
            # A later claim persists its own summary. Keep the replay already
            # saved so that summary cannot discard the earlier span.
            carried["prior_replay_tracks"] = prior_tracks
            carried["prior_analyzed_from"] = tracking.get("analyzed_from")
            gaps = tracking.get("coverage_gaps")
            carried["prior_coverage_gaps"] = list(gaps) if isinstance(gaps, list) else []
            return carried
        return None

    def _end_scene_tracking(self, conn, episode_ids, error, coverage_reason):
        for episode_id in episode_ids:
            conn.execute("update scene_analysis_jobs set state='complete',lease_owner='',lease_expires=0,last_error=? "
                         "where episode_id=?", (error, episode_id))
            episode = conn.execute("select incident_id,coverage_json from scene_episodes where id=?", (episode_id,)).fetchone()
            if episode is None:
                continue
            coverage = json.loads(episode["coverage_json"])
            if coverage.get("state") == "incomplete":
                coverage["reason"] = coverage_reason
                conn.execute("update scene_episodes set coverage_json=? where id=?",
                             (json.dumps(coverage,sort_keys=True,separators=(",",":")),episode_id))
                self._scene_changed(conn,episode["incident_id"],notify=False)

    def scene_tracking_pending(self, camera_id):
        """Whether recorded analysis is queued or leased for the camera."""
        now = time.time()
        with self._connect() as conn:
            return conn.execute("select 1 from scene_analysis_jobs where camera_id=? and state in ('queued','running') "
                                "and (admission='automatic' or requested_until>? or (state='running' and lease_expires>?)) "
                                "limit 1", (camera_id,now,now)).fetchone() is not None

    def close_scene_tracking(self, camera_id, reason):
        """Close unfinished work, preserving explicit review on detection-off drains."""
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            ids = [r[0] for r in conn.execute("select episode_id from scene_analysis_jobs where camera_id=? "
                                              "and state in ('queued','running') and (?!='camera_disabled' or admission='automatic')", (camera_id,reason))]
            self._end_scene_tracking(conn, ids, str(reason)[:160],
                                     "detection turned off before recorded analysis finished")
            return len(ids)

    def clear_scene_tracking_limit(self, camera_id):
        """Let recorded analysis follow activity again once detection is back on."""
        with self._lock, self._connect() as conn:
            conn.execute("update scene_analysis_jobs set end_limit_epoch=null where camera_id=? "
                         "and end_limit_epoch is not null", (camera_id,))

    def release_scene_tracking(self, episode_id, lease_owner, error):
        with self._lock, self._connect() as conn:
            conn.execute("update scene_analysis_jobs set state='queued',lease_owner='',lease_expires=0,"
                         "retry_at=?,last_error=? where episode_id=? and lease_owner=?",
                         (time.time()+2,str(error)[:160],episode_id,lease_owner))
