import assert from "node:assert/strict";

import {
  agreementByIncident,
  agreementOf,
  at,
  buildLanes,
  closeText,
  detectionText,
  dayAxis,
  durationText,
  factLine,
  filterPairs,
  groupingText,
  incidentLinks,
  liveIncidents,
  lookTick,
  seenDecidedText,
  missedWindows,
  notificationPreview,
  overlayBoxes,
  ruleText,
  span,
  statusText,
  triggerText,
} from "../src/shadowRunView.mjs";

const START = 1_800_000_000;
const END = START + 86_400;

// Agreement groups.
assert.equal(agreementOf("both"), "both");
assert.equal(agreementOf("merged"), "different");
assert.equal(agreementOf("longer"), "different");
assert.equal(agreementOf("only_today"), "only_today");
const pairs = [
  { key: "a", class: "both", cameras: ["drive"], today: [{ id: "incident-1" }], shadow: [{ id: "i-1" }], verdict: null },
  { key: "b", class: "only_today", cameras: ["door"], today: [{ id: "incident-2" }], shadow: [], verdict: { verdict: "today" } },
  { key: "c", class: "split", cameras: ["yard"], today: [{ id: "incident-3" }], shadow: [{ id: "i-2" }, { id: "i-3" }], verdict: null },
];
const groups = agreementByIncident(pairs);
assert.equal(groups.today.get("incident-2"), "only_today");
assert.equal(groups.shadow.get("i-3"), "different");

// Axis and geometry.
assert.deepEqual(dayAxis(START, END), { from: START, to: END });
assert.deepEqual(dayAxis(START, END, 10), { from: START + 36_000, to: START + 39_600 });
assert.deepEqual(span(START + 43_200, START + 64_800, dayAxis(START, END)), { left: 50, width: 25 });
assert.equal(span(START - 100, START - 10, dayAxis(START, END)), null);
assert.equal(span(START + 36_000 - 60, START + 36_000 + 360, dayAxis(START, END, 10)).left, 0);
assert.equal(at(START + 21_600, dayAxis(START, END)), 25);
assert.equal(at(START - 1, dayAxis(START, END)), null);

// Lanes.
const day = {
  cameras: [{ id: "drive", name: "Driveway" }, { id: "door", name: "Front door" }],
  today: [{ incident_id: "incident-1", camera: "drive", start: START + 10, end: START + 100 },
    { incident_id: "incident-2", camera: "door", start: START + 500, end: START + 560 }],
  stretches: [
    { id: "s1", camera: "drive", incident_id: "i-1", opened_t: START + 8, closed_t: START + 140, movement: false, follow_on: false, status: "" },
    { id: "s2", camera: "door", incident_id: "i-1", opened_t: START + 30, closed_t: null, movement: false, follow_on: false, status: "still going" },
    { id: "m1", camera: "door", incident_id: null, opened_t: START + 900, closed_t: START + 960, movement: true, follow_on: false, status: "" },
  ],
  sounds: [{ t: START + 9, causes: [{ camera: "drive", kind: "vehicle" }] }],
  parked: [{ camera: "drive", start: START + 400, end: null }],
  gaps: [{ camera: "garage", start: START + 10, end: START + 250, reason: "camera feed stalled" }],
};
const lanes = buildLanes(day, pairs, START + 1000);
assert.deepEqual(lanes.map((lane) => lane.camera), ["drive", "door", "garage"]);
assert.equal(lanes[0].today[0].agreement, "both");
assert.equal(lanes[1].today[0].agreement, "only_today");
assert.equal(lanes[1].shadow[0].end, START + 1000); // still going: drawn to now
assert.equal(lanes[1].shadow[1].agreement, "movement");
assert.equal(lanes[0].sounds.length, 1);
assert.equal(lanes[0].parked[0].end, START + 1000);
assert.equal(lanes[2].gaps[0].reason, "camera feed stalled");
assert.deepEqual(incidentLinks(day.stretches), [{ incidentId: "i-1", points: [{ camera: "drive", t: START + 8 }, { camera: "door", t: START + 30 }] }]);

// Words.
assert.equal(durationText(45), "45 s");
assert.equal(durationText(130), "2 min 10 s");
assert.equal(durationText(120), "2 min");
assert.equal(durationText(3900), "1 h 05 min");
const card = {
  start: Date.UTC(2026, 11, 18, 10, 42) / 1000, end: Date.UTC(2026, 11, 18, 10, 44, 10) / 1000, status: "",
  parts: [{ camera: "drive", camera_name: "Driveway", kinds: ["vehicle", "person"] }, { camera: "door", camera_name: "Front door", kinds: ["person"] }],
};
assert.equal(factLine(card, "UTC"), "Driveway: vehicle, person · Front door: person · 10:42 · 2 min 10 s");
assert.equal(statusText({ status: "still going" }), "still going");
assert.equal(statusText({ status: "odd" }), "");
assert.equal(ruleText("two strong frames (vehicle)"), "Opened when a vehicle was seen clearly on two frames at least 0.4 s apart.");
assert.match(ruleText("4 of 5 beside a spot (person)"), /parked place/);
assert.match(ruleText("Movement promotion (3 of 5 weak, person)"), /Movement became an incident when a person/);
assert.match(ruleText("doorbell"), /doorbell/);
assert.match(closeText({ end_reason: "quiet" }), /30 s/);
assert.match(closeText({ end_reason: "bound" }), /still going/);
assert.match(groupingText({ joined_by: "drive opened" }), /drive had just opened/);
assert.match(groupingText({ joined_by: "drive opened" }, { drive: "Driveway" }), /Driveway had just opened/);
assert.match(groupingText({ joined_by: "front ceased person" }), /stopped seeing a person \(within 60 s\)/);
assert.equal(groupingText({ joined_by: "" }), "Started its own incident.");

// Filters.
assert.deepEqual(filterPairs(pairs, { kind: "different" }).map((p) => p.key), ["c"]);
assert.deepEqual(filterPairs(pairs, { camera: "door" }).map((p) => p.key), ["b"]);
assert.deepEqual(filterPairs(pairs, { verdict: "none" }).map((p) => p.key), ["a", "c"]);
assert.deepEqual(filterPairs(pairs, { verdict: "today" }).map((p) => p.key), ["b"]);

// Look strip.
assert.deepEqual(lookTick({ outcome: "shed" }), { tone: "shed", label: "shed (detector busy)" });
assert.equal(lookTick({ outcome: "repeat" }).tone, "repeat");
assert.equal(lookTick({ outcome: "counted", role: "open", present: ["person"], detections: [{}] }).tone, "open");
assert.deepEqual(lookTick({ outcome: "counted", role: "still", present: [], detections: [{}] }), { tone: "spot", label: "1 box, none present · in view, not moving", role: "still" });
assert.match(lookTick({ outcome: "counted", role: "quiet", present: [], detections: [{}], at_spot: 1 }).label, /at a parked place/);
assert.equal(lookTick({ outcome: "counted", role: "window", present: [], detections: [], source: "ring" }).label, "nothing found · earlier frame");

// Live and the notification preview.
const live = liveIncidents({ stretches: [
  { id: "s2", incident_id: "i-1", camera: "door", camera_name: "Front door", opened_t: START + 30, kinds: { person: {} }, first_picture_id: 7 },
  { id: "s1", incident_id: "i-1", camera: "drive", camera_name: "Driveway", opened_t: START + 8, kinds: { vehicle: {} }, first_picture_id: 3 },
  { id: "m", incident_id: null, camera: "yard", movement: true, opened_t: START },
] });
assert.equal(live.length, 1);
assert.equal(live[0].start, START + 8);
const preview = notificationPreview(live[0], "UTC");
assert.match(preview.title, /^Front door: person · Driveway: vehicle · \d\d:\d\d$/);
assert.equal(preview.pictureId, 7);
assert.match(preview.note, /Nothing is sent/);

// Overlay boxes.
assert.deepEqual(overlayBoxes({ detections: [{ kind: "person", confidence: 0.81, box: [0.1, 0.2, 0.3, 0.6], in_zone: true, at_spot: false }] }),
  [{ left: 10, top: 20, width: 20, height: 40, label: "person 81%", tone: "person" }]);
assert.equal(overlayBoxes({ detections: [{ kind: "vehicle", confidence: 0.9, box: [0, 0, 1, 1], in_zone: true, at_spot: true }] })[0].tone, "spot");

console.log("shadow run view tests passed");

// Missed-pair panel: one window per camera, 30 s either side, merged per camera.
{
  const pair = { today: [
    { id: "a", start: 100, end: 160, cameras: ["door", "drive"],
      windows: [{ camera: "drive", start: 100, end: 130 }, { camera: "door", start: 120, end: 160 }] },
    { id: "b", start: 200, end: 220, cameras: ["drive"] },
  ] };
  assert.deepEqual(missedWindows(pair), [
    { camera: "drive", start: 70, end: 250, capped: false },
    { camera: "door", start: 90, end: 190, capped: false },
  ]);
  const long = missedWindows({ today: [{ id: "c", start: 0, end: 3 * 3600, cameras: ["yard"] }] });
  assert.equal(long[0].end - long[0].start, 7200);
  assert.equal(long[0].capped, true);
  assert.deepEqual(missedWindows({ today: [] }), []);
  assert.equal(detectionText({ kind: "person", confidence: 0.3, at_spot: true, out_of_zone: true }),
    "person 0.30 · at a staying spot · out of zone");
  assert.equal(detectionText({ kind: "vehicle", confidence: 0.2 }), "vehicle 0.20 · below floor");
  assert.match(detectionText({ kind: null, label: "chair", confidence: 0.9 }), /chair \(not a kind/);
  assert.equal(triggerText({ source: "onvif:motion", absorbed: true }), "onvif:motion · absorbed (already looking)");
  assert.equal(triggerText({ source: "sweep", absorbed: false }), "background sweep");
}

assert.match(ruleText("two clear frames (person)"), /large person was seen very clearly/);

// First sight before the decision: both shown, with seconds.
{
  const decided = Date.UTC(2026, 11, 20, 13, 40, 24) / 1000;
  assert.equal(seenDecidedText({ seen_t: decided - 2, opened_t: decided }, "UTC"), "seen 13:40:22 · decided 13:40:24");
  assert.equal(seenDecidedText({ seen_t: decided, opened_t: decided }, "UTC"), "");
  assert.equal(seenDecidedText({ opened_t: decided }, "UTC"), "");
}
