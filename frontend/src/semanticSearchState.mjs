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

export function readSemanticSearchSession(storage, query, cameraId, attributes = []) {
  const expectedQuery = String(query || "").trim();
  const expectedAttributes = normalizeSemanticAttributes(attributes);
  if (!expectedQuery && !expectedAttributes.length) return null;
  try {
    const parsed = JSON.parse(storage?.getItem(SEMANTIC_SEARCH_SESSION_KEY) || "null");
    if (!parsed || String(parsed.query || "").trim() !== expectedQuery) return null;
    if (String(parsed.cameraId || "") !== String(cameraId || "")) return null;
    if (normalizeSemanticAttributes(parsed.attributes).join(",") !== expectedAttributes.join(",")) return null;
    if (!Array.isArray(parsed.results)) return null;
    return { query: expectedQuery, cameraId: String(cameraId || ""), attributes: expectedAttributes, results: parsed.results };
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
