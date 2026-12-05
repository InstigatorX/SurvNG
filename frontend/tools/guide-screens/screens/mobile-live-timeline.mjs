// Live (/) and Timeline (/timeline) on a phone, side by side in one picture.
// Left: the Live page with the camera tiles (Side Yard with motion right
// now). Right: Timeline for Front Driveway today, paused on this morning's
// arrival (incident-story-1) with the rail of the morning's incidents.
//
// Each phone is a 390×844 touch viewport at 3× pixels; the two PNGs are then
// placed side by side on a plain dark page and saved at 1× (about 2400 px wide).
//
// The recording is real H.264 video, as in timeline-workspace.mjs: the
// stand-in driveway picture is drawn in the browser, encoded by ffmpeg
// (libx264) as one 10-second MPEG-TS segment, and served as every row of the
// HLS playlist.
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { INCIDENTS, incidentCard, incidentPicture, publicCard } from "../shell.mjs";

const PHONE = { viewport: { width: 390, height: 844 }, deviceScaleFactor: 3, isMobile: true, hasTouch: true };
const CAMERA = "front-driveway";
const SEGMENT_SECONDS = 10;
const PLAYBACK_WINDOW_SECONDS = 15 * 60;

const DRIVEWAY_CAR = { kind: "car", x: 360, y: 560, s: 1.15, color: "#3d4f66" };
const VISITOR = { kind: "person", x: 700, y: 610, s: 1.1, color: "#7a3b3b" };
const FRAME_SUBJECTS = [DRIVEWAY_CAR, VISITOR];

/** Front Driveway's incidents this morning, oldest first (as timeline-workspace.mjs). */
function morningIncidents(h) {
  const at = (clock) => Math.round((Date.parse(`${h.DAY}T${clock}-05:00`) - h.NOW) / 1000);
  const own = [
    incidentCard({ id: "incident-front-driveway-0614", camera: CAMERA, at: at("06:14:08"), seconds: 6, event: 851 }),
    incidentCard({ id: "incident-front-driveway-0702", camera: CAMERA, at: at("07:02:31"), seconds: 44, event: 858, zones: ["Driveway"],
      subjects: [{ kind: "person", x: 520, y: 560, s: 0.95, color: "#2f4f7f" }, DRIVEWAY_CAR] }),
    incidentCard({ id: "incident-front-driveway-0711", camera: CAMERA, at: at("07:11:05"), seconds: 38, event: 861, zones: ["Driveway"],
      subjects: [{ kind: "car", x: 640, y: 600, s: 1.1, color: "#3d4f66" }] }),
    incidentCard({ id: "incident-front-driveway-0836", camera: CAMERA, at: at("08:36:47"), seconds: 9, event: 889 }),
    incidentCard({ id: "incident-front-driveway-0913", camera: CAMERA, at: at("09:13:22"), seconds: 52, event: 902, zones: ["Driveway"],
      subjects: [{ kind: "van", x: 820, y: 470, s: 0.7 }, { kind: "person", x: 520, y: 600, s: 1.0, color: "#5b3a1e" }] }),
    incidentCard({ id: "incident-front-driveway-0941", camera: CAMERA, at: at("09:41:10"), seconds: 21, event: 909, zones: ["Driveway"],
      subjects: [{ kind: "car", x: 360, y: 560, s: 1.15, color: "#3d4f66" }] }),
    incidentCard({ id: "incident-front-driveway-1006", camera: CAMERA, at: at("10:06:55"), seconds: 14, event: 918, zones: ["Driveway"],
      subjects: [{ kind: "person", x: 900, y: 470, s: 0.7, color: "#6b2f5a" }, { kind: "dog", x: 990, y: 470, s: 0.5, color: "#d8c3a0" }] }),
  ];
  const shared = INCIDENTS.filter((card) => card.camera_id === CAMERA);
  return [...own, ...shared].sort((a, b) => a.start_epoch - b.start_epoch);
}

/** The part of a picture a thumbnail request asks for (as shell.mjs crops). */
function cropFromQuery(url) {
  const values = (url.searchParams.get("focus_bbox") || "").split(",").map(Number);
  if (values.length !== 4 || !values.every(Number.isFinite)) return null;
  const [x1, y1, x2, y2] = values;
  const zoom = Math.max(1, Number(url.searchParams.get("zoom")) || 1);
  const aspect = (Number(url.searchParams.get("aspect_w")) || 16) / (Number(url.searchParams.get("aspect_h")) || 9);
  let width = (x2 - x1) * 1.6 / zoom;
  let height = (y2 - y1) * 1.6 / zoom;
  if (width / height < aspect) width = height * aspect; else height = width / aspect;
  width = Math.min(width, 1280);
  height = Math.min(height, 720);
  const left = Math.max(0, Math.min(1280 - width, (x1 + x2) / 2 - width / 2));
  const top = Math.max(0, Math.min(720 - height, (y1 + y2) / 2 - height / 2));
  return { x1: Math.round(left), y1: Math.round(top), x2: Math.round(left + width), y2: Math.round(top + height) };
}

/** Encode the recorded frame as a 10-second H.264 MPEG-TS segment. */
async function encodeSegment(browser, h, dir) {
  const svg = h.sceneSvg(CAMERA, { subjects: FRAME_SUBJECTS }).replace(/<text[^>]*>[^<]*<\/text>/g, "");
  const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, deviceScaleFactor: 1 });
  const page = await context.newPage();
  await page.setContent(`<html><body style="margin:0">${svg}</body></html>`);
  await page.screenshot({ path: join(dir, "frame.png") });
  await context.close();
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", [
    "-hide_banner", "-loglevel", "error", "-loop", "1", "-framerate", "10", "-i", join(dir, "frame.png"),
    "-t", String(SEGMENT_SECONDS), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "10",
    "-f", "mpegts", join(dir, "segment.ts"),
  ]);
  return { svg, segment: readFileSync(join(dir, "segment.ts")) };
}

/** Recording, incident and picture mocks for Front Driveway's timeline. */
function timelineHandler(h, { frameSvg, segment }) {
  const incidents = morningIncidents(h);
  const byObservation = new Map(incidents.map((card) => [card.snapshot_observation_id, card]));
  const byEvent = new Map(incidents.flatMap((card) => card.event_ids.map((id) => [String(id), card])));
  const now = h.NOW / 1000;
  const dayStart = Date.parse(`${h.DAY}T00:00:00-05:00`) / 1000;
  const recordedUntil = Math.floor((now - 2) / SEGMENT_SECONDS) * SEGMENT_SECONDS;
  const rowsBetween = (start, end) => {
    const rows = [];
    for (let at = Math.max(start, dayStart); at + SEGMENT_SECONDS <= Math.min(end, recordedUntil); at += SEGMENT_SECONDS) {
      rows.push({
        camera_id: CAMERA, source: "main", start_epoch: at, end_epoch: at + SEGMENT_SECONDS, duration_seconds: SEGMENT_SECONDS,
        name: `${CAMERA}-${at}.mp4`, size_bytes: 6_840_000,
      });
    }
    return rows;
  };
  const coverage = [{ start_epoch: dayStart, end_epoch: recordedUntil }];
  const handler = (ctx) => {
    const { path, url } = ctx;
    const recording = path.match(/^\/api\/cameras\/([^/]+)\/recordings\/(.+)$/);
    if (recording && recording[1] === CAMERA) {
      const kind = recording[2];
      const start = Number(url.searchParams.get("start_epoch"));
      const end = Number(url.searchParams.get("end_epoch"));
      const source = url.searchParams.get("source") || "main";
      if (kind === "day") {
        return ctx.json({
          camera_id: CAMERA, source, start_epoch: start, end_epoch: end,
          recordings: coverage, availability: coverage, recording_count: (recordedUntil - dayStart) / SEGMENT_SECONDS,
          events: [], incidents: incidents.filter((card) => card.start_epoch >= start && card.start_epoch < end).map(publicCard),
          available_sources: ["main", "live"],
        }), true;
      }
      if (kind === "updates") {
        return ctx.json({ camera_id: CAMERA, source, start_epoch: start, end_epoch: end, availability: [], events: [], incidents: [] }), true;
      }
      if (kind === "window") {
        const windowStart = Math.floor(start / PLAYBACK_WINDOW_SECONDS) * PLAYBACK_WINDOW_SECONDS;
        const windowEnd = windowStart + PLAYBACK_WINDOW_SECONDS;
        return ctx.json({ camera_id: CAMERA, source, start_epoch: windowStart, end_epoch: windowEnd, recordings: rowsBetween(windowStart, windowEnd) }), true;
      }
      if (kind === "day.m3u8") {
        const rows = rowsBetween(start, end);
        const lines = ["#EXTM3U", "#EXT-X-VERSION:3", `#EXT-X-TARGETDURATION:${SEGMENT_SECONDS}`, "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"];
        const startAt = Number(url.searchParams.get("start"));
        if (Number.isFinite(startAt) && startAt > 0) lines.push(`#EXT-X-START:TIME-OFFSET=${startAt.toFixed(3)},PRECISE=YES`);
        rows.forEach((row, index) => {
          if (index) lines.push("#EXT-X-DISCONTINUITY");
          lines.push(`#EXTINF:${SEGMENT_SECONDS.toFixed(3)},`, `/survng/api/cameras/${CAMERA}/recordings/day/segment/${row.start_epoch}/media.ts`);
        });
        lines.push("#EXT-X-ENDLIST");
        return ctx.route.fulfill({ contentType: "application/vnd.apple.mpegurl", body: `${lines.join("\n")}\n` }), true;
      }
      if (kind.startsWith("day/segment/")) return ctx.route.fulfill({ contentType: "video/mp2t", body: segment }), true;
      if (/^(preview|frame)\.jpg$/.test(kind)) return ctx.svg(frameSvg), true;
    }
    const observation = path.match(/^\/api\/incidents\/observations\/([^/]+)\/snapshot$/);
    if (observation && byObservation.has(decodeURIComponent(observation[1]))) {
      return ctx.svg(incidentPicture(byObservation.get(decodeURIComponent(observation[1])), { crop: cropFromQuery(url) })), true;
    }
    const event = path.match(/^\/api\/events\/(\d+)\/(snapshot|thumbnail)\.jpg$/);
    if (event && byEvent.has(event[1])) return ctx.svg(incidentPicture(byEvent.get(event[1]))), true;
    if (path === "/api/semantic-search/status") return ctx.json({ enabled: false, ready: false }), true;
    if (path === "/api/exports") return ctx.json({ exports: [] }), true;
    return false;
  };
  return { handler, incidents };
}

async function dismissTip(page) {
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
}

async function shootLive({ browser, origin, h, file }) {
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, PHONE);
  await page.goto(`${origin}/survng/`);
  await page.locator(".camera-tile").first().waitFor();
  await dismissTip(page);
  await page.waitForFunction(() => [...document.querySelectorAll(".camera-tile-poster")].every((image) => image.complete && image.naturalWidth > 0));
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { unhandled: unhandled(), errors };
}

async function shootTimeline({ browser, origin, h, file, media }) {
  const { handler, incidents } = timelineHandler(h, media);
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, { ...PHONE, handler });
  const story = incidents.find((card) => card.id === "incident-story-1");
  // Paused at 10:24:00, as the arrival begins: the playhead then runs between
  // the arrival card's title and time, and the 9:50 label sits whole above the
  // strip instead of being cut in half by it.
  const at = story.start_epoch - 20;
  await page.goto(`${origin}/survng/timeline?camera=${CAMERA}&date=${h.DAY}&at=${at}`);
  await page.locator(".recording-hero-controls").waitFor();
  await dismissTip(page);
  // The rail keeps its default one-hour zoom: this morning's arrival and the
  // 10:06 visitor are both in view at a size a phone reader can make out.
  await page.locator(".event-rail-card").nth(1).waitFor();
  await page.waitForTimeout(1500);
  // On a phone the assistant button floats over the end of the zoom/filter
  // strip. Swipe the strip to its end, as a user would, so All, People and
  // Vehicles are all readable beside the button.
  const strip = page.locator(".event-rail-controls");
  const box = await strip.boundingBox();
  await page.mouse.move(box.x + box.width / 3, box.y + box.height / 2);
  await page.mouse.wheel(400, 0);
  await page.waitForFunction(() => {
    const element = document.querySelector(".event-rail-controls");
    return element.scrollLeft + element.clientWidth >= element.scrollWidth - 1;
  });
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { unhandled: unhandled(), errors };
}

/** Place the two phone pictures side by side on a plain dark page, saved at 1×. */
async function compose({ browser, files, file }) {
  const [left, right] = files.map((path) => `data:image/png;base64,${readFileSync(path).toString("base64")}`);
  const [padding, gap, width, height] = [40, 40, 1170, 2532];
  const context = await browser.newContext({ viewport: { width: padding * 2 + gap + width * 2, height: padding * 2 + height }, deviceScaleFactor: 1 });
  const page = await context.newPage();
  await page.setContent(`<!doctype html><html><body style="margin:0;background:#0b0f14">
    <div style="display:flex;gap:${gap}px;padding:${padding}px">
      <img src="${left}" width="${width}" height="${height}" style="display:block;border-radius:36px;outline:2px solid #263040">
      <img src="${right}" width="${width}" height="${height}" style="display:block;border-radius:36px;outline:2px solid #263040">
    </div></body></html>`);
  await page.waitForFunction(() => [...document.images].every((image) => image.complete && image.naturalWidth > 0));
  await page.screenshot({ path: file });
  await context.close();
}

export default async function ({ browser, origin, outdir, h }) {
  const dir = mkdtempSync(join(tmpdir(), "guide-mobile-"));
  try {
    const media = await encodeSegment(browser, h, dir);
    const liveFile = join(dir, "live.png");
    const timelineFile = join(dir, "timeline.png");
    const live = await shootLive({ browser, origin, h, file: liveFile });
    const timeline = await shootTimeline({ browser, origin, h, file: timelineFile, media });
    const file = `${outdir}/mobile-live-timeline.png`;
    await compose({ browser, files: [liveFile, timelineFile], file });
    return {
      files: [file],
      unhandled: [...new Set([...live.unhandled.map((item) => `live: ${item}`), ...timeline.unhandled.map((item) => `timeline: ${item}`)])],
      errors: [...live.errors.map((item) => `live: ${item}`), ...timeline.errors.map((item) => `timeline: ${item}`)],
    };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
