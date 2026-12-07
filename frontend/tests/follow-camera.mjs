// The Timeline player's view (zoom, pan, Follow): the pure geometry and the
// choice of what to follow.
//   node tests/follow-camera.mjs
import assert from "node:assert/strict";
import {
  DETECTION_LOST_MS, DETECTION_MOVING_HOLD_MS, FOLLOW_MAX_SCALE, FULL_VIEW, MANUAL_MAX_SCALE,
  advanceView, clampView, createDetectionGate, followIncidentsAt, followLayout, followTargetView, followTrackSets, followedSubjects,
  movingDetectionSubjects, panView, stagePointToFrame, storedSubjectsAt, storedTracksCover, subjectAtPoint,
  viewTransform, withLookahead, zoomViewAround,
} from "../src/followCamera.mjs";

const near = (actual, expected, message, tolerance = 1e-9) => assert.ok(Math.abs(actual - expected) <= tolerance, `${message}: ${actual} is not ${expected}`);

// Layout: a 16:9 picture fills a 16:9 player; in a taller player it is letterboxed.
const wide = followLayout({ width: 1600, height: 900 }, { width: 1920, height: 1080 });
assert.deepEqual(wide, { stageWidth: 1600, stageHeight: 900, pictureWidth: 1600, pictureHeight: 900 });
const tall = followLayout({ width: 1000, height: 1000 }, { width: 1920, height: 1080 });
near(tall.pictureHeight, 562.5, "a letterboxed picture keeps its shape");
assert.equal(followLayout({ width: 0, height: 900 }, { width: 1920, height: 1080 }), null, "no layout before the player has a size");
assert.equal(followLayout({ width: 1600, height: 900 }, null), null, "no layout before the picture's size is known");

// Clamping: never below the whole picture, never past the picture's edge.
assert.deepEqual(clampView({ scale: 0.5, cx: 0.9, cy: 0.9 }, wide), FULL_VIEW);
assert.deepEqual(clampView({ scale: 2, cx: 0, cy: 1 }, wide), { scale: 2, cx: 0.25, cy: 0.75 }, "a view at 2x stops with the picture's corner in the player's corner");
assert.equal(clampView({ scale: 99, cx: 0.5, cy: 0.5 }, wide).scale, MANUAL_MAX_SCALE);
// Letterboxed: at 1.5x the picture is still shorter than the player, so it
// stays centred that way and moves only sideways.
assert.deepEqual(clampView({ scale: 1.5, cx: 0.9, cy: 0.1 }, tall), { scale: 1.5, cx: 1 - 1 / 3, cy: 0.5 });

// Pillarboxed (a wider player than the picture): the same the other way round.
const pillar = followLayout({ width: 2000, height: 900 }, { width: 1920, height: 1080 });
near(pillar.pictureWidth, 1600, "a pillarboxed picture keeps its shape");
assert.deepEqual(clampView({ scale: 1.2, cx: 0.9, cy: 0.1 }, pillar), { scale: 1.2, cx: 0.5, cy: 1 / 2.4 }, "narrower than the player, the picture stays centred across");
near(stagePointToFrame({ x: 200, y: 450 }, FULL_VIEW, pillar).x, 0, "the picture's left edge is 200 px in");
near(followTargetView([{ x1: 0.45, y1: 0.4, x2: 0.55, y2: 0.6 }], pillar).scale, 900 / 360, "framing in a pillarboxed player");

// The transform puts the view's centre at the player's centre.
assert.deepEqual(viewTransform(FULL_VIEW, wide), { scale: 1, x: 0, y: 0 });
assert.deepEqual(viewTransform({ scale: 2, cx: 0.25, cy: 0.75 }, wide), { scale: 2, x: 800, y: -450 });

// Player point to frame point, and back through a zoom about that point.
assert.deepEqual(stagePointToFrame({ x: 0, y: 0 }, FULL_VIEW, wide), { x: 0, y: 0 });
assert.deepEqual(stagePointToFrame({ x: 800, y: 450 }, { scale: 2, cx: 0.25, cy: 0.75 }, wide), { x: 0.25, y: 0.75 });
const outside = stagePointToFrame({ x: 500, y: 10 }, FULL_VIEW, tall);
assert.ok(outside.y < 0, "a point in the letterbox is outside the frame");
const cursor = { x: 1200, y: 300 };
const before = stagePointToFrame(cursor, FULL_VIEW, wide);
const zoomedIn = zoomViewAround(FULL_VIEW, wide, cursor, 2);
assert.equal(zoomedIn.scale, 2);
const after = stagePointToFrame(cursor, zoomedIn, wide);
near(after.x, before.x, "the frame point under the cursor stays there while zooming");
near(after.y, before.y, "the frame point under the cursor stays there while zooming");
assert.deepEqual(zoomViewAround(zoomedIn, wide, cursor, 0.1), FULL_VIEW, "zooming out ends at the whole picture");
assert.equal(zoomViewAround(FULL_VIEW, wide, cursor, 100).scale, MANUAL_MAX_SCALE);

// Dragging moves the picture with the pointer, and stops at its edge.
const dragged = panView({ scale: 2, cx: 0.5, cy: 0.5 }, wide, 160, -90);
near(dragged.cx, 0.45, "a drag right shows more of the left");
near(dragged.cy, 0.55, "a drag up shows more of the bottom");
assert.deepEqual(panView({ scale: 2, cx: 0.5, cy: 0.5 }, wide, 99999, 0), { scale: 2, cx: 0.25, cy: 0.5 });
assert.deepEqual(panView(FULL_VIEW, wide, 100, 100), FULL_VIEW, "the whole picture cannot be dragged");

// Framing: room around the object, the larger side deciding.
const person = { x1: 0.45, y1: 0.4, x2: 0.55, y2: 0.6 };
const framed = followTargetView([person], wide);
// 160 x 180 px drawn; half the larger side (90 px) of room each way.
near(framed.scale, 900 / 360, "the object and its room fill the player's height");
near(framed.cx, 0.5, "the view centres on the object");
near(framed.cy, 0.5, "the view centres on the object");
assert.equal(followTargetView([{ x1: 0.5, y1: 0.5, x2: 0.51, y2: 0.52 }], wide).scale, FOLLOW_MAX_SCALE, "a distant object stops at the follow limit");
assert.deepEqual(followTargetView([{ x1: 0.05, y1: 0.1, x2: 0.9, y2: 0.95 }], wide), FULL_VIEW, "an object that fills the picture needs no zoom");
assert.deepEqual(followTargetView([], wide), FULL_VIEW);
assert.deepEqual(followTargetView([person], null), FULL_VIEW);
// Two objects far apart: both stay in view, so the view widens.
const both = followTargetView([{ x1: 0.1, y1: 0.4, x2: 0.2, y2: 0.6 }, { x1: 0.5, y1: 0.4, x2: 0.6, y2: 0.6 }], wide);
assert.ok(both.scale > 1 && both.scale < framed.scale, "two objects are framed together, wider than one");
near(both.cx, 0.35, "the view centres between two objects");
// At the picture's edge the view stops at the edge, keeping the object in it.
const corner = followTargetView([{ x1: 0, y1: 0, x2: 0.08, y2: 0.2 }], wide);
near(corner.cx, 1 / (2 * corner.scale), "the view stops at the picture's left edge");
near(corner.cy, 1 / (2 * corner.scale), "the view stops at the picture's top edge");

// Easing: toward the target, never past it, and settling on it.
const target = { scale: 2.5, cx: 0.3, cy: 0.6 };
let view = { ...FULL_VIEW };
view = advanceView(view, target, 1 / 60);
assert.ok(view.scale > 1 && view.scale < 2.5);
near(view.cx, 0.3, "a zoom in from the whole picture goes straight at the target");
for (let frame = 0; frame < 600; frame += 1) view = advanceView(view, target, 1 / 60);
assert.deepEqual(view, target, "the view settles on its target");
const moved = advanceView(target, { scale: 2.5, cx: 0.5, cy: 0.6 }, 0.1);
assert.ok(moved.cx > 0.3 && moved.cx < 0.5, "a pan eases toward its target");
let out = advanceView(target, FULL_VIEW, 0.1);
assert.ok(out.scale < 2.5 && out.scale > 1);
near(out.cx, 0.3, "zooming out holds the centre instead of drifting");
for (let frame = 0; frame < 600; frame += 1) out = advanceView(out, FULL_VIEW, 1 / 60);
assert.deepEqual(out, FULL_VIEW);
assert.deepEqual(advanceView(target, { scale: 2.5, cx: 0.5, cy: 0.6 }, 0), target, "no time, no movement");

// Choosing one object: the smallest box under the point.
const subjects = [
  { id: "car", label: "car", box: { x1: 0.2, y1: 0.2, x2: 0.8, y2: 0.8 } },
  { id: "person", label: "person", box: { x1: 0.4, y1: 0.4, x2: 0.5, y2: 0.6 } },
];
assert.equal(subjectAtPoint(subjects, { x: 0.45, y: 0.5 }).id, "person");
assert.equal(subjectAtPoint(subjects, { x: 0.7, y: 0.3 }).id, "car");
assert.equal(subjectAtPoint(subjects, { x: 0.9, y: 0.9 }), null);
assert.equal(subjectAtPoint(subjects, null), null);
assert.deepEqual(followedSubjects(subjects, "person").map(({ id }) => id), ["person"]);
assert.deepEqual(followedSubjects(subjects, null).map(({ id }) => id), ["car", "person"]);
assert.deepEqual(followedSubjects(subjects, "gone").map(({ id }) => id), ["car", "person"], "a lock on an object not on show frames them all");

// Stored tracks: a walking person and a parked car, as an incident holds them.
const T = 1_800_000_000;
const walk = Array.from({ length: 11 }, (_, index) => [T + index * 0.5, 100 + index * 60, 300, 160 + index * 60, 480]);
const parked = Array.from({ length: 11 }, (_, index) => [T + index * 0.5, 900 + (index % 2), 200, 1200, 400]);
const incident = {
  id: 77, camera_id: "gate", created_at: new Date(T * 1000).toISOString(), start_epoch: T, last_epoch: T + 5,
  object_tracking: {
    state: "complete", frame_width: 1280, frame_height: 720, sample_fps: 2,
    tracks: [
      { track_id: 1, label: "person", box: { x1: 700, y1: 300, x2: 760, y2: 480 }, box_history: walk },
      { track_id: 2, label: "car", box: { x1: 900, y1: 200, x2: 1200, y2: 400 }, box_history: parked },
    ],
  },
};
const sets = followTrackSets(incident, "gate");
assert.equal(sets.length, 1);
assert.deepEqual(sets[0].tracks.map(({ label, moved }) => [label, moved]), [["person", true], ["car", false]]);
assert.equal(followTrackSets(incident, "yard"), null, "another camera's incident holds nothing to follow here");
assert.equal(followTrackSets({ id: 5, camera_id: "gate", created_at: new Date(T * 1000).toISOString() }, "gate"), null, "an incident without tracks");
assert.equal(followTrackSets(null, "gate"), null);

assert.equal(storedTracksCover(sets, T - 5), false);
assert.equal(storedTracksCover(sets, T - 1), true, "covered from just before the first sample");
assert.equal(storedTracksCover(sets, T + 2.5), true);
assert.equal(storedTracksCover(sets, T + 9), false);
assert.equal(storedTracksCover(sets, NaN), false);
assert.equal(storedTracksCover([], T), false);

// Between two samples the box is where the object would be; the parked car is left out.
const midway = storedSubjectsAt(sets, T + 0.25);
assert.deepEqual(midway.map(({ label }) => label), ["person"]);
near(midway[0].box.x1, 130 / 1280, "a box between samples is interpolated", 1e-9);
near(midway[0].box.y2, 480 / 720, "boxes are fractions of the tracking frame", 1e-9);
assert.deepEqual(storedSubjectsAt(sets, T - 3), [], "nothing before the tracks begin");
assert.deepEqual(storedSubjectsAt(sets, T + 20), [], "nothing after the tracks end");
// Only the car on show: it is followed rather than nothing.
const carOnly = [{ ...sets[0], tracks: sets[0].tracks.filter((track) => track.label === "car") }];
assert.deepEqual(storedSubjectsAt(carOnly, T + 1).map(({ label }) => label), ["car"]);
// Where the person will be shortly is framed too.
const ahead = withLookahead(midway, storedSubjectsAt(sets, T + 0.85));
near(ahead[0].box.x1, 130 / 1280, "the lookahead keeps where the object is");
near(ahead[0].box.x2, (160 + 0.85 * 120) / 1280, "the lookahead adds where it is going", 1e-6);
assert.deepEqual(withLookahead(midway, []), midway);

// An episode longer than one clip repeats its events: its tracks are followed once.
const long = followTrackSets({
  ...incident, object_tracking: undefined, events: [incident],
  episodes: [{ id: "e1", camera_id: "gate", start_at: new Date((T - 100) * 1000).toISOString(), end_at: new Date((T + 1700) * 1000).toISOString(), event_ids: [77] }],
}, "gate");
assert.equal(long.flatMap((set) => set.tracks).length, 2, "tracks repeated across an episode's clips are kept once");

// A track lost and found again is followed where it was seen, not across the gap.
const resumed = followTrackSets({
  ...incident,
  object_tracking: { ...incident.object_tracking, tracks: [{
    track_id: 7, label: "person", box: { x1: 900, y1: 300, x2: 960, y2: 480 },
    box_history: [...walk.slice(0, 3), [T + 20, 900, 300, 960, 480], [T + 20.5, 930, 300, 990, 480]],
  }] },
}, "gate");
assert.equal(resumed[0].tracks.length, 2, "a long gap splits a track into the stretches it was seen");
assert.equal(new Set(resumed[0].tracks.map(({ id }) => id)).size, 1, "which stay one object");
assert.equal(storedTracksCover(resumed, T + 10), false, "the gap is not covered, so the detector may look");
assert.deepEqual(storedSubjectsAt(resumed, T + 10), [], "and nothing is followed across it");
assert.equal(storedSubjectsAt(resumed, T + 20.25).length, 1);

// The detector's answers: only what has moved is followed.
const frame = { width: 960, height: 540 };
const detected = (x) => [
  { label: "person", box: { x1: x, y1: 200, x2: x + 40, y2: 320 } },
  { label: "car", box: { x1: 600, y1: 100, x2: 800, y2: 220 } },
];
let gate = createDetectionGate();
assert.deepEqual(movingDetectionSubjects(gate, detected(100), frame, 0), [], "nothing is followed on first sight");
assert.deepEqual(movingDetectionSubjects(gate, detected(110), frame, 400), [], "a small shift is not movement");
const walking = movingDetectionSubjects(gate, detected(160), frame, 800);
assert.deepEqual(walking.map(({ label }) => label), ["person"], "the person who moved is followed; the parked car is not");
near(walking[0].box.x1, 160 / 960, "detections are fractions of the detector's frame");
const walker = walking[0].id;
assert.equal(movingDetectionSubjects(gate, detected(160), frame, 800 + DETECTION_MOVING_HOLD_MS).length, 1, "a person who stops is held for a while");
assert.equal(movingDetectionSubjects(gate, detected(160), frame, 801 + DETECTION_MOVING_HOLD_MS).length, 0, "and then let go");
assert.deepEqual(movingDetectionSubjects(gate, detected(230), frame, 6000).map(({ id }) => id), [walker], "and followed again, as the same object, on moving");
// Fast across the picture: between two answers a runner or a car moves
// further than its own width, and is still the same object.
for (const [width, step, what] of [[40, 70, "a runner"], [200, 150, "a car"]]) {
  gate = createDetectionGate();
  const ids = new Set();
  for (let sample = 0; sample < 5; sample += 1) {
    const x = 60 + sample * step;
    const found = movingDetectionSubjects(gate, [
      { label: "car", box: { x1: x, y1: 300, x2: x + width, y2: 420 } },
      { label: "car", box: { x1: 700, y1: 40, x2: 900, y2: 160 } },
    ], frame, sample * 450);
    assert.equal(found.length, sample ? 1 : 0, `${what} is followed from its second sighting (sample ${sample})`);
    found.forEach(({ id }) => ids.add(id));
  }
  assert.equal(ids.size, 1, `${what} stays one object, apart from the parked car of its kind`);
}
// Approaching the camera: the box grows where it stands.
gate = createDetectionGate();
movingDetectionSubjects(gate, [{ label: "person", box: { x1: 400, y1: 200, x2: 440, y2: 300 } }], frame, 0);
assert.equal(movingDetectionSubjects(gate, [{ label: "person", box: { x1: 395, y1: 190, x2: 445, y2: 310 } }], frame, 400).length, 1, "growing in place is movement");
// Missed for one answer, an object is still itself; gone for longer, it is forgotten.
gate = createDetectionGate();
movingDetectionSubjects(gate, detected(100), frame, 0);
const seenMoving = movingDetectionSubjects(gate, detected(160), frame, 400)[0].id;
assert.deepEqual(movingDetectionSubjects(gate, [], frame, 800), []);
assert.equal(movingDetectionSubjects(gate, detected(200), frame, 1200)[0].id, seenMoving, "one missed answer does not make a new object");
movingDetectionSubjects(gate, [], frame, 1600);
movingDetectionSubjects(gate, [], frame, 1200 + DETECTION_LOST_MS + 1);
assert.equal(gate.objects.length, 0, "an object not seen for a while is forgotten");
assert.deepEqual(movingDetectionSubjects(gate, detected(300), frame, 9000), [], "and a later one starts afresh");
assert.deepEqual(movingDetectionSubjects(createDetectionGate(), detected(100), null, 0), [], "no frame size, nothing to place");
// A person is not taken for a car that was there.
gate = createDetectionGate();
movingDetectionSubjects(gate, [{ label: "car", box: { x1: 100, y1: 200, x2: 300, y2: 320 } }], frame, 0);
assert.deepEqual(movingDetectionSubjects(gate, [{ label: "person", box: { x1: 260, y1: 200, x2: 300, y2: 320 } }], frame, 400), [], "another kind of object is a new object");

// Which incidents may hold tracks for a time: this camera's, near that time.
const incidents = [
  { id: 1, camera_id: "gate", start_epoch: T, last_epoch: T + 30 },
  { id: 2, camera_id: "yard", start_epoch: T, last_epoch: T + 30 },
  { id: 3, camera_id: "gate", start_epoch: T + 600, last_epoch: T + 620 },
  { id: 4, camera_id: "gate", start_at: new Date((T + 40) * 1000).toISOString() },
];
assert.deepEqual(followIncidentsAt(incidents, "gate", T + 10).map(({ id }) => id), [1]);
assert.deepEqual(followIncidentsAt(incidents, "gate", T + 35).map(({ id }) => id), [1, 4], "incidents just before and after, nearest first");
assert.deepEqual(followIncidentsAt(incidents, "gate", T - 15).map(({ id }) => id), [1], "tracks begin a little before an incident does");
assert.deepEqual(followIncidentsAt(incidents, "gate", T + 300), []);
assert.deepEqual(followIncidentsAt(incidents, "gate", NaN), []);
assert.deepEqual(followIncidentsAt(incidents, "", T), []);
assert.equal(followIncidentsAt(Array.from({ length: 9 }, (_, index) => ({ id: index, camera_id: "gate", start_epoch: T, last_epoch: T + 30 })), "gate", T + 5).length, 3, "no more than a few incidents are asked for at once");

console.log("Follow camera checks passed.");
