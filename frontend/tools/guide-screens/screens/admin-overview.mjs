// Admin → Overview (/admin) on a desktop: all six cameras recording, nothing
// needs attention, a day of incidents in the sparkline, a full 24-hour uptime
// strip per camera (one short Street blip overnight), and the last settings
// change. Shell-wide status, configuration and cameras come from
// shell.mjs; this module answers the Overview's own requests.
import { CONFIG, statusFor } from "../shell.mjs";

const HOUR = 3600;

// The current hour starts at 10:00 AM New York (15:00 UTC).
const hourStart = (hoursBack) => new Date(Date.parse("2026-11-25T15:00:00Z") - hoursBack * HOUR * 1000).toISOString().replace(".000Z", "+00:00");

// Object incidents per hour, oldest first (11:00 AM yesterday … 10:00 AM now,
// New York). This morning matches the incidents in shell.mjs: 2 at 7, 2 at 8,
// 3 at 9 and 4 so far at 10.
const INCIDENTS_PER_HOUR = [1, 2, 1, 3, 2, 1, 2, 3, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 3, 4];
const LABEL_SPLIT = [["person", 0.55], ["car", 0.3], ["dog", 0.1], ["truck", 0.05]];

function counts(incidents, motionOnly = 0) {
  const objects = incidents ? incidents + Math.round(incidents * 0.4) : 0;
  const labels = {};
  let left = objects;
  for (const [label, share] of LABEL_SPLIT) {
    const value = Math.min(left, Math.round(objects * share));
    if (value > 0) labels[label] = value;
    left -= value;
  }
  if (left > 0) labels.person = (labels.person || 0) + left;
  return { events: incidents + motionOnly, object_events: incidents, object_incidents: incidents, objects, labels };
}

function sumCounts(items) {
  const total = { events: 0, object_events: 0, object_incidents: 0, objects: 0, labels: {} };
  for (const item of items) {
    total.events += item.events;
    total.object_events += item.object_events;
    total.object_incidents += item.object_incidents;
    total.objects += item.objects;
    for (const [label, value] of Object.entries(item.labels)) total.labels[label] = (total.labels[label] || 0) + value;
  }
  return total;
}

// GET /api/telemetry?hours=24 (SystemTelemetryService.telemetry): the Overview
// reads system.storage, activity (event_store.telemetry_activity) and
// interruption_summary.
function telemetry() {
  const status = statusFor();
  const hourly = INCIDENTS_PER_HOUR.map((incidents, index) => ({
    started_at: hourStart(INCIDENTS_PER_HOUR.length - 1 - index),
    // Two motion-only incidents this morning (06:52 and 08:40).
    ...counts(incidents, index === 19 || index === 21 ? 1 : 0),
  }));
  return {
    generated_at: new Date(Date.parse("2026-11-25T15:30:00Z") - 2000).toISOString().replace(".000Z", "+00:00"),
    system: {
      uptime_seconds: status.uptime_seconds,
      cpu_count: 8,
      load_average: { one: 1.87, five: 1.92, fifteen: 1.78 },
      storage: {
        path: "/srv/survng/storage",
        total_bytes: status.storage.total_bytes,
        used_bytes: status.storage.used_bytes,
        free_bytes: status.storage.free_bytes,
        used_percent: status.storage.used_percent,
      },
      database: { path: "/srv/survng/storage/database", bytes: 1_284_000_000 },
    },
    detector: status.detector,
    interruptions: [],
    interruption_summary: { hours: 24, controlled: 0, unexpected: 0, unknown: 0, total: 0, duration_seconds: 0 },
    activity: {
      hours: 24,
      started_at: hourly[0].started_at,
      last_hour: hourly.at(-1),
      last_24h: sumCounts(hourly),
      hourly,
      by_camera: {},
    },
    cameras: [],
  };
}

// GET /api/telemetry/availability?hours=24 (TelemetryStore.camera_availability):
// 24 hourly slots per camera, oldest first. Street dropped its stream for about
// a minute at 3 AM (a router reboot), the rest were up the whole day.
function availability() {
  const cameras = {};
  for (const camera of CONFIG.cameras) {
    cameras[camera.id] = Array.from({ length: 24 }, (_, index) => {
      const blip = camera.id === "street" && index === 16;
      return {
        started_at: hourStart(23 - index),
        availability_percent: blip ? 97.5 : 100.0,
        capture_interruptions: blip ? 1 : 0,
      };
    });
  }
  return { hours: 24, cameras };
}

// GET /api/config/changes?limit=5 (ConfigChangeLog.recent): newest first; one
// save so far (the retention days, 3 days ago), so the camera table fits on
// screen. Labels as config_changes.describe_changes writes them; each "after"
// value matches what CONFIG holds now.
const changeAt = (secondsAgo) => new Date(Date.parse("2026-11-25T15:30:00Z") - secondsAgo * 1000).toISOString().replace(".000Z", "+00:00");
const CHANGES = [
  { id: "9b2f7c3e18d24a6f9e05c7a1d4b8f230", at: changeAt(3 * 86400 + 2 * HOUR), actor: "alex", more: 0, changes: [
    { path: ["retention", "main_days"], label: "Retention › Main days", kind: "value", before: "5", after: "7" },
    { path: ["retention", "live_days"], label: "Retention › Live days", kind: "value", before: "14", after: "21" },
  ] },
];

// GET /api/system-review: reviews are off in CONFIG (cadence "off"), so there
// is no briefing and nothing to suggest.
const SYSTEM_REVIEW = {
  cadence: "off", automatic_classes: [], automatic_level: "off", automatic_class_catalog: [], setting_guide: [],
  apply_enabled: false, next_daily_at: null, next_weekly_at: null, briefing: null, changes: [], history: [],
};

// GET /api/retention/status (RecordingRetention.status): idle after this
// morning's pass; nothing was over its limit.
const RETENTION = {
  state: "idle", enabled: true, automatic_cleanup: true,
  last_plan_at: changeAt(14 * 60), last_run_at: changeAt(14 * 60),
  plan_interval_seconds: 900, cleanup_interval_seconds: 900, cleanup_retry_seconds: 60,
  error: "", plan: null, last_run: null, progress: null,
};

// Requests the Admin page makes for its other sections (not visible here).
const ACCELERATOR = {
  system: "Linux", machine: "x86_64", is_macos: false, is_apple_silicon: false, has_nvidia: false,
  ffmpeg_path: "ffmpeg", ffprobe_path: "ffprobe", ffplay_path: "ffplay",
  openvino_devices: ["CPU", "GPU"], openvino_error: "", coreml_available: false, coreml_error: "",
  recommended_openvino_device: "GPU", recommended_detector_backend: "openvino",
  ffmpeg_hardware_acceleration: { configured: "auto", ffmpeg_path: "ffmpeg", ffprobe_path: "ffprobe", ffplay_path: "ffplay", vaapi: { available: true }, qsv: { available: true } },
};
const DETECTOR_MODELS = {
  active_path: "/srv/survng/models/yolo11s/yolo11s.xml",
  models: [{
    path: "/srv/survng/models/yolo11s/yolo11s.xml", name: "yolo11s",
    bin_path: "/srv/survng/models/yolo11s/yolo11s.bin", bin_present: true,
    metadata_path: "/srv/survng/models/yolo11s/metadata.yaml", task: "detect", classes: [],
    input_shape: [1, 3, 640, 640], output_shapes: [[1, 84, 8400]], valid: true, error: "",
  }],
};
const RECORDING_CACHE = {
  entries: 38, bytes: 912_000_000, max_bytes: 5 * 1024 ** 3, max_days: 7, prewarm: true,
  metrics: {}, media_sessions: {},
};
const MOTION_CATALOG = { schema_version: 1, stages: [], presets: [] };

export default async function ({ browser, origin, outdir, h }) {
  const handler = (ctx) => {
    const { path } = ctx;
    if (path === "/api/telemetry") return ctx.json(telemetry()), true;
    if (path === "/api/telemetry/availability") return ctx.json(availability()), true;
    if (path === "/api/config/changes") {
      const limit = Math.max(1, Math.min(100, Number(ctx.url.searchParams.get("limit")) || 20));
      return ctx.json({ changes: structuredClone(CHANGES.slice(0, limit)) }), true;
    }
    if (path === "/api/system-review") return ctx.json(structuredClone(SYSTEM_REVIEW)), true;
    if (path === "/api/retention/status") return ctx.json(structuredClone(RETENTION)), true;
    if (path === "/api/accelerator") return ctx.json(structuredClone(ACCELERATOR)), true;
    if (path === "/api/detector/models") return ctx.json(structuredClone(DETECTOR_MODELS)), true;
    if (path === "/api/recordings/cache/status") return ctx.json(structuredClone(RECORDING_CACHE)), true;
    if (path === "/api/motion/pipeline/catalog") return ctx.json(structuredClone(MOTION_CATALOG)), true;
    return false;
  };
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    viewport: { width: 1440, height: 900 },
    handler,
  });
  await page.goto(`${origin}/survng/admin`);
  await page.locator(".admin-overview").waitFor();
  await page.locator(".admin-overview-changes li").first().waitFor();
  await page.locator(".admin-overview-uptime").first().waitFor();
  // Dismiss the assistant's first-run tip the way a user would.
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  const file = `${outdir}/admin-overview.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
