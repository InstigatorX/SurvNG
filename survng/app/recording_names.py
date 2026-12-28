"""Recorder file identity and wall-clock provenance, independent of the index.

An ambiguous first packet affects just cut zero. Without a packet clock,
every cut inherits a guess. Keep retention's generation/sequence suffix.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

_STAMP = r"[0-9]{8}-[0-9]{6}\.[0-9]{6}[+-][0-9]{4}"
_GENERATION = r"[0-9a-f]{32}"
_SEQUENCE = r"[0-9]{9,10}"
_APPROXIMATE = "-approximate"
_UNANCHORED = "-unanchored"
GENERATED_SUFFIX = re.compile(rf"-({_GENERATION})-({_SEQUENCE})\.mp4$")
GENERATED_STEM = re.compile(
    rf"(?P<stamp>{_STAMP})(?:(?:{_UNANCHORED})?-{_GENERATION}-{_SEQUENCE}|{_APPROXIMATE}-{_GENERATION}-000000000)"
)


def segment_name(
    stamp: datetime, generation: str, sequence: int, *, uncertain_start: bool, unanchored: bool = False,
) -> str:
    provenance = _APPROXIMATE if uncertain_start and sequence == 0 else ""
    if unanchored:
        provenance = _UNANCHORED
    return f"{stamp:%Y%m%d-%H%M%S.%f%z}{provenance}-{generation}-{sequence:09d}.mp4"


def uncertain_recording_time(
    value: str | Path, faults: dict[str, int] | None = None, *, allow_approximate: bool = False,
) -> bool:
    """Check explicit publisher provenance, never guess from legacy names."""
    name = value.name if isinstance(value, Path) else value
    if faults and (match := GENERATED_SUFFIX.search(name)):
        first = faults.get(match[1])
        if first is not None and int(match[2]) >= first:
            return True
    if _APPROXIMATE not in name and _UNANCHORED not in name:
        return False
    name = name.rsplit("/", 1)[-1]
    return (
        ((_APPROXIMATE in name and not allow_approximate) or _UNANCHORED in name)
        and name.endswith(".mp4") and GENERATED_STEM.fullmatch(name[:-4]) is not None
    )


def read_clock_fault(directory: Path, generation: str) -> int | None:
    """The first cut whose clock failed. A partial marker verifies no prefix."""
    path = directory / f".survng-untimed-{generation}"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        data = os.read(fd, 12)
    finally:
        os.close(fd)
    return int(data) if re.fullmatch(rb"[0-9]{1,10}\n", data) else 0


def untrusted_recording_path(value: str | Path, *, allow_approximate: bool = False) -> bool:
    """Recheck a frozen row at a media boundary, outside any DB/recorder lock."""
    if uncertain_recording_time(value, allow_approximate=allow_approximate):
        return True
    match = GENERATED_SUFFIX.search(str(value))
    if not match:
        return False
    path = Path(value)
    if len(path.parents) < 3 or not GENERATED_STEM.fullmatch(path.stem):
        return False
    try:
        first = read_clock_fault(path.parents[2], match[1])
    except OSError:
        return True
    return first is not None and int(match[2]) >= first


def recording_clock_marker(path: Path) -> Path | None:
    """The generation marker to watch while publishing a timed result."""
    match = GENERATED_SUFFIX.search(path.name)
    if match and len(path.parents) >= 3 and GENERATED_STEM.fullmatch(path.stem):
        return path.parents[2] / f".survng-untimed-{match[1]}"
    return None


def write_clock_fault(directory: Path, generation: str, sequence: int) -> None:
    """Persist a monotone cutoff without replacing any playable media.

    A publisher is the only writer for a generation while its lease is held.
    Publish the complete marker atomically. A retry after a failed directory
    sync must repeat that sync, even if the rename was already visible.
    """
    marker = directory / f".survng-untimed-{generation}"
    previous = read_clock_fault(directory, generation)
    if previous is None or sequence < previous:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".clock-", delete=False) as stream:
            try:
                stream.write(f"{sequence}\n".encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(stream.name, marker)
            except BaseException:
                Path(stream.name).unlink(missing_ok=True)
                raise
    sync_clock_directory(directory)


def sync_clock_directory(directory: Path) -> None:
    """Make the new journal name or marker rename durable across power loss."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
