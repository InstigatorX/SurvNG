import assert from "node:assert/strict";

import {
  KIND_COLOURS, SHOW_BOXES_KEY, boxShapes, coverRequestWidth, ignoredReason, readShowBoxes, todayBoxShapes, writeShowBoxes,
} from "../src/shadowRun/boxes.mjs";

// Scaling: normalised boxes stay 0..1 of the picture (the overlay scales with it); bad boxes are left out.
const [person] = boxShapes([{ kind: "person", confidence: 0.87, box: [0.1, 0.2, 0.3, 0.8], in_zone: true, at_spot: false }]);
assert.deepEqual([person.x, person.y, Number(person.width.toFixed(3)), Number(person.height.toFixed(3))], [0.1, 0.2, 0.2, 0.6]);
assert.equal(person.label, "person 87%");
assert.equal(person.colour, KIND_COLOURS.person);
assert.ok(person.counted && !person.dashed && person.opacity === 1);
assert.deepEqual(boxShapes([{ kind: "person", box: [0.5, 0.5, 0.4, 0.6] }, { kind: "person", box: [] }]), []);
assert.equal(boxShapes([{ kind: "car", box: [-0.2, 0, 1.4, 0.5], confidence: 0.9 }])[0].width, 1);  // clamped to the picture

// Counted versus ignored: dashed and fainter, with the reason.
const shapes = boxShapes([
  { kind: "vehicle", confidence: 0.9, box: [0, 0, 0.5, 0.5], in_zone: true, at_spot: true },
  { kind: "person", confidence: 0.7, box: [0, 0, 0.5, 0.5], in_zone: false },
  { kind: "animal", confidence: 0.2, box: [0, 0, 0.5, 0.5], in_zone: true },
]);
assert.deepEqual(shapes.map((s) => [s.counted, s.dashed, s.opacity < 1]), [[false, true, true], [false, true, true], [false, true, true]]);
assert.deepEqual(shapes.map((s) => s.label), ["vehicle 90% · parked or staying", "person 70% · outside zones", "animal 20% · below floor"]);
assert.deepEqual(shapes.map((s) => s.colour), [KIND_COLOURS.vehicle, KIND_COLOURS.person, KIND_COLOURS.animal]);  // one colour per kind
assert.equal(ignoredReason({ confidence: 0.3 }, 0.4), "below floor");
// Only the zoomed (crop) pass saw it, no normal pass to back it up: dashed, faint, with the reason.
const [zoomed] = boxShapes([{ kind: "person", confidence: 0.92, box: [0.1, 0.1, 0.2, 0.4], in_zone: true, at_spot: false,
  found_by: "crop", ignored: "crop_unbacked" }]);
assert.ok(!zoomed.counted && zoomed.dashed && zoomed.opacity < 1);
assert.equal(zoomed.label, "person 92% · zoomed pass only");
assert.equal(boxShapes([{ kind: "person", confidence: 0.92, box: [0.1, 0.1, 0.2, 0.4], in_zone: true, found_by: "crop" }])[0].counted, true);  // backed

// Today's covers: the Incidents page's boxes, in the pixels of each object's detection frame.
const today = todayBoxShapes(
  [{ objectIndex: 0, label: "person", confidence: 0.91, x1: 89.6, y1: 67.2, x2: 268.8, y2: 604.8 },
   { objectIndex: 1, label: "car", confidence: 0.5, x1: 0, y1: 0, x2: 448, y2: 336 },
   { objectIndex: 2, label: "dog", confidence: 0.6, x1: 0, y1: 0, x2: 10, y2: 10 }],
  [{ detection_frame_width: 896, detection_frame_height: 672 },
   { detection_frame_width: 896, detection_frame_height: 672, incident_eligible: false },
   {}],  // no frame size: not drawn
);
assert.equal(today.length, 2);
assert.deepEqual([today[0].x, today[0].y].map((v) => Number(v.toFixed(3))), [0.1, 0.1]);
assert.equal(today[0].label, "person 91%");
assert.ok(today[1].dashed && today[1].label.endsWith("did not count") && today[1].colour === KIND_COLOURS.vehicle);

// Today's cover width: displayed width x pixel ratio, up to a fixed step, at most 1280.
assert.equal(coverRequestWidth(300, 1), 640);
assert.equal(coverRequestWidth(400, 2), 960);
assert.equal(coverRequestWidth(500, 2), 1280);
assert.equal(coverRequestWidth(900, 3), 1280);

// "Show boxes": on unless turned off; remembered; storage failures do not break the page.
const store = new Map();
const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
assert.equal(readShowBoxes(storage), true);
writeShowBoxes(storage, false);
assert.equal(store.get(SHOW_BOXES_KEY), "off");
assert.equal(readShowBoxes(storage), false);
assert.equal(readShowBoxes({ getItem() { throw new Error("blocked"); } }), true);
writeShowBoxes({ setItem() { throw new Error("blocked"); } }, true);
console.log("shadow run box tests passed");
