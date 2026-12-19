import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

const root = process.env.SURVNG_FRONTEND_BUILD ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`) : new URL("../../survng/static/", import.meta.url);
const server = createServer(async (req, res) => {
  try {
    const path = new URL(req.url, "http://localhost").pathname;
    const file = path.startsWith("/static/") ? path.slice(8) : "index.html";
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : file.endsWith(".woff2") ? "font/woff2" : "text/html");
    res.end(await readFile(new URL(file, root)));
  } catch { res.writeHead(404); res.end(); }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const event = { id: 41, camera_id: "gate", created_at: "2026-10-03T12:00:00Z", labels: ["person"], objects: [{ label: "person", confidence: .8 }], snapshot_path: "cover.webp" };
  const incident = { ...event, id: "scene-1", incident_id: "scene-1", revision: 1, summary: "Person at Gate.", representative_event_id: 41, event_ids: [41], events: [event], has_objects: true, start_epoch: 1791028800, last_epoch: 1791028810, start_at: event.created_at, end_at: "2026-10-03T12:00:10Z", episodes: [{ id: "ep-1", camera_id: "gate", start_at: event.created_at, end_at: "2026-10-03T12:00:10Z", event_ids: [41] }] };
  let status = "deferred", posts = 0, statusError = false, canStart = false, startPosts = 0, refuseStart = false;
  let autoReview = false, aiEnabled = true, reviewPosts = 0, cached = false, pendingOnce = false;
  const review = { incident_id: incident.incident_id, revision: 1, status: "ready", title: "Person pauses at the gate latch", summary: "A person approaches the gate at 2026-10-03T12:00:00Z.",
    key_events: ["At 2026-10-03T12:00:04Z the person pauses by the latch."], cross_camera: "A driveway view at 2026-10-03T11:59:58Z is a possible match.",
    limitations: "The gate hides the end of the path." };
  incident.ai_title = review.title;
  incident.ai_title_revision = review.revision;
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/ai-review")) {
      if (pendingOnce && route.request().method() === "GET") {
        pendingOnce = false;
        return route.fulfill({ json: { status: "pending", revision: 1 } });
      }
      if (route.request().method() === "POST") { reviewPosts++; cached = true; }
      return route.fulfill({ json: aiEnabled && cached ? review :
        { status: aiEnabled ? "available" : "disabled", auto_generate: autoReview, revision: 1 } });
    }
    if (path.endsWith("/analysis")) {
      if (route.request().method() === "POST") {
        posts++; if (!refuseStart) status = "queued";
        if (new URL(route.request().url()).searchParams.get("start") === "true") startPosts++;
      }
      return route.fulfill({ status: statusError ? 503 : 200, json: { mode: "on_demand", enabled: true, status, episodes: [{ episode_id: "ep-1", camera_id: "gate", status, can_start: (canStart && status === "unavailable") || status === "deferred" }], remaining: 1 } });
    }
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/config")) return route.fulfill({ json: {} });
    if (path.endsWith("/cameras")) return route.fulfill({ json: [{ id: "gate", name: "Gate" }] });
    if (path.endsWith("/faces/people")) return route.fulfill({ json: [] });
    if (path.endsWith("/incidents/search")) return route.fulfill({ json: { items: [incident], total: 1 } });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, camera_name: "Gate", notification: { state: "complete" } } });
    if (path.endsWith("/incidents/detail") || path.endsWith("/incidents/scene-1")) return route.fulfill({ json: incident });
    if (path.endsWith("/events/41")) return route.fulfill({ json: event });
    if (path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="800"><rect width="1280" height="800" fill="#30483d"/></svg>' });
    if (path.endsWith("/event-clip/settings")) return route.fulfill({ json: { before_seconds: 5, after_seconds: 5 } });
    return route.fulfill({ status: 404, json: {} });
  });
  const origin = `http://127.0.0.1:${server.address().port}`;
  // A desktop link to one incident opens the gallery's preview, which never admits optional work.
  await page.goto(`${origin}/incidents?incident_id=scene-1`);
  const preview = page.getByRole("dialog", { name: "Incident preview" });
  await preview.getByRole("heading", { name: `${review.title} · Gate` }).waitFor();
  await page.waitForTimeout(300);
  assert.equal(posts, 0, "desktop incident preview never admits optional work");
  await page.keyboard.press("Escape");
  await preview.waitFor({ state: "detached" });
  assert.equal(new URL(page.url()).search, "", "closing a linked preview leaves the plain gallery address");

  delete incident.ai_title;
  delete incident.ai_title_revision;
  status = "queued";
  await page.evaluate(() => localStorage.setItem("survng.timeZone", "America/Los_Angeles"));
  await page.goto(`${origin}/incidents/incident-scene-1`);
  // The incident page says each view's state on its chips, with no second status line.
  await page.locator(".story-chip", { hasText: "Gate analysis queued" }).waitFor();
  assert.equal(await page.getByText("Extra details queued", { exact: true }).count(), 0);
  const aiPanel = page.getByRole("region", { name: "AI incident review" });
  await aiPanel.getByRole("button", { name: "Generate review" }).waitFor();
  assert.equal(reviewPosts, 0);
  await aiPanel.getByRole("button", { name: "Generate review" }).click();
  await aiPanel.getByText(/approaches the gate at .*5:00:00 AM PDT/).waitFor();
  assert.equal(await aiPanel.getByText(/5:00:04 AM PDT.*pauses by the latch/).isVisible(), true);
  assert.equal(await aiPanel.getByText(/driveway view at .*4:59:58 AM PDT/).isVisible(), true);
  await page.getByRole("heading", { name: review.title, level: 1 }).waitFor();
  assert.equal(await aiPanel.getByText(review.limitations).count(), 0);
  assert.equal(await aiPanel.getByRole("heading", { name: "Evidence limits" }).count(), 0);
  assert.equal(reviewPosts, 1);
  await page.evaluate(() => localStorage.setItem("survng.timeZone", "America/Chicago"));
  await page.reload();
  await aiPanel.getByText(/approaches the gate at .*7:00:00 AM CDT/).waitFor();
  assert.equal(reviewPosts, 1, "a cached review opens without another generation");
  autoReview = true;
  pendingOnce = true;
  cached = false;
  await page.reload();
  await aiPanel.getByText(/approaches the gate at .*7:00:00 AM CDT/).waitFor();
  await page.getByRole("heading", { name: review.title, level: 1 }).waitFor();
  assert.equal(reviewPosts, 2, "automatic review runs when enabled");
  aiEnabled = false;
  const disabled = page.waitForResponse((response) => response.url().endsWith("/ai-review"));
  await page.reload();
  await disabled;
  assert.equal(await aiPanel.count(), 0);
  const play = page.getByRole("button", { name: "Play incident", exact: true });
  assert.equal(await play.isEnabled(), true, "analysis never disables playback");
  await play.click();
  await page.locator(".incident-recording-player").waitFor();
  statusError = true;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.getByRole("button", { name: "Retry extra details" }).waitFor();
  assert.equal(await page.locator(".incident-recording-player").isVisible(), true, "analysis errors do not replace video");
  statusError = false; status = "partial";
  await page.getByRole("button", { name: "Retry extra details" }).click();
  await page.locator(".story-chip", { hasText: "Gate analysis incomplete" }).waitFor();
  const terminalPosts = posts;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.locator(".story-chip", { hasText: "Gate analysis incomplete" }).waitFor();
  assert.equal(posts, terminalPosts, "partial work does not automatically restart");

  // Tracks asks for tracking that has not run and says it is running.
  status = "unavailable"; canStart = true;
  await page.goto(`${origin}/incidents/incident-scene-1`);
  const modes = page.getByRole("group", { name: "Replay analysis mode" });
  const tracksButton = modes.locator("button").nth(1);
  await page.locator(".story-chip", { hasText: "Gate not analyzed" }).waitFor();
  await modes.getByRole("button", { name: "Tracks", exact: true }).waitFor();
  assert.equal(await tracksButton.isEnabled(), true, "tracking that has not run can be asked for");
  assert.equal(await tracksButton.getAttribute("title"), "Track the objects in this recording");
  const beforeStart = startPosts;
  await tracksButton.click();
  await modes.getByRole("button", { name: "Tracks, tracking in progress" }).waitFor();
  assert.equal(await tracksButton.innerText(), "Tracking…");
  assert.equal(await tracksButton.getAttribute("aria-pressed"), "true", "Tracks stays chosen while tracking runs");
  assert.equal(startPosts, beforeStart + 1, "one press starts the tracking once");
  await page.locator(".story-chip", { hasText: "Gate analysis queued" }).waitFor();
  status = "unavailable"; canStart = false;
  await page.reload();
  await modes.getByRole("button", { name: "Tracks", exact: true }).waitFor();
  await page.locator(".story-technical").waitFor();
  await page.waitForTimeout(300);
  assert.equal(await tracksButton.isDisabled(), true, "nothing stored and nothing to start");
  // Opening the overlay starts nothing, on a phone as on a desktop: Tracks asks.
  status = "deferred"; canStart = false;
  await page.setViewportSize({ width: 390, height: 844 });
  const beforeOverlay = posts;
  await page.goto(`${origin}/incidents?incident_id=scene-1`);
  const overlayTracks = page.locator(".event-overlay .tracking-trail-toggle");
  await overlayTracks.filter({ hasText: "Tracks" }).waitFor();
  await page.waitForFunction(() => !document.querySelector(".event-overlay .tracking-trail-toggle")?.disabled);
  await page.waitForTimeout(400);
  assert.equal(posts, beforeOverlay, "opening the overlay admits no work");
  assert.equal(await page.getByRole("button", { name: "Analyze extra details" }).count(), 0, "Tracks is the one way to ask");
  await overlayTracks.click();
  await overlayTracks.filter({ hasText: "Tracking…" }).waitFor();
  assert.equal(posts, beforeOverlay + 1, "one press admits the waiting work once");
  assert.equal(await overlayTracks.getAttribute("aria-busy"), "true", "the overlay says tracking is running");
  assert.equal(await overlayTracks.getAttribute("aria-pressed"), "true");
  status = "unavailable"; canStart = true;
  await page.reload();
  await overlayTracks.filter({ hasText: "Tracks" }).waitFor();
  await page.waitForFunction(() => !document.querySelector(".event-overlay .tracking-trail-toggle")?.disabled);
  const overlayStarts = startPosts;
  await overlayTracks.click();
  await overlayTracks.filter({ hasText: "Tracking…" }).waitFor();
  assert.equal(startPosts, overlayStarts + 1, "the overlay's Tracks starts tracking that has not run");

  // The desktop preview offers Tracks where tracking can be started, and starts nothing by itself.
  status = "unavailable"; canStart = true;
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.goto(`${origin}/incidents?incident_id=scene-1`);
  const previewTracks = page.getByRole("dialog", { name: "Incident preview" }).locator(".tracking-trail-toggle");
  await page.getByRole("dialog", { name: "Incident preview" }).locator("summary", { hasText: "Tools" }).click();
  await previewTracks.waitFor();
  const previewStarts = startPosts, previewPosts = posts;
  await page.waitForTimeout(400);
  assert.equal(posts, previewPosts, "the desktop preview still admits nothing when opened");
  await previewTracks.click();
  await previewTracks.filter({ hasText: "Tracking…" }).waitFor();
  assert.equal(startPosts, previewStarts + 1, "the preview's Tracks starts tracking that has not run");

  // A press that finds nothing to start does not leave Tracks chosen and locked.
  status = "unavailable"; canStart = false; refuseStart = true;
  await page.goto(`${origin}/incidents?incident_id=scene-1`);
  await page.getByRole("dialog", { name: "Incident preview" }).locator("summary", { hasText: "Tools" }).click();
  await previewTracks.waitFor();
  const refusedStarts = startPosts;
  await previewTracks.click();
  await page.waitForFunction(() => document.querySelector(".event-overlay .tracking-trail-toggle")?.disabled);
  assert.equal(startPosts, refusedStarts + 1);
  assert.equal(await previewTracks.getAttribute("aria-pressed"), "false", "nothing to show, so Tracks is not chosen");
  assert.equal(await previewTracks.innerText(), "Tracks");
  refuseStart = false;
  assert.deepEqual(errors, []);
  console.log("Incident analysis desktop preview without work, detail playback independence, errors, partial results and Tracks on the page, overlay and preview checks passed");
} finally { await browser.close(); await new Promise((resolve) => server.close(resolve)); }
