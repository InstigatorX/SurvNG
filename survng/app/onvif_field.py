"""Correlate FieldDetector occupancy within one camera subscription."""

from __future__ import annotations

from dataclasses import dataclass

from .onvif_normalization import _RawOnvifNotification

_MAX_OBJECTS = 128
_MAX_AGE_SECONDS = 120
_Source = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class FieldUpdate:
    changed: bool
    occupied: bool
    rule: str
    category: str | None
    active_rules: frozenset[str]
    active_classes: frozenset[str]


class FieldOccupancy:
    """The camera's ObjectId is local to its source and rule, never a detector ID."""

    def __init__(self) -> None:
        self._inside: dict[tuple[_Source, str | None], tuple[float, str, str | None]] = {}

    def observe(
        self, notice: _RawOnvifNotification, inside: bool, now: float, category: str | None,
    ) -> FieldUpdate:
        # Keep opaque values case sensitive. A source without ObjectId reports
        # occupancy of the field itself, independently of other sources.
        source = tuple(sorted((k.lower(), v) for k, v in notice.source))
        object_id = next((v for k, v in notice.key if k.lower() == "objectid"), None)
        key = (source, object_id)
        rule = dict(source).get("rule", "").strip().lower()

        # Limit stale occupancy after a lost exit. A new affirmative report
        # always reaches ordinary motion validation, even if an ID is reused.
        for previous, (seen, _, _) in list(self._inside.items()):
            if now - seen > _MAX_AGE_SECONDS:
                del self._inside[previous]
        previous_object = self._inside.pop(key, None)
        if inside:
            if len(self._inside) >= _MAX_OBJECTS:
                del self._inside[next(iter(self._inside))]
            self._inside[key] = (now, rule, category)
        elif previous_object is not None and category is None:
            # An exit may omit the explicit ObjectType from its entry.
            category = previous_object[2]
        return FieldUpdate(
            changed=(previous_object is not None) != inside,
            occupied=bool(self._inside),
            rule=rule,
            category=category,
            active_rules=frozenset(r for _, r, c in self._inside.values() if not c),
            active_classes=frozenset(c for _, _, c in self._inside.values() if c),
        )
