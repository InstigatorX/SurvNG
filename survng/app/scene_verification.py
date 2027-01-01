"""Schedule confirmation attempts against the recorded evidence deadline."""

VERIFICATION_DEADLINE_SECONDS = 300.0
VERIFICATION_RETRY_SECONDS = 15.0
VERIFICATION_DECODE_SECONDS = 8.0
# Leave room to claim the final read and persist its decision.
FINAL_READ_MARGIN_SECONDS = 2.0


def next_verification_at(now: float, *, deadline: float | None = None,
                         decode_seconds: float = VERIFICATION_DECODE_SECONDS) -> float | None:
    """With a deadline, skip a read only if another full read can finish."""
    retry = now + VERIFICATION_RETRY_SECONDS
    if deadline is not None and retry + decode_seconds + FINAL_READ_MARGIN_SECONDS >= deadline:
        return None
    return retry
