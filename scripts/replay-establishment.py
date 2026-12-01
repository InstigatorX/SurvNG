#!/usr/bin/env python3
"""Replay incident establishment on stored evidence, read-only.

Re-runs this checkout's establishment rules on the samples each stored
decision used, and prints every event whose verdict would change. It opens
the database read-only and writes nothing, so it can run beside the service
from a separate checkout of a candidate branch:

    .venv/bin/python scripts/replay-establishment.py \\
        --db runtime/database/survng.sqlite3 \\
        --start 2026-11-30T23:40:00Z --end 2026-12-01T13:10:00Z

Limits:
- Boxes without a stamped role are not matched against the scene memory:
  the memory as it stood at the event's time is not stored.
- Samples stored before frame colour was recorded have no infrared flag.
  --assume-infrared CAMERA marks them infrared for that camera (use it only
  for night windows, when the camera was in infrared).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from survng.app.event_store.evidence import _objects  # noqa: E402
from survng.app.event_store.scene_acquisition import EventStoreSceneAcquisitionMixin  # noqa: E402
from survng.app.scene_zone_admission import evaluate_scene_establishment  # noqa: E402


def _epoch(value: str) -> float:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def _notice(qualification: dict, at: float) -> dict | None:
    """The notice establishment builds for a live event (event_store/scene_admission.py)."""
    if qualification.get("scene_discovery") or qualification.get("scene_confirmation"):
        return None
    source = qualification.get("trigger_source", "camera")
    notice = {"source": source if source in {"camera", "speech", "doorbell"} else "motion", "epoch": at}
    notice["features"] = qualification.get("features") if isinstance(qualification.get("features"), dict) else {}
    if isinstance(qualification.get("notice_activity_policy"), dict):
        notice["activity_policy"] = qualification["notice_activity_policy"]
    if isinstance(qualification.get("camera_semantics"), dict):
        notice["camera_semantics"] = qualification["camera_semantics"]
    if isinstance(qualification.get("camera_notice_admission"), dict):
        notice["camera_admission"] = qualification["camera_notice_admission"]
    return notice


def replay(conn: sqlite3.Connection, *, start: float, end: float, cameras: set[str],
           assume_infrared: set[str]) -> list[dict]:
    rows = conn.execute(
        "select e.id, e.camera_id, e.created_at, e.objects_json, d.verdict, d.reason, d.sample_ids_json "
        "from events e join scene_event_establishment x on x.event_id = e.id "
        "join scene_activity_decisions d on d.id = x.decision_id order by e.id"
    ).fetchall()
    results = []
    for row in rows:
        at = _epoch(row["created_at"])
        if not start <= at <= end or (cameras and row["camera_id"] not in cameras):
            continue
        objects = _objects(row["objects_json"])
        qualification = next((o.get("motion_qualification", {}) for o in objects
                              if o.get("status") == "motion_qualification"), {})
        policy = qualification.get("establishment_zone_policy")
        samples = EventStoreSceneAcquisitionMixin._sample_payloads(conn, json.loads(row["sample_ids_json"] or "[]"))
        if row["camera_id"] in assume_infrared:
            for sample in samples:
                sample["metadata"].setdefault("frame_monochrome", True)
        decision = evaluate_scene_establishment(
            samples, policy=policy if isinstance(policy, dict) else None,
            notice=_notice(qualification, at), event_key=str(row["created_at"]), observed_at_epoch=at,
        )
        results.append({
            "event_id": row["id"], "camera_id": row["camera_id"],
            "at": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"),
            "stored": f"{row['verdict']}/{row['reason']}",
            "replayed": f"{decision['status']}/{decision['reason']}",
            "changed": (row["verdict"] == "supported") != (decision["status"] == "supported"),
            "still_place": (decision.get("diagnostics") or {}).get("still_place_observation_ids") or [],
        })
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="runtime/database/survng.sqlite3")
    parser.add_argument("--start", required=True, help="UTC, e.g. 2026-11-30T23:40:00Z")
    parser.add_argument("--end", required=True)
    parser.add_argument("--camera", action="append", default=[], help="repeatable; default all cameras")
    parser.add_argument("--assume-infrared", action="append", default=[], metavar="CAMERA")
    parser.add_argument("--all", action="store_true", help="print unchanged events too")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    results = replay(conn, start=_epoch(args.start), end=_epoch(args.end),
                     cameras=set(args.camera), assume_infrared=set(args.assume_infrared))
    for item in results:
        if item["changed"] or args.all:
            print(f"{item['at']}  {item['camera_id']:<16} event {item['event_id']:<8} "
                  f"{item['stored']:<45} -> {item['replayed']}"
                  + (f"  still_place={len(item['still_place'])}" if item["still_place"] else ""))
    counts = Counter((item["camera_id"], item["changed"]) for item in results)
    print("\nevents replayed:", len(results))
    for camera in sorted({camera for camera, _ in counts}):
        print(f"  {camera:<16} changed {counts[(camera, True)]:>4} of {counts[(camera, True)] + counts[(camera, False)]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
