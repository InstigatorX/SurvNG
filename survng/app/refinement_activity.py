"""Recent turns of one camera's synchronous refinement worker, for the local socket."""

from __future__ import annotations

import hashlib
import math
import threading
import time
import uuid
from collections import deque
from itertools import islice
from typing import Any

# The jobs ledger owns durable identity, readiness, releases and terminal state.
# This short window explains which work occupied the worker between ledger writes.
# A single worker drained 62 transitions between ten-second owner polls.
# Keep slack for one burst, without expanding ordinary socket responses.
NORMAL_ACTIVITY_ROWS = 24
MAX_ACTIVITY_ROWS = 64
BURST_WINDOW_SECONDS = 15.0
SLOW_EMPTY_CLAIM_SECONDS = 0.1
_OPTIONAL_STAGES = frozenset({"verification", "cover", "discovery", "best_cover"})
_PHASES = _OPTIONAL_STAGES | {"stopped", "maintenance", "claim", "idle"}
_ACTIONS = _OPTIONAL_STAGES | {
    "expire", "invalid_payload", "lease_lost", "defer", "reschedule", "retry",
    "failed", "superseded", "complete", "retry_write_failed", "worker_error", "store_retry",
}
_EVIDENCE_STAGES = frozenset({
    "recording_lookup", "decode_memory_wait", "decode_process_wait", "frame_decode",
    "inference", "recorded_refinement", "checkpoint", "completion", "complete", "release",
})
_RETRY_REASONS = frozenset({
    "execution", "nonterminal", "checkpoint", "completion_handler", "complete", "invalid_payload",
})
_DECISION_REASONS = frozenset({
    "refinement_unavailable_preserved", "no_eligible_object", "object_not_motion_correlated",
    "scene_activity_unsupported",
})
_SAMPLE_COUNTS = (
    "refinement_plan_samples", "recording_samples_requested", "recording_samples_decoded",
    "recording_fallback_samples", "recording_batch_processes", "recording_index_hole_lookups",
    "recording_cut_rechecks", "recording_open_segment_lookups", "refinement_early_exit_skipped",
    "recording_tail_probes", "recording_tail_recoveries",
)
_SAMPLE_DURATIONS = (
    "recording_wait_ms", "frame_decode_ms", "detector_request_ms", "recording_tail_probe_ms",
    "temporal_confirmation_wait_ms", "decode_budget_wait_ms", "workflow_ms",
)


def _decision_fields(rejection: object, sampling: object, timing: object) -> dict[str, Any]:
    # Keep the recording pipeline out of the local status client's imports.
    from .motion_pipeline.recorded_evidence import SamplingFailure

    def failure(value: object) -> str | None:
        if type(value) in (str, SamplingFailure):
            return next((item.value for item in SamplingFailure if item.value == value), None)
        return None

    reason = rejection if type(rejection) is str else None
    fields: dict[str, Any] = {
        "sampling_failure": failure(rejection) or failure(sampling),
        "decision_reason": reason if reason in _DECISION_REASONS else None,
    }
    if type(timing) is not dict:
        return fields
    phases = timing.get("phases_ms")
    phases = phases if type(phases) is dict else {}
    # Counts arrive as floats. Missing or invalid measurements are not zeros.
    for key in _SAMPLE_COUNTS:
        value = phases.get(key)
        if type(value) in (float, int) and 0 <= value < 2**53 and value == int(value):
            fields[key] = int(value)
    for key in _SAMPLE_DURATIONS:
        value = (timing if key == "workflow_ms" else phases).get(key)
        if type(value) in (float, int) and 0 <= value < 2**53:
            fields[key] = round(value, 3)
    return fields


def _epoch(value: object) -> float | None:
    if isinstance(value, int) and 0 <= value < 2**63:
        return float(value)
    return value if isinstance(value, float) and math.isfinite(value) else None


class RefinementActivity:
    """Only the worker writes. Never hold the snapshot lock across a work call.

    at is the wall clock at return. Durations are monotonic occupancy between
    stage reports, including waits, not pure detector or decoder service time.
    Periodic expiration counts are supplemental. The ledger also expires
    rows during claim, including when no work survives that claim. A slow
    empty claim measures occupancy only. A claim error can occur after commit
    during audit reconciliation, before a job identity reaches this worker.
    """

    def __init__(self) -> None:
        self.instance = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._recent: deque[tuple[float, dict[str, Any]]] = deque(maxlen=MAX_ACTIVITY_ROWS)
        self._sequence = 0
        self._job: str | None = None
        self._retry_fields: dict[str, Any] | None = None
        self._stage = "stopped"
        self._started = self._stage_started = time.monotonic()
        self._stage_ms: dict[str, float] = {}

    def _append(self, action: str, **fields: Any) -> None:
        self._sequence += 1
        self._recent.append((time.monotonic(), {
            "seq": self._sequence, "at": time.time(), "action": action, **fields,
        }))

    def burst_rows(self) -> int:
        """Advisory demand for spare socket rows, independent of reader state."""
        with self._lock:
            cutoff = time.monotonic() - BURST_WINDOW_SECONDS
            count = 0
            for stamp, _ in reversed(self._recent):
                if stamp < cutoff:
                    break
                count += 1
            return max(0, count - NORMAL_ACTIVITY_ROWS)

    def begin(self, stage: str) -> None:
        """Enter a worker phase. Idle polling must not evict substantive history."""
        with self._lock:
            self._started = self._stage_started = time.monotonic()
            self._stage = stage if stage in _PHASES else "other"
            self._job = None
            self._retry_fields = None
            self._stage_ms = {}

    def empty_claim(self) -> None:
        with self._lock:
            elapsed = time.monotonic() - self._started
            if elapsed >= SLOW_EMPTY_CLAIM_SECONDS:
                self._append("slow_empty_claim", elapsed_ms=round(elapsed * 1000, 3))

    def reuse_local_result(self) -> None:
        # The durable row still reflects the original scheduling class.
        with self._lock:
            self._append("reuse_local_result", job=self._job)

    def claimed(self, row: dict[str, Any]) -> None:
        # A stable offline join even for older ledgers with non-digest job IDs.
        tag = hashlib.sha256(str(row["id"]).encode()).hexdigest()[:16]
        payload = row["payload"] if isinstance(row.get("payload"), dict) else {}
        qualification = payload.get("qualification")
        if isinstance(payload.get("refined_outcome"), dict):
            kind = "checkpoint"
        elif isinstance(qualification, dict) and qualification.get("scene_discovery"):
            kind = "discovery"
        elif payload.get("existing_event_id") is not None:
            kind = "event"
        elif row.get("route_watch_id") is not None:
            kind = "route"
        else:
            kind = "probe"
        with self._lock:
            now = time.monotonic()
            self._append(
                "reclaim" if row.get("reclaimed") else "claim",
                job=tag, kind=kind, attempt=int(row["attempts"]), reserved=row.get("reserved") is True,
                lease_until=_epoch(row.get("lease_until")), available_at=_epoch(row.get("available_at")),
                ready=_epoch(payload.get("evidence_ready_epoch")),
                elapsed_ms=round((now - self._started) * 1000, 3),
            )
            self._started = self._stage_started = now
            self._stage = "recorded_refinement"
            self._job = tag

    def _account(self, now: float) -> None:
        elapsed = (now - self._stage_started) * 1000
        self._stage_ms[self._stage] = self._stage_ms.get(self._stage, 0.0) + elapsed
        self._stage_started = now

    def evidence_stage(self, stage: str) -> None:
        # Downstream reporters cannot introduce arbitrary fields or free text.
        if stage in _EVIDENCE_STAGES:
            with self._lock:
                self._account(time.monotonic())
                self._stage = stage

    def prepare_retry(
        self, reason: str, *, rejection: object = None, sampling: object = None, timing: object = None,
    ) -> None:
        """Retain why release was requested even if the ledger write fails."""
        category = reason if type(reason) is str and reason in _RETRY_REASONS else None
        fields = _decision_fields(rejection, sampling, timing) if category == "nonterminal" else {}
        with self._lock:
            self._retry_fields = {"retry_reason": category, "retry_stage": self._stage, **fields}

    def finish(self, action: str, *, count: int | None = None) -> None:
        with self._lock:
            now = time.monotonic()
            fields: dict[str, Any] = {"elapsed_ms": round((now - self._started) * 1000, 3)}
            if count is not None:
                fields["count"] = int(count)
            if action in ("store_retry", "worker_error"):
                fields["stage"] = self._stage
            if self._job:
                self._account(now)
                fields["job"] = self._job
                if self._retry_fields:
                    fields.update(self._retry_fields)
                fields["stage_ms"] = {key: round(ms, 3) for key, ms in self._stage_ms.items()}
            self._append(action if action in _ACTIONS else "other", **fields)
            self._job = None
            self._retry_fields = None
            self._stage = "between_turns"
            self._started = self._stage_started = now

    def retry(self, retrying: bool | None) -> None:
        self.finish("lease_lost" if retrying is None else "retry" if retrying else "failed")

    def snapshot(self, limit: int = MAX_ACTIVITY_ROWS) -> dict[str, Any]:
        # evicted counts the prefix omitted from this snapshot. It may shrink
        # as the limit grows. Compare (instance, seq) across polls.
        with self._lock:
            now = time.monotonic()
            keep = min(len(self._recent), max(0, limit))
            return {
                "instance": self.instance,
                "active": {
                    "job": self._job, "stage": self._stage,
                    "elapsed_ms": round((now - self._started) * 1000, 3),
                    "stage_ms": round((now - self._stage_started) * 1000, 3),
                },
                "evicted": self._sequence - keep,
                "recent": [
                    {**row, "stage_ms": dict(row["stage_ms"])} if "stage_ms" in row else dict(row)
                    for _, row in islice(self._recent, len(self._recent) - keep, None)
                ],
            }
