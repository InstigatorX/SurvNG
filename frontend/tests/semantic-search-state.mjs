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
  effectiveSemanticSearchPeriod,
  normalizeSemanticSearchPeriod,
  semanticCacheWindowDays,
  semanticOlderReadText,
  semanticReadEstimate,
  semanticSearchStartMs,
  semanticSearchOlderRead,
  semanticSearchPeriodLabel,
  semanticSearchPeriods,
  semanticSearchStartAt,
  visualSearchWindow,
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


// Search periods and the in-memory window.
{
  const DAY = 86_400_000;
  const now = Date.parse("2026-12-05T12:00:00Z");
  const status = { search_cache: { window_days: 30, horizon: "2026-11-05T12:00:00+00:00", older_read_seconds: 9.4 } };
  assert.equal(semanticCacheWindowDays(status), 30);
  assert.equal(semanticCacheWindowDays({ search_cache: { window_days: 0 } }), 0);
  assert.equal(semanticCacheWindowDays(null), 0);
  assert.deepEqual(semanticSearchPeriods(status), [7, 30, 90, 365, 0]);
  assert.deepEqual(semanticSearchPeriods({ search_cache: { window_days: 45 } }), [7, 30, 45, 90, 365, 0]);
  assert.equal(effectiveSemanticSearchPeriod(null, status), 30);
  assert.equal(effectiveSemanticSearchPeriod("0", status), 0);
  assert.equal(effectiveSemanticSearchPeriod(90, status), 90);
  // Status unknown (loading or unreadable): the server's default, not all time.
  assert.equal(effectiveSemanticSearchPeriod(null, null), 30);
  assert.equal(effectiveSemanticSearchPeriod(null, { search_cache: { window_days: 0 } }), 0);
  assert.equal(normalizeSemanticSearchPeriod("abc"), null);
  assert.equal(normalizeSemanticSearchPeriod(-1), null);
  assert.equal(semanticSearchPeriodLabel(0), "All time");
  assert.equal(semanticSearchPeriodLabel(365), "Last year");
  assert.equal(semanticSearchPeriodLabel(30), "Last 30 days");
  assert.equal(semanticSearchStartAt(0, now), "");
  assert.equal(semanticSearchStartAt(30, now), "2026-11-05T12:00:00.000Z");
  // Not before the server's window start: a clock running behind sends it.
  assert.equal(semanticSearchStartAt(30, now - 120_000, status), "2026-11-05T12:00:00+00:00");
  // A start reported hours ago (the window has moved on since): now - 30 days.
  assert.equal(semanticSearchStartAt(30, now + 7 * 3_600_000, status), "2026-11-05T19:00:00.000Z");
  assert.equal(semanticSearchStartAt(90, now, status), "2026-09-06T12:00:00.000Z");
  assert.equal(semanticSearchStartAt(0, now, status), "");
  // Inside the window: memory only. Before it, or all time: the database too.
  assert.equal(semanticSearchOlderRead(status, now - 7 * DAY, now), null);
  assert.equal(semanticSearchOlderRead(status, Date.parse("2026-11-05T12:00:00Z"), now), null);
  assert.deepEqual(semanticSearchOlderRead(status, now - 90 * DAY, now), { horizonMs: Date.parse("2026-11-05T12:00:00Z"), seconds: 9.4 });
  assert.deepEqual(semanticSearchOlderRead(status, null, now), { horizonMs: Date.parse("2026-11-05T12:00:00Z"), seconds: 9.4 });
  // No window, or the whole generation in memory: never.
  assert.equal(semanticSearchOlderRead({ search_cache: { window_days: 0 } }, null, now), null);
  // Without a loaded cache the horizon is estimated from the window; no time estimate.
  assert.deepEqual(semanticSearchOlderRead({ search_cache: { window_days: 30, horizon: "", older_read_seconds: null } }, null, now), { horizonMs: now - 30 * DAY, seconds: null });
  const day = (ms) => new Date(ms).toISOString().slice(0, 10);
  assert.equal(semanticOlderReadText(null, day), "");
  assert.equal(
    semanticOlderReadText({ horizonMs: Date.parse("2026-11-05T12:00:00Z"), seconds: 9.4 }, day),
    "Matches from before 2026-11-05 are read from the database, so this search takes longer (up to about 9 s).",
  );
  assert.match(semanticOlderReadText({ horizonMs: 0, seconds: 300 }, day), /up to about 5 min/);
  assert.doesNotMatch(semanticOlderReadText({ horizonMs: 0, seconds: null }, day), /about/);
  // A chosen period outside the list is offered too.
  assert.deepEqual(semanticSearchPeriods(status, 14), [7, 14, 30, 90, 365, 0]);
  assert.deepEqual(semanticSearchPeriods(status, 0), [7, 30, 90, 365, 0]);
  // Nothing older than the window: no note.
  assert.equal(semanticSearchOlderRead({ search_cache: { ...status.search_cache, older_rows: 0, older_read_seconds: 0 } }, null, now), null);
  // No cache: every search reads the database.
  const fallback = semanticSearchOlderRead({ search_cache: { state: "fallback", window_days: 30 } }, now - DAY, now);
  assert.deepEqual(fallback, { horizonMs: null, seconds: null });
  assert.match(semanticOlderReadText(fallback, day), /every match from the database/);
  // A session is restored only for the same period choice.
  const periodStorage = new MemoryStorage();
  writeSemanticSearchSession(periodStorage, { query: "van", cameraId: "", attributes: [], period: 90, results: [] });
  assert.equal(readSemanticSearchSession(periodStorage, "van", "", [], 90)?.period, 90);
  assert.equal(readSemanticSearchSession(periodStorage, "van", "", [], 30), null);
  // A link without a period restores the session with its period.
  assert.equal(readSemanticSearchSession(periodStorage, "van", "", [], null)?.period, 90);
  // A session saved before periods searched all time.
  periodStorage.setItem(SEMANTIC_SEARCH_SESSION_KEY, JSON.stringify({ query: "van", cameraId: "", attributes: [], results: [] }));
  assert.equal(readSemanticSearchSession(periodStorage, "van", "", [])?.period, 0);
  assert.equal(readSemanticSearchSession(periodStorage, "van", "", [], 30), null);
}

{
  const now = Date.parse("2026-12-05T12:00:00Z");
  const horizon = "2026-11-05T12:30:00+00:00";
  const status = { search_cache: { state: "ready", window_days: 30, horizon, older_rows: 9, older_read_seconds: 4.2 } };
  assert.equal(semanticReadEstimate(4.2), "about 4 s");
  assert.equal(semanticReadEstimate(150), "about 3 min");
  assert.equal(semanticReadEstimate(null), "");
  // A recent anchor searches the window, offering the time before it.
  assert.deepEqual(visualSearchWindow(status, now - 86_400_000, now),
    { startAt: horizon, windowDays: 30, older: { horizonMs: Date.parse(horizon), seconds: 4.2 } });
  assert.equal(visualSearchWindow(status, null, now).startAt, horizon);
  assert.equal(visualSearchWindow(status, Number.NaN, now).startAt, horizon);
  // An anchor from before the window searches all time.
  assert.equal(visualSearchWindow(status, now - 40 * 86_400_000, now).startAt, "");
  assert.equal(visualSearchWindow(status, now - 40 * 86_400_000, now).older.seconds, 4.2);
  // Every vector in memory, nothing older, or the cache unavailable: all time.
  const whole = { search_cache: { state: "ready", window_days: 0 } };
  assert.deepEqual(visualSearchWindow(whole, null, now), { startAt: "", windowDays: 0, older: null });
  assert.equal(visualSearchWindow({ search_cache: { ...status.search_cache, older_rows: 0 } }, null, now).startAt, "");
  const fallback = visualSearchWindow({ search_cache: { ...status.search_cache, state: "fallback" } }, null, now);
  assert.deepEqual(fallback, { startAt: "", windowDays: 0, older: { horizonMs: null, seconds: null } });
  // No status yet: the default window, read time unknown.
  const unknown = visualSearchWindow(null, null, now);
  assert.equal(unknown.windowDays, 30);
  assert.equal(unknown.startAt, new Date(now - 30 * 86_400_000).toISOString());
  assert.equal(unknown.older, null, "nothing is said about older vectors without a status");
  assert.equal(visualSearchWindow(null, now - 40 * 86_400_000, now).startAt, "");
  assert.equal(visualSearchWindow(null, now - 40 * 86_400_000, now).older, null);
  // The older-read note uses the start the request sends: a window just
  // rebuilt, read by a browser a few seconds behind, reads nothing older.
  const fresh = { search_cache: { state: "ready", window_days: 30, horizon: new Date(now - 30 * 86_400_000 + 5000).toISOString().replace(/\.\d+Z$/, "+00:00"), older_rows: 9, older_read_seconds: 40 } };
  assert.notEqual(semanticSearchOlderRead(fresh, now - 30 * 86_400_000, now), null);
  assert.equal(semanticSearchOlderRead(fresh, semanticSearchStartMs(30, now, fresh), now), null);
  assert.equal(semanticSearchStartMs(0, now, fresh), null);
  assert.equal(semanticSearchStartMs(7, now, fresh), now - 7 * 86_400_000);
}

console.log("semantic search state tests passed");
