"""Choose complementary scene stills from the incident's retained evidence."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import islice
import logging
from pathlib import Path
from typing import Any

import cv2

from .bounded_snapshot import bounded_jpeg
from .growing_playlists import RateLimitedLog
from .incident_presenter import _event_row, _finite_epoch
from .incident_utils import event_snapshot_path

_TRACE_LOG = RateLimitedLog(logging.getLogger(__name__))
MAX_INCIDENT_AI_IMAGES = 8
MAX_CROSS_CAMERA_IMAGES = 2
MAX_CROSS_CAMERA_CANDIDATES = 6
MAX_FILE_ATTEMPTS = 24


@dataclass(frozen=True)
class TitleFrame:
    source: str
    key: str | int
    camera: str
    epoch: float
    cover: bool = False
    approximate_time: bool = False
    match_strength: str = ""
    similarity: float | None = None


def _candidates(incident: Mapping[str, Any]) -> list[TitleFrame]:
    frames = []
    cover_id = incident.get("snapshot_observation_id")
    for subject in incident.get("scene_objects", []):
        for item in subject.get("observations", []):
            epoch = _finite_epoch(item.get("captured_at"))
            if item.get("snapshot_available") and item.get("id") and epoch is not None:
                frames.append(TitleFrame("observation", item["id"], item["camera_id"], epoch, item["id"] == cover_id))
    for item in incident.get("evidence_images", []):
        epoch = _finite_epoch(item.get("captured_epoch")) or _finite_epoch(item.get("captured_at"))
        if item.get("id") and epoch is not None:
            frames.append(TitleFrame("gallery", item["id"], item["camera_id"], epoch,
                                     approximate_time=item.get("frame_timestamp_exact") is False))
    for item in incident.get("events", []):
        epoch = _finite_epoch(item.get("snapshot_captured_at")) or _finite_epoch(item.get("created_at"))
        if item.get("snapshot_path") and item.get("id") and epoch is not None:
            cover = not cover_id and item["id"] == incident.get("representative_event_id")
            frames.append(TitleFrame("event", item["id"], item["camera_id"], epoch, cover,
                                     approximate_time=not item.get("snapshot_captured_at")))
    return frames


def title_frame_path(manager, frame: TitleFrame) -> Path | None:
    if frame.source == "observation":
        row = manager.events.scene_observation(frame.key)
    elif frame.source == "gallery":
        row = manager.events.scene_evidence_image(frame.key)
    else:
        row = manager.events.get(frame.key)
    if row and row.get("snapshot_path"):
        return event_snapshot_path(manager.storage_dir, row, manager.media_storage)
    return None


def cross_camera_frames(incident, trace, get_event):
    """Use only linked/appearance matches. Shared class and time alone are too weak."""
    ranks = {"confirmed_identity": 4, "automatic_identity": 3, "possible_identity": 2, "appearance_similarity": 1}
    owned = {int(event["id"]) for event in incident.get("events") or [] if event.get("id")}
    owned.update(int(key) for key in incident.get("event_ids") or [])
    if trace.get("anchor_event_id"):
        owned.add(int(trace["anchor_event_id"]))
    anchor_camera = trace.get("anchor_camera_id") or incident.get("camera_id")
    matches = sorted((m for m in trace.get("matches", []) if m.get("match_strength") in ranks),
                     key=lambda m: (-ranks[m["match_strength"]], -float(m.get("confidence") or 0),
                                    abs(float(m.get("seconds_from_anchor") or 0))))
    candidates = []
    for match in matches:
        key = int(match.get("event_id") or 0)
        if key <= 0 or key in owned:
            continue
        owned.add(key)
        stored = get_event(key)
        if not stored:
            continue
        event = _event_row(stored)
        camera = event.get("camera_id")
        epoch = _finite_epoch(event.get("snapshot_captured_at")) or _finite_epoch(event.get("created_at"))
        if not camera or camera == anchor_camera or epoch is None:
            continue
        similarity = match.get("appearance_similarity")
        candidates.append(TitleFrame("event", key, camera, epoch,
                                     approximate_time=not event.get("snapshot_captured_at"),
                                     match_strength=match["match_strength"],
                                     similarity=similarity if isinstance(similarity, (float, int)) and 0 <= similarity <= 1 else None))
        if len(candidates) == MAX_CROSS_CAMERA_CANDIDATES:
            break
    return candidates


def _metadata(frame, camera_names, start):
    metadata = {"camera": camera_names.get(frame.camera) or "camera",
                "second": round(frame.epoch - start, 1) if start is not None else None}
    if frame.approximate_time:
        metadata["approximate_time"] = True
    if frame.match_strength:
        # Trace scores link incidents. The representative event's cover can differ
        # from the observation/event that supplied the matching appearance vector.
        metadata.update(relation="cross_camera_candidate", match_strength=frame.match_strength,
                        match_scope="related_incident", frame_role="representative_event_cover")
        if frame.similarity is not None:
            metadata["similarity"] = frame.similarity
    return metadata


@dataclass
class IncidentEvidenceLoader:
    incident: Mapping[str, Any]
    camera_names: Mapping[str, str]
    locate: Callable[[TitleFrame], Path | None]
    trace_frames: Callable[[], list[TitleFrame] | None]
    cross_camera_available: bool = field(default=False, init=False)
    cross_camera_context: list[dict[str, Any]] = field(default_factory=list, init=False)

    def __call__(self):
        try:
            trace = self.trace_frames()
        except Exception as exc:
            # This lookup enriches the review; keep usable local evidence if the
            # trace service or its index fails. Avoid logging identity-bearing details.
            _TRACE_LOG.log(logging.WARNING, "incident_ai", "cross_camera",
                           "Cross-camera evidence lookup unavailable (%s)", type(exc).__name__)
            trace = None
        self.cross_camera_available = trace is not None
        candidates = trace or []
        start = _finite_epoch(self.incident.get("start_epoch")) or _finite_epoch(self.incident.get("start_at"))
        self.cross_camera_context = [_metadata(frame, self.camera_names, start) for frame in candidates]
        return incident_title_images(self.incident, self.camera_names, self.locate, cross_camera=candidates)


def incident_title_images(
    incident: Mapping[str, Any], camera_names: Mapping[str, str], locate: Callable[[TitleFrame], Path | None],
    *, cross_camera: list[TitleFrame] | None = None,
) -> list[tuple[dict[str, Any], bytes]]:
    files = set()
    encoded = set()

    def read(frame):
        try:
            path = locate(frame)
            if path is None or path in files:
                return None
            files.add(path)
            jpeg = bounded_jpeg(path)
        except (OSError, cv2.error):
            # Retention may remove a file at any point; try another scene still.
            return None
        if jpeg in encoded:
            return None
        encoded.add(jpeg)
        return jpeg

    def local_images():
        candidates = _candidates(incident)
        attempted = []

        def priority(frame):
            if not attempted:
                return frame.cover, -frame.epoch
            return (
                all(other.camera != frame.camera for other in attempted),
                all(other.source != frame.source for other in attempted),
                min(abs(other.epoch - frame.epoch) for other in attempted),
            )

        for _ in range(MAX_FILE_ATTEMPTS):
            if not candidates:
                break
            frame = max(candidates, key=priority)
            candidates.remove(frame)
            attempted.append(frame)
            jpeg = read(frame)
            if jpeg is not None:
                candidates = [other for other in candidates if (other.camera, other.epoch) != (frame.camera, frame.epoch)]
                yield frame, jpeg

    local = local_images()
    images = list(islice(local, MAX_INCIDENT_AI_IMAGES - MAX_CROSS_CAMERA_IMAGES))
    matched_cameras = set()
    remaining = list(cross_camera or [])
    matched_count = 0
    while remaining and matched_count < MAX_CROSS_CAMERA_IMAGES:
        # Prefer the strongest remaining match on a camera not yet represented.
        frame = next((item for item in remaining if item.camera not in matched_cameras), remaining[0])
        remaining.remove(frame)
        jpeg = read(frame)
        if jpeg is not None:
            images.append((frame, jpeg))
            matched_cameras.add(frame.camera)
            matched_count += 1
    images.extend(islice(local, MAX_INCIDENT_AI_IMAGES - len(images)))
    start = _finite_epoch(incident.get("start_epoch")) or _finite_epoch(incident.get("start_at"))
    return [(_metadata(frame, camera_names, start), jpeg)
            for frame, jpeg in sorted(images, key=lambda pair: pair[0].epoch)]
