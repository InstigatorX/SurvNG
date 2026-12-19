"""Reasons to refuse an association between scene subjects. Pure: no SQL, no store.

Each path that groups sightings has its own reason to propose an association.
The reasons to refuse one are the same for all of them and live here, with
the audit of what stored membership must satisfy. See
docs/engineering/subject-association-gate-and-split.md.
"""
from __future__ import annotations

import bisect
import json

# One frame: sightings this close on one camera show one instant.
SAME_INSTANT_SECONDS = 0.01
# One object has one place at one instant: two boxes of it there overlap by
# at least this.
SAME_INSTANT_OVERLAP = 0.5
# A sighting between two samples of a track is off the track when it overlaps
# the track's interpolated box by less than this. The samples must be this
# close on each side, by the track's label: a vehicle moves further between
# samples, so its track says where it was only across a shorter gap.
OFF_TRACK_OVERLAP = 0.3
VEHICLE_REACH_SECONDS = 0.6
OTHER_REACH_SECONDS = 1.0
VEHICLE_LABELS = frozenset({"car", "truck", "bus", "motorcycle", "bicycle", "vehicle"})
# The main recording and the live stream stamp their frames on different
# clocks, up to about a second apart. A sighting of one is never compared
# with a sighting of the other as one instant. A sighting that names neither
# (stored before the field existed) is compared with both, as it always was.
MAIN_CLOCK_SOURCES = frozenset({"recorded_main", "tracking"})
LIVE_CLOCK_SOURCES = frozenset({"live_fast_path", "live_discovery", "live_fallback"})

LOCKED = "locked"
SAME_INSTANT = "same_instant"
OFF_TRACK = "off_track"
REFUSALS = (LOCKED, SAME_INSTANT, OFF_TRACK)


def overlap(a, b):
    try:
        aa, bb = a["box"], b["box"]
        def normalized(box, item):
            w, h = float(item.get("detection_frame_width") or 1), float(item.get("detection_frame_height") or 1)
            return [float(box[k]) / (w if k.startswith("x") else h) for k in ("x1", "y1", "x2", "y2")]
        ax, ay, ar, ab = normalized(aa, a)
        bx, by, br, bb = normalized(bb, b)
        area = max(0, min(ar, br) - max(ax, bx)) * max(0, min(ab, bb) - max(ay, by))
        return area / max(1e-10, (ar-ax)*(ab-ay)+(br-bx)*(bb-by)-area)
    except (KeyError, TypeError, ValueError):
        return 0.0


def normalized_box(item):
    box = item["box"]
    w = float(item.get("detection_frame_width") or 1) or 1.0
    h = float(item.get("detection_frame_height") or 1) or 1.0
    return [float(box[k]) / (w if k.startswith("x") else h) for k in ("x1", "y1", "x2", "y2")]


def box_between(before, after, fraction):
    """The box a subject would have part-way between two of its sightings."""
    try:
        left, right = normalized_box(before), normalized_box(after)
    except (KeyError, TypeError, ValueError):
        return None
    return {"box": dict(zip(("x1", "y1", "x2", "y2"),
                            (a + (b - a) * fraction for a, b in zip(left, right))))}


class Sighting:
    """One stored sighting as the rules read it.

    ``payload`` may be the stored JSON text: it is decoded only when a rule
    needs the box, which most sightings of a large subject never do.
    """
    __slots__ = ("id", "subject", "camera", "epoch", "key", "_payload")

    def __init__(self, id, subject, camera, epoch, key, payload):
        self.id, self.subject, self.camera = id, subject, camera
        self.epoch, self.key, self._payload = float(epoch), str(key or ""), payload

    @property
    def payload(self):
        if not isinstance(self._payload, dict):
            try:
                decoded = json.loads(self._payload)
            except (TypeError, ValueError):
                decoded = None
            self._payload = decoded if isinstance(decoded, dict) else {}
        return self._payload


def clock_class(payload):
    """``"main"``, ``"live"``, or ``""`` for a sighting that names neither clock."""
    source = payload.get("frame_source")
    if source in MAIN_CLOCK_SOURCES:
        return "main"
    return "live" if source in LIVE_CLOCK_SOURCES else ""


def same_clock(a, b):
    """Whether two sightings' timestamps can be compared as instants."""
    return {clock_class(a), clock_class(b)} != {"main", "live"}


def untrusted_live(payload):
    """A live sighting whose frame is not known to show what the main recording shows.

    Its box is not evidence of a place in the main recording's frame: it
    may attach to a subject seen within the direct window, but it never
    extends a subject the main recording saw beyond that window, and it never
    shows that such a subject was elsewhere when a main sighting is judged.
    Against other live sightings it is in their own frame and counts as usual.
    """
    return clock_class(payload) == "live" and payload.get("frame_geometry_trusted") is False


def same_frame_evidence(new, stored):
    """Whether a stored sighting stamped in ``new``'s frame shows where its subject was then.

    Across the two clocks one timestamp is not one instant, so such a
    sighting is only a place seen about then. An untrusted live sighting is
    the exception: a main-recording sighting at its stamp still says where
    that subject was. Its own box cannot place it beside that subject, and
    without this a live sighting of one person continues another person's
    subject when that person stood there just before and after.
    """
    return same_clock(new, stored) or (untrusted_live(new) and clock_class(stored) == "main")


def tracked(key):
    return ":tracking:" in str(key or "")


def _reach(samples):
    # The track's label decides, read from its first sample as the rule that
    # joins subjects a track explains reads it.
    return VEHICLE_REACH_SECONDS if samples[0].payload.get("label") in VEHICLE_LABELS else OTHER_REACH_SECONDS


def _inexact(*payloads):
    return any(payload.get("frame_timestamp_exact") is False for payload in payloads)


def _same_instant_conflicts(left, right):
    """Pairs, one of each side, that show two places at one instant."""
    cameras = {}
    for other in right:
        cameras.setdefault(other.camera, []).append(other)
    cameras = {camera: (seen, [other.epoch for other in seen])
               for camera, seen in ((camera, sorted(seen, key=lambda s: s.epoch)) for camera, seen in cameras.items())}
    for sighting in left:
        seen, times = cameras.get(sighting.camera, ((), ()))
        # The widened range finds the frame; abs() stays exact.
        start = bisect.bisect_left(times, sighting.epoch - 2 * SAME_INSTANT_SECONDS)
        for other in seen[start:]:
            if other.epoch > sighting.epoch + 2 * SAME_INSTANT_SECONDS:
                break
            if (other.id == sighting.id or abs(other.epoch - sighting.epoch) > SAME_INSTANT_SECONDS
                    or not same_clock(sighting.payload, other.payload)):
                continue
            shared = overlap(sighting.payload, other.payload)
            if shared < SAME_INSTANT_OVERLAP:
                yield sighting, other, shared


def tracks_of(sightings):
    """Each track's samples in time order, by camera and tracking key.

    One sample is a detection, not a path: nothing lies between its samples.
    """
    tracks = {}
    for sighting in sightings:
        if tracked(sighting.key):
            tracks.setdefault((sighting.camera, sighting.key), []).append(sighting)
    return {name: (samples, [sample.epoch for sample in samples])
            for name, samples in ((name, sorted(samples, key=lambda s: s.epoch)) for name, samples in tracks.items())
            if len(samples) >= 2}


def _off_tracks(sightings, tracks):
    """Main-recording sightings that lie between a track's samples, away from it.

    Only a sighting that names the main recording's clock is judged: a live
    sighting may be a second off, and one that names no clock is not trusted
    to be on the track's. The samples must be within the track's reach on
    both sides, whatever the sighting's own label.
    """
    if not tracks:
        return
    cameras = {}
    for (camera, key), track in tracks.items():
        cameras.setdefault(camera, []).append((key, *track))
    for sighting in sightings:
        for key, samples, times in cameras.get(sighting.camera, ()):
            if sighting.key == key:
                continue
            index = bisect.bisect_left(times, sighting.epoch)
            if index == 0 or index == len(times):
                continue
            before, after = samples[index - 1], samples[index]
            lead, lag = sighting.epoch - before.epoch, after.epoch - sighting.epoch
            # A sample in the sighting's own frame is the same-instant rule's.
            if min(lead, lag) <= SAME_INSTANT_SECONDS or max(lead, lag) > OTHER_REACH_SECONDS:
                continue
            item = sighting.payload
            if clock_class(item) != "main" or max(lead, lag) > _reach(samples):
                continue
            expected = box_between(before.payload, after.payload, lead / (lead + lag))
            if expected is None:
                continue
            shared = overlap(item, expected)
            if shared < OFF_TRACK_OVERLAP:
                yield sighting, key, before, after, shared


def join_verdict(left, right, *, locked=False):
    """Why two subjects' sightings cannot be one subject's; ``""`` when they can.

    ``left`` and ``right`` are the two subjects' sightings. Sightings far
    from every sighting of the other side in time decide nothing and may be
    left out.
    """
    if locked:
        return LOCKED
    left, right = list(left), list(right)
    if next(_same_instant_conflicts(left, right), None) is not None:
        return SAME_INSTANT
    for one, other in ((left, right), (right, left)):
        if next(_off_tracks(one, tracks_of(other)), None) is not None:
            return OFF_TRACK
    return ""


def assignment_verdict(sighting, subject):
    """Why one new sighting cannot join a subject; ``""`` when it can.

    ``subject`` is the subject's sightings around the new one's time: within
    ``OTHER_REACH_SECONDS`` decides everything. The new sighting may not show
    two places at one instant with the subject, nor lie between two samples
    of one of its tracks away from it. A single sighting is never a track,
    so the reverse test has nothing to judge.
    """
    subject = list(subject)
    if next(_same_instant_conflicts([sighting], subject), None) is not None:
        return SAME_INSTANT
    if next(_off_tracks([sighting], tracks_of(subject)), None) is not None:
        return OFF_TRACK
    return ""


def audit_subjects(sightings, locked=()):
    """What the stored membership of unlocked subjects breaks.

    ``same_instant``: two sightings of one subject in one frame, apart.
    ``off_track``: a main-recording sighting between two samples of one of
    its subject's tracks, away from the track. A violation whose timestamps
    are not all exact is marked: it may be a fault of the timestamp.
    """
    locked = set(locked)
    subjects = {}
    for sighting in sightings:
        if sighting.subject not in locked:
            subjects.setdefault(sighting.subject, []).append(sighting)
    same_instant, off_track = [], []
    for subject, seen in subjects.items():
        reported = set()
        for sighting, other, shared in _same_instant_conflicts(seen, seen):
            pair = tuple(sorted((str(sighting.id), str(other.id))))
            if pair in reported:
                continue
            reported.add(pair)
            same_instant.append({
                "subject": subject, "observations": list(pair), "epoch": sighting.epoch,
                "overlap": round(shared, 4), "inexact": _inexact(sighting.payload, other.payload),
            })
        for sighting, key, before, after, shared in _off_tracks(seen, tracks_of(seen)):
            off_track.append({
                "subject": subject, "observation": sighting.id, "track_key": key, "epoch": sighting.epoch,
                "overlap": round(shared, 4),
                "inexact": _inexact(sighting.payload, before.payload, after.payload),
            })
    return {
        "subjects": len(subjects),
        "sightings": sum(len(seen) for seen in subjects.values()),
        "same_instant": same_instant,
        "off_track": off_track,
        "inexact": sum(entry["inexact"] for entry in (*same_instant, *off_track)),
    }
