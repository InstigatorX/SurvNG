"""Named thresholds for incident records. Overridable through
``incident_records.thresholds`` in the configuration."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any


@dataclass(frozen=True)
class RecordSettings:
    # Retention: an unmarked or Done record goes when the shadow store prunes
    # its day; 0 means "the shadow run's store_keep_days".
    keep_days: int = 0
    # A Kept incident stays until it is un-kept (then the rule above applies).
    kept_stays: bool = True

    # Keep: the recording spans Keep would pin (nothing is pinned yet).
    keep_first_s: float = 600.0  # the first 10 minutes per camera
    keep_change_pad_s: float = 30.0  # either side of each point where the kinds changed

    # Flags on a camera's part of an incident.
    camera_waking_s: float = 60.0  # opened this soon after a could-not-look gap or a light switch
    low_detail_width: int = 640  # every look narrower than this

    # Pages and polling.
    list_limit_max: int = 200
    sync_lookback_s: float = 2 * 86400.0  # gaps and staying rows re-read on every sync

    @classmethod
    def from_record(cls, record: dict[str, Any] | None) -> "RecordSettings":
        known = {f.name: f.type for f in fields(cls)}
        values: dict[str, Any] = {}
        for name, value in (record or {}).items():
            if name not in known:
                continue
            default = getattr(cls, name)
            values[name] = type(default)(value) if not isinstance(default, bool) else bool(value)
        return cls(**values)
