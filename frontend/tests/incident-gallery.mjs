import assert from "node:assert/strict";
import { sightingRuleSeed } from "../src/incidentPriority.mjs";
import { INCIDENT_GALLERY_CHUNK, incidentGalleryColumns, incidentFilterValues, keepIncidentIdentity, mergeIncidentHead, toggleIncidentFilterValue } from "../src/incidentNavigation.mjs";

// Preferences read from browser storage and range inputs arrive as strings.
for (const columns of [2, 3, 4, 5, 6, 7, 8]) {
  assert.equal(incidentGalleryColumns(columns), columns);
  assert.equal(incidentGalleryColumns(String(columns)), columns);
}
for (const invalid of [undefined, null, "", "bad", 0, 1, 9, -4, 100]) {
  assert.equal(incidentGalleryColumns(invalid), 4);
}

// Returning to the gallery loads far enough to show the open incident, and never shrinks.
assert.ok(INCIDENT_GALLERY_CHUNK <= 100, "one request per chunk: the search endpoint caps a page at 100");

// Multi-value filters are kept as the comma-joined form the search endpoint reads.
assert.deepEqual(incidentFilterValues("all"), []);
assert.deepEqual(incidentFilterValues(""), []);
assert.deepEqual(incidentFilterValues("person"), ["person"]);
assert.deepEqual(incidentFilterValues("car, person,,car"), ["car", "person"]);
assert.equal(toggleIncidentFilterValue("all", "person"), "person");
assert.equal(toggleIncidentFilterValue("person", "car"), "car,person");
assert.equal(toggleIncidentFilterValue("car,person", "car"), "person");
// A value with a comma in it stays one value.
assert.equal(toggleIncidentFilterValue("Porch", "Driveway, left"), "Driveway%2C left,Porch");
assert.deepEqual(incidentFilterValues("Driveway%2C left,Porch"), ["Driveway, left", "Porch"]);
assert.equal(toggleIncidentFilterValue("Driveway%2C left,Porch", "Driveway, left"), "Porch");
// A value that already contains the escape text survives the round trip.
assert.equal(toggleIncidentFilterValue("all", "50%2C off"), "50%252C off");
assert.deepEqual(incidentFilterValues("50%252C off"), ["50%2C off"]);
assert.equal(toggleIncidentFilterValue("person", "person"), "all", "nothing checked means every object");

assert.equal(toggleIncidentFilterValue("all", 7), "7", "person ids arrive as numbers");
assert.equal(toggleIncidentFilterValue("7", 7), "all");

// A refresh re-reads only the newest incidents and folds them into what is shown.
const card = (id, revision = 1) => ({ id: `incident-${id}`, revision, labels: ["person"] });
const shown = [5, 4, 3, 2, 1].map((id) => card(id));
const sameAgain = keepIncidentIdentity(shown, [card(5), card(4, 2)]);
assert.equal(sameAgain[0], shown[0], "an unchanged incident keeps its object");
assert.notEqual(sameAgain[1], shown[1], "a changed incident is replaced");
const merged = mergeIncidentHead(shown, [card(7), card(6), card(5), card(4, 2)]);
assert.deepEqual(merged.map((item) => item.id), [7, 6, 5, 4, 3, 2, 1].map((id) => `incident-${id}`));
assert.equal(merged[2], shown[0]);
assert.equal(merged[3].revision, 2);
assert.equal(merged[4], shown[2], "incidents past the fresh read are untouched");
// An incident that left the fresh range (merged away, or filtered out) goes.
assert.deepEqual(mergeIncidentHead(shown, [card(5), card(3)]).map((item) => item.id), ["incident-5", "incident-3", "incident-2", "incident-1"]);
assert.equal(mergeIncidentHead(shown, [card(9), card(8)]), null, "no overlap: read everything again");
assert.deepEqual(mergeIncidentHead([], [card(2)]).map((item) => item.id), ["incident-2"]);
assert.deepEqual(mergeIncidentHead(shown, shown.map((item) => ({ ...item }))), shown);
// When the fresh read is the whole list, older incidents it no longer has are dropped.
assert.deepEqual(mergeIncidentHead(shown, [card(5), card(3)], 2).map((item) => item.id), ["incident-5", "incident-3"]);
assert.deepEqual(mergeIncidentHead(shown, [card(5), card(3)], 9).map((item) => item.id), ["incident-5", "incident-3", "incident-2", "incident-1"]);

// A parked car shares both the camera and label with the moving car; only its
// own confirmed evidence can prefill a priority rule.
const priorityIncident = { priority_candidates: [
  { object_id: "moving", camera_id: "back-left", label: "car", zone: "Road" },
  { object_id: "moving", camera_id: "gate", label: "car", zone: "Driveway" },
] };
assert.equal(sightingRuleSeed(priorityIncident, { id: "parked", label: "car" }, "gate"), null);
assert.deepEqual(sightingRuleSeed(priorityIncident, { id: "moving" }, "unrelated").targets, []);
assert.equal(sightingRuleSeed({}, { id: "moving" }, "gate"), null);
assert.deepEqual(sightingRuleSeed(priorityIncident, { id: "moving" }, "gate"), {
  label: "car", priority: "normal", targets: [{ camera_id: "gate", zone: "Driveway" }],
});

console.log("incident gallery tests passed");
