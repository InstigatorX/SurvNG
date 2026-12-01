#!/usr/bin/env python3
"""Calibrate zero-shot person attribute thresholds against hand labels.

Two steps:

1. ``sample`` scores every indexed person crop for one Smart Search model
   generation, draws a stratified labelling sample, writes padded crop JPEGs
   and a self-contained ``labels.html`` labelling page.
2. ``report`` reads the sample plus the ``labels.json`` exported from that
   page and prints, per attribute, the lowest threshold meeting the target
   precision together with the estimated recall at that threshold.

Sampling design
---------------
For each reported attribute the crops are split into probability bins and a
fixed number is drawn from every bin, so the labelled set covers confident
hits, borderline cases and likely misses. A uniform random sample is added on
top. Each crop's inclusion probability across all of those independent draws
is recorded, and the report weights labels by its inverse (Horvitz-Thompson),
so precision and recall estimate the whole indexed population rather than the
over-sampled bins. One label pass therefore calibrates every attribute.

The labelling page never shows model scores and shuffles crop order, so the
labels are not anchored on the model's guesses.

The output directory contains crops of people from your cameras. Keep it on
the SurvNG host or another private location and delete it when finished.

Example::

    .venv/bin/python scripts/calibrate-semantic-attributes.py sample \\
        --database runtime/database/survng.sqlite3 \\
        --config config.json \\
        --model-dir /path/to/mobileclip2-b-openvino \\
        --output-dir /tmp/attribute-calibration
    # open /tmp/attribute-calibration/labels.html, label, Download labels.json
    .venv/bin/python scripts/calibrate-semantic-attributes.py report \\
        /tmp/attribute-calibration/sample.json \\
        /tmp/attribute-calibration/labels.json \\
        --output runtime/database/semantic-attributes.json

SurvNG reads ``semantic-attributes.json`` beside its database (or the path in
Admin -> Detection -> Smart Search -> Attribute calibration) and offers only
the attributes the report enabled. See docs/semantic-search.md.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from survng.app.semantic_attributes import (  # noqa: E402
    ATTRIBUTE_RULE,
    DEFAULT_PERSON_ATTRIBUTES,
    AttributeBank,
    attribute_fingerprints,
    build_attribute_bank,
    class_probabilities,
    group_fingerprint,
    similarities_for,
)

SCHEMA_VERSION = 1
DEFAULT_BINS = (0.0, 0.3, 0.5, 0.7, 0.85, 1.0000001)
# Precision is decided above the threshold, so upper bins get more labels;
# lower bins still need some so recall and missed positives are visible.
DEFAULT_BIN_SHARES = (1, 1, 2, 3, 3)
# A usable threshold must also reject most crops without the attribute
# (otherwise a common attribute "meets" precision by selecting everyone) and
# find a useful share of crops with it (otherwise it is precise but empty).
DEFAULT_MINIMUM_SPECIFICITY = 0.5
DEFAULT_MINIMUM_RECALL = 0.1
# Youden's J (recall + specificity - 1) is 0 for a threshold that ignores the
# image, whatever the prevalence or precision target.
MINIMUM_INFORMEDNESS = 0.25
UNKNOWN_LABEL = "unknown"
REJECT_LABEL = "reject"


@dataclass(frozen=True)
class PersonCrop:
    row_id: int
    event_id: int
    camera_id: str
    captured_at: str
    image_path: str
    bbox: tuple[int, int, int, int]
    vector: np.ndarray


def load_person_crops(
    connection: sqlite3.Connection,
    identity: Any,
    *,
    camera_ids: Sequence[str] = (),
    minimum_height: int = 0,
) -> list[PersonCrop]:
    """Person object crops for one generation, as search sees them.

    Uses search's own evidence scope (label corrections, superseded cover
    crops, replaced revisions), so the calibration population matches the
    rows attribute search filters.
    """
    from survng.app.semantic_search import SemanticIndex

    label, scope = SemanticIndex.evidence_scope(connection)
    clauses = [
        "model_fingerprint = ?",
        "preprocessing_fingerprint = ?",
        "source_kind = 'object_crop'",
        "bbox_json <> ''",
        f"lower(trim({label})) = 'person'",
        *scope,
    ]
    parameters: list[Any] = [identity.model_fingerprint, identity.preprocessing_fingerprint]
    if camera_ids:
        clauses.append(f"camera_id in ({','.join('?' for _ in camera_ids)})")
        parameters.extend(camera_ids)
    rows = connection.execute(
        "select id,event_id,camera_id,captured_at,image_path,bbox_json,"
        "embedding_size,embedding_blob from semantic_embeddings "
        f"where {' and '.join(clauses)} order by id",
        parameters,
    ).fetchall()
    crops: list[PersonCrop] = []
    for row in rows:
        size = int(row[6] or 0)
        raw = row[7]
        if size != identity.dimensions or not isinstance(raw, bytes) or len(raw) != size * 2:
            continue
        vector = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
        if not np.all(np.isfinite(vector)):
            continue
        try:
            x1, y1, x2, y2 = (int(value) for value in json.loads(row[5]))
        except (TypeError, ValueError):
            continue
        if x2 <= x1 or y2 - y1 < max(1, minimum_height):
            continue
        crops.append(PersonCrop(
            int(row[0]), int(row[1]), str(row[2]), str(row[3]), str(row[4]),
            (x1, y1, x2, y2), vector,
        ))
    return crops


class MediaResolver:
    """Resolve stored snapshot references across every media location.

    Mirrors ``stored_media_path``: relative references live under the storage
    directory, absolute ones must sit inside the storage directory or a
    configured media location. ``path_maps`` rewrite absolute prefixes first,
    for running on a Docker host against container paths stored in the
    database. Media outside every allowed root is refused, not read.
    """

    SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})

    def __init__(
        self,
        storage_dir: Path,
        media_roots: Sequence[Path] = (),
        path_maps: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.path_maps = tuple(
            (str(Path(source)), str(Path(target))) for source, target in path_maps
        )
        self.storage_dir = self._map(Path(storage_dir).expanduser()).resolve(strict=False)
        self.roots = (self.storage_dir, *(
            self._map(Path(root).expanduser()).resolve(strict=False) for root in media_roots
        ))

    def _map(self, path: Path) -> Path:
        text = str(path)
        for source, target in self.path_maps:
            if text == source or text.startswith(source.rstrip("/") + "/"):
                return Path(target + text[len(source):])
        return path

    def __call__(self, raw: str) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise FileNotFoundError("snapshot reference is empty")
        path = Path(value)
        resolved = (self._map(path) if path.is_absolute() else self.storage_dir / path).resolve(strict=False)
        if not any(resolved.is_relative_to(root) for root in self.roots):
            raise PermissionError(f"snapshot is outside configured media storage: {value}")
        if resolved.suffix.lower() not in self.SUFFIXES:
            raise PermissionError(f"snapshot is not an image: {value}")
        if not resolved.is_file():
            raise FileNotFoundError(value)
        return resolved


def media_settings_from_config(path: Path) -> tuple[Path, list[Path]]:
    """Read ``storage_dir`` and media location paths from a SurvNG config.

    Only those two public sections are read; the secrets sidecar is never
    opened. Relative paths resolve from the current directory, as the
    service resolves them from its working directory.
    """
    from survng.app.config import MediaStorageConfig

    raw = json.loads(path.read_text(encoding="utf-8"))
    storage_dir = Path(str(raw.get("storage_dir") or "survng/storage")).expanduser()
    media = MediaStorageConfig.model_validate(raw.get("media_storage") or {})
    return storage_dir, [
        Path(location.path).expanduser() for location in media.locations if location.enabled
    ]


def parse_path_map(value: str) -> tuple[str, str]:
    source, separator, target = value.partition("=")
    if not separator or not source.startswith("/") or not target:
        raise argparse.ArgumentTypeError("expected FROM=TO with an absolute FROM path")
    return source, target


def stratified_sample(
    probabilities: Mapping[str, np.ndarray],
    *,
    per_share: int,
    uniform: int,
    rng: np.random.Generator,
    bins: Sequence[float] = DEFAULT_BINS,
    shares: Sequence[int] = DEFAULT_BIN_SHARES,
) -> tuple[np.ndarray, np.ndarray]:
    """Return selected row positions and their inclusion probabilities.

    Every design (each attribute's bins, plus the uniform draw) is an
    independent simple random sample, so a row's overall inclusion
    probability is ``1 - prod(1 - pi_design)``.
    """
    if len(shares) != len(bins) - 1:
        raise ValueError("one share is required per probability bin")
    lengths = {len(values) for values in probabilities.values()}
    if len(lengths) != 1:
        raise ValueError("attribute probability vectors must share one length")
    total = lengths.pop()
    selected = np.zeros(total, dtype=bool)
    miss = np.ones(total, dtype=np.float64)

    def draw(members: np.ndarray, count: int) -> None:
        if members.size == 0 or count <= 0:
            return
        take = min(count, members.size)
        selected[rng.choice(members, size=take, replace=False)] = True
        miss[members] *= 1.0 - take / members.size

    for values in probabilities.values():
        bucket = np.digitize(values, bins[1:-1])
        for index in range(len(bins) - 1):
            draw(np.flatnonzero(bucket == index), per_share * shares[index])
    draw(np.arange(total), uniform)
    positions = np.flatnonzero(selected)
    return positions, 1.0 - miss[positions]


def write_crop(
    image_path: Path, bbox: tuple[int, int, int, int], destination: Path,
    *, padding: float = 0.12, max_height: int = 320,
) -> int | None:
    """Write a padded crop; return its source pixel height or None if unreadable."""
    import cv2

    frame = cv2.imread(str(image_path))
    if frame is None:
        return None
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = bbox
    pad_x = round((x2 - x1) * padding)
    pad_y = round((y2 - y1) * padding)
    x1, y1 = max(0, x1 - pad_x), max(0, y1 - pad_y)
    x2, y2 = min(width, x2 + pad_x), min(height, y2 + pad_y)
    if x2 <= x1 or y2 <= y1:
        return None
    crop = frame[y1:y2, x1:x2]
    if crop.shape[0] > max_height:
        scale = max_height / crop.shape[0]
        crop = cv2.resize(crop, (max(1, round(crop.shape[1] * scale)), max_height), interpolation=cv2.INTER_AREA)
    if not cv2.imwrite(str(destination), crop, [cv2.IMWRITE_JPEG_QUALITY, 88]):
        return None
    return bbox[3] - bbox[1]


def group_definitions(bank: AttributeBank) -> list[dict[str, Any]]:
    return [
        {
            "key": group.key,
            "label": group.label or group.key.replace("_", " "),
            "classes": [item.key for item in group.classes],
            "class_labels": {item.key: item.label or item.key.replace("_", " ") for item in group.classes},
            "reported": list(group.reported),
            "default_threshold": group.default_threshold,
            "fingerprint": group_fingerprint(group, bank.temperature),
        }
        for group in bank.groups
    ]


def build_sample(
    crops: Sequence[PersonCrop],
    bank: AttributeBank,
    output_dir: Path,
    resolve_image: Callable[[str], Path],
    *,
    per_share: int,
    uniform: int,
    seed: int,
    minimum_height: int = 0,
) -> dict[str, Any]:
    if not crops:
        raise SystemExit("no indexed person crops match this generation and filter")
    classes = class_probabilities(bank, similarities_for(bank, np.stack([crop.vector for crop in crops])))
    class_keys = [key for _group, key in bank.columns]
    # Strata use each reported class's own probability; the report applies
    # the group-winner rule when it scores the labels.
    probabilities = {name: classes[:, class_keys.index(name)] for name in bank.reported}
    rng = np.random.default_rng(seed)
    positions, inclusion = stratified_sample(probabilities, per_share=per_share, uniform=uniform, rng=rng)
    crops_dir = output_dir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)
    samples: list[dict[str, Any]] = []
    missing = 0
    outside = 0
    for position, pi in zip(positions.tolist(), inclusion.tolist(), strict=True):
        crop = crops[position]
        crop_name = f"{crop.row_id}.jpg"
        try:
            source_height = write_crop(resolve_image(crop.image_path), crop.bbox, crops_dir / crop_name)
        except PermissionError:
            outside += 1
            continue
        except FileNotFoundError:
            source_height = None
        if source_height is None:
            missing += 1
            continue
        samples.append({
            "sample_id": str(crop.row_id),
            "semantic_row_id": crop.row_id,
            "event_id": crop.event_id,
            "camera_id": crop.camera_id,
            "captured_at": crop.captured_at,
            "crop_file": f"crops/{crop_name}",
            "source_height": source_height,
            "inclusion_probability": round(pi, 8),
            # Unrounded, so a threshold taken from these scores matches what
            # search computes (up to float32 rounding in a different multiply).
            "probabilities": {name: float(values[position]) for name, values in probabilities.items()},
            "class_probabilities": {
                key: float(classes[position, column]) for column, key in enumerate(class_keys)
            },
        })
    order = rng.permutation(len(samples))
    return {
        "schema_version": SCHEMA_VERSION,
        "generation": bank.generation,
        "temperature": bank.temperature,
        "population": len(crops),
        "min_crop_height": minimum_height,
        "missing_media": missing,
        "outside_media": outside,
        "seed": seed,
        "groups": group_definitions(bank),
        "attribute_fingerprints": attribute_fingerprints(bank.groups, bank.temperature),
        "samples": [samples[index] for index in order],
    }


LABEL_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Attribute labels</title>
<style>
:root{--bg:#f6f6f4;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#ddd;--accent:#2f6fde}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#21211f;--ink:#ecece8;--muted:#9a9a94;--line:#3a3a37;--accent:#7aa5f0}}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.4 system-ui,sans-serif}
header{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:10px 16px;
display:flex;gap:12px;align-items:center;flex-wrap:wrap;z-index:1}
header button{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
header .primary{background:var(--accent);color:#fff;border-color:var(--accent)}
main{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px;display:flex;gap:10px}
.card.done{opacity:.6}.card.rejected{opacity:.35}
.card img{width:110px;height:auto;max-height:240px;object-fit:contain;align-self:flex-start;border-radius:4px;background:#000}
fieldset{border:0;margin:0 0 6px;padding:0}legend{font-size:12px;color:var(--muted);padding:0}
label{display:inline-block;margin-right:8px;font-size:13px;white-space:nowrap}
.meta{font-size:11px;color:var(--muted)}
</style></head><body>
<header><strong>Person attribute labels</strong><span id="progress"></span>
<button class="primary" id="download">Download labels.json</button>
<label><input type="file" id="load" accept="application/json" hidden><button id="loadButton" type="button">Load labels.json</button></label>
<span class="meta">Label what you can see; choose "can't tell" when the crop is too small, blurred or occluded.</span></header>
<main id="cards"></main>
<script id="sample" type="application/json">__SAMPLE__</script>
<script>
const sample = JSON.parse(document.getElementById('sample').textContent);
const storeKey = 'survng-attribute-labels:' + sample.generation + ':' + sample.seed;
let labels = {};
try { labels = JSON.parse(localStorage.getItem(storeKey) || '{}'); } catch (e) { labels = {}; }
const save = () => { try { localStorage.setItem(storeKey, JSON.stringify(labels)); } catch (e) {} };
const pretty = s => s.replaceAll('_', ' ');
function render() {
  const root = document.getElementById('cards');
  root.textContent = '';
  for (const item of sample.samples) {
    const card = document.createElement('div');
    card.className = 'card';
    const img = document.createElement('img');
    img.src = item.crop_file; img.loading = 'lazy'; img.alt = 'person crop';
    const form = document.createElement('div');
    const own = labels[item.sample_id] || {};
    for (const group of sample.groups) {
      const fs = document.createElement('fieldset');
      const lg = document.createElement('legend');
      lg.textContent = group.label || pretty(group.key);
      fs.append(lg);
      for (const value of [...group.classes, 'unknown']) {
        const l = document.createElement('label');
        const r = document.createElement('input');
        r.type = 'radio'; r.name = item.sample_id + ':' + group.key; r.value = value;
        r.checked = own[group.key] === value;
        r.onchange = () => { (labels[item.sample_id] ||= {})[group.key] = value; save(); update(card, item); };
        l.append(r, ' ', value === 'unknown' ? "can't tell" : pretty(value));
        fs.append(l);
      }
      form.append(fs);
    }
    const reject = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox'; box.checked = own.reject === true;
    box.onchange = () => { (labels[item.sample_id] ||= {}).reject = box.checked; save(); update(card, item); };
    reject.append(box, ' not a person / unusable');
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = item.camera_id + ' · ' + item.captured_at.slice(0, 16) + ' · ' + item.source_height + 'px';
    form.append(reject, meta);
    card.append(img, form);
    root.append(card);
    update(card, item);
  }
}
function complete(id) {
  const own = labels[id] || {};
  return own.reject === true || sample.groups.every(g => own[g.key]);
}
function update(card, item) {
  card.classList.toggle('done', complete(item.sample_id));
  card.classList.toggle('rejected', (labels[item.sample_id] || {}).reject === true);
  const done = sample.samples.filter(s => complete(s.sample_id)).length;
  document.getElementById('progress').textContent = done + ' / ' + sample.samples.length + ' labelled';
}
document.getElementById('download').onclick = () => {
  const blob = new Blob([JSON.stringify({schema_version: 1, generation: sample.generation, seed: sample.seed, labels}, null, 2)], {type: 'application/json'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob); a.download = 'labels.json'; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};
document.getElementById('loadButton').onclick = () => document.getElementById('load').click();
document.getElementById('load').onchange = async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  const payload = JSON.parse(await file.text());
  labels = Object.assign(labels, payload.labels || {});
  save(); render();
};
render();
</script></body></html>
"""


def render_label_page(sample: Mapping[str, Any]) -> str:
    embedded = json.dumps(sample, separators=(",", ":")).replace("</", "<\\/")
    return LABEL_PAGE.replace("__SAMPLE__", embedded)


def group_winner_scores(group: Mapping[str, Any], item: Mapping[str, Any]) -> dict[str, float]:
    """Score each reported class under the group-winner rule.

    A class keeps its probability only when it is the most probable class in
    its group (ties go to the first class, as in search). Samples written
    before class probabilities were stored are reconstructed from the
    reported probabilities when at most one class was unreported, since its
    probability is the remainder of the group's softmax.
    """
    classes = list(group["classes"])
    stored = item.get("class_probabilities")
    if isinstance(stored, Mapping) and all(key in stored for key in classes):
        block = [float(stored[key]) for key in classes]
    else:
        reported = item["probabilities"]
        missing = [key for key in classes if key not in reported]
        if len(missing) > 1:
            raise SystemExit(
                f"sample predates stored class probabilities and group {group['key']} has "
                "several unreported classes; draw a new sample"
            )
        remainder = max(0.0, 1.0 - sum(float(reported[key]) for key in classes if key in reported))
        block = [float(reported[key]) if key in reported else remainder for key in classes]
    winner = int(np.argmax(block))
    return {
        name: (block[classes.index(name)] if classes.index(name) == winner else 0.0)
        for name in group["reported"]
    }


def sample_fingerprints(sample: Mapping[str, Any]) -> dict[str, str]:
    """Prompt fingerprints for every reported attribute in a sample.

    Older samples did not record them; their groups are matched to the
    current prompt set by class keys, which is valid only while those
    prompts are unchanged, so unmatched groups are left out (and their
    thresholds are then treated as stale by SurvNG).
    """
    recorded = sample.get("attribute_fingerprints")
    if isinstance(recorded, Mapping):
        return {str(name): str(value) for name, value in recorded.items()}
    fingerprints: dict[str, str] = {}
    by_classes = {tuple(item.key for item in group.classes): group for group in DEFAULT_PERSON_ATTRIBUTES}
    for group in sample["groups"]:
        current = by_classes.get(tuple(group["classes"]))
        if current is None:
            continue
        for name in group["reported"]:
            fingerprints[name] = group_fingerprint(current, float(sample["temperature"]))
    return fingerprints


def attribute_report(
    sample: Mapping[str, Any],
    labels: Mapping[str, Mapping[str, Any]],
    *,
    target_precision: float,
    minimum_support: int,
    minimum_recall: float = DEFAULT_MINIMUM_RECALL,
    minimum_specificity: float = DEFAULT_MINIMUM_SPECIFICITY,
) -> dict[str, Any]:
    """Weighted per-attribute operating points and a calibrated threshold."""
    by_id = {str(item["sample_id"]): item for item in sample["samples"]}
    attributes: dict[str, Any] = {}
    thresholds: dict[str, float] = {}
    for group in sample["groups"]:
        winners = {str(item["sample_id"]): group_winner_scores(group, item) for item in sample["samples"]}
        rows: list[tuple[float, str]] = []
        for sample_id, own in labels.items():
            item = by_id.get(str(sample_id))
            value = own.get(group["key"]) if isinstance(own, Mapping) else None
            if item is None or own.get(REJECT_LABEL) is True or value in (None, UNKNOWN_LABEL):
                continue
            if value not in group["classes"]:
                continue
            rows.append((1.0 / float(item["inclusion_probability"]), str(sample_id)))
        for name in group["reported"]:
            weights = np.asarray([weight for weight, _ in rows], dtype=np.float64)
            scores = np.asarray([winners[sid][name] for _, sid in rows], dtype=np.float64)
            truth = np.asarray([labels[sid][group["key"]] == name for _, sid in rows], dtype=bool)
            threshold, reason = choose_threshold(
                scores, truth, weights,
                target_precision=target_precision, minimum_support=minimum_support,
                minimum_recall=minimum_recall, minimum_specificity=minimum_specificity,
            )
            prevalence = float((weights * truth).sum() / weights.sum()) if rows else None
            entry: dict[str, Any] = {
                "group": group["key"],
                "labelled": len(rows),
                "positives": int(truth.sum()),
                "estimated_prevalence": round(prevalence, 4) if prevalence is not None else None,
                "default_threshold": group["default_threshold"],
                "at_default": _operating_point(scores, truth, weights, float(group["default_threshold"])),
                "calibrated_threshold": round(threshold, 4) if threshold is not None else None,
                "at_calibrated": (
                    _operating_point(scores, truth, weights, threshold) if threshold is not None else None
                ),
                "recommendation": "enable" if threshold is not None else "hide",
                "reason": reason,
            }
            attributes[name] = entry
            if threshold is not None:
                # Unrounded: rounding could move the cut past the boundary
                # crop the precision was measured at. (Samples drawn before
                # scores were stored unrounded hold 5-decimal values.)
                thresholds[name] = float(threshold)
    return {
        "schema_version": SCHEMA_VERSION,
        "rule": ATTRIBUTE_RULE,
        "generation": sample["generation"],
        "temperature": sample["temperature"],
        "target_precision": target_precision,
        "minimum_support": minimum_support,
        "minimum_recall": minimum_recall,
        "minimum_specificity": minimum_specificity,
        "labelled_crops": sum(1 for sid in labels if str(sid) in by_id),
        "rejected_crops": sum(1 for sid, own in labels.items() if str(sid) in by_id and own.get(REJECT_LABEL) is True),
        "min_crop_height": int(sample.get("min_crop_height") or 0),
        "attributes": attributes,
        "thresholds": thresholds,
        # Every evaluated attribute, so merge can tell current prompts from
        # stale ones even for attributes this run hid.
        "attribute_fingerprints": {
            name: value for name, value in sample_fingerprints(sample).items() if name in attributes
        },
    }


def choose_threshold(
    scores: np.ndarray,
    truth: np.ndarray,
    weights: np.ndarray,
    *,
    target_precision: float,
    minimum_support: int,
    minimum_recall: float,
    minimum_specificity: float,
) -> tuple[float | None, str]:
    """Lowest threshold meeting precision, specificity and recall together.

    The threshold must also beat chance (``MINIMUM_INFORMEDNESS``). Recall
    only falls and specificity only rises as the threshold rises, so
    an ascending scan can stop once recall drops below its floor. Returns the
    threshold, or ``None`` with the constraint that blocked it.
    """
    positives = int(truth.sum())
    if positives < minimum_support:
        return None, f"{positives} positives < {minimum_support}"
    reason = f"precision < {target_precision:.0%}"
    for threshold in np.unique(scores):
        point = _operating_point(scores, truth, weights, float(threshold))
        if point["recall"] is None or point["recall"] < minimum_recall:
            if reason.startswith(("specificity", "no better")):
                return None, reason
            return None, f"recall < {minimum_recall:.0%} at {target_precision:.0%} precision"
        if point["precision"] is None or point["precision"] < target_precision:
            continue
        if point["specificity"] is None or point["specificity"] < minimum_specificity:
            reason = f"specificity < {minimum_specificity:.0%}"
            continue
        if point["recall"] + point["specificity"] - 1 < MINIMUM_INFORMEDNESS:
            reason = "no better than chance"
            continue
        return float(threshold), ""
    return None, reason


def _operating_point(scores: np.ndarray, truth: np.ndarray, weights: np.ndarray, threshold: float) -> dict[str, Any]:
    chosen = scores >= threshold
    positive_weight = float((weights * truth).sum())
    negative_weight = float((weights * ~truth).sum())
    selected_weight = float(weights[chosen].sum())
    hits = float((weights * (chosen & truth)).sum())
    rejected_negatives = float((weights * (~chosen & ~truth)).sum())
    return {
        "threshold": round(float(threshold), 4),
        "precision": round(hits / selected_weight, 4) if selected_weight else None,
        "recall": round(hits / positive_weight, 4) if positive_weight else None,
        "specificity": round(rejected_negatives / negative_weight, 4) if negative_weight else None,
        "selected": int(chosen.sum()),
    }


def format_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"generation {report['generation']}  target precision {report['target_precision']:.0%}",
        f"labelled crops {report['labelled_crops']} (rejected {report['rejected_crops']})",
        "",
        f"{'attribute':<16}{'pos':>5}{'prev':>7}  {'default p/r':>13}  {'calibrated':>10}  {'p/r/spec':>14}"
        "  action",
    ]

    def number(value: float | None) -> str:
        return f"{value:.2f}" if value is not None else "-"

    def pair(point: Mapping[str, Any] | None, *, specificity: bool = False) -> str:
        if not point or point["precision"] is None:
            return "-"
        text = f"{number(point['precision'])}/{number(point['recall'])}"
        return f"{text}/{number(point['specificity'])}" if specificity else text

    for name, entry in report["attributes"].items():
        prevalence = entry["estimated_prevalence"]
        calibrated = entry["calibrated_threshold"]
        lines.append(
            f"{name:<16}{entry['positives']:>5}"
            f"{(f'{prevalence:.1%}' if prevalence is not None else '-'):>7}  "
            f"{pair(entry['at_default']):>13}  "
            f"{(f'{calibrated:.3f}' if calibrated is not None else '-'):>10}  "
            f"{pair(entry['at_calibrated'], specificity=True):>14}  {entry['recommendation']}"
            f"{(' (' + entry['reason'] + ')') if entry['reason'] else ''}"
        )
    lines.append("")
    lines.append("p/r/spec are weighted population estimates under the group-winner rule")
    lines.append(
        f"enable = precision >= {report['target_precision']:.0%}, recall >= {report['minimum_recall']:.0%} "
        f"and specificity >= {report['minimum_specificity']:.0%} at one threshold, "
        f"with recall + specificity - 1 >= {MINIMUM_INFORMEDNESS}"
    )
    return "\n".join(lines)


def merge_reports(reports: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, Any]:
    """Combine reports from separate labelling runs into one calibration.

    Each attribute comes from the run with the most labelled positives for
    it (a later run wins a tie), whether or not that run enabled it. Picking
    whichever run happens to enable an attribute would favour lucky samples
    and overstate its precision. Runs whose prompts for that attribute are
    still current are preferred over runs with changed prompts, whose
    thresholds SurvNG would discard anyway.
    """
    if not reports:
        raise SystemExit("merge needs at least one report")
    first = reports[0][1]
    for name, report in reports:
        if report.get("rule") != ATTRIBUTE_RULE:
            raise SystemExit(f"{name} predates the group-winner rule; re-run its report")
        if report.get("generation") != first.get("generation"):
            raise SystemExit(f"{name} is for a different Smart Search model generation")
        if float(report.get("temperature") or 0) != float(first.get("temperature") or 0):
            raise SystemExit(f"{name} used a different temperature")
        if int(report.get("min_crop_height") or 0) != int(first.get("min_crop_height") or 0):
            raise SystemExit(
                f"{name} used a different minimum crop height; sample every run with the same --min-crop-height"
            )
    expected = attribute_fingerprints(DEFAULT_PERSON_ATTRIBUTES, float(first.get("temperature") or 0))

    def rank(report: Mapping[str, Any], attribute: str) -> tuple[bool, int]:
        current = (report.get("attribute_fingerprints") or {}).get(attribute) == expected.get(attribute)
        return current, int(report["attributes"][attribute].get("positives") or 0)

    chosen: dict[str, tuple[int, str, Mapping[str, Any]]] = {}
    for position, (name, report) in enumerate(reports):
        for attribute in report.get("attributes") or {}:
            current = chosen.get(attribute)
            if current is None or rank(report, attribute) >= rank(current[2], attribute):
                chosen[attribute] = (position, name, report)
    attributes: dict[str, Any] = {}
    thresholds: dict[str, float] = {}
    fingerprints: dict[str, str] = {}
    for attribute, (_position, name, report) in chosen.items():
        attributes[attribute] = {**report["attributes"][attribute], "source": name}
        threshold = (report.get("thresholds") or {}).get(attribute)
        fingerprint = (report.get("attribute_fingerprints") or {}).get(attribute)
        if threshold is not None and fingerprint:
            thresholds[attribute] = float(threshold)
            fingerprints[attribute] = str(fingerprint)
    return {
        "schema_version": SCHEMA_VERSION,
        "rule": ATTRIBUTE_RULE,
        "generation": first["generation"],
        "temperature": first["temperature"],
        "min_crop_height": int(first.get("min_crop_height") or 0),
        "sources": [name for name, _report in reports],
        "attributes": attributes,
        "thresholds": thresholds,
        "attribute_fingerprints": fingerprints,
    }


def format_merge(merged: Mapping[str, Any]) -> str:
    lines = [f"generation {merged['generation']}", "", f"{'attribute':<16}{'pos':>5}  {'threshold':>9}  source"]
    for name, entry in merged["attributes"].items():
        threshold = merged["thresholds"].get(name)
        lines.append(
            f"{name:<16}{int(entry.get('positives') or 0):>5}  "
            f"{(f'{threshold:.3f}' if threshold is not None else 'hide'):>9}  {entry['source']}"
        )
    return "\n".join(lines)


def _merge_command(args: argparse.Namespace) -> int:
    reports = [(str(path), json.loads(path.read_text(encoding="utf-8"))) for path in args.reports]
    merged = merge_reports(reports)
    args.output.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    print(format_merge(merged))
    return 0


def _sample_command(args: argparse.Namespace) -> int:
    from survng.app.semantic_search import (
        IsolatedOpenVinoManifestEncoder,
        SemanticIndex,
        load_semantic_manifest,
    )

    if args.config is None and args.storage_dir is None:
        raise SystemExit("pass --config (recommended for multiple media locations) or --storage-dir")
    storage_dir, media_roots = (
        media_settings_from_config(args.config) if args.config else (args.storage_dir, [])
    )
    if args.storage_dir is not None:
        storage_dir = args.storage_dir
    resolver = MediaResolver(storage_dir, [*media_roots, *(args.media_root or ())], args.path_map or ())
    print("media roots: " + ", ".join(str(root) for root in resolver.roots))
    missing_roots = [root for root in resolver.roots if not root.is_dir()]
    if len(missing_roots) == len(resolver.roots):
        raise SystemExit(
            "no media root is a readable directory here"
            " (on a Docker host, map container paths with --path-map FROM=TO)"
        )
    if missing_roots:
        print(
            "warning: media roots not found (unmounted, or a container path needing --path-map): "
            + ", ".join(str(root) for root in missing_roots),
            file=sys.stderr,
        )
    manifest = load_semantic_manifest(args.model_dir)
    index = SemanticIndex(args.database)
    identity = (
        index.resolve_siglip2_identity() if args.implementation == "siglip2"
        else index.resolve_model_identity(args.model_dir, manifest)
    )
    groups = DEFAULT_PERSON_ATTRIBUTES
    if args.groups:
        wanted = {value.strip() for value in args.groups.split(",") if value.strip()}
        unknown = wanted - {group.key for group in groups}
        if unknown:
            raise SystemExit(f"unknown attribute groups: {', '.join(sorted(unknown))}")
        groups = tuple(group for group in groups if group.key in wanted)
    encoder = IsolatedOpenVinoManifestEncoder(args.model_dir, manifest, args.device, identity)
    try:
        bank = build_attribute_bank(
            encoder.encode_text, encoder.identity.generation, groups=groups, temperature=args.temperature,
        )
    finally:
        encoder.close()
    connection = sqlite3.connect(args.database)
    try:
        crops = load_person_crops(
            connection, identity, camera_ids=args.camera or (), minimum_height=args.min_crop_height,
        )
    finally:
        connection.close()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    sample = build_sample(
        crops, bank, args.output_dir,
        resolver,
        per_share=args.per_share, uniform=args.uniform, seed=args.seed,
        minimum_height=args.min_crop_height,
    )
    (args.output_dir / "sample.json").write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8")
    (args.output_dir / "labels.html").write_text(render_label_page(sample), encoding="utf-8")
    drawn = len(sample["samples"]) + sample["missing_media"] + sample["outside_media"]
    print(
        f"scored {sample['population']} person crops; wrote {len(sample['samples'])} of {drawn} drawn to label "
        f"({sample['missing_media']} missing or unreadable, "
        f"{sample['outside_media']} outside the media roots)\n"
        f"open {args.output_dir / 'labels.html'} and use 'Download labels.json' when done"
    )
    if drawn and (sample["missing_media"] + sample["outside_media"]) / drawn > 0.1:
        print(
            "warning: over 10% of drawn crops could not be read; estimates assume the rest are "
            "representative. Check --config/--media-root/--path-map before labelling.",
            file=sys.stderr,
        )
    return 0


def _report_command(args: argparse.Namespace) -> int:
    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    payload = json.loads(args.labels.read_text(encoding="utf-8"))
    if payload.get("generation") != sample.get("generation"):
        raise SystemExit("labels.json was produced for a different model generation")
    report = attribute_report(
        sample, payload.get("labels") or {},
        target_precision=args.target_precision, minimum_support=args.min_support,
        minimum_recall=args.min_recall, minimum_specificity=args.min_specificity,
    )
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(format_report(report))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    sample = commands.add_parser("sample", help="score person crops and write a labelling page")
    sample.add_argument("--database", type=Path, required=True)
    sample.add_argument("--config", type=Path, help="SurvNG config.json: reads storage_dir and media_storage locations")
    sample.add_argument("--storage-dir", type=Path, help="primary storage directory (overrides --config)")
    sample.add_argument("--media-root", type=Path, action="append", help="extra media location root (repeatable)")
    sample.add_argument(
        "--path-map", type=parse_path_map, action="append", metavar="FROM=TO",
        help="rewrite a stored absolute path prefix, e.g. /media/disk2=/mnt/disk2 (repeatable)",
    )
    sample.add_argument("--model-dir", type=Path, required=True, help="OpenVINO Smart Search package directory")
    sample.add_argument("--implementation", choices=("openvino", "siglip2"), default="openvino")
    sample.add_argument("--device", default="CPU")
    sample.add_argument("--output-dir", type=Path, required=True)
    sample.add_argument("--camera", action="append", help="limit to a camera id (repeatable)")
    sample.add_argument(
        "--per-share", type=int, default=2,
        help="crops per bin share; bins 0-.3/.3-.5/.5-.7/.7-.85/.85-1 draw 1/1/2/3/3 shares per attribute",
    )
    sample.add_argument("--groups", default="", help="comma-separated attribute groups to calibrate (default: all)")
    sample.add_argument("--uniform", type=int, default=60, help="extra uniformly random crops")
    sample.add_argument("--min-crop-height", type=int, default=48, help="skip person boxes shorter than this (px)")
    sample.add_argument("--temperature", type=float, default=50.0)
    sample.add_argument("--seed", type=int, default=7)
    sample.set_defaults(handler=_sample_command)

    report = commands.add_parser("report", help="compute thresholds from labels")
    report.add_argument("sample", type=Path)
    report.add_argument("labels", type=Path)
    report.add_argument("--target-precision", type=float, default=0.9)
    report.add_argument("--min-support", type=int, default=15)
    report.add_argument("--min-recall", type=float, default=DEFAULT_MINIMUM_RECALL)
    report.add_argument("--min-specificity", type=float, default=DEFAULT_MINIMUM_SPECIFICITY)
    report.add_argument("--output", type=Path)
    report.set_defaults(handler=_report_command)

    merge = commands.add_parser("merge", help="combine reports from several labelling runs")
    merge.add_argument("reports", type=Path, nargs="+", help="report --output files, oldest first")
    merge.add_argument("--output", type=Path, required=True)
    merge.set_defaults(handler=_merge_command)

    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
