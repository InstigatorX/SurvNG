// Live (/) and Timeline (/timeline) on a phone, side by side in one picture.
// Left: the Live page with the camera tiles (Side Yard with motion right
// now). Right: Timeline for the Street camera today, paused on the car that
// passed at 09:58, with the rail of the morning's deliveries above and below
// the playhead. (Street, not Front Driveway: on a 390 px phone the camera
// picker shares its row with the date and view buttons and has room for a
// short camera name only.)
//
// Both phones are signed in as Sam, a household member with a viewer account:
// viewers get no assistant button, so nothing floats over the rail's
// zoom/filter strip at the bottom of the timeline.
//
// Each phone is a 390×844 touch viewport at 3× pixels; the two PNGs are then
// placed side by side on a plain dark page and saved at 1× (about 2400 px wide).
//
// The recording is real H.264 video served as the backend serves it: the
// stand-in street picture is drawn in the browser and encoded by ffmpeg
// (libx264) into one fragmented-MP4 HLS segment (init.mp4 + media.m4s); every
// 10-second row of the day playlist serves that fragment with its decode time
// moved to the row's media_offset, as recording_routes.py materializes them.
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { CONFIG, INCIDENTS, incidentCard, incidentPicture, publicCard } from "../shell.mjs";

const PHONE = { viewport: { width: 390, height: 844 }, deviceScaleFactor: 3, isMobile: true, hasTouch: true };
const CAMERA = "street";
const SEGMENT_SECONDS = 10;
const PLAYBACK_WINDOW_SECONDS = 15 * 60;
const RECORDING_FMP4_VERSION = 8;
const VIEWER = { id: "sam", username: "sam", display_name: "Sam", role: "viewer" };

/** The household member signed in on this phone: a viewer (auth_routes.py session shape). */
function viewerSession(ctx) {
  if (ctx.path === "/api/auth/session") {
    return ctx.json({ enabled: true, authenticated: true, user: VIEWER, role: VIEWER.role, csrf_token: "guide" }), true;
  }
  if (ctx.path === "/api/config") {
    const config = structuredClone(CONFIG);
    config.web_auth.users.push({ ...VIEWER, password_hash: "__SURVNG_SECRET_SET__", session_epoch: 0 });
    return ctx.json(config), true;
  }
  return false;
}

/**
 * The Street camera's incidents this morning, oldest first: the delivery vans
 * of the Incidents gallery screen (incidents-gallery.mjs, same ids, events
 * and pictures) and the shell's dog walker, passing car and UPS van. The
 * gallery's 06:40 jogger is left out: on the day overview its bar would run
 * through the "6a" label.
 */
function morningIncidents() {
  const at = (hour, minute) => ((hour - 10) * 60 + (minute - 30)) * 60;
  const PARKED = { kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" };
  const own = [
    incidentCard({ id: "incident-street-0806", camera: CAMERA, at: at(8, 6), seconds: 44, event: 830, zones: ["Sidewalk"],
      subjects: [{ kind: "van", x: 470, y: 610, s: 0.95, color: "#7d93a8" }, { kind: "person", x: 820, y: 448, s: 0.72, color: "#1f3a5a" }, PARKED] }),
    incidentCard({ id: "incident-street-0931", camera: CAMERA, at: at(9, 31), seconds: 40, event: 843, zones: ["Sidewalk"],
      subjects: [{ kind: "van", x: 620, y: 610, s: 0.95, color: "#f1f1f1" }, PARKED] }),
    incidentCard({ id: "incident-street-1003", camera: CAMERA, at: at(10, 3), seconds: 52, event: 860, zones: ["Sidewalk"],
      subjects: [{ kind: "van", x: 520, y: 610, s: 0.95, color: "#e9ecef" }, { kind: "person", x: 880, y: 448, s: 0.72, color: "#1f3a5a" }, PARKED] }),
  ];
  const shared = INCIDENTS.filter((card) => card.camera_ids.includes(CAMERA));
  return [...own, ...shared].sort((a, b) => a.start_epoch - b.start_epoch);
}

// The playhead: 4 s into the 09:58 incident, a silver car passing the parked
// red one (the incident's cover picture). At the default one-hour zoom the
// hour in view then runs from about 9:35 to 10:23, so the rail is filled with
// the morning's deliveries rather than the empty time after 10:30 ("now"),
// and the 09:58 card is its own card at the playhead (incidents less than
// ~12 minutes before a newer one fold into that card as "+N").
const PAUSE_INCIDENT = "incident-street-0958";
const PAUSE_INTO_SECONDS = 4;

/**
 * The day endpoint's event rows for this camera (incident_presenter._event_row
 * shape): one per incident event recorded on this camera, in time order.
 */
function cameraEvents(incidents) {
  return incidents.flatMap((card) => card.events
    .filter((event) => event.camera_id === CAMERA)
    .map((event) => {
      const objects = event.objects || [];
      const labels = [...new Set(objects.map((item) => item.label))].sort();
      return {
        id: event.id, camera_id: CAMERA, kind: event.kind, topic: "tns1:RuleEngine/CellMotionDetector/Motion",
        message: "", snapshot_path: "available", snapshot_size_bytes: 148_000, recording_path: "available",
        created_at: event.created_at, detection_intent_id: null, evidence_revision: event.evidence_revision ?? 1,
        trigger_source: event.trigger_source || "camera", object_tracking: null, camera_semantics: { reports: [] },
        objects, snapshot_captured_at: event.snapshot_captured_at, has_objects: labels.length > 0, labels,
        zones: [...new Set(objects.flatMap((item) => item.zones || []))].sort(),
      };
    }))
    .sort((a, b) => a.created_at.localeCompare(b.created_at));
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

// ---------------------------------------------------------------------------
// Fragmented-MP4 recording
// ---------------------------------------------------------------------------

/** Top-level (or child) ISO BMFF boxes of `buffer` between `start` and `end`. */
function boxes(buffer, start = 0, end = buffer.length) {
  const found = [];
  for (let at = start; at + 8 <= end;) {
    let size = buffer.readUInt32BE(at);
    const type = buffer.toString("latin1", at + 4, at + 8);
    let header = 8;
    if (size === 1) { size = Number(buffer.readBigUInt64BE(at + 8)); header = 16; }
    if (size === 0) size = end - at;
    if (size < header) break;
    found.push({ type, start: at, body: at + header, end: at + size });
    at += size;
  }
  return found;
}

const child = (buffer, box, type) => boxes(buffer, box.body, box.end).find((item) => item.type === type);

/** The video track's timescale, from init.mp4's moov/trak/mdia/mdhd. */
function trackTimescale(init) {
  const moov = boxes(init).find((box) => box.type === "moov");
  const mdhd = child(init, child(init, child(init, moov, "trak"), "mdia"), "mdhd");
  return init.readUInt32BE(mdhd.body + (init[mdhd.body] === 1 ? 20 : 12));
}

/** media.m4s with every fragment's decode time moved later by `ticks`. */
function shiftFragment(media, ticks) {
  const shifted = Buffer.from(media);
  for (const moof of boxes(shifted).filter((box) => box.type === "moof")) {
    for (const traf of boxes(shifted, moof.body, moof.end).filter((box) => box.type === "traf")) {
      const tfdt = child(shifted, traf, "tfdt");
      if (shifted[tfdt.body] === 1) shifted.writeBigUInt64BE(shifted.readBigUInt64BE(tfdt.body + 4) + BigInt(ticks), tfdt.body + 4);
      else shifted.writeUInt32BE(shifted.readUInt32BE(tfdt.body + 4) + ticks, tfdt.body + 4);
    }
  }
  return shifted;
}

/** Encode the recorded frame as one 10-second H.264 fMP4 HLS segment. */
async function encodeSegment(browser, h, dir, subjects) {
  const svg = h.sceneSvg(CAMERA, { subjects }).replace(/<text[^>]*>[^<]*<\/text>/g, "");
  const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, deviceScaleFactor: 1 });
  const page = await context.newPage();
  await page.setContent(`<html><body style="margin:0">${svg}</body></html>`);
  await page.screenshot({ path: join(dir, "frame.png") });
  await context.close();
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", [
    "-hide_banner", "-loglevel", "error", "-loop", "1", "-framerate", "10", "-i", join(dir, "frame.png"),
    "-t", String(SEGMENT_SECONDS), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "10", "-sc_threshold", "0",
    "-f", "hls", "-hls_time", String(SEGMENT_SECONDS), "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
    "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", join(dir, "media%d.m4s"), join(dir, "index.m3u8"),
  ]);
  const pieces = readdirSync(dir).filter((name) => /^media\d+\.m4s$/.test(name));
  if (pieces.length !== 1) throw new Error(`expected one fMP4 segment, got ${pieces.join(", ")}`);
  const init = readFileSync(join(dir, "init.mp4"));
  return { frameSvg: svg, init, media: readFileSync(join(dir, pieces[0])), timescale: trackTimescale(init) };
}

// ---------------------------------------------------------------------------
// Timeline mocks
// ---------------------------------------------------------------------------

/** Recording, incident and picture mocks for the Street camera's timeline. */
function timelineHandler(h, incidents, { frameSvg, init, media, timescale }) {
  const byObservation = new Map(incidents.map((card) => [card.snapshot_observation_id, card]));
  const byEvent = new Map(incidents.flatMap((card) => card.event_ids.map((id) => [String(id), card])));
  const events = cameraEvents(incidents);
  const now = h.NOW / 1000;
  const dayStart = Date.parse(`${h.DAY}T00:00:00-05:00`) / 1000;
  const recordedUntil = Math.floor((now - 2) / SEGMENT_SECONDS) * SEGMENT_SECONDS;
  const rowsBetween = (start, end) => {
    const rows = [];
    for (let at = Math.max(Math.floor(start / SEGMENT_SECONDS) * SEGMENT_SECONDS, dayStart); at + SEGMENT_SECONDS <= Math.min(end, recordedUntil); at += SEGMENT_SECONDS) {
      rows.push({
        camera_id: CAMERA, source: "main", start_epoch: at, end_epoch: at + SEGMENT_SECONDS, duration_seconds: SEGMENT_SECONDS,
        name: `${CAMERA}-${at}.mp4`, size_bytes: 3_420_000,
      });
    }
    return rows;
  };
  const coverage = [{ start_epoch: dayStart, end_epoch: recordedUntil }];
  const handler = (ctx) => {
    if (viewerSession(ctx)) return true;
    const { path, url } = ctx;
    const recording = path.match(/^\/api\/cameras\/([^/]+)\/recordings\/(.+)$/);
    if (recording && recording[1] === CAMERA) {
      const kind = recording[2];
      const start = Number(url.searchParams.get("start_epoch"));
      const end = Number(url.searchParams.get("end_epoch"));
      const source = url.searchParams.get("source") || "main";
      if (kind === "day") {
        const inRange = (iso) => Date.parse(iso) / 1000 >= start && Date.parse(iso) / 1000 < end;
        const dayEvents = events.filter((event) => inRange(event.created_at));
        const eventIds = new Set(dayEvents.map((event) => event.id));
        return ctx.json({
          camera_id: CAMERA, source, start_epoch: start, end_epoch: end,
          recordings: coverage, availability: coverage, recording_count: (recordedUntil - dayStart) / SEGMENT_SECONDS,
          events: dayEvents,
          incidents: incidents.filter((card) => card.event_ids.some((id) => eventIds.has(id))).map(publicCard),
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
        // day_playlist_header + day_playlist_entry_lines (recording_routes.py,
        // growing_playlists.py): one shared EXT-X-MAP, since every row has the
        // same stream fingerprint, and a program date-time per row.
        const rows = rowsBetween(start, end);
        if (!rows.length) return ctx.json({ detail: "no recordings found" }, 404), true;
        const query = `start_epoch=${start.toFixed(3)}&end_epoch=${end.toFixed(3)}&source=${source}`;
        const lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS", `#EXT-X-TARGETDURATION:${SEGMENT_SECONDS}`, "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"];
        const startAt = Number(url.searchParams.get("start"));
        if (Number.isFinite(startAt) && startAt > 0) lines.push(`#EXT-X-START:TIME-OFFSET=${Math.min(startAt, rows.length * SEGMENT_SECONDS - 0.01).toFixed(3)},PRECISE=YES`);
        rows.forEach((row, index) => {
          const name = encodeURIComponent(row.name);
          const segmentQuery = `${query}&media_offset=${(index * SEGMENT_SECONDS).toFixed(3)}&fragment_id=&v=${RECORDING_FMP4_VERSION}`;
          if (!index) lines.push(`#EXT-X-MAP:URI="day/segment/${name}/init.mp4?${segmentQuery}"`);
          lines.push(`#EXT-X-PROGRAM-DATE-TIME:${new Date(row.start_epoch * 1000).toISOString().replace(".000Z", "+00:00")}`,
            `#EXTINF:${SEGMENT_SECONDS.toFixed(3)},`, `day/segment/${name}/media.m4s?${segmentQuery}`);
        });
        lines.push("#EXT-X-ENDLIST");
        return ctx.route.fulfill({ contentType: "application/vnd.apple.mpegurl", body: `${lines.join("\n")}\n` }), true;
      }
      if (/^day\/segment\/[^/]+\/init\.mp4$/.test(kind)) return ctx.route.fulfill({ contentType: "video/mp4", body: init }), true;
      if (/^day\/segment\/[^/]+\/media\.m4s$/.test(kind)) {
        const offset = Number(url.searchParams.get("media_offset")) || 0;
        return ctx.route.fulfill({ contentType: "video/mp4", body: shiftFragment(media, Math.round(offset * timescale)) }), true;
      }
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
  return handler;
}

async function dismissTip(page) {
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
}

async function shootLive({ browser, origin, h, file }) {
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, { ...PHONE, handler: viewerSession });
  await page.goto(`${origin}/survng/`);
  await page.locator(".camera-tile").first().waitFor();
  await dismissTip(page);
  await page.waitForFunction(() => [...document.querySelectorAll(".camera-tile-poster")].every((image) => image.complete && image.naturalWidth > 0));
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { unhandled: unhandled(), errors };
}

async function shootTimeline({ browser, origin, h, file, incidents, media }) {
  const handler = timelineHandler(h, incidents, media);
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, { ...PHONE, handler });
  const paused = incidents.find((card) => card.id === PAUSE_INCIDENT);
  const at = paused.start_epoch + PAUSE_INTO_SECONDS;
  await page.goto(`${origin}/survng/timeline?camera=${CAMERA}&date=${h.DAY}&at=${at}`);
  await page.locator(".recording-hero-controls").waitFor();
  await dismissTip(page);
  // The rail keeps its default one-hour zoom (see PAUSE_INCIDENT).
  await page.locator(".event-rail-card").nth(2).waitFor();
  await page.waitForFunction(() => {
    const video = document.querySelector(".recording-hero-media video");
    return video && video.readyState >= 2 && !video.seeking && video.videoWidth > 0;
  });
  await page.waitForTimeout(1500);
  // The zoom/filter strip is wider than the phone. Swipe it just far enough,
  // as a user would, that it ends cleanly after "Vehicles": the whole zoom
  // group (with the selected 1h) and All, People and Vehicles are readable.
  const strip = page.locator(".event-rail-controls");
  const target = await strip.evaluate((element) => {
    const vehicles = [...element.querySelectorAll("button")].find((button) => button.textContent.trim() === "Vehicles");
    const motion = [...element.querySelectorAll("button")].find((button) => button.textContent.trim() === "Motion");
    const box = element.getBoundingClientRect();
    const gapMiddle = (vehicles.getBoundingClientRect().right + motion.getBoundingClientRect().left) / 2 - box.left + element.scrollLeft;
    return Math.max(0, Math.round(gapMiddle - element.clientWidth));
  });
  const box = await strip.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(target, 0);
  await page.waitForFunction((want) => Math.abs(document.querySelector(".event-rail-controls").scrollLeft - want) <= 1, target);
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
    const incidents = morningIncidents();
    const paused = incidents.find((card) => card.id === PAUSE_INCIDENT);
    // What the recording shows at the playhead: the incident's cover picture.
    const media = await encodeSegment(browser, h, dir, paused._subjects);
    const liveFile = join(dir, "live.png");
    const timelineFile = join(dir, "timeline.png");
    const live = await shootLive({ browser, origin, h, file: liveFile });
    const timeline = await shootTimeline({ browser, origin, h, file: timelineFile, incidents, media });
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
