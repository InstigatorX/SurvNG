"""Store each scene sample's observations as ids, not copies.

A ``scene_observations`` batch lists every observation once and then, per
analysed frame (sample), the same observations again. Stored in an incident's
``objects_json`` the copies were about a third of the row. Once stored, a
sample's own copies are never read: scene admission takes sample identity,
time, source, status and metadata from it and the observations from the batch
list.

``compact_scene_samples`` replaces a sample's ``observations`` with
``observation_refs`` (a name nothing else uses: samples loaded from the
ledger already carry ``observation_ids``) only when every copy serializes
identically to the batch entry with that id (a non-empty string, unique in
the batch); otherwise the sample is kept whole. ``expand_scene_samples`` restores the copies; the
incident presenter uses it so API clients see the same shape as before.
Builds older than this change show such samples without observations; rows
written since carry ``observation_refs``, so a backfill can find them.
"""
from __future__ import annotations

import copy
import json
from collections import Counter
from typing import Any


def _key(observation: Any) -> str | None:
    value = observation.get("id") if isinstance(observation, dict) else None
    return value if isinstance(value, str) and value else None


def _batch_index(item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    listed = item.get("observations")
    observations = [o for o in listed if _key(o)] if isinstance(listed, list) else []
    counts = Counter(_key(o) for o in observations)
    return {_key(o): o for o in observations if counts[_key(o)] == 1}


def _stored(value: Any) -> str | None:
    """The value as stored JSON: 1 and 1.0, or True and 1, are different values."""
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        return None


def _batches(objects: Any) -> bool:
    return isinstance(objects, list) and any(
        isinstance(item, dict) and item.get("status") == "scene_observations"
        and isinstance(item.get("samples"), list)
        for item in objects
    )


def compact_scene_samples(objects: Any) -> Any:
    """Return ``objects`` with sample copies replaced by ids; input is not changed."""
    if not _batches(objects):
        return objects
    compacted: list[Any] = []
    for item in objects:
        if not (isinstance(item, dict) and item.get("status") == "scene_observations"
                and isinstance(item.get("samples"), list)):
            compacted.append(item)
            continue
        stored = {key: _stored(entry) for key, entry in _batch_index(item).items()}
        samples: list[Any] = []
        for sample in item["samples"]:
            copies = sample.get("observations") if isinstance(sample, dict) else None
            if (
                not isinstance(copies, list)
                or "observation_refs" in sample
                or not all(stored.get(_key(o)) is not None and _stored(o) == stored[_key(o)] for o in copies)
            ):
                samples.append(sample)
                continue
            reduced = {key: value for key, value in sample.items() if key != "observations"}
            reduced["observation_refs"] = [_key(o) for o in copies]
            samples.append(reduced)
        compacted.append({**item, "samples": samples})
    return compacted


def expand_scene_samples(objects: Any, *, share: bool = False) -> Any:
    """Inverse of ``compact_scene_samples``; whole samples pass unchanged.

    A sample whose ids are not all in its batch is left as stored rather than
    returned with observations missing. Restored observations are copies
    unless ``share`` is set, for a read-only caller such as the presenter.
    """
    if not _batches(objects):
        return objects
    expanded: list[Any] = []
    for item in objects:
        if not (isinstance(item, dict) and item.get("status") == "scene_observations"
                and isinstance(item.get("samples"), list)):
            expanded.append(item)
            continue
        by_id = _batch_index(item)
        samples: list[Any] = []
        for sample in item["samples"]:
            ids = sample.get("observation_refs") if isinstance(sample, dict) else None
            if (
                not isinstance(ids, list)
                or "observations" in sample
                or not all(isinstance(key, str) and key in by_id for key in ids)
            ):
                samples.append(sample)
                continue
            restored = {key: value for key, value in sample.items() if key != "observation_refs"}
            # Copies, as stored before: a change to one must not reach the others.
            restored["observations"] = [by_id[key] if share else copy.deepcopy(by_id[key]) for key in ids]
            samples.append(restored)
        expanded.append({**item, "samples": samples})
    return expanded
