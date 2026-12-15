"""Cancellation scope for evidence work on the security worker.

The synchronous pipeline crosses adapters shared with initial detection. A
context-local token keeps cancellation attached to this attempt, without
mutating those adapters or putting process-local callbacks in durable payloads.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable


class EvidenceWorkPreempted(Exception):
    """Cancel evidence work without treating it as a failed attempt."""


_stage_reporter: ContextVar[Callable[[str], None] | None] = ContextVar("evidence_stage_reporter", default=None)


_optional: ContextVar[bool] = ContextVar("evidence_optional", default=False)


_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar("evidence_cancelled", default=None)


_admission_expired: ContextVar[Callable[[], bool] | None] = ContextVar("inference_admission_expired", default=None)


# Diagnostic-only caller name for optional inference admitted on this context.
_inference_source: ContextVar[str] = ContextVar("inference_source", default="")


def report_evidence_stage(stage: str) -> None:
    callback = _stage_reporter.get()
    if callback is not None:
        callback(stage)


def optional_evidence_work_active() -> bool:
    return _optional.get()


def inference_source() -> str:
    return _inference_source.get()


@contextmanager
def attributed_inference(source: str):
    """Name the job behind optional inference for device-gate counters."""
    token = _inference_source.set(source)
    try:
        yield
    finally:
        _inference_source.reset(token)


def evidence_cancelled() -> bool:
    callback = _cancelled.get()
    return bool(callback and callback())


def evidence_wait_timeout(timeout: float) -> float:
    """Poll cancellation when scoped; unscoped admission is unchanged."""
    return min(timeout, 0.05) if _cancelled.get() is not None else timeout


def check_evidence_cancellation(*, after_reply: bool = False) -> None:
    expired = _admission_expired.get()
    if evidence_cancelled() or (not after_reply and expired is not None and expired()):
        raise EvidenceWorkPreempted()


@contextmanager
def cancellable_inference_wait(
    cancelled: Callable[[], bool], *, expired: Callable[[], bool] | None = None,
):
    """Stop stale work even after dispatch, but apply budgets only before send."""
    outer = _cancelled.get()
    outer_expired = _admission_expired.get()
    token = _cancelled.set(lambda: cancelled() or bool(outer and outer()))
    budget = _admission_expired.set(
        expired if outer_expired is None else lambda: outer_expired() or bool(expired and expired())
    )
    try:
        yield
    finally:
        _admission_expired.reset(budget)
        _cancelled.reset(token)


@contextmanager
def cancellable_evidence_work(
    cancelled: Callable[[], bool], *, optional: bool = True,
    stage_reporter: Callable[[str], None] | None = None,
    source: str = "",
):
    token = _cancelled.set(cancelled)
    optional_token = _optional.set(optional)
    stage_token = _stage_reporter.set(stage_reporter)
    source_token = _inference_source.set(source or _inference_source.get())
    try:
        check_evidence_cancellation()
        yield
        check_evidence_cancellation()
    finally:
        _cancelled.reset(token)
        _optional.reset(optional_token)
        _stage_reporter.reset(stage_token)
        _inference_source.reset(source_token)
