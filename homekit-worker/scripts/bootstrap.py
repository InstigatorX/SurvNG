#!/usr/bin/env python3
"""Publish the locked worker release, or pack its audited HAP dependency."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "d0359d529de18ef318b09a74b71380a879023ec4"
SHA256 = "1e0ef3238dffe9251487fd29d8b58255ad93ce693f23a0621eb493993da261dd"


def run(*args: str, cwd: Path = ROOT) -> None:
    subprocess.run(args, cwd=cwd, check=True)


def prepare_hap() -> None:
    major = subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"], text=True).strip()
    if major not in ("24", "26"):
        raise SystemExit("Node.js 24 or 26 is required; use npm exec --package=node@26 -- python3 scripts/bootstrap.py")
    cache = ROOT / ".cache"
    cache.mkdir(exist_ok=True)
    with urllib.request.urlopen(f"https://codeload.github.com/seydx/HAP-NodeJS/tar.gz/{COMMIT}", timeout=60) as response:
        archive = response.read()
    if hashlib.sha256(archive).hexdigest() != SHA256:
        raise SystemExit("HAP source checksum mismatch")
    source = cache / f"HAP-NodeJS-{COMMIT}"
    if source.exists():
        shutil.rmtree(source)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(cache, filter="data")
    # Upstream's own lock pins build tooling; no lifecycle scripts execute on install.
    run("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=source)
    run("npm", "run", "build", cwd=source)
    packed = json.loads(subprocess.check_output(
        ["npm", "pack", "--ignore-scripts", "--json", "--pack-destination", str(cache)], cwd=source, text=True,
    ))[0]["filename"]
    (cache / packed).replace(cache / "hap-nodejs.tgz")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hap-only", action="store_true", help="pack the pinned HAP dependency for the builder")
    if parser.parse_args().hap_only:
        prepare_hap()
        return
    node = shutil.which("node")
    run(sys.executable, "-m", "survng.app.homekit_build", "--root", str(ROOT),
        *(["--node", node] if node else []), cwd=ROOT.parent)


if __name__ == "__main__":
    main()
