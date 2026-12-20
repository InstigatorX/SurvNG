"""Whether an event's alert decision lets it notify. Pure: no SQL, no store.

One rule, used by the incident payload (which subjects are visible), the
manager (whether a notification is sent) and the subject repair (whether a
regrouping could let an event notify that could not before). See
docs/engineering/subject-association-gate-and-split.md, "Notification check".
"""
from __future__ import annotations

from collections.abc import Callable, Collection


def visible_decision(decision: dict, visible_ids: Collection[str]) -> dict:
    """The decision with only the subjects whose last observation is visible."""
    result = dict(decision)
    result["objects"] = [item for item in decision.get("objects", []) if item.get("observation_id") in visible_ids]
    if "live_superseded_objects" in decision:
        result["live_superseded_objects"] = [
            item for item in decision["live_superseded_objects"] if item.get("observation_id") in visible_ids]
    return result


def notifying_subjects(decision: dict) -> list[dict]:
    """The subjects that decide notifications.

    Outcomes only analysis requested after the fact reached are shown, never
    notified: the decision is judged as if that analysis had not run,
    including live legacy outcomes its explicit decisions superseded.
    """
    subjects = [subject for subject in decision.get("objects", []) if not subject.get("retrospective")]
    subjects.extend(decision.get("live_superseded_objects") or [])
    return subjects


def subjects_allow(subjects: list[dict], *, zone_enabled: Callable[[str], bool], fallback: bool) -> bool:
    """An eligible subject in an enabled zone (or in none) allows; with no subject at all, ``fallback`` decides."""
    for subject in subjects:
        zones = subject.get("zones") or []
        if subject.get("eligible") and (not zones or any(zone_enabled(zone) for zone in zones)):
            return True
    if subjects:
        return False
    return fallback


def may_raise(before: list[dict], after: list[dict]) -> bool:
    """Whether some camera configuration disallows ``before`` and allows ``after``.

    ``before`` is disallowed only when every eligible subject in it has
    zones, all switched off (or, with no subject, when the fallback is off).
    Switching off exactly those zones, with the fallback on, is the setting
    most favourable to ``after``.
    """
    eligible = [subject for subject in before if subject.get("eligible")]
    if any(not (subject.get("zones") or []) for subject in eligible):
        return False
    off = {zone for subject in eligible for zone in subject.get("zones") or []}
    if not after:
        return bool(before)
    return any(subject.get("eligible") and (not (subject.get("zones") or [])
                                            or any(zone not in off for zone in subject.get("zones") or []))
               for subject in after)
