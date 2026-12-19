#!/usr/bin/env python3
"""Print incident analysis cost from a runtime status snapshot, safe to share.

    ./survngctl status --compact | scripts/analysis-cost-report.py > analysis-cost.json

Keeps only the per-stage cost counters. Cameras are numbered in id order;
their names and ids are left out.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from survng.app.analysis_cost import shareable_report  # noqa: E402


def main() -> int:
    status = json.load(sys.stdin)
    json.dump(shareable_report(status), sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
