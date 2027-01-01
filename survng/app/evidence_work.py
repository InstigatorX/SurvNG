"""Cancellation scope for evidence work on the security worker.

The synchronous pipeline crosses adapters shared with initial detection. A
context-local token keeps cancellation attached to this attempt, without
mutating those adapters or putting process-local callbacks in durable payloads.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable


class EvidenceWorkPreempted(Exception):
    """Cancel evidence work without treating it as a failed attempt."""


_stage_reporter: ContextVar[Callable[[str], None] | None] = ContextVar("evidence_stage_reporter", default=None)


_optional: ContextVar[bool] = ContextVar("evidence_optional", default=False)


_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar("evidence_cancelled", default=None)


# Diagnostic-only caller name for optional inference admitted on this context.
_inference_source: ContextVar[str] = ContextVar("inference_source", default="")


@dataclass
class AdmissionBudget:
    """Seconds this synchronous attempt can still spend waiting for capacity."""

    remaining: float
    # Release an expensive producer during sustained contention. Invoked
    # once on the caller's thread, outside the device lock.
    on_blocked: Callable[[], None] | None = None


_admission_budget: ContextVar[AdmissionBudget | None] = ContextVar("admission_budget", default=None)


def admission_budget() -> AdmissionBudget | None:
    return _admission_budget.get()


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


def evidence_cancellable() -> bool:
    return _cancelled.get() is not None


def evidence_wait_timeout(timeout: float) -> float:
    """Poll cancellation when scoped; unscoped admission is unchanged."""
    return min(timeout, 0.05) if evidence_cancellable() else timeout


def check_evidence_cancellation() -> None:
    if evidence_cancelled():
        raise EvidenceWorkPreempted()


@contextmanager
def cancellable_evidence_work(
    cancelled: Callable[[], bool], *, optional: bool = True,
    stage_reporter: Callable[[str], None] | None = None,
    source: str = "", admission_wait: float | None = None,
):
    token = _cancelled.set(cancelled)
    optional_token = _optional.set(optional)
    stage_token = _stage_reporter.set(stage_reporter)
    source_token = _inference_source.set(source or _inference_source.get())
    budget_token = _admission_budget.set(
        AdmissionBudget(max(0.0, admission_wait)) if admission_wait is not None else admission_budget()
    )
    try:
        check_evidence_cancellation()
        yield
        check_evidence_cancellation()
    finally:
        _admission_budget.reset(budget_token)
        _cancelled.reset(token)
        _optional.reset(optional_token)
        _stage_reporter.reset(stage_token)
        _inference_source.reset(source_token)
