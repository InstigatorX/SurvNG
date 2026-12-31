import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";
import { INCIDENT_GALLERY_CHUNK } from "../src/incidentNavigation.mjs";
// filters in a left pane and the incident's place and time on each picture.
const root = process.env.SURVNG_FRONTEND_BUILD ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`) : new URL("../../survng/static/", import.meta.url);
const server = createServer(async (req, res) => {
  try {
    const path = new URL(req.url, "http://localhost").pathname;
    const file = path.startsWith("/survng/static/") ? path.slice(15) : "index.html";
    let body = await readFile(new URL(file, root));
    if (file === "index.html") body = Buffer.from(body.toString().replaceAll('="/static/', '="/survng/static/').replace("<head>", '<head><script>window.__SURVNG_BASE_PATH__="/survng"</script>'));
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : file.endsWith(".woff2") ? "font/woff2" : "text/html");
    res.end(body);
  } catch { res.writeHead(404); res.end(); }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });

// Review marks against a list that really changes: a marked incident leaves the
// Unreviewed list on the server at once, while the gallery still shows it.
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720"><rect width="1280" height="720" fill="#30483d"/></svg>';
const START = Date.parse("2026-03-08T23:31:00Z");
function world(total) {
  const incidents = Array.from({ length: total }, (_, index) => {
    const at = new Date(START - index * 60000).toISOString();
    return { id: `incident-${index}`, incident_id: `incident-${index}`, revision: 1, camera_id: "front-door", camera_ids: ["front-door"], created_at: at, start_at: at, end_at: at,
      duration_seconds: 20, representative_event_id: 1000 + index, event_ids: [1000 + index], review_verdict: null, labels: ["person"], has_objects: true, zones: [], snapshot_path: "available",
      objects: [{ label: "person", confidence: .9 }] };
  });
  const state = { incidents, delay: 0, searches: [] };
  state.route = async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: [{ id: "front-door", name: "Front Door" }] });
    if (path.endsWith("/incidents/reviews")) {
      const body = route.request().postDataJSON();
      for (const item of incidents) if (body.incident_ids.includes(item.id)) item.review_verdict = body.verdict;
      return route.fulfill({ json: {} });
    }
    if (path.endsWith("/review")) {
      if (state.reviewDelay) await new Promise((resolve) => setTimeout(resolve, state.reviewDelay));
      if (state.failReviews) return route.fulfill({ status: 500, json: {} });
      const id = decodeURIComponent(path.split("/").at(-2));
      incidents.find((item) => item.id === id).review_verdict = route.request().postDataJSON().verdict;
      return route.fulfill({ json: {} });
    }
    if (path.endsWith("/incidents/search")) {
      const limit = Number(url.searchParams.get("limit")), offset = Number(url.searchParams.get("offset")), review = url.searchParams.get("review");
      state.searches.push({ limit, offset, review });
      const matched = incidents.filter((item) => !review || (item.review_verdict === "reviewed") === (review === "reviewed"));
      const body = { items: matched.slice(offset, offset + limit).map((item) => ({ ...item })), total: matched.length, facets: { camera_ids: ["front-door"], labels: ["person"], zones: [] } };
      if (state.delay) await new Promise((resolve) => setTimeout(resolve, state.delay));
      return route.fulfill({ json: body });
    }
    if (path.endsWith(".jpg") || path.endsWith(".webp") || path.endsWith("/snapshot")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  };
  return state;
}

function mockStream() {
  window.EventSource = class extends EventTarget {
    constructor() { super(); window.stream = this; }
    close() {}
  };
}

try {
  // A stream connection and incident updates can arrive before a slow search.
  // They must not keep cancelling the first page or its follow-up refresh.
  const slow = world(10);
  const opening = await browser.newPage();
  opening.setDefaultTimeout(6000);
  await opening.addInitScript(mockStream);
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  let searches = 0;
  await opening.route("**/api/**", async (route) => {
    if (route.request().url().includes("/incidents/search")) {
      searches += 1;
      if (searches === 1) await held;
    }
    return slow.route(route);
  });
  const first = opening.waitForRequest("**/incidents/search?**");
  await opening.goto(`${origin}/survng/incidents`);
  await first;
  await opening.evaluate(() => window.stream.dispatchEvent(new MessageEvent("connected")));
  await opening.waitForTimeout(1200);
  await opening.evaluate(() => window.stream.dispatchEvent(new MessageEvent("incident", { data: "{}" })));
  await opening.waitForTimeout(1200);
  assert.equal(searches, 1, "live updates let the current search finish");
  const refreshed = opening.waitForRequest("**/incidents/search?**");
  release();
  await opening.locator("#incident-results .live-activity-item").first().waitFor();
  await refreshed;
  assert.equal(searches, 2, "one refresh catches up with all pending updates");
  await opening.close();

  // The first 16 tiles can be marked while the server is still working on
  // offset 16. After a mark commits the next unseen row is at offset 15.
  const marking = world(INCIDENT_GALLERY_CHUNK + 1);
  const markingPage = await browser.newPage();
  markingPage.setDefaultTimeout(6000);
  const remaining = Promise.withResolvers();
  await markingPage.route("**/api/**", async (route) => {
    if (new URL(route.request().url()).searchParams.get("offset") === "16") await remaining.promise;
    return marking.route(route);
  });
  const reading = markingPage.waitForRequest("**/incidents/search?**offset=16");
  await markingPage.goto(`${origin}/survng/incidents`);
  await reading;
  const saved = markingPage.waitForResponse("**/incidents/incident-0/review");
  await markingPage.locator("#incident-results input[type=checkbox]").first().click();
  await saved;
  remaining.resolve();
  await markingPage.locator("#incident-results .live-activity-item").nth(INCIDENT_GALLERY_CHUNK - 1).waitFor();
  await markingPage.locator("#incident-results").evaluate((list) => { list.scrollTop = list.scrollHeight; });
  await markingPage.locator(".incident-gallery-status").filter({ hasText: "for this day" }).waitFor();
  assert.equal(await markingPage.locator("#incident-results input[type=checkbox]:not(:checked)").count(), INCIDENT_GALLERY_CHUNK,
    "a mark saved during the second read must not skip the next unreviewed tile");
  await markingPage.close();

  // A burst of revisions shares one small read. A
  // changed tile below that range must still update, even after a reconnect.
  const live = world(130);
  const livePage = await browser.newPage();
  livePage.setDefaultTimeout(6000);
  await livePage.addInitScript(mockStream);
  await livePage.route("**/api/**", live.route);
  const prefetched = livePage.waitForResponse("**/incidents/search?**offset=60");
  await livePage.goto(`${origin}/survng/incidents`);
  await prefetched;
  const liveRows = livePage.locator("#incident-results .live-activity-item");
  await liveRows.nth(59).waitFor();
  live.searches.length = 0;
  live.incidents[5].priority = "high";
  await livePage.evaluate(() => {
    for (const id of [0, 5, 2]) {
      window.stream.dispatchEvent(new MessageEvent("incident", { data: JSON.stringify({ incident_id: "incident-" + id }) }));
    }
  });
  const high = (index) => liveRows.nth(index).getByRole("button", { name: "Explain high priority" });
  await high(5).waitFor();
  assert.deepEqual(live.searches, [{ limit: 16, offset: 0, review: "unreviewed" }]);
  live.incidents[32].priority = "high";
  await livePage.evaluate(() => window.stream.dispatchEvent(new MessageEvent("object_class_update", { data: JSON.stringify({ event_id: 1032 }) })));
  await high(32).waitFor();
  assert.ok(live.searches.at(-1).limit < INCIDENT_GALLERY_CHUNK);
  // Newer incidents can push the changed card beyond the expected prefix.
  live.incidents[32].priority = "low";
  live.incidents.unshift(...[98, 99].map((n) => ({ ...live.incidents[n], id: "new-" + n, incident_id: "new-" + n })));
  await livePage.evaluate(() => window.stream.dispatchEvent(new MessageEvent("incident", { data: JSON.stringify({ incident_id: "incident-32" }) })));
  await liveRows.nth(34).getByRole("button", { name: "Explain low priority" }).waitFor();
  live.incidents[4].review_verdict = "reviewed";
  await livePage.evaluate(() => window.stream.dispatchEvent(new MessageEvent("incident", { data: JSON.stringify({ incident_id: "incident-2" }) })));
  await high(6).waitFor();
  assert.equal(await liveRows.count(), 60);
  // The first connected event we see may already be a reconnect.
  live.incidents[56].priority = "high";
  await livePage.evaluate(() => window.stream.dispatchEvent(new MessageEvent("connected")));
  await high(55).waitFor();
  await livePage.close();

  // A correction to an older tile queues a full read behind the background
  // head refresh. Growing the list interrupts that request, not the correction.
  const growing = world(180);
  const growingPage = await browser.newPage();
  growingPage.setDefaultTimeout(6000);
  await growingPage.addInitScript(mockStream);
  const head = Promise.withResolvers();
  let holdHead = false;
  let failGrowth = false;
  await growingPage.route("**/api/**", async (route) => {
    if (failGrowth && new URL(route.request().url()).searchParams.get("offset") === "100") {
      failGrowth = false;
      return route.fulfill({ status: 503, json: {} });
    }
    if (holdHead && new URL(route.request().url()).searchParams.get("offset") === "0") {
      holdHead = false;
      await head.promise;
    }
    return growing.route(route);
  });
  await growingPage.goto(`${origin}/survng/incidents`);
  const grow = () => growingPage.locator("#incident-results").evaluate((list) => { list.scrollTop = list.scrollHeight; });
  const rows = growingPage.locator("#incident-results .live-activity-item");
  await rows.nth(59).waitFor();
  await grow();
  await rows.nth(119).waitFor();
  holdHead = true;
  const polling = growingPage.waitForRequest("**/incidents/search?**offset=0");
  await growingPage.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await polling;
  growing.incidents[89].priority = "high";
  await growingPage.evaluate(() => {
    window.stream.dispatchEvent(new MessageEvent("incident", { data: "{}" }));
    window.stream.dispatchEvent(new MessageEvent("incident", {
      data: JSON.stringify({ incident_id: "incident-89", reason: "operator_correction" }),
    }));
  });
  await growingPage.waitForTimeout(1200);
  const replacement = growingPage.waitForRequest("**/incidents/search?**offset=0");
  failGrowth = true;
  await grow();
  await replacement;
  head.resolve();
  await growingPage.getByRole("button", { name: "Retry" }).click();
  await rows.nth(179).waitFor();
  await rows.nth(89).getByRole("button", { name: "Explain high priority" }).waitFor();

  // This time the server has already read the first 100 rows of a full
  // refresh. A mark committed before its response moves the second page.
  const snapshot = growingPage.waitForRequest("**/incidents/search?**offset=0");
  const releaseSnapshot = Promise.withResolvers();
  await growingPage.route("**/incidents/search?**offset=0", async (route) => {
    const body = { items: structuredClone(growing.incidents.slice(0, 100)), total: 180, facets: {} };
    await releaseSnapshot.promise;
    await route.fulfill({ json: body });
  }, { times: 1 });
  await growingPage.evaluate(() => window.stream.dispatchEvent(new MessageEvent("incident", {
    data: JSON.stringify({ incident_id: "incident-89", reason: "operator_correction" }),
  })));
  await snapshot;
  const markSaved = growingPage.waitForResponse("**/incidents/incident-0/review");
  await rows.first().getByRole("checkbox").click();
  await markSaved;
  const lastRead = growingPage.waitForResponse("**/incidents/search?**offset=100");
  releaseSnapshot.resolve();
  await lastRead;
  await growingPage.waitForFunction(() => document.querySelectorAll("#incident-results .live-activity-item").length === 179);
  assert.equal(await growingPage.locator("#incident-results input[type=checkbox]:not(:checked)").count(), 179);
  await growingPage.close();

  // The first rows stay usable, with Retry available even if a retry fails.
  const partial = world(80);
  const retryPage = await browser.newPage();
  retryPage.setDefaultTimeout(6000);
  let attempts = 0;
  await retryPage.route("**/api/**", async (route) => {
    if (route.request().url().includes("/incidents/search") && [2, 3].includes(++attempts)) {
      return route.fulfill({ status: 503, json: {} });
    }
    return partial.route(route);
  });
  await retryPage.goto(`${origin}/survng/incidents`);
  const retry = retryPage.getByRole("button", { name: "Retry" });
  await retry.waitFor();
  const failed = retryPage.waitForResponse((response) => response.status() === 503);
  await retry.click();
  await failed;
  await retry.waitFor();
  assert.equal(await retryPage.locator("#incident-results .live-activity-item").count(), 16);
  await retry.click();
  await retryPage.waitForFunction((count) => document.querySelectorAll("#incident-results .live-activity-item").length === count, INCIDENT_GALLERY_CHUNK);
  await retryPage.close();

  // Desktop.
  const desk = world(200);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/**", desk.route);
  await page.goto(`${origin}/survng/incidents`);
  const tiles = page.locator("#incident-results .live-activity-item");
  const list = page.locator("#incident-results");
  const status = page.locator(".incident-gallery-status");
  await tiles.first().waitFor();
  // Mark three in the first screen, then read on to the end: nothing further down is skipped.
  for (const index of [0, 1, 2]) await tiles.nth(index).getByRole("checkbox").click();
  await page.waitForFunction(() => document.querySelectorAll("#incident-results input[type=checkbox]:checked").length === 3);
  await page.mouse.move(5, 5);
  for (let waited = 0; waited < 20000 && !(await status.textContent()).includes("for this day"); waited += 150) {
    await list.evaluate((element) => { element.scrollTop = element.scrollHeight; });
    await page.waitForTimeout(150);
  }
  assert.match(await status.textContent(), /for this day/);
  // Each incident has its own minute, so the labels tell them apart: all 197 still to review are there, once each.
  const unmarked = await page.locator("#incident-results input[type=checkbox]:not(:checked)").evaluateAll((boxes) => boxes.map((box) => box.getAttribute("aria-label")));
  assert.equal(unmarked.length, 197, "every unreviewed incident is shown");
  assert.equal(new Set(unmarked).size, 197, "and none twice");
  assert.ok(desk.searches.some((search) => search.offset > 0 && search.offset % INCIDENT_GALLERY_CHUNK !== 0 && search.offset !== 16), "later chunks start where the server's list now starts");
  await list.evaluate((element) => { element.scrollTop = 0; });

  // Two failed saves in a row leave the box as the server has it, not ticked.
  desk.failReviews = true;
  desk.reviewDelay = 300;
  const box = tiles.nth(5).getByRole("checkbox");
  await box.click();
  await box.click();
  await page.locator(".incident-gallery-error").waitFor();
  await page.waitForTimeout(900);
  assert.equal(await box.isChecked(), false, "a mark that was never saved is not shown as saved");
  desk.failReviews = false;
  desk.reviewDelay = 0;
  await page.mouse.move(5, 5);

  // Marking all shown leaves keyboard focus in the group when the prompt closes.
  const bulk = page.getByRole("group", { name: "Mark all shown" });
  await bulk.getByRole("button", { name: "Reviewed", exact: true }).click();
  await bulk.getByRole("button", { name: "Cancel" }).click();
  assert.ok(await bulk.evaluate((group) => group.contains(document.activeElement)), "focus returns to the group");

  // A filter switched there and back while the first answer is still on its way does not leave the list dimmed.
  desk.delay = 500;
  const reviewFilter = page.getByRole("group", { name: "Review filter" });
  await reviewFilter.getByRole("button", { name: "Reviewed", exact: true }).click();
  const filtering = page.getByRole("status").filter({ hasText: "Filtering incidents…" });
  await filtering.waitFor();
  assert.equal(await list.getAttribute("aria-busy"), "true");
  await reviewFilter.getByRole("button", { name: "Reviewed", exact: true }).click();
  await page.waitForTimeout(2500);
  assert.equal(await page.locator("#incident-results.updating").count(), 0, "the list is not left marked as updating");
  assert.equal(await list.getAttribute("aria-busy"), "false");
  assert.equal(await filtering.count(), 0);
  desk.delay = 0;
  assert.deepEqual(errors, []);
  await page.close();

  // Phone: after a filter change, scrolling still loads more and the list starts at its top.
  const pocket = world(300);
  const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  phone.setDefaultTimeout(10000);
  const phoneErrors = [];
  phone.on("pageerror", (error) => phoneErrors.push(error.message));
  await phone.route("**/api/**", pocket.route);
  await phone.goto(`${origin}/survng/incidents`);
  const phoneTiles = phone.locator("#incident-results .live-activity-item");
  await phoneTiles.first().waitFor();
  await phone.waitForFunction((count) => document.querySelectorAll("#incident-results .live-activity-item").length === count, INCIDENT_GALLERY_CHUNK);
  const toEnd = () => phone.evaluate(() => { const element = document.querySelector("#incident-results"); element.scrollTop = element.scrollHeight; window.scrollTo(0, document.documentElement.scrollHeight); });
  await toEnd();
  await phone.waitForFunction(() => document.querySelectorAll("#incident-results .live-activity-item").length >= 120);
  await toEnd();
  const phoneReview = phone.getByRole("group", { name: "Review filter" }).getByRole("button", { name: "Reviewed", exact: true });
  if (!(await phoneReview.isVisible())) await phone.getByRole("button", { name: "Menu", exact: true }).click();
  pocket.delay = 500;
  await phoneReview.click();
  await phone.getByRole("status").filter({ hasText: "Filtering incidents…" }).waitFor();
  pocket.delay = 0;
  const done = phone.getByRole("button", { name: "Done", exact: true });
  if (await done.isVisible()) await done.click();
  await phone.waitForFunction(() => document.querySelectorAll("#incident-results .live-activity-item").length === 60);
  assert.equal(await phone.evaluate(() => document.querySelector("#incident-results").scrollTop), 0, "a new list starts at its top");
  await toEnd();
  await phone.waitForFunction(() => document.querySelectorAll("#incident-results .live-activity-item").length >= 120, null, { timeout: 5000 });
  // The last control clears the bottom navigation.
  for (let waited = 0; waited < 20000 && !(await phone.locator(".incident-earlier-day").count()); waited += 150) { await toEnd(); await phone.waitForTimeout(150); }
  await toEnd();
  await phone.waitForTimeout(300);
  const clear = await phone.evaluate(() => {
    const button = document.querySelector(".incident-earlier-day").getBoundingClientRect();
    const frame = document.querySelector(".mobile-incidents").getBoundingClientRect();
    const nav = document.querySelector(".mobile-workspace-nav")?.getBoundingClientRect();
    return button.bottom <= frame.bottom + 1 && (!nav || button.bottom <= nav.top + 1);
  });
  assert.ok(clear, "the Earlier day button is whole, above the bottom navigation");
  assert.deepEqual(phoneErrors, []);
  await phone.close();
  console.log("Incident gallery review marks: offsets after marking, filter there-and-back, phone scroll loading and reset passed");
} finally { await browser.close(); await new Promise((resolve) => server.close(resolve)); }
