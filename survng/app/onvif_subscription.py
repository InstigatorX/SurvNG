"""Per-camera admission and delivery state, owned by the listener generation."""
import threading
from dataclasses import dataclass

PUSH_QUIET_SECONDS = 105


@dataclass(slots=True)
class PushLease:
    # Retry protection survives a stop even when delivery evidence is reset.
    retry_after: float = 0.0
    last_delivery: float | None = None
    uncertain: bool = False
    # Diagnostic facts only. No field here controls admission or lease timing.
    manager_decision: str | None = None
    granted_seconds: float | None = None
    replacement_reason: str = "unknown"

    def reset_delivery(self) -> None:
        self.last_delivery = None
        self.uncertain = False

    def reserve(self, now: float, request_budget: float, requested: int) -> float:
        previous = self.retry_after
        self.retry_after = max(previous, now + request_budget + requested)
        return previous

    def finish(self, now: float, previous: float, rejected: bool, requested: int) -> None:
        self.retry_after = previous if rejected else max(previous, now + requested)

    def delivery_state(self, now: float, expires: float | None, listening: bool) -> str:
        if not listening:
            return "down"
        if self.uncertain or expires is None or now >= expires:
            return "uncertain" if now < self.retry_after else "down"
        last = self.last_delivery
        if last is None:
            return "subscribed"
        return "quiet" if now - last >= PUSH_QUIET_SECONDS else "verified"


# A manager reload replaces the listener objects. A camera ID distinguishes
# channels on a shared NVR. Two ports on the same host may share one grant
# budget. Share only exclusion and delay, never authority to cancel a lease.
PushKey = tuple[str, str, int]


class PushAdmissions:
    """Process-local handoff of monotonic deadlines across listener objects.

    One generation owns the key until all in-flight SDK work and cleanup
    finish. Never hold the lock across I/O or retain a listener or its config.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: dict[tuple[str, str], object] = {}
        self._deadlines: dict[tuple[str, str], float] = {}

    def claim(self, key: PushKey, token: object, now: float) -> float | None:
        with self._lock:
            device = key[:2]
            if device in self._owners:
                return None
            for stale in [k for k, end in self._deadlines.items() if end <= now]:
                del self._deadlines[stale]
            self._owners[device] = token
            return self._deadlines.pop(device, 0.0)

    def release(self, key: PushKey, token: object, deadline: float, now: float) -> None:
        with self._lock:
            device = key[:2]
            if self._owners.get(device) is token:
                del self._owners[device]
                if deadline > now:
                    self._deadlines[device] = deadline
