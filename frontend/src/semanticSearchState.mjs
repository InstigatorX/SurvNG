export const SEMANTIC_SEARCH_HISTORY_KEY = "survng.semanticSearchHistory.v1";
export const SEMANTIC_SEARCH_SESSION_KEY = "survng.semanticSearchSession.v1";

export function semanticSearchResultsForCamera(results, cameraId) {
  const items = Array.isArray(results) ? results : [];
  const selectedCameraId = String(cameraId || "");
  return selectedCameraId
    ? items.filter((result) => String(result?.event?.camera_id || "") === selectedCameraId)
    : items;
}

// Person attribute keys, de-duplicated and sorted so a search's identity
// does not depend on the order checkboxes were ticked.
export function normalizeSemanticAttributes(values) {
  if (!Array.isArray(values)) return [];
  return [...new Set(values.map((value) => String(value || "").trim()).filter(Boolean))].sort();
}

// Calibrated attribute groups from /api/semantic-search/status, or none
// when attributes are off, uncalibrated or for another model.
export function semanticAttributeGroups(status) {
  const attributes = status?.attributes;
  if (attributes?.state !== "ready" || !Array.isArray(attributes.groups)) return [];
  return attributes.groups
    .map((group) => ({
      key: String(group?.key || ""),
      label: String(group?.label || group?.key || ""),
      attributes: (Array.isArray(group?.attributes) ? group.attributes : [])
        .map((item) => ({ key: String(item?.key || ""), label: String(item?.label || item?.key || "") }))
        .filter((item) => item.key),
    }))
    .filter((group) => group.key && group.attributes.length);
}

// Keep only attributes the server currently offers, so a bookmarked or
// remembered filter cannot be sent once its calibration is gone.
export function availableSemanticAttributes(groups, selected) {
  const offered = new Set((groups || []).flatMap((group) => (group.attributes || []).map((item) => item.key)));
  return normalizeSemanticAttributes(selected).filter((key) => offered.has(key));
}

// The status says which attributes are offered for good: not while the
// status is still loading, Smart Search is starting ("waiting"), or prompt
// encoding is briefly failing ("error"). Only a settled answer may drop a
// user's selected filters.
export function semanticAttributesSettled(status) {
  return Boolean(status) && !["waiting", "error"].includes(status?.attributes?.state);
}

// Display names seen so far, updated with the current groups. A ticked
// attribute that is not offered for a while (Smart Search restarting) keeps
// its name instead of falling back to its key. Unchanged input keeps the
// same Map, so memoized consumers do not re-render.
export function mergeSemanticAttributeLabels(previous, groups) {
  const current = semanticAttributeLabels(groups);
  if ([...current].every(([key, label]) => previous?.get?.(key) === label)) return previous || current;
  const merged = new Map(previous || []);
  for (const [key, label] of current) merged.set(key, label);
  return merged;
}

export function semanticAttributeLabels(groups) {
  const labels = new Map();
  for (const group of groups || []) {
    for (const item of group.attributes || []) labels.set(item.key, item.label);
  }
  return labels;
}

export function toggleSemanticAttribute(selected, key) {
  const current = normalizeSemanticAttributes(selected);
  return current.includes(key)
    ? current.filter((value) => value !== key)
    : normalizeSemanticAttributes([...current, key]);
}

// Short description of a search: the query, the attributes, or both.
export function semanticSearchSummary(query, attributes, labels) {
  const text = String(query || "").trim();
  const names = normalizeSemanticAttributes(attributes).map((key) => labels?.get?.(key) || key.replaceAll("_", " "));
  if (text && names.length) return `“${text}” · ${names.join(", ")}`;
  if (text) return `“${text}”`;
  return names.join(", ");
}

function searchIdentity(entry) {
  return `${entry.query.toLocaleLowerCase()}\u0000${entry.cameraId}\u0000${entry.attributes.join(",")}`;
}

function normalizedEntry(value) {
  const query = String(value?.query || "").trim();
  const attributes = normalizeSemanticAttributes(value?.attributes);
  if (!query && !attributes.length) return null;
  return {
    query,
    cameraId: String(value?.cameraId || "").trim(),
    attributes,
    searchedAt: String(value?.searchedAt || ""),
  };
}

export function readSemanticSearchHistory(storage) {
  try {
    const parsed = JSON.parse(storage?.getItem(SEMANTIC_SEARCH_HISTORY_KEY) || "[]");
    if (!Array.isArray(parsed)) return [];
    return parsed.map(normalizedEntry).filter(Boolean).slice(0, 5);
  } catch {
    return [];
  }
}

export function addSemanticSearchHistory(history, value) {
  const entry = normalizedEntry(value);
  if (!entry) return Array.isArray(history) ? history.slice(0, 5) : [];
  const identity = searchIdentity(entry);
  return [
    entry,
    ...(Array.isArray(history) ? history : []).filter((candidate) => {
      const normalized = normalizedEntry(candidate);
      return normalized && searchIdentity(normalized) !== identity;
    }),
  ].slice(0, 5);
}

export function writeSemanticSearchHistory(storage, history) {
  try {
    storage?.setItem(SEMANTIC_SEARCH_HISTORY_KEY, JSON.stringify((history || []).slice(0, 5)));
    return true;
  } catch {
    return false;
  }
}

// ``period`` is the search period in days (0: all time) a link asks for:
// the session is restored only for that period. Null (a link without one)
// restores any; the session's period comes back with it. Sessions saved
// before periods searched all time.
export function readSemanticSearchSession(storage, query, cameraId, attributes = [], period = null) {
  const expectedQuery = String(query || "").trim();
  const expectedAttributes = normalizeSemanticAttributes(attributes);
  const expectedPeriod = normalizeSemanticSearchPeriod(period);
  if (!expectedQuery && !expectedAttributes.length) return null;
  try {
    const parsed = JSON.parse(storage?.getItem(SEMANTIC_SEARCH_SESSION_KEY) || "null");
    if (!parsed || String(parsed.query || "").trim() !== expectedQuery) return null;
    if (String(parsed.cameraId || "") !== String(cameraId || "")) return null;
    if (normalizeSemanticAttributes(parsed.attributes).join(",") !== expectedAttributes.join(",")) return null;
    const savedPeriod = "period" in parsed ? normalizeSemanticSearchPeriod(parsed.period) : 0;
    if (expectedPeriod !== null && savedPeriod !== expectedPeriod) return null;
    if (!Array.isArray(parsed.results)) return null;
    return { query: expectedQuery, cameraId: String(cameraId || ""), attributes: expectedAttributes, period: savedPeriod, results: parsed.results };
  } catch {
    return null;
  }
}

export function writeSemanticSearchSession(storage, value) {
  const query = String(value?.query || "").trim();
  const attributes = normalizeSemanticAttributes(value?.attributes);
  if ((!query && !attributes.length) || !Array.isArray(value?.results)) return false;
  try {
    storage?.setItem(SEMANTIC_SEARCH_SESSION_KEY, JSON.stringify({
      query,
      cameraId: String(value.cameraId || ""),
      attributes,
      period: normalizeSemanticSearchPeriod(value.period),
      results: value.results,
    }));
    return true;
  } catch {
    return false;
  }
}

export function clearSemanticSearchSession(storage) {
  try {
    storage?.removeItem(SEMANTIC_SEARCH_SESSION_KEY);
    return true;
  } catch {
    return false;
  }
}

// Search periods offered, in days; 0 is all time. The server keeps the last
// search_cache.window_days of vectors in memory: a search reaching further
// back also reads older vectors from the database and takes longer.
export const SEMANTIC_SEARCH_PERIODS = [7, 30, 90, 365, 0];
const DAY_MS = 86_400_000;

export function normalizeSemanticSearchPeriod(value) {
  if (value === null || value === undefined || value === "") return null;
  const days = Number(value);
  return Number.isInteger(days) && days >= 0 && days <= 3650 ? days : null;
}

// Days the server scores from memory, or 0 when it keeps every vector there
// (or does not say).
export function semanticCacheWindowDays(status) {
  const days = Number(status?.search_cache?.window_days);
  return Number.isInteger(days) && days > 0 ? days : 0;
}

// The offered periods, with the server's window and the current choice
// (from a link, or an earlier window) among them.
export function semanticSearchPeriods(status, chosen = null) {
  const windowDays = semanticCacheWindowDays(status);
  const days = new Set(SEMANTIC_SEARCH_PERIODS.filter(Boolean));
  if (windowDays) days.add(windowDays);
  const period = normalizeSemanticSearchPeriod(chosen);
  if (period) days.add(period);
  return [...[...days].sort((a, b) => a - b), 0];
}

// The server's default window, used until its status says otherwise (or
// when the status cannot be read), so a search never quietly covers all time.
export const DEFAULT_SEMANTIC_SEARCH_PERIOD = 30;

// A chosen period, else the server's window (0, all time, when it keeps
// every vector in memory).
export function effectiveSemanticSearchPeriod(period, status) {
  const chosen = normalizeSemanticSearchPeriod(period);
  if (chosen !== null) return chosen;
  return status?.search_cache ? semanticCacheWindowDays(status) : DEFAULT_SEMANTIC_SEARCH_PERIOD;
}

export function semanticSearchPeriodLabel(days) {
  if (!days) return "All time";
  if (days === 365) return "Last year";
  return days === 1 ? "Last day" : `Last ${days} days`;
}

// The start_at to send for a period, or "" for all time. For the server's
// own window, not before the window's start as the server last reported
// it: the browser's clock can be behind, and a start a moment before the
// window also reads the database. A reported start can be hours old (the
// window moves on at each rebuild), so the later of the two is sent.
export function semanticSearchStartAt(days, nowMs = Date.now(), status = null) {
  if (!(days > 0)) return "";
  const computed = nowMs - days * DAY_MS;
  const horizon = String(status?.search_cache?.horizon || "");
  const reported = Date.parse(horizon);
  if (days === semanticCacheWindowDays(status) && Number.isFinite(reported) && reported >= computed) return horizon;
  return new Date(computed).toISOString();
}

// The start a search for ``days`` sends, in ms, or null for all time: what
// the older-read note must use, so the note and the request agree.
export function semanticSearchStartMs(days, nowMs = Date.now(), status = null) {
  const startAt = semanticSearchStartAt(days, nowMs, status);
  return startAt ? Date.parse(startAt) : null;
}

// Whether a search starting at ``startMs`` (null: no start) also reads
// vectors older than the server's window: { horizonMs, seconds } or null.
// ``seconds`` is the server's estimate for reading all of them, if known.
// While the cache is unavailable ("fallback"), every search reads the
// database: { horizonMs: null, seconds: null }.
export function semanticSearchOlderRead(status, startMs, nowMs = Date.now()) {
  const cache = status?.search_cache;
  if (cache?.state === "fallback") return { horizonMs: null, seconds: null };
  const windowDays = semanticCacheWindowDays(status);
  // Nothing before the window: nothing extra to read.
  if (!windowDays || cache?.older_rows === 0) return null;
  const parsed = Date.parse(String(status?.search_cache?.horizon || ""));
  const horizonMs = Number.isFinite(parsed) ? parsed : nowMs - windowDays * DAY_MS;
  if (startMs !== null && startMs !== undefined && startMs >= horizonMs) return null;
  const seconds = Number(status?.search_cache?.older_read_seconds);
  return { horizonMs, seconds: Number.isFinite(seconds) && seconds > 0 ? seconds : null };
}

// "about 4 s" or "about 2 min" for an estimate in seconds, or "".
export function semanticReadEstimate(seconds) {
  if (!(Number(seconds) > 0)) return "";
  return `about ${seconds >= 90 ? `${Math.round(seconds / 60)} min` : `${Math.max(1, Math.round(seconds))} s`}`;
}

export function semanticOlderReadText(older, formatDate) {
  if (!older) return "";
  if (older.horizonMs === null) return "Smart Search is reading every match from the database for now, so searches take longer.";
  const estimate = semanticReadEstimate(older.seconds);
  return `Matches from before ${formatDate(older.horizonMs)} are read from the database, so this search takes longer${estimate ? ` (up to ${estimate})` : ""}.`;
}

// Where an image search ("Similar" on an incident, a timeline frame search)
// starts. It covers the server's window, which is scored from memory, and
// offers the time before it on request: { startAt, windowDays, older }.
// startAt "" (windowDays 0) is all time: when every vector is in memory,
// nothing is older, the cache is unavailable, or the anchor (ms) is itself
// from before the window, where its own neighbours are. ``older`` is the
// semanticSearchOlderRead of an all-time search; with no status yet, the
// default window is assumed and nothing is said about older vectors.
export function visualSearchWindow(status, anchorMs = null, nowMs = Date.now()) {
  const known = Boolean(status?.search_cache);
  const days = known ? semanticCacheWindowDays(status) : DEFAULT_SEMANTIC_SEARCH_PERIOD;
  const older = known ? semanticSearchOlderRead(status, null, nowMs) : null;
  if (!days || (known && (!older || older.horizonMs === null))) return { startAt: "", windowDays: 0, older };
  const startAt = semanticSearchStartAt(days, nowMs, status);
  const anchor = Number(anchorMs);
  if (anchorMs !== null && Number.isFinite(anchor) && anchor < Date.parse(startAt)) {
    return { startAt: "", windowDays: 0, older };
  }
  return { startAt, windowDays: days, older };
}

// The window's start as a short date in the site's time zone.
export function semanticHorizonDate(ms, timeZone) {
  const options = { month: "short", day: "numeric", year: "numeric" };
  try {
    return new Date(ms).toLocaleDateString(undefined, timeZone ? { ...options, timeZone } : options);
  } catch {
    return new Date(ms).toLocaleDateString(undefined, options);
  }
}
