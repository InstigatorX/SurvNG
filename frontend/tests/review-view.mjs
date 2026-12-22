import assert from "node:assert/strict";

import {
  cardFactLine,
  cardTitle,
  dayLabel,
  flagsText,
  keepSpansText,
  listItems,
  soundsText,
  thinRowText,
} from "../src/reviewView.mjs";

const UTC = "UTC";
const at = (hh, mm) => Date.UTC(2026, 11, 18, hh, mm) / 1000;

// Cards: "<camera>: <kinds>" and the incident's fact line.
const twoCameras = {
  type: "incident", start_t: at(2, 14), end_t: at(2, 15) + 30, still_going: false, follow_ons: 0,
  cameras: [{ camera: "side_gate", name: "Side gate", kinds: ["person"] }, { camera: "back_gate", name: "Back gate", kinds: ["person"] }],
};
assert.equal(cardTitle(twoCameras), "Side gate: person");
assert.equal(cardFactLine(twoCameras, UTC), "Side gate: person · Back gate: person · 02:14 · 1 min 30 s");
const open = { ...twoCameras, still_going: true, end_t: null };
assert.equal(cardFactLine(open, UTC, at(2, 20)), "Side gate: person · Back gate: person · 02:14 · still going");

// Follow-ons fold into the first incident's row.
const garden = {
  type: "incident", start_t: at(13, 0), end_t: null, last_t: at(16, 30), still_going: true, follow_ons: 7,
  same_kinds_since: at(13, 10), cameras: [{ camera: "back_yard", name: "Back yard", kinds: ["person"] }],
};
assert.equal(cardFactLine(garden, UTC, at(16, 30)), "Back yard: person · 13:00-16:30 · still going · same kinds since 13:10");
assert.equal(cardFactLine({ ...garden, same_kinds_since: null }, UTC, at(16, 30)), "Back yard: person · 13:00-16:30 · still going");
assert.equal(cardTitle({ movement: true, cameras: [{ camera: "yard", name: "Yard", kinds: [] }] }), "Yard: Movement");

// Thin rows.
assert.equal(thinRowText({ type: "gap", name: "Garage", start_t: at(3, 10), end_t: at(3, 14), reason: "camera feed stalled" }, UTC),
  "Could not look, Garage, 03:10-03:14 (camera feed stalled)");
assert.equal(thinRowText({ type: "staying", name: "Lounge", start_t: at(3, 40), end_t: at(4, 31) }, UTC), "Someone stayed at Lounge 03:40-04:31");
assert.equal(thinRowText({ type: "gap", name: "Garage", start_t: at(3, 10), end_t: null, reason: "" }, UTC), "Could not look, Garage, 03:10-still going");

// Days and the "Done to here" divider.
assert.equal(dayLabel("2026-12-18", "2026-12-18"), "Today");
assert.equal(dayLabel("2026-12-17", "2026-12-18"), "Yesterday");
assert.equal(dayLabel("2026-12-31", "2027-01-01"), "Yesterday");
assert.equal(dayLabel("2026-12-15", "2026-12-18"), "Tuesday 15 December");
const rows = [
  { type: "incident", id: "a", t: 300, day: "2026-12-18" },
  { type: "incident", id: "b", t: 200, day: "2026-12-18" },
  { type: "gap", camera: "garage", t: 100, day: "2026-12-17" },
];
const items = listItems(rows, { today: "2026-12-18", doneToT: 250 });
assert.deepEqual(items.map((item) => item.kind), ["day", "row", "done", "row", "day", "row"]);
assert.deepEqual(items.filter((item) => item.kind === "day").map((item) => item.label), ["Today", "Yesterday"]);
assert.deepEqual(listItems(rows, { today: "2026-12-18" }).filter((item) => item.kind === "done"), []);

// The incident page's lines.
assert.equal(flagsText(["camera_waking", "low_detail", "partly_watched"]), "camera waking · low detail · partly watched");
assert.equal(soundsText([{ n: 1, t: at(10, 42) }, { n: 2, t: at(10, 43) }], UTC), "Would sound: 1 at 10:42, 2 at 10:43");
assert.equal(soundsText([], UTC), "");
assert.deepEqual(keepSpansText([{ name: "Driveway", start_t: at(13, 0), end_t: at(13, 10), why: "first 10 minutes" }], UTC),
  ["Driveway 13:00-13:10 (first 10 minutes)"]);
// Owner-facing words stay few: none of the internal ones.
const words = [cardFactLine(twoCameras, UTC), cardFactLine(garden, UTC, at(16, 30)), flagsText(["still_going", "zone_not_checked", "interrupted"])].join(" ");
for (const internal of ["stretch", "look", "spot", "anchor"]) assert.ok(!words.includes(internal), internal);

console.log("review view tests passed");
