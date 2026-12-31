import assert from "node:assert/strict";
import { safeMediaUrl } from "../src/mediaUrl.mjs";

assert.equal(safeMediaUrl("/api/events/1/image", "/survng", "https://nvr.test"), "/survng/api/events/1/image");
assert.equal(safeMediaUrl("/survng/api/events/1/image", "/survng", "https://nvr.test"), "/survng/api/events/1/image");
assert.equal(safeMediaUrl("blob:https://nvr.test/id", "/survng", "https://nvr.test"), "blob:https://nvr.test/id");
assert.equal(safeMediaUrl("data:image/webp;base64,AA", "/survng", "https://nvr.test"), "data:image/webp;base64,AA");
assert.equal(safeMediaUrl("https://nvr.test/api/image", "/survng", "https://nvr.test"), "https://nvr.test/api/image");
assert.equal(safeMediaUrl("https://other.test/image", "/survng", "https://nvr.test"), "");
assert.equal(safeMediaUrl("//other.test/image", "/survng", "https://nvr.test"), "");

globalThis.window = { __SURVNG_BASE_PATH__: "/survng" };
globalThis.document = { documentElement: { dataset: {} } };
const { eventSnapshotUrl, eventThumbnailUrl, recordingDayHlsUrl, recordingDayUrl, recordingGridDayUrl } = await import("../src/shared/mediaUrls.js");
for (const dayUrl of [recordingDayUrl.bind(null, "gate"), recordingGridDayUrl]) {
  const timeline = new URL(dayUrl(100, 200, "main", false), "https://nvr.test");
  assert.equal(timeline.searchParams.get("compact"), "true");
  assert.equal(timeline.searchParams.get("include_identities"), "false");
  assert.ok(!dayUrl(100, 200, "main").includes("compact"));
}
const oldCover = { id: 7, snapshot_path: "available", evidence_revision: 1 };
const newCover = { ...oldCover, evidence_revision: 2 };
assert.equal(eventSnapshotUrl(oldCover), "/survng/api/events/7/snapshot.jpg?v=1");
assert.equal(eventSnapshotUrl(newCover), "/survng/api/events/7/snapshot.jpg?v=2");
assert.notEqual(eventThumbnailUrl(oldCover), eventThumbnailUrl(newCover));
assert.equal(eventSnapshotUrl({ id: 7, snapshot_path: "available" }), "/survng/api/events/7/snapshot.jpg");
assert.equal(eventSnapshotUrl({ ...newCover, snapshot_url: "/api/recording/preview?epoch=1" }), "/survng/api/recording/preview?epoch=1");
assert.equal(
  recordingDayHlsUrl("gate", 100, 200, "main"),
  "/survng/api/cameras/gate/recordings/day.m3u8?start_epoch=100.000&end_epoch=200.000&source=main",
);
assert.equal(
  recordingDayHlsUrl("gate", 100, 200, "main", 42.5),
  "/survng/api/cameras/gate/recordings/day.m3u8?start_epoch=100.000&end_epoch=200.000&source=main&start=42.500",
);
assert.equal(
  recordingDayHlsUrl("gate", 100, 200, "main", 42.5, true),
  "/survng/api/cameras/gate/recordings/day.m3u8?start_epoch=100.000&end_epoch=200.000&source=main&start=42.500&growing=true",
);

const observedCover = { snapshot_url: "/api/incidents/observations/obs-1/snapshot", snapshot_observation_id: "obs-1" };
assert.equal(eventThumbnailUrl(observedCover, 720), "/survng/api/incidents/observations/obs-1/snapshot?width=720&quality=82");
assert.equal(eventSnapshotUrl(observedCover), "/survng/api/incidents/observations/obs-1/snapshot");
// A focused saved cover is cropped on the server from its original, around the boxes.
assert.equal(
  eventThumbnailUrl(observedCover, 640, 90, { objectFocus: true, zoom: 1.25, aspectWidth: 16, aspectHeight: 10, focusBox: { x1: 1881.3, y1: 352, x2: 2013.4, y2: 426.7 } }),
  "/survng/api/incidents/observations/obs-1/snapshot?width=640&quality=90&focus_bbox=1881%2C352%2C2013%2C427&zoom=1.25&aspect_w=16&aspect_h=10",
);
assert.equal(
  eventThumbnailUrl(observedCover, 640, 90, { objectFocus: true, zoom: 1.25, focusBox: null }),
  "/survng/api/incidents/observations/obs-1/snapshot?width=640&quality=90",
);

console.log("media URL tests passed");
