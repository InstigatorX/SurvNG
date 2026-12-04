"""One isolated classification job at a time.

The worker is a spawned process. It lowers its scheduling priority and asks
the kernel to reclaim it before the SurvNG service. It never activates a model.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from .cache import ClassificationStore
from .contracts import (
    ANIMAL_LABEL_MAP,
    ANIMAL_PIPELINE,
    CROP_PREPROCESS_VERSION,
    AdaptiveClassificationError,
    Thresholds,
)
from .reference import ReferenceExtractor
from .shadow import ShadowClassifier
from .train import train_classifier
from .yolo_import import _refuse_secrets, import_yolo_dataset, load_manifest


class ClassificationBusy(AdaptiveClassificationError):
    """A job is already running in this workspace."""


class ClassificationDisabled(ClassificationBusy):
    """Mutations are refused until an admin enables classification."""


def classification_root(data_dir: str = "") -> Path:
    text = str(data_dir or "").strip()
    if text:
        return Path(text)
    configured = os.environ.get("SURVNG_CLASSIFICATION_DIR", "").strip()
    return Path(configured or "/var/lib/survng/classification")


def incident_crop_from_observation(row: dict[str, object], image_path: Path) -> dict[str, object]:
    """Describe one stored observation. This does not write the observation."""

    payload = json.loads(str(row.get("payload_json") or "{}"))
    if not isinstance(payload, dict):
        raise AdaptiveClassificationError("observation payload is not an object")
    box = payload.get("box")
    if not isinstance(box, dict):
        raise AdaptiveClassificationError("observation has no box")
    observation_id = str(row.get("id") or "")
    if not observation_id:
        raise AdaptiveClassificationError("observation has no id")
    return {
        "observation_id": observation_id,
        "source_image": str(image_path),
        "parent_label": str(payload.get("label") or ""),
        "box": box,
        "camera": str(row.get("camera_id") or ""),
        "timestamp": str(row.get("captured_epoch") or ""),
        "group_id": f"incident:{row.get('camera_id') or 'camera'}:{row.get('object_id') or observation_id}",
    }


def _alive(pid: int) -> bool:
    """Return whether ``pid`` is still doing work.

    A finished child stays visible as a zombie until this process waits on it,
    and ``kill(pid, 0)`` still succeeds for that zombie.
    """

    if pid <= 0:
        return False
    try:
        waited, _status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        waited = 0
    except OSError:
        return False
    if waited:
        return False
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return False
    return not any(line.startswith("State:\tZ") for line in status.splitlines())


def _limit_threads() -> None:
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "1"
    try:
        os.nice(10)
    except OSError:
        return


def _watch_cancel(path: Path, cancel: threading.Event) -> None:
    def watch() -> None:
        while not cancel.wait(0.2):
            if path.is_file():
                cancel.set()
                return

    thread = threading.Thread(target=watch, name="classification-cancel", daemon=True)
    thread.start()


def worker_main(kind: str, payload: dict[str, object]) -> None:
    """Child entry point. ``spawn`` re-imports this function."""

    _limit_threads()
    result_path = Path(str(payload["result_path"]))
    cancel_path = Path(str(payload["cancel_path"]))
    cancel = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: cancel.set())
    _watch_cancel(cancel_path, cancel)
    try:
        if cancel.is_set():
            result = {"state": "cancelled", "error": "classification job was cancelled"}
        elif kind == "import":
            report = import_yolo_dataset(
                Path(str(payload["dataset"])),
                Path(str(payload["output"])),
                pad_fraction=float(payload["pad"]),
                minimum_side=int(payload["min_side"]),
                window_seconds=int(payload["window_seconds"]),
            )
            result = {"state": "completed", "summary": report}
        elif kind == "train":
            rows = _rows_for_training(Path(str(payload["output"])))
            if payload.get("allow_reference"):
                extractor = ReferenceExtractor()
            else:
                from .openvino_extractor import OpenVinoPackageExtractor

                extractor = OpenVinoPackageExtractor(Path(str(payload["extractor"])))
            trained = train_classifier(
                rows,
                ANIMAL_PIPELINE,
                ANIMAL_LABEL_MAP,
                extractor,
                Path(str(payload["output"])),
                seed=int(payload["seed"]),
                allow_reference=bool(payload.get("allow_reference")),
                thresholds=Thresholds(minimum_score=0.0, minimum_margin=0.0, minimum_prototype_cosine=-1.0),
                cancel=cancel,
            )
            result = {
                "state": str(trained.get("state") or "failed"),
                "run_id": str(trained.get("run_id") or ""),
                "model_id": str(trained.get("model_id") or ""),
                "error": str(trained.get("error") or ""),
                "summary": trained,
            }
        else:
            result = {"state": "failed", "error": f"unknown classification job {kind}"}
    except Exception as error:
        result = {"state": "failed", "error": str(error)}
    result_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = result_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    temporary.replace(result_path)


def _rows_for_training(root: Path) -> list[dict[str, object]]:
    rows = _merged_rows(root)
    if not rows:
        raise AdaptiveClassificationError("import a dataset before training")
    return rows


def _merged_rows(root: Path) -> list[dict[str, object]]:
    manifest = root / "samples.jsonl"
    imported = load_manifest(manifest) if manifest.is_file() else []
    database = root / "aoc.sqlite3"
    labels: dict[str, dict[str, object]] = {}
    copied: list[dict[str, object]] = []
    if database.is_file():
        store = ClassificationStore(database)
        try:
            labels = store.sample_labels()
            copied = store.dataset_rows()
        finally:
            store.close()
    by_id = {str(row.get("sample_id") or ""): dict(row) for row in imported}
    for row in copied:
        by_id[str(row.get("sample_id") or "")] = dict(row)
    rows = [by_id[key] for key in sorted(by_id) if key]
    for row in rows:
        overlay = labels.get(str(row.get("sample_id") or ""))
        if overlay is None:
            continue
        row["verified_label"] = overlay["verified_label"]
        row["review_status"] = overlay["review_status"]
    return rows


def spawn_worker(kind: str, payload: dict[str, object]) -> int:
    """Start a fresh interpreter so the request thread cannot deadlock the child."""

    request_path = Path(str(payload["result_path"])).with_suffix(".request.json")
    request_path.parent.mkdir(parents=True, exist_ok=True)
    request_path.write_text(json.dumps({"kind": kind, "payload": payload}), encoding="utf-8")
    log_handle = request_path.with_suffix(".log").open("ab")
    process = subprocess.Popen(
        [sys.executable, "-m", "survng.app.adaptive_classification.worker", str(request_path)],
        stdin=subprocess.DEVNULL,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_handle.close()
    if process.pid is None:
        raise AdaptiveClassificationError("classification worker did not start")
    return int(process.pid)


class ClassificationService:
    """Own one workspace directory and its single worker."""

    def __init__(self, root: Path, *, starter=spawn_worker, enabled: bool = True, extractor: str = "") -> None:
        self.root = Path(root)
        self._starter = starter
        self._lock = threading.Lock()
        self.enabled = enabled
        self.extractor = extractor
        self._shadow = ShadowClassifier(self)

    def reconfigure(self, config) -> None:
        """Switch the workspace without restarting the recorder."""

        root = classification_root(str(getattr(config, "data_dir", "") or ""))
        extractor = str(getattr(config, "extractor", "") or "")
        _refuse_secrets(root)
        if extractor:
            _refuse_secrets(Path(extractor))
        with self._lock:
            self._reap()
            if self.root.resolve() != root.resolve():
                store = self._store()
                try:
                    if store.running_job() is not None:
                        raise ClassificationBusy(
                            "classification data directory cannot change while a job is running"
                        )
                finally:
                    store.close()
            self.root = root
            self.enabled = bool(getattr(config, "enabled", False))
            self.extractor = extractor
            self._shadow.reset_model()
        if self.enabled:
            self._shadow.start()
        else:
            self._shadow.close()

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise ClassificationDisabled("classification is disabled")

    def _store(self) -> ClassificationStore:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs").mkdir(exist_ok=True)
        return ClassificationStore(self.root / "aoc.sqlite3")

    def pipelines(self) -> list[dict[str, object]]:
        pipeline = ANIMAL_PIPELINE
        return [{
            "pipeline_id": pipeline.pipeline_id,
            "parent_classes": sorted(pipeline.parent_classes),
            "subclasses": list(pipeline.subclasses),
            "advisory_subclasses": sorted(pipeline.advisory_subclasses),
            "minimum_verified_crops": pipeline.minimum_verified_crops,
        }]

    def samples(self, *, offset: int, limit: int, split: str = "") -> dict[str, object]:
        prepared = [
            row for row in _merged_rows(self.root)
            if not split or row.get("split") == split
        ]
        return {"count": len(prepared), "offset": offset, "samples": prepared[offset:offset + limit]}

    def label_sample(self, sample_id: str, verified_label: str) -> dict[str, object]:
        self._require_enabled()
        if verified_label not in ANIMAL_PIPELINE.subclasses:
            raise AdaptiveClassificationError(
                f"{verified_label} is not a subclass of {ANIMAL_PIPELINE.pipeline_id}"
            )
        known = {str(row.get("sample_id")) for row in self.samples(offset=0, limit=10**9)["samples"]}
        if sample_id not in known:
            raise FileNotFoundError(sample_id)
        store = self._store()
        try:
            store.put_sample_label(sample_id, verified_label)
        finally:
            store.close()
        return {"sample_id": sample_id, "verified_label": verified_label, "review_status": "verified"}

    def copy_verified_crop(self, crop: dict[str, object]) -> dict[str, object]:
        """Record a verified incident crop. The incident row is not modified."""

        self._require_enabled()
        verified = str(crop.get("verified_label") or "")
        if verified not in ANIMAL_PIPELINE.subclasses:
            raise AdaptiveClassificationError(
                f"{verified} is not a subclass of {ANIMAL_PIPELINE.pipeline_id}"
            )
        source = Path(str(crop.get("source_image") or ""))
        _refuse_secrets(source)
        if not source.is_file():
            raise FileNotFoundError(str(source))
        box = crop.get("box")
        if not isinstance(box, dict):
            raise AdaptiveClassificationError("incident crop has no box")
        try:
            pixels = {name: int(box[name]) for name in ("x1", "y1", "x2", "y2")}
        except (KeyError, TypeError, ValueError) as error:
            raise AdaptiveClassificationError("incident crop box is invalid") from error
        if pixels["x2"] <= pixels["x1"] or pixels["y2"] <= pixels["y1"]:
            raise AdaptiveClassificationError("incident crop box is empty")
        observation_id = str(crop.get("observation_id") or "")
        if not observation_id:
            raise AdaptiveClassificationError("incident crop has no observation id")
        digest = hashlib.sha256()
        with source.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        sample_id = f"incident:{observation_id}"
        row = {
            "sample_id": sample_id,
            "content_hash": digest.hexdigest(),
            "source_image": str(source.resolve()),
            "box": pixels,
            "parent_label": str(crop.get("parent_label") or ""),
            "verified_label": verified,
            "review_status": "verified",
            "annotation_source": "incident_observation",
            "group_id": str(crop.get("group_id") or f"incident:{observation_id}"),
            "split": "train",
            "camera": str(crop.get("camera") or ""),
            "timestamp": str(crop.get("timestamp") or ""),
            "preprocessing_version": CROP_PREPROCESS_VERSION,
            "flagged_cross_split": False,
            "observation_id": observation_id,
        }
        store = self._store()
        try:
            store.put_dataset_row(sample_id, row)
        finally:
            store.close()
        return row

    def start_import(self, dataset: Path, *, pad: float, minimum_side: int, window_seconds: int) -> dict[str, object]:
        self._require_enabled()
        dataset = Path(dataset)
        _refuse_secrets(dataset)
        _refuse_secrets(self.root)
        if not dataset.is_dir():
            raise FileNotFoundError(str(dataset))
        return self._start("import", {
            "dataset": str(dataset),
            "output": str(self.root),
            "pad": pad,
            "min_side": minimum_side,
            "window_seconds": window_seconds,
        })

    def start_training(self, *, seed: int, extractor: str, allow_reference: bool) -> dict[str, object]:
        self._require_enabled()
        if not extractor and self.extractor and not allow_reference:
            extractor = self.extractor
        if allow_reference and extractor:
            raise AdaptiveClassificationError("an extractor and the reference flag cannot be combined")
        if not allow_reference:
            if not extractor:
                raise AdaptiveClassificationError("training needs an extractor package")
            package = Path(extractor)
            _refuse_secrets(package)
            if not (package / "extractor.json").is_file():
                raise FileNotFoundError(str(package))
        if not _merged_rows(self.root):
            raise AdaptiveClassificationError("import a dataset before training")
        return self._start("train", {
            "output": str(self.root),
            "seed": seed,
            "extractor": extractor,
            "allow_reference": allow_reference,
        }, seed=seed, extractor=extractor)

    def get_job(self, job_id: str) -> dict[str, object]:
        with self._lock:
            self._reap()
            store = self._store()
            try:
                job = store.get_job(job_id)
            finally:
                store.close()
        if job is None:
            raise FileNotFoundError(job_id)
        return job

    def list_jobs(self) -> list[dict[str, object]]:
        with self._lock:
            self._reap()
            store = self._store()
            try:
                return store.list_jobs()
            finally:
                store.close()

    def cancel(self, job_id: str) -> dict[str, object]:
        with self._lock:
            self._reap()
            store = self._store()
            try:
                job = store.get_job(job_id)
                if job is None:
                    raise FileNotFoundError(job_id)
                if job["state"] == "running":
                    (self.root / "jobs" / f"{job_id}.cancel").write_text("cancelled\n", encoding="utf-8")
                    pid = int(job["pid"])
                    if _alive(pid):
                        os.kill(pid, signal.SIGTERM)
                    store.update_job(job_id, state="cancelled", finished_at=_stamp(), error="cancelled")
                job = store.get_job(job_id)
            finally:
                store.close()
        assert job is not None
        return job

    def note_observations(self, observations: list[dict[str, object]]) -> int:
        """Queue stored crops for shadow scoring. This does not read or write incidents."""

        return self._shadow.note(observations)

    def shadow_status(self) -> dict[str, object]:
        return self._shadow.status()

    def close_shadow(self) -> None:
        self._shadow.close()

    def models(self) -> dict[str, object]:
        store = self._store()
        try:
            active, previous = store.activation(ANIMAL_PIPELINE.pipeline_id)
            return {
                "pipeline_id": ANIMAL_PIPELINE.pipeline_id,
                "active_model_id": active,
                "previous_model_id": previous,
                "models": store.list_models(),
            }
        finally:
            store.close()

    def activate(self, model_id: str) -> dict[str, object]:
        self._require_enabled()
        store = self._store()
        try:
            if store.get_model(model_id) is None:
                raise FileNotFoundError(model_id)
            previous = store.activate(model_id)
        finally:
            store.close()
        return {"model_id": model_id, "previous_model_id": previous, "state": "active"}

    def rollback(self) -> dict[str, object]:
        self._require_enabled()
        store = self._store()
        try:
            restored = store.rollback(ANIMAL_PIPELINE.pipeline_id)
        finally:
            store.close()
        return {"model_id": restored, "state": "active"}

    def _start(self, kind: str, payload: dict[str, object], *, seed: int = 0, extractor: str = "") -> dict[str, object]:
        with self._lock:
            self._reap()
            store = self._store()
            try:
                if store.running_job() is not None:
                    raise ClassificationBusy("a classification job is already running")
                job_id = uuid.uuid4().hex[:16]
                store.insert_job(job_id, kind=kind, state="running", seed=seed, extractor=extractor)
                payload = dict(payload)
                payload["result_path"] = str(self.root / "jobs" / f"{job_id}.json")
                payload["cancel_path"] = str(self.root / "jobs" / f"{job_id}.cancel")
                try:
                    pid = int(self._starter(kind, payload))
                except Exception as error:
                    store.update_job(job_id, state="failed", error=str(error), finished_at=_stamp())
                    raise
                store.update_job(job_id, pid=pid)
                job = store.get_job(job_id)
            finally:
                store.close()
        assert job is not None
        return job

    def _reap(self) -> None:
        store = self._store()
        try:
            running = store.running_job()
            if running is None:
                return
            job_id = str(running["job_id"])
            if _alive(int(running["pid"])):
                return
            result_path = self.root / "jobs" / f"{job_id}.json"
            if not result_path.is_file():
                if int(running["pid"]) == 0:
                    return
                store.update_job(job_id, state="failed", error="worker exited", finished_at=_stamp())
                return
            result = json.loads(result_path.read_text(encoding="utf-8"))
            store.update_job(
                job_id,
                state=str(result.get("state") or "failed"),
                run_id=str(result.get("run_id") or ""),
                model_id=str(result.get("model_id") or ""),
                error=str(result.get("error") or ""),
                finished_at=_stamp(),
            )
        finally:
            store.close()


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat()
