import assert from "node:assert/strict";
import { createLiveIncidentFeed } from "../src/live/incidentFeed.mjs";
import { incidentClassOptions, pruneIncidentClassFilter } from "../src/incidentNavigation.mjs";
import { PICTURE_ZOOM_RESET, clampPictureZoom, pinchPictureZoom, zoomPictureAt, zoomPictureBy, adjacentIncident, createIncidentPageCache, incidentArrowNavigationAllowed, incidentDetectionFrameSize, incidentDetailQuery, incidentEvidenceFrames, incidentGalleryFrames, incidentEvidenceTimeline, incidentImageRenderRect, incidentIndexForEvent, incidentMosaicEvents, incidentMosaicPage, incidentObjectFocusAspect, incidentObjectFocusCropRect, incidentObjectFocusMaxScale, incidentObjectFocusStyle, incidentObjectIconName, incidentOpenedFromHref, incidentProgressiveImageWidth, incidentReturnPath, incidentThumbnailPageSize, incidentTrackingFrameSize, incidentZoomLayout, incidentsNewestFirst, incidentTriggerLabel, linkedIncidentEventFilter, normalizeIncidentThumbnailObjectFocus, normalizeIncidentThumbnailObjectFocusZoom, retainFocusedIncident, showIncidentCardAnnotations } from "../src/incidentNavigation.mjs";

const incidents = [
  { id: 100, events: [{ id: 101 }, { id: 102 }] },
  { id: 200, events: [{ id: 201 }] },
  { id: "300", events: [{ id: 301 }] },
];

assert.equal(incidentIndexForEvent(incidents, incidents[0]), 0);
assert.equal(incidentIndexForEvent(incidents, { id: 102 }), 0);
assert.equal(incidentIndexForEvent(incidents, { id: 999 }), -1);
assert.equal(adjacentIncident(incidents, incidents[0], 1), incidents[1]);
assert.equal(adjacentIncident(incidents, { id: 101 }, 1), incidents[1]);
assert.equal(adjacentIncident(incidents, { id: 201 }, -1), incidents[0]);
assert.equal(adjacentIncident(incidents, { id: 301 }, 1), incidents[0]);
assert.equal(adjacentIncident([incidents[0]], incidents[0], 1), null);
assert.equal(incidentArrowNavigationAllowed({ closest: () => null }), true);
assert.equal(incidentArrowNavigationAllowed({ closest: () => ({ tagName: "VIDEO" }) }), false);
const searchReturn = incidentReturnPath(`?event_ids=7&return_to=${encodeURIComponent("/search?q=red truck&camera=gate")}`);
const searchReturnUrl = new URL(searchReturn, "http://survng.local");
assert.equal(searchReturnUrl.pathname, "/search");
assert.equal(searchReturnUrl.searchParams.get("q"), "red truck");
assert.equal(searchReturnUrl.searchParams.get("camera"), "gate");
assert.equal(incidentReturnPath("?return_to=https://evil.test/search"), "");
assert.equal(incidentReturnPath("?return_to=//evil.test/search"), "");
assert.equal(incidentReturnPath(`?return_to=${encodeURIComponent("/.//evil.test")}`), "");
assert.equal(incidentReturnPath(`?return_to=${encodeURIComponent("/.//evil.test/search")}`), "");
assert.equal(incidentReturnPath(`?return_to=${encodeURIComponent("/search/.././/evil.test")}`), "");
assert.equal(incidentReturnPath("?return_to=/not-a-page"), "");
assert.equal(incidentReturnPath(""), "");
const openedFromSearch = new URL(incidentOpenedFromHref(12, "/search?q=truck"), "http://survng.local");
assert.equal(openedFromSearch.pathname, "/incidents");
assert.equal(openedFromSearch.searchParams.get("event_ids"), "12");
assert.equal(new URL(incidentReturnPath(openedFromSearch.search), "http://survng.local").pathname, "/search");
assert.equal(incidentOpenedFromHref(12, "https://evil.test/search"), "/incidents?event_ids=12");
assert.equal(incidentOpenedFromHref("bad", "/search"), "/incidents");
assert.equal(incidentDetailQuery(incidents[0]), "event_ids=101%2C102&gap_seconds=45");
assert.equal(incidentDetailQuery({ events: [{ id: 101 }, { id: 101 }, { id: "bad" }] }), "event_ids=101&gap_seconds=45");
assert.equal(incidentDetailQuery({ events: [] }), "");
assert.equal(linkedIncidentEventFilter({ kind: "motion", object_event_count: 0 }), "motion");
// The server files incidents by kind: a motion incident that saw an ignored cat is under Motion.
assert.equal(linkedIncidentEventFilter({ kind: "motion", object_event_count: 1, has_objects: true }), "motion");
assert.equal(linkedIncidentEventFilter({ kind: "object" }), "object");
assert.equal(linkedIncidentEventFilter({ kind: "doorbell", has_objects: true }), "motion");
assert.equal(linkedIncidentEventFilter({ kind: "speech" }), "motion");
// Payloads without a kind go by whether objects were detected.
assert.equal(linkedIncidentEventFilter({ object_event_count: 1 }), "object");
assert.equal(linkedIncidentEventFilter({ has_objects: true }), "object");
assert.equal(linkedIncidentEventFilter({ kind: "unknown" }), "motion");

const mosaicEvents = incidentMosaicEvents({ events: [
  { id: 3, created_at: "2026-08-08T12:00:03Z" },
  { id: 1, created_at: "2026-08-08T12:00:01Z" },
  { id: 2, created_at: "2026-08-08T12:00:02Z" },
  { id: 4, created_at: "invalid" },
] });
assert.deepEqual(mosaicEvents.map((event) => event.id), [1, 2, 3, 4]);
assert.deepEqual(incidentMosaicEvents({}), []);
assert.deepEqual(incidentMosaicPage(mosaicEvents, 0, 2), { items: mosaicEvents.slice(0, 2), page: 0, pageCount: 2 });
assert.deepEqual(incidentMosaicPage(mosaicEvents, 99, 2), { items: mosaicEvents.slice(2), page: 1, pageCount: 2 });
assert.deepEqual(incidentMosaicPage([], 0), { items: [], page: 0, pageCount: 1 });
const evidenceFrames = incidentEvidenceFrames({
  id: 10,
  created_at: "2026-08-08T12:00:00Z",
  objects: [{
    label: "person",
    confidence: 0.8,
    temporal_peak_confidence: 0.94,
    temporal_peak_confidence_offset_seconds: 4.5,
    temporal_sample_offset_seconds: 8,
  }],
  object_tracking: { tracks: [{ label: "person", box_history: [
    [1775649601, 0, 0, 10, 10],
    [1775649603, 0, 0, 20, 20],
  ] }] },
});
assert.deepEqual(evidenceFrames.map(({ key, label, epoch, kind }) => ({ key, label, epoch, kind })), [
  { key: "trigger", label: "Trigger", epoch: 1786190400, kind: "recording" },
  { key: "detection", label: "Best person", epoch: 1786190404.5, kind: "recording" },
  { key: "selected", label: "Selected", epoch: 1786190408, kind: "snapshot" },
  { key: "tracking", label: "Best person track", epoch: 1775649603, kind: "recording" },
]);
assert.equal(incidentEvidenceFrames({
  created_epoch: 100,
  objects: [{ label: "car", temporal_sample_offset_seconds: 8 }],
})[1].label, "Detected car");
assert.deepEqual(incidentEvidenceFrames({}), []);

const evidenceTimeline = incidentEvidenceTimeline({
  id: 99,
  created_epoch: 1,
  start_epoch: 1000,
  last_epoch: 1038,
  events: [
    { id: 2, created_epoch: 1010 },
    { id: 1, created_epoch: 1000 },
    { id: 3, created_epoch: 1030 },
  ],
  motion_observations: [
    { id: 9, created_epoch: 1020, reason: "event_state_active" },
    { id: 10, created_at: "bad" },
    { id: 11, created_epoch: 1038 },
  ],
});
assert.deepEqual(evidenceTimeline.frames.map((frame) => frame.event.id), [1, 2, 3]);
assert.equal(evidenceTimeline.startEpoch, 1000);
assert.equal(evidenceTimeline.endEpoch, 1038);
assert.equal(evidenceTimeline.durationSeconds, 38);
assert.equal(evidenceTimeline.frames[0].position, 0);
assert.ok(Math.abs(evidenceTimeline.frames[1].position - (10 / 38)) < 1e-9);
assert.ok(Math.abs(evidenceTimeline.frames[2].position - (30 / 38)) < 1e-9);
assert.deepEqual(evidenceTimeline.motionMarks.map((mark) => mark.label), ["Continued motion", "Continued motion"]);
assert.ok(Math.abs(evidenceTimeline.motionMarks[0].position - (20 / 38)) < 1e-9);
assert.equal(evidenceTimeline.motionMarks[1].position, 1);
assert.deepEqual(incidentEvidenceTimeline({}), { frames: [], motionMarks: [], startEpoch: 0, endEpoch: 0, durationSeconds: 0 });
assert.deepEqual(incidentEvidenceTimeline(null), { frames: [], motionMarks: [], startEpoch: 0, endEpoch: 0, durationSeconds: 0 });
const singleEvidenceFrame = incidentEvidenceTimeline({ id: 5, created_epoch: 50 });
assert.equal(singleEvidenceFrame.frames.length, 1);
assert.equal(singleEvidenceFrame.frames[0].position, 0.5);
assert.equal(singleEvidenceFrame.durationSeconds, 0);
const undatedEvidenceFrame = incidentEvidenceTimeline({
  events: [{ id: 1, created_epoch: 10 }, { id: 2 }],
});
assert.equal(undatedEvidenceFrame.frames[1].position, 1);

assert.equal(showIncidentCardAnnotations(false, true), true);
assert.equal(showIncidentCardAnnotations(false, false), false);
assert.equal(showIncidentCardAnnotations(true, true), false);
assert.equal(normalizeIncidentThumbnailObjectFocus("AUTO"), "auto");
assert.equal(normalizeIncidentThumbnailObjectFocus("button"), "button");
assert.equal(normalizeIncidentThumbnailObjectFocus("nope"), "off");

assert.equal(normalizeIncidentThumbnailObjectFocusZoom(2.5), 2.5);
assert.equal(normalizeIncidentThumbnailObjectFocusZoom(0.5), 0.5);
assert.equal(normalizeIncidentThumbnailObjectFocusZoom(0.2), 0.25);
assert.equal(normalizeIncidentThumbnailObjectFocusZoom(9), 5.5);
assert.deepEqual(incidentObjectFocusAspect(null, true), { width: 16, height: 9 });
assert.equal(incidentObjectFocusAspect(null, false), null);
assert.deepEqual(incidentObjectFocusAspect({ width: 16, height: 10 }, true), { width: 16, height: 10 });
{
  const contain = incidentImageRenderRect({ width: 674, height: 456 }, { width: 2251, height: 1266 }, "contain");
  assert.ok(contain);
  assert.ok(contain.y > 0);
  assert.equal(contain.width, 674);
}

assert.ok(Math.abs(incidentObjectFocusMaxScale(720, 160, 2) - 3.0375) < 1e-9);
assert.ok(incidentObjectFocusMaxScale(2560, 160, 2) >= 5);
{
  const loose = incidentObjectFocusCropRect(2000, 400, [{ x1: 900, y1: 150, x2: 1100, y2: 250 }], 0.5);
  const fitted = incidentObjectFocusCropRect(2000, 400, [{ x1: 900, y1: 150, x2: 1100, y2: 250 }], 1);
  const tight = incidentObjectFocusCropRect(2000, 400, [{ x1: 900, y1: 150, x2: 1100, y2: 250 }], 2);
  assert.ok(loose && fitted && tight);
  assert.ok(loose.width * loose.height > fitted.width * fitted.height);
  assert.ok(fitted.width * fitted.height > tight.width * tight.height);
}
{
  const crop = incidentObjectFocusCropRect(
    1920,
    1080,
    [{ x1: 400, y1: 200, x2: 600, y2: 500 }],
    1,
    16,
    9,
  );
  assert.ok(crop);
  assert.ok(Math.abs((crop.width / crop.height) - (16 / 9)) < 0.02);
  assert.ok(crop.x1 <= 400 && crop.y1 <= 200 && crop.x2 >= 600 && crop.y2 >= 500);
}
{
  const base = incidentObjectFocusStyle(
    { width: 200, height: 100 },
    [{ left: 80, top: 40, width: 40, height: 20 }],
    1,
  );
  const tighter = incidentObjectFocusStyle(
    { width: 200, height: 100 },
    [{ left: 80, top: 40, width: 40, height: 20 }],
    2,
  );
  const looser = incidentObjectFocusStyle(
    { width: 200, height: 100 },
    [{ left: 80, top: 40, width: 40, height: 20 }],
    0.5,
  );
  const capped = incidentObjectFocusStyle(
    { width: 200, height: 100 },
    [{ left: 80, top: 40, width: 40, height: 20 }],
    5,
    1.5,
  );
  assert.ok(base);
  assert.ok(tighter);
  assert.ok(looser);
  const baseScale = Number(/scale\(([^)]+)\)/.exec(base.transform)?.[1]);
  const tighterScale = Number(/scale\(([^)]+)\)/.exec(tighter.transform)?.[1]);
  const looserScale = Number(/scale\(([^)]+)\)/.exec(looser.transform)?.[1]);
  const cappedScale = Number(/scale\(([^)]+)\)/.exec(capped.transform)?.[1]);
  assert.ok(baseScale >= 1);
  assert.ok(tighterScale > baseScale);
  assert.ok(looserScale < baseScale);
  assert.ok(looserScale >= 1);
  assert.equal(cappedScale, 1.5);
  assert.equal(incidentObjectFocusStyle({ width: 200, height: 100 }, [], 1), null);
}
{
  // A subject near the top-right corner: the zoomed picture still covers the frame.
  const frame = { width: 300, height: 169 };
  const style = incidentObjectFocusStyle(frame, [{ left: 220, top: 41, width: 15, height: 9 }], 1.25, 1.44);
  const [, x, y, scale] = /translate3d\(([-\d.e]+)px, ([-\d.e]+)px, 0\) scale\(([\d.]+)\)/.exec(style.transform).map(Number);
  assert.ok(scale > 1);
  assert.ok(x <= 0 && x + frame.width * scale >= frame.width - 1e-9);
  assert.ok(y <= 0 && y + frame.height * scale >= frame.height - 1e-9);
}
assert.equal(incidentProgressiveImageWidth(0, 1), 1280);
assert.equal(incidentProgressiveImageWidth(390, 3), 1280);
assert.equal(incidentProgressiveImageWidth(1440, 1), 1920);
assert.equal(incidentProgressiveImageWidth(1600, 1.5), 2560);
assert.equal(incidentProgressiveImageWidth(1920, 2), 2560);
assert.equal(incidentZoomLayout({ width: 1000, height: 600 }, { scale: 1, x: 0, y: 0 }), null);
assert.deepEqual(
  incidentZoomLayout({ width: 1000, height: 600 }, { scale: 2, x: 40, y: -20 }),
  { left: -460, top: -320, width: 2000, height: 1200 },
);
assert.equal(incidentTriggerLabel({ trigger_source: "camera" }), "Camera");
assert.equal(incidentTriggerLabel({ trigger_source: "ema" }), "EMA");
assert.equal(incidentTriggerLabel({ trigger_source: "visual_backup" }), "EMA");
assert.equal(incidentTriggerLabel({ trigger_source: "speech" }), "Speech");
assert.equal(incidentTriggerLabel({ trigger_source: "doorbell" }), "Doorbell");
assert.equal(incidentTriggerLabel({ trigger_source: "survng/doorbell" }), "Doorbell");
assert.equal(incidentTriggerLabel({}), "Camera");
assert.equal(incidentObjectIconName("person"), "person");
assert.equal(incidentObjectIconName("robot lawnmower"), "mower");
assert.equal(incidentObjectIconName("motorcycle"), "bike");
assert.equal(incidentObjectIconName("custom_class"), "object");
assert.deepEqual(incidentDetectionFrameSize({
  objects: [{ detection_frame_width: 2560, detection_frame_height: 1920 }],
}), { width: 2560, height: 1920 });
assert.deepEqual(incidentDetectionFrameSize({
  object_tracking: { frame_width: 1280, frame_height: 720 },
  objects: [{ detection_frame_width: 2560, detection_frame_height: 1920 }],
}), { width: 2560, height: 1920 });
assert.deepEqual(incidentTrackingFrameSize({
  object_tracking: { frame_width: 1280, frame_height: 720 },
  objects: [{ detection_frame_width: 2560, detection_frame_height: 1920 }],
}), { width: 1280, height: 720 });
assert.equal(incidentDetectionFrameSize({ objects: [{}] }), null);
assert.equal(incidentThumbnailPageSize({ width: 334, height: 500, density: "compact" }), 6);
assert.equal(incidentThumbnailPageSize({ width: 334, height: 720, density: "compact" }), 8);
assert.equal(incidentThumbnailPageSize({ width: 334, height: 500, density: "comfortable" }), 4);
assert.equal(incidentThumbnailPageSize({ width: 400, height: 500, density: "compact", gap: 10, rowHeight: 90 }), 5);
assert.equal(incidentThumbnailPageSize({ width: 334, height: 500, density: "compact", columns: 2, gap: 10, horizontalPadding: 24 }), 8);
assert.equal(incidentThumbnailPageSize({ width: 0, height: 0, density: "compact" }), 12);

const unorderedIncidents = [
  { id: "old-active", start_epoch: 100, last_epoch: 1_000 },
  { id: "new", start_epoch: 200, last_epoch: 250 },
  { id: "created-fallback", created_epoch: 175, last_epoch: 900 },
  { id: "same-a", start_epoch: 150, last_epoch: 999 },
  { id: "same-b", start_epoch: 150, last_epoch: 998 },
  { id: "start-at", start_at: "2026-07-30T18:00:00Z", last_epoch: 1 },
  { id: "invalid", last_epoch: 9_999 },
];
const orderedIncidents = incidentsNewestFirst(unorderedIncidents);
assert.deepEqual(orderedIncidents.map((incident) => incident.id), ["start-at", "new", "created-fallback", "same-a", "same-b", "old-active", "invalid"]);
assert.notEqual(orderedIncidents, unorderedIncidents);
assert.deepEqual(incidentsNewestFirst(null), []);
const retainedIncident = { id: 42, camera_id: "gate", detail: true };
assert.equal(retainFocusedIncident([{ id: "42", detail: false }], 42, retainedIncident)?.detail, false);
assert.equal(retainFocusedIncident([], "42", retainedIncident), retainedIncident);
assert.equal(retainFocusedIncident([], "99", retainedIncident), null);
assert.equal(retainFocusedIncident([], null, retainedIncident), null);

const loadedPages = [];
const pageCache = createIncidentPageCache(async (key) => {
  loadedPages.push(key);
  return { key };
});
const firstPending = pageCache.load("page-1");
assert.equal(pageCache.load("page-1"), firstPending);
assert.deepEqual(await firstPending, { key: "page-1" });
assert.deepEqual(pageCache.peek("page-1"), { key: "page-1" });
assert.deepEqual(loadedPages, ["page-1"]);
await pageCache.load("page-2");
await pageCache.load("page-3");
pageCache.retain(["page-2", "page-3"]);
assert.equal(pageCache.size(), 2);
await pageCache.load("page-1");
assert.deepEqual(loadedPages, ["page-1", "page-2", "page-3", "page-1"]);
pageCache.invalidate("page-1");
assert.equal(pageCache.peek("page-1"), undefined);
await pageCache.load("page-1");
assert.deepEqual(loadedPages, ["page-1", "page-2", "page-3", "page-1", "page-1"]);
pageCache.clear();
assert.equal(pageCache.size(), 0);
assert.equal(pageCache.peek("page-1"), undefined);

let retryAttempts = 0;
const retryingCache = createIncidentPageCache(async () => {
  retryAttempts += 1;
  if (retryAttempts === 1) throw new Error("temporary failure");
  return "recovered";
});
await assert.rejects(retryingCache.load("page"), /temporary failure/);
assert.equal(await retryingCache.load("page"), "recovered");
assert.equal(retryAttempts, 2);

// Each deferred request represents the complete live feed, including facets.
// Loading a page, selecting a new filter and invalidating a page can overlap.
const tick = () => new Promise((resolve) => setImmediate(resolve));
function delayedFeed() {
  const requests = [], pages = [], errors = [];
  const feed = createLiveIncidentFeed((key) => new Promise((resolve, reject) => {
    requests.push({ key, resolve, reject });
  }));
  function watch(key, next = "") {
    return feed.watch(key, {
      next,
      onPage: (page) => pages.push(page.version),
      onError: (error) => errors.push(error.message),
    });
  }
  return { feed, watch, requests, pages, errors };
}

{
  const { feed, watch, requests, pages, errors } = delayedFeed();
  const cancel = watch("gate", "gate-next");
  await tick();
  for (let i = 0; i < 20; i++) feed.refresh();
  await tick();
  assert.equal(requests.length, 1);
  requests[0].resolve({ version: 1, has_more: true });
  await tick();
  assert.deepEqual(pages, [1], "ordinary refreshes must not starve the visible page");
  assert.deepEqual(requests.map((r) => r.key), ["gate", "gate"]);
  feed.refresh({ force: true });
  feed.refresh({ force: true });
  feed.refresh();
  requests[1].resolve({ version: 2 });
  await tick();
  assert.deepEqual(pages, [1], "operator corrections invalidate the active response");
  assert.equal(requests.length, 3);
  feed.refresh();
  requests[2].reject(new Error("offline"));
  await tick();
  assert.equal(requests.length, 4, "a failed request must release the pending refresh");
  assert.deepEqual(errors, ["offline"]);
  requests[3].resolve({ version: 4, has_more: true });
  await tick();
  assert.deepEqual(pages, [1, 4]);
  assert.equal(requests.length, 4, "background refreshes skip speculative adjacent fetches");
  cancel();
}

{
  const { feed, watch, requests, pages, errors } = delayedFeed();
  const leave = watch("gate", "next");
  await tick();
  requests[0].resolve({ version: 1, has_more: true });
  await tick();
  assert.equal(requests[1].key, "next");
  feed.refresh();
  await tick();
  leave();
  const back = watch("next");
  await tick();
  assert.deepEqual(requests.map((r) => r.key), ["gate", "next", "gate"]);
  requests[1].resolve({ version: "stale" });
  requests[2].reject(new Error("old filter"));
  await tick();
  assert.equal(requests[3].key, "next");
  assert.deepEqual(pages, [1]);
  assert.deepEqual(errors, []);
  requests[3].resolve({ version: 3 });
  await tick();
  assert.deepEqual(pages, [1, 3]);
  back();
  feed.clear();
  const unmount = watch("gate");
  await tick();
  feed.refresh();
  unmount();
  requests[4].resolve({ version: "unmounted" });
  await tick();
  assert.deepEqual(pages, [1, 3]);
  assert.equal(requests.length, 5);
}

{
  const { feed, watch, requests, pages, errors } = delayedFeed();
  const leave = watch("gate");
  await tick();
  leave();
  feed.clear();
  const away = watch("driveway");
  await tick();
  away();
  feed.clear();
  const back = watch("gate");
  feed.refresh({ force: true });
  await tick();
  assert.deepEqual(requests.map((r) => r.key), ["gate", "driveway"]);
  requests[0].reject(new Error("superseded"));
  requests[1].resolve({ version: "away" });
  await tick();
  assert.deepEqual(errors, []);
  assert.deepEqual(pages, []);
  assert.equal(requests[2].key, "gate");
  requests[2].resolve({ version: "current" });
  await tick();
  assert.deepEqual(pages, ["current"]);
  assert.equal(requests.length, 3);
  back();
}

console.log("incident navigation tests passed");

const galleryIncident = { id: "incident-gallery", events: [{ id: 10, created_epoch: 1000, camera_id: "gate", objects: [] }],
  evidence_images: [1, 2].map((i) => ({ id: `gallery-${i}`, event_id: 10, camera_id: "gate", captured_epoch: 1000 + i,
    captured_at: new Date((1000 + i) * 1000).toISOString(), snapshot_url: `/api/incidents/evidence/gallery-${i}/snapshot`,
    objects: [{ label: "cat", confidence: .52, confidence_eligible: false }] })) };
const galleryFrames = incidentGalleryFrames(galleryIncident);
assert.equal(galleryFrames.length, 2);
assert.equal(incidentEvidenceTimeline(galleryIncident).frames.length, 3);
assert.equal(galleryFrames[0].event.id, 10, "media keeps its real event identity");
assert.notEqual(galleryFrames[0].event.evidence_image_id, galleryFrames[1].event.evidence_image_id);
assert.equal(galleryFrames[0].event.objects[0].confidence, .52);
assert.deepEqual(incidentGalleryFrames({}), []);
assert.equal(incidentGalleryFrames({ ...galleryIncident, evidence_images: [...galleryIncident.evidence_images, galleryIncident.evidence_images[0]] }).length, 2);

// A cover frame is captured seconds away from the trigger. The strip must
// order and label it by its capture time, not by created_at.
import { eventCoverEpoch, eventCoverTime } from "../src/incidentNavigation.mjs";
const lateCover = { id: 20, created_at: "2026-11-11T01:21:50Z", snapshot_captured_at: "2026-11-11T01:21:58.380Z" };
assert.equal(eventCoverEpoch(lateCover), Date.parse("2026-11-11T01:21:58.380Z") / 1000);
assert.equal(eventCoverTime(lateCover), "2026-11-11T01:21:58.380Z");
assert.equal(eventCoverEpoch({ created_epoch: 77 }), 77, "trigger time remains the fallback");
assert.equal(eventCoverEpoch({ created_epoch: 77, snapshot_captured_at: "bad" }), 77);
assert.equal(eventCoverTime({ created_at: "2026-11-11T01:21:50Z" }), "2026-11-11T01:21:50Z");
assert.equal(eventCoverTime({}, "fallback"), "fallback");
const coverTimeline = incidentEvidenceTimeline({ id: "incident-cover", events: [
  lateCover,
  // Triggered later, but its cover was captured before the first event's.
  { id: 21, created_at: "2026-11-11T01:21:57Z", snapshot_captured_at: "2026-11-11T01:21:56.500Z" },
  { id: 22, created_at: "2026-11-11T01:21:59Z" },
] });
assert.deepEqual(coverTimeline.frames.map((frame) => frame.event.id), [21, 20, 22]);
assert.equal(coverTimeline.frames[1].epoch, Date.parse("2026-11-11T01:21:58.380Z") / 1000);
assert.equal(coverTimeline.frames[2].epoch, Date.parse("2026-11-11T01:21:59Z") / 1000);
const coverFrames = incidentEvidenceFrames({
  ...lateCover,
  objects: [{ label: "car", confidence: 0.9, temporal_sample_offset_seconds: 4 }],
});
assert.equal(coverFrames.find((frame) => frame.key === "selected").epoch, Date.parse("2026-11-11T01:21:58.380Z") / 1000);
assert.equal(coverFrames.find((frame) => frame.key === "trigger").epoch, Date.parse("2026-11-11T01:21:50Z") / 1000);
const gallery = incidentGalleryFrames({
  events: [{ id: 20, snapshot_captured_at: "2026-11-11T01:21:50Z", created_at: "2026-11-11T01:21:50Z" }],
  evidence_images: [{
    id: "image-1", event_id: 20, camera_id: "gate", snapshot_url: "/evidence/1.jpg",
    captured_at: "2026-11-11T01:22:10Z", captured_epoch: Date.parse("2026-11-11T01:22:10Z") / 1000,
    objects: [],
  }],
});
assert.equal(eventCoverTime(gallery[0].event), "2026-11-11T01:22:10Z");
console.log("incident cover time tests passed");

// Picture zoom on the incident page: bounded scale, anchored at the pointer, never panned off the picture.
assert.deepEqual(clampPictureZoom({ scale: 0.5, x: 30, y: 30 }, 400, 200), PICTURE_ZOOM_RESET);
assert.deepEqual(clampPictureZoom({ scale: 9, x: 0, y: 0 }, 400, 200).scale, 6);
assert.deepEqual(clampPictureZoom({ scale: 2, x: 500, y: -500 }, 400, 200), { scale: 2, x: 200, y: -100 });
// A wide picture letterboxed in a tall view: no pan into the black bands.
assert.deepEqual(clampPictureZoom({ scale: 2, x: 500, y: 500 }, 400, 600, 400, 225), { scale: 2, x: 200, y: 0 }, "a side the picture does not fill stays centred");
assert.deepEqual(clampPictureZoom({ scale: 4, x: 0, y: -900 }, 400, 600, 400, 225), { scale: 4, x: 0, y: -150 }, "the picture edge stops at the view edge");
const zoomedIn = zoomPictureAt(PICTURE_ZOOM_RESET, -120, 100, 0);
assert.ok(zoomedIn.scale > 1 && zoomedIn.scale < 1.3, "one wheel step zooms in a little");
assert.ok(Math.abs(zoomedIn.x - (100 - 100 * zoomedIn.scale)) < 1e-9, "the point under the pointer stays put");
assert.deepEqual(zoomPictureAt(zoomedIn, 10000, 0, 0), PICTURE_ZOOM_RESET, "zooming out past 1x resets");
assert.equal(zoomPictureAt({ scale: 6, x: 0, y: 0 }, -120, 0, 0).scale, 6, "6x is the limit");
const pinched = zoomPictureBy({ scale: 2, x: 40, y: -20 }, 1.5, 100, 50);
assert.equal(pinched.scale, 3, "a pinch scales by its factor");
// The picture point under the anchor, (anchor - pan) / scale, stays under it.
assert.ok(Math.abs((100 - pinched.x) / 3 - (100 - 40) / 2) < 1e-9 && Math.abs((50 - pinched.y) / 3 - (50 + 20) / 2) < 1e-9, "a pinch keeps the anchor in place");
assert.deepEqual(zoomPictureBy({ scale: 2, x: 40, y: 0 }, 0.25, 0, 0), PICTURE_ZOOM_RESET, "pinching out past 1x resets");
const spread = pinchPictureZoom(PICTURE_ZOOM_RESET, 100, 200, { x: 50, y: -20 }, { x: 50, y: -20 });
assert.deepEqual(spread, { scale: 2, x: -50, y: 20 }, "a pinch keeps the point between the fingers in place");
assert.deepEqual(pinchPictureZoom(spread, 100, 100, { x: 0, y: 0 }, { x: 30, y: 10 }), { scale: 2, x: -20, y: 30 }, "moving both fingers pans");
assert.deepEqual(pinchPictureZoom(spread, 200, 50, { x: 0, y: 0 }, { x: 0, y: 0 }), PICTURE_ZOOM_RESET, "pinching in past 1x resets");
assert.equal(pinchPictureZoom(spread, 10, 1000, { x: 0, y: 0 }, { x: 0, y: 0 }).scale, 6, "pinch stops at 6x");

// Class filter: the day's classes, narrowed to the chosen objects' classifiers.
const CLASSIFIERS = [
  { key: "delivery_vehicle", name: "Delivery vehicle", labels: ["car"], classes: [{ key: "ups", label: "UPS" }, { key: "fedex", label: "FedEx" }] },
  { key: "pets", name: "Pet", labels: ["cat", "dog"], classes: [{ key: "tom", label: "Tom" }] },
];
const DAY_CLASSES = ["delivery_vehicle:fedex", "delivery_vehicle:ups", "pets:tom"];
assert.deepEqual(incidentClassOptions(DAY_CLASSES, CLASSIFIERS, "all").map((item) => item.label),
  ["FedEx · Delivery vehicle", "UPS · Delivery vehicle", "Tom · Pet"], "no object chosen: every class, with its classifier when several");
assert.deepEqual(incidentClassOptions(DAY_CLASSES, CLASSIFIERS, "Car").map((item) => item.value), ["delivery_vehicle:fedex", "delivery_vehicle:ups"]);
assert.deepEqual(incidentClassOptions(DAY_CLASSES, CLASSIFIERS, "cat,person").map((item) => item.value), ["pets:tom"]);
assert.deepEqual(incidentClassOptions(DAY_CLASSES, CLASSIFIERS, "person"), []);
assert.deepEqual(incidentClassOptions(["delivery_vehicle:ups"], CLASSIFIERS, "car"), [{ value: "delivery_vehicle:ups", label: "UPS" }], "one classifier: the class name alone");
assert.deepEqual(incidentClassOptions(["delivery_vehicle:dhl_express"], [], "person"), [{ value: "delivery_vehicle:dhl_express", label: "dhl express" }], "unknown classifiers always apply");
assert.equal(pruneIncidentClassFilter("delivery_vehicle:ups,pets:tom", CLASSIFIERS, "dog"), "pets:tom");
assert.equal(pruneIncidentClassFilter("delivery_vehicle:ups", CLASSIFIERS, "person"), "all");
assert.equal(pruneIncidentClassFilter("delivery_vehicle:ups", CLASSIFIERS, "all"), "delivery_vehicle:ups");
