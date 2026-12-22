import assert from "node:assert/strict";

globalThis.window = { __SURVNG_BASE_PATH__: "/survng" };
globalThis.document = { documentElement: { dataset: {} } };
const { loadTodayCards, todayCardPicture, todayCardTitle, todayCardsQuery } = await import("../src/shadowRun/todayCards.mjs");
const { eventThumbnailUrl } = await import("../src/shared/mediaUrls.js");

// The same cover the Incidents page shows: with no snapshot_url it falls back
// to the representative event's snapshot (the owner's live run had none).
const noSnapshotUrl = { id: "incident-gate-1049", representative_event_id: 4211, evidence_revision: 3 };
const picture = todayCardPicture(noSnapshotUrl);
assert.equal(picture, eventThumbnailUrl(noSnapshotUrl, 640, 85));  // the Incidents page's large-cover quality
assert.equal(todayCardPicture(noSnapshotUrl, 1280), eventThumbnailUrl(noSnapshotUrl, 1280, 85));
assert.equal(new URL(picture, "http://localhost").pathname, "/survng/api/events/4211/thumbnail.jpg");
const withSnapshot = { id: "incident-x", snapshot_url: "/api/incidents/observations/9/snapshot", snapshot_observation_id: 9, image_version: "v1" };
assert.ok(todayCardPicture(withSnapshot).startsWith("/survng/api/incidents/observations/9/snapshot?"));
assert.equal(todayCardPicture(undefined), "");
assert.equal(todayCardPicture({ id: "incident-only-an-id" }), "");  // an incident id is not an event id

// Titles.
assert.equal(todayCardTitle({ ai_title: "A van stops" }), "A van stops");
assert.equal(todayCardTitle({ labels: ["person", "car", "person"] }), "Incident: person, car");
assert.equal(todayCardTitle(undefined), "Incident");

// Loading: success, failure and no connection are told apart.
const reply = (status, body) => ({ ok: status === 200, status, json: async () => body });
let calls = [];
let result = await loadTodayCards(async (url) => { calls.push(url); return reply(200, { items: [noSnapshotUrl] }); }, "2026-12-19", "UTC");
assert.equal(result.error, "");
assert.equal(result.cards.get("incident-gate-1049"), noSnapshotUrl);
assert.match(calls[0], /day=2026-12-19.*time_zone=UTC/);
// Every kind of incident: the route's default ("motion") leaves out every
// incident with a detected person, vehicle or animal.
assert.equal(new URL(calls[0], "http://localhost").searchParams.get("event_type"), "all");
assert.equal(todayCardsQuery("2026-12-19", "UTC", 2).get("offset"), "200");
assert.equal(result.truncated, false);
result = await loadTodayCards(async () => reply(500, {}), "2026-12-19", "UTC");
assert.match(result.error, /could not be loaded \(HTTP 500\)/);
result = await loadTodayCards(async () => { throw new TypeError("Failed to fetch"); }, "2026-12-19", "UTC");
assert.match(result.error, /no connection/);
result = await loadTodayCards(async () => reply(200, { detail: "odd" }), "2026-12-19", "UTC");
assert.match(result.error, /unexpected reply/);
result = await loadTodayCards(async () => reply(200, { items: [] }), "2026-12-19", "UTC");
assert.equal(result.error, "");
assert.equal(result.cards.size, 0);  // empty is not an error
const controller = new AbortController();
controller.abort();
await assert.rejects(loadTodayCards(async () => { throw new DOMException("aborted", "AbortError"); }, "2026-12-19", "UTC", controller.signal));

// More incidents than the 5 pages of 100 that are loaded: said, not hidden.
const many = (offset) => Array.from({ length: 100 }, (_, i) => ({ id: `incident-${offset + i}` }));
result = await loadTodayCards(async (url) => {
  const offset = Number(new URL(url, "http://localhost").searchParams.get("offset"));
  return reply(200, { items: many(offset), total: 730 });
}, "2026-12-19", "UTC");
assert.equal(result.cards.size, 500);
assert.equal(result.total, 730);
assert.equal(result.truncated, true);

console.log("shadow run today cards tests passed");
