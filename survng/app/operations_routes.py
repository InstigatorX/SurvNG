"""Operator logs, retention, and storage-maintenance HTTP boundary."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .database_health import retention_summary
from .decode_benchmark import DecodeBenchmark, recent_main_recordings
from .manager import AppManager
from .product_update import ProductUpdateService
from .storage_maintenance import (
    DEFAULT_ORPHAN_MIN_AGE_SECONDS,
    RECENT_MEDIA_SECONDS,
    StorageMaintenanceRunner,
    StorageReconciler,
)


class StorageMaintenanceRequest(BaseModel):
    apply: bool = False
    full: bool = False
    reclaim_orphans: bool = False
    reclaim_dry_run: bool = True
    orphan_min_age_seconds: float | None = Field(
        default=None,
        ge=RECENT_MEDIA_SECONDS,
        description=(
            "Minimum age in seconds before an unreferenced incident snapshot "
            f"or motion sample may be reclaimed (default {DEFAULT_ORPHAN_MIN_AGE_SECONDS})."
        ),
    )


class RecordingRetentionRequest(BaseModel):
    apply: bool = False


class ProductUpdateRequest(BaseModel):
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class OperationsRouteDependencies:
    get_manager: Callable[[], AppManager]
    manager_lock: threading.RLock
    log_rows: Callable[[], Sequence[dict[str, Any]]]
    storage_maintenance: StorageMaintenanceRunner
    request_server_restart: Callable[[], dict[str, Any]]
    product_update: ProductUpdateService
    decode_benchmark: DecodeBenchmark | None = None


def create_operations_router(deps: OperationsRouteDependencies) -> APIRouter:
    router = APIRouter()

    @router.get("/api/logs")
    def logs(limit: int = 300, level: str = "", q: str = "") -> dict[str, Any]:
        safe_limit = max(1, min(limit, 1000))
        wanted_level = level.strip().upper()
        query = q.strip().lower()
        history = list(deps.log_rows())
        rows = history[-safe_limit:]
        if wanted_level:
            levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
            try:
                allowed = set(levels[levels.index(wanted_level) :])
                rows = [row for row in rows if row.get("level") in allowed]
            except ValueError:
                rows = [row for row in rows if row.get("level") == wanted_level]
        if query:
            rows = [
                row
                for row in rows
                if query
                in f"{row.get('level', '')} {row.get('logger', '')} {row.get('message', '')} "
                f"{row.get('exception', '')}".lower()
            ]
        return {"lines": rows[-safe_limit:], "total": len(history)}

    @router.get("/api/retention/status")
    def recording_retention_status() -> dict[str, Any]:
        with deps.manager_lock:
            return deps.get_manager().recording.retention_status()

    @router.post("/api/retention/run", status_code=202)
    def run_recording_retention(
        request: RecordingRetentionRequest,
    ) -> dict[str, Any]:
        with deps.manager_lock:
            return deps.get_manager().recording.request_retention_run(
                apply=request.apply
            )

    @router.get("/api/maintenance/databases")
    def database_status() -> dict[str, Any]:
        with deps.manager_lock:
            manager = deps.get_manager()
        # No lifecycle lock during file reads. The snapshot only needs this
        # manager's immutable paths and the process-wide latency histograms.
        snapshot = manager.database_health.snapshot()
        return {**snapshot, "retention": retention_summary(manager.database_retention.status())}

    @router.get("/api/maintenance/storage")
    def storage_maintenance_status() -> dict[str, Any]:
        return deps.storage_maintenance.status()

    @router.post("/api/maintenance/storage", status_code=202)
    def start_storage_maintenance(
        request: StorageMaintenanceRequest,
    ) -> dict[str, Any]:
        with deps.manager_lock:
            active_manager = deps.get_manager()
            storage_dir = active_manager.storage_dir
            db_path = active_manager.events.db_path
            database_write_lock = active_manager.database_write_lock
            recorder = active_manager.recorder
            media_storage = active_manager.media_storage
        try:
            return deps.storage_maintenance.start(
                lambda cancel_event, progress: StorageReconciler(
                    storage_dir,
                    db_path,
                    recorder,
                    media_storage=media_storage,
                    cancel_event=cancel_event,
                    progress=progress,
                    database_write_lock=database_write_lock,
                ),
                apply=request.apply,
                full=request.full,
                reclaim_orphans=request.reclaim_orphans,
                reclaim_dry_run=request.reclaim_dry_run,
                orphan_min_age_seconds=request.orphan_min_age_seconds,
            )
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @router.delete("/api/maintenance/storage", status_code=202)
    def cancel_storage_maintenance() -> dict[str, Any]:
        try:
            return deps.storage_maintenance.cancel()
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @router.post("/api/system/restart", status_code=202)
    def restart_server() -> dict[str, Any]:
        try:
            return deps.request_server_restart()
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @router.get("/api/system/decode-test")
    def decode_test_status() -> dict[str, Any]:
        if deps.decode_benchmark is None:
            raise HTTPException(status_code=404, detail="decode test unavailable")
        return deps.decode_benchmark.status()

    @router.post("/api/system/decode-test", status_code=202)
    def start_decode_test() -> dict[str, Any]:
        if deps.decode_benchmark is None:
            raise HTTPException(status_code=404, detail="decode test unavailable")
        with deps.manager_lock:
            manager = deps.get_manager()
            ffmpeg_path = manager.config.ffmpeg_path
            sample_fps = float(manager.config.detector.tracking.sample_fps)
            workers = dict(manager.workers)
        try:
            # The recording index is read on the test's own thread, not this request's.
            return deps.decode_benchmark.start(
                ffmpeg_path=ffmpeg_path, sample_fps=sample_fps,
                recordings=lambda: recent_main_recordings(workers),
            )
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @router.get("/api/system/update")
    def product_update_status(
        refresh_remote: bool = False,
        branch: str | None = None,
    ) -> dict[str, Any]:
        return deps.product_update.status(
            refresh_remote=refresh_remote,
            branch=branch,
        )

    @router.post("/api/system/update", status_code=202)
    def start_product_update(
        request: ProductUpdateRequest | None = None,
    ) -> dict[str, Any]:
        try:
            return deps.product_update.start(
                branch=(request.branch if request is not None else None),
            )
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    return router
