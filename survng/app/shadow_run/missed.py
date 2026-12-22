"""Why the shadow run made no incident where today's system made one.

Pure: it reads what the shadow run recorded on one camera around today's
incident window (triggers, gaps, sweeps, looks) and chooses one line, in
this order:

1. no trigger or sweep reached the shadow run (and nothing was looked at);
2. the shadow run could not look (a could-not-look gap, and no counted look);
3. its looks saw nothing in zone at or above floor_confidence;
4. a weak opening was refused at a place that never had a strong detection;
5. what it saw was at a staying spot (scenery) or a parked place;
6. what it saw did not move (activity, not presence);
7. only the zoomed (crop) pass saw it, with no normal pass to back it up;
8. otherwise, the opening rules were not met.
"""

from __future__ import annotations

from typing import Any

from .settings import ShadowSettings

NO_INPUT = "no_input"
COULD_NOT_LOOK = "could_not_look"
NOTHING_SEEN = "nothing_seen"
WEAK_REFUSED = "weak_refused"
AT_SPOT = "at_spot"
STILL = "still"
ZOOMED_ONLY = "zoomed_only"
RULES_NOT_MET = "rules_not_met"

REASON_TEXT = {
    NO_INPUT: "No trigger or sweep reached the shadow run on this camera then, so it did not look.",
    COULD_NOT_LOOK: "The shadow run could not look ({reason}).",
    NOTHING_SEEN: "The shadow run's looks saw nothing in zone at or above {floor:.2f} confidence.",
    WEAK_REFUSED: "Only faint detections at a place that never had a clear one: the weak opening was refused.",
    AT_SPOT: "What the shadow run saw was at a staying spot or a parked place (treated as scenery).",
    STILL: "What the shadow run saw did not move (at least {moved:.2f} of its height), so it opened nothing.",
    ZOOMED_ONLY: "Only the zoomed pass saw it: no normal pass saw the same kind within {backup:.0f} s, "
                 "so it was ignored.",
    RULES_NOT_MET: "The shadow run saw something, but the opening rules were not met "
                   "(for example only one clear frame).",
}


def explain_missed(
    # Rows as the activity route returns them: detections carry kind,
    # confidence, out_of_zone, at_spot and crop_unbacked.
    triggers: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
    sweeps: list[dict[str, Any]],
    looks: list[dict[str, Any]],
    settings: ShadowSettings,
) -> dict[str, str]:
    counted = [look for look in looks if look.get("outcome") == "counted"]
    if not counted and not triggers and not sweeps:
        if gaps:
            return _reason(COULD_NOT_LOOK, settings, gaps)
        return _reason(NO_INPUT, settings, gaps)
    if not counted:
        return _reason(COULD_NOT_LOOK, settings, gaps)

    def qualifying(look: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            det for det in look.get("detections") or ()
            if det.get("kind") and not det.get("out_of_zone")
            and float(det.get("confidence") or 0) >= settings.floor_confidence
        ]

    seen = [look for look in counted if qualifying(look)]
    if not seen:
        return _reason(NOTHING_SEEN, settings, gaps)
    if any(look.get("weak_refused") for look in counted):
        return _reason(WEAK_REFUSED, settings, gaps)
    if all(all(det.get("at_spot") for det in qualifying(look)) for look in seen):
        return _reason(AT_SPOT, settings, gaps)
    if any(look.get("still") for look in counted):
        return _reason(STILL, settings, gaps)
    free = [det for look in seen for det in qualifying(look) if not det.get("at_spot")]
    if free and all(det.get("crop_unbacked") for det in free):
        return _reason(ZOOMED_ONLY, settings, gaps)
    return _reason(RULES_NOT_MET, settings, gaps)


def _reason(code: str, settings: ShadowSettings, gaps: list[dict[str, Any]]) -> dict[str, str]:
    reason = next((str(gap.get("reason") or "") for gap in gaps if gap.get("reason")), "camera feed stalled")
    return {"code": code, "text": REASON_TEXT[code].format(reason=reason, floor=settings.floor_confidence,
                                                           moved=settings.movement_min_heights,
                                                           backup=settings.crop_backup_s)}
