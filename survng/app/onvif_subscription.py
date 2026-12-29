"""Per-camera admission and delivery state, owned by the listener generation."""
from dataclasses import dataclass

PUSH_QUIET_SECONDS = 105


@dataclass(slots=True)
class PushLease:
    # Retry protection survives a stop even when delivery evidence is reset.
    retry_after: float = 0.0
    last_delivery: float | None = None
    uncertain: bool = False
    requested: int = 105
    next_request: int = 105
    auto_limit: int = 600
    skip_next: bool = False
    # Diagnostic facts only. No field here controls admission or lease timing.
    manager_decision: str | None = None
    granted_seconds: float | None = None
    replacement_reason: str = "unknown"

    def begin(self, duration: int | str) -> None:
        self.requested = self.next_request = 105 if duration == "auto" else int(duration)
        self.manager_decision = None
        self.granted_seconds = None

    def adapt(self) -> None:
        # A successful SOAP call cannot establish callback delivery. Only
        # probe a longer duration after both delivery and a paired extension.
        if self.granted_seconds is None or self.last_delivery is None:
            return
        if self.granted_seconds < self.requested - 1:
            self.auto_limit = min(self.auto_limit, 300 if self.granted_seconds >= 299 else 105)
        self.next_request = self.auto_limit

    def step_down(self) -> None:
        self.auto_limit = 300 if self.requested == 600 else 105
        self.next_request = self.auto_limit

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
