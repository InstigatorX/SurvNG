// Admin → Cameras → Front Driveway → Zones on a desktop: the camera picture
// with two zones drawn on it, "Driveway" (Incident, over the driveway only) and
// "Tree" (No object effect, Exclude from EMA, over the tree that moves in the
// wind, as in docs/guide/zones.md's examples), the zone list, and the selected
// Driveway zone's settings. Configuration, runtime status and the zone-editor
// picture come from shell.mjs; this module adds the Tree zone and answers the
// Admin page's own requests.
import { CONFIG, cameraStatus, livePicture } from "../shell.mjs";

const changeAt = (secondsAgo) => new Date(Date.parse("2026-11-25T15:30:00Z") - secondsAgo * 1000).toISOString().replace(".000Z", "+00:00");

// The Front Driveway's zones, in the GET /api/config shape (CameraZone).
// Driveway follows the paved area (scene 40,330 → 700,330 → 1280,720 → 0,720,
// whose left edge crosses x = 0 at y ≈ 395); Tree outlines the canopy of the
// tree, which this screen draws further left (see TREE_SHIFT) so the editor's
// zoom buttons at the picture's right edge do not cover it
// (x ≈ 865–1105, y ≈ 55–330).
const DRIVEWAY_CAMERA = "front-driveway";
const DRIVEWAY_POINTS = [[0.03, 0.46], [0.55, 0.46], [1, 1], [0, 1], [0, 0.55]].map(([x, y]) => ({ x, y }));
const TREE_ZONE = {
  name: "Tree", color: "#f59e0b", enabled: true,
  points: [[0.676, 0.2], [0.731, 0.08], [0.811, 0.065], [0.866, 0.17], [0.876, 0.36], [0.831, 0.47], [0.691, 0.47], [0.661, 0.35]]
    .map(([x, y]) => ({ x, y })),
  object_classes: [], confidence_threshold: null, min_depth_m: null, max_depth_m: null,
  behavior: "none", exclude_from_ema: true, notifications_enabled: true, trigger: "bottom_center",
};

function config() {
  const value = structuredClone(CONFIG);
  const camera = value.cameras.find((item) => item.id === DRIVEWAY_CAMERA);
  camera.zones = [
    ...camera.zones.map((item) => (item.name === "Driveway" ? { ...item, points: structuredClone(DRIVEWAY_POINTS) } : item)),
    structuredClone(TREE_ZONE),
  ];
  return value;
}

// The Front Driveway picture with its tree moved left by TREE_SHIFT scene
// pixels (the shared backdrop draws it at x = 1120, under the zoom buttons).
// The tree is the backdrop's first <rect>(trunk) + three <circle>s (canopy).
const TREE_SHIFT = -140;
function drivewayPicture() {
  const svg = livePicture(DRIVEWAY_CAMERA);
  const tree = /<rect x="1109"[^>]*\/>\s*<circle[^>]*\/><circle[^>]*\/><circle[^>]*\/>/;
  if (!tree.test(svg)) throw new Error("front-driveway tree not found in backdrop");
  return svg.replace(tree, (markup) => `<g transform="translate(${TREE_SHIFT} 0)">${markup}</g>`);
}

// GET /api/cameras/{id}/stream-info (camera_api_routes.stream_info).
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

// GET /api/retention/status (RecordingRetention.status): idle after this morning's pass.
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
    if (path === "/api/config") return ctx.json(config()), true;
    if (/^\/api\/cameras\/front-driveway\/(snapshot\.jpg|stream\.mjpg|zone-snapshot\.jpg)$/.test(path)) {
      return ctx.svg(drivewayPicture()), true;
    }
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
    viewport: { width: 1440, height: 900 },
    handler,
  });
  await page.goto(`${origin}/survng/admin?section=cameras&camera=${DRIVEWAY_CAMERA}`);
  await page.locator(".camera-studio-list").waitFor();
  // Dismiss the assistant's first-run tip the way a user would.
  const tip = page.getByRole("button", { name: /Dismiss tip|Got it/ });
  if (await tip.first().isVisible().catch(() => false)) await tip.first().click();
  // Open the camera's Zones tab.
  await page.locator("#camera-tab-zones").click();
  await page.locator(".zone-settings .zone-list button").nth(1).waitFor();
  await page.waitForFunction(() => {
    const image = document.querySelector(".zone-canvas-media img");
    return image && image.complete && image.naturalWidth > 0;
  });
  const file = `${outdir}/zones-editor.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
