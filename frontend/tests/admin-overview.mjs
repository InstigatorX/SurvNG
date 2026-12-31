import assert from "node:assert/strict";
import {
  formatAgeShort,
  formatOverviewBytes,
  overviewAttention,
  overviewCameraRows,
  pendingReviewSuggestions,
  uptimePercent,
  uptimeSlots,
} from "../src/adminOverview.mjs";
import { recordingHealth } from "../src/recordingHealth.mjs";

const now = Date.now();
const appConfig = {
  retention: { minimum_free_percent: 15, emergency_free_percent: 5 },
  cameras: [
    { id: "front", name: "Front Door", record: true, homekit: { enabled: true } },
    { id: "garage", name: "Garage", record: true },
    { id: "shed", name: "Shed", record: false },
  ],
};
const runtime = [
  {
    id: "front", running: true, connected: true, capture_connectivity: "healthy", recording: true,
    stream_dimensions: { main: { width: 2560, height: 1440 } }, capture_stats: { main: { fps: 15.02 } },
  },
  {
    id: "garage", running: true, connected: false, capture_connectivity: "offline", recording: false,
    last_frame_age_seconds: 840, capture_reconnects: 6,
  },
  { id: "shed", running: true, connected: true, recording: false, detection_enabled: false },
];
const lowStorage = { available: true, free_bytes: 61 * 1024 ** 3, total_bytes: 2 * 1024 ** 4 };
const health = recordingHealth({
  cameras: runtime, appConfig, system: { storage: lowStorage }, camerasUpdatedAt: now, systemUpdatedAt: now, now,
});

// Attention queue: critical items first, then warnings, then information.
const attention = overviewAttention({
  health,
  detector: { enabled: true, loaded_backend: "" },
  retention: { state: "error", error: "Disk is read-only" },
  reviewSuggestions: 4,
  interruptions: { unexpected: 2 },
});
assert.deepEqual(attention.map((item) => item.id), ["camera-garage", "storage", "detector", "retention", "restarts", "review"]);
assert.equal(attention[0].title, "Garage is not recording");
assert.equal(attention[0].detail, "Missing main stream and capture. Last frame 14 min ago. 6 reconnects since restart.");
assert.deepEqual(attention[0].actions.map((action) => [action.id, action.cameraId, Boolean(action.primary)]), [
  ["diagnostics", "garage", false],
  ["open-camera", "garage", true],
]);
assert.equal(attention[1].severity, "critical");
assert.match(attention[1].detail, /^61\.0 GB free \(3\.0%\)\. Retention removes the oldest recordings below 5% free\.$/);
assert.equal(attention[4].title, "SurvNG restarted unexpectedly 2 times in the last 24 h");
assert.equal(attention[5].title, "System review has 4 suggestions");

// Healthy system: nothing to show, and a stopped-on-purpose camera is not an issue.
const healthy = recordingHealth({
  cameras: runtime.map((camera) => ({ ...camera, connected: true, capture_connectivity: "healthy", recording: true })),
  appConfig,
  system: { storage: { available: true, free_bytes: 1024 ** 4, total_bytes: 2 * 1024 ** 4 } },
  camerasUpdatedAt: now,
  systemUpdatedAt: now,
  now,
});
assert.deepEqual(overviewAttention({ health: healthy, detector: { enabled: true, loaded_backend: "openvino" } }), []);
assert.deepEqual(overviewAttention({ health: healthy, detector: { enabled: false } }), []);

const timingHealth = recordingHealth({
  appConfig: { cameras: [{ id: "gate", name: "Gate", record: true }] },
  cameras: [{ id: "gate", recording: true, recording_timestamp_health: { main: { upstream_alert: true } } }],
  camerasUpdatedAt: now, system: healthy, systemUpdatedAt: now, now,
});
const timingItem = overviewAttention({ health: timingHealth })[0];
assert.equal(timingItem.title, "Gate has recording timestamp errors");
assert.match(timingItem.detail, /main stream.*upstream relay/);
assert.equal(overviewCameraRows({ health: timingHealth })[0].status.label, "Timestamp errors");

// Stale camera data is reported once instead of blaming every camera.
const stale = recordingHealth({ cameras: runtime, appConfig, system: {}, camerasUpdatedAt: now - 600_000, now });
assert.deepEqual(overviewAttention({ health: stale }).map((item) => item.id), ["camera-status"]);

// Camera table.
const availability = {
  front: [{ started_at: "a", availability_percent: 100 }, { started_at: "b", availability_percent: 100 }],
  garage: [{ started_at: "a", availability_percent: 100 }, { started_at: "b", availability_percent: 20 }],
};
const rows = overviewCameraRows({ health, cameras: appConfig.cameras, availability });
assert.deepEqual(rows.map((row) => [row.name, row.status.label, row.status.tone]), [
  ["Front Door", "Recording", "good"],
  ["Garage", "Offline 14 min", "bad"],
  ["Shed", "Not recording by choice", "muted"],
]);
assert.equal(rows[0].stream, "2560×1440 · 15 fps");
assert.equal(rows[1].stream, "—");
assert.deepEqual(rows.map((row) => [row.detection, row.homekit]), [["On", "On"], ["On", "Off"], ["Off", "Off"]]);
assert.deepEqual(rows[1].uptime.map((slot) => slot.tone), ["good", "offline"]);
assert.equal(rows[1].uptimePercent, 60);
assert.deepEqual(rows[2].uptime, []);

// Helpers.
assert.deepEqual(uptimeSlots([{ availability_percent: null }, { availability_percent: 99.5 }, { availability_percent: 75 }]).map((slot) => [slot.tone, slot.label]), [
  ["none", "No data"],
  ["good", "99.5% available"],
  ["degraded", "75.0% available"],
]);
assert.equal(uptimePercent([{ availability_percent: null }]), null);
assert.equal(pendingReviewSuggestions({ briefing: { result: { recommendations: [{}, { dismissed: true }, { applied: true }, {}] } } }), 2);
assert.equal(pendingReviewSuggestions(null), 0);
assert.equal(formatOverviewBytes(1.42 * 1024 ** 4), "1.42 TB");
assert.equal(formatOverviewBytes(undefined), "—");
assert.equal(formatAgeShort(30), "30 s");
assert.equal(formatAgeShort(7200), "2 h");

console.log("admin overview tests passed");

// Recently changed.
import("../src/adminOverview.mjs").then(({ formatRelativeTime, recentChangeRows }) => {
  const NOW = new Date("2026-11-21T12:00:00Z").getTime();
  assert.equal(formatRelativeTime("2026-11-21T11:59:30Z", NOW), "just now");
  assert.equal(formatRelativeTime("2026-11-21T11:55:00Z", NOW), "5 min ago");
  assert.equal(formatRelativeTime("2026-11-21T10:00:00Z", NOW), "2 h ago");
  assert.equal(formatRelativeTime("2026-11-20T09:00:00Z", NOW), "yesterday");
  assert.equal(formatRelativeTime("2026-11-17T09:00:00Z", NOW), "4 days ago");
  assert.equal(formatRelativeTime("nonsense", NOW), "");
  const rows = recentChangeRows([
    { id: "a", at: "2026-11-21T10:00:00Z", actor: "alex", changes: [{ label: "Retention › Minimum free percent", kind: "value", before: "90", after: "92" }] },
    { id: "b", at: "2026-11-20T09:00:00Z", actor: "", changes: [
      { label: "Driveway › Zones › Street", kind: "added", before: "not set", after: "added" },
      { label: "Driveway › Record sub", kind: "value", before: "Off", after: "On" },
    ], more: 2 },
    { id: "c", at: "2026-11-20T09:00:00Z", changes: [] },
    { id: "d", at: "2026-11-19T09:00:00Z", actor: "API token HA", changes: [{ label: "Porch › Camera", kind: "removed", before: "present", after: "removed" }] },
  ], NOW);
  assert.deepEqual(rows.map((row) => [row.label, row.values, row.more, row.meta]), [
    ["Retention › Minimum free percent", "90 → 92", "", "alex · 2 h ago"],
    ["Driveway › Zones › Street", "added", "+3 more", "yesterday"],
    ["Porch › Camera", "removed", "", "API token HA · 2 days ago"],
  ]);
  assert.equal(recentChangeRows(new Array(9).fill({ id: "x", at: "2026-11-21T10:00:00Z", changes: [{ label: "A", kind: "value", before: "1", after: "2" }] }), NOW).length, 5);
  // Older log entries carry the editor's secret placeholder, sometimes cut at 120 characters.
  const secretRows = recentChangeRows([
    { id: "s", at: "2026-11-21T10:00:00Z", changes: [{
      label: "Driveway › Stream URL", kind: "value",
      before: "rtsp://admin:__SURVNG_SECRET_SET__@cam/main?token=__SURVNG_SECRET_SET__",
      after: "rtsp://admin:__SURVNG_SECRET_SET__@cam/main2?password=__SURVNG_SECRET_S…",
    }] },
  ], NOW);
  assert.equal(secretRows[0].values, "rtsp://admin:***@cam/main?token=*** → rtsp://admin:***@cam/main2?password=***…");
  assert.ok(!secretRows[0].values.includes("SURVNG"));
  assert.equal(recentChangeRows([{ id: "t", at: "2026-11-21T10:00:00Z", changes: [{ label: "Name", kind: "value", before: "my__…", after: "a_" }] }], NOW)[0].values, "my__… → a_");
  console.log("recently changed tests passed");
});

import("../src/adminOverview.mjs").then(({ formatStreamInfo }) => {
  assert.equal(formatStreamInfo({ width: 3840, height: 2160, fps: 19.97 }), "3840×2160 · 20 fps");
  assert.equal(formatStreamInfo({ width: 640, height: 360, fps: 7.5 }), "640×360 · 7.5 fps");
  assert.equal(formatStreamInfo({ width: 1280, height: 720, fps: null }), "1280×720");
  assert.equal(formatStreamInfo(null), "");
  assert.equal(formatStreamInfo({ width: 0, height: 0 }), "");
  console.log("stream info format tests passed");
});
