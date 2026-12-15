// The Timeline player's view of its picture: how far it is zoomed and which
// point of the frame sits at the centre of the player. A person sets it by
// hand (wheel, pinch, drag), or Follow sets it from where tracked objects are.
//
// A view is { scale, cx, cy }: `scale` 1 shows the whole picture, and
// (cx, cy) is the frame point at the centre of the player, each 0..1 of the
// frame. A layout is the player's size and the size the whole picture is
// drawn at inside it (contained, so one of the two matches the player).
// Boxes are { x1, y1, x2, y2 }, each 0..1 of the frame.
import { incidentEpisodeClips } from "./incidentScene.mjs";
import { incidentReplayTracking, storedObjectTracks, trackFrameAt } from "./objectTrackReplay.mjs";

export const FULL_VIEW = Object.freeze({ scale: 1, cx: 0.5, cy: 0.5 });
export const MANUAL_MAX_SCALE = 6;
export const FOLLOW_MAX_SCALE = 4;
// Room left around the followed objects, as a share of an object's larger side.
// Stored tracks are sampled about twice a second, so the picture must leave
// room for where an object is between samples.
export const FOLLOW_PADDING = 0.5;
// Below this a zoom is not worth the movement.
export const FOLLOW_MIN_SCALE = 1.15;
// How long the view stays put after the last followed object is gone.
export const FOLLOW_HOLD_SECONDS = 1.5;
// A detection is followed once it has moved, and for this long after it stops.
export const DETECTION_MOVING_HOLD_MS = 4000;
// A detection is the object seen before when it is within this share of the
// frame's diagonal of it (or twice the object's own size, if that is more).
const DETECTION_REACH = 0.12;
// An object the detector has not reported for this long is forgotten.
export const DETECTION_LOST_MS = 1500;
// Stored tracks are known ahead of the picture: frame where each object is going too.
export const FOLLOW_LOOKAHEAD_SECONDS = 0.6;
// A stored track with no sample for this long was lost and found again:
// nothing says where the object was in between, so nothing is followed there.
export const FOLLOW_TRACK_GAP_SECONDS = 3;
// Stored tracks start and end a little outside the incident's own times.
export const FOLLOW_INCIDENT_MARGIN_SECONDS = 20;

const clamp = (value, minimum, maximum) => Math.max(minimum, Math.min(maximum, value));
const positive = (value) => (Number.isFinite(Number(value)) && Number(value) > 0 ? Number(value) : 0);

/** The player's layout for a picture of `frame` size, or null when unknown. */
export function followLayout(stage, frame) {
  const stageWidth = positive(stage?.width);
  const stageHeight = positive(stage?.height);
  const frameWidth = positive(frame?.width);
  const frameHeight = positive(frame?.height);
  if (!stageWidth || !stageHeight || !frameWidth || !frameHeight) return null;
  const fit = Math.min(stageWidth / frameWidth, stageHeight / frameHeight);
  return { stageWidth, stageHeight, pictureWidth: frameWidth * fit, pictureHeight: frameHeight * fit };
}

/** `view` kept inside the picture: no zoom below 1, no empty margin beyond the letterbox. */
export function clampView(view, layout, maxScale = MANUAL_MAX_SCALE) {
  const scale = clamp(Number(view?.scale) || 1, 1, maxScale);
  if (!layout || scale <= 1) return { ...FULL_VIEW };
  const axis = (centre, picture, stage) => {
    const visible = stage / (scale * picture);
    // The zoomed picture is still narrower than the player: keep it centred.
    if (visible >= 1) return 0.5;
    return clamp(Number.isFinite(centre) ? centre : 0.5, visible / 2, 1 - visible / 2);
  };
  return {
    scale,
    cx: axis(Number(view.cx), layout.pictureWidth, layout.stageWidth),
    cy: axis(Number(view.cy), layout.pictureHeight, layout.stageHeight),
  };
}

/** The CSS transform (about the player's centre) that shows `view`. */
export function viewTransform(view, layout) {
  if (!layout || !(view?.scale > 1)) return { scale: 1, x: 0, y: 0 };
  return {
    scale: view.scale,
    x: -view.scale * (view.cx - 0.5) * layout.pictureWidth,
    y: -view.scale * (view.cy - 0.5) * layout.pictureHeight,
  };
}

/** The frame point under a point of the player (pixels from its top left). */
export function stagePointToFrame(point, view, layout) {
  if (!layout) return null;
  const scale = Math.max(1, Number(view?.scale) || 1);
  const cx = scale > 1 ? view.cx : 0.5;
  const cy = scale > 1 ? view.cy : 0.5;
  return {
    x: cx + (point.x - layout.stageWidth / 2) / (scale * layout.pictureWidth),
    y: cy + (point.y - layout.stageHeight / 2) / (scale * layout.pictureHeight),
  };
}

/** `view` zoomed by `factor`, keeping the frame point under `point` where it is. */
export function zoomViewAround(view, layout, point, factor, maxScale = MANUAL_MAX_SCALE) {
  if (!layout) return { ...FULL_VIEW };
  const current = clampView(view, layout, maxScale);
  const scale = clamp(current.scale * factor, 1, maxScale);
  const anchor = stagePointToFrame(point, current, layout);
  return clampView({
    scale,
    cx: anchor.x - (point.x - layout.stageWidth / 2) / (scale * layout.pictureWidth),
    cy: anchor.y - (point.y - layout.stageHeight / 2) / (scale * layout.pictureHeight),
  }, layout, maxScale);
}

/** `view` dragged by (dx, dy) pixels: the picture moves with the pointer. */
export function panView(view, layout, dx, dy, maxScale = MANUAL_MAX_SCALE) {
  if (!layout) return { ...FULL_VIEW };
  const current = clampView(view, layout, maxScale);
  if (current.scale <= 1) return current;
  return clampView({
    scale: current.scale,
    cx: current.cx - dx / (current.scale * layout.pictureWidth),
    cy: current.cy - dy / (current.scale * layout.pictureHeight),
  }, layout, maxScale);
}

/** The view that frames every box in `boxes`, with room around them. */
export function followTargetView(boxes, layout, { maxScale = FOLLOW_MAX_SCALE, padding = FOLLOW_PADDING } = {}) {
  if (!layout || !boxes?.length) return { ...FULL_VIEW };
  const x1 = Math.min(...boxes.map((box) => box.x1));
  const y1 = Math.min(...boxes.map((box) => box.y1));
  const x2 = Math.max(...boxes.map((box) => box.x2));
  const y2 = Math.max(...boxes.map((box) => box.y2));
  if (![x1, y1, x2, y2].every(Number.isFinite) || x2 <= x1 || y2 <= y1) return { ...FULL_VIEW };
  // Pad in drawn pixels: frame fractions are not the same length both ways.
  const width = (x2 - x1) * layout.pictureWidth;
  const height = (y2 - y1) * layout.pictureHeight;
  // Room is by the size of an object, not of the group: two people far
  // apart need no more of it than one.
  const room = padding * Math.max(...boxes.map((box) => Math.max((box.x2 - box.x1) * layout.pictureWidth, (box.y2 - box.y1) * layout.pictureHeight)));
  const scale = Math.min(layout.stageWidth / (width + 2 * room), layout.stageHeight / (height + 2 * room), maxScale);
  if (scale < FOLLOW_MIN_SCALE) return { ...FULL_VIEW };
  return clampView({ scale, cx: (x1 + x2) / 2, cy: (y1 + y2) / 2 }, layout, maxScale);
}

/** `current` moved toward `target` over `seconds`: quick to pan, slower to zoom. */
export function advanceView(current, target, seconds, { panSeconds = 0.4, zoomSeconds = 0.7 } = {}) {
  const dt = Math.max(0, Number(seconds) || 0);
  const from = { scale: Math.max(1, Number(current?.scale) || 1), cx: current?.cx ?? 0.5, cy: current?.cy ?? 0.5 };
  const to = { scale: Math.max(1, Number(target?.scale) || 1), cx: target?.cx ?? 0.5, cy: target?.cy ?? 0.5 };
  const pan = 1 - Math.exp(-dt / panSeconds);
  const zoom = 1 - Math.exp(-dt / zoomSeconds);
  // Zoom in ratios, so that 1x to 2x takes as long as 2x to 4x.
  let scale = Math.exp(Math.log(from.scale) + (Math.log(to.scale) - Math.log(from.scale)) * zoom);
  // Zoomed out the centre does not show: start from the target's, so a zoom
  // in does not sweep across the picture from the middle.
  const fromCx = from.scale <= 1.001 ? to.cx : from.cx;
  const fromCy = from.scale <= 1.001 ? to.cy : from.cy;
  // Zooming out to the whole picture the centre no longer matters: hold it,
  // rather than drift to the middle while the picture shrinks.
  const holdCentre = to.scale <= 1;
  let cx = holdCentre ? fromCx : fromCx + (to.cx - fromCx) * pan;
  let cy = holdCentre ? fromCy : fromCy + (to.cy - fromCy) * pan;
  if (Math.abs(scale - to.scale) < 0.002) scale = to.scale;
  if (scale <= 1) return { ...FULL_VIEW };
  if (!holdCentre && Math.abs(cx - to.cx) < 0.0005) cx = to.cx;
  if (!holdCentre && Math.abs(cy - to.cy) < 0.0005) cy = to.cy;
  return { scale, cx, cy };
}

export function sameView(a, b) {
  return Math.abs(a.scale - b.scale) < 0.0005 && Math.abs(a.cx - b.cx) < 0.0002 && Math.abs(a.cy - b.cy) < 0.0002;
}

/** The subject to lock onto at a frame point: the smallest box that holds it. */
export function subjectAtPoint(subjects, point) {
  if (!point) return null;
  return (subjects || [])
    .filter(({ box }) => point.x >= box.x1 && point.x <= box.x2 && point.y >= box.y1 && point.y <= box.y2)
    .sort((a, b) => (a.box.x2 - a.box.x1) * (a.box.y2 - a.box.y1) - (b.box.x2 - b.box.x1) * (b.box.y2 - b.box.y1))[0] || null;
}

/** The boxes to frame: the locked subject while it is on show, else all of them. */
export function followedSubjects(subjects, lockedId) {
  if (lockedId != null) {
    const locked = subjects.filter((subject) => subject.id === lockedId);
    if (locked.length) return locked;
  }
  return subjects;
}

function historyMoved(history) {
  if (history.length < 2) return false;
  const first = history[0];
  const firstX = (first[1] + first[3]) / 2;
  const firstY = (first[2] + first[4]) / 2;
  let travel = 0;
  let smallest = Infinity;
  let largest = 0;
  let diagonal = 0;
  for (const sample of history) {
    const width = sample[3] - sample[1];
    const height = sample[4] - sample[2];
    travel = Math.max(travel, Math.hypot((sample[1] + sample[3]) / 2 - firstX, (sample[2] + sample[4]) / 2 - firstY));
    smallest = Math.min(smallest, width * height);
    largest = Math.max(largest, width * height);
    diagonal += Math.hypot(width, height) / history.length;
  }
  // Across the picture, or toward or away from the camera.
  return travel >= diagonal * 0.5 || largest >= smallest * 1.5;
}

/**
 * The stored tracks of one incident on one camera, ready to follow: null when
 * the incident holds none. `incident` is a Timeline incident or its detail.
 */
export function followTrackSets(incident, cameraId) {
  if (!incident || !cameraId) return null;
  const sets = [];
  const seen = new Set();
  for (const episode of incidentEpisodeClips(incident)) {
    if (!episode.clip || episode.camera_id !== cameraId) continue;
    const replay = incidentReplayTracking(episode.clip, incident);
    const tracking = replay?.object_tracking;
    const width = positive(tracking?.frame_width);
    const height = positive(tracking?.frame_height);
    if (!width || !height) continue;
    const tracks = storedObjectTracks(replay).flatMap((track) => {
      const history = track.boxHistory;
      if (!history.length) return [];
      // An episode longer than one clip repeats its tracks in each part.
      const key = `${track.replay_key || track.trackId}:${history[0][0]}:${history.at(-1)[0]}:${history.length}`;
      if (seen.has(key)) return [];
      seen.add(key);
      // One object, in the stretches it was really seen.
      const stretches = [[]];
      for (const sample of history) {
        const stretch = stretches.at(-1);
        if (stretch.length && sample[0] - stretch.at(-1)[0] > FOLLOW_TRACK_GAP_SECONDS) stretches.push([sample]);
        else stretch.push(sample);
      }
      const moved = historyMoved(history);
      return stretches.map((stretch) => ({
        id: `stored:${key}`, label: String(track.label || "object"), boxHistory: stretch, trajectory: [], recoveryHistory: [],
        start: stretch[0][0], end: stretch.at(-1)[0], moved,
      }));
    });
    if (tracks.length) sets.push({ width, height, sampleFps: positive(tracking.sample_fps) || 2, tracks });
  }
  return sets.length ? sets : null;
}

/** Whether stored tracks say what is in the picture at `epoch` (so nothing else need look). */
export function storedTracksCover(sets, epoch, marginSeconds = 2) {
  if (!Number.isFinite(epoch)) return false;
  return (sets || []).some((set) => set.tracks.some((track) => epoch >= track.start - marginSeconds && epoch <= track.end + marginSeconds));
}

/**
 * What stored tracks show at `epoch`: [{ id, label, box }]. Tracks that never
 * moved (a parked car) are left out while one that did is on show.
 */
export function storedSubjectsAt(sets, epoch, holdSeconds = 1) {
  const subjects = [];
  for (const set of sets || []) {
    for (const track of set.tracks) {
      if (epoch < track.start || epoch > track.end + holdSeconds) continue;
      const frame = trackFrameAt(track, epoch, { holdSeconds, sampleFps: set.sampleFps });
      if (!frame) continue;
      subjects.push({
        id: track.id, label: track.label, moved: track.moved,
        box: {
          x1: clamp(frame.box[0] / set.width, 0, 1), y1: clamp(frame.box[1] / set.height, 0, 1),
          x2: clamp(frame.box[2] / set.width, 0, 1), y2: clamp(frame.box[3] / set.height, 0, 1),
        },
      });
    }
  }
  const usable = subjects.filter(({ box }) => box.x2 > box.x1 && box.y2 > box.y1);
  const moving = usable.filter((subject) => subject.moved);
  return (moving.length ? moving : usable).map(({ id, label, box }) => ({ id, label, box }));
}

/** `subjects` widened to where each will be shortly (`ahead`), so a view that trails them still holds them. */
export function withLookahead(subjects, ahead) {
  const later = new Map((ahead || []).map((subject) => [subject.id, subject.box]));
  return subjects.map((subject) => {
    const next = later.get(subject.id);
    if (!next) return subject;
    return {
      ...subject,
      box: {
        x1: Math.min(subject.box.x1, next.x1), y1: Math.min(subject.box.y1, next.y1),
        x2: Math.max(subject.box.x2, next.x2), y2: Math.max(subject.box.y2, next.y2),
      },
    };
  });
}

/** A fresh memory for movingDetectionSubjects: what the detector has seen, and where. */
export function createDetectionGate() {
  return { objects: [], nextId: 1 };
}

/**
 * Which detections to follow. The detector reports everything it sees in a
 * frame, parked cars included, so only what has moved is followed.
 *
 * `gate` (createDetectionGate, kept between calls) remembers each object.
 * Follow asks the detector only a few times a second, and a car crosses much
 * of the picture between two answers, so a detection is taken for the nearest
 * remembered object of its kind within a generous reach, not for an
 * overlapping one. `detections` hold a `label` and a `box` in pixels of `frame`.
 */
export function movingDetectionSubjects(gate, detections, frame, now) {
  const width = positive(frame?.width);
  const height = positive(frame?.height);
  if (!width || !height) {
    gate.objects = [];
    return [];
  }
  const seen = (detections || []).flatMap((detection) => {
    const box = detection?.box;
    if (!box || !(box.x2 > box.x1) || !(box.y2 > box.y1)) return [];
    return [{
      label: String(detection.label || "object"), box,
      x: (box.x1 + box.x2) / 2, y: (box.y1 + box.y2) / 2,
      area: (box.x2 - box.x1) * (box.y2 - box.y1), diagonal: Math.hypot(box.x2 - box.x1, box.y2 - box.y1),
    }];
  });
  const pairs = [];
  gate.objects.forEach((object, objectIndex) => {
    seen.forEach((detection, detectionIndex) => {
      if (object.label !== detection.label) return;
      const distance = Math.hypot(detection.x - object.x, detection.y - object.y);
      const reach = Math.max(2 * Math.max(object.diagonal, detection.diagonal), DETECTION_REACH * Math.hypot(width, height));
      const growth = detection.area / object.area;
      if (distance <= reach && growth >= 1 / 3 && growth <= 3) pairs.push({ objectIndex, detectionIndex, distance });
    });
  });
  pairs.sort((a, b) => a.distance - b.distance);
  const matched = new Map();
  const taken = new Set();
  for (const { objectIndex, detectionIndex } of pairs) {
    if (matched.has(detectionIndex) || taken.has(objectIndex)) continue;
    matched.set(detectionIndex, gate.objects[objectIndex]);
    taken.add(objectIndex);
  }
  const subjects = [];
  const objects = seen.map((detection, index) => {
    const object = matched.get(index) || { id: gate.nextId++, anchor: { x: detection.x, y: detection.y, area: detection.area }, movedAt: null };
    const { anchor } = object;
    if (Math.hypot(detection.x - anchor.x, detection.y - anchor.y) >= detection.diagonal * 0.3
      || detection.area >= anchor.area * 1.4 || detection.area <= anchor.area / 1.4) {
      // Measure the next movement from here, so a stop is noticed.
      object.anchor = { x: detection.x, y: detection.y, area: detection.area };
      object.movedAt = now;
    }
    Object.assign(object, { label: detection.label, x: detection.x, y: detection.y, area: detection.area, diagonal: detection.diagonal, seenAt: now });
    if (object.movedAt !== null && now - object.movedAt <= DETECTION_MOVING_HOLD_MS) {
      const { box } = detection;
      subjects.push({
        id: `detected:${object.id}`, label: object.label,
        box: { x1: clamp(box.x1 / width, 0, 1), y1: clamp(box.y1 / height, 0, 1), x2: clamp(box.x2 / width, 0, 1), y2: clamp(box.y2 / height, 0, 1) },
      });
    }
    return object;
  });
  // An object the detector missed this time is remembered a little longer.
  gate.objects = [...objects, ...gate.objects.filter((object, index) => !taken.has(index) && now - object.seenAt <= DETECTION_LOST_MS)];
  return subjects.filter(({ box }) => box.x2 > box.x1 && box.y2 > box.y1);
}

/** The camera's incidents that may hold tracks for `epoch`, nearest first (at most `limit`). */
export function followIncidentsAt(incidents, cameraId, epoch, limit = 3) {
  if (!Number.isFinite(epoch) || !cameraId) return [];
  return (incidents || []).flatMap((incident) => {
    if (incident?.camera_id !== cameraId) return [];
    const start = Number.isFinite(Number(incident.start_epoch)) ? Number(incident.start_epoch)
      : Date.parse(incident.start_at || incident.created_at || "") / 1000;
    const lastEpoch = Number(incident.last_epoch);
    const endAt = Date.parse(incident.end_at || "") / 1000;
    const end = Number.isFinite(lastEpoch) ? lastEpoch : Number.isFinite(endAt) ? endAt : start;
    if (!Number.isFinite(start)) return [];
    if (epoch < start - FOLLOW_INCIDENT_MARGIN_SECONDS || epoch > Math.max(start, end) + FOLLOW_INCIDENT_MARGIN_SECONDS) return [];
    return [{ incident, distance: epoch < start ? start - epoch : epoch > end ? epoch - end : 0 }];
  }).sort((a, b) => a.distance - b.distance).slice(0, limit).map(({ incident }) => incident);
}
