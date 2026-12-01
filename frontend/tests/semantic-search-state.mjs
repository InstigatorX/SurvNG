import assert from "node:assert/strict";
import {
  addSemanticSearchHistory,
  mergeSemanticAttributeLabels,
  availableSemanticAttributes,
  semanticAttributesSettled,
  clearSemanticSearchSession,
  normalizeSemanticAttributes,
  semanticAttributeGroups,
  semanticAttributeLabels,
  semanticSearchSummary,
  toggleSemanticAttribute,
  readSemanticSearchHistory,
  readSemanticSearchSession,
  SEMANTIC_SEARCH_HISTORY_KEY,
  SEMANTIC_SEARCH_SESSION_KEY,
  semanticSearchResultsForCamera,
  writeSemanticSearchHistory,
  writeSemanticSearchSession,
} from "../src/semanticSearchState.mjs";

class MemoryStorage {
  constructor() { this.values = new Map(); }
  getItem(key) { return this.values.get(key) ?? null; }
  setItem(key, value) { this.values.set(key, String(value)); }
  removeItem(key) { this.values.delete(key); }
}

const storage = new MemoryStorage();
let history = [];
for (let index = 1; index <= 6; index += 1) {
  history = addSemanticSearchHistory(history, { query: `query ${index}`, cameraId: index % 2 ? "gate" : "" });
}
assert.equal(history.length, 5);
assert.equal(history[0].query, "query 6");
assert.equal(history[4].query, "query 2");
history = addSemanticSearchHistory(history, { query: "QUERY 4", cameraId: "" });
assert.equal(history.length, 5);
assert.equal(history[0].query, "QUERY 4");
assert.equal(history.filter((entry) => entry.query.toLowerCase() === "query 4" && !entry.cameraId).length, 1);
assert.equal(writeSemanticSearchHistory(storage, history), true);
assert.deepEqual(readSemanticSearchHistory(storage), history);
assert.ok(storage.getItem(SEMANTIC_SEARCH_HISTORY_KEY));

const results = [{ score: 0.82, event: { id: 17, camera_id: "gate" } }];
const mixedResults = [...results, { score: 0.76, event: { id: 18, camera_id: "foyer" } }];
assert.deepEqual(semanticSearchResultsForCamera(mixedResults, "gate"), results);
assert.deepEqual(semanticSearchResultsForCamera(mixedResults, ""), mixedResults);
assert.equal(writeSemanticSearchSession(storage, { query: "white truck", cameraId: "gate", results }), true);
assert.deepEqual(readSemanticSearchSession(storage, "white truck", "gate")?.results, results);
assert.equal(readSemanticSearchSession(storage, "white truck", ""), null);
assert.equal(readSemanticSearchSession(storage, "red truck", "gate"), null);
assert.ok(storage.getItem(SEMANTIC_SEARCH_SESSION_KEY));
assert.equal(clearSemanticSearchSession(storage), true);
assert.equal(readSemanticSearchSession(storage, "white truck", "gate"), null);

storage.setItem(SEMANTIC_SEARCH_HISTORY_KEY, "invalid");
storage.setItem(SEMANTIC_SEARCH_SESSION_KEY, "invalid");
assert.deepEqual(readSemanticSearchHistory(storage), []);
assert.equal(readSemanticSearchSession(storage, "anything", ""), null);

// Person attributes: order-independent identity, attribute-only searches.
assert.deepEqual(normalizeSemanticAttributes([" shorts", "hat", "hat", "", null]), ["hat", "shorts"]);
assert.deepEqual(toggleSemanticAttribute(["hat"], "shorts"), ["hat", "shorts"]);
assert.deepEqual(toggleSemanticAttribute(["hat", "shorts"], "hat"), ["shorts"]);
let attributeHistory = addSemanticSearchHistory([], { query: "", cameraId: "", attributes: ["shorts", "hat"] });
attributeHistory = addSemanticSearchHistory(attributeHistory, { query: "", cameraId: "", attributes: ["hat", "shorts"] });
assert.equal(attributeHistory.length, 1, "same attributes in another order are one search");
attributeHistory = addSemanticSearchHistory(attributeHistory, { query: "", cameraId: "", attributes: ["hat"] });
assert.equal(attributeHistory.length, 2);
assert.deepEqual(addSemanticSearchHistory([], { query: "", attributes: [] }), []);
assert.equal(writeSemanticSearchSession(storage, { query: "", cameraId: "", attributes: ["shorts", "hat"], results }), true);
assert.deepEqual(readSemanticSearchSession(storage, "", "", ["hat", "shorts"])?.results, results);
assert.equal(readSemanticSearchSession(storage, "", "", ["hat"]), null);
assert.equal(readSemanticSearchSession(storage, "", "", []), null);
storage.setItem(SEMANTIC_SEARCH_HISTORY_KEY, JSON.stringify([{ query: "old entry", cameraId: "" }]));
assert.deepEqual(readSemanticSearchHistory(storage)[0].attributes, [], "entries saved before attributes still load");

const readyStatus = { attributes: { state: "ready", groups: [
  { key: "gender", label: "Gender", attributes: [{ key: "male", label: "Male" }, { key: "female", label: "Female" }] },
  { key: "empty", label: "Empty", attributes: [] },
] } };
assert.deepEqual(semanticAttributeGroups(readyStatus).map((group) => group.key), ["gender"]);
assert.deepEqual(semanticAttributeGroups({ attributes: { state: "missing", groups: readyStatus.attributes.groups } }), []);
assert.deepEqual(semanticAttributeGroups(null), []);
// Remembered or bookmarked filters the server no longer offers are dropped.
assert.deepEqual(availableSemanticAttributes(semanticAttributeGroups(readyStatus), ["hat", "female", "male"]), ["female", "male"]);
assert.deepEqual(availableSemanticAttributes(semanticAttributeGroups({ attributes: { state: "model_mismatch" } }), ["female"]), []);
assert.deepEqual(availableSemanticAttributes([], ["female"]), []);
assert.equal(semanticAttributesSettled(null), false);
assert.equal(semanticAttributesSettled({ attributes: { state: "error" } }), false);
assert.equal(semanticAttributesSettled({ attributes: { state: "waiting" } }), false);
assert.equal(semanticAttributesSettled(readyStatus), true);
assert.equal(semanticAttributesSettled({ attributes: { state: "model_mismatch" } }), true);
assert.equal(semanticAttributesSettled({ state: "disabled" }), true, "no attributes section: nothing is offered");
const labels = semanticAttributeLabels(semanticAttributeGroups(readyStatus));
assert.equal(semanticSearchSummary("red jacket", ["female"], labels), "“red jacket” · Female");
assert.equal(semanticSearchSummary("", ["female", "male"], labels), "Female, Male");
assert.equal(semanticSearchSummary("", ["long_sleeves"], labels), "long sleeves");

// Names stay known while an attribute is not offered; unchanged input keeps the Map.
const knownLabels = mergeSemanticAttributeLabels(new Map(), semanticAttributeGroups(readyStatus));
assert.equal(knownLabels.get("female"), "Female");
assert.equal(mergeSemanticAttributeLabels(knownLabels, semanticAttributeGroups(readyStatus)), knownLabels);
const afterRestart = mergeSemanticAttributeLabels(knownLabels, []);
assert.equal(afterRestart, knownLabels);
assert.equal(afterRestart.get("male"), "Male");
const renamed = mergeSemanticAttributeLabels(knownLabels, [{ key: "gender", label: "Gender", attributes: [{ key: "male", label: "Man" }] }]);
assert.notEqual(renamed, knownLabels);
assert.deepEqual([renamed.get("male"), renamed.get("female")], ["Man", "Female"]);

console.log("semantic search state tests passed");
