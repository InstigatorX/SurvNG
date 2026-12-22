import assert from "node:assert/strict";
import { loadRelatedIncident, relatedIncidentThumbnailPath, relatedIncidentsPath, visibleRelatedIncidents } from "../src/relatedIncidents.mjs";

assert.equal(relatedIncidentsPath(42), "/api/events/42/related-incidents?limit=16");
assert.equal(relatedIncidentsPath(42, 8), "/api/events/42/related-incidents?limit=8");
assert.equal(relatedIncidentThumbnailPath(42), "/api/events/42/thumbnail.jpg?width=360&quality=80");
assert.equal(relatedIncidentThumbnailPath(42, 720, 92), "/api/events/42/thumbnail.jpg?width=720&quality=92");

const matches = visibleRelatedIncidents({
  matches: [
    { event_id: 7, sequence_delta_seconds: 0, relation_type: "expected_route" },
    { event_id: 11, sequence_delta_seconds: 4.2, relation_type: "sequence_candidate" },
    { event_id: 10, sequence_delta_seconds: 1.5, relation_type: "sequence_candidate" },
    { event_id: 12, sequence_delta_seconds: 3.8, relation_type: "expected_route", route_name: "Back yard to gate" },
    { event_id: 11, sequence_delta_seconds: 1, relation_type: "sequence_candidate" },
    { event_id: 9, sequence_delta_seconds: 1 },
    { event_id: "invalid", sequence_delta_seconds: 1, relation_type: "expected_route" },
  ]
}, 7);

assert.deepEqual(matches.map((match) => match.event_id), [12, 10, 11]);
assert.deepEqual(visibleRelatedIncidents({ matches: [] }, 7), []);
assert.equal(visibleRelatedIncidents({ matches: Array.from({ length: 20 }, (_, index) => ({ event_id: index + 1, sequence_delta_seconds: index, relation_type: "sequence_candidate" })) }, 99, 3).length, 3);

console.log("related incident tests passed");

const event = { id: 88661, camera_id: "upper-garage", created_at: "2026-10-04T23:09:01Z" };
const canonical = { id: "scene-1", events: [event] };
let requests = [];
assert.deepEqual(await loadRelatedIncident(event.id, async (path) => {
  requests.push(path);
  return { ok: true, json: async () => canonical };
}), canonical);
assert.deepEqual(requests, ["/api/incidents/by-event/88661"]);
requests = [];
assert.deepEqual(await loadRelatedIncident(event.id, async (path) => {
  requests.push(path);
  return path.includes("by-event") ? { ok: false, status: 404 }
    : { ok: true, json: async () => event };
}), { ...event, representative_event_id: event.id, events: [event] });
assert.deepEqual(requests, ["/api/incidents/by-event/88661", "/api/events/88661"]);
await assert.rejects(loadRelatedIncident(42, async () => ({ ok: false, status: 404 })), /no longer available/);
for (const status of [401, 403, 503]) {
  let calls = 0;
  await assert.rejects(loadRelatedIncident(42, async () => { calls++; return { ok: false, status }; }), /Please try again/);
  assert.equal(calls, 1, "only missing scene membership falls back to event evidence");
}
