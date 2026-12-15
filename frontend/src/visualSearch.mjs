import {
  normalizeIncidentThumbnailObjectFocus,
  normalizeIncidentThumbnailObjectFocusZoom,
} from "./incidentNavigation.mjs";

const DEFAULT_VEHICLE_REID_LABELS = ["car", "truck", "bus", "motorcycle"];

/** True only for an explicit object index. `Number(null) === 0`, so null must not count. */
export function isValidObjectIndex(value) {
  if (value == null || value === "") return false;
  const numeric = Number(value);
  return Number.isInteger(numeric) && numeric >= 0;
}

export function visualSearchObjects(event) {
  return (Array.isArray(event?.objects) ? event.objects : [])
    .filter((object) => object && typeof object === "object"
      && String(object.label || "").trim()
      && object.snapshot_visible !== false);
}

export function visualSearchRequest({
  eventId,
  objectIndex,
  cameraFilter = "all",
  objectFilter = "all",
  startAt = "",
  endAt = "",
  limit = 50,
  sourceKinds = [],
  excludeAnchor = true,
}) {
  return {
    event_id: Number(eventId),
    object_index: Math.max(0, Number(objectIndex) || 0),
    camera_ids: cameraFilter && cameraFilter !== "all" ? [cameraFilter] : [],
    object_labels: objectFilter && objectFilter !== "all" ? [objectFilter] : [],
    start_at: String(startAt || ""),
    end_at: String(endAt || ""),
    limit: Math.max(1, Math.min(100, Number(limit) || 50)),
    source_kinds: Array.isArray(sourceKinds) ? sourceKinds.slice(0, 10) : [],
    exclude_anchor: Boolean(excludeAnchor),
  };
}

function clampFraction(value) {
  return Math.max(0, Math.min(1, Number(value) || 0));
}

export function normalizeVisualFrameCrop(crop, minimumSize = 0) {
  const x = clampFraction(crop?.x);
  const y = clampFraction(crop?.y);
  const width = Math.min(clampFraction(crop?.width), 1 - x);
  const height = Math.min(clampFraction(crop?.height), 1 - y);
  const minimum = Math.max(0, Number(minimumSize) || 0);
  if (width <= minimum || height <= minimum) return null;
  return { x, y, width, height };
}

export function visualFrameCropFromPoints(start, end, minimumSize = 0.005) {
  const startX = clampFraction(start?.x);
  const startY = clampFraction(start?.y);
  const endX = clampFraction(end?.x);
  const endY = clampFraction(end?.y);
  return normalizeVisualFrameCrop({
    x: Math.min(startX, endX),
    y: Math.min(startY, endY),
    width: Math.abs(endX - startX),
    height: Math.abs(endY - startY),
  }, minimumSize);
}

export function visualFrameSearchRequest({
  cameraId,
  epoch,
  source = "main",
  crop,
  cameraFilter = "all",
  objectFilter = "all",
  startAt = "",
  endAt = "",
  limit = 50,
  minimumScore = -1,
  sourceKinds = [],
  excludeEventId = null,
}) {
  const normalizedCrop = normalizeVisualFrameCrop(crop);
  if (!normalizedCrop) throw new TypeError("A non-empty frame crop is required");
  const request = {
    camera_id: String(cameraId || ""),
    epoch: Number(epoch),
    source: source === "live" ? "live" : "main",
    ...normalizedCrop,
    camera_ids: cameraFilter && cameraFilter !== "all" ? [cameraFilter] : [],
    object_labels: objectFilter && objectFilter !== "all" ? [objectFilter] : [],
    start_at: String(startAt || ""),
    end_at: String(endAt || ""),
    limit: Math.max(1, Math.min(100, Number(limit) || 50)),
    minimum_score: Math.max(-1, Math.min(1, Number(minimumScore) || 0)),
    source_kinds: Array.isArray(sourceKinds) ? sourceKinds.slice(0, 10) : [],
  };
  if (Number.isInteger(Number(excludeEventId)) && Number(excludeEventId) > 0) {
    request.exclude_event_id = Number(excludeEventId);
  }
  return request;
}

export function drawContainedCropPreview(canvas, image, crop) {
  if (!canvas || !image || !crop || !image.naturalWidth || !image.naturalHeight) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const sourceX = Math.floor(crop.x * image.naturalWidth);
  const sourceY = Math.floor(crop.y * image.naturalHeight);
  const sourceWidth = Math.max(1, Math.ceil(crop.width * image.naturalWidth));
  const sourceHeight = Math.max(1, Math.ceil(crop.height * image.naturalHeight));
  const scale = Math.min(canvas.width / sourceWidth, canvas.height / sourceHeight);
  const drawWidth = Math.max(1, Math.floor(sourceWidth * scale));
  const drawHeight = Math.max(1, Math.floor(sourceHeight * scale));
  const offsetX = Math.floor((canvas.width - drawWidth) / 2);
  const offsetY = Math.floor((canvas.height - drawHeight) / 2);
  context.clearRect(0, 0, canvas.width, canvas.height);
  context.drawImage(
    image,
    sourceX,
    sourceY,
    sourceWidth,
    sourceHeight,
    offsetX,
    offsetY,
    drawWidth,
    drawHeight,
  );
}

function evidenceFocusBbox(result) {
  const bbox = result?.evidence?.bbox;
  if (!Array.isArray(bbox) || bbox.length !== 4) return "";
  const values = bbox.map((value) => Math.round(Number(value)));
  if (values.some((value) => !Number.isInteger(value))) return "";
  if (values[2] <= values[0] || values[3] <= values[1]) return "";
  return values.join(",");
}

function withQuery(url, params) {
  const query = params.toString();
  if (!query) return url;
  return `${url}${url.includes("?") ? "&" : "?"}${query}`;
}

export function semanticSearchResultImageUrl(result, {
  objectFocus = "off",
  focused = false,
  zoom = 1,
  width = 960,
  quality = 82,
  aspectWidth = 16,
  aspectHeight = 9,
} = {}) {
  const snapshotUrl = String(result?.snapshot_url || "");
  const mode = normalizeIncidentThumbnailObjectFocus(objectFocus);
  const crop = mode === "auto" || (mode === "button" && focused);
  if (!crop) return snapshotUrl;
  // Object-crop hits store the matched box in the displayed frame's pixels.
  // Observation snapshots are that full frame, so they have to be cropped too.
  const focusBbox = evidenceFocusBbox(result);
  const observationId = String(result?.evidence?.observation_id || "").trim();
  const zoomValue = String(normalizeIncidentThumbnailObjectFocusZoom(zoom));
  const widthValue = String(Math.max(160, Math.min(2560, Math.round(Number(width) || 960))));
  const qualityValue = String(Math.max(50, Math.min(95, Math.round(Number(quality) || 82))));
  if (observationId) {
    if (!snapshotUrl || !focusBbox) return snapshotUrl;
    return withQuery(snapshotUrl, new URLSearchParams({
      width: widthValue,
      quality: qualityValue,
      focus_bbox: focusBbox,
      zoom: zoomValue,
      aspect_w: String(aspectWidth),
      aspect_h: String(aspectHeight),
    }));
  }
  const eventId = Number(result?.event?.id);
  if (!Number.isInteger(eventId) || eventId <= 0) return snapshotUrl;
  const params = new URLSearchParams({
    width: widthValue,
    quality: qualityValue,
    zoom: zoomValue,
    aspect_w: String(aspectWidth),
    aspect_h: String(aspectHeight),
  });
  if (focusBbox) params.set("focus_bbox", focusBbox);
  else params.set("object_focus", "true");
  const revision = result?.event?.evidence_revision;
  if (revision != null && revision !== "") params.set("v", String(revision));
  return `/api/events/${eventId}/thumbnail.jpg?${params.toString()}`;
}

export function semanticResultThumbnailUrl(result, width = 240, quality = 72) {
  if (result?.thumbnail_url) return result.thumbnail_url;
  const eventId = Number(result?.event?.id);
  if (!Number.isInteger(eventId) || eventId <= 0) return "";
  const bbox = result?.evidence?.bbox;
  if (Array.isArray(bbox) && bbox.length === 4) {
    const params = new URLSearchParams({
      width: String(Math.max(160, Math.min(2560, Math.round(Number(width) || 240)))),
      quality: String(Math.max(50, Math.min(95, Math.round(Number(quality) || 72)))),
      focus_bbox: bbox.map((value) => String(Math.round(Number(value)))).join(","),
      aspect_w: "16",
      aspect_h: "11",
    });
    return `/api/events/${eventId}/thumbnail.jpg?${params.toString()}`;
  }
  const params = new URLSearchParams({
    width: String(Math.max(160, Math.min(2560, Math.round(Number(width) || 240)))),
    quality: String(Math.max(50, Math.min(95, Math.round(Number(quality) || 72)))),
    object_focus: "true",
    aspect_w: "16",
    aspect_h: "11",
  });
  return `/api/events/${eventId}/thumbnail.jpg?${params.toString()}`;
}

export function visualMatchLabel(matchStrength) {
  return ({
    strong_match: "Strong match",
    possible_match: "Possible match",
  })[String(matchStrength || "")] || "Visually similar";
}

export function appearanceCapableLabel(label, vehicleLabels = DEFAULT_VEHICLE_REID_LABELS) {
  const normalized = String(label || "").trim().toLowerCase();
  if (!normalized) return false;
  if (normalized === "person") return true;
  const vehicles = Array.isArray(vehicleLabels) && vehicleLabels.length
    ? vehicleLabels
    : DEFAULT_VEHICLE_REID_LABELS;
  return vehicles.map((item) => String(item || "").trim().toLowerCase()).includes(normalized);
}

export function resolveObjectTrackId(object, event = null) {
  const direct = Number(object?.track_id);
  if (Number.isInteger(direct) && direct > 0) return direct;
  const tracks = Array.isArray(event?.object_tracking?.tracks)
    ? event.object_tracking.tracks
    : [];
  const label = String(object?.label || "").trim().toLowerCase();
  if (!label || !tracks.length) return null;
  const matching = tracks.filter((track) => (
    String(track?.label || "").trim().toLowerCase() === label
    && Number.isInteger(Number(track?.track_id))
    && Number(track.track_id) > 0
  ));
  if (matching.length === 1) return Number(matching[0].track_id);
  const cover = Number(event?.object_tracking?.cover_primary_track_id);
  if (Number.isInteger(cover) && cover > 0 && matching.some((track) => Number(track.track_id) === cover)) {
    return cover;
  }
  return null;
}

export function appearanceMatchesPath(eventId, { hours = 24, limit = 12, trackId = null, crossCameraOnly = true } = {}) {
  const params = new URLSearchParams({
    hours: String(Math.max(0.25, Math.min(720, Number(hours) || 24))),
    limit: String(Math.max(1, Math.min(100, Number(limit) || 12))),
    cross_camera_only: crossCameraOnly ? "true" : "false",
  });
  if (Number.isInteger(Number(trackId)) && Number(trackId) > 0) {
    params.set("track_id", String(Number(trackId)));
  }
  return `/api/events/${Number(eventId)}/appearance-matches?${params.toString()}`;
}

export function normalizeAppearanceFindSimilarHits(matches, { requireVisuallySimilar = true } = {}) {
  return (Array.isArray(matches) ? matches : [])
    .filter((match) => {
      const eventId = Number(match?.event_id);
      if (!Number.isInteger(eventId) || eventId <= 0) return false;
      if (requireVisuallySimilar && !match?.visually_similar) return false;
      return true;
    })
    .map((match) => ({
      query_mode: "appearance",
      score: Number(match.similarity) || 0,
      rank_score: Number(match.similarity) || 0,
      match_strength: match.visually_similar ? "appearance_match" : "appearance_candidate",
      evidence: {
        source_kind: "appearance",
        object_label: String(match.candidate_label || match.anchor_label || ""),
        anchor_track_id: match.anchor_track_id ?? null,
        candidate_track_id: match.candidate_track_id ?? null,
      },
      event: {
        id: Number(match.event_id),
        camera_id: String(match.camera_id || ""),
        created_at: String(match.created_at || ""),
      },
      snapshot_url: "",
    }));
}

export function normalizeVisualFindSimilarHits(results) {
  return (Array.isArray(results) ? results : [])
    .map((result) => {
      const event = result?.event || {};
      const eventId = Number(event.id);
      if (!Number.isInteger(eventId) || eventId <= 0) return null;
      return {
        ...result,
        query_mode: "visual",
        event: {
          id: eventId,
          camera_id: String(event.camera_id || ""),
          created_at: String(event.created_at || ""),
          kind: event.kind,
          faces: event.faces,
        },
      };
    })
    .filter(Boolean);
}

export function mergeHybridFindSimilarResults({
  appearanceMatches = [],
  visualResults = [],
  limit = 16,
} = {}) {
  const bounded = Math.max(1, Math.min(48, Number(limit) || 16));
  const appearanceHits = normalizeAppearanceFindSimilarHits(appearanceMatches);
  const visualHits = normalizeVisualFindSimilarHits(visualResults);
  const merged = [];
  const seenEventIds = new Set();
  const seenIncidents = new Set();
  const include = (hit) => {
    const eventId = Number(hit?.event?.id);
    const cameraId = String(hit?.event?.camera_id || "").trim();
    const createdAt = String(hit?.event?.created_at || "").trim();
    // A single camera trigger can persist multiple event variants. They share
    // the exact capture timestamp and should remain one Find similar result.
    const incidentKey = cameraId && createdAt ? `${cameraId}:${createdAt}` : "";
    if (seenEventIds.has(eventId) || (incidentKey && seenIncidents.has(incidentKey))) return false;
    seenEventIds.add(eventId);
    if (incidentKey) seenIncidents.add(incidentKey);
    return true;
  };
  for (const hit of appearanceHits) {
    if (!include(hit)) continue;
    merged.push(hit);
    if (merged.length >= bounded) return merged;
  }
  for (const hit of visualHits) {
    if (!include(hit)) continue;
    merged.push(hit);
    if (merged.length >= bounded) break;
  }
  return merged;
}

// The results of one image search run over two periods (the server's
// window, then the time before it) as one list, best first. Image searches
// rank by raw similarity, so a scene incident in both keeps its better score
// and the top of the merged list is the top of an all-time search.
export function mergeVisualSearchPeriods(recent, older, limit = 50) {
  const best = new Map();
  for (const result of [...(Array.isArray(recent) ? recent : []), ...(Array.isArray(older) ? older : [])]) {
    const eventId = Number(result?.event?.id);
    if (!Number.isInteger(eventId) || eventId <= 0) continue;
    const key = result.incident_id ? `incident:${result.incident_id}` : `event:${eventId}`;
    const current = best.get(key);
    if (!current || scoreOf(result) > scoreOf(current)) best.set(key, result);
  }
  return [...best.values()]
    .sort((left, right) => scoreOf(right) - scoreOf(left))
    .slice(0, Math.max(1, Number(limit) || 50));
}

function scoreOf(result) {
  const score = Number(result?.score);
  return Number.isFinite(score) ? score : -Infinity;
}

export function hybridMatchLabel(result) {
  if (result?.query_mode === "appearance") {
    const similarity = Number(result.score);
    if (Number.isFinite(similarity)) return `Appearance ${Math.round(similarity * 100)}%`;
    return "Appearance match";
  }
  return visualMatchLabel(result?.match_strength);
}

export function hybridFindSimilarSubtitle({ objectLabel, usedAppearance, usedVisual, trackId }) {
  const label = String(objectLabel || "object").trim() || "object";
  if (usedAppearance && usedVisual) {
    return trackId
      ? `Appearance trail for ${label} #${trackId}, broadened with visual similarity`
      : `Appearance trail for ${label}, broadened with visual similarity`;
  }
  if (usedAppearance) {
    return trackId
      ? `Appearance matches for ${label} #${trackId}`
      : `Appearance matches for ${label}`;
  }
  return `Visually similar to ${label}`;
}
