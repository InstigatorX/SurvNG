"""Admin API for classification datasets, one training job, and model registry.

These routes do not load the primary detector and do not activate a model on
their own. Activation only updates the classification registry.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .contracts import AdaptiveClassificationError, ArtifactError
from .service import ClassificationBusy, ClassificationService


class ImportBody(BaseModel):
    dataset: str
    pad: float = Field(default=0.15, ge=0.0, le=1.0)
    min_side: int = Field(default=48, ge=1, le=4096)
    window_seconds: int = Field(default=120, ge=1, le=86400)


class TrainBody(BaseModel):
    seed: int = 0
    extractor: str = ""
    allow_reference: bool = False


class LabelBody(BaseModel):
    verified_label: str = Field(min_length=1, max_length=80)


class IncidentCropBody(BaseModel):
    observation_id: str = Field(min_length=1, max_length=200)
    verified_label: str = Field(min_length=1, max_length=80)


def create_classification_router(service: ClassificationService, resolve_incident_crop=None) -> APIRouter:
    router = APIRouter(prefix="/api/classification", tags=["classification"])

    @router.get("/pipelines")
    def pipelines() -> dict[str, object]:
        return {"pipelines": service.pipelines()}

    @router.get("/samples")
    def samples(
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=100),
        split: str = Query(default=""),
    ) -> dict[str, object]:
        return _call(lambda: service.samples(offset=offset, limit=limit, split=split))

    @router.post("/incidents/crops")
    def copy_incident_crop(body: IncidentCropBody) -> dict[str, object]:
        if resolve_incident_crop is None:
            raise HTTPException(status_code=404, detail="incident crops are not connected")

        def action() -> dict[str, object]:
            crop = dict(resolve_incident_crop(body.observation_id))
            crop["verified_label"] = body.verified_label
            return service.copy_verified_crop(crop)

        return _call(action)

    @router.post("/samples/{sample_id:path}/label")
    def label_sample(sample_id: str, body: LabelBody) -> dict[str, object]:
        return _call(lambda: service.label_sample(sample_id, body.verified_label))

    @router.post("/datasets/import")
    def import_dataset(body: ImportBody) -> dict[str, object]:
        return _call(lambda: service.start_import(
            Path(body.dataset),
            pad=body.pad,
            minimum_side=body.min_side,
            window_seconds=body.window_seconds,
        ))

    @router.post("/jobs")
    def start_job(body: TrainBody) -> dict[str, object]:
        return _call(lambda: service.start_training(
            seed=body.seed,
            extractor=body.extractor,
            allow_reference=body.allow_reference,
        ))

    @router.get("/jobs")
    def list_jobs() -> dict[str, object]:
        jobs = _call(service.list_jobs)
        return {"jobs": jobs}

    @router.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, object]:
        return _call(lambda: service.get_job(job_id))

    @router.delete("/jobs/{job_id}")
    def cancel_job(job_id: str) -> dict[str, object]:
        return _call(lambda: service.cancel(job_id))

    @router.get("/shadow")
    def shadow() -> dict[str, object]:
        return _call(service.shadow_status)

    @router.get("/models")
    def models() -> dict[str, object]:
        return _call(service.models)

    @router.post("/models/{model_id}/activate")
    def activate(model_id: str) -> dict[str, object]:
        return _call(lambda: service.activate(model_id))

    @router.post("/models/{model_id}/rollback")
    def rollback(model_id: str) -> dict[str, object]:
        if model_id != "animal":
            raise HTTPException(status_code=404, detail="rollback names the pipeline id")
        return _call(service.rollback)

    return router


def _call(action):
    try:
        return action()
    except ClassificationBusy as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ArtifactError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except AdaptiveClassificationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
