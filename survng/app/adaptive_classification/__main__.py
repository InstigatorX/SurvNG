"""Command line for dataset import and a local classifier training run."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .contracts import ANIMAL_LABEL_MAP, ANIMAL_PIPELINE, Thresholds
from .openvino_extractor import OpenVinoPackageExtractor
from .reference import ReferenceExtractor
from .train import train_classifier
from .yolo_import import import_yolo_dataset, load_manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m survng.app.adaptive_classification")
    commands = parser.add_subparsers(dest="command", required=True)

    importer = commands.add_parser("import-yolo")
    importer.add_argument("--dataset", type=Path, required=True)
    importer.add_argument("--output", type=Path, required=True)
    importer.add_argument("--pad", type=float, default=0.15)
    importer.add_argument("--min-side", type=int, default=48)
    importer.add_argument("--window-seconds", type=int, default=120)

    trainer = commands.add_parser("train")
    trainer.add_argument("--manifest", type=Path, required=True)
    trainer.add_argument("--output", type=Path, required=True)
    trainer.add_argument("--seed", type=int, default=0)
    trainer.add_argument("--extractor", type=Path)
    trainer.add_argument("--allow-reference", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "import-yolo":
        report = import_yolo_dataset(
            args.dataset,
            args.output,
            pad_fraction=args.pad,
            minimum_side=args.min_side,
            window_seconds=args.window_seconds,
        )
        print(json.dumps(report, sort_keys=True))
        return 0
    if args.extractor is not None and args.allow_reference:
        parser.error("--extractor and --allow-reference cannot be combined")
    if args.extractor is not None:
        extractor = OpenVinoPackageExtractor(args.extractor)
        allow_reference = False
    else:
        extractor = ReferenceExtractor()
        allow_reference = args.allow_reference
    result = train_classifier(
        load_manifest(args.manifest),
        ANIMAL_PIPELINE,
        ANIMAL_LABEL_MAP,
        extractor,
        args.output,
        seed=args.seed,
        allow_reference=allow_reference,
        thresholds=Thresholds(minimum_score=0.0, minimum_margin=0.0, minimum_prototype_cosine=-1.0),
    )
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("state") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
