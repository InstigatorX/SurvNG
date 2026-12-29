"""Per-camera admission and delivery state, owned by the listener generation."""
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
