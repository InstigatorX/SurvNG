"""Transactional ownership for inference and semantic search services."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from .config import DetectorConfig, SemanticSearchConfig
from .events import EventStore
from .inference import InferenceSupervisor, IsolatedDepthEstimator
from .semantic_search import SemanticIndex, build_semantic_search
from .media_storage import MediaStorageRegistry
from .security import redact_secret_text

LOGGER = logging.getLogger("uvicorn.error")


class InferenceLifecycle:
    """Own one replaceable inference/search runtime generation."""

    def __init__(
        self,
        *,
        config: DetectorConfig,
        semantic_config: SemanticSearchConfig,
        storage_dir: Path,
        events: EventStore,
        semantic_index: SemanticIndex,
        media_storage: MediaStorageRegistry | None = None,
    ) -> None:
        self.storage_dir = storage_dir
        self.events = events
        self.semantic_index = semantic_index
        self.media_storage = media_storage
        self.detector = InferenceSupervisor(config)
        self.depth_estimator = IsolatedDepthEstimator(self.detector)
        try:
            self.semantic_search = build_semantic_search(
                semantic_config,
                semantic_index,
            )
        except BaseException:
            try:
                self.detector.stop()
            except Exception as error:
                LOGGER.error(
                    "inference construction rollback failed: %s",
                    redact_secret_text(error),
                )
            raise
        self._lock = threading.RLock()
        self._core_started = False
        self._core_ready = False
        self._auxiliary_started = False
        self._closed = False
        self._retired_cleanup: list[tuple[str, Callable[[], object]]] = []

    def start_core(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("inference lifecycle is closed")
            if self._core_started:
                return
            try:
                if not self.detector.start():
                    # A model/device can be temporarily unavailable at boot.
                    # Keep the application usable and let runtime maintenance
                    # retry the isolated inference pool.
                    self._core_started = True
                    self._core_ready = False
                    LOGGER.warning("inference pool is unavailable at startup; retrying in maintenance")
                    return
            except BaseException:
                try:
                    self.detector.stop()
                except Exception as error:
                    LOGGER.error(
                        "detector rollback failed after inference startup error: %s",
                        redact_secret_text(error),
                    )
                raise
            self._core_started = True
            self._core_ready = True

    def start_auxiliary(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("inference lifecycle is closed")
            if self._auxiliary_started:
                return
            try:
                self.semantic_search.start(
                    self.events,
                    self.storage_dir,
                    getattr(self, "media_storage", None),
                )
            except BaseException:
                try:
                    self.semantic_search.close()
                except Exception as error:
                    LOGGER.error(
                        "semantic search rollback failed after auxiliary startup error: %s",
                        redact_secret_text(error),
                    )
                raise
            self._auxiliary_started = True

    def close(self) -> None:
        """Close all inference-owned services, attempting every component."""
        with self._lock:
            if self._closed and not self._retired_cleanup:
                return
            failures: list[tuple[str, BaseException]] = []
            operations = tuple(self._retired_cleanup) if self._closed else (
                ("semantic search", self.semantic_search.close),
                *tuple(self._retired_cleanup),
                ("inference", self.detector.stop),
            )
            self._retired_cleanup = []
            for label, operation in operations:
                try:
                    operation()
                except BaseException as error:
                    failures.append((label, error))
                    self._retired_cleanup.append((label, operation))
                    LOGGER.error(
                        "%s shutdown failed: %s",
                        label,
                        redact_secret_text(error),
                    )
            self._core_started = False
            self._core_ready = False
            self._auxiliary_started = False
            # Close admission immediately, but retain failed owners for the
            # next shutdown attempt instead of silently abandoning them.
            self._closed = True
            if failures:
                labels = ", ".join(label for label, _error in failures)
                first = failures[0][1]
                if not isinstance(first, Exception):
                    raise first
                raise RuntimeError(
                    f"inference lifecycle shutdown failed: {labels}"
                ) from None

    def reconfigure_policy(self, config: DetectorConfig) -> None:
        with self._lock:
            self._ensure_open()
            self.detector.update_runtime_config(config)

    def reconfigure_roles(
        self,
        config: DetectorConfig,
        roles: set[str],
        *,
        restore_degraded: bool = False,
    ) -> None:
        """Replace selected inference roles with complete rollback on failure."""
        with self._lock:
            self._ensure_open()
            previous_config = self.detector.config.model_copy(deep=True)
            previous_degraded = "object" in roles and self.detector.object_model_unavailable()
            inference_applied = False
            try:
                self.detector.reconfigure_roles(config, roles, restore_degraded=restore_degraded)
                inference_applied = True
                if "object" in roles and self.detector.object_model_unavailable():
                    self._core_ready = False
                if "object" in roles and self._core_started and not self._core_ready and not restore_degraded:
                    # A corrected model path can recover degraded startup now.
                    # Check the other roles too before reopening admission.
                    self._core_ready = self.detector.start()
            except BaseException:
                if inference_applied:
                    try:
                        self.detector.reconfigure_roles(previous_config, roles, restore_degraded=previous_degraded)
                        if previous_degraded:
                            self._core_ready = False
                    except Exception as error:
                        LOGGER.error(
                            "failed to roll back inference roles: %s",
                            redact_secret_text(error),
                        )
                raise

    def reconfigure_semantic_search(self, config: SemanticSearchConfig) -> None:
        with self._lock:
            self._ensure_open()
            replacement = build_semantic_search(config, self.semantic_index)
            try:
                if self._auxiliary_started:
                    replacement.start(self.events, self.storage_dir)
            except BaseException:
                try:
                    replacement.close()
                except Exception as error:
                    LOGGER.error(
                        "failed to close rejected semantic search: %s",
                        redact_secret_text(error),
                    )
                raise
            previous = self.semantic_search
            self.semantic_search = replacement
            self._retire("previous semantic search", previous.close)

    def status(self) -> dict[str, object]:
        with self._lock:
            return {
                "core_started": self._core_started,
                "core_ready": getattr(self, "_core_ready", False),
                "auxiliary_started": self._auxiliary_started,
                "closed": self._closed,
                "retired_cleanup_pending": len(self._retired_cleanup),
            }

    def maintain(self) -> None:
        """Retry retirement cleanup and recover a degraded inference pool."""
        with self._lock:
            if self._core_started and not self._closed and self.detector.maintenance_retry_needed(
                core_ready=self._core_ready,
            ):
                self._core_ready = False
                try:
                    if self.detector.start():
                        self._core_ready = True
                        LOGGER.info("inference pool recovered during maintenance")
                except Exception as error:
                    LOGGER.warning(
                        "inference pool retry failed: %s", redact_secret_text(error)
                    )
            pending = self._retired_cleanup
            self._retired_cleanup = []
            for label, operation in pending:
                self._retire(label, operation)

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("inference lifecycle is closed")

    def _retire(self, label: str, operation: Callable[[], object]) -> None:
        try:
            operation()
        except Exception as error:
            LOGGER.error(
                "%s cleanup failed; retaining for shutdown retry: %s",
                label,
                redact_secret_text(error),
            )
            self._retired_cleanup.append((label, operation))
