"""Import a YOLO detection dataset as classification crops.

The import writes a manifest in the caller-supplied directory. It does not
modify the source dataset, and it does not treat an empty label file as a crop.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .contracts import AdaptiveClassificationError, CROP_PREPROCESS_VERSION
from .partitions import flag_cross_split_groups, group_for_filename
from .preprocess import read_image, yolo_box_to_pixels


_MAX_IMAGE_BYTES = 30 * 1024 * 1024
_MAX_IMAGE_PIXELS = 40_000_000


def _refuse_secrets(path: Path) -> None:
    if "secrets" in path.resolve().parts:
        raise AdaptiveClassificationError(f"refusing to touch a secrets path: {path}")


def _parse_names(text: str) -> list[str]:
    for line in text.splitlines():
        if not line.startswith("names:"):
            continue
        rest = line.split(":", 1)[1].strip()
        if rest.startswith("["):
            return [item.strip().strip("'\"") for item in rest.strip("[]").split(",") if item.strip()]
        break
    names: dict[int, str] = {}
    in_names = False
    for line in text.splitlines():
        if line.startswith("names:"):
            in_names = True
            continue
        if not in_names:
            continue
        if line and not line.startswith((" ", "\t")):
            break
        match = re.match(r"\s+(\d+)\s*:\s*([A-Za-z0-9_.-]+)\s*$", line)
        if match:
            names[int(match.group(1))] = match.group(2)
    if not names:
        raise AdaptiveClassificationError("dataset.yaml does not list class names")
    last = max(names)
    missing = [index for index in range(last + 1) if index not in names]
    if missing:
        raise AdaptiveClassificationError(f"dataset.yaml is missing class ids {missing}")
    return [names[index] for index in range(last + 1)]


def _data_root(dataset_dir: Path, yaml_text: str) -> tuple[Path, str, str]:
    path_value = ""
    train = "images/train"
    val = "images/val"
    for line in yaml_text.splitlines():
        if line.startswith("path:"):
            path_value = line.split(":", 1)[1].strip()
        elif line.startswith("train:"):
            train = line.split(":", 1)[1].strip()
        elif line.startswith("val:"):
            val = line.split(":", 1)[1].strip()
    candidates = []
    if path_value:
        candidates.append(Path(path_value))
    candidates.append(dataset_dir / "data")
    candidates.append(dataset_dir)
    for candidate in candidates:
        if (candidate / train).is_dir() and (candidate / val).is_dir():
            return candidate, train, val
    raise AdaptiveClassificationError(f"could not find images under {dataset_dir}")


def _sample_id(split: str, stem: str, index: int) -> str:
    return f"{split}:{stem}:{index}"


def _revision(row: dict[str, object]) -> str:
    material = {key: value for key, value in row.items() if key != "revision"}
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


def import_yolo_dataset(
    dataset_dir: Path,
    output_dir: Path,
    *,
    pad_fraction: float = 0.15,
    minimum_side: int = 48,
    window_seconds: int = 120,
    max_image_bytes: int = _MAX_IMAGE_BYTES,
    max_image_pixels: int = _MAX_IMAGE_PIXELS,
) -> dict[str, object]:
    """Convert detection boxes into a JSONL crop manifest."""

    dataset_dir = Path(dataset_dir)
    output_dir = Path(output_dir)
    _refuse_secrets(dataset_dir)
    _refuse_secrets(output_dir)
    yaml_path = dataset_dir / "dataset.yaml"
    if not yaml_path.is_file():
        yaml_path = dataset_dir / "data.yaml"
    if not yaml_path.is_file():
        raise AdaptiveClassificationError(f"{dataset_dir} has no dataset.yaml")
    yaml_text = yaml_path.read_text(encoding="utf-8")
    class_names = _parse_names(yaml_text)
    root, train_relative, val_relative = _data_root(dataset_dir, yaml_text)
    output_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = []
    report: dict[str, object] = {
        "dataset": str(dataset_dir),
        "data_root": str(root),
        "class_names": class_names,
        "images": 0,
        "crops": 0,
        "empty_labels": 0,
        "missing_images": 0,
        "rejected_small": 0,
        "rejected_invalid": 0,
        "duplicate_hashes": [],
        "class_counts": {},
        "cross_split_groups": [],
    }
    seen_hashes: dict[str, str] = {}
    duplicate_hashes: list[str] = []
    class_counts: dict[str, int] = {}
    for split, relative in (("train", train_relative), ("val", val_relative)):
        image_dir = root / relative
        label_dir = root / "labels" / split
        if not label_dir.is_dir():
            raise AdaptiveClassificationError(f"missing label directory {label_dir}")
        label_paths = sorted(label_dir.rglob("*.txt"))
        for label_path in label_paths:
            resolved = label_path.resolve()
            if root.resolve() not in resolved.parents and resolved != root.resolve():
                raise AdaptiveClassificationError(f"label path escapes the dataset: {label_path}")
            image_path = _image_for_label(image_dir, label_path)
            report["images"] = int(report["images"]) + 1
            if image_path is None:
                report["missing_images"] = int(report["missing_images"]) + 1
                continue
            text = label_path.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                report["empty_labels"] = int(report["empty_labels"]) + 1
                continue
            try:
                encoded = image_path.read_bytes()
                if len(encoded) > max_image_bytes:
                    report["rejected_invalid"] = int(report["rejected_invalid"]) + 1
                    continue
                image = read_image(image_path, max_bytes=max_image_bytes, max_pixels=max_image_pixels)
            except (OSError, ValueError):
                report["rejected_invalid"] = int(report["rejected_invalid"]) + 1
                continue
            content_hash = hashlib.sha256(encoded).hexdigest()
            previous = seen_hashes.get(content_hash)
            if previous is not None and previous != image_path.name:
                duplicate_hashes.append(content_hash)
            seen_hashes[content_hash] = image_path.name
            group = group_for_filename(image_path.name, content_hash, window_seconds=window_seconds)
            height, width = image.shape[:2]
            kept_index = 0
            for line_number, line in enumerate(text.splitlines(), start=1):
                parts = line.split()
                if len(parts) < 5:
                    report["rejected_invalid"] = int(report["rejected_invalid"]) + 1
                    continue
                try:
                    class_id = int(float(parts[0]))
                    cx, cy, box_width, box_height = (float(part) for part in parts[1:5])
                except ValueError:
                    report["rejected_invalid"] = int(report["rejected_invalid"]) + 1
                    continue
                if class_id < 0 or class_id >= len(class_names):
                    report["rejected_invalid"] = int(report["rejected_invalid"]) + 1
                    continue
                box = yolo_box_to_pixels(
                    cx, cy, box_width, box_height, width, height,
                    pad_fraction=pad_fraction, minimum_side=minimum_side,
                )
                if box is None:
                    report["rejected_small"] = int(report["rejected_small"]) + 1
                    continue
                label = class_names[class_id]
                row: dict[str, object] = {
                    "sample_id": _sample_id(split, image_path.stem, kept_index),
                    "content_hash": content_hash,
                    "source_image": str(image_path),
                    "box": box.as_dict(),
                    "image_width": width,
                    "image_height": height,
                    "parent_label": label,
                    "proposed_label": label,
                    "verified_label": label,
                    "annotation_source": "yolo_dataset",
                    "review_status": "verified",
                    "group_id": group.group_id,
                    "split": split,
                    "camera": group.camera,
                    "timestamp": group.timestamp,
                    "preprocessing_version": CROP_PREPROCESS_VERSION,
                    "flagged_cross_split": False,
                    "source_line": line_number,
                }
                row["revision"] = _revision(row)
                rows.append(row)
                class_counts[label] = class_counts.get(label, 0) + 1
                kept_index += 1
    rows.sort(key=lambda item: str(item["sample_id"]))
    crossed = flag_cross_split_groups(rows)
    report["crops"] = len(rows)
    report["class_counts"] = dict(sorted(class_counts.items()))
    report["cross_split_groups"] = crossed
    report["duplicate_hashes"] = sorted(set(duplicate_hashes))
    manifest_path = output_dir / "samples.jsonl"
    with manifest_path.open("w", encoding="utf-8") as target:
        for row in rows:
            target.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
    (output_dir / "import-report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return report


def _image_for_label(image_dir: Path, label_path: Path) -> Path | None:
    for suffix in (".webp", ".jpg", ".jpeg", ".png", ".bmp"):
        candidate = image_dir / f"{label_path.stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def load_manifest(path: Path) -> list[dict[str, object]]:
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows
