import assert from "node:assert/strict";
import { activeSeed, capturePill, captureStatusLine } from "../src/people/peopleStatus.mjs";

const running = { enabled: true, running: true, faces: 10866, seeds: [{ id: 1, state: "done", total: 207, processed: 207 }] };

// Before the first answer, and when the first check fails.
assert.deepEqual(captureStatusLine(null), { kind: "idle", fraction: 0, text: "Checking face capture…" });
assert.deepEqual(captureStatusLine(null, { error: "face capture is unavailable" }),
  { kind: "warn", fraction: 0, text: "Could not check face capture: face capture is unavailable" });
assert.equal(capturePill(null), null);

// Capturing, with only finished seeds: up to date.
assert.deepEqual(captureStatusLine(running), { kind: "done", fraction: 1, text: "Capturing new person events · 10,866 faces so far" });
assert.deepEqual(capturePill(running), { state: "active", label: "Capturing" });
assert.equal(activeSeed(running), null);
assert.equal(captureStatusLine({ ...running, faces: 1 }).text, "Capturing new person events · 1 face so far");

// Events waiting for the search: named once the oldest has waited an hour.
const now = Date.parse("2026-12-24T18:00:00Z");
const waiting = (events, hours) => captureStatusLine({ ...running, backlog: { events, oldest_epoch: now / 1000 - hours * 3600 } }, { now });
assert.deepEqual(waiting(3, 0.2), { kind: "done", fraction: 1, text: "Capturing new person events · 10,866 faces so far · 3 waiting" });
assert.deepEqual(waiting(1340, 5), { kind: "wait", fraction: 1,
  text: "Catching up · 1,340 person events waiting, the oldest from 5h ago · 10,866 faces so far" });
assert.match(waiting(1, 2).text, /^Catching up · 1 person event waiting, /);
assert.deepEqual(captureStatusLine({ ...running, backlog: { events: 0, oldest_epoch: null } }, { now }), captureStatusLine(running));

// Off, and on but stopped.
assert.deepEqual(captureStatusLine({ enabled: false, running: false }), { kind: "idle", fraction: 0, text: "Face capture is off · Settings › Detection › Faces" });
assert.deepEqual(capturePill({ enabled: false, running: true }), { state: "off", label: "Off" });
assert.equal(captureStatusLine({ enabled: true, running: false }).kind, "warn");
assert.deepEqual(capturePill({ enabled: true, running: false }), { state: "stopped", label: "Stopped" });

// A seed over previous incidents shows its progress; paused waits.
const seeding = { ...running, seeds: [{ id: 2, state: "running", total: 400, processed: 100 }, running.seeds[0]] };
assert.deepEqual(captureStatusLine(seeding), { kind: "score", fraction: 0.25, text: "Processing previous incidents · 100 of 400 (25%)" });
const paused = { ...running, seeds: [{ id: 2, state: "paused", total: 400, processed: 300 }] };
assert.deepEqual(captureStatusLine(paused), { kind: "wait", fraction: 0.75, text: "Previous incidents paused at 300 of 400 (75%)" });
// A total that has not caught up never shows past 100%.
assert.equal(captureStatusLine({ ...running, seeds: [{ state: "running", total: 0, processed: 5 }] }).fraction, 1);

// A failed check after a good one keeps the last line and says it may be stale.
assert.deepEqual(captureStatusLine(running, { error: "network down" }),
  { kind: "warn", fraction: 1, text: "Capturing new person events · 10,866 faces so far · last checked before an error: network down" });

console.log("people status tests passed");
