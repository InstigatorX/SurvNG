"""Reasons to refuse an association between scene subjects. Pure: no SQL, no store.

Each path that groups sightings has its own reason to propose an association.
The reasons to refuse one are the same for all of them and live here, with
the audit of what stored membership must satisfy. See
docs/engineering/subject-association-gate-and-split.md.
"""
from __future__ import annotations

import bisect
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field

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

# A track explains a sighting at its own time (path 8 and the repair): the
# sighting overlaps the track's box there by PLACE_OVERLAP, at a comparable
# size, centred within a share of the box's shorter side. Beyond the track's
# last or before its first sample only this close a sample says where it was.
# A detection overlapping another by RIVAL_OVERLAP in one frame is a second
# object there.
PLACE_OVERLAP = 0.65
PLACE_AREA_RATIO = 0.6
PLACE_CENTRE_SHORT_SIDE = 0.25
RIVAL_OVERLAP = 0.3
TRACK_END_SECONDS = 0.3
# A refinement key's sightings with no gap above this are one run.
RUN_GAP_SECONDS = 1.0
# The tracking states that report a finished tracking run.
FINISHED_TRACKING = frozenset({"complete", "completed", "interrupted"})

LOCKED = "locked"
SAME_INSTANT = "same_instant"
OFF_TRACK = "off_track"
REFUSALS = (LOCKED, SAME_INSTANT, OFF_TRACK)


def association_barrier(item):
    """The end of the recording gap this evidence was acquired after, if any."""
    try:
        return float(item.get("association_after_epoch"))
    except (TypeError, ValueError):
        return float("-inf")


def recording_gap_ends(gaps):
    return tuple(sorted({float(gap["end_epoch"]) for gap in gaps
                         if isinstance(gap, dict) and isinstance(gap.get("end_epoch"), (int, float))}))


def recording_span(epoch, gap_ends):
    """A sample exactly at the gap end is still on the earlier side."""
    return bisect.bisect_left(gap_ends, epoch)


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
        for position in range(start, len(seen)):
            other = seen[position]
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


# Geometry shared by path 8 (``_scene_absorb_explained_subjects``) and the repair.

def pass_of(track_key, item):
    """The pass that reported a sighting: its key's namespace within the event
    (a tracking run keeps its run), else its frame source."""
    parts = str(track_key or "").split(":")
    if len(parts) >= 4 and parts[1] == "tracking":
        return ":".join(parts[:4])
    if len(parts) >= 2 and parts[1]:
        return ":".join(parts[:2])
    if tracking_pass(track_key, item):
        return "tracking"
    return "untracked:" + str(item.get("frame_source") or "")


def tracking_pass(track_key, item):
    """Refinement always names its detections; a main-time detection without
    a key is the tracking pass's, untracked so far."""
    return (":tracking:" in str(track_key or "") or item.get("frame_source") == "tracking"
            or (not track_key and item.get("frame_source") == "recorded_main"))


def kin(label, other):
    """Vehicle detections are labelled loosely: a truck beside a car track is a rival."""
    return other == label or (label in VEHICLE_LABELS and other in VEHICLE_LABELS)


def place(item, expected):
    """Whether ``item`` lies where ``expected`` says its object was."""
    if overlap(item, expected) < PLACE_OVERLAP:
        return False
    try:
        a, b = normalized_box(item), normalized_box(expected)
    except (KeyError, TypeError, ValueError):
        return False
    area_a, area_b = (a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])
    if min(area_a, area_b) <= 0 or min(area_a, area_b) / max(area_a, area_b) < PLACE_AREA_RATIO:
        return False
    short = min(b[2] - b[0], b[3] - b[1])
    distance = math.hypot((a[0] + a[2] - b[0] - b[2]) / 2, (a[1] + a[3] - b[1] - b[3]) / 2)
    return distance <= PLACE_CENTRE_SHORT_SIDE * short


def single(observation_id, track_key, item, frame):
    """Whether no other detection of the same pass is beside ``item`` in its frame.

    One pass reports an object once a frame: another detection of the same
    pass beside this one there is a second object. A sighting with no key
    could be any pass's: assume the same. ``frame`` holds ``(id, key, item)``
    of every detection in the sighting's frame.
    """
    own = pass_of(track_key, item)
    for other_id, other_key, other in frame:
        if (other_id != observation_id
                and (not track_key or not other_key or pass_of(other_key, other) == own)
                and kin(item.get("label"), other.get("label"))
                and overlap(other, item) >= RIVAL_OVERLAP):
            return False
    return True


# The repair (slice 3): where each untracked main-recording sighting belongs,
# by the tracks of finished tracking. See "The repair rule" and "Repair plan"
# in docs/engineering/subject-association-gate-and-split.md.

PLACE, FOLLOW, DETACH = "place", "follow", "detach"
NEW_PREFIX = "new:"


@dataclass(frozen=True)
class RepairInput:
    sightings: tuple            # Sighting, every sighting of the episode
    events: Mapping             # observation id -> event id
    locked: frozenset           # subjects with association_locked or a label_override
    finished: frozenset         # events whose tracking state is in FINISHED_TRACKING
    gap_ends: tuple = ()        # recording gaps from the episode and its analysis job


@dataclass(frozen=True)
class Proposals:
    """Each placed or detached sighting's target, before the plan is finalised.

    A target is a subject id or ``"new:<id>"``: one new subject, named by
    the first sighting proposed into it, so the name is the same whichever
    events are later frozen.
    """
    targets: Mapping            # observation id -> target
    rules: Mapping              # observation id -> PLACE, FOLLOW or DETACH
    new_labels: Mapping         # "new:<id>" -> label
    unplaced: int               # judged sightings on no track and placed by no run
    index: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class RepairPlan:
    moves: tuple                # (observation id, target), in (epoch, id) order
    new_subjects: tuple         # ("new:<id>", label)
    unplaced: int
    counts: Mapping             # place, follow, detach, live_follow, dropped_same_instant

    def moves_by_event(self, events):
        grouped = {}
        for observation_id, target in self.moves:
            grouped.setdefault(events[observation_id], {})[observation_id] = target
        return grouped


class _Track:
    __slots__ = ("camera", "key", "samples", "times", "subject", "label", "reach", "run")

    def __init__(self, camera, key, samples):
        self.camera, self.key, self.samples = camera, key, samples
        self.times = [sample.epoch for sample in samples]
        subjects = {sample.subject for sample in samples}
        # A track split across subjects names none: it places nothing.
        self.subject = next(iter(subjects)) if len(subjects) == 1 else None
        self.label = samples[0].payload.get("label")
        self.reach = VEHICLE_REACH_SECONDS if self.label in VEHICLE_LABELS else OTHER_REACH_SECONDS
        self.run = pass_of(key, samples[0].payload)


class _Index:
    """The episode's sightings, by time, camera, subject and track."""

    def __init__(self, data):
        self.order = sorted(data.sightings, key=lambda s: (s.epoch, str(s.id)))
        self.by_id = {s.id: s for s in self.order}
        self.position = {s.id: index for index, s in enumerate(self.order)}
        self.by_subject = {}
        self.frames = {}
        for sighting in self.order:
            self.by_subject.setdefault(sighting.subject, []).append(sighting)
            self.frames.setdefault(sighting.camera, ([], []))
            self.frames[sighting.camera][0].append(sighting.epoch)
            self.frames[sighting.camera][1].append(sighting)
        # A single sample can be the only surviving record of a boundary.
        # Apply it to indirect moves too, even if neither follower carries it.
        cuts = {camera: set(data.gap_ends) for camera in self.frames}
        invalid = set()
        for s in self.order:
            if "association_after_epoch" in s.payload:
                end = association_barrier(s.payload)
                if end >= s.epoch:
                    # A stale stamp (e.g. a rewound cursor) cannot witness
                    # either side of the boundary, even at the exact cut.
                    invalid.add(s.id)
                elif math.isfinite(end):
                    cuts[s.camera].add(end)
        ends = {camera: sorted(values) for camera, values in cuts.items()}
        self.span = {s.id: (s.camera, recording_span(s.epoch, ends[s.camera])) for s in self.order}
        for observation_id in invalid:
            self.span[observation_id] = (None, observation_id)
        groups = {}
        for sighting in self.order:
            if tracked(sighting.key) and data.events.get(sighting.id) in data.finished:
                groups.setdefault((sighting.camera, sighting.key, data.events[sighting.id]), []).append(sighting)
        self.tracks = [_Track(camera, key, samples)
                       for (camera, key, _), samples in sorted(groups.items()) if len(samples) >= 2]
        # Tracks by camera and whole second, for every second a sighting
        # could be judged against them in.
        self.buckets = {}
        for track in self.tracks:
            low = math.floor(track.times[0] - OTHER_REACH_SECONDS - TRACK_END_SECONDS)
            high = math.floor(track.times[-1] + OTHER_REACH_SECONDS + TRACK_END_SECONDS)
            for second in range(low, high + 1):
                self.buckets.setdefault((track.camera, second), []).append(track)
        self.locked = data.locked

    def in_frame(self, camera, epoch):
        times, seen = self.frames.get(camera, ((), ()))
        start = bisect.bisect_left(times, epoch - SAME_INSTANT_SECONDS)
        for other in seen[start:]:
            if other.epoch > epoch + SAME_INSTANT_SECONDS:
                break
            yield other

    def near_tracks(self, sighting):
        return self.buckets.get((sighting.camera, math.floor(sighting.epoch)), ())

    def is_main(self, sighting):
        return clock_class(sighting.payload) == "main"


def _same_instant_pair(a, b):
    return (a.camera == b.camera and abs(a.epoch - b.epoch) <= SAME_INSTANT_SECONDS
            and same_clock(a.payload, b.payload) and overlap(a.payload, b.payload) < SAME_INSTANT_OVERLAP)


def _rival(index, track, sample, cache):
    """Whether another object is near ``track``'s sample in its frame.

    A detection of the track's own tracking run with another key, or a
    main-time detection with no key, of a kin label. A keyless detection
    that the place test puts on the sample is the track's own object. A
    detection of another tracking run is not a rival: a second run sees the
    same object again.
    """
    name = (track.camera, track.key, sample.id)
    if name not in cache:
        found = False
        for other in index.in_frame(track.camera, sample.epoch):
            if other.id == sample.id or not kin(track.label, other.payload.get("label")):
                continue
            if tracked(other.key):
                if other.key == track.key or pass_of(other.key, other.payload) != track.run:
                    continue
            elif other.key or clock_class(other.payload) != "main":
                continue
            if overlap(other.payload, sample.payload) < RIVAL_OVERLAP:
                continue
            if not other.key and place(other.payload, sample.payload):
                continue
            found = True
            break
        cache[name] = found
    return cache[name]


def _on_track(index, sighting, track, cache):
    """Whether ``sighting`` lies on ``track`` (path 8's test for one sighting)."""
    item = sighting.payload
    if item.get("label") != track.label:
        return False
    start = bisect.bisect_left(track.times, sighting.epoch - SAME_INSTANT_SECONDS)
    same = []
    for sample in track.samples[start:]:
        if sample.epoch > sighting.epoch + SAME_INSTANT_SECONDS:
            break
        same.append(sample)
    if same:
        # The tracking pass reports an object once a frame: its other
        # detection in that frame is another object.
        if tracking_pass(sighting.key, item):
            return False
        if not all(index.span[sighting.id] == index.span[sample.id] and place(item, sample.payload) for sample in same):
            return False
        return not _rival(index, track, same[0], cache)
    before = track.samples[start - 1] if start > 0 else None
    after = track.samples[start] if start < len(track.samples) else None
    if before is not None and after is not None:
        if sighting.epoch - before.epoch > track.reach or after.epoch - sighting.epoch > track.reach:
            return False
        expected = box_between(before.payload, after.payload,
                               (sighting.epoch - before.epoch) / (after.epoch - before.epoch))
        frames = (before, after)
    else:
        edge = before or after
        if edge is None or abs(edge.epoch - sighting.epoch) > TRACK_END_SECONDS:
            return False
        expected, frames = edge.payload, (edge,)
    if expected is None or not place(item, expected):
        return False
    return all(index.span[sighting.id] == index.span[sample.id] and not _rival(index, track, sample, cache)
               for sample in frames)


def _off_track(index, sighting, track):
    """Whether ``sighting`` breaks I1 or I2 against ``track``."""
    if sighting.camera != track.camera:
        return False
    start = bisect.bisect_left(track.times, sighting.epoch - SAME_INSTANT_SECONDS)
    for sample in track.samples[start:]:
        if sample.epoch > sighting.epoch + SAME_INSTANT_SECONDS:
            break
        if index.span[sighting.id] == index.span[sample.id] and _same_instant_pair(sighting, sample):
            return True
    found = next(_off_tracks([sighting], {(track.camera, track.key): (track.samples, track.times)}), None)
    if found is None:
        return False
    _, _, before, after, _ = found
    return index.span[before.id] == index.span[sighting.id] == index.span[after.id]


def repair_proposals(data):
    """Rules 1 to 3 for each untracked main sighting of an unlocked subject, and the detach targets.

    None of it depends on another sighting's move, so it runs once.
    """
    index = _Index(data)
    locked = data.locked
    rival_cache = {}
    # Which tracks each untracked main sighting is on, whatever its subject:
    # rule 2 reads them for the other sightings of a run.
    on = {}
    for sighting in index.order:
        if tracked(sighting.key) or not index.is_main(sighting):
            continue
        tracks = [track for track in index.near_tracks(sighting) if _on_track(index, sighting, track, rival_cache)]
        if tracks and not single(sighting.id, sighting.key, sighting.payload,
                                 ((o.id, o.key, o.payload) for o in index.in_frame(sighting.camera, sighting.epoch))):
            tracks = []
        on[sighting.id] = tracks
    runs = {}
    by_key = {}
    for sighting in index.order:
        if sighting.key and not tracked(sighting.key):
            by_key.setdefault((index.span[sighting.id], sighting.key), []).append(sighting)
    for seen in by_key.values():
        run = [seen[0]]
        for previous, sighting in zip(seen, seen[1:]):
            if sighting.epoch - previous.epoch > RUN_GAP_SECONDS:
                for member in run:
                    runs[member.id] = run
                run = []
            run.append(sighting)
        for member in run:
            runs[member.id] = run

    def one_subject(tracks):
        subjects = {track.subject for track in tracks}
        if len(subjects) != 1:
            return None
        subject = next(iter(subjects))
        return subject if subject is not None and subject not in locked else None

    targets, rules, detached, unplaced = {}, {}, [], 0
    for sighting in index.order:
        if sighting.id not in on or sighting.subject in locked:
            continue
        tracks = on[sighting.id]
        target = rule = None
        if tracks:
            target = one_subject(tracks)
            rule = PLACE if target is not None else None
        else:
            others = [track for member in runs.get(sighting.id, ()) if member.id != sighting.id
                      for track in on.get(member.id, ())]
            target = one_subject(others) if others else None
            if target is not None and not any(kin(sighting.payload.get("label"), track.label) for track in others):
                target = None
            if target is not None and any(track.subject == target and _off_track(index, sighting, track)
                                          for track in index.near_tracks(sighting)):
                target = None
            rule = FOLLOW if target is not None else None
            if target is None:
                unplaced += 1
        if target is None and any(track.subject == sighting.subject and _off_track(index, sighting, track)
                                  for track in index.near_tracks(sighting)):
            detached.append(sighting)
            continue
        if target is not None and target != sighting.subject:
            targets[sighting.id], rules[sighting.id] = target, rule

    # Detach targets: an existing subject without tracks holding only this
    # key's main sightings, if exactly one fits; else one new subject per key
    # and source subject; a sighting with no key, or one at the same instant
    # as an earlier sighting with the same target, gets its own.
    key_subjects = {}
    for subject, seen in index.by_subject.items():
        if subject in locked or any(tracked(s.key) for s in seen):
            continue
        main = [s for s in seen if index.is_main(s)]
        keys = {s.key for s in main}
        if len(keys) == 1 and main and main[0].key and len({index.span[s.id] for s in main}) == 1:
            key_subjects.setdefault((index.span[main[0].id], main[0].key), []).append(subject)
    groups, members, new_labels = {}, {}, {}
    for sighting in detached:
        label = sighting.payload.get("label")
        chosen = None
        if sighting.key:
            fits = []
            for subject in key_subjects.get((index.span[sighting.id], sighting.key), ()):
                if subject == sighting.subject:
                    continue
                seen = index.by_subject[subject]
                if not any(index.is_main(s) and kin(label, s.payload.get("label")) for s in seen):
                    continue
                nearby = [s for s in seen if abs(s.epoch - sighting.epoch) <= OTHER_REACH_SECONDS]
                if not assignment_verdict(sighting, nearby):
                    fits.append(subject)
            if len(fits) == 1 and not any(_same_instant_pair(sighting, other) for other in members.get(fits[0], ())):
                chosen = fits[0]
                members.setdefault(chosen, []).append(sighting)
        if chosen is None:
            group = (sighting.subject, sighting.key, index.span[sighting.id] if sighting.key else sighting.id)
            # A key that boxed two objects in one frame: the later one gets a
            # subject of its own, here and above. Together the same-instant
            # check would drop both, and a second run, with other subjects
            # changed by the first, could then move one of them (I8).
            if any(_same_instant_pair(sighting, other) for other in members.get(group, ())):
                group = (sighting.subject, sighting.key, sighting.id)
            if group not in groups:
                groups[group] = NEW_PREFIX + str(sighting.id)
                new_labels[groups[group]] = label
            members.setdefault(group, []).append(sighting)
            chosen = groups[group]
        targets[sighting.id], rules[sighting.id] = chosen, DETACH
    ordered = {observation_id: targets[observation_id]
               for observation_id in sorted(targets, key=lambda o: index.position[o])}
    return Proposals(ordered, {o: rules[o] for o in ordered}, new_labels, unplaced, index)


def finalize_plan(data, proposals, frozen_events=frozenset()):
    """The moves to apply, with followers, after the same-instant check.

    Sightings of ``frozen_events`` do not move. Every rule here only
    removes moves, and what it reads about other moves is fixed by the
    proposals, so freezing more events never adds or retargets a move.
    """
    index = proposals.index if proposals.index is not None else repair_proposals(data).index
    events, frozen = data.events, frozenset(frozen_events)
    raw = proposals.targets

    def follow_sources(moves):
        # An unlocked subject whose every main sighting moves, all to one target.
        found = {}
        for subject in dict.fromkeys(index.by_id[o].subject for o in moves):
            if subject in index.locked:
                continue
            main = [s for s in index.by_subject[subject] if index.is_main(s)]
            targets = {moves.get(s.id) for s in main}
            if main and len(targets) == 1 and None not in targets:
                found[subject] = next(iter(targets))
        return found

    # Only the tracks supporting this move count. An unrelated run of
    # the same target cannot vouch for a different label or recording span.
    def followers(subject):
        seen = index.by_subject[subject]
        labels = {}
        for s in seen:
            if proposals.rules.get(s.id) in (PLACE, FOLLOW):
                labels.setdefault(index.span[s.id], set()).add(s.payload.get("label"))
        return [s for s in seen if not index.is_main(s)
                and any(kin(label, s.payload.get("label")) for label in labels.get(index.span[s.id], ()))]

    # Fixed by the proposals: every sighting that may move into each target.
    potential = follow_sources(raw)
    incoming = {}
    for observation_id, target in raw.items():
        incoming.setdefault(target, set()).add(observation_id)
    for subject, target in potential.items():
        incoming.setdefault(target, set()).update(s.id for s in followers(subject))

    def meets_incoming(sighting, target):
        members = incoming.get(target, ())
        return any(other.id in members and other.id != sighting.id and _same_instant_pair(sighting, other)
                   for other in index.in_frame(sighting.camera, sighting.epoch))

    def meets_stayer(sighting, target, moving):
        if target.startswith(NEW_PREFIX):
            return False
        return any(other.subject == target and other.id not in moving and other.id != sighting.id
                   and _same_instant_pair(sighting, other)
                   for other in index.in_frame(sighting.camera, sighting.epoch))

    dropped = {o for o, target in raw.items() if meets_incoming(index.by_id[o], target)}
    blocked = {subject for subject, target in potential.items()
               if any(meets_incoming(s, target) for s in followers(subject))}
    while True:
        main = {o: target for o, target in raw.items() if o not in dropped and events.get(o) not in frozen}
        sources = {subject: target for subject, target in follow_sources(main).items() if subject not in blocked}
        follow = {s.id: target for subject, target in sources.items() for s in followers(subject)
                  if events.get(s.id) not in frozen}
        moving = {**main, **follow}
        new_dropped = {o for o, target in main.items() if meets_stayer(index.by_id[o], target, moving)}
        # A follower that meets a sighting staying in its target holds back
        # all of its source's followers, frozen ones included.
        new_blocked = {subject for subject, target in sources.items()
                       if any(meets_stayer(s, target, moving) for s in followers(subject))}
        if not new_dropped and not new_blocked:
            break
        dropped |= new_dropped
        blocked |= new_blocked
    ordered = sorted(moving.items(), key=lambda pair: index.position[pair[0]])
    # New subjects are numbered by their first sighting in the plan.
    used = list(dict.fromkeys(target for _, target in ordered if target.startswith(NEW_PREFIX)))
    counts = {PLACE: 0, FOLLOW: 0, DETACH: 0, "live_follow": len(follow),
              "dropped_same_instant": sum(1 for o in dropped if events.get(o) not in frozen)}
    for observation_id in main:
        counts[proposals.rules[observation_id]] += 1
    return RepairPlan(
        moves=tuple(ordered),
        new_subjects=tuple((name, proposals.new_labels[name]) for name in used),
        unplaced=proposals.unplaced,
        counts=counts,
    )


def repair_plan(data):
    return finalize_plan(data, repair_proposals(data))
