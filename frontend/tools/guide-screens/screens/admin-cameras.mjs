// Admin → Cameras (Camera Studio) on a desktop: the camera list with Front Door
// open on its Settings tab, showing the main and sub stream addresses (go2rtc
// relay addresses, so no password appears), both Record toggles, and ONVIF with the doorbell
// option. Configuration and runtime status come from shell.mjs; this module
// answers the Admin page's own requests.
// The viewport is 1560 CSS px wide (not the usual 1440): at 1440 both stream
// addresses and the ONVIF Password hint "Saved — type to replace" are cut off.
// The guide's .help-figure img is width: 100%, so it displays at the same width
// as the other shots. The height (760) ends the shot just below the Streams and
// ONVIF panels, above the Live view framing / HomeKit row (which would otherwise
// be cut through its preview and checkbox), and keeps the icon rail free of a
// half-clipped icon.
// The fixtures (shell.mjs) use local go2rtc relay addresses, a common setup with
// no credentials in the URL. A direct camera URL with a saved password would
// show the API's literal __SURVNG_SECRET_SET__ token instead (mask_url_password,
// config_secrets.py), which would distract in a guide screenshot.
import { CONFIG, cameraStatus } from "../shell.mjs";

const changeAt = (secondsAgo) => new Date(Date.parse("2026-11-25T15:30:00Z") - secondsAgo * 1000).toISOString().replace(".000Z", "+00:00");

// GET /api/cameras/{id}/stream-info (camera_api_routes.stream_info): both
// streams decoded, sizes and rates from the camera's runtime status.
function streamInfo(cameraId) {
  const status = cameraStatus(cameraId);
  const stream = (source) => ({
    ...status.stream_dimensions[source], fps: status.capture_stats[source].fps, measured: "decoder",
  });
  return { main: stream("main"), live: stream("live") };
}

// GET /api/homekit/status (HomeKitManager.status): HomeKit is not set up.
function homekitStatus() {
  return {
    enabled: false, experimental: true, nodeError: null,
    cameras: CONFIG.cameras.map((camera, index) => ({
      id: camera.id, name: camera.name, enabled: false, encoder: "local",
      state: "disabled", paired: null, port: 52000 + 1137 * (index + 1),
    })),
    nodes: [], workerBuild: null,
    workerBuildJob: { state: "idle", error: null, available: true, finishedAt: null },
  };
}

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
    const match = path.match(/^\/api\/cameras\/([^/]+)\/stream-info$/);
    if (match) return ctx.json(streamInfo(decodeURIComponent(match[1]))), true;
    if (path === "/api/homekit/status") return ctx.json(homekitStatus()), true;
    if (path === "/api/retention/status") return ctx.json(structuredClone(RETENTION)), true;
    if (path === "/api/accelerator") return ctx.json(structuredClone(ACCELERATOR)), true;
    if (path === "/api/detector/models") return ctx.json(structuredClone(DETECTOR_MODELS)), true;
    if (path === "/api/recordings/cache/status") return ctx.json(structuredClone(RECORDING_CACHE)), true;
    if (path === "/api/motion/pipeline/catalog") return ctx.json(structuredClone(MOTION_CATALOG)), true;
    return false;
  };
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    viewport: { width: 1560, height: 760 },
    handler,
  });
  await page.goto(`${origin}/survng/admin?section=cameras&camera=front-door`);
  await page.locator(".camera-studio-list").waitFor();
  await page.locator("#main-stream-front-door").waitFor();
  // Dismiss the assistant's first-run tip the way a user would.
  const tip = page.getByRole("button", { name: /Dismiss tip|Got it/ });
  if (await tip.first().isVisible().catch(() => false)) await tip.first().click();
  const file = `${outdir}/admin-cameras.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
