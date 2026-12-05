// Timeline (/timeline) on a desktop for Front Driveway today: the player is
// paused on a recorded frame of this morning's grey car and the person walking
// out to it (07:18 AM), the rail beside it shows continuous recording from
// about 4 AM to about 9:35 with the morning's incident cards and marks, and
// the date and playback controls sit on one row over the bottom of the video.
//
// The viewport is 1520x760 so the player area is 16:9 and the video fills it
// (at 1440x900 it is letterboxed with a wide black band above the picture).
//
// The recording is real H.264 video: the stand-in driveway picture is drawn
// in the browser, encoded by ffmpeg (libx264) as one 10-second MPEG-TS
// segment, and served as every 10-second row of the HLS playlist.
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { INCIDENTS, incidentCard, incidentPicture, publicCard } from "../shell.mjs";

const CAMERA = "front-driveway";
const SEGMENT_SECONDS = 10;
const PLAYBACK_WINDOW_SECONDS = 15 * 60;
const VIEWPORT = { width: 1520, height: 760 };

// What the recording shows at the playhead (07:18 AM): the grey car parked on
// the driveway overnight and someone walking out to it. It leaves at 07:58.
const GREY_CAR = { kind: "car", x: 360, y: 560, s: 1.15, color: "#8a8f96" };
const WALKER = { kind: "person", x: 700, y: 610, s: 1.1, color: "#4a5d3a" };
const FRAME_SUBJECTS = [GREY_CAR, WALKER];
const PLAYHEAD_CLOCK = "07:18:31";

/** The parked grey car is in the picture but, standing still, is not an object of the incident. */
const withParkedCar = (card) => ({ ...card, _subjects: [GREY_CAR, ...card._subjects] });

/**
 * Front Driveway's incidents this morning, oldest first. They follow the
 * shell's story: before dawn a car turns around at the end of the driveway
 * (06:14) and the newspaper is delivered (06:38); someone walks out to the
 * grey car parked on the driveway overnight (07:18, the playhead) and it
 * leaves at 07:58 (shell); the household's blue car leaves the garage at 08:52
 * (Garage camera) and drives out; a delivery van stops at 09:13; a silver car
 * turns around at 09:58 (Street camera); the blue car comes back at 10:24
 * (incident-story-1, shell).
 *
 * At the 6h zoom the line sits 42% down the rail, so opened at 07:18 the rail
 * runs from about 9:35 AM down to about 3:45 AM (the 4 AM label clear of the
 * rail's bottom edge, 10 AM above the top, and 7 AM more than 24 px below the
 * line, where the playhead bubble would hide it): recording coverage the full
 * height, marks through the morning and three cards. The rail folds
 * incidents less than 68 px (about 50 minutes here) below a card into it,
 * headed by the newest with a "+N" chip: "Person · Truck +1" (09:13, with the
 * blue car leaving at 08:53), "Car +1" (07:58, with the walk to the car) and
 * "Person +1" (06:38, with the 06:14 car). The playhead's walk to the car is
 * folded into the 07:58 card, whose bottom edge is clear of the line, so the
 * line crosses no card. The 10:24 card (with 09:58) lies just above the top.
 */
function morningIncidents(h) {
  const at = (clock) => Math.round((Date.parse(`${h.DAY}T${clock}-05:00`) - h.NOW) / 1000);
  const own = [
    // Before dawn: a car turns around at the end of the driveway.
    withParkedCar(incidentCard({ id: "incident-front-driveway-0614", camera: CAMERA, at: at("06:14:08"), seconds: 12, event: 851, zones: ["Driveway"],
      subjects: [{ kind: "car", x: 860, y: 480, s: 0.55, color: "#2f3a46" }] })),
    // The newspaper delivery walks up the driveway, past the parked grey car.
    withParkedCar(incidentCard({ id: "incident-front-driveway-0638", camera: CAMERA, at: at("06:38:52"), seconds: 21, event: 857, zones: ["Driveway"],
      subjects: [{ kind: "person", x: 820, y: 520, s: 0.85, color: "#5b4a3a" }] })),
    // A shadow across the lawn, motion only.
    incidentCard({ id: "incident-front-driveway-0712", camera: CAMERA, at: at("07:12:40"), seconds: 5, event: 863 }),
    // Someone walks out to the grey car; it leaves at 07:58 (shell). The playhead.
    incidentCard({ id: "incident-front-driveway-0718", camera: CAMERA, at: at("07:18:12"), seconds: 40, event: 868, zones: ["Driveway"],
      subjects: FRAME_SUBJECTS }),
    // Wind in the hedge, motion only.
    incidentCard({ id: "incident-front-driveway-0836", camera: CAMERA, at: at("08:36:47"), seconds: 9, event: 889 }),
    // The blue car from the garage (Garage camera, 08:52) drives out.
    incidentCard({ id: "incident-front-driveway-0853", camera: CAMERA, at: at("08:53:05"), seconds: 16, event: 898, zones: ["Driveway"],
      subjects: [{ kind: "car", x: 640, y: 600, s: 1.1, color: "#3d4f66" }] }),
    // A delivery van stops at the end of the driveway and the driver walks up.
    incidentCard({ id: "incident-front-driveway-0913", camera: CAMERA, at: at("09:13:22"), seconds: 52, event: 902, zones: ["Driveway"],
      subjects: [{ kind: "van", x: 840, y: 470, s: 0.7, color: "#e9ecef" }, { kind: "person", x: 520, y: 600, s: 1.0, color: "#3b4a5e" }] }),
    // A silver car turns around at the end of the driveway (Street camera, 09:58).
    incidentCard({ id: "incident-front-driveway-0958", camera: CAMERA, at: at("09:58:31"), seconds: 11, event: 916, zones: ["Driveway"],
      subjects: [{ kind: "car", x: 820, y: 480, s: 0.55, color: "#c9ced4" }] }),
  ];
  const shared = INCIDENTS.filter((card) => card.camera_id === CAMERA);
  return [...own, ...shared].sort((a, b) => a.start_epoch - b.start_epoch);
}

/** The camera's own events behind the incidents, as /recordings/day lists them. */
function dayEvents(incidents) {
  return incidents.flatMap((card) => card.events
    .filter((event) => event.camera_id === CAMERA)
    .map((event) => ({
      ...structuredClone(event), incident_id: card.id,
      objects: structuredClone(event.objects || []),
      snapshot_path: "available", recording_path: "available",
      object_tracking: null, camera_semantics: { reports: [] },
    })));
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
  // The camera's own clock and name overlay are off, so the paused frame
  // does not show a time that disagrees with the player's readout.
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

export default async function ({ browser, origin, outdir, h }) {
  const dir = mkdtempSync(join(tmpdir(), "guide-timeline-"));
  try {
    const { svg: frameSvg, segment } = await encodeSegment(browser, h, dir);
    const incidents = morningIncidents(h);
    const byObservation = new Map(incidents.map((card) => [card.snapshot_observation_id, card]));
    const byEvent = new Map(incidents.flatMap((card) => card.event_ids.map((id) => [String(id), card])));
    const now = h.NOW / 1000;
    const dayStart = Date.parse(`${h.DAY}T00:00:00-05:00`) / 1000;
    // Recording runs without a break from midnight up to the last finished segment.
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
          const inRange = incidents.filter((card) => card.start_epoch >= start && card.start_epoch < end);
          return ctx.json({
            camera_id: CAMERA, source, start_epoch: start, end_epoch: end,
            recordings: coverage, availability: coverage, recording_count: (recordedUntil - dayStart) / SEGMENT_SECONDS,
            events: dayEvents(inRange), incidents: inRange.map(publicCard),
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

    const { page, context, errors, unhandled } = await h.openPage(browser, origin, { handler, viewport: VIEWPORT });
    const at = Date.parse(`${h.DAY}T${PLAYHEAD_CLOCK}-05:00`) / 1000;
    await page.goto(`${origin}/survng/timeline?camera=${CAMERA}&date=${h.DAY}&at=${at}`);
    await page.locator(".recording-hero-controls").waitFor();
    const tip = page.getByRole("button", { name: "Dismiss tip" });
    if (await tip.isVisible().catch(() => false)) await tip.click();
    // Zoom the rail out to six hours, so the whole morning is in view.
    await page.getByRole("button", { name: "6h", exact: true }).click();
    await page.locator(".event-rail-card").nth(2).waitFor();
    await page.waitForTimeout(1500);
    const file = `${outdir}/timeline-workspace.png`;
    await h.shoot(page, file, { settleMs: 1200 });
    await context.close();
    return { files: [file], unhandled: unhandled(), errors };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
