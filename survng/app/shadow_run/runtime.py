"""The thin adapter between SurvNG's upstream and the shadow rules.

Upstream is read and called, never changed in behaviour:

- triggers: ONVIF notices from the inspector buffer (polled) and local or
  manual motion from the state event broker (subscribed);
- frames: the camera's latest live frame (with its capture sequence) and the
  2 fps / 640 px live ring for frames before a trigger;
- detector: the lowest online workload (ENRICHMENT, never worker 0), retried
  while shed until a 3 s admission budget runs out;
- zones: the zone rule table, applied once per look at each foot point;
- camera health: live frame age, capture running, camera enabled.

One shadow thread owns the engine and every store write. Detector passes run
on a small pool so a slow admission never blocks the other cameras.
"""

from __future__ import annotations

from dataclasses import replace
import collections
import logging
import queue
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from ..detector import detection_failure
from ..evidence_work import attributed_inference
from ..onvif_inspector import ONVIF_INSPECTOR
from ..scene_zone_admission import (
    establishment_zone_policy,
    interpret_establishment_observation,
    interpret_motion_region,
)
from .engine import ShadowEngine
from .geometry import clamp_box
from .model import LIGHT_COLOUR, LIGHT_INFRARED, LOOK_FAILED, LOOK_OK, LOOK_SHED, Detection, Look
from .report import read_real_incidents, summary, write_report, build_report
from .schedule import LIVE, RING, LookPlanner, PlannedLook
from .settings import ShadowSettings
from .store import Ledger, ShadowStore, write_picture_files

LOGGER = logging.getLogger(__name__)

LOOP_SECONDS = 0.1
FLUSH_SECONDS = 1.0
HEALTH_SECONDS = 1.0
STATE_SECONDS = 60.0
TODAY_SUMMARY_SECONDS = 600.0
# After something the digest counts has changed (a trigger, a stretch opened
# or closed, a would-be sound), rebuild it this soon, but never more often.
TODAY_CHANGED_SECONDS = 30.0
DEVICE_SECONDS = 10.0
LOG_EVERY_SECONDS = 300.0
# The supervisor's optional-work admission wait; a try is only made when it
# still fits inside the look's admission budget.
OPTIONAL_WAIT_S = 0.65
# Records kept for a retry when the shadow store cannot be written.
MAX_UNWRITTEN_RECORDS = 50_000
# Pictures are pruned on this timer, and also once new picture bytes since
# the last prune exceed this share of the byte cap.
PICTURE_PRUNE_SECONDS = 600.0
PRUNE_AFTER_SHARE = 0.01
REPORT_AFTER_MIDNIGHT_S = 300.0

STAGES = (
    "trigger", "doorbell", "look", "crop_pass", "ring_missing", "frame_missing",
    "engine", "health", "gap", "report", "store_lock_wait", "store_write", "loop_error",
    "picture", "picture_bytes", "picture_prune",
    "trigger_lost", "trigger_queue_full", "weak_ignored", "weak_open_refused",
    "sweep", "sweep_window", "still_ignored", "clear_person", "records", "same_camera_rejoin", "crop_unbacked",
)


def frame_light(image: np.ndarray) -> str:
    """Colour or infrared, from the pixels alone (no upstream flag exists)."""
    if image is None or image.ndim != 3 or image.shape[2] < 3:
        return LIGHT_INFRARED
    step = max(1, image.shape[1] // 64)
    sample = image[::step, ::step, :3].astype(np.int16)
    spread = sample.max(axis=2) - sample.min(axis=2)
    return LIGHT_COLOUR if float((spread > 6).mean()) >= 0.02 else LIGHT_INFRARED


class _RateLimitedLog:
    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def __call__(self, key: str, message: str, *args: Any) -> None:
        now = time.monotonic()
        if now - self._last.get(key, -LOG_EVERY_SECONDS) >= LOG_EVERY_SECONDS:
            self._last[key] = now
            LOGGER.warning(message, *args)


class _Job:
    __slots__ = ("plan", "camera", "image", "t", "seq", "stream", "source", "deadline", "force_crop", "started")

    def __init__(self, plan: PlannedLook, image, t, seq, stream, source, deadline, force_crop) -> None:
        self.plan = plan
        self.camera = plan.camera
        self.image = image
        self.t = t
        self.seq = seq
        self.stream = stream
        self.source = source
        self.deadline = deadline
        self.force_crop = force_crop
        self.started = time.monotonic()


def zoned_detections(objects, settings, width, height, policy, trusted, ox, oy, full_w, full_h,
                     found_by: str = "full") -> list[Detection]:
    """Detector boxes as shadow detections: kinds only, normalised, with the zone rule table's outcome.

    Shared by the live runtime and the recording replay, so both apply the same zones.
    """
    result: list[Detection] = []
    for item in objects:
        label = str(item.get("label") or "")
        if settings.kind_of(label) is None:
            continue
        box = item.get("box") or {}
        try:
            x1, y1, x2, y2 = (float(box[k]) for k in ("x1", "y1", "x2", "y2"))
        except (KeyError, TypeError, ValueError):
            continue
        full = {"x1": x1 + ox, "y1": y1 + oy, "x2": x2 + ox, "y2": y2 + oy}
        normal = clamp_box((full["x1"] / full_w, full["y1"] / full_h, full["x2"] / full_w, full["y2"] / full_h))
        if normal is None:
            continue
        zone, reporting, checked = None, True, True
        if policy is not None:
            outcome = interpret_establishment_observation(
                {"label": label, "box": full, "confidence": float(item.get("confidence") or 0.0),
                 "frame_geometry_trusted": trusted},
                policy, frame_width=full_w, frame_height=full_h,
            )
            if not trusted and outcome.get("reason") == "insufficient_spatial_evidence":
                # Untrusted geometry on a zoned camera: never zoned silently.
                checked = False
            else:
                reporting = bool(outcome.get("establishment_eligible"))
                names = outcome.get("zones") or []
                zone = str(names[0])[:64] if names else None
        result.append(Detection(label=label, confidence=float(item.get("confidence") or 0.0), box=normal,
                                zone=zone, reporting=reporting, zone_checked=checked, found_by=found_by))
    return result


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def recording_mode(camera_config: Any) -> dict[str, bool | None]:
    """How a camera records, from its configuration: main stream recorded and fragmented
    (readable while open, for the fast main-stream steps), sub-stream recorded."""
    return {
        "main_recorded": _flag(getattr(camera_config, "record", None)),
        "main_fragmented": _flag(getattr(camera_config, "recording_fragmented", None)),
        "sub_recorded": _flag(getattr(camera_config, "record_sub", None)),
    }


class ShadowRuntime:
    """Started by the manager only when ``shadow_run.enabled`` is on."""

    def __init__(self, manager: Any, settings: ShadowSettings | None = None, *, config_getter: Callable[[], Any] | None = None,
                 records: Any = None) -> None:
        self.manager = manager
        # Incident records (incident_records.enabled): kept in step after each
        # write of this store; rebuilt from it once at start. Never blocks it.
        self.records = records
        self._records_rebuilt = False
        self.settings = settings or ShadowSettings()
        self.config_getter = config_getter
        self.ledger = Ledger()
        self.store = ShadowStore(manager.database_dir, self.ledger)
        self.report_dir = manager.database_dir / "shadow-run-reports"
        self.picture_dir = manager.database_dir / "shadow-run-pictures"
        self.engine = ShadowEngine(self.settings)
        self.planner = LookPlanner(self.settings)
        self._log = _RateLimitedLog()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._inflight: dict[str, tuple[_Job, Future]] = {}
        self._queued: dict[str, list[PlannedLook]] = {}
        self._crop_left: dict[str, int] = {}
        self._state_queue: queue.Queue | None = None
        # Motion events are moved off the broker's bounded subscriber queue
        # by a thread that does nothing else, into this local queue.
        self._state_events: collections.deque = collections.deque()
        self._state_events_lock = threading.Lock()
        self._state_thread: threading.Thread | None = None
        self._last_state_seq: int | None = None
        self._streams: dict[str, tuple[Any, str]] = {}
        self._rings: dict[str, collections.deque] = {}
        # Background sweep: per camera, the epoch and monotonic time of the last sweep look.
        self._last_sweep: dict[str, tuple[float, float]] = {}
        self._ring_sampled = 0.0
        self._gap_retries: list[tuple[str, str, Any, str, float]] = []
        self._inspector_cursor = 0
        self._gaps: dict[str, tuple[int | None, str]] = {}
        self._shed_since: dict[str, float] = {}
        self._policies: dict[str, tuple[int, dict[str, Any]]] = {}
        self._cpu = True
        self._status_lock = threading.Lock()
        self._today: dict[str, Any] = {}
        self._today_built_marker: tuple[int, ...] = ()
        self._last_report: dict[str, Any] = {}
        self._last_report_day: str | None = None
        self._last_error = ""
        self._running = False
        self._unwritten: list[dict[str, Any]] = []
        self._picture_bytes_since_prune = 0
        self._live: dict[str, Any] = {"stretches": [], "incidents": [], "at": 0.0}
        self._weak_ignored_counted = 0
        self._still_ignored_counted = 0
        self._clear_person_counted = 0
        self._rejoin_counted = 0
        self._crop_unbacked_counted = 0
        self._weak_refused_counted = 0
        self._counts = {"open_stretches": 0, "open_incidents": 0, "open_gaps": 0, "cameras": 0}

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread is not None:
            return
        now = time.time()
        self.engine.import_state(self.store.load_state("engine"))
        self._last_report_day = self.store.load_state("last_report_day")
        last = self.store.load_state("last_ledger_t")
        interrupted = self.store.interrupt_open(now)
        if interrupted:
            LOGGER.info("shadow run closed %d stretch(es) left open as interrupted", interrupted)
        for camera in self._workers():
            if isinstance(last, (int, float)) and last < now:
                self.store.open_gap(camera, float(last), "SurvNG restarting", end_t=now)
                self.engine.gap(camera, float(last), now, "SurvNG restarting")
            self.planner.startup_look(camera, now)
        self._update_device()
        try:
            self._inspector_cursor = int(ONVIF_INSPECTOR.events_after(0, limit=1)["next"])
        except Exception:  # pragma: no cover - defensive
            self._inspector_cursor = 0
        broker = getattr(self.manager, "state_events", None)
        if broker is not None:
            if callable(getattr(broker, "subscribe_with_cursor", None)):
                # The cursor is the last event before this subscription, so a
                # drop before the first delivered event is counted too.
                self._state_queue, cursor = broker.subscribe_with_cursor()
                self._last_state_seq = broker.sequence(cursor) if callable(getattr(broker, "sequence", None)) else None
            else:
                self._state_queue = broker.subscribe()
            self._state_thread = threading.Thread(
                target=self._drain_state_events, args=(broker, self._state_queue),
                name="survng-shadow-triggers", daemon=True,
            )
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="survng-shadow-look")
        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(target=self._run, name="survng-shadow-run", daemon=True)
        self._thread.start()
        if self._state_thread is not None:
            self._state_thread.start()

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._stop.set()
        thread.join(timeout=10)
        if thread.is_alive():
            # Never touch the engine while its thread may still run.
            LOGGER.warning("shadow run thread did not stop within 10 s")
            self._running = False
            return
        self._thread = None
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None
        broker = getattr(self.manager, "state_events", None)
        if broker is not None and self._state_queue is not None:
            broker.unsubscribe(self._state_queue)
            self._state_queue = None
        if self._state_thread is not None:
            self._state_thread.join(timeout=2)
            self._state_thread = None
        now = time.time()
        try:
            self.engine.interrupt_all(now)
            self._flush()
            self.store.save_state("engine", self.engine.export_state())
        except Exception as error:
            LOGGER.warning("shadow run could not save on stop: %s", type(error).__name__)
        self._running = False

    # ---------------------------------------------------------------- loop
    def _run(self) -> None:
        last = {"pictures": 0.0, "flush": 0.0, "health": 0.0, "state": time.monotonic(), "today": 0.0, "device": time.monotonic(), "report": 0.0}
        while not self._stop.wait(LOOP_SECONDS):
            mono = time.monotonic()
            now = time.time()
            for name, step in (
                ("ring", lambda: self._sample_ring(mono)),
                ("sweep", lambda: self._plan_sweeps(now, mono)),
                ("triggers", lambda: self._poll_triggers()),
                ("collect", self._collect),
                ("submit", lambda: self._submit(now)),
                ("tick", lambda: self.engine.tick(now)),
            ):
                self._guard(name, step)
            if mono - last["health"] >= HEALTH_SECONDS:
                last["health"] = mono
                self._guard("health", lambda: self._health(now))
                if self._gap_retries:
                    self._guard("gap_retry", self._retry_gap_writes)
                self._guard("counts", self._update_counts)
            if mono - last["flush"] >= FLUSH_SECONDS:
                last["flush"] = mono
                self._guard("flush", self._flush)
            if mono - last["device"] >= DEVICE_SECONDS:
                last["device"] = mono
                self._guard("device", self._update_device)
            if mono - last["state"] >= STATE_SECONDS:
                last["state"] = mono
                self._guard("state", lambda: self.store.save_state("engine", self.engine.export_state()))
            if mono - last["pictures"] >= PICTURE_PRUNE_SECONDS:
                last["pictures"] = mono
                self._guard("pictures", lambda: self._prune_pictures(now))
            if mono - last["report"] >= 60.0:
                last["report"] = mono
                self._guard("report", lambda: self._daily(now))
            if self._today_due(mono - last["today"]):
                last["today"] = mono
                self._guard("today", self._refresh_today)

    def _guard(self, name: str, step: Callable[[], Any]) -> None:
        try:
            step()
        except Exception as error:
            self.ledger.add("loop_error", failed=1)
            with self._status_lock:
                self._last_error = type(error).__name__
            self._log(name, "shadow run step %s failed: %s", name, type(error).__name__)

    # ------------------------------------------------------------ upstream
    def _workers(self) -> dict[str, Any]:
        workers = getattr(self.manager, "workers", None) or {}
        return dict(workers)

    def _update_device(self) -> None:
        detector = getattr(self.manager, "detector", None)
        cpu = True
        try:
            status = detector.cached_object_status() if detector is not None else {}
            device = str(status.get("loaded_device") or status.get("device") or "").upper()
            fallback = bool(detector.isolation_status().get("fallback_active")) if detector is not None else False
            cpu = (not device) or device.startswith("CPU") or fallback
        except Exception:
            cpu = True
        self._cpu = cpu

    def _poll_triggers(self) -> None:
        started = time.monotonic()
        workers = self._workers()
        previous_cursor = self._inspector_cursor
        result = ONVIF_INSPECTOR.events_after(self._inspector_cursor, limit=1000)
        self._inspector_cursor = int(result.get("next") or self._inspector_cursor)
        for event in result.get("events") or ():
            camera = str(event.get("camera_id") or "")
            if camera not in workers:
                continue
            t = _epoch(event.get("received_at"))
            if event.get("doorbell_press") is True:
                self.engine.doorbell(camera, t)
                self.ledger.add("doorbell")
            elif event.get("active") is True and event.get("classification"):
                self._trigger(camera, t, f"onvif:{event.get('classification')}")
        events = result.get("events") or ()
        if events:
            # The inspector keeps the last 1000 notices; a jump in its sequence
            # means notices aged out before this poll saw them.
            first = int(events[0].get("seq") or 0)
            if first > previous_cursor + 1 and previous_cursor > 0:
                self.ledger.add("trigger_lost", count=first - previous_cursor - 1)
        with self._state_events_lock:
            pending = list(self._state_events)
            self._state_events.clear()
        if pending:
            for item in pending:
                if item.type != "motion" or not isinstance(item.data, dict):
                    continue
                source = str(item.data.get("source") or "")
                camera = str(item.data.get("camera_id") or "")
                if source == "onvif" or camera not in workers:
                    continue  # ONVIF notices come from the inspector, unfiltered
                self._trigger(camera, _epoch(item.data.get("timestamp")), f"motion:{source[:24]}")
        self.ledger.add("trigger", count=0, seconds=time.monotonic() - started)

    def _drain_state_events(self, broker: Any, subscriber: queue.Queue) -> None:
        """Move broker events into the local queue at once; count any the broker dropped."""
        while not self._stop.is_set():
            try:
                if subscriber.maxsize and subscriber.qsize() >= subscriber.maxsize:
                    self.ledger.add("trigger_queue_full")
                item = subscriber.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                return
            sequence = broker.sequence(item.id) if callable(getattr(broker, "sequence", None)) else None
            if sequence is not None:
                if self._last_state_seq is not None and sequence > self._last_state_seq + 1:
                    # The broker dropped events for this subscriber (any type;
                    # some may have been triggers). Counted, never silent.
                    self.ledger.add("trigger_lost", count=sequence - self._last_state_seq - 1)
                self._last_state_seq = sequence
            if item.type == "motion":
                with self._state_events_lock:
                    self._state_events.append(item)

    def _trigger(self, camera: str, t: float, source: str, *, ring: bool = True) -> None:
        stretch = self.engine.stretch_open(camera)
        self.planner.on_trigger(
            camera, t,
            window_active=self.engine.window_active(camera),
            stretch_open=stretch is not None,
            cpu=self._cpu,
            ring=ring,
        )
        self.engine.trigger(camera, t, source)
        self.ledger.add("trigger", t=t)

    # ------------------------------------------------------------- sweep
    def _sweep_due(self, camera: str, worker: Any, now_mono: float) -> bool:
        """One sweep look per camera: every sweep_interval_s while the scene
        changes, else every sweep_heartbeat_s (like today's scene discovery)."""
        s = self.settings
        last = self._last_sweep.get(camera)
        if last is None:
            return True
        last_epoch, last_mono = last
        since = now_mono - last_mono
        if since >= max(s.sweep_interval_s, s.sweep_heartbeat_s):
            return True
        if since < s.sweep_interval_s:
            return False
        runtime = getattr(worker, "motion_runtime", None)
        change = getattr(runtime, "scene_change_since", None)
        if not callable(change):
            return True  # like scene_change_since on a camera without continuous analysis
        try:
            return bool(change(last_epoch))
        except Exception:
            return False

    def _plan_sweeps(self, now: float, now_mono: float) -> None:
        if not self.settings.sweep_enabled:
            return
        fleet = getattr(self.manager, "camera_fleet", None)
        for camera, worker in self._workers().items():
            # Skipped while a stretch is open (its watch looks cover it), while a
            # trigger window or look is pending, in a gap, when the camera is
            # off, or when there is no fresh live frame.
            if self.engine.stretch_open(camera) is not None or self.engine.window_active(camera):
                continue
            if camera in self._gaps or camera in self._inflight or self._queued.get(camera) or self.planner.has_pending(camera):
                continue
            try:
                if fleet is not None and not fleet.camera_enabled(camera):
                    continue
            except Exception:
                continue
            capture = getattr(worker, "capture", None)
            ready = getattr(capture, "frame_ready", None)
            if capture is None or (callable(ready) and not ready("live")):
                continue
            if not self._sweep_due(camera, worker, now_mono):
                continue
            self._last_sweep[camera] = (now, now_mono)
            self._queued.setdefault(camera, []).append(PlannedLook(now, now, camera, LIVE, "sweep"))

    def _after_sweep(self, camera: str, look: Look) -> None:
        """A sweep never opens anything itself: a kind at or above the floor
        starts a look window exactly as a trigger would."""
        self.ledger.add("sweep", t=look.t)
        self.engine.record_sweep(camera, look.t)
        if look.status != LOOK_OK or self.engine.stretch_open(camera) is not None or self.engine.window_active(camera):
            return
        if any(self.settings.kind_of(d.label) and d.reporting and d.confidence >= self.settings.floor_confidence
               for d in look.detections):
            self._trigger(camera, look.t, "sweep", ring=False)
            self.ledger.add("sweep_window", t=look.t)

    # ------------------------------------------------------------- looks
    def _submit(self, now: float) -> None:
        workers = self._workers()
        for camera, worker in workers.items():
            stretch = self.engine.stretch_open(camera)
            due = self.planner.due(camera, now, stretch_opened_t=stretch.opened_t if stretch else None, cpu=self._cpu)
            if due:
                queued = self._queued.setdefault(camera, [])
                queued.extend(due)
                if stretch is not None and len(queued) > 2:
                    del queued[:-2]  # watching never builds a backlog
            pending = self._queued.get(camera)
            if not pending or camera in self._inflight or self._executor is None:
                continue
            plan = pending.pop(0)
            job = self._frame_job(worker, plan, now)
            if job is None:
                continue
            self._inflight[camera] = (job, self._executor.submit(self._run_look, worker, job))

    def _frame_job(self, worker: Any, plan: PlannedLook, now: float) -> _Job | None:
        capture = getattr(worker, "capture", None)
        stream = self._stream_token(plan.camera, capture)
        budget = max(0.0, self.settings.admission_budget_s - max(0.0, now - plan.due_t))
        force_crop = self._crop_left.get(plan.camera, 0) > 0 and self.engine.stretch_open(plan.camera) is None
        if plan.kind == RING:
            found = self._ring_frame_near(plan.camera, plan.target_t, stream)
            if found is None:
                self.ledger.add("ring_missing")
                return None
            t, image, seq = found
            return _Job(plan, image, t, int(seq), stream, RING, time.monotonic() + budget, force_crop)
        frame = capture.latest("live") if capture is not None else None
        if frame is None:
            self.ledger.add("frame_missing")
            self.engine.look(Look(camera=plan.camera, t=now, status=LOOK_FAILED, stream=stream))
            return None
        return _Job(plan, frame.image, float(frame.captured_at_epoch), int(frame.sequence), stream, LIVE,
                    time.monotonic() + budget, force_crop)

    def _sample_ring(self, now_mono: float) -> None:
        """Keep the last few seconds of live frames per camera (the shadow run's own ring)."""
        s = self.settings
        if now_mono - self._ring_sampled < 1.0 / max(0.1, s.ring_fps):
            return
        self._ring_sampled = now_mono
        depth = max(2, int(round(s.ring_fps * s.ring_seconds)) + 1)
        for camera, worker in self._workers().items():
            capture = getattr(worker, "capture", None)
            frame = capture.latest("live") if capture is not None else None
            if frame is None:
                continue
            ring = self._rings.setdefault(camera, collections.deque(maxlen=depth))
            if ring.maxlen != depth:
                ring = self._rings[camera] = collections.deque(ring, maxlen=depth)
            sequence = int(frame.sequence)
            if ring and ring[-1][2] == sequence:
                continue
            image = frame.image
            height, width = image.shape[:2]
            if width > s.ring_width:
                scale = s.ring_width / width
                image = cv2.resize(image, (s.ring_width, max(1, round(height * scale))), interpolation=cv2.INTER_AREA)
            ring.append((float(frame.captured_at_epoch), image, sequence, self._stream_token(camera, capture)))

    def _ring_frame_near(self, camera: str, target_t: float, stream: str) -> tuple[float, Any, int] | None:
        best = None
        for t, image, sequence, token in self._rings.get(camera, ()):
            if token != stream or abs(t - target_t) > self.settings.ring_max_delta_s:
                continue
            if best is None or abs(t - target_t) < abs(best[0] - target_t):
                best = (t, image, sequence)
        return best

    def _stream_token(self, camera: str, capture: Any) -> str:
        """A token per capture object that never repeats, even if an id() is reused.

        A replacement capture restarts its sequence at 1, so its looks need a
        new baseline. The current capture is held, so its identity is stable.
        """
        held = self._streams.get(camera)
        if held is None or held[0] is not capture:
            held = (capture, uuid.uuid4().hex[:12])
            self._streams[camera] = held
        return held[1]

    def _detect(self, image: np.ndarray, deadline: float) -> tuple[list[dict[str, Any]], str]:
        detector = getattr(self.manager, "detector", None)
        if detector is None:
            return [], LOOK_FAILED
        with attributed_inference("shadow_run"):
            while True:
                # Below every existing workload: never even join the optional
                # queue while incident work or other optional work is waiting.
                while self._device_busy(detector):
                    if time.monotonic() + OPTIONAL_WAIT_S >= deadline or self._stop.is_set():
                        return [], LOOK_SHED
                    time.sleep(0.1)
                if time.monotonic() + OPTIONAL_WAIT_S >= deadline:
                    return [], LOOK_SHED
                objects = detector.detect_enrichment(image, confidence_threshold=self.settings.floor_confidence)
                if detection_failure(objects):
                    return [], LOOK_FAILED
                deferred = any(isinstance(item, dict) and item.get("status") == "inference_deferred" for item in objects)
                if not deferred:
                    return [item for item in objects if isinstance(item, dict) and "box" in item], LOOK_OK
                if time.monotonic() + 0.2 >= deadline:
                    return [], LOOK_SHED
                time.sleep(0.2)

    @staticmethod
    def _device_busy(detector: Any) -> bool:
        status_source = getattr(detector, "workload_status", None)
        if not callable(status_source):
            return False
        try:
            status = status_source()
        except Exception:
            return False
        queue_state = status.get("optional_object_queue") or {}
        return bool(
            status.get("security_waiting") or status.get("security_active")
            or status.get("offline_active") or int(queue_state.get("waiting") or 0) > 0
        )

    def _run_look(self, worker: Any, job: _Job) -> tuple[Look, bool]:
        """Detector thread: one pass (plus an optional crop pass) on one frame."""
        image = job.image
        height, width = image.shape[:2]
        objects, status = self._detect(image, job.deadline)
        camera_config = getattr(worker, "camera", None)
        policy = self._policy(job.camera, camera_config)
        trusted = self._geometry_trusted(worker)
        motion, motion_box = self._motion(worker, job.t, policy)
        detections = self._zoned(objects, width, height, policy, trusted, 0, 0, width, height)
        crop_hit = False
        crop = False
        kinds_found = any(self.settings.kind_of(d.label) for d in detections)
        crop_allowed = job.plan.reason != "sweep" or self.settings.sweep_crop_pass
        if status == LOOK_OK and crop_allowed and motion_box is not None and (not kinds_found or job.force_crop):
            region = _crop_region(motion_box, width, height, self.settings.crop_margin)
            if region is not None:
                x1, y1, x2, y2 = region
                crop_objects, crop_status = self._detect(np.ascontiguousarray(image[y1:y2, x1:x2]), job.deadline)
                crop = True
                if crop_status == LOOK_OK:
                    extra = self._zoned(crop_objects, x2 - x1, y2 - y1, policy, trusted, x1, y1, width, height,
                                        found_by="crop")
                    extra = [d for d in extra if self.settings.kind_of(d.label)]
                    crop_hit = bool(extra)
                    detections.extend(extra)
        payload = None
        if status == LOOK_OK and self.settings.pictures_enabled:
            detections = [_with_sharpness(d, image, self.settings.sharpness_ref) for d in detections]
            long_edge = min(1280, max(64, int(self.settings.picture_long_edge)))
            payload = _encode_picture(image, long_edge, min(95, max(30, int(self.settings.picture_jpeg_quality))))
        look = Look(
            camera=job.camera, t=job.t, seq=job.seq, stream=job.stream, status=status, source=job.source,
            width=width, height=height, light=frame_light(image), detections=tuple(detections),
            motion=motion, late=(time.time() - job.t) > self.settings.late_after_s, crop=crop,
            payload=payload,
        )
        return look, crop_hit

    def _collect(self) -> None:
        for camera, (job, future) in list(self._inflight.items()):
            if not future.done():
                continue
            del self._inflight[camera]
            try:
                look, crop_hit = future.result()
            except Exception as error:
                self._log("look", "shadow look failed: %s", type(error).__name__)
                look, crop_hit = Look(camera=camera, t=job.t, seq=job.seq, stream=job.stream, status=LOOK_FAILED), False
            elapsed = time.monotonic() - job.started
            self.ledger.add(
                "look", t=look.t, seconds=elapsed,
                shed=int(look.status == LOOK_SHED), failed=int(look.status == LOOK_FAILED),
            )
            if look.crop:
                self.ledger.add("crop_pass", t=look.t)
            if crop_hit:
                self._crop_left[camera] = self.settings.crop_repeat_max
            elif job.force_crop:
                self._crop_left[camera] = max(0, self._crop_left.get(camera, 0) - 1)
            if self.engine.stretch_open(camera) is None and not self.engine.window_active(camera):
                self._crop_left.pop(camera, None)
            started = time.monotonic()
            self.engine.look(look)
            self.ledger.add("engine", t=look.t, count=1, seconds=time.monotonic() - started)
            self._detector_busy(camera, look)
            if job.plan.reason == "sweep":
                self._after_sweep(camera, look)

    def _detector_busy(self, camera: str, look: Look) -> None:
        if look.status == LOOK_SHED:
            since = self._shed_since.setdefault(camera, look.t)
            if look.t - since >= self.settings.detector_busy_after_s and camera not in self._gaps:
                self._open_gap(camera, since, "detector busy")
        else:
            self._shed_since.pop(camera, None)
            gap = self._gaps.get(camera)
            if gap is not None and gap[1] == "detector busy":
                self._close_gap(camera, look.t)

    # --------------------------------------------------------- zones etc.
    def _policy(self, camera: str, camera_config: Any) -> dict[str, Any] | None:
        if camera_config is None:
            return None
        cached = self._policies.get(camera)
        if cached is not None and cached[0] == id(camera_config):
            return cached[1]
        try:
            policy = establishment_zone_policy(camera_config)
        except Exception:
            return None
        self._policies[camera] = (id(camera_config), policy)
        return policy

    @staticmethod
    def _geometry_trusted(worker: Any) -> bool:
        alignment = getattr(worker, "_effective_spatial_alignment", None)
        return bool(alignment.get("reliable")) if isinstance(alignment, dict) else False

    def _zoned(self, objects, width, height, policy, trusted, ox, oy, full_w, full_h, found_by: str = "full") -> list[Detection]:
        return zoned_detections(objects, self.settings, width, height, policy, trusted, ox, oy, full_w, full_h,
                                found_by)

    def _motion(self, worker: Any, t: float, policy: dict[str, Any] | None) -> tuple[bool, tuple[float, float, float, float] | None]:
        analysis = getattr(worker, "motion_analysis", None)
        if analysis is None:
            return False, None
        try:
            results = analysis.qualification_results_since(t - self.settings.motion_max_age_s)
        except Exception:
            return False, None
        for captured_at, result in reversed(results):
            if captured_at > t + 0.5:
                continue
            regions = (getattr(result, "features", None) or {}).get("motion_regions")
            if not regions:
                continue
            box = clamp_box(regions[-1])
            if box is None:
                continue
            reportable = bool(interpret_motion_region(box, policy).get("establishment_eligible")) if policy else True
            return reportable, box
        return False, None

    # -------------------------------------------------------------- health
    def _health(self, now: float) -> None:
        started = time.monotonic()
        fleet = getattr(self.manager, "camera_fleet", None)
        for camera, worker in self._workers().items():
            try:
                enabled = bool(fleet.camera_enabled(camera)) if fleet is not None else True
            except Exception:
                enabled = True
            capture = getattr(worker, "capture", None)
            status = capture.status() if capture is not None else {}
            mono = status.get("live_frame_monotonic")
            age = time.monotonic() - float(mono) if isinstance(mono, (int, float)) and mono else float("inf")
            stale = enabled and age > self.settings.gap_stale_after_s
            gap = self._gaps.get(camera)
            if stale and gap is None:
                reason = "camera feed stalled" if status.get("live_running") else "camera waking"
                self._open_gap(camera, now, reason)
            elif not stale and gap is not None and gap[1] != "detector busy":
                self._close_gap(camera, now)
        self.ledger.add("health", count=0, seconds=time.monotonic() - started)

    def _open_gap(self, camera: str, start: float, reason: str) -> None:
        # The engine (in memory) and the runtime's gap table change together;
        # the store row follows, and is retried if its write fails.
        self.engine.gap(camera, start, None, reason)
        self.ledger.add("gap", t=start)
        try:
            gap_id: int | None = self.store.open_gap(camera, start, reason)
        except Exception:
            gap_id = None
            self._gap_retries.append(("open", camera, None, reason, start))
        self._gaps[camera] = (gap_id, reason)

    def _close_gap(self, camera: str, end: float) -> None:
        gap = self._gaps.pop(camera, None)
        if gap is None:
            return
        self.engine.gap_end(camera, end)
        gap_id, reason = gap
        if gap_id is None:
            # Its row was never written: record it complete, start and end.
            for index, retry in enumerate(self._gap_retries):
                if retry[0] == "open" and retry[1] == camera:
                    self._gap_retries[index] = ("whole", camera, end, reason, retry[4])
                    break
            return
        try:
            self.store.close_gap(gap_id, end)
        except Exception:
            self._gap_retries.append(("close", camera, gap_id, reason, end))

    def _retry_gap_writes(self) -> None:
        retries, self._gap_retries = self._gap_retries, []
        for index, (kind, camera, value, reason, t) in enumerate(retries):
            try:
                if kind == "close":
                    self.store.close_gap(int(value), t)
                elif kind == "whole":
                    self.store.open_gap(camera, t, reason, end_t=float(value))
                elif kind == "open":
                    gap_id = self.store.open_gap(camera, t, reason)
                    if camera in self._gaps and self._gaps[camera][0] is None:
                        self._gaps[camera] = (gap_id, reason)
            except Exception:
                self._gap_retries.extend(retries[index:])
                raise

    # --------------------------------------------------------- persistence
    def _write_pictures(self, records: list[dict[str, Any]]) -> None:
        failed = write_picture_files(records, self.picture_dir, self.ledger)
        if failed:
            self._log("picture", "shadow picture(s) not written: %d", failed)
        self._picture_bytes_since_prune += sum(
            int(record.get("bytes") or 0) for record in records if record.get("type") == "picture"
        )

    def _flush(self) -> None:
        # Looks where a weak-only kind was ignored inside an open stretch (the
        # accepted cost of "strong keeps it going"), counted per hour.
        ignored = self.engine.counters["looks_weak_ignored"]
        if ignored > self._weak_ignored_counted:
            self.ledger.add("weak_ignored", count=ignored - self._weak_ignored_counted)
            self._weak_ignored_counted = ignored
        # Looks where a present kind was ignored because it did not move (the
        # accepted cost of "activity, not presence").
        still = self.engine.counters["looks_still_ignored"]
        if still > self._still_ignored_counted:
            self.ledger.add("still_ignored", count=still - self._still_ignored_counted)
            self._still_ignored_counted = still
        # Openings by the clear-person rule (no movement needed).
        clear = self.engine.counters["clear_person_opened"]
        if clear > self._clear_person_counted:
            self.ledger.add("clear_person", count=clear - self._clear_person_counted)
            self._clear_person_counted = clear
        # A camera's new part that rejoined its previous incident (subject out of view briefly).
        rejoins = self.engine.counters["same_camera_rejoins"]
        if rejoins > self._rejoin_counted:
            self.ledger.add("same_camera_rejoin", count=rejoins - self._rejoin_counted)
            self._rejoin_counted = rejoins
        # Crop-pass detections no normal pass backed up (ignored by every rule).
        unbacked = self.engine.counters["crop_unbacked"]
        if unbacked > self._crop_unbacked_counted:
            self.ledger.add("crop_unbacked", count=unbacked - self._crop_unbacked_counted)
            self._crop_unbacked_counted = unbacked
        # Weak openings refused at a place that never had a strong detection.
        refused = self.engine.counters["weak_open_refused"]
        if refused > self._weak_refused_counted:
            self.ledger.add("weak_open_refused", count=refused - self._weak_refused_counted)
            self._weak_refused_counted = refused
        fresh = self.engine.drain()
        self._write_pictures(fresh)
        records = self._unwritten + fresh
        self._unwritten = []
        try:
            self.store.write(records)
        except Exception:
            # Keep them for the next flush; past the bound, drop the oldest
            # and count them so a lost stretch never goes unnoticed.
            overflow = max(0, len(records) - MAX_UNWRITTEN_RECORDS)
            if overflow:
                self.ledger.add("store_write", count=0, failed=overflow)
                for dropped in records[:overflow]:
                    if dropped.get("type") == "picture" and dropped.get("path"):
                        Path(dropped["path"]).unlink(missing_ok=True)  # never leave an orphan file
            self._unwritten = records[overflow:]
            raise
        if self.records is not None:
            self._guard("records", lambda: self._sync_records(records))
        if self._picture_bytes_since_prune > self.settings.picture_max_bytes * PRUNE_AFTER_SHARE:
            # Enforce the byte cap near write time, not only on the timer. Its
            # own guard: a failed prune must never re-queue written records.
            self._guard("pictures", lambda: self._prune_pictures(time.time()))

    def _sync_records(self, records: list[dict[str, Any]]) -> None:
        started = time.monotonic()
        if not self._records_rebuilt:
            self.records.rebuild(self.store)
            self._records_rebuilt = True
        else:
            self.records.sync_batch(self.store, records, time.time())
        self.ledger.add("records", seconds=time.monotonic() - started)

    def camera_facts(self) -> dict[str, Any]:
        sub_stream: dict[str, str] = {}
        recording: dict[str, dict[str, bool | None]] = {}
        unaligned = 0
        for camera, worker in self._workers().items():
            recording[camera] = recording_mode(getattr(worker, "camera", None))
            capture = getattr(worker, "capture", None)
            try:
                dims = ((capture.status() if capture is not None else {}).get("stream_dimensions") or {}).get("live") or {}
                if dims.get("width") and dims.get("height"):
                    sub_stream[camera] = f"{int(dims['width'])}x{int(dims['height'])}"
            except Exception:
                pass
            config = getattr(worker, "camera", None)
            zoned = any(
                getattr(zone, "enabled", False) and len(getattr(zone, "points", ()) or ()) >= 3
                for zone in (getattr(config, "zones", None) or ())
            )
            if zoned and not self._geometry_trusted(worker):
                unaligned += 1
        return {"sub_stream": sub_stream, "recording": recording, "zoned_without_proven_alignment": unaligned}

    def _real_reader(self, start: float, end: float):
        events = getattr(self.manager, "events", None)
        return read_real_incidents(getattr(events, "db_path", None), start, end)

    def _daily(self, now: float) -> None:
        today = datetime.fromtimestamp(now).date()
        midnight = datetime.combine(today, datetime.min.time()).timestamp()
        if now - midnight < REPORT_AFTER_MIDNIGHT_S:
            return
        yesterday = today - timedelta(days=1)
        if self._last_report_day is not None and self._last_report_day >= yesterday.isoformat():
            return
        self.write_report(yesterday)
        self.store.prune(now - self.settings.store_keep_days * 86400)
        if self.records is not None:
            # Records follow the shadow store's day; Kept ones stay.
            self._guard("records", lambda: self.records.prune(now))

    def _prune_pictures(self, now: float) -> None:
        """Age and size limits for pictures: on their own timer and near write time."""
        started = time.monotonic()
        removed, freed = self.store.prune_pictures(
            now - self.settings.picture_keep_days * 86400, self.settings.picture_max_bytes,
        )
        self._picture_bytes_since_prune = 0
        self.ledger.add("picture_prune", count=removed, seconds=time.monotonic() - started)
        if freed:
            self.ledger.add("picture_bytes", count=-freed)

    def write_report(self, day: date) -> dict[str, Any]:
        started = time.monotonic()
        self._flush()
        report = write_report(
            self.store, day, self.settings, self.report_dir,
            real_reader=self._real_reader, camera_facts=self.camera_facts(),
        )
        self._last_report_day = day.isoformat()
        self.store.save_state("last_report_day", self._last_report_day)
        with self._status_lock:
            self._last_report = summary(report)
        self.ledger.add("report", seconds=time.monotonic() - started)
        return report

    def _today_marker(self) -> tuple[int, ...]:
        counters = self.engine.counters
        closed = sum(value for key, value in counters.items() if key.startswith("stretches_closed_"))
        return (counters["triggers"], counters["stretches_opened"], closed, counters["sounds"])

    def _today_due(self, since_built: float) -> bool:
        """Rebuild every 10 minutes, or 30 s after anything it counts has changed."""
        if since_built >= TODAY_SUMMARY_SECONDS:
            return True
        return since_built >= TODAY_CHANGED_SECONDS and self._today_marker() != self._today_built_marker

    def _refresh_today(self) -> None:
        marker = self._today_marker()
        self._flush()
        today = date.today()
        # How each camera records (from its configuration; cheap) so the snapshot shows it during the day.
        modes = {camera: recording_mode(getattr(worker, "camera", None)) for camera, worker in self._workers().items()}
        report = build_report(self.store, today, self.settings, real=None, camera_facts={"recording": modes})
        digest = summary(report)
        # Say when it was built: the digest is a snapshot, not a live count.
        digest["built_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        self._today_built_marker = marker
        with self._status_lock:
            self._today = digest

    # ---------------------------------------------------------------- status
    def _update_counts(self) -> None:
        live_stretches = [
            cam.stretch.to_record() for cam in self.engine.cameras.values()
            if cam.stretch is not None and cam.stretch.recorded
        ]
        live_incidents = [incident.to_record() for incident in self.engine.incidents]
        counts = {
            "open_stretches": sum(1 for cam in self.engine.cameras.values() if cam.stretch is not None),
            "open_incidents": len(self.engine.incidents),
            "open_gaps": len(self._gaps),
            "cameras": len(self._workers()),
        }
        with self._status_lock:
            self._counts = counts
            self._live = {"stretches": live_stretches, "incidents": live_incidents, "at": time.time()}

    def live(self) -> dict[str, Any]:
        """Open shadow stretches and incidents, as of the last second."""
        with self._status_lock:
            return dict(self._live)

    def status(self) -> dict[str, Any]:
        """Allowlisted, in-memory state for the observability snapshot."""
        with self._status_lock:
            return {
                "enabled": True,
                "running": self._running and self._thread is not None,
                "device": "cpu" if self._cpu else "gpu",
                **self._counts,
                "ledger": self.ledger.totals(),
                "today": dict(self._today),
                "last_report": dict(self._last_report),
                "last_report_day": self._last_report_day or "",
                "last_error": self._last_error,
            }


def _encode_picture(image: np.ndarray, long_edge: int, quality: int) -> bytes | None:
    """The analysed frame as a JPEG, long edge at most ``long_edge``; no boxes burned in."""
    height, width = image.shape[:2]
    scale = min(1.0, float(long_edge) / max(1, max(width, height)))
    frame = image
    if scale < 1.0:
        frame = cv2.resize(image, (max(1, round(width * scale)), max(1, round(height * scale))), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    return encoded.tobytes() if ok else None


def _with_sharpness(det: Detection, image: np.ndarray, reference: float) -> Detection:
    """Sharpness 0..1 from the Laplacian variance of the box crop."""
    height, width = image.shape[:2]
    x1, y1, x2, y2 = det.box
    crop = image[int(y1 * height):max(int(y1 * height) + 1, int(y2 * height)),
                 int(x1 * width):max(int(x1 * width) + 1, int(x2 * width))]
    if crop.size == 0:
        return det
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    if max(gray.shape) > 160:
        factor = 160.0 / max(gray.shape)
        gray = cv2.resize(gray, (max(1, int(gray.shape[1] * factor)), max(1, int(gray.shape[0] * factor))))
    variance = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sharpness = max(0.05, min(1.0, variance / max(1.0, reference)))
    return replace(det, sharpness=sharpness)


def _epoch(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time()


def _crop_region(box, width: int, height: int, margin: float) -> tuple[int, int, int, int] | None:
    x1, y1, x2, y2 = box
    mx, my = (x2 - x1) * margin, (y2 - y1) * margin
    left = max(0, int((x1 - mx) * width))
    top = max(0, int((y1 - my) * height))
    right = min(width, int((x2 + mx) * width + 0.999))
    bottom = min(height, int((y2 + my) * height + 0.999))
    if right - left < 16 or bottom - top < 16:
        return None
    return left, top, right, bottom
