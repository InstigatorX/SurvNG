from __future__ import annotations

from typing import Any

import numpy as np

from ..config import DetectorConfig
from .supervisor import InferenceSupervisor


class IsolatedDepthEstimator:
    def __init__(self, supervisor: InferenceSupervisor) -> None:
        self.supervisor = supervisor

    @property
    def config(self) -> DetectorConfig:
        return self.supervisor.config

    @property
    def enabled(self) -> bool:
        depth = self.config.depth
        return bool(depth.enabled and depth.resolved_model_path())

    @property
    def ready(self) -> bool:
        return bool(self.status().get("ready"))

    def enrich_objects(
        self,
        frame: np.ndarray,
        objects: list[dict[str, Any]],
        *,
        frame_offset_s: float | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return self.supervisor.estimate_depth_for_objects(
            frame,
            objects,
            frame_offset_s=frame_offset_s,
        )

    def status(self) -> dict[str, Any]:
        return self.supervisor.depth_status()
