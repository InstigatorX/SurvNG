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

    # each track's movement in those events, by its centre and by its edges:
    ... --event 174347 --tracks

Limits:
- Boxes without a stamped role are matched against the scene memory as it
  is stored now. Its sightings are dated, so an earlier event counts only
  those before it, but a subject that has since expired is gone.
- Samples stored before frame colour was recorded have no infrared flag.
  --assume-infrared CAMERA marks them infrared for that camera (use it only
  for night windows, when the camera was in infrared).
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
        item = {
            "event_id": row["id"], "camera_id": camera, "at": at,
            "stored": f"{row['verdict']}/{row['reason']}", "stored_supported": row["verdict"] == "supported",
            "replayed": f"{decision['status']}/{decision['reason']}",
            "supported": decision["status"] == "supported",
            "still_place": (decision.get("diagnostics") or {}).get("still_place_observation_ids") or [],
        }
        if args.tracks:
            item["tracks"] = _track_motion(samples)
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


def _track_motion(samples: list[dict]) -> list[dict]:
    """Each track's movement from its stored boxes, by its centre and by its edges."""
    from survng.app.object_motion import (
        MINIMUM_PATH_RATIO,
        PATH_MOVEMENT_SCALE,
        _movement_threshold,
        edge_anchored_motion,
        estimate_object_motion,
    )

    tracks: dict[str, dict[float, tuple]] = {}
    for sample in samples:
        metadata = sample.get("metadata") or {}
        for o in sample.get("observations") or []:
            box, key = o.get("box"), o.get("scene_track_key")
            width = o.get("detection_frame_width") or metadata.get("frame_width")
            height = o.get("detection_frame_height") or metadata.get("frame_height")
            try:
                values = (float(box["x1"]) / float(width), float(box["y1"]) / float(height),
                          float(box["x2"]) / float(width), float(box["y2"]) / float(height))
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            if key:
                tracks.setdefault(str(key), {})[float(sample["captured_epoch"])] = values
    result = []
    for key, by_time in sorted(tracks.items()):
        boxes = [(t, *by_time[t]) for t in sorted(by_time)]
        centre = estimate_object_motion([(t, (x1 + x2) / 2, (y1 + y2) / 2) for t, x1, y1, x2, y2 in boxes])
        edge = edge_anchored_motion(boxes)
        threshold = _movement_threshold(boxes[-1][1:])
        path = max(MINIMUM_PATH_RATIO, threshold * PATH_MOVEMENT_SCALE)

        def moving(m):
            return m.displacement_ratio >= threshold or m.excursion_ratio >= path

        result.append({
            "track": key, "frames": len(boxes), "threshold": threshold, "path_threshold": path,
            "centre": [centre.displacement_ratio, centre.excursion_ratio, moving(centre)],
            "edge": None if edge is None else [edge.displacement_ratio, edge.excursion_ratio, moving(edge)],
        })
    return result


def _run(code: Path, args: argparse.Namespace, *, tracks: bool = False) -> list[dict]:
    """Evaluate in a fresh interpreter, so two checkouts never share imports."""
    command = [sys.executable, str(Path(__file__).resolve()), "--emit-json", "--code", str(code),
               "--db", args.db, "--start", args.start, "--end", args.end]
    for camera in args.camera:
        command += ["--camera", camera]
    for camera in args.assume_infrared:
        command += ["--assume-infrared", camera]
    for event in args.event:
        command += ["--event", str(event)]
    if tracks:
        # Measured with this checkout only: a baseline may predate the edges.
        command.append("--tracks")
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
    parser.add_argument("--tracks", action="store_true",
                        help="with --event: each track's movement by its centre and by its edges")
    parser.add_argument("--emit-json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--code", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.emit_json:
        json.dump(_evaluate(Path(args.code), args), sys.stdout)
        return 0

    candidate = _run(HERE, args, tracks=args.tracks)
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
            for track in item.get("tracks") or []:
                edge = track["edge"]
                print(f"  track {track['track']} frames={track['frames']} threshold={track['threshold']:.4f} "
                      f"path={track['path_threshold']:.4f}  centre disp={track['centre'][0]:.4f} "
                      f"exc={track['centre'][1]:.4f} moving={track['centre'][2]}  edges "
                      + ("n/a (ends on a cut box)" if edge is None else
                         f"disp={edge[0]:.4f} exc={edge[1]:.4f} moving={edge[2]}"))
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
    for item in candidate:
        before = baseline.get(item["event_id"])
        was = before["supported"] if before else item["stored_supported"]
        was_text = before["replayed"] if before else item["stored"]
        changed = was != item["supported"]
        counts[(item["camera_id"], changed)] += 1
        if changed or args.all:
            print(f"{_iso(item['at'])}  {item['camera_id']:<16} event {item['event_id']:<8} "
                  f"{label} {was_text:<45} -> {item['replayed']}"
                  + (f"  still_place={len(item['still_place'])}" if item["still_place"] else ""))
    print(f"\nevents replayed: {len(candidate)} (compared with the {label} outcome)")
    for camera in sorted({camera for camera, _ in counts}):
        print(f"  {camera:<16} changed {counts[(camera, True)]:>4} of {counts[(camera, True)] + counts[(camera, False)]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
