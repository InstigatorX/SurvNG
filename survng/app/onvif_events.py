from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import CameraConfig
from .onvif_field import FieldOccupancy
from .onvif_normalization import NotificationDecoder, _RawOnvifNotification
from .onvif_subscription import PushAdmissions, PushLease
from .onvif_dispatch import OrderedDelivery
from .onvif_scheduler import NotStarted, PushJob, PushScheduler, wait_until_signal
from .onvif_push import (
    SUBSCRIBE_ACTION,
    PushSubscribeError,
    push_request_rejected,
    subscribe_push,
)
from .onvif_push_consumer import PushConsumer
from .security import redact_secret_text
from .onvif_inspector import ONVIF_INSPECTOR
from .onvif_handoff import PushHandoff
from .onvif_transport import CancellableSession, canonical_onvif_host, discovery_camera_class
from .motion_topics import (
    FIELD_DETECTOR_TOPIC,
    is_unclassified_detector_topic,
    normalize_motion_topic,
    semantic_motion_kind,
)
from .camera_semantics import (
    LISTENER_STATE_FIELDS,
    active_camera_semantic_kind,
    doorbell_press,
    doorbell_topic_matches,
    field_detector_state,
    reported_notice_category,
    reported_notice_state,
)

LOGGER = logging.getLogger("uvicorn.error")
MOTION_WORDS = ("motion", "cellmotion", "person", "vehicle", "animal", "alarm")
RETRY_INITIAL_SECONDS = 2.0
RETRY_MAX_SECONDS = 60.0
POLL_RETRY_SECONDS = 2.0
PULL_TIMEOUT_SECONDS = 5
# A LAN camera completes a TCP handshake in milliseconds; 3 s still allows
# SYN retransmits. The read timeout stays generous for slow cameras and long
# polls: a stop interrupts sockets directly instead of waiting it out.
TRANSPORT_CONNECT_TIMEOUT_SECONDS = 3.0
TRANSPORT_READ_TIMEOUT_SECONDS = 45.0
TRANSPORT_TIMEOUT = (TRANSPORT_CONNECT_TIMEOUT_SECONDS, TRANSPORT_READ_TIMEOUT_SECONDS)
STOP_GRACE_SECONDS = PULL_TIMEOUT_SECONDS + 2
STOP_FORCE_SECONDS = 5
# After its sockets are interrupted a worker returns in milliseconds; give it
# this long even when the caller's budget is spent before calling it stuck.
# Small, because fleet stops wait on cameras one after another.
STOP_INTERRUPTED_MIN_SECONDS = 0.05
MAX_POLL_FAILURES = 6
# Some cameras (Tapo) close a PullMessages connection without a response in
# bursts while the subscription stays valid. The pull is retried on the same
# subscription: resubscribing drops the events the camera has queued, and
# frequent subscription churn makes these cameras worse.
POLL_DROP_RETRY_SECONDS = (0.25, 0.5, 1.0, 2.0)
POLL_DROP_RESUBSCRIBE_SECONDS = 60.0
# Consumers fall back even if the worker is still blocked in a camera call.
POLL_STALE_SECONDS = 30.0
# A long drop streak checks the subscription with Renew: a camera that lost it
# without sending a Fault is resubscribed then instead of after the full window.
POLL_DROP_RENEW_CHECK_EVERY = 10
POLL_DROP_LOG_INTERVAL_SECONDS = 300.0
# Some cameras (Tapo) do not consume pulled messages: for about a second every
# pull returns the newest message again, answered at once. A copy of the last
# message delivered on a topic, carrying the camera's UtcTime, is not new.
NOTIFICATION_REPEAT_WINDOW_SECONDS = 30.0
NOTIFICATION_REPEAT_MAX_TOPICS = 256
UTC_TIME_ATTRIBUTE = re.compile(r"""\bUtcTime\s*=\s*["'][^"']+["']""")
# A pull answered at once with nothing new would otherwise loop at network
# speed; spec-following cameras hold an empty pull for the whole timeout.
POLL_PROMPT_ANSWER_SECONDS = 1.0
POLL_REPEAT_PAUSE_SECONDS = 0.5
DROPPED_CONNECTION_WORDS = (
    "remote end closed connection",
    "remotedisconnected",
    "connection aborted",
    "connection reset",
    "connectionreseterror",
    "connectionabortederror",
    "brokenpipeerror",
    "protocolerror",
    "incompleteread",
    "connection broken",
)
TIMEOUT_WORDS = ("timed out", "timeout", "read timed out", "operation timed out")
PULLPOINT_NAMESPACE = "http://www.onvif.org/ver10/events/wsdl/PullPointSubscription"
SUBSCRIPTION_MANAGER_BINDING = "{http://www.onvif.org/ver10/events/wsdl}SubscriptionManagerBinding"
# ONVIF cannot list subscriptions, so one left behind by a crash or a failed
# Unsubscribe holds a camera slot (scarce on Dahua) until it expires. A short
# lifetime, renewed ahead of expiry, bounds that to about ten minutes.
SUBSCRIPTION_DURATION = "PT10M"
SUBSCRIPTION_DURATION_SECONDS = 600.0
SUBSCRIPTION_RENEW_MAX_MARGIN_SECONDS = 300.0
SUBSCRIPTION_RENEW_MIN_MARGIN_SECONDS = 5.0
SUBSCRIPTION_RENEW_RETRY_ATTEMPTS = 3
SUBSCRIPTION_RENEW_RETRY_SECONDS = 0.5
MAX_EVENT_MESSAGE_CHARACTERS = 16_384
EFFECTIVENESS_WINDOW_SECONDS = 3600.0
EFFECTIVENESS_MINIMUM_OBSERVATIONS = 3
EFFECTIVENESS_DEGRADED_MISMATCH_RATIO = 0.8
UNKNOWN_NOTIFICATION_SAMPLE_LIMIT = 5
EFFECTIVENESS_OBSERVATION_LIMIT = 512
UNREACHABLE_WORDS = (
    "connecttimeout",
    "newconnectionerror",
    "failed to establish a new connection",
    "connection refused",
    "no route to host",
    "network is unreachable",
    "host is unreachable",
    "nameresolutionerror",
)
REOLINK_MOTION_TOPICS = frozenset({
    "videosource/motionalarm",
    "ruleengine/myruledetector/vehicledetect",
    "ruleengine/myruledetector/dogcatdetect",
    "ruleengine/myruledetector/peopledetect",
    "ruleengine/myruledetector/facedetect",
})


# Workers abandoned after their stop, per camera, for the whole process: a
# manager reload replaces the listener objects while these may still run.
_PUSH_ADMISSIONS = PushAdmissions()
_ABANDONED_LOCK = threading.Lock()
_ABANDONED: dict[str, list[threading.Thread | PushJob]] = {}


def _monotonic() -> float:
    """Poll-loop clock; a seam for tests."""
    return time.monotonic()


def _record_abandoned(camera_id: str, thread: threading.Thread | PushJob) -> int:
    with _ABANDONED_LOCK:
        alive = [item for item in _ABANDONED.get(camera_id, []) if item.is_alive()]
        alive.append(thread)
        _ABANDONED[camera_id] = alive
        return len(alive)


def abandoned_onvif_workers(camera_id: str) -> int:
    """Abandoned ONVIF workers of a camera still blocked in camera I/O."""
    with _ABANDONED_LOCK:
        alive = [item for item in _ABANDONED.get(camera_id, []) if item.is_alive()]
        if alive:
            _ABANDONED[camera_id] = alive
        else:
            _ABANDONED.pop(camera_id, None)
        return len(alive)


@dataclass(frozen=True, slots=True)
class OnvifStopTicket:
    """Identity and resources owned by one listener stop transaction."""

    generation: int
    thread: threading.Thread | PushJob | None
    stop_event: threading.Event


class _PullMessagesResponseCapture:
    def __init__(self) -> None:
        self._response = ""
        self._lock = threading.Lock()

    def ingress(self, envelope: Any, http_headers: Any, operation: Any):
        if str(getattr(operation, "name", "")) != "PullMessages":
            return envelope, http_headers
        with self._lock:
            # There is exactly one in-flight PullMessages call per listener.
            # Keep only that call's newest envelope so a failed deserialization
            # cannot poison the following successful response.
            self._response = OnvifEventListener._stringify_xml_static(envelope)
        return envelope, http_headers

    @staticmethod
    def egress(
        envelope: Any,
        http_headers: Any,
        operation: Any,
        binding_options: Any,
    ):
        return envelope, http_headers

    def take(self) -> str:
        with self._lock:
            response = self._response
            self._response = ""
            return response

    def clear(self) -> None:
        with self._lock:
            self._response = ""


class _SubscriptionManagerAddressing:
    """Supply WSA omitted by the bundled WS-Notification WSDL."""

    _actions = frozenset(
        "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/" + action
        for action in ("RenewRequest", "UnsubscribeRequest")
    ) | {SUBSCRIBE_ACTION}

    def egress(self, envelope, http_headers, operation, binding_options):
        if (
            operation.soapaction not in self._actions
            or operation.abstract.wsa_action
        ):
            # Zeep already applies WSA for annotated operations, including
            # CreatePullPointSubscription and PullMessages.
            return envelope, http_headers
        from zeep.wsa import WsAddressingPlugin
        from zeep.wsdl.utils import get_or_create_header

        header = get_or_create_header(envelope)
        existing_tags = {element.tag for element in header}
        previous = set(header)
        envelope, http_headers = WsAddressingPlugin().egress(
            envelope, http_headers, operation, binding_options,
        )
        # Preserve explicitly supplied headers without creating duplicates.
        for element in list(header):
            if element not in previous and element.tag in existing_tags:
                header.remove(element)
        return envelope, http_headers

    @staticmethod
    def ingress(envelope, http_headers, operation):
        return envelope, http_headers


@dataclass(slots=True)
class _EmaObservation:
    recorded_monotonic: float
    observed_at: str
    matched: bool


class OnvifEventListener(NotificationDecoder):
    def __init__(
        self,
        camera: CameraConfig,
        on_motion: Callable[..., None],
        *,
        cache_dir: Path | None = None,
        on_doorbell: Callable[..., None] | None = None,
        register: bool = True,
    ) -> None:
        self.camera = camera
        self.on_motion = on_motion
        self.on_doorbell = on_doorbell
        self._cache_dir = cache_dir or Path("survng/storage")
        self._stop = threading.Event()
        self._thread: threading.Thread | PushJob | None = None
        self._lifecycle_lock = threading.Lock()
        self._generation = 0
        self._listener_id = uuid4().hex
        self._last_connected_generation: int | None = None
        self.last_resubscription_reason: str | None = None
        self.last_renewal_error_at: str | None = None
        self.last_renewal_error_reason: str | None = None
        self.renewal_not_started = 0
        self._pending_stop: OnvifStopTicket | None = None
        self._transport: Any = None
        self._transport_generation: int | None = None
        self._subscription_manager: Any = None
        self._subscription_generation: int | None = None
        self._pullmessages_capture: _PullMessagesResponseCapture | None = None
        # An abandoned generation's subscription and transport, released by
        # that worker itself once its blocking call returns.
        self._orphan_resources: dict[int, tuple[Any, Any]] = {}
        # A replaced subscription's transport while its worker releases it
        # (overlap re-subscribe), so a stop can still interrupt that call.
        self._releasing_transports: dict[int, Any] = {}
        self._push_consumer: PushConsumer | None = None
        self._push = PushLease()
        self.handoff = PushHandoff()
        self._push_owner_generation: int | None = None
        self._push_wait: tuple[int, float] | None = None
        self._pull_health_at: float | None = None
        # The camera's ONVIF endpoint refused or did not answer a connection.
        self.unreachable = False
        self.last_event_at = ""
        self.last_camera_event_at = ""
        self.last_motion_event_at = ""
        self.last_error = ""
        self.last_topic = ""
        self.last_connected_at = ""
        self.last_poll_success_at = ""
        self.last_poll_error = ""
        self.last_poll_error_at = ""
        self.retry_attempts = 0
        self.poll_timeouts = 0
        self.poll_errors = 0
        # Dropped pull connections retried on the same subscription, and the
        # drop streaks that ended in a successful pull.
        self.poll_connection_drops = 0
        self.poll_drops_recovered = 0
        self.duplicate_notifications = 0
        self.prompt_empty_poll_pauses = 0
        # Last delivered message per topic: (message, monotonic time). Reset by
        # each full subscribe; an overlap resubscribe keeps it, as it keeps the
        # doorbell state, because no state is lost. A retiring worker may still
        # write one entry; single dict operations keep that harmless.
        self._last_delivered: dict[str, tuple[str, float]] = {}
        self._drop_log_at: float | None = None
        self._drops_since_log = 0
        self.resubscriptions = 0
        self.notifications_received = 0
        self.motion_events_received = 0
        self.inactive_motion_events = 0
        self.unrecognized_notifications = 0
        # Doorbell button state per normalized topic, from this subscription.
        self._doorbell_states: dict[str, bool] = {}
        self._field_occupancy = FieldOccupancy()
        self.doorbell_notifications = 0
        self.doorbell_presses = 0
        self.last_doorbell_press_at = ""
        self._unknown_notification_samples: deque[dict[str, Any]] = deque(
            maxlen=UNKNOWN_NOTIFICATION_SAMPLE_LIMIT
        )
        self._effectiveness_lock = threading.Lock()
        self.ema_qualified_observations = 0
        self.ema_onvif_matches = 0
        self.ema_without_onvif = 0
        self.last_ema_observation_at = ""
        self.last_ema_onvif_match_at = ""
        self.last_ema_without_onvif_at = ""
        self._last_evicted_miss_at = ""
        self._ema_observations: OrderedDict[str | int, _EmaObservation] = OrderedDict()
        self.callback_errors = 0
        self.renewal_attempts = 0
        self.renewals = 0
        self.renewal_errors = 0
        self.last_renewed_at = ""
        self.subscription_current_time = ""
        self.subscription_termination_time = ""
        self._reported_lifetime: float | None = None
        self._subscription_granted_lifetime_seconds: float | None = None
        self._subscription_expires_monotonic: float | None = None
        # Camera clock minus ours, from the last response carrying CurrentTime.
        self._camera_clock_offset_seconds: float | None = None
        # TerminationTime whose lifetime was assumed (see _record_subscription_times).
        self._assumed_lifetime_termination: datetime | None = None
        if register:
            ONVIF_INSPECTOR.register_listener(self.camera.id, self, provisional=True)

    def idle_copy(self) -> OnvifEventListener:
        """A stopped counterpart for the retiring worker's normal teardown."""
        return OnvifEventListener(
            self.camera, self.on_motion, cache_dir=self._cache_dir,
            on_doorbell=self.on_doorbell, register=False,
        )

    @property
    def listener_generation(self) -> str:
        # A new listener can start with the same generation number as its predecessor.
        key = f"{self._listener_id}:{self._generation}"
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    def lease_diagnostics(self) -> dict[str, Any]:
        """Only fixed classifications, timestamps and counters. Never expose an EPR."""
        with self._lifecycle_lock:
            push = self.camera.onvif.transport == "push"
            # Renewal and replacement can change all these values without a
            # generation change. Override the Inspector's generic reads together.
            lease: dict[str, Any] = {}
            live = False
            waiting = self._push_wait if push else None
            if waiting and waiting[0] != self._generation:
                waiting = None
            busy = waiting is not None and self._push_owner_generation != self._generation
            if push:
                now = time.monotonic()
                expires = self._subscription_expires_monotonic
                state = self._push.delivery_state(now, expires, self._push_consumer is not None)
                live = state in {"subscribed", "verified", "quiet"}
                lease = {
                    "push_delivery_state": state,
                    "connected": self._push.last_delivery is not None and expires is not None and now < expires,
                    "subscription_termination_time": self.subscription_termination_time,
                    "subscription_lifetime_seconds": max(0.0, expires - now) if expires is not None else None,
                    "renewal_attempts": self.renewal_attempts,
                    "renewals": self.renewals,
                    "renewal_errors": self.renewal_errors,
                    "resubscriptions": self.resubscriptions,
                }
            safe = (self._subscription_manager is not None) if live else None
            current = self.subscription_current_time or None
            if push and (not live or self._push.granted_seconds is None):
                current = None
            return {
                **lease,
                "safe_renewal": safe,
                "push_flow": self.handoff.flow.snapshot() if push else None,
                "push_handoff_timeouts": self.handoff.timeouts if push else None,
                "push_handoffs": self.handoff.transfers if push else None,
                "push_handoff_retry_pending": self.handoff.retry_pending if push else None,
                "push_handoff_pending": self.handoff.pending if push else None,
                "push_handoff_queued": len(self.handoff.queue) if push else None,
                "push_handoff_dropped": self.handoff.dropped if push else None,
                "push_requested_seconds": self.camera.onvif.push_lease_seconds if push else None,
                "push_waiting_for_owner": busy if push else None,
                "push_callback_wait_seconds": now - waiting[1] if waiting else None,
                "push_holdoff_seconds": (
                    max(0.0, self._push.retry_after - now) if push and not live and not busy else None
                ),
                "push_manager_decision": self._push.manager_decision if live else None,
                "expire_and_resubscribe": None if safe is None else not safe,
                "granted_seconds": self._push.granted_seconds if live else None,
                "renewal_not_started": self.renewal_not_started if push else None,
                "last_renewal_error_at": self.last_renewal_error_at,
                "last_renewal_error_reason": self.last_renewal_error_reason,
                "last_resubscription_at": self.last_connected_at if self.resubscriptions else None,
                "last_resubscription_reason": self.last_resubscription_reason,
                "last_connected_at": self.last_connected_at or None,
                "last_renewed_at": self.last_renewed_at or None,
                "subscription_current_time": current,
                "poll_connection_drops": None if push else self.poll_connection_drops,
                "callback_errors": self.callback_errors,
                "duplicate_notifications": self.duplicate_notifications,
            }

    def _record_connection(self, generation: int, reason: str = "unknown") -> None:
        if self.last_connected_at:
            self.last_resubscription_reason = (
                reason if self._last_connected_generation == generation else "listener_restart"
            )
        self._last_connected_generation = generation
        self.last_connected_at = datetime.now(timezone.utc).isoformat()

    @property
    def subscription_lifetime_seconds(self) -> float | None:
        # Idle Push jobs no longer tick to update this display field.
        expires = self._subscription_expires_monotonic
        if self.camera.onvif.transport == "push" and expires is not None:
            return max(0.0, expires - time.monotonic())
        return self._reported_lifetime

    @subscription_lifetime_seconds.setter
    def subscription_lifetime_seconds(self, value: float | None) -> None:
        self._reported_lifetime = value

    @property
    def connected(self) -> bool:
        """Report freshness of the selected event transport at read time."""
        if self.camera.onvif.transport == "push":
            # A SOAP success alone cannot prove the reverse HTTP route. Once
            # a Notify arrives, quiet periods are normal throughout the lease.
            expires = self._subscription_expires_monotonic
            return self._push.last_delivery is not None and expires is not None and time.monotonic() < expires
        since = self._pull_health_at
        return since is not None and _monotonic() - since < POLL_STALE_SECONDS

    @connected.setter
    def connected(self, value: bool) -> None:
        self._pull_health_at = _monotonic() if value else None
        if not value:
            self._push.reset_delivery()

    @property
    def push_delivery_state(self) -> str:
        """Separate recent callback evidence from SOAP lease liveness."""
        return self._push.delivery_state(
            time.monotonic(), self._subscription_expires_monotonic, self._push_consumer is not None
        )

    @property
    def running(self) -> bool:
        with self._lifecycle_lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def abandoned_workers(self) -> int:
        """Retired workers still blocked in camera I/O (they can do nothing more)."""
        return abandoned_onvif_workers(self.camera.id)

    def start(self) -> None:
        if not self.camera.onvif.enabled:
            return
        ONVIF_INSPECTOR.register_listener(self.camera.id, self)
        stopping_thread: threading.Thread | PushJob | None = None
        with self._lifecycle_lock:
            if self._pending_stop is not None:
                raise RuntimeError(
                    f"ONVIF listener stop is still pending for {self.camera.id}"
                )
            if self._thread is not None and self._thread.is_alive():
                if not self._stop.is_set():
                    return
                stopping_thread = self._thread
        if stopping_thread is not None:
            if stopping_thread is threading.current_thread():
                raise RuntimeError("ONVIF listener cannot restart from its stopping worker")
            stopping_thread.join(timeout=STOP_FORCE_SECONDS)
            if stopping_thread.is_alive():
                raise RuntimeError(
                    f"previous ONVIF generation is still stopping for {self.camera.id}"
                )
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._generation += 1
            generation = self._generation
            stop_event = threading.Event()
            self._stop = stop_event
            thread: threading.Thread | PushJob
            if self.camera.onvif.transport == "push":
                self.handoff.stop_reason = "listener_stop"
                thread = PushJob(lambda scheduler, stopped: self._run_push(
                    scheduler, stopped, generation, stop_event
                ))
            else:
                thread = threading.Thread(
                    target=self._run, args=(generation, stop_event),
                    name=f"onvif-{self.camera.id}", daemon=True,
                )
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._thread = None
                self._stop.set()
                raise

    def stop(self) -> None:
        ticket = self.request_stop()
        self.wait_stopped(STOP_GRACE_SECONDS + STOP_FORCE_SECONDS, ticket)

    def request_stop(self) -> OnvifStopTicket:
        """Signal the listener without waiting for camera I/O to return."""
        with self._lifecycle_lock:
            if self._pending_stop is not None:
                return self._pending_stop
            ticket = OnvifStopTicket(
                generation=self._generation,
                thread=self._thread,
                stop_event=self._stop,
            )
            self._pending_stop = ticket
            # Bind the stop signal to the snapshotted generation atomically;
            # start() cannot replace this event until wait_stopped finalizes it.
            ticket.stop_event.set()
            consumer = self._push_consumer
            transports = [
                self._transport
                if self._transport_generation in {None, ticket.generation}
                else None,
            ]
        if isinstance(ticket.thread, PushJob):
            ticket.thread.wake_stop()
        if consumer is not None:
            consumer.request_close()
        # A connect still in progress for subscribing or polling cannot finish
        # anything the stop needs; abort it now. Unsubscribe calls protect
        # their connects (_send_unsubscribe), and established connections
        # stay usable.
        for transport in transports:
            session = getattr(transport, "session", None)
            if isinstance(session, CancellableSession):
                try:
                    session.abort_connecting()
                except Exception:
                    LOGGER.debug(
                        "failed to abort ONVIF connects for %s",
                        self.camera.id,
                        exc_info=True,
                    )
        return ticket

    def wait_stopped(
        self,
        timeout: float,
        ticket: OnvifStopTicket | None = None,
    ) -> bool:
        """Wait within one caller-owned budget, forcing transport closure once."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lifecycle_lock:
            pending = self._pending_stop
            expected = ticket or pending
            if expected is None:
                return self._thread is None or not self._thread.is_alive()
            if pending is not expected:
                return False
            thread = expected.thread
            generation = expected.generation
        abandoned = False
        if thread is not None:
            # PullMessages has a short bounded timeout. Let the owning worker
            # return from it and send Unsubscribe while its transport is still
            # usable before resorting to forcibly closing the session.
            thread.join(timeout=min(
                STOP_GRACE_SECONDS,
                max(0.0, deadline - time.monotonic()),
            ))
            if thread.is_alive():
                self._interrupt_transport(generation)
                thread.join(timeout=min(
                    STOP_FORCE_SECONDS,
                    max(STOP_INTERRUPTED_MIN_SECONDS, deadline - time.monotonic()),
                ))
                if thread.is_alive():
                    self._abandon(thread, generation)
                    abandoned = True
        with self._lifecycle_lock:
            stopped = abandoned or thread is None or not thread.is_alive()
            if self._thread is thread and stopped:
                self._thread = None
            if generation == self._generation and stopped:
                self.connected = False
                self.unreachable = False
            if self._pending_stop is expected and stopped:
                self._pending_stop = None
        if stopped and self.handoff.pending:
            self.handoff.discard()
        if stopped and thread is not None and self.camera.onvif.transport == "push":
            ONVIF_INSPECTOR.record_retirement(
                self.camera.id, self.handoff.stop_reason,
                {**self.handoff.flow.snapshot(), "abandoned": abandoned},
            )
        if stopped and not abandoned:
            self._close_transport(generation)
        return stopped

    def _interrupt_transport(self, generation: int) -> None:
        """Wake the worker's blocked call; it may still send Unsubscribe."""
        with self._lifecycle_lock:
            transport = (
                self._transport
                if self._transport_generation in {None, generation}
                else None
            )
            releasing = self._releasing_transports.get(generation)
        releasing_session = getattr(releasing, "session", None)
        if isinstance(releasing_session, CancellableSession):
            releasing_session.interrupt()
        session = getattr(transport, "session", None)
        if isinstance(session, CancellableSession):
            session.interrupt()
        else:
            self._close_transport(generation)

    def _abandon(self, thread: threading.Thread | PushJob, generation: int) -> None:
        """Retire a worker that is still blocked in camera I/O after its stop.

        Its stop event is set and its sockets were interrupted. Retiring its
        generation fences its later callbacks, subscriptions and status
        writes (counters it bumps on the way out are not fenced), and its subscription and transport move out of the
        listener so a new generation cannot overwrite them; the worker
        releases them itself when its blocking call returns. It is a daemon
        thread. Treating it as stopped keeps one unresponsive camera from
        failing a reload or shutdown.
        """
        with self._lifecycle_lock:
            # One critical section: the worker's exit path pops its orphan
            # entry under this lock after releasing what it still held, so it
            # either finds these resources or released them itself.
            manager, transport = self._detach_subscription_resources_locked(generation)
            if generation == self._generation:
                self._generation += 1
                self._push_consumer = None
                self.connected = False
                self.unreachable = False
            if manager is not None or transport is not None:
                self._orphan_resources[generation] = (manager, transport)
        count = _record_abandoned(self.camera.id, thread)
        LOGGER.warning(
            "ONVIF worker for %s did not return after its stop; abandoned it "
            "(fenced, owns no subscription; %s still blocked)",
            self.camera.id,
            count,
        )

    def _run(
        self,
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        generation = self._generation if generation is None else generation
        stop_event = self._stop if stop_event is None else stop_event
        try:
            self._run_until_stopped(generation, stop_event)
        finally:
            self._unsubscribe(generation)
            self._close_transport(generation)
            with self._lifecycle_lock:
                orphaned = self._orphan_resources.pop(generation, None)
            if orphaned is not None:
                self._release_detached_resources(*orphaned)
            current = threading.current_thread()
            with self._lifecycle_lock:
                if self._thread is current:
                    self._thread = None
                    self.connected = False

    def _run_until_stopped(
        self,
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        generation = self._generation if generation is None else generation
        stop_event = self._stop if stop_event is None else stop_event
        try:
            from onvif import ONVIFCamera
            from zeep import Transport
            from zeep.cache import SqliteCache
        except ImportError:
            LOGGER.warning("onvif-zeep is not installed; ONVIF events disabled")
            self.last_error = "onvif-zeep is not installed"
            return

        SingleSubscriptionCamera = discovery_camera_class(ONVIFCamera)
        first_subscription = True
        retry_delay = RETRY_INITIAL_SECONDS
        while not stop_event.is_set() and self._generation_matches(generation):
            try:
                pullpoint = self._subscribe(
                    SingleSubscriptionCamera,
                    Transport,
                    SqliteCache,
                    generation=generation,
                    stop_event=stop_event,
                )
                with self._lifecycle_lock:
                    if stop_event.is_set() or generation != self._generation:
                        return
                    # A release missed while disconnected must not hide the
                    # next press. Reset event histories for this subscription.
                    self._doorbell_states.clear()
                    self._field_occupancy = FieldOccupancy()
                    # The new subscription's first report of the current state is
                    # delivered even when it repeats the last one.
                    self._last_delivered = {}
                    # Allow startup grace once per worker. A replacement lease
                    # cannot restore stale health until a pull succeeds.
                    if first_subscription:
                        self.connected = True
                        first_subscription = False
                # This worker's own raw-response capture: a retired worker
                # can run beside the next one and must not touch its buffer.
                capture = self._capture_of(pullpoint)
                if self.last_connected_at:
                    self.resubscriptions += 1
                retry_delay = RETRY_INITIAL_SECONDS
                self.retry_attempts = 0
                self._record_connection(generation)
                self.last_error = ""
                self.unreachable = False
            except Exception as exc:
                self._unsubscribe(generation)
                self._close_transport(generation)
                if stop_event.is_set() or not self._generation_matches(generation):
                    # A stop interrupted the attempt; nothing failed.
                    return
                unreachable = self._is_unreachable_error(exc)
                self.connected = False
                self.unreachable = unreachable
                self.retry_attempts += 1
                self.last_error = f"subscription failed: {self._error_text(exc)[:200]}"
                delay = retry_delay * random.uniform(0.9, 1.1)
                LOGGER.warning(
                    "failed to subscribe to ONVIF events for %s%s, retrying in %.0fs: %s",
                    self.camera.id,
                    " (endpoint unreachable)" if unreachable else "",
                    delay,
                    self._error_text(exc),
                )
                # Jitter keeps cameras that failed together from retrying in step.
                if stop_event.wait(delay):
                    return
                retry_delay = min(RETRY_MAX_SECONDS, retry_delay * 2)
                continue

            failures = 0
            drops = 0
            # The retry window is per subscription, unlike listener health.
            last_pull_ok = _monotonic()
            planned_resubscription = False
            while not stop_event.is_set() and self._generation_matches(generation):
                if self._subscription_renewal_due():
                    if self._renew_subscription_with_retries(generation, stop_event):
                        continue
                    if stop_event.is_set() or not self._generation_matches(generation):
                        break
                    LOGGER.info(
                        "proactively re-subscribing to ONVIF events for %s",
                        self.camera.id,
                    )
                    overlapped = self._overlap_resubscribe(
                        SingleSubscriptionCamera,
                        Transport,
                        SqliteCache,
                        generation=generation,
                        stop_event=stop_event,
                    )
                    if overlapped is not None:
                        pullpoint = overlapped
                        capture = self._capture_of(pullpoint)
                        failures = 0
                        drops = 0
                        last_pull_ok = _monotonic()
                        retry_delay = RETRY_INITIAL_SECONDS
                        continue
                    planned_resubscription = True
                    break
                try:
                    if capture is not None:
                        capture.clear()
                    pull_started = _monotonic()
                    response = pullpoint.PullMessages(
                        {"Timeout": f"PT{PULL_TIMEOUT_SECONDS}S", "MessageLimit": 10}
                    )
                    if stop_event.is_set() or not self._generation_matches(generation):
                        return
                    raw_notifications = self._raw_pullmessages_notifications(
                        capture.take()
                        if capture is not None
                        else ""
                    )
                    self._record_subscription_times(response)
                    failures = 0
                    if drops:
                        self.poll_drops_recovered += 1
                        drops = 0
                    last_pull_ok = _monotonic()
                    with self._lifecycle_lock:
                        if stop_event.is_set() or generation != self._generation:
                            return
                        self._pull_health_at = last_pull_ok
                    self.last_error = ""
                    self.last_poll_success_at = datetime.now(timezone.utc).isoformat()
                    parsed_notifications = list(
                        getattr(response, "NotificationMessage", []) or []
                    )
                    # Raw SOAP is authoritative when available. Iterating the
                    # parsed Zeep list first loses raw-only vendor messages and
                    # ordinal pairing can attach the wrong raw payload after a
                    # parser omission.
                    notification_inputs = self._notification_inputs(
                        parsed_notifications,
                        raw_notifications,
                    )
                    delivered = self._dispatch_notifications(
                        notification_inputs, generation, stop_event
                    )
                    if (
                        not delivered
                        and _monotonic() - pull_started < POLL_PROMPT_ANSWER_SECONDS
                    ):
                        self.prompt_empty_poll_pauses += 1
                        if stop_event.wait(POLL_REPEAT_PAUSE_SECONDS):
                            return
                except Exception as exc:
                    if stop_event.is_set() or not self._generation_matches(generation):
                        return
                    if capture is not None:
                        capture.clear()
                    error_text = self._error_text(exc)
                    self.last_poll_error = error_text
                    self.last_poll_error_at = datetime.now(timezone.utc).isoformat()
                    if self._is_timeout_error(exc):
                        failures += 1
                        self.poll_timeouts += 1
                        self.last_error = f"poll timeout ({failures}/{MAX_POLL_FAILURES})"
                        LOGGER.debug(
                            "ONVIF event poll timeout for %s (%s/%s): %s",
                            self.camera.id,
                            failures,
                            MAX_POLL_FAILURES,
                            error_text[:200],
                        )
                    elif self._is_dropped_connection_error(exc):
                        drops += 1
                        self.poll_errors += 1
                        self.poll_connection_drops += 1
                        stalled_for = _monotonic() - last_pull_ok
                        if stalled_for >= POLL_DROP_RESUBSCRIBE_SECONDS:
                            self.connected = False
                            self.retry_attempts += 1
                            self.last_error = (
                                f"no successful poll for {stalled_for:.0f}s; "
                                f"re-subscribing: {error_text[:200]}"
                            )
                            LOGGER.warning(
                                "re-subscribing to ONVIF events for %s after %.0f s "
                                "without a successful poll (%s dropped connections): %s",
                                self.camera.id,
                                stalled_for,
                                drops,
                                error_text[:200],
                            )
                            break
                        if (
                            drops % POLL_DROP_RENEW_CHECK_EVERY == 0
                            and self._has_subscription_manager(generation)
                            and not self._renew_subscription_with_retries(
                                generation, stop_event
                            )
                        ):
                            if stop_event.is_set() or not self._generation_matches(generation):
                                return
                            self.connected = False
                            self.retry_attempts += 1
                            self.last_error = (
                                f"subscription failed its renew check after {drops} "
                                f"dropped polls; re-subscribing: {error_text[:200]}"
                            )
                            LOGGER.warning(
                                "re-subscribing to ONVIF events for %s: the subscription "
                                "failed its renew check after %s dropped polls",
                                self.camera.id,
                                drops,
                            )
                            break
                        self.last_error = (
                            "poll connection dropped; retrying on the same "
                            f"subscription ({drops}): {error_text[:200]}"
                        )
                        self._log_dropped_poll(drops, error_text)
                        if stop_event.wait(
                            POLL_DROP_RETRY_SECONDS[
                                min(drops, len(POLL_DROP_RETRY_SECONDS)) - 1
                            ]
                        ):
                            return
                        continue
                    else:
                        self.poll_errors += 1
                        self.connected = False
                        self.retry_attempts += 1
                        self.last_error = f"polling failed; re-subscribing: {error_text[:200]}"
                        LOGGER.warning(
                            "ONVIF event polling failed for %s; re-subscribing: %s",
                            self.camera.id,
                            error_text,
                        )
                        break
                    if failures >= MAX_POLL_FAILURES:
                        self.retry_attempts += 1
                        LOGGER.warning(
                            "re-subscribing to ONVIF events for %s after %s polling failures",
                            self.camera.id,
                            failures,
                        )
                        break
                    if stop_event.wait(POLL_RETRY_SECONDS):
                        return

            self._unsubscribe(generation)
            self._close_transport(generation)
            if self._generation_matches(generation):
                self.connected = False
            if not stop_event.is_set() and self._generation_matches(generation):
                if planned_resubscription:
                    retry_delay = RETRY_INITIAL_SECONDS
                    continue
                if stop_event.wait(retry_delay):
                    return
                retry_delay = min(RETRY_MAX_SECONDS, retry_delay * 2)

    async def _run_push(
        self, scheduler: PushScheduler, stopped: asyncio.Event,
        generation: int, stop_event: threading.Event,
    ) -> None:
        config = self.camera.onvif
        key = (self.camera.id, canonical_onvif_host(config.host), config.port)
        token = object()
        with self._lifecycle_lock:
            if self._generation != generation:
                return
            self._push_wait = (generation, time.monotonic())
        try:
            await self._acquire_push(scheduler, stopped, generation, stop_event, key, token)
        finally:
            self._end_push_wait(generation)

    def _end_push_wait(self, generation: int) -> None:
        with self._lifecycle_lock:
            if self._push_wait and self._push_wait[0] == generation:
                self._push_wait = None

    async def _acquire_push(
        self, scheduler: PushScheduler, stopped: asyncio.Event,
        generation: int, stop_event: threading.Event, key: tuple[str, str, int], token: object,
    ) -> None:
        while not stop_event.is_set() and self._generation_matches(generation):
            inherited = _PUSH_ADMISSIONS.claim(key, token, time.monotonic())
            if inherited is not None:
                break
            # A retiring worker may be blocked in camera I/O. Wait only on
            # the scheduler, never in a control worker or on the reload path.
            if await wait_until_signal(stopped, 0.25):
                return
        else:
            return
        try:
            with self._lifecycle_lock:
                self._push_owner_generation = generation
                self._push.retry_after = max(self._push.retry_after, inherited)
            await self._run_owned_push(scheduler, stopped, generation, stop_event)
        finally:
            with self._lifecycle_lock:
                deadline = self._push.retry_after
                self._push_owner_generation = None
            _PUSH_ADMISSIONS.release(key, token, deadline, time.monotonic())

    async def _run_owned_push(
        self, scheduler: PushScheduler, stopped: asyncio.Event,
        generation: int, stop_event: threading.Event,
    ) -> None:
        try:
            try:
                from onvif import ONVIFCamera
                from zeep import Transport
                from zeep.cache import SqliteCache
            except ImportError:
                self.last_error = "onvif-zeep is not installed"
                LOGGER.warning("onvif-zeep is not installed; ONVIF events disabled")
                return
            camera_class = discovery_camera_class(ONVIFCamera)
            backoff = RETRY_INITIAL_SECONDS
            while not stop_event.is_set() and self._generation_matches(generation):
                remaining = self._push.retry_after - time.monotonic()
                if remaining > 0 and await wait_until_signal(stopped, remaining):
                    return
                self._end_push_wait(generation)
                try:
                    await self._listen_push(
                        camera_class, Transport, SqliteCache, generation, stop_event, scheduler, stopped
                    )
                    backoff = RETRY_INITIAL_SECONDS
                except Exception as exc:
                    if stop_event.is_set() or not self._generation_matches(generation):
                        return
                    self.connected = False
                    self.unreachable = self._is_unreachable_error(exc)
                    self.retry_attempts += 1
                    self.last_error = f"subscription failed: {self._error_text(exc)[:200]}"
                    delay = max(backoff * random.uniform(0.9, 1.1), self._push.retry_after - time.monotonic())
                    LOGGER.warning("ONVIF Push for %s, retrying in %.0fs: %s",
                                   self.camera.id, delay, self._error_text(exc))
                    if await wait_until_signal(stopped, delay):
                        return
                    backoff = min(RETRY_MAX_SECONDS, backoff * 2)
        finally:
            with self._lifecycle_lock:
                orphaned = self._orphan_resources.pop(generation, None)
                if self._generation == generation:
                    self.connected = False
            if orphaned is not None:
                await scheduler.release.run(self._release_detached_resources, *orphaned, generation)

    def _connect_push(
        self, ONVIFCamera: Any, Transport: Any, SqliteCache: Any, generation: int,
        stop_event: threading.Event, resources: ExitStack,
    ) -> tuple[PushConsumer, Any] | None:
        """Own blocking discovery, listener attachment and Subscribe on a control worker."""
        if stop_event.is_set() or not self._generation_matches(generation):
            return None
        _, events = self._open_events(ONVIFCamera, Transport, SqliteCache, generation, stop_event)
        events.zeep_client.plugins.append(_SubscriptionManagerAddressing())
        peer = events.zeep_client.transport.session.pinned_peer
        if peer is None:
            raise RuntimeError("ONVIF Push discovery did not select a peer")
        route = PushConsumer(peer)
        route.flow = self.handoff.flow
        consumer = resources.enter_context(route)
        with self._lifecycle_lock:
            if generation != self._generation or stop_event.is_set():
                return None
            self.connected = False
            self._subscription_expires_monotonic = None
            self._subscription_granted_lifetime_seconds = None
            self.subscription_lifetime_seconds = None
            self.subscription_termination_time = ""
            self._doorbell_states.clear()
            self._field_occupancy = FieldOccupancy()
            self._last_delivered = {}
            self._push_consumer = consumer
            self._push.manager_decision = None
            previous = self._reserve_push_lease()
        try:
            response, manager, decision = subscribe_push(
                events, consumer, self.camera.onvif.host,
                f"PT{self.camera.onvif.push_lease_seconds}S", SUBSCRIPTION_MANAGER_BINDING,
            )
        except Exception as exc:
            self._finish_push_request(generation, previous, exc)
            if push_request_rejected(exc):
                raise
            with self._lifecycle_lock:
                if generation != self._generation or stop_event.is_set():
                    return None
                self.last_error = f"Unconfirmed Push subscription: {self._error_text(exc)}"
                self.retry_attempts += 1
                self._push.uncertain = True
            LOGGER.warning("%s for %s, retaining callback until retry", self.last_error, self.camera.id)
            return consumer, None
        received_at = datetime.now(timezone.utc), time.monotonic()
        self._finish_push_request(generation, previous)
        with self._lifecycle_lock:
            # Retirement can race manager adoption. Protect the actual grant
            # first, then let a successful owned Unsubscribe clear it.
            self._preserve_push_grant(generation, response, received_at[1], renew=False)
        if manager is not None and not self._adopt_manager(generation, manager):
            return None
        with self._lifecycle_lock:
            if generation != self._generation or stop_event.is_set():
                return None
            self._record_subscription_times(response, received_at=received_at)
            if self._subscription_expires_monotonic is None:
                self._subscription_expires_monotonic = self._push.retry_after
                self._subscription_granted_lifetime_seconds = self.camera.onvif.push_lease_seconds
            self._push.retry_after = self._subscription_expires_monotonic
            if (self._subscription_granted_lifetime_seconds or 0) < 2:
                raise RuntimeError("Unusable Push lifetime")
            if self.last_connected_at:
                self.resubscriptions += 1
            self._push.manager_decision = decision
            self._record_connection(generation, self._push.replacement_reason)
            self._push.replacement_reason = "unknown"
            self.retry_attempts = 0
            self.unreachable = False
            self.last_error = ""
        return consumer, manager

    def _release_push(self, resources: ExitStack, generation: int) -> None:
        try:
            resources.close()
        finally:
            self._unsubscribe(generation)
            self._close_transport(generation)

    async def _listen_push(
        self, ONVIFCamera: Any, Transport: Any, SqliteCache: Any, generation: int,
        stop_event: threading.Event, scheduler: PushScheduler, stopped: asyncio.Event,
    ) -> None:
        resources = ExitStack()
        started = True
        try:
            try:
                connection = await scheduler.control.run(
                    self._connect_push, ONVIFCamera, Transport, SqliteCache, generation, stop_event,
                    resources, cancel=stopped,
                )
            except NotStarted:
                started = False
                return
            if connection is not None:
                await self._serve_push(*connection, generation, stop_event, scheduler, stopped)
        finally:
            with self._lifecycle_lock:
                consumer = self._push_consumer if generation == self._generation else None
                if generation == self._generation:
                    self.connected = False
                    self._push_consumer = None
            try:
                if consumer is not None and not stop_event.is_set():
                    # Stop admissions before checking for callbacks that
                    # arrived while Subscribe was failing or being parsed.
                    consumer.set_deadline(float("-inf"))
                    if consumer.has_pending():
                        drain = OrderedDelivery(
                            consumer, scheduler.dispatch, self._deliver_push_batch, generation, stop_event, stopped
                        )
                        drain.start()
                        await drain.finish()
            finally:
                if started:
                    await scheduler.release.run(self._release_push, resources, generation)

    def _reserve_push_lease(self) -> float:
        return self._push.reserve(
            time.monotonic(), TRANSPORT_CONNECT_TIMEOUT_SECONDS + TRANSPORT_READ_TIMEOUT_SECONDS,
            self.camera.onvif.push_lease_seconds,
        )

    def _finish_push_request(
        self, generation: int, previous: float, error: BaseException | None = None,
    ) -> None:
        with self._lifecycle_lock:
            # Even an abandoned generation still owns its admission until
            # the SDK returns. A lost reply can leave a slot from *now*.
            if generation in (self._generation, self._push_owner_generation):
                self._push.finish(
                    time.monotonic(), previous, push_request_rejected(error), self.camera.onvif.push_lease_seconds,
                )

    def _renew_push(
        self, manager: Any, generation: int, stop_event: threading.Event,
        consumer: PushConsumer, expires: float,
    ):
        with self._lifecycle_lock:
            if generation != self._generation or stop_event.is_set() or time.monotonic() >= expires:
                raise NotStarted()
            self._reserve_push_lease()
            consumer.set_deadline(self._push.retry_after)
            self.renewal_attempts += 1
        response = manager.Renew(TerminationTime=f"PT{self.camera.onvif.push_lease_seconds}S")
        return response, (datetime.now(timezone.utc), time.monotonic())

    async def _serve_push(
        self, consumer: PushConsumer, manager: Any, generation: int, stop_event: threading.Event,
        scheduler: PushScheduler, stopped: asyncio.Event,
    ) -> None:
        # Dispatch and renewal proceed independently. A callback waiting for
        # downstream work cannot postpone even its own camera's renewal.
        delivery = OrderedDelivery(
            consumer, scheduler.dispatch, self._deliver_push_batch, generation, stop_event, stopped
        )
        delivery.start()
        try:
            await self._manage_push_lease(
                consumer, manager, generation, stop_event, scheduler, delivery.finished
            )
        finally:
            await delivery.finish()

    async def _manage_push_lease(
        self, consumer: PushConsumer, manager: Any, generation: int, stop_event: threading.Event,
        scheduler: PushScheduler, finished: asyncio.Event,
    ) -> None:
        attempts = 0
        reason = "unknown"
        expires = self._subscription_expires_monotonic
        consumer.set_deadline(self._push.retry_after)
        while not stop_event.is_set() and self._generation_matches(generation):
            now = time.monotonic()
            if finished.is_set():
                return
            if expires is None or now >= expires or attempts >= SUBSCRIPTION_RENEW_RETRY_ATTEMPTS:
                if self._push.retry_after > now:
                    self._push.uncertain = True
                    if await wait_until_signal(finished, self._push.retry_after - now):
                        return
                break
            if manager is None:
                if await wait_until_signal(finished, expires - now):
                    return
                reason = "lease_expired_no_manager"
                break
            if not self._subscription_renewal_due():
                delay = expires - time.monotonic() - self._renew_margin()
                if await wait_until_signal(finished, delay):
                    return
                continue
            if attempts:
                if await wait_until_signal(finished, min(expires - now, SUBSCRIPTION_RENEW_RETRY_SECONDS)):
                    return
                if time.monotonic() >= expires:
                    continue
            previous = self._push.retry_after
            attempts += 1
            error = None
            try:
                result = await scheduler.renew.run(
                    self._renew_push, manager, generation, stop_event, consumer, expires,
                    cancel=finished, timeout=max(0.0, expires - time.monotonic()),
                )
            except NotStarted:
                # No Renew was sent. Keep only a previous ambiguous lease.
                with self._lifecycle_lock:
                    if generation == self._generation and not stop_event.is_set() and not finished.is_set():
                        self.renewal_not_started += 1
                        reason = "renewal_not_started"
                attempts = SUBSCRIPTION_RENEW_RETRY_ATTEMPTS
                continue
            except Exception as exc:
                error = exc
            self._finish_push_request(generation, previous, error)
            with self._lifecycle_lock:
                if generation != self._generation or stop_event.is_set():
                    if error is None:
                        response, received_at = result
                        self._preserve_push_grant(generation, response, received_at[1], renew=True)
                    return
                try:
                    if error is not None:
                        raise error
                    response, received_at = result
                    self._record_renewal(response, received_at=received_at)
                except Exception as exc:
                    if error is None:
                        self._subscription_expires_monotonic = expires
                        self._push.granted_seconds = None
                        attempts = SUBSCRIPTION_RENEW_RETRY_ATTEMPTS
                    self._report_renewal_failure(exc, invalid_response=error is None)
                    reason = "renewal_failed"
                else:
                    reason = "unknown"
                    expires = self._subscription_expires_monotonic
                    attempts = 0
                consumer.set_deadline(self._push.retry_after)
        # A failed attempt followed by a successful retry or an interrupted wait
        # does not explain a later replacement.
        with self._lifecycle_lock:
            if generation == self._generation and not stop_event.is_set() and not finished.is_set():
                self._push.replacement_reason = reason

    def _deliver_push_batch(
        self, notices: list[_RawOnvifNotification], generation: int, stop_event: threading.Event,
    ) -> None:
        outcome = "discarded_stopped"
        try:
            with self._lifecycle_lock:
                if stop_event.is_set() or generation != self._generation:
                    return
                receipt = notices[0].receipt if notices else None
                self._push.last_delivery = receipt[1] if receipt else time.monotonic()
            outcome = "discarded_error"
            self._dispatch_notifications(self._notification_inputs([], notices), generation, stop_event)
            retired = stop_event.is_set() or not self._generation_matches(generation)
            outcome = "discarded_stopped" if retired else "filtered"
        finally:
            # Only unclaimed notices remain here. Parked callbacks retain
            # their reservations through replay, expiry and worker changes.
            for notice in notices:
                self.handoff.flow.finish(notice.admission, outcome, unclaimed=True)

    def _dispatch_notifications(
        self,
        notification_inputs: list[tuple[Any | None, _RawOnvifNotification | None]],
        generation: int,
        stop_event: threading.Event,
    ) -> int:
        delivered = 0
        for notification, raw_notification in notification_inputs:
            # A stopped or retired worker delivers nothing more.
            if stop_event.is_set() or not self._generation_matches(generation):
                return delivered
            event = self.normalize_event(
                self.camera.id, self.camera.onvif.transport, generation, notification, raw_notification
            )
            topic, message = event.notice.topic, event.notice.message_xml
            event_at = event.camera_timestamp
            stamped = (
                getattr(notification, "UtcTime", None) is not None
                or UTC_TIME_ATTRIBUTE.search(message) is not None
            )
            # Normalization may outlive the worker. Fence reads, writes and
            # invalidation together so it cannot alter its successor's cache.
            with self._lifecycle_lock:
                if stop_event.is_set() or generation != self._generation:
                    return delivered
                repeated = self._is_repeated_notification_locked(topic, message, stamped)
            if repeated:
                self.duplicate_notifications += 1
                self.handoff.flow.finish(event.notice.admission, "filtered")
                continue
            delivered += 1
            received_at = event.received_at
            self.notifications_received += 1
            self.last_event_at = received_at.isoformat()
            self.last_camera_event_at = event_at.isoformat() if event_at else ""
            self.last_topic = topic
            LOGGER.debug("ONVIF event %s: %s", topic, message[:300])
            motion_state = self._motion_event_state(topic, message, event.notice)
            field = None
            if event.notice.normalized_topic == FIELD_DETECTOR_TOPIC and motion_state is not None:
                category = reported_notice_category(topic, message, event.notice.simple_items)
                with self._lifecycle_lock:
                    if stop_event.is_set() or generation != self._generation:
                        return delivered
                    field = self._field_occupancy.observe(
                        event.notice, motion_state, event.received_monotonic, category,
                    )
            # None: not a configured doorbell topic. Only notices
            # that are not motion are examined.
            doorbell_pressed = (
                self._evaluate_doorbell(
                    topic,
                    message,
                    raw_notification.simple_items
                    if raw_notification is not None
                    else None,
                    generation=generation,
                    stop_event=stop_event,
                )
                if motion_state is None
                else None
            )
            # Classification can overlap retirement. Leave interrupted Push
            # tickets unclaimed for the batch's stopped disposition.
            if stop_event.is_set() or not self._generation_matches(generation):
                return delivered
            try:
                ONVIF_INSPECTOR.record(
                    camera_id=event.camera_id,
                    topic=topic,
                    normalized_topic=event.notice.normalized_topic,
                    active=motion_state,
                    simple_items=event.notice.simple_items,
                    message_xml=message,
                    received_at=received_at,
                    event_at=event_at,
                    doorbell_press=doorbell_pressed,
                    field=field,
                )
            except Exception:
                LOGGER.debug(
                    "ONVIF inspector observer failed for %s",
                    self.camera.id,
                    exc_info=True,
                )
            if motion_state is True:
                self.motion_events_received += 1
                self.last_motion_event_at = received_at.isoformat()
                try:
                    self.handoff.deliver(
                        self, stop_event, received_at, "on_motion",
                        topic[:1024],
                        message[:MAX_EVENT_MESSAGE_CHARACTERS],
                        event_at,
                        active=True, admission=event.notice.admission,
                    )
                except Exception:
                    self.callback_errors += 1
                    LOGGER.exception(
                        "ONVIF motion callback failed for %s",
                        self.camera.id,
                    )
            elif motion_state is False:
                # This object left, but the motion callback is camera-wide.
                # Do not end motion while another field object is still inside.
                if field is not None and field.occupied:
                    self.handoff.flow.finish(event.notice.admission, "filtered")
                    continue
                self.inactive_motion_events += 1
                try:
                    self.handoff.deliver(
                        self, stop_event, received_at, "on_motion",
                        topic[:1024],
                        message[:MAX_EVENT_MESSAGE_CHARACTERS],
                        event_at,
                        active=False, admission=event.notice.admission,
                    )
                except Exception:
                    self.callback_errors += 1
                    LOGGER.exception(
                        "ONVIF motion-end callback failed for %s",
                        self.camera.id,
                    )
            elif doorbell_pressed is not None:
                if not doorbell_pressed or self.on_doorbell is None:
                    self.handoff.flow.finish(event.notice.admission, "filtered")
                if doorbell_pressed:
                    self._deliver_doorbell_press(
                        topic, message, event_at, received_at, stop_event, event.received_monotonic,
                        event.notice.admission,
                    )
            else:
                self.handoff.flow.finish(event.notice.admission, "filtered")
                self.unrecognized_notifications += 1
                self._record_unknown_notification(
                    topic,
                    message,
                    received_at,
                )
        return delivered

    def _open_events(
        self, ONVIFCamera: Any, Transport: Any, SqliteCache: Any,
        generation: int, stop_event: threading.Event,
    ) -> tuple[Any, Any]:
        self._close_transport(generation)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self._cache_dir / f"onvif-zeep-{self.camera.id}.sqlite3"
        transport = Transport(
            cache=SqliteCache(path=str(cache_path)),
            timeout=TRANSPORT_TIMEOUT,
            operation_timeout=TRANSPORT_TIMEOUT,
            session=CancellableSession(
                pin_host=self.camera.onvif.host if self.camera.onvif.transport == "push" else None,
            ),
        )
        if self.camera.onvif.transport == "push":
            # Never redirect an authenticated event request or a callback URL.
            transport.session.max_redirects = 0
        with self._lifecycle_lock:
            if generation != self._generation or stop_event.is_set():
                self._cancel_session(transport)
                raise RuntimeError("ONVIF subscription generation stopped")
            self._transport = transport
            self._transport_generation = generation
            self._subscription_manager = None
            self._subscription_generation = None
        camera = ONVIFCamera(
            self.camera.onvif.host,
            self.camera.onvif.port,
            self.camera.onvif.username,
            self.camera.onvif.password,
            transport=transport,
        )
        return camera, camera.create_events_service()

    def _adopt_manager(self, generation: int, manager: Any) -> bool:
        with self._lifecycle_lock:
            adopted = generation == self._generation
            if adopted:
                self._subscription_manager = manager
                self._subscription_generation = generation
        if not adopted:
            # A retired worker's late subscription: release it on the
            # camera rather than leave it until it expires.
            self._release_detached_resources(manager, None, generation)
        return adopted

    def _subscribe(
        self,
        ONVIFCamera: Any,
        Transport: Any,
        SqliteCache: Any,
        *,
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> Any:
        generation = self._generation if generation is None else generation
        stop_event = self._stop if stop_event is None else stop_event
        camera, events_service = self._open_events(
            ONVIFCamera, Transport, SqliteCache, generation, stop_event
        )
        subscription = events_service.CreatePullPointSubscription(
            {"InitialTerminationTime": SUBSCRIPTION_DURATION}
        )
        address = self._subscription_address(subscription)
        if not address:
            raise RuntimeError("ONVIF subscription did not return a PullPoint address")
        camera.xaddrs[PULLPOINT_NAMESPACE] = address
        if self._generation_matches(generation):
            self._record_subscription_times(subscription)
        adopted = True
        try:
            events_service.zeep_client.plugins.append(_SubscriptionManagerAddressing())
            manager = events_service.zeep_client.create_service(
                SUBSCRIPTION_MANAGER_BINDING,
                address,
            )
            adopted = self._adopt_manager(generation, manager)
        except Exception:
            LOGGER.debug(
                "ONVIF subscription manager unavailable for %s",
                self.camera.id,
                exc_info=True,
            )
        if not adopted or stop_event.is_set() or not self._generation_matches(generation):
            # Retired meanwhile: do not install a capture the next worker uses.
            raise RuntimeError("ONVIF subscription generation stopped")
        pullpoint = camera.create_pullpoint_service()
        self._enable_pullmessages_capture(pullpoint)
        if stop_event.is_set() or not self._generation_matches(generation):
            self._unsubscribe(generation)
            self._close_transport(generation)
            raise RuntimeError("ONVIF subscription generation stopped")
        return pullpoint

    @staticmethod
    def _subscription_address(subscription: Any) -> str:
        reference = getattr(subscription, "SubscriptionReference", None)
        address = getattr(reference, "Address", None)
        if isinstance(address, str):
            return address.strip()
        return str(
            getattr(address, "_value_1", "")
            or getattr(address, "value", "")
            or ""
        ).strip()

    def _record_subscription_times(
        self,
        response: Any,
        *,
        received_at: tuple[datetime, float] | None = None,
        renewal: bool = False,
    ) -> None:
        current = self._parse_event_time(getattr(response, "CurrentTime", None))
        termination = self._parse_event_time(getattr(response, "TerminationTime", None))
        now, monotonic_now = received_at or (datetime.now(timezone.utc), time.monotonic())
        push = self.camera.onvif.transport == "push"
        if renewal and termination is None:
            raise RuntimeError("ONVIF renewal did not return subscription times")

        # Compare a Push extension with the old grant before publishing any
        # part of the new one. A retiring listener uses the same decision.
        if termination is None:
            lifetime = None
        elif push:
            lifetime = self._push_lifetime(termination, current, monotonic_now, renew=renewal)
        elif current is not None:
            lifetime = max(0.0, (termination - current).total_seconds())
        else:
            # PullPoint can report the same deadline on many consecutive pulls.
            # Without CurrentTime, use the known offset or estimate it once.
            camera_now = now + timedelta(seconds=self._camera_clock_offset_seconds or 0.0)
            lifetime = (termination - camera_now).total_seconds()
            if not 0.0 < lifetime <= SUBSCRIPTION_DURATION_SECONDS:
                if (
                    not renewal
                    and termination == self._assumed_lifetime_termination
                    and self._subscription_expires_monotonic is not None
                ):
                    return
                self._assumed_lifetime_termination = termination
                lifetime = SUBSCRIPTION_DURATION_SECONDS

        if push:
            # Only paired timestamps establish the camera's granted lifetime.
            self._push.granted_seconds = lifetime if current is not None and lifetime else None
        if current is not None:
            self.subscription_current_time = current.isoformat()
            self._camera_clock_offset_seconds = (current - now).total_seconds()
        if termination is not None:
            self.subscription_termination_time = termination.isoformat()
        if lifetime is not None:
            self.subscription_lifetime_seconds = lifetime
            self._subscription_expires_monotonic = monotonic_now + lifetime
            if renewal:
                self._subscription_granted_lifetime_seconds = lifetime
                if push:
                    self._push.retry_after = self._subscription_expires_monotonic
            else:
                self._subscription_granted_lifetime_seconds = max(
                    lifetime, self._subscription_granted_lifetime_seconds or 0.0,
                )

    def _subscription_renewal_due(self) -> bool:
        if self._subscription_expires_monotonic is None:
            return False
        remaining = max(0.0, self._subscription_expires_monotonic - time.monotonic())
        self.subscription_lifetime_seconds = remaining
        return self._subscription_granted_lifetime_seconds is not None and remaining <= self._renew_margin()

    def _renew_margin(self) -> float:
        granted = self._subscription_granted_lifetime_seconds or 0.0
        margin = min(
            SUBSCRIPTION_RENEW_MAX_MARGIN_SECONDS,
            max(SUBSCRIPTION_RENEW_MIN_MARGIN_SECONDS, granted * 0.2),
        )
        if self.camera.onvif.transport == "push":
            margin = min(margin, granted * 0.5)
        return margin

    def _is_repeated_notification_locked(
        self, topic: str, message: str, stamped: bool
    ) -> bool:
        """True for a re-sent copy of the last message delivered on ``topic``.

        Only the newest message is compared, so a quick true, false, true is
        three events even within one second. Only messages carrying the
        camera's UtcTime are compared: without it, identical payloads can be
        distinct events (a repeated button press).
        """
        if not stamped:
            # An unstamped notice breaks the sequence on this topic. The
            # next stamped start may reuse the time of the previous start.
            self._last_delivered.pop(topic, None)
            return False
        now = _monotonic()
        last = self._last_delivered.get(topic)
        if (
            last is not None
            and last[0] == message
            and now - last[1] <= NOTIFICATION_REPEAT_WINDOW_SECONDS
        ):
            return True
        if topic not in self._last_delivered and len(
            self._last_delivered
        ) >= NOTIFICATION_REPEAT_MAX_TOPICS:
            self._last_delivered = {}
        self._last_delivered[topic] = (message, now)
        return False

    def _has_subscription_manager(self, generation: int) -> bool:
        with self._lifecycle_lock:
            return (
                self._subscription_manager is not None
                and self._subscription_generation in {None, generation}
            )

    def _renew_subscription(
        self,
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        generation = self._generation if generation is None else generation
        stop_event = self._stop if stop_event is None else stop_event
        with self._lifecycle_lock:
            manager = (
                self._subscription_manager
                if self._subscription_generation in {None, generation}
                else None
            )
        if manager is None:
            return False
        if stop_event.is_set() or not self._generation_matches(generation):
            return False
        self.renewal_attempts += 1
        try:
            # The subscription manager is a raw Zeep service, not the
            # python-onvif wrapper used by the event and pull-point services.
            # Raw Zeep operations require keyword arguments here; a positional
            # dict would be serialized as the literal TerminationTime value.
            response = manager.Renew(TerminationTime=SUBSCRIPTION_DURATION)
            if stop_event.is_set() or not self._generation_matches(generation):
                return False
            self._record_renewal(response)
            return True
        except Exception as exc:
            if stop_event.is_set() or not self._generation_matches(generation):
                return False
            self._report_renewal_failure(exc)
            return False

    def _preserve_push_grant(
        self, generation: int, response: Any, received: float, *, renew: bool,
    ) -> None:
        """Under the lifecycle lock, update only the handoff deadline."""
        if generation not in (self._generation, self._push_owner_generation):
            return
        try:
            end = self._parse_event_time(getattr(response, "TerminationTime", None))
            current = self._parse_event_time(getattr(response, "CurrentTime", None))
            if end is None:
                return
            remaining = self._push_lifetime(end, current, received, renew=renew)
        except (RuntimeError, ValueError, OverflowError, TypeError):
            return  # Preserve the ambiguous request guard.
        if remaining is not None and remaining >= 2:
            self._push.retry_after = received + remaining

    def _push_lifetime(
        self, end: datetime, current: datetime | None, received: float, *, renew: bool,
    ) -> float | None:
        """Use the same grant evidence during operation and handoff."""
        if not renew:
            # Without a paired clock, retain the original reservation.
            return None if current is None else max(0.0, (end - current).total_seconds())
        prior_end = self._parse_event_time(self.subscription_termination_time)
        prior_deadline = self._subscription_expires_monotonic
        if current is None:
            # Optional CurrentTime. Translate only the change in camera
            # deadline, never substitute a full request for a stale reply.
            if prior_end is None or prior_deadline is None:
                raise RuntimeError("Push renewal has no clock reference")
            remaining = prior_deadline + (end - prior_end).total_seconds() - received
            if remaining > self.camera.onvif.push_lease_seconds + 1:
                raise RuntimeError("Push renewal clock is uncertain")
        else:
            remaining = (end - current).total_seconds()
        # Absolute time can move backwards when the device resyncs.
        # Accept an earlier end only with paired evidence of that jump.
        prior_current = self._parse_event_time(self.subscription_current_time)
        clock_regressed = (
            current is not None and prior_current is not None
            and self._push.granted_seconds is not None and current < prior_current
        )
        stale = prior_end is not None and (end == prior_end or (end < prior_end and not clock_regressed))
        if remaining < 2 or stale or (
            prior_deadline is not None and received + remaining <= prior_deadline + 0.5
        ):
            raise RuntimeError("Push renewal did not advance the lease")
        return remaining

    def _record_renewal(
        self, response: Any, *, received_at: tuple[datetime, float] | None = None,
    ) -> None:
        self._record_subscription_times(response, received_at=received_at, renewal=True)
        self.renewals += 1
        self.last_renewed_at = datetime.now(timezone.utc).isoformat()
        self.last_error = ""

    def _report_renewal_failure(self, exc: Exception, *, invalid_response: bool = False) -> None:
        # Never copy SOAP faults, callback addresses or camera-provided text.
        names = {cls.__name__ for cls in type(exc).__mro__}
        if invalid_response:
            reason = "invalid_response"
        elif "Fault" in names:
            reason = "soap_fault"
        elif names & {"Timeout", "TimeoutError"}:
            reason = "timeout"
        elif "ConnectionError" in names:
            reason = "connection"
        else:
            reason = "renew_failed"
        self.last_renewal_error_at = datetime.now(timezone.utc).isoformat()
        self.last_renewal_error_reason = reason
        self.renewal_errors += 1
        self.last_error = f"renewal failed; re-subscribing: {self._error_text(exc)[:200]}"
        LOGGER.warning(
            "failed to renew ONVIF subscription for %s: %s",
            self.camera.id,
            self._error_text(exc),
        )

    def _renew_subscription_with_retries(
        self,
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        generation = self._generation if generation is None else generation
        stop_event = self._stop if stop_event is None else stop_event
        for attempt in range(SUBSCRIPTION_RENEW_RETRY_ATTEMPTS):
            if stop_event.is_set() or not self._generation_matches(generation):
                return False
            if self._renew_subscription(generation, stop_event):
                return True
            if stop_event.is_set() or not self._generation_matches(generation):
                return False
            if attempt + 1 >= SUBSCRIPTION_RENEW_RETRY_ATTEMPTS:
                break
            if stop_event.wait(SUBSCRIPTION_RENEW_RETRY_SECONDS):
                return False
        return False

    def _detach_subscription_resources(
        self, generation: int | None = None
    ) -> tuple[Any, Any]:
        with self._lifecycle_lock:
            return self._detach_subscription_resources_locked(generation)

    def _detach_subscription_resources_locked(
        self, generation: int | None = None
    ) -> tuple[Any, Any]:
        manager = (
            self._subscription_manager
            if generation is None
            or self._subscription_generation in {None, generation}
            else None
        )
        transport = (
            self._transport
            if generation is None
            or self._transport_generation in {None, generation}
            else None
        )
        if manager is not None:
            self._subscription_manager = None
            self._subscription_generation = None
        if transport is not None:
            self._transport = None
            self._transport_generation = None
        return manager, transport

    @staticmethod
    def _send_unsubscribe(manager: Any) -> None:
        """Unsubscribe, shielded from the early connect abort of a stop."""
        transport = getattr(getattr(manager, "_client", None), "transport", None)
        session = getattr(transport, "session", None)
        if isinstance(session, CancellableSession):
            with session.registry.protected():
                manager.Unsubscribe()
        else:
            manager.Unsubscribe()

    def _release_detached_resources(
        self, manager: Any, transport: Any, generation: int | None = None,
    ) -> None:
        if manager is not None:
            try:
                self._send_unsubscribe(manager)
                if generation is not None:
                    with self._lifecycle_lock:
                        if self._push_owner_generation == generation:
                            self._push.retry_after = 0.0
                LOGGER.info("released ONVIF subscription for %s", self.camera.id)
            except Exception:
                LOGGER.debug(
                    "failed to release ONVIF subscription for %s",
                    self.camera.id,
                    exc_info=self.camera.onvif.transport != "push",
                )
        if transport is not None:
            self._cancel_session(transport)

    def _cancel_session(self, transport: Any) -> None:
        """Interrupt the transport's in-flight calls and refuse new ones."""
        session = getattr(transport, "session", None)
        try:
            if isinstance(session, CancellableSession):
                session.cancel()
            elif session is not None:
                session.close()
        except Exception:
            LOGGER.debug(
                "failed to close ONVIF transport for %s",
                self.camera.id,
                exc_info=True,
            )

    def _overlap_resubscribe(
        self,
        ONVIFCamera: Any,
        Transport: Any,
        SqliteCache: Any,
        *,
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> Any | None:
        """Create a replacement PullPoint before tearing down the old one."""
        generation = self._generation if generation is None else generation
        stop_event = self._stop if stop_event is None else stop_event
        if stop_event.is_set() or not self._generation_matches(generation):
            return None
        old_manager, old_transport = self._detach_subscription_resources(generation)
        try:
            pullpoint = self._subscribe(
                ONVIFCamera,
                Transport,
                SqliteCache,
                generation=generation,
                stop_event=stop_event,
            )
        except Exception as exc:
            self._release_replaced(generation, old_manager, old_transport)
            if stop_event.is_set() or not self._generation_matches(generation):
                return None
            self.last_error = (
                f"overlap resubscribe failed: {self._error_text(exc)[:200]}"
            )
            LOGGER.warning(
                "overlap ONVIF resubscribe failed for %s: %s",
                self.camera.id,
                self._error_text(exc),
            )
            return None
        self._release_replaced(generation, old_manager, old_transport)
        if stop_event.is_set() or not self._generation_matches(generation):
            return None
        self._record_connection(generation, "pull_overlap")
        self.last_error = ""
        self.resubscriptions += 1
        return pullpoint

    def _release_replaced(self, generation: int, manager: Any, transport: Any) -> None:
        """Release a replaced subscription where a stop can interrupt it."""
        with self._lifecycle_lock:
            self._releasing_transports[generation] = transport
        try:
            self._release_detached_resources(manager, transport)
        finally:
            with self._lifecycle_lock:
                if self._releasing_transports.get(generation) is transport:
                    del self._releasing_transports[generation]

    def _unsubscribe(self, generation: int | None = None) -> None:
        with self._lifecycle_lock:
            if (
                generation is not None
                and self._subscription_generation not in {None, generation}
            ):
                return
            manager = self._subscription_manager
            self._subscription_manager = None
            self._subscription_generation = None
        if manager is None:
            return
        try:
            self._send_unsubscribe(manager)
            if self.camera.onvif.transport == "push":
                with self._lifecycle_lock:
                    if generation in {None, self._generation, self._push_owner_generation}:
                        self._push.retry_after = 0.0
            LOGGER.info("released ONVIF subscription for %s", self.camera.id)
        except Exception:
            LOGGER.debug(
                "failed to release ONVIF subscription for %s",
                self.camera.id,
                exc_info=self.camera.onvif.transport != "push",
            )

    def _close_transport(self, generation: int | None = None) -> None:
        with self._lifecycle_lock:
            if (
                generation is not None
                and self._transport_generation not in {None, generation}
            ):
                return
            transport = self._transport
            self._transport = None
            self._transport_generation = None
        if transport is None:
            return
        self._cancel_session(transport)

    def _generation_matches(self, generation: int) -> bool:
        with self._lifecycle_lock:
            return generation == self._generation

    def record_ema_observation(
        self,
        matched_onvif: bool,
        observed_at: datetime | float | None = None,
        *,
        episode_id: str | None = None,
    ) -> bool:
        """Return True only for the first camera match of a qualified EMA episode.

        Retain the original observation time when ONVIF arrives second. Calls
        without an ID are independent samples. Agreement is diagnostic only.
        """
        if isinstance(observed_at, datetime):
            observed = observed_at
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=timezone.utc)
            observed = observed.astimezone(timezone.utc)
        elif isinstance(observed_at, (int, float)):
            observed = datetime.fromtimestamp(float(observed_at), timezone.utc)
        else:
            observed = datetime.now(timezone.utc)
        value = observed.isoformat()
        with self._effectiveness_lock:
            history = self._ema_observations
            key = episode_id if episode_id is not None else self.ema_qualified_observations
            previous = history.get(key)
            if previous is not None:
                if previous.matched or not matched_onvif:
                    return False
                previous.matched = True
                self.ema_without_onvif -= 1
                self.ema_onvif_matches += 1
                self.last_ema_onvif_match_at = next(
                    item.observed_at for item in reversed(history.values()) if item.matched
                )
                self.last_ema_without_onvif_at = next(
                    (item.observed_at for item in reversed(history.values()) if not item.matched),
                    self._last_evicted_miss_at,
                )
                return True

            history[key] = _EmaObservation(time.monotonic(), value, matched_onvif)
            if len(history) > EFFECTIVENESS_OBSERVATION_LIMIT:
                _, oldest = history.popitem(last=False)
                if not oldest.matched:
                    self._last_evicted_miss_at = oldest.observed_at
            self.ema_qualified_observations += 1
            self.last_ema_observation_at = value
            if matched_onvif:
                self.ema_onvif_matches += 1
                self.last_ema_onvif_match_at = value
            else:
                self.ema_without_onvif += 1
                self.last_ema_without_onvif_at = value
            return matched_onvif

    def effectiveness_snapshot(self) -> dict[str, Any]:
        with self._effectiveness_lock:
            # Keep IDs in bounded history after expiry so duplicate observations
            # cannot renew the diagnostic window for a long-running episode.
            cutoff = time.monotonic() - EFFECTIVENESS_WINDOW_SECONDS
            observations = matches = 0
            for item in reversed(self._ema_observations.values()):
                if item.recorded_monotonic < cutoff:
                    break
                observations += 1
                matches += item.matched
            mismatches = observations - matches
            match_rate = matches / observations if observations else None
            recognized = self.motion_events_received + self.inactive_motion_events
            recognition_rate = (
                recognized / self.notifications_received
                if self.notifications_received
                else None
            )
            active_motion_rate = (
                self.motion_events_received / recognized if recognized else None
            )
            connected = self.connected
            degraded = bool(
                self.camera.onvif.enabled
                and connected
                and observations >= EFFECTIVENESS_MINIMUM_OBSERVATIONS
                and mismatches / observations
                >= EFFECTIVENESS_DEGRADED_MISMATCH_RATIO
            )
            if not self.camera.onvif.enabled:
                status = "disabled"
            elif not connected:
                status = "transport_unavailable"
            elif observations < EFFECTIVENESS_MINIMUM_OBSERVATIONS:
                status = "insufficient_data"
            elif degraded:
                status = "degraded"
            else:
                status = "effective"
            return {
                "signal_effectiveness_status": status,
                "signal_degraded": degraded,
                "recognized_notifications": recognized,
                "notification_recognition_rate": (
                    round(recognition_rate, 4) if recognition_rate is not None else None
                ),
                "active_motion_rate": (
                    round(active_motion_rate, 4) if active_motion_rate is not None else None
                ),
                "ema_qualified_observations": self.ema_qualified_observations,
                "ema_onvif_matches": self.ema_onvif_matches,
                "ema_without_onvif": self.ema_without_onvif,
                "ema_window_observations": observations,
                "ema_window_onvif_matches": matches,
                "ema_window_without_onvif": mismatches,
                "ema_window_match_rate": (
                    round(match_rate, 4) if match_rate is not None else None
                ),
                "effectiveness_window_seconds": EFFECTIVENESS_WINDOW_SECONDS,
                "last_ema_observation_at": self.last_ema_observation_at,
                "last_ema_onvif_match_at": self.last_ema_onvif_match_at,
                "last_ema_without_onvif_at": self.last_ema_without_onvif_at,
                "unknown_notification_samples": list(
                    self._unknown_notification_samples
                ),
            }

    def _record_unknown_notification(
        self,
        topic: str,
        message: str,
        received_at: datetime,
    ) -> None:
        redacted_message = redact_secret_text(message)
        encoded = redacted_message.encode("utf-8", errors="replace")
        sample = {
            "at": received_at.isoformat(),
            "topic": redact_secret_text(topic)[:256],
            "message_characters": len(message),
            "message_fingerprint": hashlib.sha256(encoded).hexdigest()[:16],
        }
        with self._effectiveness_lock:
            self._unknown_notification_samples.append(sample)


    @staticmethod
    def _is_unreachable_error(exc: Exception) -> bool:
        """The endpoint refused or never answered a connection (not a SOAP fault)."""
        text = f"{type(exc).__name__} {exc}".lower()
        current: BaseException | None = exc
        for _ in range(8):
            if current is None:
                break
            text += " " + " ".join(item.__name__.lower() for item in type(current).__mro__)
            current = current.__cause__ or current.__context__
        return any(word in text for word in UNREACHABLE_WORDS)

    @classmethod
    def _is_dropped_connection_error(cls, exc: Exception) -> bool:
        """The camera closed or reset an established pull connection.

        Not a SOAP fault (the subscription may be gone: resubscribe) and not
        an endpoint that refuses connections (handled as unreachable).
        python-onvif wraps the transport error in ONVIFError as __context__.
        """
        if cls._is_unreachable_error(exc):
            return False
        text = f"{type(exc).__name__} {exc}".lower()
        current: BaseException | None = exc
        for _ in range(8):
            if current is None:
                break
            names = [item.__name__.lower() for item in type(current).__mro__]
            if "fault" in names:
                return False
            text += f" {' '.join(names)} {current}".lower()
            current = current.__cause__ or current.__context__
        return any(word in text for word in DROPPED_CONNECTION_WORDS)

    def _log_dropped_poll(self, drops: int, error_text: str) -> None:
        """One WARNING per camera per interval; each retry is DEBUG."""
        now = _monotonic()
        self._drops_since_log += 1
        if (
            self._drop_log_at is not None
            and now - self._drop_log_at < POLL_DROP_LOG_INTERVAL_SECONDS
        ):
            LOGGER.debug(
                "ONVIF pull connection dropped by %s; retry %s on the same subscription: %s",
                self.camera.id,
                drops,
                error_text[:200],
            )
            return
        LOGGER.warning(
            "ONVIF camera %s dropped %s event pull connection(s) since the last report; "
            "retrying on the same subscription (%s drop streaks recovered so far): %s",
            self.camera.id,
            self._drops_since_log,
            self.poll_drops_recovered,
            error_text[:200],
        )
        self._drop_log_at = now
        self._drops_since_log = 0

    def _is_timeout_error(self, exc: Exception) -> bool:
        text = str(exc).lower()
        exception_types = " ".join(
            item.__name__.lower() for item in type(exc).__mro__
        )
        return "timeout" in exception_types or any(word in text for word in TIMEOUT_WORDS)

    def _error_text(self, exc: Exception) -> str:
        if self.camera.onvif.transport == "push":
            # SOAP faults may echo the listener capability or manager EPR.
            if isinstance(exc, PushSubscribeError):
                return f"Push {exc}"
            return f"Push {type(exc).__name__}"
        detail = str(exc).strip() or repr(exc)
        return redact_secret_text(f"{type(exc).__name__}: {detail}")[:300]

    def _enable_pullmessages_capture(self, pullpoint: Any) -> None:
        plugins = getattr(getattr(pullpoint, "zeep_client", None), "plugins", None)
        if not isinstance(plugins, list):
            self._pullmessages_capture = None
            return
        capture = _PullMessagesResponseCapture()
        plugins.append(capture)
        # The worker reads the capture from its own pullpoint, never from
        # this shared slot, which a retired worker may still write.
        try:
            pullpoint._survng_pullmessages_capture = capture
        except AttributeError:
            pass
        self._pullmessages_capture = capture

    @staticmethod
    def _capture_of(pullpoint: Any) -> _PullMessagesResponseCapture | None:
        capture = getattr(pullpoint, "_survng_pullmessages_capture", None)
        return capture if isinstance(capture, _PullMessagesResponseCapture) else None

    @staticmethod
    def _raw_notification_motion_state(
        notification: _RawOnvifNotification,
    ) -> bool | None:
        if notification.normalized_topic == FIELD_DETECTOR_TOPIC:
            data = notification.data if notification.simple_items else None
            return field_detector_state(notification.message_xml, data)
        if notification.normalized_topic not in REOLINK_MOTION_TOPICS:
            return None
        state_values = [
            value
            for name, value in notification.simple_items
            if name in {"ismotion", "motion", "state"}
        ]
        if state_values:
            active = {"true", "1", "on", "active"}
            inactive = {"false", "0", "off", "inactive"}
            if any(value in active for value in state_values):
                return True
            if all(value in inactive for value in state_values):
                return False
        # Missing or ambiguous state is not a motion start.
        return None

    def _evaluate_doorbell(
        self,
        topic: str,
        message: str,
        simple_items: tuple[tuple[str, str], ...] | None = None,
        *,
        generation: int,
        stop_event: threading.Event,
    ) -> bool | None:
        """Track a configured doorbell topic: True for a new press.

        Returns None for any topic that is not a configured doorbell topic on a
        camera marked as a doorbell. The caller only passes notices that are
        not motion, so a doorbell setting can never take over a motion notice.
        """
        doorbell = getattr(self.camera, "doorbell", None)
        if doorbell is None or not doorbell.enabled:
            return None
        if not doorbell_topic_matches(topic, doorbell.topics):
            return None
        key = self._normalized_topic(topic)
        state = reported_notice_state(message, simple_items)
        # Classification can overlap a restart. Exchange state only for
        # the generation that received this notice, outside any parsing.
        with self._lifecycle_lock:
            if stop_event.is_set() or generation != self._generation:
                return False
            previous = self._doorbell_states.get(key)
            if state is not None:
                self._doorbell_states[key] = state
        pressed = doorbell_press(message, previous, simple_items)
        self.doorbell_notifications += 1
        return pressed

    def _deliver_doorbell_press(
        self,
        topic: str,
        message: str,
        event_at: datetime | None,
        received_at: datetime,
        stop_event: threading.Event,
        received_monotonic: float | None = None,
        admission: int | None = None,
    ) -> None:
        self.doorbell_presses += 1
        self.last_doorbell_press_at = received_at.isoformat()
        if self.on_doorbell is None:
            return
        try:
            self.handoff.deliver(
                self, stop_event, received_at, "on_doorbell",
                topic[:1024],
                message[:MAX_EVENT_MESSAGE_CHARACTERS],
                event_at,
                admission=admission,
                **({"received_monotonic": received_monotonic} if self.camera.onvif.transport == "push" else {}),
            )
        except Exception:
            self.callback_errors += 1
            LOGGER.exception(
                "ONVIF doorbell callback failed for %s", self.camera.id
            )

    def _motion_event_state(
        self, topic: str, message: str, raw: _RawOnvifNotification | None = None,
    ) -> bool | None:
        if raw is not None:
            state = self._raw_notification_motion_state(raw)
            if state is not None:
                return state
        elif normalize_motion_topic(topic) == FIELD_DETECTOR_TOPIC:
            state = field_detector_state(message)
            if state is not None:
                return state
        searchable = f"{topic} {message}".lower()
        if (
            semantic_motion_kind(topic) is None
            and active_camera_semantic_kind(topic, message) is None
            and not is_unclassified_detector_topic(topic)
            and not any(
            word in searchable for word in MOTION_WORDS
            )
        ):
            return None
        explicit_states: list[bool] = []
        containers = [
            *re.findall(r"<[^>]+>", searchable),
            *re.findall(r"\{[^{}]{0,500}\}", searchable),
        ]
        for container in containers:
            attributes = {
                name.lower(): value.lower()
                for name, value in re.findall(
                    r"['\"]?\b(name|value)['\"]?\s*[:=]\s*['\"]?([^,'\"}\s/>]+)",
                    container,
                    flags=re.IGNORECASE,
                )
            }
            if attributes.get("name") not in LISTENER_STATE_FIELDS:
                continue
            value = attributes.get("value", "")
            if value in {"true", "1", "on", "active"}:
                explicit_states.append(True)
            elif value in {"false", "0", "off", "inactive"}:
                explicit_states.append(False)
        if explicit_states:
            return any(explicit_states)
        explicit_false = (
            'name="ismotion" value="false"' in searchable
            or "name='ismotion' value='false'" in searchable
            or 'name="state" value="false"' in searchable
            or "name='state' value='false'" in searchable
        )
        explicit_true = (
            'name="ismotion" value="true"' in searchable
            or "name='ismotion' value='true'" in searchable
            or 'name="state" value="true"' in searchable
            or "name='state' value='true'" in searchable
        )
        if explicit_true:
            return True
        if explicit_false:
            return False
        # Semantic camera notices remain starts; bare topic/keyword matches and
        # unclassified detector topics without a state do not.
        if active_camera_semantic_kind(topic, message) is not None:
            return True
        return None

    def _is_motion_event(self, topic: str, message: str) -> bool:
        return self._motion_event_state(topic, message) is True
