#!/usr/bin/env python3
"""Replay incident establishment on stored evidence, read-only.

Re-runs establishment on the samples each stored decision used, with this
checkout's rules and, given --baseline, with another checkout's rules, and
prints every event whose outcome differs between the two. Without
--baseline it compares with the verdict stored at the time. The database is
opened read-only and nothing is written, so it can run beside the service
from a separate checkout of a candidate branch:

    .venv/bin/python /tmp/candidate/scripts/replay-establishment.py \\
        --db runtime/database/survng.sqlite3 --baseline . \\
        --start 2026-11-30T23:40:00Z --end 2026-12-01T13:10:00Z

    # why one event comes out as it does:
    ... --event 174133

Limits:
- Boxes without a stamped role are matched against the scene memory as it
  is stored now. Its sightings are dated, so an earlier event counts only
  those before it, but a subject that has since expired is gone.
- Samples stored before frame colour was recorded have no infrared flag.
  --assume-infrared CAMERA marks them infrared for that camera (use it only
  for night windows, when the camera was in infrared).
- Policies stored before the parked-car double-check have no
  parked_double_check_seconds and are never held. --parked-double-check
  SECONDS assumes that value for them. A decision still held after its own
  samples is then settled on the event's later frames (as a later pass
  would), or confirmed at its deadline when none settles it.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]


def _epoch(value: str) -> float:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-4] + "Z"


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


def _evaluate(code: Path, args: argparse.Namespace) -> list[dict]:
    """Evaluate with the rules of the checkout at ``code`` (run in this process)."""
    sys.path.insert(0, str(code))
    from survng.app.event_store.evidence import _objects
    from survng.app.event_store.scene_acquisition import EventStoreSceneAcquisitionMixin
    from survng.app.event_store.scene_context import EventStoreSceneContextMixin
    from survng.app.scene_zone_admission import evaluate_scene_establishment
    try:
        from survng.app.scene_zone_admission import resolve_provisional_support, withdrawn_provisional_result
    except ImportError:  # a checkout without the parked-car double-check
        resolve_provisional_support = withdrawn_provisional_result = None

    conn = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    start, end = _epoch(args.start), _epoch(args.end)
    cameras, infrared = set(args.camera), set(args.assume_infrared)
    rows = conn.execute(
        "select e.id, e.camera_id, e.created_at, e.objects_json, d.verdict, d.reason, d.sample_ids_json "
        "from events e join scene_event_establishment x on x.event_id = e.id "
        "join scene_activity_decisions d on d.id = x.decision_id order by e.id"
    ).fetchall()
    memories: dict[str, object] = {}
    results = []
    for row in rows:
        at = _epoch(row["created_at"])
        if args.event:
            if row["id"] not in args.event:
                continue
        elif not start <= at <= end or (cameras and row["camera_id"] not in cameras):
            continue
        camera = row["camera_id"]
        if camera not in memories:
            memories[camera] = EventStoreSceneContextMixin.scene_context_snapshot(None, conn, camera)
        objects = _objects(row["objects_json"])
        qualification = next((o.get("motion_qualification", {}) for o in objects
                              if o.get("status") == "motion_qualification"), {})
        policy = qualification.get("establishment_zone_policy")
        if args.parked_double_check is not None and isinstance(policy, dict):
            policy = {**policy}
            policy.setdefault("parked_double_check_seconds", args.parked_double_check)
        samples = EventStoreSceneAcquisitionMixin._sample_payloads(conn, json.loads(row["sample_ids_json"] or "[]"))
        if camera in infrared:
            for sample in samples:
                sample["metadata"].setdefault("frame_monochrome", True)
        created = row["created_at"]
        decision = evaluate_scene_establishment(
            samples, policy=policy if isinstance(policy, dict) else None, notice=_notice(qualification, at),
            scene_context_memory=memories[camera],
            event_key=created.isoformat() if hasattr(created, "isoformat") else str(created or ""),
            observed_at_epoch=at,
        )
        held = decision.get("provisional") if isinstance(decision.get("provisional"), dict) else None
        settled = held.get("resolution") if held else None
        if held and not settled and resolve_provisional_support is not None:
            used = {str(sample.get("id")) for sample in samples}
            later = [str(r[0]) for r in conn.execute(
                "select s.id from acquired_sample_events x join acquired_samples s on s.id = x.sample_id "
                "where x.event_id = ? and s.captured_epoch > ? and s.captured_epoch <= ? order by s.captured_epoch",
                (row["id"], float(held["support_epoch"]), float(held["support_epoch"]) + float(held["hold_seconds"])),
            ) if str(r[0]) not in used]
            later_samples = EventStoreSceneAcquisitionMixin._sample_payloads(conn, later)
            outcome = resolve_provisional_support(held, samples + later_samples)
            if outcome == "withdraw":
                decision = withdrawn_provisional_result(decision, held)
                settled = "withdrawn by a later frame"
            else:
                settled = "confirmed by a later frame" if outcome == "confirm" else "confirmed at the deadline"
        elif settled:
            settled = f"{settled} by its own frames"
        item = {
            "event_id": row["id"], "camera_id": camera, "at": at,
            "stored": f"{row['verdict']}/{row['reason']}", "stored_supported": row["verdict"] == "supported",
            "replayed": f"{decision['status']}/{decision['reason']}",
            "supported": decision["status"] == "supported",
            "still_place": (decision.get("diagnostics") or {}).get("still_place_observation_ids") or [],
            "held": settled,
        }
        if args.event:
            item["supporting"] = decision.get("supporting_observation_ids") or []
            item["witnesses"] = decision.get("witnesses") or []
            item["samples"] = [{
                "at": sample.get("captured_epoch"), "status": sample.get("status"),
                "monochrome": (sample.get("metadata") or {}).get("frame_monochrome"),
                "witnesses": [{key: w.get(key) for key in ("kind", "normalized_displacement", "observation_ids")}
                              for w in (sample.get("metadata") or {}).get("activity_witnesses") or []],
                "observations": [{
                    "id": o.get("id"), "label": o.get("label"), "box": o.get("box"),
                    "role": o.get("activity_role"), "track": o.get("scene_track_key"),
                    "reasons": (o.get("activity_evidence") or {}).get("reasons"),
                } for o in sample.get("observations") or []],
            } for sample in samples]
        results.append(item)
    return results


def _run(code: Path, args: argparse.Namespace) -> list[dict]:
    """Evaluate in a fresh interpreter, so two checkouts never share imports."""
    command = [sys.executable, str(Path(__file__).resolve()), "--emit-json", "--code", str(code),
               "--db", args.db, "--start", args.start, "--end", args.end]
    for camera in args.camera:
        command += ["--camera", camera]
    for camera in args.assume_infrared:
        command += ["--assume-infrared", camera]
    for event in args.event:
        command += ["--event", str(event)]
    if args.parked_double_check is not None:
        command += ["--parked-double-check", str(args.parked_double_check)]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        sys.stderr.write(done.stderr)
        raise SystemExit(f"replay with {code} failed")
    return json.loads(done.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="runtime/database/survng.sqlite3")
    parser.add_argument("--start", default="1970-01-01T00:00:00Z", help="UTC, e.g. 2026-11-30T23:40:00Z")
    parser.add_argument("--end", default="2100-01-01T00:00:00Z")
    parser.add_argument("--camera", action="append", default=[], help="repeatable; default all cameras")
    parser.add_argument("--assume-infrared", action="append", default=[], metavar="CAMERA")
    parser.add_argument("--baseline", help="another checkout to compare with (e.g. the running one)")
    parser.add_argument("--event", action="append", type=int, default=[], help="explain one event; repeatable")
    parser.add_argument("--all", action="store_true", help="print unchanged events too")
    parser.add_argument("--parked-double-check", type=int, choices=(0, 3, 5, 10, 30), metavar="SECONDS",
                        help="assume this double-check time for policies stored without one")
    parser.add_argument("--emit-json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--code", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.emit_json:
        json.dump(_evaluate(Path(args.code), args), sys.stdout)
        return 0

    candidate = _run(HERE, args)
    baseline = {item["event_id"]: item for item in _run(Path(args.baseline).resolve(), args)} if args.baseline else {}
    label = "baseline" if args.baseline else "stored"
    if args.event:
        for item in candidate:
            before = baseline.get(item["event_id"])
            print(f"event {item['event_id']} {item['camera_id']} at {_iso(item['at'])}")
            print(f"  stored:    {item['stored']}")
            if before:
                print(f"  baseline:  {before['replayed']}")
            print(f"  candidate: {item['replayed']}  supporting={item['supporting']}  still_place={item['still_place']}")
            if item.get("held"):
                print(f"  double-check: held, {item['held']}")
            for sample in item["samples"]:
                print(f"  sample {_iso(sample['at'])} {sample['status']} monochrome={sample['monochrome']}")
                for witness in sample["witnesses"]:
                    print(f"    witness {witness['kind']} disp={witness['normalized_displacement']} on {witness['observation_ids']}")
                for o in sample["observations"]:
                    box = o["box"] or {}
                    print(f"    {o['id']} {o['label']} role={o['role']} reasons={o['reasons']} track={o['track']} "
                          f"box=({box.get('x1', 0):.0f},{box.get('y1', 0):.0f})-({box.get('x2', 0):.0f},{box.get('y2', 0):.0f})")
        return 0

    counts: Counter = Counter()
    held: Counter = Counter()
    for item in candidate:
        before = baseline.get(item["event_id"])
        was = before["supported"] if before else item["stored_supported"]
        was_text = before["replayed"] if before else item["stored"]
        changed = was != item["supported"]
        counts[(item["camera_id"], changed)] += 1
        if item.get("held"):
            held[(item["camera_id"], item["held"])] += 1
        if changed or args.all:
            print(f"{_iso(item['at'])}  {item['camera_id']:<16} event {item['event_id']:<8} "
                  f"{label} {was_text:<45} -> {item['replayed']}"
                  + (f"  still_place={len(item['still_place'])}" if item["still_place"] else "")
                  + (f"  held: {item['held']}" if item.get("held") else ""))
    print(f"\nevents replayed: {len(candidate)} (compared with the {label} outcome)")
    for camera in sorted({camera for camera, _ in counts}):
        print(f"  {camera:<16} changed {counts[(camera, True)]:>4} of {counts[(camera, True)] + counts[(camera, False)]}")
    if held:
        print("held by the parked-car double-check:")
        for (camera, how), count in sorted(held.items()):
            print(f"  {camera:<16} {count:>4} {how}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
