"""Recorder file identity and wall-clock provenance, independent of the index.

Only a generation's first cut can have an ambiguous origin. Preserve the
generation/sequence suffix used by retention, even for such a cut.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

_STAMP = r"[0-9]{8}-[0-9]{6}\.[0-9]{6}[+-][0-9]{4}"
_GENERATION = r"[0-9a-f]{32}"
_SEQUENCE = r"[0-9]{9,10}"
_APPROXIMATE = "-approximate"
GENERATED_SUFFIX = re.compile(rf"-({_GENERATION})-{_SEQUENCE}\.mp4$")
GENERATED_STEM = re.compile(
    rf"(?P<stamp>{_STAMP})(?:-{_GENERATION}-{_SEQUENCE}|{_APPROXIMATE}-{_GENERATION}-000000000)"
)


def segment_name(stamp: datetime, generation: str, sequence: int, *, uncertain_start: bool) -> str:
    provenance = _APPROXIMATE if uncertain_start and sequence == 0 else ""
    return f"{stamp:%Y%m%d-%H%M%S.%f%z}{provenance}-{generation}-{sequence:09d}.mp4"


def uncertain_recording_time(value: str | Path) -> bool:
    """True only for an explicitly marked first MP4, never for legacy names."""
    name = value.name if isinstance(value, Path) else value
    if _APPROXIMATE not in name or not name.endswith("-000000000.mp4"):
        return False
    name = name.rsplit("/", 1)[-1]
    return _APPROXIMATE in name and GENERATED_STEM.fullmatch(name[:-4]) is not None
