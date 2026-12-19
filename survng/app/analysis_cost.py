"""Per-camera totals of what each incident analysis stage cost.

Reporting only. Each stage adds what one of its passes already measured;
nothing here times, decodes or infers anything. Totals are cumulative since
the process started and are read by the local observability snapshot.
"""
from __future__ import annotations

import math
import threading
from typing import Any, Mapping

# In the order an incident meets them.
STAGES = ("live", "discovery", "refinement", "confirmation", "cover", "tracking")
FIELDS = (
    "passes",
    "detector_calls",
    "detector_ms",
    "frames_decoded",
    # Tracking only: frames taken from the in-memory history, not decoded.
    "memory_frames",
    "decode_processes",
    # Tracking only: frame reads asked of the provider, including empty ones.
    "frame_reads",
    "decode_ms",
    "elapsed_ms",
)
MAX_CAMERAS = 256
# A notice's live check against its completed recorded refinement. "something"
# is any labeled detection the pass kept (the detector is asked at the candidate
# floor); "unavailable" is a live check without a verdict (no fresh live frame,
# or the detector request failed).
LIVE_OUTCOMES = ("unavailable", "nothing", "something")
# "incident": the refined event belongs to an incident once refinement is done.
REFINEMENT_OUTCOMES = ("nothing", "candidates", "incident")


class AnalysisCostLedger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._totals: dict[str, dict[str, dict[str, float]]] = {}
        self._views: dict[str, int] = {}
        self._comparisons: dict[str, dict[str, int]] = {}

    def record(self, camera_id: str, stage: str, **amounts: float) -> None:
        if stage not in STAGES:
            raise ValueError(f"unknown analysis stage: {stage}")
        camera_id = str(camera_id)
        with self._lock:
            camera = self._totals.get(camera_id)
            if camera is None:
                if len(self._totals) >= MAX_CAMERAS:
                    return
                camera = self._totals[camera_id] = {}
            totals = camera.setdefault(stage, dict.fromkeys(FIELDS, 0.0))
            totals["passes"] += 1.0
            for name, amount in amounts.items():
                if name not in FIELDS or name == "passes":
                    raise ValueError(f"unknown analysis cost field: {name}")
                try:
                    amount = float(amount)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(amount) and amount > 0:
                    totals[name] += amount

    def record_view(self, camera_id: str) -> None:
        """Count one new camera view of an incident, the unit these costs are spent on."""
        camera_id = str(camera_id)
        with self._lock:
            if camera_id in self._views or len(self._views) < MAX_CAMERAS:
                self._views[camera_id] = self._views.get(camera_id, 0) + 1

    def record_live_comparison(self, camera_id: str, live: str | None, refinement: str | None) -> None:
        """Count one notice whose live check and recorded refinement both finished.

        ``None`` on either side, when its outcome could not be read, is counted
        as unclassified rather than guessed.
        """
        if live is not None and live not in LIVE_OUTCOMES:
            raise ValueError(f"unknown live outcome: {live}")
        if refinement is not None and refinement not in REFINEMENT_OUTCOMES:
            raise ValueError(f"unknown refinement outcome: {refinement}")
        key = "unclassified" if live is None or refinement is None else f"{live}:{refinement}"
        camera_id = str(camera_id)
        with self._lock:
            camera = self._comparisons.get(camera_id)
            if camera is None:
                if len(self._comparisons) >= MAX_CAMERAS:
                    return
                camera = self._comparisons[camera_id] = {}
            camera[key] = camera.get(key, 0) + 1

    def live_comparison(self, camera_id: str) -> dict[str, Any]:
        with self._lock:
            counts = dict(self._comparisons.get(str(camera_id), {}))
        return _comparison_rows(counts)

    def views(self, camera_id: str) -> int:
        with self._lock:
            return self._views.get(str(camera_id), 0)

    def record_sampling_pass(
        self, camera_id: str, stage: str, timings_ms: Mapping[str, Any], detector_calls: int,
    ) -> None:
        """Add one live or recorded sampling pass from its own phase timings."""
        self.record(
            camera_id,
            stage,
            detector_calls=detector_calls,
            detector_ms=timings_ms.get("detector_request_ms", 0.0),
            frames_decoded=timings_ms.get("recording_samples_decoded", 0.0),
            # Every sample the batch read missed is read again by a process of its own.
            decode_processes=_amount(timings_ms.get("recording_batch_processes"))
            + _amount(timings_ms.get("recording_fallback_samples")),
            decode_ms=timings_ms.get("frame_decode_ms", 0.0),
            elapsed_ms=timings_ms.get("workflow_ms", 0.0),
        )

    def snapshot(self, camera_id: str) -> dict[str, dict[str, int | float]]:
        with self._lock:
            camera = {stage: dict(totals) for stage, totals in self._totals.get(str(camera_id), {}).items()}
        return {
            stage: {
                name: round(value, 3) if name.endswith("_ms") else int(value)
                for name, value in camera.get(stage, dict.fromkeys(FIELDS, 0.0)).items()
            }
            for stage in STAGES
        }

    def reset(self) -> None:
        with self._lock:
            self._totals.clear()
            self._views.clear()
            self._comparisons.clear()


def _comparison_rows(counts: Mapping[str, Any]) -> dict[str, Any]:
    rows: dict[str, Any] = {
        live: {refinement: int(_amount(counts.get(f"{live}:{refinement}"))) for refinement in REFINEMENT_OUTCOMES}
        for live in LIVE_OUTCOMES
    }
    rows["unclassified"] = int(_amount(counts.get("unclassified")))
    return rows


def _amount(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


LEDGER = AnalysisCostLedger()


def shareable_report(status: Mapping[str, Any]) -> dict[str, Any]:
    """Reduce a runtime status snapshot to analysis cost, without camera names or ids."""
    process = status.get("process") if isinstance(status.get("process"), Mapping) else {}
    tracking = status.get("tracking") if isinstance(status.get("tracking"), Mapping) else {}
    settings = tracking.get("settings") if isinstance(tracking.get("settings"), Mapping) else {}
    cameras = sorted(
        (camera for camera in status.get("cameras") or [] if isinstance(camera, Mapping)),
        key=lambda camera: str(camera.get("id") or ""),
    )
    totals = {stage: dict.fromkeys(FIELDS, 0.0) for stage in STAGES}
    comparison_totals: dict[str, float] = {}
    rows = []
    views = 0
    for index, camera in enumerate(cameras, start=1):
        cost = camera.get("analysis_cost") if isinstance(camera.get("analysis_cost"), Mapping) else {}
        stages = cost.get("stages") if isinstance(cost.get("stages"), Mapping) else {}
        row = {stage: {name: _amount((stages.get(stage) or {}).get(name)) for name in FIELDS} for stage in STAGES}
        for stage in STAGES:
            for name in FIELDS:
                totals[stage][name] += row[stage][name]
        camera_views = int(_amount(cost.get("incident_views")))
        views += camera_views
        comparison = _comparison_counts(cost.get("live_vs_refinement"))
        for key, count in comparison.items():
            comparison_totals[key] = comparison_totals.get(key, 0.0) + count
        rows.append({
            "camera": f"camera-{index:02d}",
            "detection_enabled": bool(camera.get("detection_enabled")),
            "incident_views": camera_views,
            "stages": _rounded(row),
            "live_vs_refinement": _comparison_rows(comparison),
        })
    return {
        "schema": 3,
        "generated_at": str(status.get("generated_at") or ""),
        "instance_id": str(process.get("instance_id") or ""),
        "uptime_seconds": _amount(process.get("uptime_seconds")),
        "tracking_enabled": bool(settings.get("enabled")),
        "analysis_mode": str(settings.get("analysis_mode") or ""),
        "incident_views": views,
        "totals": _rounded(totals),
        "live_vs_refinement": _comparison_rows(comparison_totals),
        "cameras": rows,
    }


def _comparison_counts(rows: object) -> dict[str, float]:
    """Flatten a reported live/refinement table back to its counts."""
    if not isinstance(rows, Mapping):
        return {}
    counts = {"unclassified": _amount(rows.get("unclassified"))}
    for live in LIVE_OUTCOMES:
        row = rows.get(live) if isinstance(rows.get(live), Mapping) else {}
        for refinement in REFINEMENT_OUTCOMES:
            counts[f"{live}:{refinement}"] = _amount(row.get(refinement))
    return counts


def _rounded(stages: Mapping[str, Mapping[str, float]]) -> dict[str, dict[str, int | float]]:
    return {
        stage: {name: round(value, 3) if name.endswith("_ms") else int(value) for name, value in fields.items()}
        for stage, fields in stages.items()
    }
