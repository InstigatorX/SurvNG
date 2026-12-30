import assert from "node:assert/strict";
import { assistantContextLabel, assistantContextPrompts, canonicalAssistantPage, snapshotAssistantContext } from "../src/assistantContext.mjs";

assert.equal(canonicalAssistantPage("recordings"), "timeline");
assert.equal(canonicalAssistantPage("faces"), "people");
assert.equal(canonicalAssistantPage("config"), "admin");
assert.equal(canonicalAssistantPage("unknown"), "live");

const incident = snapshotAssistantContext({
  page: "incidents",
  camera_id: " front-door ",
  incident_event_id: "42",
  filters: { camera_name: "Front Door", ignored: null },
}, "America/New_York");
assert.equal(incident.camera_id, "front-door");
assert.equal(incident.incident_event_id, 42);
assert.equal(incident.time_zone, "America/New_York");
assert.deepEqual(incident.filters, { camera_name: "Front Door" });
assert.equal(assistantContextLabel(incident), "Incidents · Front Door · Event #42");
assert.deepEqual(assistantContextPrompts(incident), ["What triggered this incident?", "What can you see in this incident’s image?", "Which other cameras may have seen the same activity?"]);

assert.equal(assistantContextLabel({ page: "search", filters: { query: "white truck" } }), "Search · “white truck”");
assert.equal(assistantContextLabel({ page: "search", filters: { semantic_query: "", semantic_attributes: "Hat, Shorts" } }), "Search · Hat, Shorts");
assert.equal(assistantContextLabel({ page: "search", filters: { semantic_query: "red jacket", semantic_attributes: "Hat" } }), "Search · “red jacket”");
assert.match(assistantContextPrompts({ page: "admin" })[0], /settings/i);
assert.match(assistantContextPrompts({ page: "people" })[0], /person activity/i);
assert.equal(canonicalAssistantPage("property"), "property");
assert.match(assistantContextPrompts({ page: "property" })[0], /recent activity/i);
assert.match(assistantContextPrompts({ page: "search" })[0], /person incidents/i);
assert.match(assistantContextPrompts({ page: "exports" })[0], /recording export/i);
const exportContext = snapshotAssistantContext({ page: "exports", export_id: " job-42 " });
assert.equal(exportContext.export_id, "job-42");
assert.equal(assistantContextLabel(exportContext), "Export Center · Export job-42");

console.log("assistant context tests passed");
