from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from .config import MotionQualificationConfig
from .ema_v2 import CameraNotice, EmaQualified
from .database_polling import database_polling_session
from .motion import MotionQualificationResult
from .object_motion import temporal_object_motion_evidence
from .motion_audits import AUDITED_MODES, refinement_audit
from .motion_topics import (
    MotionTriggerKind,
    is_doorbell_topic,
    is_speech_topic,
    motion_trigger_kind,
)
from .camera_semantics import (
    CAMERA_NOTICE_ADMISSION_VERSION,
    camera_notice_admission,
    camera_semantic_reports,
    semantic_label_compatible,
)
from .motion_events import (
    MotionEventCoordinator,
    MotionTrigger,
    MotionTriggerBatch,
    RetryDisposition,
)

LOGGER = logging.getLogger(__name__)

# Durable refinement jobs replay a completion shortly after it lands, so recent
# ids are all that must be remembered to stay idempotent across a restart.
COMPLETED_REFINEMENT_MEMORY = 512
ENFORCING_MODES = AUDITED_MODES


class MotionAuditRecorder(Protocol):
    def record_audit(self, **kwargs: Any) -> dict[str, Any]: ...


class MotionDecisionQualification(Protocol):
    def settings(self) -> tuple[str, str, int]: ...
    def rescue_settings(self) -> tuple[bool, float]: ...
    def suppression_verification_rate(self) -> float: ...
    def qualify_burst(
        self,
        event_at: datetime,
        received_at: float,
        sensitivity: str,
        sample_source: Any,
    ) -> tuple[MotionQualificationResult, dict[str, Any]]: ...
    def with_pipeline_telemetry(
        self, result: MotionQualificationResult
    ) -> MotionQualificationResult: ...

class MotionDecisionIncidents(Protocol):
    def process(self, *args: Any, **kwargs: Any) -> Any: ...


class MotionDecisionMedia(Protocol):
    def sample_rejected_motion(
        self, event_at: datetime, result: MotionQualificationResult
    ) -> str: ...


class MotionDecisionState(Protocol):
    def publish_event(self, event_type: str, payload: dict[str, Any]) -> None: ...
    def record_decision(self, **kwargs: Any) -> None: ...
    def increment_stat(self, name: str, amount: int = 1) -> None: ...


TRIGGER_MANUAL = "manual"
TRIGGER_SPEECH = "speech"
TRIGGER_DOORBELL = "doorbell"
TRIGGER_SEMANTIC_CAMERA = "semantic_camera"
TRIGGER_GENERIC_CAMERA = "generic_camera"
TRIGGER_ADAPTIVE = "adaptive"
# Most authoritative first: a batch takes the first class any member has.
_TRIGGER_CLASS_PRECEDENCE = (
    TRIGGER_MANUAL,
    TRIGGER_DOORBELL,
    TRIGGER_SPEECH,
    TRIGGER_SEMANTIC_CAMERA,
    TRIGGER_GENERIC_CAMERA,
    TRIGGER_ADAPTIVE,
)
# Generic camera reports still need measured evidence to place motion in a zone.
CAMERA_PRIMARY_TRIGGER_CLASSES = frozenset(
    {TRIGGER_MANUAL, TRIGGER_DOORBELL, TRIGGER_SPEECH, TRIGGER_SEMANTIC_CAMERA}
)


def classify_motion_trigger(topic: str, message: str = "") -> str:
    """The one predicate separating manual, speech, semantic, generic and adaptive.

    SurvNG-owned topics are classified by ``motion_trigger_kind``; a camera
    notice is semantic only when its raw topic and payload affirm a subject.
    """
    kind = motion_trigger_kind(topic)
    if kind.is_ema:
        return TRIGGER_ADAPTIVE
    if kind is MotionTriggerKind.MANUAL:
        return TRIGGER_MANUAL
    if kind is MotionTriggerKind.SPEECH:
        return TRIGGER_SPEECH
    if kind is MotionTriggerKind.DOORBELL:
        return TRIGGER_DOORBELL
    if camera_notice_admission(topic, message)["kind"] == "semantic":
        return TRIGGER_SEMANTIC_CAMERA
    return TRIGGER_GENERIC_CAMERA


def batch_trigger_class(classes: list[str]) -> str:
    return next(
        (item for item in _TRIGGER_CLASS_PRECEDENCE if item in classes),
        TRIGGER_ADAPTIVE,
    )


def priority_motion_topic(topic: str, message: str = "") -> bool:
    return classify_motion_trigger(topic, message) in {
        TRIGGER_MANUAL,
        TRIGGER_SEMANTIC_CAMERA,
    }


def should_verify_suppression(decision_id: str, rate: float) -> bool:
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    sample = int.from_bytes(
        hashlib.sha256(decision_id.encode("utf-8")).digest()[:8],
        "big",
    ) / float(2**64)
    return sample < rate


def is_borderline_candidate(
    result: MotionQualificationResult,
    enabled: bool,
    margin: float,
) -> bool:
    return bool(
        enabled
        and not result.accepted
        and result.reason == "low_score"
        and result.score >= max(0.0, result.threshold - margin)
    )


def is_confident_nuisance(result: MotionQualificationResult) -> bool:
    """Return true only for EMA rejections backed by categorical evidence."""
    features = result.features
    if result.reason == "global_illumination_change":
        return float(features.get("global_change", 0.0)) >= float(
            features.get("global_change_threshold", 1.0)
        )
    if result.reason == "stationary_region":
        # At or above the threshold the region alone vetoed motion the scorer
        # would accept, so it is verified like stationary_foreground.
        return bool(
            result.score < result.threshold
            and int(features.get("stationary_region_count", 0)) > 0
            and float(features.get("motion_progress", 1.0)) < 0.55
            and float(features.get("robust_displacement", 1.0))
            < float(features.get("stationary_max_displacement_threshold", 0.0))
        )
    if result.reason == "persistent_scene_motion":
        return bool(
            float(features.get("motion_progress", 1.0)) < 0.45
            and float(features.get("direction_consistency", 1.0)) < 0.55
            and float(features.get("containment_radius", 1.0))
            < max(
                0.05,
                float(features.get("stationary_containment_threshold", 0.0)) * 2.0,
            )
        )
    return False


def audit_features(result: MotionQualificationResult) -> dict[str, Any]:
    features = dict(result.features)
    if result.telemetry:
        features["pipeline_telemetry"] = result.telemetry
    return features


def _live_audit_features(result: MotionQualificationResult, outcome: dict[str, Any]) -> dict[str, Any]:
    features = audit_features(result)
    if outcome.get("refinement_pending"):
        features.update(refinement_pending=True, live_object_detected=outcome.get("object_detected"))
    return features


@dataclass(frozen=True, slots=True)
class _BatchShape:
    """What raised a coalesced trigger batch, derived once per decision."""

    representative: MotionTrigger
    route_trigger: MotionTrigger | None
    received_at: float
    semantic_reports: list[dict[str, object]]
    priority: bool
    speech_trigger: bool
    speech_only: bool
    doorbell_trigger: bool
    adaptive_only: bool
    visual_backup: bool
    active_followup: bool
    live_probe: bool
    trigger_class: str
    # Persisted with the qualification so establishment, refinement and
    # restarts replay the same notice policy. Mutable: the decision adds
    # ``motion_validated`` for generic camera notices once EMA has run.
    camera_notice_policy: dict[str, Any]
    retained_notices: list[CameraNotice]
    ema: EmaQualified | None

    @property
    def camera_primary(self) -> bool:
        return self.trigger_class in CAMERA_PRIMARY_TRIGGER_CLASSES

    @property
    def trigger_source(self) -> str:
        if self.visual_backup:
            return "visual_backup"
        if self.active_followup:
            return "active_followup"
        if self.doorbell_trigger:
            # A press names the incident even when camera motion shares it.
            return "doorbell"
        if self.speech_only:
            return "speech"
        return "adaptive" if self.adaptive_only else "camera"


class MotionDecisionOrchestrator:
    """Own the trigger-to-audit/incident policy for one camera.

    Frame production and qualification remain injected capabilities. This class
    owns ordering, retries, suppression/rescue policy, durable-event boundaries,
    and audit correlation without knowing how any of those capabilities work.
    """

    def __init__(
        self,
        *,
        camera_id: str,
        events: MotionEventCoordinator,
        audit_recorder: MotionAuditRecorder,
        config: MotionQualificationConfig,
        qualification: MotionDecisionQualification,
        incidents: MotionDecisionIncidents,
        media: MotionDecisionMedia,
        analysis: Any,
        state: MotionDecisionState,
        model_labels: Callable[[], list[str]] | None = None,
    ) -> None:
        self._camera_id = camera_id
        self._events = events
        self._audit_recorder = audit_recorder
        self._config = config
        self._qualification = qualification
        self._incidents = incidents
        self._media = media
        self._analysis = analysis
        self._state = state
        self._model_labels = model_labels or (lambda: [])
        self._thread: threading.Thread | None = None
        self._refinement_completion_lock = threading.Lock()
        self._completed_refinement_contexts: set[str] = set()
        self._completed_refinement_order: deque[str] = deque()
        completion_setter = getattr(
            self._incidents,
            "set_refinement_completion_handler",
            None,
        )
        if callable(completion_setter):
            completion_setter(self._record_refined_outcome_from_context)

    def start(self, stop_event: threading.Event) -> None:
        """Start the sole decision worker owned by this orchestrator."""
        if self.running():
            return
        thread = threading.Thread(
            target=self.run,
            args=(stop_event,),
            name=f"motion-{self._camera_id}",
            daemon=False,
        )
        self._thread = thread
        try:
            thread.start()
        except BaseException:
            self._thread = None
            raise

    def request_stop(self) -> None:
        self._events.signal_stop()

    def wait_stopped(self, timeout: float) -> bool:
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=timeout)
        if thread.is_alive():
            return False
        self._thread = None
        return True

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def run(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                self.run_until_error(stop_event)
                break
            except Exception as error:
                failed_triggers = self._events.take_failed_active()
                self._state.increment_stat("event_worker_errors", 1)
                LOGGER.exception("motion event cycle failed for %s", self._camera_id)
                if failed_triggers:
                    if stop_event.is_set():
                        self._abort_episode_intents(failed_triggers)
                        self._events.release_deliveries(failed_triggers)
                    else:
                        disposition = self.retry_batch(
                            failed_triggers,
                            stop_event,
                            error=error,
                        )
                        if disposition == RetryDisposition.STOPPED:
                            self._abort_episode_intents(failed_triggers)
                            self._events.release_deliveries(failed_triggers)
        self._events.release_postponed()

    def retry_batch(
        self,
        triggers: MotionTriggerBatch | list[MotionTrigger | dict[str, Any]],
        stop_event: threading.Event,
        *,
        error: Exception | str = "motion decision failed",
    ) -> RetryDisposition:
        return self._events.schedule_retry(
            triggers,
            stop_event=stop_event,
            on_retry=lambda name: self._state.increment_stat(name, 1),
            on_drop=lambda name: self._state.increment_stat(name, 1),
            on_terminal=self._fail_episode_intents,
            error=str(error),
        )

    @database_polling_session()
    def run_until_error(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                first = self._events.next_trigger(timeout=0.5)
            except queue.Empty:
                continue
            if first is None:
                return
            if stop_event.is_set():
                claimed = MotionTriggerBatch((first,))
                self._abort_episode_intents(claimed)
                self._events.release_deliveries(claimed)
                return
            mode, _sensitivity, _frame_width = self._qualification.settings()
            # Managed episodes already merge queued observations. Keep
            # burst gathering for untracked legacy visual deliveries.
            immediate = mode == "camera_rescue" and (
                first.detection_intent_id or not motion_trigger_kind(first.topic).is_ema
            )
            triggers = self._events.coalesce(
                first,
                quiet_seconds=(
                    0.0
                    if immediate
                    else self._config.burst_quiet_seconds
                ),
                stop_event=stop_event,
            )
            if triggers is None:
                return
            self._events.set_active(triggers)
            self._process_batch(triggers, stop_event)

    def _process_batch(
        self,
        triggers: MotionTriggerBatch,
        stop_event: threading.Event,
    ) -> None:
        if stop_event.is_set():
            if not any(item.retry_count > 0 for item in triggers):
                self._abort_episode_intents(triggers)
            self._events.release_deliveries(triggers)
            self._complete_adaptive_trigger(triggers, complete_delivery=False)
            self._events.set_active(None)
            return
        self._mark_episode_intents_running(triggers)
        batch = self._classify_batch(triggers)
        representative = batch.representative
        event_at = representative.event_at
        received_at = batch.received_at
        decision_id = next(
            (item.decision_id for item in triggers if item.decision_id),
            "",
        ) or (batch.route_trigger.delivery_job_id if batch.route_trigger else "") or uuid.uuid4().hex
        for item in triggers:
            item.decision_id = decision_id

        mode, sensitivity, frame_width = self._qualification.settings()
        rescue_enabled, rescue_margin = self._qualification.rescue_settings()
        result, diagnostics = self._qualification_result(
            triggers=triggers,
            event_at=event_at,
            received_at=received_at,
            mode=mode,
            sensitivity=sensitivity,
            priority=batch.priority,
            adaptive_only=batch.adaptive_only,
            speech=batch.speech_trigger,
            camera_primary=batch.camera_primary,
            doorbell=batch.doorbell_trigger,
            ema=batch.ema,
        )
        if stop_event.is_set():
            self._abort_episode_intents(triggers)
            self._events.release_deliveries(triggers)
            self._complete_adaptive_trigger(triggers, complete_delivery=False)
            self._events.set_active(None)
            return

        borderline_candidate = is_borderline_candidate(
            result,
            rescue_enabled,
            rescue_margin,
        )
        verification_rate = self._qualification.suppression_verification_rate()
        confident_nuisance = is_confident_nuisance(result)
        if batch.trigger_class == TRIGGER_GENERIC_CAMERA:
            # Measured motion regions may place a generic notice in a zone only
            # when SurvNG's own qualification accepted that motion.
            batch.camera_notice_policy["motion_validated"] = bool(
                result.accepted and result.reason not in {
                    "insufficient_frames", "no_temporal_signal", "validation_unavailable_fail_open",
                    "illumination_verification_probe",
                }
            )
            if (
                batch.camera_notice_policy["motion_validated"]
                and result.features.get("motion_regions") and representative.detection_intent_id
            ):
                self._events.episode_controller.mark_camera_covered(
                    representative.detection_intent_id, result.features["motion_regions"],
                    result.features.get("motion_region_track_id"),
                )
            # A late background verdict can classify the scene as persistent
            # after the subject that triggered the notice has moved on. Verify
            # the object without treating the motion as validated.
            if (
                result.reason == "persistent_scene_motion"
                and diagnostics.get("continuous_initially_pending")
            ):
                confident_nuisance = False
        suppression_verification_candidate = bool(
            mode in ENFORCING_MODES
            and not result.accepted
            and not borderline_candidate
            and (
                (
                    not batch.adaptive_only
                    and not confident_nuisance
                )
                or should_verify_suppression(decision_id, verification_rate)
            )
        )
        camera_uncertainty_verification = bool(
            suppression_verification_candidate
            and not batch.adaptive_only
            and not confident_nuisance
        )
        qualification = self._qualification_payload(
            batch=batch,
            triggers=triggers,
            event_at=event_at,
            result=result,
            diagnostics=diagnostics,
            mode=mode,
            sensitivity=sensitivity,
            frame_width=frame_width,
            rescue_enabled=rescue_enabled,
            rescue_margin=rescue_margin,
            borderline_candidate=borderline_candidate,
            verification_rate=verification_rate,
            suppression_verification_candidate=suppression_verification_candidate,
            camera_uncertainty_verification=camera_uncertainty_verification,
            confident_nuisance=confident_nuisance,
        )
        effective_accepted = bool(
            result.accepted
            or borderline_candidate
            or suppression_verification_candidate
        )
        qualification["effective_accepted"] = effective_accepted
        retry_attempt = qualification["retry_count"] > 0
        for item in triggers:
            item.retry_qualification_result = result
            item.retry_diagnostics = dict(diagnostics)
        self._state.record_decision(
            result=result,
            qualification=qualification,
            retry_attempt=retry_attempt,
            priority=batch.priority,
            mode=mode,
            borderline_candidate=borderline_candidate,
            suppression_verification_candidate=suppression_verification_candidate,
        )

        if not retry_attempt:
            self._state.publish_event(
                "motion_qualification",
                {
                    "camera_id": self._camera_id,
                    "timestamp": event_at.isoformat(),
                    **qualification,
                },
            )
        if not effective_accepted:
            self._record_rejected_audit(
                triggers,
                decision_id=decision_id,
                event_at=event_at,
                mode=mode,
                sensitivity=sensitivity,
                result=result,
            )
            self._complete_adaptive_trigger(triggers)
            self._events.set_active(None)
            return

        self._process_accepted(
            triggers=triggers,
            representative=representative,
            event_at=event_at,
            decision_id=decision_id,
            mode=mode,
            sensitivity=sensitivity,
            result=result,
            qualification=qualification,
            visual_backup=batch.visual_backup,
            active_followup=batch.active_followup,
            borderline_candidate=borderline_candidate,
            suppression_verification_candidate=suppression_verification_candidate,
        )

    def _classify_batch(self, triggers: MotionTriggerBatch) -> "_BatchShape":
        """Derive what raised a coalesced batch and how it must be handled."""
        authoritative_sources: set[str] = set()
        retained_notices: list[CameraNotice] = []
        ema = None
        for item in triggers:
            if not item.detection_intent_id:
                continue
            intent = self._events.episode_controller.intent(item.detection_intent_id)
            if intent is not None:
                authoritative_sources.update(source.value for source in intent.sources)
                # A trigger may have been claimed before the last merge.
                # Retain the frozen observations for retries as well.
                if intent.observation_count > 1:
                    item.peer_notices = intent.camera_notices
                    item.peer_ema = intent.ema
                retained_notices.extend(intent.camera_notices)
                ema = ema or intent.ema
            elif item.peer_notices:
                retained_notices.extend(item.peer_notices)
                authoritative_sources.update(
                    "manual" if n.manual else "camera" for n in item.peer_notices
                )
                ema = ema or item.peer_ema
        priority_triggers = [
            item for item in triggers if priority_motion_topic(item.topic, item.message)
        ]
        # A press represents the batch: its topic names the incident's trigger.
        doorbell_triggers = [item for item in triggers if is_doorbell_topic(item.topic)]
        representative = min(
            doorbell_triggers or priority_triggers or triggers,
            key=lambda item: item.event_at,
        )
        route_trigger = next(
            (
                item
                for item in triggers
                if item.prequalified is not None
                and isinstance(
                    item.prequalified.features.get("route_detection_watch"), dict
                )
            ),
            None,
        )
        semantic_reports: list[dict[str, object]] = []
        report_keys: set[tuple[str, str, str, str, tuple[str, ...]]] = set()
        sources = [
            (trigger.topic, trigger.message, trigger.camera_semantics)
            for trigger in triggers
        ] + [
            (notice.topic, notice.message, None)
            for notice in retained_notices
        ]
        labels = self._model_labels()
        for topic, message, stored in sources:
            reports = (
                stored.get("reports", [])
                if isinstance(stored, dict)
                else camera_semantic_reports(topic, message, labels)
            )
            for report in reports:
                if not isinstance(report, dict):
                    continue
                key = (
                    str(report.get("topic") or ""),
                    str(report.get("category") or ""),
                    str(report.get("reported_class") or ""),
                    str(report.get("basis") or ""),
                    tuple(str(value) for value in report.get("candidate_model_classes", [])),
                )
                if key not in report_keys:
                    report_keys.add(key)
                    semantic_reports.append(dict(report))
        notice_sources = [
            (trigger.topic, trigger.message) for trigger in triggers
        ] + [(notice.topic, notice.message) for notice in retained_notices]
        notice_classes = [
            classify_motion_trigger(topic, message)
            for topic, message in notice_sources
        ]
        # Stored reports remain provenance. Only an affirmative claim, judged
        # from the raw topic and payload, may bypass ordinary validation.
        priority = any(
            item in {TRIGGER_MANUAL, TRIGGER_SEMANTIC_CAMERA}
            for item in notice_classes
        )
        speech_trigger = bool(
            "speech" in authoritative_sources
            or any(is_speech_topic(item.topic) for item in triggers)
        )
        # Speech labels the decision only when no camera notice shares it.
        speech_only = speech_trigger and not authoritative_sources.intersection(
            {"camera", "manual"}
        )
        adaptive_only = bool(
            all(motion_trigger_kind(item.topic).is_ema for item in triggers)
            and not authoritative_sources.intersection({"camera", "manual"})
        )
        doorbell_trigger = any(is_doorbell_topic(item.topic) for item in triggers)
        trigger_class = (
            TRIGGER_ADAPTIVE
            if adaptive_only
            else TRIGGER_DOORBELL
            if doorbell_trigger
            else TRIGGER_SPEECH
            if speech_only
            else batch_trigger_class(notice_classes)
        )
        camera_notice_policy: dict[str, Any] = {
            "version": CAMERA_NOTICE_ADMISSION_VERSION,
            "trigger_class": trigger_class,
        }
        if trigger_class == TRIGGER_DOORBELL:
            # The camera topic each press came from, kept as provenance.
            camera_notice_policy["source_topics"] = list(dict.fromkeys(
                item.source_topic
                for item in triggers
                if is_doorbell_topic(item.topic) and item.source_topic
            ))
        if trigger_class == TRIGGER_SEMANTIC_CAMERA:
            categories: list[str] = []
            compatible: list[str] = []
            for topic, message in notice_sources:
                admission = camera_notice_admission(topic, message, labels)
                if admission["kind"] != "semantic":
                    continue
                for category in admission["categories"]:
                    if category not in categories:
                        categories.append(category)
                for label in admission["compatible_labels"]:
                    if label not in compatible:
                        compatible.append(label)
            camera_notice_policy.update(
                categories=categories, compatible_labels=compatible
            )
        visual_backup_queued = any(
            motion_trigger_kind(item.topic) is MotionTriggerKind.EMA_VISUAL_BACKUP
            for item in triggers
        )
        visual_backup = adaptive_only and visual_backup_queued
        active_followup_queued = any(
            motion_trigger_kind(item.topic) is MotionTriggerKind.EMA_ACTIVE_FOLLOWUP
            for item in triggers
        )
        active_followup = adaptive_only and active_followup_queued
        live_probe = bool(
            active_followup
            and all(
                item.prequalified is not None
                and item.prequalified.features.get("live_probe")
                for item in triggers
            )
        )
        return _BatchShape(
            representative=representative,
            route_trigger=route_trigger,
            received_at=min(item.received_at for item in triggers),
            semantic_reports=semantic_reports,
            priority=priority,
            speech_trigger=speech_trigger,
            speech_only=speech_only,
            doorbell_trigger=doorbell_trigger,
            adaptive_only=adaptive_only,
            visual_backup=visual_backup,
            active_followup=active_followup,
            live_probe=live_probe,
            trigger_class=trigger_class,
            camera_notice_policy=camera_notice_policy,
            retained_notices=retained_notices,
            ema=ema,
        )

    def _qualification_payload(
        self,
        *,
        batch: "_BatchShape",
        triggers: MotionTriggerBatch,
        event_at: datetime,
        result: MotionQualificationResult,
        diagnostics: dict[str, Any],
        mode: str,
        sensitivity: str,
        frame_width: int,
        rescue_enabled: bool,
        rescue_margin: float,
        borderline_candidate: bool,
        verification_rate: float,
        suppression_verification_candidate: bool,
        camera_uncertainty_verification: bool,
        confident_nuisance: bool,
    ) -> dict[str, Any]:
        """Build the durable qualification record for one decision batch."""
        representative = batch.representative
        received_at = batch.received_at
        qualification: dict[str, Any] = {
            **result.as_dict(),
            **diagnostics,
            "mode": mode,
            "sensitivity": sensitivity,
            "frame_width": frame_width,
            "borderline_rescue_enabled": rescue_enabled,
            "borderline_margin": rescue_margin,
            "borderline_candidate": borderline_candidate,
            "suppression_verification_rate": verification_rate,
            "suppression_verification_candidate": suppression_verification_candidate,
            "camera_uncertainty_verification": camera_uncertainty_verification,
            "confident_nuisance": confident_nuisance,
            "trigger_count": len(triggers),
            "trigger_source": batch.trigger_source,
            "live_probe": batch.live_probe,
            "retry_count": max((item.retry_count for item in triggers), default=0),
            "trigger_received_at_epoch": received_at,
            "event_timing": (
                representative.event_timing.to_payload()
                if representative.event_timing is not None
                else {
                    "sampling_at": event_at.isoformat(),
                    "received_at": datetime.fromtimestamp(
                        received_at, timezone.utc
                    ).isoformat(),
                    "camera_event_at": None,
                    "selection_reason": "legacy_trigger",
                }
            ),
            "would_suppress": bool(mode in AUDITED_MODES and not result.accepted),
            "motion_episode_sequence": self._events.current_episode_sequence(representative.detection_intent_id),
            "motion_episode_managed": bool(
                representative.detection_intent_id
                and self._events.episode_controller.intent(
                    representative.detection_intent_id
                )
                is not None
            ),
            "detection_intent_id": representative.delivery_job_id,
            "evidence_frame_at_epoch": representative.evidence_frame_at_epoch,
            "evidence_frame_sequence": representative.evidence_frame_sequence,
            "evidence_capture_generation": representative.evidence_capture_generation,
            "evidence_lifecycle_generation": representative.lifecycle_generation,
            "evidence_frame_required": bool(
                representative.prequalified is not None
                and representative.prequalified.features.get("ema_v2")
            ),
        }
        if batch.retained_notices or batch.ema:
            # Keep source clocks distinct even when a different trigger
            # represents this decision. Do not copy raw XML into the audit.
            evidence: dict[str, Any] = {}
            if batch.retained_notices:
                evidence["camera"] = [
                    {"topic": n.topic, "event_at": n.event_at, "classes": list(n.categories)}
                    for n in batch.retained_notices if not n.manual
                ]
            if batch.ema:
                ema = batch.ema
                if (
                    batch.trigger_class == TRIGGER_GENERIC_CAMERA
                    and ema.evidence_frame_at_epoch is not None
                    and ema.evidence_capture_generation and ema.evidence_frame_sequence
                ):
                    qualification.update(
                        evidence_frame_at_epoch=ema.evidence_frame_at_epoch,
                        evidence_frame_sequence=ema.evidence_frame_sequence,
                        evidence_capture_generation=ema.evidence_capture_generation,
                        evidence_frame_required=True,
                    )
                evidence["ema"] = {
                    "captured_at": ema.captured_at,
                    "started_at": ema.candidate_started_at,
                    "frame_at": ema.evidence_frame_at_epoch,
                    "frame_sequence": ema.evidence_frame_sequence,
                    "capture_generation": ema.evidence_capture_generation,
                    "track_id": ema.result.features.get("motion_region_track_id"),
                }
            qualification["motion_evidence"] = evidence
        if batch.semantic_reports:
            qualification["camera_semantics"] = {"reports": batch.semantic_reports}
        # Persisted so establishment and every later refinement or restart
        # replay the same notice policy instead of re-deriving it.
        qualification["camera_notice_admission"] = batch.camera_notice_policy
        if batch.route_trigger is not None and batch.route_trigger.prequalified is not None:
            # The representative controls the camera-primary presentation and
            # timing, but route provenance controls the durable occurrence
            # identity and target admission.  Do not lose it when sources
            # coalesce into the same decision batch.
            route_features = batch.route_trigger.prequalified.features
            qualification["features"] = {
                **qualification["features"],
                "route_detection_watch": dict(
                    route_features["route_detection_watch"]
                ),
                # Selects the route sampling plan for the recorded check.
                **(
                    {"security_verification_reason": route_features["security_verification_reason"]}
                    if route_features.get("security_verification_reason")
                    else {}
                ),
            }
            qualification["route_trigger_at_epoch"] = batch.route_trigger.event_at.timestamp()
            route_intent_id = (
                batch.route_trigger.detection_intent_id or batch.route_trigger.delivery_job_id
            )
            if route_intent_id:
                qualification["detection_intent_id"] = route_intent_id
                qualification["route_occurrence_id"] = batch.route_trigger.delivery_identity()
                if batch.route_trigger.route_backlog and len(triggers) == 1 and batch.visual_backup:
                    qualification["route_backlog"] = True
                times = [item.event_at.timestamp() for item in triggers]
                qualification["route_requested_window"] = [min(times), max(times)]
        return qualification

    def _qualification_result(
        self,
        *,
        triggers: MotionTriggerBatch,
        event_at: datetime,
        received_at: float,
        mode: str,
        sensitivity: str,
        priority: bool,
        adaptive_only: bool,
        speech: bool = False,
        camera_primary: bool = False,
        doorbell: bool = False,
        ema: EmaQualified | None = None,
    ) -> tuple[MotionQualificationResult, dict[str, Any]]:
        prequalified = [
            item.prequalified for item in triggers if item.prequalified is not None
        ]
        retry_results = [
            item.retry_qualification_result
            for item in triggers
            if item.retry_qualification_result is not None
        ]
        diagnostics: dict[str, Any] = {
            "windows_evaluated": 0,
            "event_receipt_delta_seconds": round(
                received_at - event_at.timestamp(), 3
            ),
        }
        retry_diagnostics = next(
            (
                dict(item.retry_diagnostics)
                for item in triggers
                if item.retry_diagnostics is not None
            ),
            None,
        )
        if doorbell:
            # A press is a person's deliberate act, not motion to qualify, in
            # every mode. The recorded object check still runs for labels.
            result = MotionQualificationResult(
                True,
                1.0,
                0.0,
                "doorbell_trigger",
                0,
                {"primary_motion_source": "doorbell"},
            )
        elif mode == "camera_rescue" and not adaptive_only and camera_primary:
            # Camera + EMA Backup makes a manual, speech or affirmative semantic
            # notice authoritative. EMA must never delay or suppress that
            # object check. Generic camera motion is qualified below.
            result = MotionQualificationResult(
                True,
                1.0,
                0.0,
                "camera_primary_fast_path",
                0,
                {"primary_motion_source": "camera"},
            )
        elif speech:
            # Speech has no visual motion to qualify: an unseen speaker is the
            # case it exists for. The recorded object check still runs.
            result = MotionQualificationResult(
                True,
                1.0,
                0.0,
                "speech_trigger",
                0,
                {"primary_motion_source": "speech"},
            )
        elif priority:
            result = MotionQualificationResult(
                True,
                1.0,
                0.0,
                "priority_topic",
                0,
                {"primary_motion_source": "onvif_priority"},
            )
        elif retry_results:
            result = max(retry_results, key=lambda item: item.score)
            if retry_diagnostics is not None:
                diagnostics = retry_diagnostics
        elif prequalified:
            result = self._qualification.with_pipeline_telemetry(
                max(prequalified, key=lambda item: item.score)
            )
        elif mode == "camera_rescue" and ema is not None:
            # The camera reserved first, but visual evidence also arrived
            # before classification. Use that same measured result.
            result = self._qualification.with_pipeline_telemetry(ema.result)
        else:
            result, diagnostics = self._qualification.qualify_burst(
                event_at, received_at, sensitivity, self._analysis,
            )
        return result, diagnostics

    def _record_rejected_audit(
        self,
        triggers: MotionTriggerBatch,
        *,
        decision_id: str,
        event_at: datetime,
        mode: str,
        sensitivity: str,
        result: MotionQualificationResult,
    ) -> None:
        snapshot_path = next(
            (
                item.audit_snapshot_path
                for item in triggers
                if item.audit_snapshot_path is not None
            ),
            None,
        )
        if snapshot_path is None:
            snapshot_path = self._media.sample_rejected_motion(event_at, result)
            for item in triggers:
                item.audit_snapshot_path = snapshot_path
        self._audit_recorder.record_audit(
            decision_id=decision_id,
            snapshot_path=snapshot_path,
            event_at=event_at,
            mode=mode,
            sensitivity=sensitivity,
            score=result.score,
            threshold=result.threshold,
            reason=result.reason,
            object_detected=None,
            trigger_count=len(triggers),
            features=audit_features(result),
        )

    def _process_accepted(
        self,
        *,
        triggers: MotionTriggerBatch,
        representative: MotionTrigger,
        event_at: datetime,
        decision_id: str,
        mode: str,
        sensitivity: str,
        result: MotionQualificationResult,
        qualification: dict[str, Any],
        visual_backup: bool,
        active_followup: bool,
        borderline_candidate: bool,
        suppression_verification_candidate: bool,
    ) -> None:
        durable_incident = False
        episode_sequence = int(qualification["motion_episode_sequence"])
        try:
            decision = self._incidents.process(
                representative.topic,
                representative.message,
                event_at,
                qualification,
                require_eligible_object=bool(
                    visual_backup
                    or active_followup
                    or borderline_candidate
                    or suppression_verification_candidate
                ),
                require_motion_correlation=visual_backup or active_followup,
                refinement_callback=lambda refined: self._record_refined_outcome(
                    refined,
                    decision_id=decision_id,
                    event_at=event_at,
                    mode=mode,
                    sensitivity=sensitivity,
                    result=result,
                    trigger_count=len(triggers),
                    visual_backup=visual_backup,
                    active_followup=active_followup,
                    borderline_candidate=borderline_candidate,
                    suppression_verification_candidate=suppression_verification_candidate,
                    episode_sequence=episode_sequence,
                    episode_managed=bool(
                        qualification.get("motion_episode_managed")
                    ),
                ),
                refinement_completion_context={
                    "completion_id": f"{decision_id}:refinement",
                    "decision_id": decision_id,
                    "event_at": event_at.isoformat(),
                    "mode": mode,
                    "sensitivity": sensitivity,
                    "result": result.as_dict(),
                    "trigger_count": len(triggers),
                    "visual_backup": visual_backup,
                    "active_followup": active_followup,
                    "borderline_candidate": borderline_candidate,
                    "suppression_verification_candidate": (
                        suppression_verification_candidate
                    ),
                    "episode_sequence": episode_sequence,
                    "episode_managed": bool(
                        qualification.get("motion_episode_managed")
                    ),
                },
            )
            outcome = decision.as_dict()
            event_id = outcome.get("event_id")
            if event_id is not None:
                durable_incident = True
                # A persisted incident is the idempotency boundary. Failures in
                # later audits or notifications must never replay detection.
                self._events.set_active(None)
                if qualification.get("motion_episode_managed"):
                    self._events.link_incident(
                        int(event_id),
                        expected_sequence=episode_sequence,
                    )
                    # Persisted activities include unconfirmed observations.
                    # Only an eligible match covers this semantic claim.
                    labels = qualification["camera_notice_admission"].get("compatible_labels")
                    if labels and qualification.get("alert_eligible"):
                        boxes = [
                            temporal_object_motion_evidence(item).normalized_box
                            for item in decision.detected_objects
                            if item.get("alert_eligible") and item.get("frame_geometry_trusted") is True
                            and item.get("frame_source") == "live_fast_path"
                            and semantic_label_compatible(item.get("label"), labels)
                        ]
                        self._events.episode_controller.mark_camera_covered(representative.detection_intent_id, boxes)
            object_outcome = outcome.get("object_detected")
            if object_outcome is False and (
                outcome.get("refinement_pending") or outcome.get("rejection_reason") == "route_target_already_admitted"
            ):
                object_outcome = None
            found_object = object_outcome is True
            if borderline_candidate and found_object:
                self._state.increment_stat("borderline_rescues", 1)
            elif mode in ENFORCING_MODES and borderline_candidate:
                self._state.increment_stat("suppressed", 1)
            if suppression_verification_candidate:
                self._state.increment_stat("suppression_verification_checks", 1)
                self._state.increment_stat(
                    "suppression_verification_rescues" if found_object else "suppressed",
                    1,
                )
                if qualification.get("camera_uncertainty_verification"):
                    self._state.increment_stat("camera_uncertainty_checks", 1)
                    if found_object:
                        self._state.increment_stat("camera_uncertainty_rescues", 1)
            if visual_backup:
                self._record_visual_backup_audit(
                    triggers=triggers,
                    decision_id=decision_id,
                    event_at=event_at,
                    mode=mode,
                    sensitivity=sensitivity,
                    result=result,
                    outcome=outcome,
                    event_id=event_id,
                    object_outcome=object_outcome,
                    found_object=found_object,
                )
            elif active_followup:
                self._record_active_followup_audit(
                    triggers=triggers,
                    decision_id=decision_id,
                    event_at=event_at,
                    mode=mode,
                    sensitivity=sensitivity,
                    result=result,
                    outcome=outcome,
                    event_id=event_id,
                    object_outcome=object_outcome,
                )
            elif mode in AUDITED_MODES and not result.accepted:
                audit_snapshot_path = str(outcome.get("snapshot_path") or "")
                if not audit_snapshot_path and event_id is None:
                    audit_snapshot_path = self._media.sample_rejected_motion(
                        event_at, result
                    )
                self._audit_recorder.record_audit(
                    event_id=int(event_id) if event_id is not None else None,
                    decision_id=decision_id,
                    snapshot_path=audit_snapshot_path,
                    event_at=event_at,
                    mode=mode,
                    sensitivity=sensitivity,
                    score=result.score,
                    threshold=result.threshold,
                    reason=result.reason,
                    object_detected=object_outcome,
                    trigger_count=len(triggers),
                    features={
                        **_live_audit_features(result, outcome),
                        "suppression_verification": suppression_verification_candidate,
                        "object_detection_timing": outcome.get("processing_timing"),
                        "object_activity_attribution": outcome.get("object_activity"),
                    },
                )
        except Exception:
            if durable_incident:
                self._complete_adaptive_trigger(triggers)
            raise
        else:
            self._complete_adaptive_trigger(triggers)
            self._events.set_active(None)

    def _record_refined_outcome(
        self, refined: Any, *, event_at: datetime, result: MotionQualificationResult, **context: Any,
    ) -> None:
        """Compatibility callback for callers without durable job completion."""
        self._record_refined_outcome_from_context_once(
            refined, {**context, "event_at": event_at.isoformat(), "result": result.as_dict()},
        )

    def _record_refined_outcome_from_context(
        self,
        refined: Any,
        context: dict[str, Any],
    ) -> None:
        """Rebuild refinement finalization after a durable-job restart."""
        completion_id = str(
            context.get("completion_id") or context.get("decision_id") or ""
        )
        if not completion_id:
            raise ValueError("durable refinement completion is missing an id")
        if context.get("refinement_attempt"):
            completion_id = f"{completion_id}:{context['refinement_attempt']}"
        with self._refinement_completion_lock:
            if completion_id in self._completed_refinement_contexts:
                return
            self._record_refined_outcome_from_context_once(refined, context)
            self._completed_refinement_contexts.add(completion_id)
            self._completed_refinement_order.append(completion_id)
            while len(self._completed_refinement_order) > COMPLETED_REFINEMENT_MEMORY:
                expired = self._completed_refinement_order.popleft()
                self._completed_refinement_contexts.discard(expired)

    def _record_refined_outcome_from_context_once(
        self,
        refined: Any,
        context: dict[str, Any],
    ) -> None:
        outcome = refined.as_dict()
        audit = refinement_audit(context, outcome)
        if audit is not None:
            event_at = datetime.fromisoformat(audit.pop("created_at"))
            self._audit_recorder.record_audit(event_at=event_at, **audit)
        # Complete all fallible durable writes before mutating process-local
        # counters. A replay of this attempt can safely repeat the audit.
        event_id = outcome.get("event_id")
        if event_id is not None and context.get("episode_managed"):
            self._events.link_incident(
                int(event_id), expected_sequence=int(context.get("episode_sequence") or 0),
            )
        if outcome.get("object_detected") is True:
            self._state.increment_stat("late_object_rescues", 1)
            if context.get("borderline_candidate"):
                self._state.increment_stat("borderline_rescues", 1)
            if context.get("suppression_verification_candidate"):
                self._state.increment_stat("suppression_verification_rescues", 1)
        if context.get("active_followup") and audit:
            recorded = audit["features"]["recorded_object_detected"]
            if recorded is True:
                self._state.increment_stat("active_followup_objects", 1)
            elif recorded is False:
                self._state.increment_stat("active_followup_no_object", 1)

    def _record_active_followup_audit(
        self,
        *,
        triggers: MotionTriggerBatch,
        decision_id: str,
        event_at: datetime,
        mode: str,
        sensitivity: str,
        result: MotionQualificationResult,
        outcome: dict[str, Any],
        event_id: Any,
        object_outcome: Any,
    ) -> None:
        correlation = outcome.get("motion_correlation")
        if not bool(outcome.get("refinement_pending")):
            if object_outcome is True:
                self._state.increment_stat("active_followup_objects", 1)
            elif object_outcome is False:
                self._state.increment_stat("active_followup_no_object", 1)
        self._audit_recorder.record_audit(
            event_id=int(event_id) if event_id is not None else None,
            related_event_id=(
                None if event_id is not None else self._events.active_incident_event_id()
            ),
            decision_id=decision_id,
            snapshot_path=str(outcome.get("snapshot_path") or ""),
            event_at=event_at,
            mode=mode,
            sensitivity=sensitivity,
            score=result.score,
            threshold=result.threshold,
            reason=str(outcome.get("rejection_reason") or "active_event_followup"),
            object_detected=object_outcome,
            trigger_count=len(triggers),
            features={
                **_live_audit_features(result, outcome),
                "motion_correlation": correlation,
                "object_detection_timing": outcome.get("processing_timing"),
                "object_activity_attribution": outcome.get("object_activity"),
            },
            category="active_followup",
        )

    def _record_visual_backup_audit(
        self,
        *,
        triggers: MotionTriggerBatch,
        decision_id: str,
        event_at: datetime,
        mode: str,
        sensitivity: str,
        result: MotionQualificationResult,
        outcome: dict[str, Any],
        event_id: Any,
        object_outcome: Any,
        found_object: bool,
    ) -> None:
        if result.features.get("illumination_verification_probe") and found_object:
            self._state.increment_stat("illumination_verification_rescues", 1)
        correlation = outcome.get("motion_correlation")
        if (
            outcome.get("rejection_reason") == "object_not_motion_correlated"
            and isinstance(correlation, dict)
        ):
            self._state.increment_stat(
                "visual_backup_uncorrelated_objects",
                int(correlation.get("eligible_object_count") or 0),
            )
        self._audit_recorder.record_audit(
            event_id=int(event_id) if event_id is not None else None,
            decision_id=decision_id,
            snapshot_path=str(outcome.get("snapshot_path") or ""),
            event_at=event_at,
            mode=mode,
            sensitivity=sensitivity,
            score=result.score,
            threshold=result.threshold,
            reason=str(outcome.get("rejection_reason") or "visual_backup_trigger"),
            object_detected=object_outcome,
            trigger_count=len(triggers),
            features={
                **_live_audit_features(result, outcome),
                "visual_backup_original_reason": result.reason,
                "motion_correlation": correlation,
                "object_detection_timing": outcome.get("processing_timing"),
                "object_activity_attribution": outcome.get("object_activity"),
                "cover_promotion": {
                    "promoted": bool(outcome.get("cover_promoted")),
                    "reason": str(outcome.get("cover_promotion_reason") or ""),
                },
            },
            category="visual_backup",
        )

    def _complete_adaptive_trigger(
        self,
        triggers: MotionTriggerBatch,
        *,
        complete_delivery: bool = True,
    ) -> None:
        completed_monotonic = time.monotonic()
        for intent_id in {
            item.detection_intent_id for item in triggers if item.detection_intent_id
        }:
            try:
                self._events.episode_controller.complete(
                    intent_id,
                    occurred_monotonic=completed_monotonic,
                )
            except ValueError:
                # A stopped generation may already have aborted the reservation.
                pass
        if complete_delivery:
            self._events.complete_deliveries(triggers)

    def _mark_episode_intents_running(self, triggers: MotionTriggerBatch) -> None:
        started_monotonic = time.monotonic()
        for intent_id in {
            item.detection_intent_id for item in triggers if item.detection_intent_id
        }:
            try:
                self._events.episode_controller.mark_running(
                    intent_id,
                    occurred_monotonic=started_monotonic,
                )
            except ValueError:
                pass

    def _fail_episode_intents(self, triggers: MotionTriggerBatch) -> None:
        failed_monotonic = time.monotonic()
        for intent_id in {
            item.detection_intent_id for item in triggers if item.detection_intent_id
        }:
            try:
                self._events.episode_controller.fail(
                    intent_id,
                    occurred_monotonic=failed_monotonic,
                )
            except ValueError:
                pass

    def _abort_episode_intents(self, triggers: MotionTriggerBatch) -> None:
        aborted_monotonic = time.monotonic()
        for intent_id in {
            item.detection_intent_id for item in triggers if item.detection_intent_id
        }:
            try:
                self._events.episode_controller.abort(
                    intent_id,
                    occurred_monotonic=aborted_monotonic,
                )
            except ValueError:
                pass
