import { appUrl } from "./api.js";

export function eventSnapshotUrl(event, revision) {
  if (event?.snapshot_url) return appUrl(event.snapshot_url);
  const eventId = Number(event?.representative_event_id || event?.id);
  if (!Number.isFinite(eventId)) return "";
  const params = new URLSearchParams();
  if (event?.evidence_revision != null) params.set("v", String(event.evidence_revision));
  if (revision != null) params.set("revision", String(revision));
  const query = params.size ? `?${params}` : "";
  return appUrl(`/api/events/${eventId}/snapshot.jpg${query}`);
}

export function eventSnapshotDownloadUrl(event) {
  const snapshotUrl = eventSnapshotUrl(event);
  if (!snapshotUrl) return "";
  const [path, hash] = snapshotUrl.split("#", 2);
  return `${path}${path.includes("?") ? "&" : "?"}download=true${hash == null ? "" : `#${hash}`}`;
}

// Thumbnail widths come from a short list so that nearby tile sizes share one
// stored image. The pixel density is capped at 2: beyond that the extra detail
// is not visible at tile size and the image is several times heavier.
export const THUMBNAIL_WIDTHS = Object.freeze([240, 320, 480, 640, 960]);

export function thumbnailWidthFor(cssWidth, devicePixelRatio = 1) {
  const density = Math.max(1, Math.min(2, Number(devicePixelRatio) || 1));
  const needed = Math.max(1, Number(cssWidth) || 0) * density;
  return THUMBNAIL_WIDTHS.find((width) => width >= needed) || THUMBNAIL_WIDTHS[THUMBNAIL_WIDTHS.length - 1];
}

export function eventThumbnailUrl(event, width = 720, quality = 82, options = {}) {
  if (event?.snapshot_url) {
    if (!event.snapshot_observation_id && !event.snapshot_evidence_id) return appUrl(event.snapshot_url);
    const params = new URLSearchParams({
      width: String(Math.max(160, Math.min(2560, Math.round(Number(width) || 720)))),
      quality: String(Math.max(50, Math.min(95, Math.round(Number(quality) || 82)))),
    });
    // Naming the file version lets the browser keep the picture without asking again.
    if (event.image_version) params.set("s", String(event.image_version));
    // A saved image is cropped from its full-size original on the server,
    // around the given box in that image's pixels.
    const box = options?.objectFocus ? options.focusBox : null;
    if (box && [box.x1, box.y1, box.x2, box.y2].every(Number.isFinite) && box.x2 > box.x1 && box.y2 > box.y1) {
      params.set("focus_bbox", [box.x1, box.y1, box.x2, box.y2].map((value) => String(Math.round(value))).join(","));
      const zoom = Number(options.zoom);
      if (Number.isFinite(zoom)) params.set("zoom", String(zoom));
      const aspectW = Number(options.aspectWidth);
      const aspectH = Number(options.aspectHeight);
      if (Number.isFinite(aspectW) && Number.isFinite(aspectH) && aspectW > 0 && aspectH > 0) {
        params.set("aspect_w", String(aspectW));
        params.set("aspect_h", String(aspectH));
      }
    }
    return appUrl(`${event.snapshot_url}${event.snapshot_url.includes("?") ? "&" : "?"}${params}`);
  }
  const eventId = Number(event?.representative_event_id || event?.id);
  if (!Number.isFinite(eventId)) return "";
  const params = new URLSearchParams({
    width: String(Math.max(160, Math.min(2560, Math.round(Number(width) || 720)))),
    quality: String(Math.max(50, Math.min(95, Math.round(Number(quality) || 82)))),
  });
  if (event?.evidence_revision != null) params.set("v", String(event.evidence_revision));
  if (event?.image_version) params.set("s", String(event.image_version));
  if (options?.objectFocus) {
    params.set("object_focus", "true");
    if (options.incidentEligibleOnly) params.set("incident_eligible_only", "true");
    const zoom = Number(options.zoom);
    if (Number.isFinite(zoom)) params.set("zoom", String(zoom));
    const aspectW = Number(options.aspectWidth);
    const aspectH = Number(options.aspectHeight);
    if (Number.isFinite(aspectW) && Number.isFinite(aspectH) && aspectW > 0 && aspectH > 0) {
      params.set("aspect_w", String(aspectW));
      params.set("aspect_h", String(aspectH));
    }
  }
  return appUrl(`/api/events/${eventId}/thumbnail.jpg?${params.toString()}`);
}
export function eventClipUrl(eventId, before = 5, after = 5, source = "main") {
  const params = new URLSearchParams({ before: before.toFixed(3), after: after.toFixed(3), source });
  return appUrl(`/api/events/${eventId}/clip.mp4?${params.toString()}`);
}

export function recordingDayUrl(cameraId, startEpoch, endEpoch, source, includeIdentities = true) {
  const params = new URLSearchParams({
    start_epoch: startEpoch.toFixed(3),
    end_epoch: endEpoch.toFixed(3),
    source,
    include_identities: includeIdentities ? "true" : "false",
  });
  if (!includeIdentities) params.set("compact", "true");
  return appUrl(`/api/cameras/${cameraId}/recordings/day?${params.toString()}`);
}

export function recordingWindowUrl(cameraId, startEpoch, endEpoch, source) {
  const params = new URLSearchParams({
    start_epoch: startEpoch.toFixed(3),
    end_epoch: endEpoch.toFixed(3),
    source,
  });
  return appUrl(`/api/cameras/${cameraId}/recordings/window?${params.toString()}`);
}

export function recordingPreviewStripUrl(cameraId, epoch, source, width = 320) {
  const params = new URLSearchParams({
    epoch: epoch.toFixed(3),
    source,
    width: String(Math.max(160, Math.min(640, Math.round(width)))),
  });
  return appUrl(`/api/cameras/${cameraId}/recordings/preview-strip.jpg?${params.toString()}`);
}

// Frame stepping: every frame time of the segment holding `epoch`, and the
// exact frame on screen at a time from that list (to the microsecond, as the
// list gives it, so the server finds the same frame).
export function recordingFramesUrl(cameraId, epoch, source) {
  const params = new URLSearchParams({ epoch: epoch.toFixed(6), source });
  return appUrl(`/api/cameras/${cameraId}/recordings/frames.json?${params.toString()}`);
}

export function recordingFrameUrl(cameraId, epoch, source, width = 1280) {
  const params = new URLSearchParams({
    epoch: epoch.toFixed(6),
    source,
    width: String(Math.max(320, Math.min(1920, Math.round(width)))),
  });
  return appUrl(`/api/cameras/${cameraId}/recordings/frame.jpg?${params.toString()}`);
}

export function recordingUpdatesUrl(cameraId, startEpoch, endEpoch, afterEpoch, source, includeIdentities = true) {
  const params = new URLSearchParams({
    start_epoch: startEpoch.toFixed(3),
    end_epoch: endEpoch.toFixed(3),
    after_epoch: afterEpoch.toFixed(3),
    source,
    include_identities: includeIdentities ? "true" : "false",
  });
  return appUrl(`/api/cameras/${cameraId}/recordings/updates?${params.toString()}`);
}

export function recordingDayHlsUrl(cameraId, startEpoch, endEpoch, source, startMedia = null, growing = false) {
  const params = new URLSearchParams({
    start_epoch: startEpoch.toFixed(3),
    end_epoch: endEpoch.toFixed(3),
    source,
  });
  if (Number.isFinite(startMedia) && startMedia > 0) {
    params.set("start", Number(startMedia).toFixed(3));
  }
  if (growing) params.set("growing", "true");
  return appUrl(`/api/cameras/${cameraId}/recordings/day.m3u8?${params.toString()}`);
}

export function recordingSegmentUrl(cameraId, epoch, source, transcode = false, approximate = null) {
  // This lookup uses the inclusive start of a half-open index interval.
  // Rounding down, even by a fraction of a millisecond, can select its predecessor.
  const params = new URLSearchParams({ epoch: String(epoch), source, mobile: String(transcode) });
  if (approximate) params.set("approximate", approximate);
  return appUrl(`/api/cameras/${cameraId}/recordings/segment.mp4?${params.toString()}`);
}

export function recordingGridDayUrl(startEpoch, endEpoch, source, includeIdentities = true) {
  const params = new URLSearchParams({
    start_epoch: startEpoch.toFixed(3),
    end_epoch: endEpoch.toFixed(3),
    source,
    include_identities: includeIdentities ? "true" : "false",
  });
  if (!includeIdentities) params.set("compact", "true");
  return appUrl(`/api/recordings/grid/day?${params.toString()}`);
}

export function recordingGridUpdatesUrl(startEpoch, endEpoch, afterEpoch, source, includeIdentities = true) {
  const params = new URLSearchParams({
    start_epoch: startEpoch.toFixed(3),
    end_epoch: endEpoch.toFixed(3),
    after_epoch: afterEpoch.toFixed(3),
    source,
    include_identities: includeIdentities ? "true" : "false",
  });
  return appUrl(`/api/recordings/grid/updates?${params.toString()}`);
}

export function recordingPreviewUrl(cameraId, epoch, source, options = {}) {
  const params = new URLSearchParams({
    epoch: epoch.toFixed(3),
    source,
  });
  const width = Number(options.width);
  if (Number.isFinite(width)) {
    params.set("width", String(Math.max(320, Math.min(1920, Math.round(width)))));
  }
  if (options.exact) params.set("exact", "true");
  return appUrl(`/api/cameras/${cameraId}/recordings/preview.jpg?${params.toString()}`);
}
