"""In-memory DetectionJobStore for tests.

Mirrors the SQLite store's job lifecycle so MotionIncidentService tests can
run without a database, and so parity tests can exercise both stores.
Production always uses the event store.
"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any

from survng.app.event_store.jobs import (
    DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS,
    DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS,
    DETECTION_JOB_MAXIMUM_AGE_SECONDS,
    detection_job_occurrence_equivalent,
    queued_detection_payload,
    route_watch_of_check,
    route_policy,
)


class MemoryDetectionJobStore:
    """Test/local fallback with the same no-capacity-drop semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._last_route_claim: dict[str, str] = {}
        self._last_live_turn: dict[str, float] = {}

    def enqueue_detection_job(self, *, job_id, camera_id, dedupe_key, payload, available_at=None):
        delay = 0.0 if available_at is None else max(0.0, float(available_at) - time.time())
        with self._lock:
            existing = self._jobs.get(job_id)
            if existing is None:
                existing = next(
                    (
                        job
                        for job in self._jobs.values()
                        if job["camera_id"] == camera_id
                        and job["dedupe_key"] == dedupe_key
                    ),
                    None,
                )
            if existing is not None:
                if (
                    existing["id"] != job_id
                    or existing["camera_id"] != camera_id
                    or existing["dedupe_key"] != dedupe_key
                ):
                    raise RuntimeError(
                        "detection job identity collision with different occurrence"
                    )
                if not detection_job_occurrence_equivalent(
                    existing["payload"], payload
                ):
                    raise RuntimeError(
                        "detection job identity collision with different occurrence"
                    )
                return "coalesced"
            self._jobs[job_id] = {
                "id": job_id, "camera_id": camera_id, "dedupe_key": dedupe_key,
                "payload": copy.deepcopy(queued_detection_payload(payload)), "state": "queued", "attempts": 0,
                "available_at": time.monotonic() + delay,
                "created_at_monotonic": time.monotonic(),
                "released_at_monotonic": None,
                "lease_owner": "",
                "lease_expires_at": None,
            }
            return "queued"

    def _watch_releases(self, camera_id):
        releases = {}
        for job in self._jobs.values():
            watch = route_watch_of_check(job["payload"])
            if watch is not None and job["camera_id"] == camera_id:
                release = job["lease_expires_at"]
                if release is None:
                    release = job["released_at_monotonic"]
                if release is not None:
                    releases[watch] = max(releases.get(watch, 0), release)
        return releases

    @staticmethod
    def _evidence_ready(job, epoch_offset):
        # Project durable evidence times onto the fake's monotonic clock.
        predicted = job["payload"].get("evidence_ready_epoch")
        created = job["created_at_monotonic"]
        return created if predicted is None else max(created, predicted + epoch_offset)

    def claim_detection_job(
        self,
        camera_id,
        *,
        lease_seconds=60.0,
        lease_owner="",
        maximum_age_seconds=DETECTION_JOB_MAXIMUM_AGE_SECONDS,
        event_maximum_age_seconds=None,
    ):
        now = time.monotonic()
        with self._lock:
            self._expire_stale_detection_jobs_locked(
                camera_id,
                maximum_age_seconds=maximum_age_seconds,
                event_maximum_age_seconds=event_maximum_age_seconds,
                now=now,
            )
            reclaimable = [
                job
                for job in self._jobs.values()
                if (
                    job["camera_id"] == camera_id
                    and job["state"] == "running"
                    and (
                        (
                            job.get("lease_expires_at") is not None
                            and float(job["lease_expires_at"]) <= now
                        )
                        or str(job.get("lease_owner") or "") == str(lease_owner)
                    )
                )
            ]
            borrowed_turn = first_alert = None
            if reclaimable:
                job = min(
                    reclaimable,
                    key=lambda item: (
                        float(item["created_at_monotonic"]),
                        str(item["id"]),
                    ),
                )
            else:
                queued = [
                    candidate
                    for candidate in self._jobs.values()
                    if candidate["camera_id"] == camera_id
                    and candidate["state"] == "queued"
                    and candidate["available_at"] <= now
                ]
                releases = self._watch_releases(camera_id)
                epoch_offset = now - time.time()

                probes = [
                    job for job in queued
                    if job["payload"].get("existing_event_id") is None
                    and not (job["payload"].get("qualification") or {}).get("scene_discovery")
                    and not isinstance(job["payload"].get("refined_outcome"), dict)
                ]
                previous = self._jobs.get(self._last_route_claim.get(camera_id))

                def served(probe):
                    watch = route_watch_of_check(probe["payload"])
                    ready = self._evidence_ready(probe, epoch_offset)
                    release = releases.get(watch, 0)
                    cap = min(event_maximum_age_seconds or 0, DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS)
                    return (
                        watch and not probe["attempts"] and not probe.get("redelivery_deadline")
                        and ready + cap > now + maximum_age_seconds
                        and release > max(ready, probe["available_at"], now - maximum_age_seconds / 4)
                        and any(
                            row["camera_id"] == camera_id and row["state"] == "completed"
                            and row["released_at_monotonic"] == release
                            and route_watch_of_check(row["payload"]) == watch
                            for row in self._jobs.values()
                        )
                    )

                if (event_maximum_age_seconds or 0) > maximum_age_seconds:
                    events = [
                        item for item in queued if item["payload"].get("existing_event_id") is not None
                        and not isinstance(item["payload"].get("refined_outcome"), dict)
                        and not (item["payload"].get("qualification") or {}).get("scene_discovery")
                    ]
                    next_event = max((item for item in events if not item["attempts"]), key=lambda item: (
                        -self._evidence_ready(item, epoch_offset), item["created_at_monotonic"], item["id"],
                    ), default=None)
                    newest = max(events, key=lambda item: (item["created_at_monotonic"], item["id"]), default=None)

                    def validation(item):
                        return (
                            item is not None and not item["attempts"] and item["released_at_monotonic"] is None
                            and item.get("redelivery_deadline") is None and route_watch_of_check(item["payload"]) is None
                            and item["payload"].get("first_alert_validation") is True
                        )

                    if validation(next_event) and (probes or not validation(newest)):
                        first_alert = next_event
                        if (
                            probes and previous and previous["state"] == "completed" and all(map(served, probes))
                            and self._evidence_ready(first_alert, epoch_offset) + maximum_age_seconds > now
                        ):
                            borrowed_turn = first_alert

                def claim_rank(candidate):
                    if isinstance(candidate["payload"].get("refined_outcome"), dict):
                        return 3, 0
                    qualification = candidate["payload"].get("qualification")
                    if isinstance(qualification, dict) and qualification.get("scene_discovery") is True:
                        return 2, 0
                    if candidate["payload"].get("existing_event_id") is not None:
                        if not candidate["attempts"] and (event_maximum_age_seconds or 0) > maximum_age_seconds:
                            ready = self._evidence_ready(candidate, epoch_offset)
                            deadline = ready + (
                                maximum_age_seconds if candidate is borrowed_turn else event_maximum_age_seconds
                            )
                            if probes or deadline <= now + maximum_age_seconds or candidate is first_alert:
                                return 0, deadline, 1
                            last_live = self._last_live_turn.get(camera_id)
                            if last_live is not None and max(candidate["available_at"], ready) <= last_live:
                                return 1, 0, -candidate["created_at_monotonic"]
                        return 1, 1, -candidate["created_at_monotonic"]
                    if (event_maximum_age_seconds or 0) <= maximum_age_seconds:
                        return 0, 0
                    watch = route_watch_of_check(candidate["payload"])
                    own_ready = self._evidence_ready(candidate, epoch_offset)
                    ready = max(own_ready, releases.get(watch, 0))
                    if watch and not candidate["attempts"] and ready + maximum_age_seconds <= now:
                        return 0, own_ready + event_maximum_age_seconds, 0
                    return 0, ready + maximum_age_seconds, 0

                # Match the durable queue's final newest-first tie-break.
                ordered = sorted(queued, key=lambda item: (item["created_at_monotonic"], item["id"]), reverse=True)
                job = min(ordered, key=claim_rank, default=None)
                if job is None:
                    return None
                watch = route_watch_of_check(job["payload"])
                if watch is not None:
                    job = min(
                        (
                            candidate for candidate in queued
                            if route_watch_of_check(candidate["payload"]) == watch
                            and not isinstance(candidate["payload"].get("refined_outcome"), dict)
                        ),
                        key=lambda item: float(item["created_at_monotonic"]),
                        default=job,
                    )
            self._last_live_turn.pop(camera_id, None)
            if (
                job is first_alert and not probes
                and self._evidence_ready(job, epoch_offset) + event_maximum_age_seconds > now + maximum_age_seconds
            ):
                self._last_live_turn[camera_id] = now
            if job is borrowed_turn:
                job["payload"]["completion_context"]["route_yielded_at_epoch"] = time.time()
            job["state"] = "running"
            job["attempts"] += 1
            job["lease_owner"] = str(lease_owner or "")
            job["lease_expires_at"] = now + max(1.0, float(lease_seconds))
            claimed = copy.deepcopy(job)
            payload = job["payload"]
            requested = (payload.get("qualification") or {}).get("route_requested_window")
            watch = route_watch_of_check(payload)
            self._last_route_claim.pop(camera_id, None)
            if watch:
                if not isinstance(payload.get("refined_outcome"), dict) and not payload["qualification"].get("scene_discovery"):
                    self._last_route_claim[camera_id] = job["id"]
                claimed["route_siblings_pending"] = any(
                    other["camera_id"] == camera_id and other["state"] == "queued"
                    and route_watch_of_check(other["payload"]) for other in self._jobs.values()
                )
            if requested and watch and not payload.get("refined_outcome"):
                for prior in self._jobs.values():
                    window = (prior["payload"].get("refined_outcome") or {}).get("sampled_window")
                    if (prior["camera_id"] == camera_id and prior["state"] == "completed" and window
                            and watch == route_watch_of_check(prior["payload"])
                            and route_policy(prior["payload"]) == route_policy(payload)
                            and window[0] <= requested[0] and requested[1] <= window[1]):
                        claimed["sampled_by"] = prior["id"]
                        claimed["sampled_look"] = (prior["payload"].get("refined_outcome") or {}).get("sampled_look")
                        break
            return claimed

    def expire_stale_detection_jobs(
        self,
        camera_id,
        *,
        maximum_age_seconds,
        event_maximum_age_seconds=None,
    ):
        with self._lock:
            return self._expire_stale_detection_jobs_locked(
                camera_id,
                maximum_age_seconds=maximum_age_seconds,
                event_maximum_age_seconds=event_maximum_age_seconds,
                now=time.monotonic(),
            )

    def _expire_stale_detection_jobs_locked(
        self,
        camera_id,
        *,
        maximum_age_seconds,
        event_maximum_age_seconds,
        now,
    ):
        probe_cutoff = now - max(0.0, float(maximum_age_seconds))
        event_maximum_age = (
            float(maximum_age_seconds)
            if event_maximum_age_seconds is None
            else max(0.0, float(event_maximum_age_seconds))
        )
        event_cutoff = now - event_maximum_age
        epoch_offset = now - time.time()
        watch_releases = self._watch_releases(camera_id)
        recent_route = any(
            job["camera_id"] == camera_id and job["state"] == "completed"
            and route_watch_of_check(job["payload"]) and job["released_at_monotonic"] > probe_cutoff
            for job in self._jobs.values()
        )
        yielded = max((
            (job["payload"].get("completion_context") or {}).get("route_yielded_at_epoch", 0) + epoch_offset
            for job in self._jobs.values() if job["camera_id"] == camera_id and (
                (job["released_at_monotonic"] or 0) > probe_cutoff or (job["lease_expires_at"] or 0) > now
            )
        ), default=0)
        expired = 0
        for job in self._jobs.values():
            checkpointed = isinstance(job["payload"].get("refined_outcome"), dict)
            qualification = job["payload"].get("qualification")
            discovery = isinstance(qualification, dict) and qualification.get("scene_discovery") is True
            cutoff = (
                now - DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS
                if checkpointed
                else event_cutoff
                if job["payload"].get("existing_event_id") is not None or discovery
                else probe_cutoff
            )
            reference = job["created_at_monotonic"]
            if not checkpointed:
                reference = self._evidence_ready(job, epoch_offset)
                watch = route_watch_of_check(job["payload"])
                release = watch_releases.get(watch)
                own_ready = reference
                if release is not None:
                    reference = max(reference, min(release, reference + DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS))
                if (recent_route or job["available_at"] <= yielded) and watch and not job["attempts"] and not discovery:
                    reference = max(reference, own_ready + event_maximum_age - maximum_age_seconds)
            if job["camera_id"] != camera_id or reference > cutoff:
                continue
            lease_expires_at = job.get("lease_expires_at")
            reclaimable_running = (
                job["state"] == "running"
                and lease_expires_at is not None
                and float(lease_expires_at) <= now
            )
            if job["state"] == "queued" or reclaimable_running:
                job["state"] = "failed"
                job["last_error"] = (
                    "expired_refinement_completion" if checkpointed else "stale_refinement"
                )
                job["lease_owner"] = ""
                job["lease_expires_at"] = None
                expired += 1
        return expired

    def complete_detection_job(self, job_id, event_id, *, lease_owner=""):
        with self._lock:
            job = self._jobs[job_id]
            if job["state"] != "running":
                return False
            if lease_owner and str(job.get("lease_owner") or "") != lease_owner:
                return False
            job["state"] = "completed"
            job["event_id"] = event_id
            job["lease_owner"] = ""
            job["lease_expires_at"] = None
            job["released_at_monotonic"] = time.monotonic()
            return True

    def checkpoint_detection_job(self, job_id, payload, *, lease_owner=""):
        with self._lock:
            job = self._jobs[job_id]
            if lease_owner and str(job.get("lease_owner") or "") != lease_owner:
                return False
            if job["state"] != "running":
                return False
            job["payload"] = copy.deepcopy(payload)
            return True

    def defer_detection_job(self, job_id: str, *, lease_owner: str) -> bool:
        with self._lock:
            job = self._jobs[job_id]
            if job["state"] != "running" or job["lease_owner"] != lease_owner:
                return False
            now = time.monotonic()
            job.update(state="queued", attempts=max(0, job["attempts"] - 1),
                       available_at=now, released_at_monotonic=now, lease_expires_at=None,
                       lease_owner="", last_error="detection_stopped")
            return True

    def reschedule_detection_job(self, job_id, payload, *, available_at, lease_owner):
        delay = max(0.0, float(available_at) - time.time())
        with self._lock:
            job = self._jobs[job_id]
            if job["state"] != "running" or job["lease_owner"] != lease_owner:
                return False
            now = time.monotonic()
            job.update(state="queued", attempts=max(0, job["attempts"] - 1),
                       payload=copy.deepcopy(payload), available_at=now + delay,
                       released_at_monotonic=now, lease_expires_at=None, lease_owner="", last_error="")
            return True

    def retry_detection_job(
        self, job_id, error, *, retry_delay_seconds=2.0, maximum_attempts=5,
        lease_owner="",
    ):
        with self._lock:
            job = self._jobs[job_id]
            if job["state"] != "running":
                return None
            if lease_owner and str(job.get("lease_owner") or "") != lease_owner:
                return None
            retry = job["attempts"] < maximum_attempts
            job["state"] = "queued" if retry else "failed"
            job["last_error"] = str(error)[:1000]
            job["released_at_monotonic"] = time.monotonic()
            job["available_at"] = job["released_at_monotonic"] + retry_delay_seconds
            job["lease_owner"] = ""
            job["lease_expires_at"] = None
            return retry

    def cancel_queued_detection_jobs(self, camera_id, *, reason="detection_disabled"):
        with self._lock:
            cancelled = 0
            for job in self._jobs.values():
                if (
                    job["camera_id"] == camera_id and job["state"] == "queued"
                    and not isinstance(job["payload"].get("refined_outcome"), dict)
                ):
                    job["state"] = "failed"
                    job["last_error"] = reason
                    cancelled += 1
            return cancelled

    def pending_detection_job_ids(self, camera_id):
        with self._lock:
            return {
                job_id for job_id, job in self._jobs.items()
                if job["camera_id"] == camera_id
                and job["state"] in {"queued", "running"}
            }

    def detection_job_status(self, camera_id):
        with self._lock:
            result: dict[str, int | float] = {}
            now = time.monotonic()
            oldest_created_at: float | None = None
            for job in self._jobs.values():
                if job["camera_id"] == camera_id:
                    result[job["state"]] = result.get(job["state"], 0) + 1
                    if job["state"] in {"queued", "running"}:
                        created_at = float(job["created_at_monotonic"])
                        oldest_created_at = (
                            created_at
                            if oldest_created_at is None
                            else min(oldest_created_at, created_at)
                        )
            result["oldest_age_ms"] = round(
                max(0.0, (now - oldest_created_at) * 1000.0)
                if oldest_created_at is not None
                else 0.0,
                3,
            )
            return result

    def next_camera_work_delay_seconds(self, camera_id, *, scene_probe_seconds=None):
        """Return when this fallback store's next durable job can be claimed."""
        now = time.monotonic()
        with self._lock:
            due = [
                float(job.get("available_at") or now)
                for job in self._jobs.values()
                if job["camera_id"] == camera_id and job["state"] == "queued"
            ]
            due.extend(
                float(job.get("lease_expires_at") or now)
                for job in self._jobs.values()
                if job["camera_id"] == camera_id and job["state"] == "running"
            )
        return max(0.0, min(due) - now) if due else None
