import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createReadStream, existsSync, mkdirSync, mkdtempSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { chromium, webkit } from "playwright";

// TIMELINE_INTERACTIONS_SERVE=1 keeps the actual page available to Safari/iAB.
// TIMELINE_INTERACTIONS_BROWSER=webkit selects Playwright's native HLS engine.
const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const temporary = mkdtempSync(join(tmpdir(), "timeline-interactions-"));
const media = join(temporary, "media");
const requests = [];
const date = "2026-09-09";
const dayStart = Date.parse(`${date}T00:00:00Z`) / 1000;
const cameras = ["gate", "yard", "driveway"].map((id) => ({ id, name: id[0].toUpperCase() + id.slice(1), enabled: true, recording: true, sub_recording: true, online: true }));
let server;
let browser;
const streams = new Set();
function json(res, payload) { res.setHeader("Content-Type", "application/json"); res.setHeader("Cache-Control", "no-store"); res.end(JSON.stringify(payload)); }
function serveFile(req, res, file) {
  const size = statSync(file).size;
  let start = 0; let end = size - 1;
  res.setHeader("Content-Type", ({ ".ts": "video/mp2t", ".mp4": "video/mp4", ".jpg": "image/jpeg" })[extname(file)] || "application/octet-stream");
  res.setHeader("Accept-Ranges", "bytes");
  if (req.headers.range) {
    const match = /^bytes=(\d*)-(\d*)$/.exec(req.headers.range);
    if (!match || (!match[1] && !match[2])) { res.writeHead(416); res.end(); return; }
    start = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
    if (match[1] && match[2]) end = Math.min(end, Number(match[2]));
    if (start > end || start >= size) { res.writeHead(416, { "Content-Range": `bytes */${size}` }); res.end(); return; }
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
try {
  mkdirSync(media);
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=12:d=30", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "120", "-sc_threshold", "0", "-f", "hls", "-hls_time", "10", "-hls_playlist_type", "vod", "-hls_segment_filename", join(media, "%d.ts"), join(media, "index.m3u8")]);
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", ["-hide_banner", "-loglevel", "error", "-i", join(media, "0.ts"), "-c", "copy", "-movflags", "+faststart", join(media, "segment.mp4")]);
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", ["-hide_banner", "-loglevel", "error",
    "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=10:d=2",
    "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
    "-vf", "setpts=PTS+0.2/TB", "-fps_mode", "passthrough", "-c:v", "libx264",
    "-threads", "1", "-bf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", join(media, "tail.mp4")]);
  execFileSync(process.env.FFMPEG_PATH || "ffmpeg", ["-hide_banner", "-loglevel", "error", "-i", join(media, "0.ts"), "-frames:v", "1", join(media, "preview.jpg")]);
  server = await createServer({ root, configFile: false, logLevel: "error", cacheDir: join(temporary, "vite"), server: { host: "127.0.0.1", port: Number(process.env.TIMELINE_INTERACTIONS_PORT) || 0 }, plugins: [{ name: "full-timeline-fixture", configureServer(vite) {
    vite.middlewares.use((req, res, next) => {
      const url = new URL(req.url, "http://localhost");
      const path = url.pathname;
      if (path === "/" || path === "/timeline") {
        res.setHeader("Content-Type", "text/html"); res.end('<!doctype html><html data-theme="dark"><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Full Timeline interaction fixture</title></head><body><div id="root"></div><script type="module" src="/tests/fixtures/timeline-interactions.jsx"></script></body></html>'); return;
      }
      if (path === "/timeline-interactions-requests.json") { json(res, requests); return; }
      if (path.startsWith("/api/") || path.startsWith("/timeline-interactions-media/")) requests.push({ id: requests.length + 1, path, query: url.search, method: req.method, range: req.headers.range || "", at: Date.now() });
      if (path === "/api/events/stream") { res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" }); res.write(': fixture connected\n\n'); streams.add(res); req.on("close", () => streams.delete(res)); return; }
      if (path === "/api/cameras") { json(res, cameras); return; }
      if (path === "/api/config") { json(res, { cameras, detector: { tracking: { camera_transition_routes: [{ from_camera: "gate", to_camera: "yard", bidirectional: true }] } } }); return; }
      if (path === "/api/semantic-search/status") { json(res, { enabled: false, ready: false }); return; }
      if (path === "/api/exports") { json(res, { exports: [] }); return; }
      if (path === "/api/system/status") { json(res, {}); return; }
      const recording = /^\/api\/cameras\/([^/]+)\/recordings\/(.+)$/.exec(path);
      if (recording) {
        const kind = recording[2];
        const start = Number(url.searchParams.get("start_epoch"));
        const end = Number(url.searchParams.get("end_epoch"));
        if (kind === "day") { json(res, { available_sources: ["main", "live"], availability: [{ start_epoch: start + 6 * 3600, end_epoch: start + 22 * 3600 }], incidents: [] }); return; }
        if (kind === "window") { json(res, { start_epoch: start, end_epoch: end, recordings: rows(start, end) }); return; }
        if (kind === "updates") { json(res, { availability: [], incidents: [] }); return; }
        if (kind === "day.m3u8") {
          const lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10", "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"];
          for (let i = 0; i < Math.ceil((end - start) / 10); i++) { if (i && i % 3 === 0) lines.push("#EXT-X-DISCONTINUITY"); lines.push("#EXTINF:10.000,", `/timeline-interactions-media/${i % 3}.ts?window=${start}&part=${i}`); }
          lines.push("#EXT-X-ENDLIST"); res.setHeader("Content-Type", "application/vnd.apple.mpegurl"); res.end(lines.join("\n") + "\n"); return;
        }
        if (kind === "segment.mp4") { serveFile(req, res, join(media, "segment.mp4")); return; }
        if (kind === "preview.jpg") { serveFile(req, res, join(media, "preview.jpg")); return; }
      }
      if (/^\/timeline-interactions-media\/([012]\.ts|tail\.mp4)$/.test(path)) { serveFile(req, res, join(media, path.split("/").at(-1))); return; }
      if (path.startsWith("/api/")) { res.writeHead(404); res.end(`Unmocked fixture API: ${path}`); return; }
      next();
    });
  } }] });
  await server.listen();
  const url = `${server.resolvedUrls.local[0]}timeline?camera=gate&date=${date}&at=${dayStart + 12 * 3600 + 5}&source=main`;
  console.log(`Full RecordingsPage fixture: ${url}\nDiagnostics: ${server.resolvedUrls.local[0]}timeline-interactions-requests.json`);
  if (process.env.TIMELINE_INTERACTIONS_SERVE === "1") {
    await new Promise(done => { process.once("SIGINT", done); process.once("SIGTERM", done); });
  } else {
    const engine = process.env.TIMELINE_INTERACTIONS_BROWSER || "chromium";
    const macChrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
    browser = engine === "webkit" ? await webkit.launch() : await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || (existsSync(macChrome) ? macChrome : undefined), headless: true });
    await runArchiveReplayCheck(browser, url);
    await runAvailabilityPlaybackCheck(browser, url);
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(url);
    await page.waitForFunction(() => window.timelineFixture?.snapshot().readyState >= 2);
    // The speed list's height, and that of a button in its HUD row.
    const speedListHeights = (target) => target.evaluate(() => {
      const hud = document.querySelector(".recording-hero-controls");
      const height = (node) => Math.round(node.getBoundingClientRect().height * 10) / 10;
      return [height(hud.querySelector(".timeline-hud-rate select")), height(hud.querySelector(".timeline-hud-follow"))];
    });
    assert.equal(...(await speedListHeights(page)), "on a phone the speed list is as tall as the buttons beside it");
    // The page keeps a phone's own overscroll (pull to refresh).
    const pageOverscroll = (target) => target.evaluate(() => getComputedStyle(document.documentElement).overscrollBehaviorY);
    assert.equal(await pageOverscroll(page), "auto");
    if (process.env.TIMELINE_INTERACTIONS_SCREENSHOT) await page.screenshot({ path: process.env.TIMELINE_INTERACTIONS_SCREENSHOT });
    await runInteractions(page, url, engine);
    assert.deepEqual(errors, [], "full mobile page must not raise JavaScript errors");
    const desktop = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    await desktop.goto(url);
    await desktop.waitForFunction(() => window.timelineFixture?.snapshot().readyState >= 2);
    // Wider screens also switch camera from the companion strip beside the hero.
    await desktop.getByRole("button", { name: "Show Yard recording at the current time", exact: true }).click();
    await desktop.waitForFunction(() => window.timelineFixture.snapshot().context?.camera_id === "yard");
    // The playback speed list is a real target in the HUD (the HUD passes
    // clicks through to the picture everywhere but on its controls), and the
    // speed chosen there reaches the video.
    const speed = desktop.locator(".recording-hero-controls .timeline-hud-rate select");
    assert.equal(await speed.evaluate((select) => {
      const box = select.getBoundingClientRect();
      return document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2) === select;
    }), true, "a click on the speed list lands on it, not on the video behind");
    assert.equal(...(await speedListHeights(desktop)), "the speed list is as tall as the buttons beside it");
    // With a mouse, a wheel where nothing scrolls does not drag the page
    // (an app-wide rule): the workspace fills the window and the page does
    // not overscroll.
    assert.deepEqual(await desktop.evaluate(() => [document.scrollingElement.scrollHeight - document.scrollingElement.clientHeight, getComputedStyle(document.documentElement).overscrollBehaviorY]), [0, "none"]);
    await speed.selectOption("2");
    await desktop.waitForFunction(() => window.timelineFixture.video().playbackRate === 2 && new URL(location.href).searchParams.get("speed") === "2");
    await speed.selectOption("1");
    await desktop.waitForFunction(() => window.timelineFixture.video().playbackRate === 1);
    // The Event Rail carries day navigation, above its event filter, and the
    // zoom; the player HUD no longer repeats the day.
    const dayNav = desktop.locator(".event-rail-controls .event-rail-day");
    assert.equal(await desktop.locator(".recording-hero-controls .timeline-hud-day").count(), 0);
    assert.equal(await dayNav.evaluate((nav) => {
      const filters = nav.parentElement.querySelector(".event-rail-filters");
      return nav.getBoundingClientRect().bottom <= filters.getBoundingClientRect().top;
    }), true, "day navigation is above the event filter");
    await dayNav.locator(".recordings-v2-date-toggle").click();
    const calendar = desktop.getByRole("dialog", { name: "Choose recording day" });
    // (The calendar is placed a frame or two after it appears.)
    await calendar.waitFor();
    await desktop.waitForFunction(() => {
      const toggle = document.querySelector(".event-rail-day .recordings-v2-date-toggle").getBoundingClientRect();
      const box = document.querySelector(".recordings-v2-date-calendar").getBoundingClientRect();
      return box.top >= toggle.bottom && box.bottom <= window.innerHeight && box.left >= 0 && box.right <= window.innerWidth;
    }, null, { timeout: 5000 }).catch(() => { throw new Error("the calendar opens below the date, on screen, not over it"); });
    await calendar.getByRole("button", { name: "8", exact: true }).click();
    await desktop.waitForFunction(() => new URL(location.href).searchParams.get("date") === "2026-09-08");
    await dayNav.getByRole("button", { name: "Next day", exact: true }).click();
    await desktop.waitForFunction(() => new URL(location.href).searchParams.get("date") === "2026-09-09");
    await dayNav.getByRole("button", { name: "Previous day", exact: true }).click();
    await desktop.waitForFunction(() => new URL(location.href).searchParams.get("date") === "2026-09-08");
    // Catch up keeps it above its filter too; Cameras has no filter, so its
    // player HUD carries the day instead.
    await desktop.getByRole("group", { name: "Timeline view" }).getByRole("button", { name: "Catch up", exact: true }).click();
    await desktop.locator(".catchup-story .event-rail-day").waitFor();
    await desktop.getByRole("group", { name: "Timeline view" }).getByRole("button", { name: "Cameras", exact: true }).click();
    await desktop.locator(".recording-hero-controls .timeline-hud-day").waitFor();
    assert.equal(await desktop.locator(".event-rail-day").count(), 0);
    await desktop.getByRole("group", { name: "Timeline view" }).getByRole("button", { name: "Timeline", exact: true }).click();
    await dayNav.waitFor();
    await desktop.getByRole("group", { name: "Rail zoom" }).getByRole("button", { name: "6h", exact: true }).click();
    await desktop.waitForFunction(() => window.timelineFixture.snapshot().railSpan === "6h" && new URL(location.href).searchParams.get("rail") === "360");
    console.log("Full Timeline interaction checks passed");
  }
} finally {
  await browser?.close();
  for (const response of streams) response.end();
  await server?.close();
  rmSync(temporary, { recursive: true, force: true });
}

async function runArchiveReplayCheck(browser, url) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  await page.clock.setFixedTime(new Date((dayStart + 36 * 3600) * 1000));
  const start = Number(new URL(url).searchParams.get("at"));
  const range = { start_epoch: start, end_epoch: start + 2 };
  await page.route("**/recordings/day?**", route => route.fulfill({ json: {
    available_sources: ["main"], availability: [range], incidents: [],
  } }));
  await page.route("**/recordings/window?**", route => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: {
      start_epoch: Number(query.get("start_epoch")), end_epoch: Number(query.get("end_epoch")),
      recordings: [{ ...range, duration_seconds: 2, video_lead_seconds: .2 }],
    } });
  });
  await page.route("**/recordings/segment.mp4?**", route => route.continue({
    url: new URL("/timeline-interactions-media/tail.mp4", route.request().url()).href,
  }));
  await page.goto(url + "&transport=original");
  const video = page.locator(".recording-hero-media video.active");
  await video.waitFor();
  const play = page.locator(".recording-hero-controls").getByRole("button", { name: "Play", exact: true });
  await play.click();
  await page.waitForFunction(() => {
    const video = document.querySelector(".recording-hero-media video.active");
    return video?.paused && video.currentTime >= 2.2;
  });
  assert.ok(await video.evaluate(v => !v.ended && v.duration >= 4.9 && v.currentTime < 3),
    "stop on the last video frame before the audio tail");
  await play.waitFor({ state: "visible", timeout: 2000 });
  await video.evaluate(v => v.addEventListener("seeking", () => { window.replayTime = v.currentTime; }, { once: true }));
  await play.click();
  await page.waitForFunction(() => {
    const video = document.querySelector(".recording-hero-media video.active");
    return !video.paused && !video.seeking && video.currentTime > .3 && video.currentTime < 2;
  });
  assert.ok(Math.abs(await page.evaluate(() => window.replayTime) - .2) < .05,
    "replay starts at the first video sample, after audio preroll");
  await page.close();
}

async function runAvailabilityPlaybackCheck(browser, url) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  // Keep the fixture day as "today" without accelerating media or poll timers.
  await page.clock.setFixedTime(new Date((dayStart + 12 * 3600 + 1800) * 1000));
  let updateCount = 0;
  let playlistCount = 0;
  page.on("request", request => {
    if (new URL(request.url()).pathname.endsWith("/day.m3u8")) playlistCount += 1;
  });
  await page.route("**/recordings/updates?**", route => {
    updateCount += 1;
    return route.fulfill({ json: {
      availability: [{ start_epoch: dayStart + 22 * 3600, end_epoch: dayStart + 22 * 3600 + updateCount * 10 }],
      incidents: [],
    } });
  });
  await page.goto(url);
  await page.waitForFunction(() => {
    const state = window.timelineFixture?.snapshot();
    return state?.readyState >= 2 && !state.seeking && Number.isFinite(state.playhead);
  });
  await page.evaluate(() => {
    const video = window.timelineFixture.video();
    window.playbackResourceResets = [];
    for (const name of ["emptied", "loadstart"]) {
      video.addEventListener(name, () => window.playbackResourceResets.push(name));
    }
    video.muted = true;
  });
  await page.locator(".recording-hero-controls").getByRole("button", { name: "Play", exact: true }).click();
  await page.waitForFunction(() => !window.timelineFixture.snapshot().paused);
  const initial = await page.evaluate(() => window.timelineFixture.snapshot());
  const initialPlaylists = playlistCount;
  for (let index = 0; index < 2; index += 1) {
    await page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/recordings/updates"));
    // Wait for the response's React render and any source-change effects.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const state = await page.evaluate(() => ({
      ...window.timelineFixture.snapshot(), resets: window.playbackResourceResets,
    }));
    assert.deepEqual(state.resets, [], "background availability updates must not reset active playback");
    assert.equal(playlistCount, initialPlaylists, "background updates must retain the loaded playlist");
    assert.equal(state.src, initial.src);
    assert.equal(state.videoId, initial.videoId);
    assert.equal(state.paused, false);
    assert.ok(state.currentTime > initial.currentTime + 1, "playback must advance across availability updates");
  }
  assert.ok(updateCount >= 2, "exercise multiple nonempty recording updates");
  await page.close();
  console.log("Today's Timeline playback survives background availability updates");
}

async function runInteractions(page, url, engine) {
  const read = () => page.evaluate(() => window.timelineFixture.snapshot());
  const playlistCount = () => requests.filter(request => request.path.endsWith("/day.m3u8")).length;
  const waitReady = () => page.waitForFunction(() => {
    const state = window.timelineFixture?.snapshot();
    return state?.readyState >= 2 && !state.seeking && Number.isFinite(state.playhead)
      && !state.notices.some(message => /Loading recording/.test(message));
  });
  const calendar = page.locator('.recordings-commandbar input[type="date"][aria-label="Recording day"]');
  assert.ok(await calendar.isVisible(), "mobile recording day needs an operable native control");
  const commandBar = await page.locator(".recordings-commandbar").boundingBox();
  for (const control of [calendar, page.getByLabel("Timeline camera", { exact: true })]) {
    const bounds = await control.boundingBox();
    assert.ok(bounds.y >= commandBar.y && bounds.y + bounds.height <= commandBar.y + commandBar.height,
      "mobile date and camera controls must stay inside the visible command bar");
  }
  const scroller = page.locator(".event-rail-scroller");
  const railBox = await scroller.boundingBox();
  assert.ok(railBox && railBox.height > 200 && railBox.y + railBox.height <= page.viewportSize().height + 1,
    "the phone rail must keep its scrub height inside the viewport");
  await calendar.fill("2026-09-08");
  await page.waitForFunction(() => new URL(location.href).searchParams.get("date") === "2026-09-08");
  await waitReady();
  const camera = page.getByLabel("Timeline camera", { exact: true });
  assert.deepEqual(await camera.locator("option").allTextContents(), ["Gate", "Yard", "Driveway"], "every fixture camera must remain selectable (phones do not offer All cameras)");
  await camera.selectOption("yard");
  await page.waitForFunction(() => window.timelineFixture.snapshot().context?.camera_id === "yard");
  await waitReady();
  // Reset to a known midday anchor so directional seek assertions never depend
  // on the production policy for choosing a first clip on a different day.
  await page.goto(url);
  await waitReady();
  const zoom = page.getByRole("group", { name: "Rail zoom" });
  assert.ok(await zoom.isVisible());
  const beforeScale = await read();
  for (const span of ["6h", "24h", "1h"]) {
    await zoom.getByRole("button", { name: span, exact: true }).click();
    await page.waitForFunction(label => window.timelineFixture.snapshot().railSpan === label, span);
  }
  assert.equal((await read()).videoId, beforeScale.videoId, "changing the rail zoom must retain the hero video");

  // The rail scrubs by scrolling time under its playhead line (newest at the
  // top), and a scroll that settles commits a seek. One scroll pixel is the
  // finest time step it can commit.
  const spanSeconds = { "15m": 900, "1h": 3600, "6h": 21600, "24h": 86400 };
  const secondsPerPixel = async () => {
    const state = await read();
    return Math.max(60, spanSeconds[state.railSpan]) / state.railHeight;
  };
  const windowEnd = epoch => (Math.floor(epoch / 900) + 1) * 900;
  async function waitSeek(target, tolerance) {
    await page.waitForFunction(({ target, tolerance }) => {
      const s = window.timelineFixture.snapshot();
      const mediaTarget = ((target % 900) + 900) % 900;
      return s.readyState >= 2 && !s.seeking && Math.abs(s.playhead - target) < tolerance
        && Math.abs(s.currentTime - mediaTarget) < tolerance
        && !s.notices.some(message => /Loading recording/.test(message));
    }, { target, tolerance });
    return await read();
  }
  // Seek through the rail's keyboard scrub: ArrowUp/ArrowDown move a thirtieth
  // of the zoom span and PageUp/PageDown half of it (later/earlier).
  async function railSeek(key, seconds) {
    const state = await read();
    await scroller.focus();
    await page.keyboard.press(key);
    return waitSeek(state.playhead + seconds, await secondsPerPixel() + 1);
  }
  const beforeScrub = await read();
  const beforeScrubManifests = playlistCount();
  const box = await scroller.boundingBox();
  if (engine === "chromium") {
    // Real touch input: dragging the rail down brings later time under the
    // line. Touch slop absorbs the first pixels, so expect at least a minute.
    const distance = 40;
    const cdp = await page.context().newCDPSession(page);
    const x = box.x + box.width * 0.5;
    const y = box.y + box.height * 0.3;
    await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
    for (let i = 1; i <= 8; i++) {
      await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y + distance * i / 8 }] });
      await page.waitForTimeout(20);
    }
    await page.waitForTimeout(150); // come to rest before lifting, so the swipe does not fling
    await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await cdp.detach();
    await page.waitForFunction(previous => {
      const s = window.timelineFixture.snapshot();
      return s.readyState >= 2 && !s.seeking && s.playhead > previous + 60
        && Math.abs(s.currentTime - (((s.playhead % 900) + 900) % 900)) < 2;
    }, beforeScrub.playhead);
    const swiped = await read();
    assert.ok(swiped.playhead < windowEnd(beforeScrub.playhead), "the touch scrub stays inside the loaded window");
    assert.equal(swiped.videoId, beforeScrub.videoId, "touch scrubbing must keep the hero video");
  }
  // A wheel scrub the other way (scrolling down brings earlier time).
  const beforeWheel = await read();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, 12);
  await page.waitForFunction(previous => {
    const s = window.timelineFixture.snapshot();
    return s.readyState >= 2 && !s.seeking && s.playhead < previous - 30
      && Math.abs(s.currentTime - (((s.playhead % 900) + 900) % 900)) < 2;
  }, beforeWheel.playhead);
  assert.ok((await read()).playhead >= Math.floor(beforeScrub.playhead / 900) * 900, "the wheel scrub stays inside the loaded window");
  assert.equal(playlistCount(), beforeScrubManifests, "scrubbing within the loaded window must not request a new hero playlist");
  assert.equal((await read()).videoId, beforeScrub.videoId);

  await page.goto(url);
  await waitReady();
  const initial = await read();
  const initialManifests = playlistCount();
  for (const [key, seconds] of [["ArrowUp", 120], ["ArrowUp", 120], ["ArrowDown", -120]]) {
    const after = await railSeek(key, seconds);
    assert.equal(after.videoId, initial.videoId, "same-window seeks must keep the same hero video");
    assert.equal(after.src, initial.src, "same-window seeks must retain their source");
  }
  assert.equal(playlistCount(), initialManifests, "same-window seeks must reuse the loaded playlist");
  if ((await read()).paused) await page.locator(".recording-hero-controls").getByRole("button", { name: "Play", exact: true }).click();
  let releaseWindow;
  let windowRequested;
  const blockedWindow = new Promise(resolve => { releaseWindow = resolve; });
  const windowStarted = new Promise(resolve => { windowRequested = resolve; });
  const delayWindow = async route => { windowRequested(); await blockedWindow; await route.continue(); };
  await page.route("**/recordings/window?**", delayWindow);
  const crossSeek = railSeek("PageUp", 1800);
  await windowStarted;
  assert.equal((await read()).paused, true, "a pending seek stops outgoing footage immediately");
  const requestedPlayhead = (await read()).playhead;
  await page.evaluate(() => window.timelineFixture.video().dispatchEvent(new Event("ended")));
  assert.equal((await read()).playhead, requestedPlayhead, "an outgoing ended event cannot redirect the new seek");
  releaseWindow();
  const cross = await crossSeek;
  await page.unroute("**/recordings/window?**", delayWindow);
  assert.ok(playlistCount() > initialManifests, "cross-window seek must request another playlist");
  const selectedPlaylists = requests.filter(request => request.path.endsWith("/day.m3u8"));
  assert.ok(new Set(selectedPlaylists.map(request => new URLSearchParams(request.query).get("start_epoch"))).size > 1);
  const crossCount = playlistCount();
  const repeated = await railSeek("ArrowUp", 120);
  assert.equal(repeated.src, cross.src);
  assert.equal(repeated.videoId, cross.videoId);
  assert.equal(playlistCount(), crossCount, "later seek in new window must not reload it");
  const windowCount = requests.filter(request => request.path.endsWith("/window")).length;
  const revisit = await railSeek("PageDown", -1800);
  assert.equal(Math.floor(revisit.playhead / 900), Math.floor(initial.playhead / 900), "the revisit lands in the first window");
  assert.equal(requests.filter(request => request.path.endsWith("/window")).length, windowCount,
    "revisiting a recent archive window reuses its metadata");
  if ((await read()).paused) await page.locator(".recording-hero-controls").getByRole("button", { name: "Play", exact: true }).click();
  const playing = await read();
  await page.waitForFunction(previous => {
    const s = window.timelineFixture.snapshot();
    return !s.paused && !s.seeking && s.playhead > previous + 1;
  }, playing.playhead);
  await page.locator(".recording-hero-controls").getByRole("button", { name: "Pause", exact: true }).click();
  assert.equal((await read()).error, null);

  const beforeCamera = await read();
  const beforeCameraRequests = requests.length;
  let releaseCameraWindow;
  let cameraWindowRequested;
  const cameraWindowGate = new Promise(resolve => { releaseCameraWindow = resolve; });
  const cameraWindowStarted = new Promise(resolve => { cameraWindowRequested = resolve; });
  let cameraWindowFinished;
  const cameraWindowDone = new Promise(resolve => { cameraWindowFinished = resolve; });
  const delayCameraWindow = async route => { cameraWindowRequested(); await cameraWindowGate; await route.continue(); cameraWindowFinished(); };
  await page.route("**/yard/recordings/window?**", delayCameraWindow);
  // Phones switch camera from the command bar (the rail views hide the
  // companion strip there); both call the same camera switch.
  await camera.selectOption("yard");
  await cameraWindowStarted;
  await page.waitForTimeout(150);
  const prematurePlaylists = requests.slice(beforeCameraRequests).filter(request => request.path.endsWith("/yard/recordings/day.m3u8"));
  releaseCameraWindow();
  await cameraWindowDone;
  assert.equal(prematurePlaylists.length, 0, "camera switch must wait for its own metadata before requesting a playlist");
  await page.unroute("**/yard/recordings/window?**", delayCameraWindow);
  await page.waitForFunction(() => {
    const s = window.timelineFixture.snapshot();
    return s.context?.camera_id === "yard" && s.readyState >= 2 && !s.paused && !s.seeking;
  }).catch(async error => { console.error("Camera switch state:", await read()); throw error; });
  assert.equal((await read()).videoId, beforeCamera.videoId, "camera changes retain Safari's authorized video element");
  assert.ok(Math.abs((await read()).playhead - beforeCamera.playhead) < 5, "camera switch retains the selected time");

  // Fine scrub: at the finest zoom, grabbing the rail and dragging it seeks
  // from a paused hero and resumes playback there.
  if (engine === "chromium") {
    await page.locator(".recording-hero-controls").getByRole("button", { name: "Pause", exact: true }).click();
    await zoom.getByRole("button", { name: "15m", exact: true }).click();
    await page.waitForFunction(() => window.timelineFixture.snapshot().railSpan === "15m");
    const fineBefore = await read();
    const fineStep = await secondsPerPixel();
    const fineBox = await scroller.boundingBox();
    const fineX = fineBox.x + fineBox.width / 2;
    const fineY = fineBox.y + fineBox.height * 0.4;
    await page.mouse.move(fineX, fineY);
    await page.mouse.down();
    await page.mouse.move(fineX, fineY + 20, { steps: 5 });
    await page.mouse.up();
    await page.waitForFunction(({ target, tolerance }) => {
      const s = window.timelineFixture.snapshot();
      return !s.seeking && !s.paused && Math.abs(s.playhead - target) < tolerance;
    }, { target: fineBefore.playhead + 20 * fineStep, tolerance: fineStep + 3 });
    assert.equal((await read()).railSpan, "15m", "fine scrub must retain the rail zoom");
  }
}
