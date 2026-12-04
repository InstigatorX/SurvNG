"""Process entry for one classification import or training job."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .service import worker_main


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        print("usage: python -m survng.app.adaptive_classification.worker REQUEST", file=sys.stderr)
        return 2
    request = json.loads(Path(arguments[0]).read_text(encoding="utf-8"))
    worker_main(str(request["kind"]), dict(request["payload"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
