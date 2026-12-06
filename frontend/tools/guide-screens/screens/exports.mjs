// Exports (/exports) on a desktop: this morning's package delivery clip is
// selected and paused on its first frame, a Front Driveway clip of the 10:24
// arrival is still being made, and older protected clips and a timelapse sit
// below. Five exports, so the whole library strip fits beside the assistant
// button and the counts match the cards a reader can see. Export rows have the GET /api/exports shape (MediaExportStore._row
// through MediaExportManager.public_job and _public_media_export).
import { execFile } from "node:child_process";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const run = promisify(execFile);
const GiB = 1024 ** 3;
const MiB = 1024 ** 2;

// The output file name _publish gives an export: <camera>-<UTC start>-<kind>.mp4.
function outputName(cameraId, startEpoch, kind) {
  const stamp = new Date(startEpoch * 1000).toISOString().replace(/[-:]/g, "").replace("T", "-").slice(0, 15);
  return `${cameraId}-${stamp}-${kind}.mp4`;
}

function exportJob(h, { id, kind = "recording", camera, source = "main", start, end, status = "completed", phase, progress,
  sizeMiB = 0, created, finished, protectedJob = false, label = "", origin = "manual", options }) {
  const completed = status === "completed";
  const startEpoch = h.epochAt(start);
  const endEpoch = h.epochAt(end);
  return {
    id,
    kind,
    camera_id: camera,
    source,
    start_epoch: startEpoch,
    end_epoch: endEpoch,
    status,
    phase: phase ?? (completed ? "Ready" : "Queued"),
    progress: progress ?? (completed ? 100 : 0),
    output_name: completed ? outputName(camera, startEpoch, kind) : "",
    size_bytes: Math.round(sizeMiB * MiB),
    error: "",
    created_at: h.isoAt(created),
    started_at: h.isoAt(created + 1),
    finished_at: completed ? h.isoAt(finished ?? created + 40) : "",
    // Finished, unprotected exports are kept for retention_hours (24) after they finish.
    expires_at: completed && !protectedJob ? h.isoAt((finished ?? created + 40) + 24 * 3600) : "",
    cancel_requested: false,
    protected: protectedJob,
    label,
    origin,
    options: options ?? (kind === "timelapse" ? { sample_interval_seconds: 30, output_fps: 30, height: 720 } : { height: 1080 }),
    download_url: completed ? `/survng/api/exports/${id}/download` : "",
    media_url: completed ? `/survng/api/exports/${id}/media` : "",
  };
}

const HOUR = 3600;
const DAY = 24 * HOUR;

// Offsets are seconds from now (Wed 25 Nov 2026 10:30 AM). Newest first, as
// the store orders them (created_at DESC).
function exportsFixture(h) {
  return [
    // Started a minute ago from Timeline: the car arriving at 10:24.
    exportJob(h, { id: "a41f0c9e7d2b4e6f9a1c3b5d7e9f1a2b", camera: "front-driveway", start: -480, end: -120, created: -50,
      status: "running", phase: "Rendering clip 1 of 1 (cpu)", progress: 46 }),
    exportJob(h, { id: "5c2e8b1f4a7d4c0e8f3b6a9d2c5e8f1a", camera: "front-door", start: -1110, end: -990, created: -840, finished: -812,
      sizeMiB: 58.4, label: "Package delivery" }),
    exportJob(h, { id: "e7b3d9a1c5f24b8e9d0a6c3f1b7e4d2c", camera: "street", source: "live", start: -1140, end: -1030, created: -930, finished: -915,
      sizeMiB: 19.6, label: "Delivery van", origin: "assistant", options: { height: 720 } }),
    exportJob(h, { id: "9b4e1c7a3d5f4e2b8a6c0d9f3e7b1a5c", kind: "timelapse", camera: "back-patio", source: "live",
      start: -DAY - 4 * HOUR, end: -DAY - 150 * 60, created: -DAY - 2 * HOUR, finished: -DAY - 2 * HOUR + 45,
      sizeMiB: 4.1, label: "Sunrise on the patio", protectedJob: true }),
    exportJob(h, { id: "3f8d2a6c1e9b4d7a8c5e0f2b6d9a3c1e", camera: "side-yard", start: -4 * DAY + 5 * HOUR + 720, end: -4 * DAY + 5 * HOUR + 1020,
      created: -4 * DAY + 5 * HOUR + 2400, finished: -4 * DAY + 5 * HOUR + 2450, sizeMiB: 146.2, label: "Gate left open", protectedJob: true }),
  ];
}

// What each finished export's first frame shows, so the paused player has a picture.
const FIRST_FRAMES = {
  "front-door": { subjects: [{ kind: "person", x: 470, y: 640, s: 1.25, color: "#5b3a1e" }, { kind: "package", x: 680, y: 585, s: 1 }], offset: -1110, seconds: 120 },
};

/** A WebM of a still scene, as long as the export (Chromium here plays WebM, not the H.264 MP4 SurvNG writes). */
async function sceneClip(browser, h, cameraId, { subjects, offset, seconds }) {
  const dir = await mkdtemp(join(tmpdir(), "survng-guide-exports-"));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 720 } });
    // Burn the time and camera name in along the top of the picture, as many cameras do, so the
    // player's own controls bar along the bottom does not sit on top of them.
    const svg = h.sceneSvg(cameraId, { subjects, stamp: h.NOW + offset * 1000 }).replace(/(<text x="[^"]+") y="696"/g, '$1 y="48"');
    await page.setContent(`<body style="margin:0">${svg}</body>`);
    await page.screenshot({ path: join(dir, "frame.png") });
    await page.close();
    await run("ffmpeg", ["-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", join(dir, "frame.png"), "-t", String(seconds), "-r", "1",
      "-c:v", "libvpx-vp9", "-b:v", "1M", "-pix_fmt", "yuv420p", join(dir, "clip.webm")]);
    return await readFile(join(dir, "clip.webm"));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

export default async function ({ browser, origin, outdir, h }) {
  const jobs = exportsFixture(h);
  const clips = {};
  for (const [cameraId, frame] of Object.entries(FIRST_FRAMES)) clips[cameraId] = await sceneClip(browser, h, cameraId, frame);
  const active = (job) => ["queued", "running", "cancelling"].includes(job.status);

  const handler = async (ctx) => {
    const { path, url } = ctx;
    if (path === "/api/exports") {
      const params = url.searchParams;
      let rows = jobs;
      if (params.get("camera_id")) rows = rows.filter((job) => job.camera_id === params.get("camera_id"));
      if (params.get("kind")) rows = rows.filter((job) => job.kind === params.get("kind"));
      const status = params.get("status");
      if (status === "active") rows = rows.filter(active);
      else if (status) rows = rows.filter((job) => job.status === status);
      if (params.get("protected") === "true") rows = rows.filter((job) => job.protected);
      const limit = Math.max(1, Math.min(Number(params.get("limit")) || 50, 1000));
      return ctx.json({ exports: rows.slice(0, limit), total: rows.length, offset: 0, limit }), true;
    }
    if (path === "/api/exports/summary") {
      const done = jobs.filter((job) => job.status === "completed");
      return ctx.json({
        total: jobs.length,
        completed: done.length,
        active: jobs.filter(active).length,
        failed: 0,
        protected: jobs.filter((job) => job.protected).length,
        bytes: done.reduce((sum, job) => sum + job.size_bytes, 0),
        protected_bytes: done.filter((job) => job.protected).reduce((sum, job) => sum + job.size_bytes, 0),
        retention_hours: 24,
        max_storage_bytes: 20 * GiB,
        // The same disk shell.mjs reports in /api/system/status: 2.41 TB free of 3.6 TB.
        filesystem_total_bytes: 3_600_000_000_000,
        filesystem_used_bytes: 1_190_000_000_000,
        filesystem_free_bytes: 2_410_000_000_000,
      }), true;
    }
    const media = path.match(/^\/api\/exports\/([^/]+)\/media$/);
    if (media) {
      const job = jobs.find((item) => item.id === media[1]);
      const body = job && clips[job.camera_id];
      if (!body) return false;
      return ctx.route.fulfill({ status: 200, contentType: "video/webm", body }), true;
    }
    return false;
  };

  const { page, context, errors, unhandled } = await h.openPage(browser, origin, { viewport: { width: 1440, height: 900 }, handler });
  await page.goto(`${origin}/survng/exports`);
  await page.locator(".export-center-library > button").nth(jobs.length - 1).waitFor();
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  // Pick this morning's delivery clip, as a user would.
  await page.locator(".export-center-library > button", { hasText: "Package delivery" }).click();
  await page.locator(".export-center-details").getByText("Package delivery", { exact: true }).first().waitFor();
  await page.waitForFunction(() => {
    const video = document.querySelector(".export-center-player video");
    return video && video.readyState >= 2;
  }, null, { timeout: 15_000 }).catch(() => errors.push("export video did not load"));
  const file = `${outdir}/exports.png`;
  await h.shoot(page, file, { settleMs: 1000 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
