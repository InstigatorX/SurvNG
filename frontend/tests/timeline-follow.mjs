// Zoom, pan and Follow on the full Timeline page (RecordingsPage), in
// Chromium: zooming and dragging the picture by hand, Follow framing the
// objects of an incident's stored tracks and moving with them, choosing one
// object, a manual gesture taking the view over, and Follow using the
// detector where no tracks are stored (only while playing, at a bounded
// rate, sharing the AI overlay's requests, and giving up when it fails).
// The page is tests/fixtures/timeline-interactions.jsx against mocked APIs;
// the incident, its tracks and the detector are answered here.
//   node tests/timeline-follow.mjs
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createReadStream, mkdirSync, mkdtempSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { chromium } from "playwright";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const temporary = mkdtempSync(join(tmpdir(), "timeline-follow-"));
const media = join(temporary, "media");
const date = "2026-09-09";
const dayStart = Date.parse(`${date}T00:00:00Z`) / 1000;
const noon = dayStart + 12 * 3600;
const cameras = ["gate", "yard"].map((id) => ({ id, name: id[0].toUpperCase() + id.slice(1), enabled: true, recording: true, sub_recording: true, online: true }));
// An incident at the gate: a person walks across a 1280 x 720 tracking frame
// while a car stays parked. The Timeline's own copy of it holds no tracks.
const INCIDENT = { start: noon + 30, end: noon + 50 };
const personAt = (epoch) => {
  const x = 100 + (epoch - INCIDENT.start) * 50;
  return [x, 300, x + 60, 480];
};
const sampleTimes = Array.from({ length: 41 }, (_, index) => INCIDENT.start + index * 0.5);
const incidentSummary = {
  id: 900, camera_id: "gate", start_epoch: INCIDENT.start, last_epoch: INCIDENT.end,
  created_at: new Date(INCIDENT.start * 1000).toISOString(), has_objects: true, labels: ["person"], snapshot_path: "available",
};
const incidentDetail = {
  ...incidentSummary,
  object_tracking: {
    state: "complete", frame_width: 1280, frame_height: 720, sample_fps: 2,
    tracks: [
      { track_id: 1, label: "person", box: { x1: 1100, y1: 300, x2: 1160, y2: 480 }, box_history: sampleTimes.map((time) => [time, ...personAt(time)]) },
      { track_id: 2, label: "car", box: { x1: 900, y1: 60, x2: 1180, y2: 220 }, box_history: sampleTimes.map((time) => [time, 900, 60, 1180, 220]) },
    ],
  },
};
const requests = { detail: 0, detector: [] };
let detectorFails = false;
let detectorRefuses = false;
let server;
let browser;

function json(res, payload) { res.setHeader("Content-Type", "application/json"); res.setHeader("Cache-Control", "no-store"); res.end(JSON.stringify(payload)); }
function serveFile(req, res, file) {
  const size = statSync(file).size;
  let start = 0; let end = size - 1;
  res.setHeader("Content-Type", ({ ".ts": "video/mp2t", ".jpg": "image/jpeg" })[extname(file)] || "application/octet-stream");
  res.setHeader("Accept-Ranges", "bytes");
  if (req.headers.range) {
    const match = /^bytes=(\d*)-(\d*)$/.exec(req.headers.range);
    start = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
    if (match[1] && match[2]) end = Math.min(end, Number(match[2]));
    res.statusCode = 206; res.setHeader("Content-Range", `bytes ${start}-${end}/${size}`);
  }
  res.setHeader("Content-Length", end - start + 1);
  if (req.method === "HEAD") res.end();
  else createReadStream(file, { start, end }).on("error", () => res.destroy()).pipe(res);
}
function rows(start, end) {
  return Array.from({ length: Math.ceil((end - start) / 10) }, (_, i) => ({
    start_epoch: start + i * 10, end_epoch: Math.min(end, start + (i + 1) * 10),
    duration_seconds: 10, media_start: i * 10, media_end: (i + 1) * 10,
    path: `/fixture/${start + i * 10}.mp4`, name: `${start + i * 10}.mp4`, size_bytes: 10000,
  }));
}

const settle = (page, ms = 150) => page.waitForTimeout(ms);

try {
  mkdirSync(media);
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=12:d=30", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "12", "-sc_threshold", "0", "-f", "hls", "-hls_time", "10", "-hls_playlist_type", "vod", "-hls_segment_filename", join(media, "%d.ts"), join(media, "index.m3u8")]);
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", ["-hide_banner", "-loglevel", "error", "-i", join(media, "0.ts"), "-frames:v", "1", join(media, "preview.jpg")]);
  server = await createServer({ root, configFile: false, logLevel: "error", cacheDir: join(temporary, "vite"), server: { host: "127.0.0.1", port: 0 }, plugins: [{ name: "follow-fixture", configureServer(vite) {
    vite.middlewares.use((req, res, next) => {
      const url = new URL(req.url, "http://localhost");
      const path = url.pathname;
      if (path === "/" || path === "/timeline") {
        res.setHeader("Content-Type", "text/html"); res.end('<!doctype html><html data-theme="dark"><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Follow fixture</title></head><body><div id="root"></div><script type="module" src="/tests/fixtures/timeline-interactions.jsx"></script></body></html>'); return;
      }
      if (path === "/api/events/stream") { res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" }); res.write(": fixture\n\n"); req.on("close", () => res.end()); return; }
      if (path === "/api/cameras") { json(res, cameras); return; }
      if (path === "/api/config") { json(res, { cameras, detector: { tracking: { camera_transition_routes: [] } } }); return; }
      if (path === "/api/semantic-search/status") { json(res, { enabled: false, ready: false }); return; }
      if (path === "/api/exports") { json(res, { exports: [] }); return; }
      if (path === "/api/system/status") { json(res, {}); return; }
      if (path === "/api/incidents/by-event/900") { requests.detail += 1; json(res, incidentDetail); return; }
      if (path === "/api/detector/frame" && req.method === "POST") {
        // The detector sees a person further right in each frame it is sent
        // (by more than their own width, as at Follow's few answers a
        // second), and a car that does not move.
        req.resume();
        req.on("end", () => {
          const count = requests.detector.length;
          requests.detector.push({ at: Date.now(), confidence: url.searchParams.get("confidence") });
          if (detectorRefuses) { res.writeHead(403); res.end("{}"); return; }
          if (detectorFails) { res.writeHead(503); res.end("{}"); return; }
          const x = 80 + (count % 9) * 90;
          json(res, { width: 960, height: 540, elapsed_ms: 4, detect_ms: 4, objects: [
            { label: "person", confidence: 0.91, box: { x1: x, y1: 250, x2: x + 50, y2: 400 } },
            { label: "car", confidence: 0.88, box: { x1: 60, y1: 40, x2: 300, y2: 170 } },
          ] });
        });
        return;
      }
      if (/^\/api\/events\/\d+\//.test(path)) { serveFile(req, res, join(media, "preview.jpg")); return; }
      const recording = /^\/api\/cameras\/([^/]+)\/recordings\/(.+)$/.exec(path);
      if (recording) {
        const [, camera, kind] = recording;
        const start = Number(url.searchParams.get("start_epoch"));
        const end = Number(url.searchParams.get("end_epoch"));
        if (kind === "day") { json(res, { available_sources: ["main", "live"], availability: [{ start_epoch: start + 6 * 3600, end_epoch: start + 22 * 3600 }], incidents: camera === "gate" ? [incidentSummary] : [] }); return; }
        if (kind === "window") { json(res, { start_epoch: start, end_epoch: end, recordings: rows(start, end) }); return; }
        if (kind === "updates") { json(res, { availability: [], incidents: [] }); return; }
        if (kind === "day.m3u8") {
          const lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10", "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"];
          for (let i = 0; i < Math.ceil((end - start) / 10); i++) { if (i && i % 3 === 0) lines.push("#EXT-X-DISCONTINUITY"); lines.push("#EXTINF:10.000,", `/follow-media/${i % 3}.ts?window=${start}&part=${i}`); }
          lines.push("#EXT-X-ENDLIST"); res.setHeader("Content-Type", "application/vnd.apple.mpegurl"); res.end(lines.join("\n") + "\n"); return;
        }
        if (kind === "preview.jpg") { serveFile(req, res, join(media, "preview.jpg")); return; }
      }
      if (/^\/follow-media\/[012]\.ts$/.test(path)) { serveFile(req, res, join(media, path.split("/").at(-1))); return; }
      if (path.startsWith("/api/")) { res.writeHead(404); res.end(`Unmocked fixture API: ${path}`); return; }
      next();
    });
  } }] });
  await server.listen();
  browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  await run();
  console.log("Timeline follow checks passed");
} finally {
  await browser?.close();
  await server?.close();
  rmSync(temporary, { recursive: true, force: true });
}

async function open(at, { viewport = { width: 1440, height: 1000 } } = {}) {
  const page = await browser.newPage({ viewport });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.errors = errors;
  await page.goto(`${server.resolvedUrls.local[0]}timeline?camera=gate&date=${date}&at=${at}&source=main`);
  await page.waitForFunction(() => {
    const state = window.timelineFixture?.snapshot();
    return state?.readyState >= 2 && !state.seeking && Number.isFinite(state.playhead);
  });
  const hud = page.locator(".recording-hero-controls");
  const playing = await page.waitForFunction(() => !window.timelineFixture.snapshot().paused, null, { timeout: 1500 }).then(() => true, () => false);
  if (playing) await hud.getByRole("button", { name: "Pause", exact: true }).click();
  await page.waitForFunction(() => window.timelineFixture.snapshot().paused);
  page.hud = hud;
  page.follow = hud.locator(".timeline-hud-follow");
  page.read = () => page.evaluate(() => window.timelineFixture.snapshot());
  // The view on show: its zoom, and where the picture's frame points are on
  // screen (as fractions of the player), read from the transformed video.
  page.view = () => page.evaluate(() => {
    const stage = document.querySelector(".recording-hero-media");
    const video = stage.querySelector(":scope > video");
    const box = stage.getBoundingClientRect();
    const drawn = video.getBoundingClientRect();
    const scale = drawn.width / box.width;
    const fit = Math.min(box.width / video.videoWidth, box.height / video.videoHeight);
    const width = video.videoWidth * fit * scale;
    const height = video.videoHeight * fit * scale;
    const left = drawn.left + (drawn.width - width) / 2 - box.left;
    const top = drawn.top + (drawn.height - height) / 2 - box.top;
    return {
      zoomed: stage.dataset.viewZoomed === "true", scale,
      // The frame point at the player's centre.
      cx: (box.width / 2 - left) / width, cy: (box.height / 2 - top) / height,
      stage: { left: box.left, top: box.top, width: box.width, height: box.height },
      picture: { left, top, width, height },
    };
  });
  // Where a frame point is on the page, for a click.
  page.pointOf = async (x, y) => {
    const view = await page.view();
    return { x: view.stage.left + view.picture.left + x * view.picture.width, y: view.stage.top + view.picture.top + y * view.picture.height };
  };
  page.status = () => page.follow.getAttribute("data-follow-status");
  page.settled = async () => {
    // The view has stopped moving.
    let last = await page.view();
    for (let tries = 0; tries < 40; tries += 1) {
      await settle(page, 120);
      const next = await page.view();
      if (Math.abs(next.scale - last.scale) < 0.002 && Math.abs(next.cx - last.cx) < 0.001 && Math.abs(next.cy - last.cy) < 0.001) return next;
      last = next;
    }
    throw new Error(`the view did not settle: ${JSON.stringify(last)}`);
  };
  return page;
}

async function run() {
  // By hand: wheel to zoom about the cursor, drag to move, double-click for
  // the whole picture. Follow is off, so nothing is asked of the server.
  {
    const page = await open(noon + 5);
    let view = await page.view();
    assert.equal(view.zoomed, false, "the whole picture to begin with");
    assert.equal(await page.hud.locator(".timeline-hud-reset-view").count(), 0);
    const cursor = await page.pointOf(0.75, 0.3);
    await page.mouse.move(cursor.x, cursor.y);
    await page.mouse.wheel(0, 300);
    assert.equal((await page.view()).zoomed, false, "scrolling down on the whole picture does not zoom");
    await page.mouse.wheel(0, -400);
    await page.mouse.wheel(0, -400);
    view = await page.view();
    assert.ok(view.zoomed && view.scale > 1.4, `the wheel zooms in (${view.scale})`);
    const under = await page.pointOf(0.75, 0.3);
    assert.ok(Math.abs(under.x - cursor.x) < 2, "the point under the cursor stays under it");
    // This player is taller than the picture, which stays centred that way
    // until it is zoomed past the player's height; from there on the point
    // under the cursor holds both ways.
    await page.mouse.wheel(0, -400);
    const frameUnder = async () => {
      const { stage, picture } = await page.view();
      return { x: (cursor.x - stage.left - picture.left) / picture.width, y: (cursor.y - stage.top - picture.top) / picture.height };
    };
    const held = await frameUnder();
    await page.mouse.wheel(0, -300);
    const still = await frameUnder();
    assert.ok(Math.abs(still.x - held.x) < 0.002 && Math.abs(still.y - held.y) < 0.002, `zooming holds the point under the cursor (${JSON.stringify([held, still])})`);
    view = await page.view();
    assert.ok(view.scale > 2, `and zooms further (${view.scale})`);
    assert.equal(await page.hud.locator(".timeline-hud-reset-view").count(), 1, "a zoomed picture offers the whole picture back");
    // Drag left: more of the right comes into view.
    await page.mouse.down();
    await page.mouse.move(cursor.x - 120, cursor.y + 40, { steps: 6 });
    await page.mouse.up();
    const dragged = await page.view();
    assert.ok(dragged.cx > view.cx + 0.02, `a drag left shows more of the right (${view.cx} to ${dragged.cx})`);
    assert.ok(Math.abs(dragged.scale - view.scale) < 0.001, "a drag does not zoom");
    // It cannot be dragged past its edge.
    await page.mouse.down();
    await page.mouse.move(cursor.x - 5000, cursor.y, { steps: 4 });
    await page.mouse.up();
    const edge = await page.view();
    assert.ok(Math.abs(edge.picture.left + edge.picture.width - edge.stage.width) < 1.5, "the picture's edge stops at the player's edge");
    // The view survives a change of stream: it is the same picture.
    const mainSrc = (await page.read()).src;
    await page.hud.getByRole("button", { name: "Sub", exact: true }).click();
    await page.waitForFunction((from) => {
      const state = window.timelineFixture.snapshot();
      return state.src && state.src !== from && state.readyState >= 2 && !state.seeking;
    }, mainSrc);
    assert.ok(Math.abs((await page.view()).scale - edge.scale) < 0.001, "Main to Sub keeps the view");
    await page.mouse.dblclick(cursor.x, cursor.y);
    assert.equal((await page.view()).zoomed, false, "a double-click shows the whole picture");
    await page.mouse.wheel(0, -400);
    await page.hud.locator(".timeline-hud-reset-view").click();
    assert.equal((await page.view()).zoomed, false, "and so does the control");
    assert.equal(requests.detail + requests.detector.length, 0, "zooming by hand asks nothing of the server");
    // Another camera starts with the whole picture. (The pointer is still
    // where the control was, over the HUD; move it back onto the picture.)
    await page.mouse.move(cursor.x, cursor.y);
    await page.mouse.wheel(0, -400);
    assert.equal((await page.view()).zoomed, true);
    await page.evaluate(() => { history.pushState({}, "", location.href.replace("camera=gate", "camera=yard")); window.dispatchEvent(new PopStateEvent("popstate")); });
    await page.waitForFunction(() => document.querySelector(".recording-hero-media")?.dataset.viewZoomed !== "true");
    assert.deepEqual(page.errors, []);
    await page.close();
  }

  // Follow, where the incident's tracks are stored: the view frames the
  // person and moves with them; the car that never moved is left out.
  {
    const page = await open(noon + 34);
    const at = (await page.read()).playhead;
    assert.equal(await page.follow.getAttribute("aria-pressed"), "false");
    const shade = () => page.follow.evaluate((button) => getComputedStyle(button).backgroundColor);
    const off = await shade();
    await page.follow.click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "tracks");
    assert.equal(await page.follow.getAttribute("aria-pressed"), "true");
    assert.equal(await shade(), "rgb(31, 95, 191)", "Follow is filled while it is on");
    assert.notEqual(off, "rgb(31, 95, 191)", "and not while it is off");
    assert.equal(requests.detail, 1, "the incident's tracks are asked for once");
    let view = await page.settled();
    const person = personAt(at);
    const personX = (person[0] + person[2]) / 2 / 1280;
    if (process.env.FOLLOW_SCREENSHOTS) await page.hud.screenshot({ path: join(process.env.FOLLOW_SCREENSHOTS, "follow-on.png") });
    assert.ok(view.zoomed && view.scale > 1.8, `Follow zooms in on the person (${view.scale})`);
    assert.ok(Math.abs(view.cx - personX) < 0.06, `the person is at the centre (${view.cx}, person ${personX})`);
    assert.ok(Math.abs(view.cy - 390 / 720) < 0.06, `the person is at the centre (${view.cy})`);
    // Paused, the detector is not asked: the tracks say what is here.
    assert.equal(requests.detector.length, 0);

    // A sideways scroll over the picture is not a zoom: Follow stays on.
    const over = await page.pointOf(personX, 390 / 720);
    await page.mouse.move(over.x, over.y);
    await page.mouse.wheel(60, 0);
    await settle(page, 200);
    assert.equal(await page.follow.getAttribute("aria-pressed"), "true", "a sideways scroll leaves Follow on");
    // A resized player still holds the person at its centre.
    await page.setViewportSize({ width: 1100, height: 760 });
    await settle(page, 400);
    const resized = await page.settled();
    assert.ok(Math.abs(resized.cx - personX) < 0.06 && Math.abs(resized.cy - 390 / 720) < 0.06, `a resize keeps the person centred (${resized.cx}, ${resized.cy})`);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await settle(page, 400);
    view = await page.settled();

    // A click on the person follows them alone; a click on nothing, everyone.
    const onPerson = await page.pointOf(personX, 390 / 720);
    await page.mouse.click(onPerson.x, onPerson.y);
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow").textContent.includes("person"));
    const empty = await page.pointOf(view.cx, view.cy + 0.45 / view.scale);
    await page.mouse.click(empty.x, empty.y);
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow").textContent.trim() === "Follow");

    // Playing, the view moves right with the person.
    await page.hud.getByRole("button", { name: "Play", exact: true }).click();
    await page.waitForFunction((from) => window.timelineFixture.snapshot().playhead > from + 3, at, { timeout: 15000 });
    const later = await page.view();
    const now = (await page.read()).playhead;
    const laterX = (personAt(now)[0] + personAt(now)[2]) / 2 / 1280;
    assert.ok(later.cx > view.cx + 0.08, `the view moved with the person (${view.cx} to ${later.cx})`);
    assert.ok(Math.abs(later.cx - laterX) < 0.1, `and still holds them (${later.cx}, person ${laterX})`);
    assert.equal(requests.detector.length, 0, "the detector is not asked while stored tracks cover the footage");
    assert.equal(requests.detail, 1, "the tracks are not asked for again as playback goes on");
    await page.hud.getByRole("button", { name: "Pause", exact: true }).click();

    // A gesture takes the view over: Follow goes off and the view stays.
    const centre = await page.pointOf(later.cx, later.cy);
    await page.mouse.move(centre.x, centre.y);
    await page.mouse.wheel(0, -200);
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow").getAttribute("aria-pressed") === "false");
    await settle(page, 300);
    assert.equal(await shade(), off, "Follow looks off again once a gesture has turned it off");
    view = await page.view();
    assert.ok(view.zoomed && view.scale > later.scale, "the view the person made is kept");
    // Follow again, then off by its control: the whole picture.
    await page.follow.click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "tracks");
    await page.settled();
    await page.follow.click();
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed !== "true");
    assert.equal(await page.status(), "off");
    assert.deepEqual(page.errors, []);
    await page.close();
  }

  // Follow, where nothing is stored: the detector is asked, only while the
  // recording plays and no faster than Follow allows.
  {
    requests.detector.length = 0;
    const page = await open(noon + 200);
    await page.follow.click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "waiting");
    await settle(page, 900);
    assert.equal(requests.detector.length, 0, "a paused recording is not sent to the detector");
    assert.equal((await page.view()).zoomed, false);
    await page.hud.getByRole("button", { name: "Play", exact: true }).click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "detection");
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed === "true", null, { timeout: 8000 });
    const first = requests.detector.length;
    const started = Date.now();
    await settle(page, 2000);
    const sent = requests.detector.filter((request) => request.at >= started && request.at <= started + 2000).length;
    // No more often than every 400 ms (six in 2 s, and one for a late
    // timer); how few depends on the machine.
    assert.ok(sent >= 1 && sent <= 7, `the detector is asked at a bounded rate (${sent} in 2 s)`);
    assert.ok(first >= 2, "the person is followed once seen to move");
    assert.ok(requests.detector.every((request) => request.confidence === "0.45"));
    const view = await page.view();
    assert.ok(view.scale > 1.5, `Follow zooms in on what the detector finds (${view.scale})`);
    assert.ok(view.cy > 0.5, `on the person, not the parked car (${view.cy})`);

    // With the AI overlay on, its detections are used: one stream of requests.
    const beforeOverlay = requests.detector.length;
    const ai = page.hud.getByRole("button", { name: "AI", exact: true });
    const aiShade = () => ai.evaluate((button) => getComputedStyle(button).backgroundColor);
    assert.notEqual(await aiShade(), "rgb(31, 95, 191)", "AI is not filled while it is off");
    await ai.click();
    assert.equal(await ai.getAttribute("aria-pressed"), "true");
    assert.equal(await aiShade(), "rgb(31, 95, 191)", "AI is filled while it is on, like Follow");
    // From the overlay's first request on, every request is the overlay's.
    const firstOverlay = async () => requests.detector.findIndex((request, index) => index >= beforeOverlay && request.confidence === "0.35");
    for (let tries = 0; tries < 80 && (await firstOverlay()) < 0; tries += 1) await settle(page, 100);
    const shared = await firstOverlay();
    assert.ok(shared >= 0, "the AI overlay asks the detector");
    // (However slow the machine: wait for the overlay's next requests.)
    for (let tries = 0; tries < 100 && requests.detector.length - shared < 3; tries += 1) await settle(page, 100);
    const overlay = requests.detector.slice(shared);
    assert.ok(overlay.length >= 3, "the AI overlay goes on asking");
    assert.ok(overlay.every((request) => request.confidence === "0.35"), "and Follow asks nothing of its own meanwhile");
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "detection", null, { timeout: 10000 });
    assert.equal((await page.view()).zoomed, true, "Follow goes on from what the overlay finds");

    // Paused with the overlay on, the requests stop and the view holds.
    await page.hud.getByRole("button", { name: "Pause", exact: true }).click();
    await page.waitForFunction(() => window.timelineFixture.snapshot().paused);
    await settle(page, 700);
    let paused = requests.detector.length;
    await settle(page, 2000);
    assert.equal(requests.detector.length, paused, "pausing stops the overlay's requests");
    assert.equal((await page.view()).zoomed, true, "a pause holds the view with the overlay on");
    await page.hud.getByRole("button", { name: "AI", exact: true }).click();

    // And without it: play until Follow holds the person again, then pause.
    await page.hud.getByRole("button", { name: "Play", exact: true }).click();
    const own = requests.detector.length;
    for (let tries = 0; tries < 80 && requests.detector.slice(own).filter((request) => request.confidence === "0.45").length < 3; tries += 1) await settle(page, 100);
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed === "true", null, { timeout: 8000 });
    await page.hud.getByRole("button", { name: "Pause", exact: true }).click();
    await page.waitForFunction(() => window.timelineFixture.snapshot().paused);
    await settle(page, 700);
    paused = requests.detector.length;
    await settle(page, 2000);
    assert.equal(requests.detector.length, paused, "pausing stops the requests");
    assert.equal((await page.view()).zoomed, true, "a pause holds the view");

    // A detector that fails is left alone, and Follow says so.
    detectorFails = true;
    await page.hud.getByRole("button", { name: "Play", exact: true }).click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "unavailable", null, { timeout: 8000 });
    const failed = requests.detector.length;
    await settle(page, 1500);
    assert.equal(requests.detector.length, failed, "a failing detector is not asked again at once");
    assert.ok((await page.follow.getAttribute("title")).includes("could not be used"));
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed !== "true", null, { timeout: 8000 });
    detectorFails = false;
    assert.deepEqual(page.errors, []);
    await page.close();
  }

  // With the AI overlay doing the asking, a detector that stops answering is
  // noticed: Follow lets go of what it last saw, and says so.
  {
    const page = await open(noon + 200);
    await page.hud.getByRole("button", { name: "AI", exact: true }).click();
    await page.follow.click();
    await page.hud.getByRole("button", { name: "Play", exact: true }).click();
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed === "true", null, { timeout: 10000 });
    detectorFails = true;
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "unavailable", null, { timeout: 10000 });
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed !== "true", null, { timeout: 10000 });
    detectorFails = false;
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "detection", null, { timeout: 10000 });
    assert.deepEqual(page.errors, []);
    await page.close();
  }

  // An account that may not use the detector is refused once, and told so;
  // it still follows stored tracks.
  {
    requests.detector.length = 0;
    detectorRefuses = true;
    const page = await open(noon + 200);
    await page.follow.click();
    await page.hud.getByRole("button", { name: "Play", exact: true }).click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "denied", null, { timeout: 8000 });
    await settle(page, 1500);
    assert.equal(requests.detector.length, 1, "a refused account does not ask again");
    assert.ok((await page.follow.getAttribute("title")).includes("administrator"));
    // Taken to the incident, it follows the stored tracks there.
    await page.hud.getByRole("button", { name: "Previous event", exact: true }).click();
    await page.waitForFunction(() => document.querySelector(".timeline-hud-follow")?.dataset.followStatus === "tracks", null, { timeout: 15000 });
    await page.waitForFunction(() => document.querySelector(".recording-hero-media").dataset.viewZoomed === "true", null, { timeout: 8000 });
    assert.equal(requests.detector.length, 1, "still without asking the detector");
    detectorRefuses = false;
    assert.deepEqual(page.errors, []);
    await page.close();
  }

  // A phone: pinch to zoom, one finger to move the zoomed picture.
  {
    const page = await open(noon + 5, { viewport: { width: 390, height: 844 } });
    const client = await page.context().newCDPSession(page);
    const middle = await page.pointOf(0.5, 0.5);
    const touch = (type, points) => client.send("Input.dispatchTouchEvent", { type, touchPoints: points.map(([x, y], id) => ({ x, y, id })) });
    await touch("touchStart", [[middle.x - 20, middle.y], [middle.x + 20, middle.y]]);
    await touch("touchMove", [[middle.x - 50, middle.y], [middle.x + 50, middle.y]]);
    await touch("touchMove", [[middle.x - 80, middle.y], [middle.x + 80, middle.y]]);
    await touch("touchEnd", []);
    let view = await page.view();
    assert.ok(view.zoomed && view.scale > 3, `a pinch zooms in (${view.scale})`);
    await touch("touchStart", [[middle.x, middle.y]]);
    await touch("touchMove", [[middle.x - 30, middle.y]]);
    await touch("touchMove", [[middle.x - 60, middle.y]]);
    await touch("touchEnd", []);
    const moved = await page.view();
    assert.ok(moved.cx > view.cx + 0.02, `one finger moves the zoomed picture (${view.cx} to ${moved.cx})`);
    assert.deepEqual(page.errors, []);
    await page.close();
  }
}
