import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";
import { BASE, CAMERAS, queueFor, sceneSvg, storyIncident } from "./fixtures/incident-story.mjs";

const root = process.env.SURVNG_FRONTEND_BUILD ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`) : new URL("../../survng/static/", import.meta.url);
const server = createServer(async (req, res) => {
  try {
    const path = new URL(req.url, "http://localhost").pathname;
    if (path.startsWith("/static/")) { res.writeHead(404); res.end(); return; }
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
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="800"><rect width="1280" height="800" fill="#30483d"/></svg>';

// Legacy notification-only incident: no scene objects or episodes, people from faces.
async function legacyChecks(width) {
  const page = await browser.newPage({ viewport: { width, height: 844 }, isMobile: width < 500, hasTouch: width < 500, ...(width < 500 ? { userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1" } : {}) });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  let status = 200, imageFailure = false;
  const requests = [];
  const detail = { camera_name: "Front Door", notification: { state: "active", revision: 2, summary: "Alex detected at Front Door.", people: ["Alex"], zones: ["Porch"], representative_event_id: 42, started_at: "2026-09-13T01:00:00Z" }, incident: { id: "incident-front-door-41", camera_id: "front-door", representative_event_id: 42, created_at: "2026-09-13T01:00:10Z", start_epoch: 1789261200, last_epoch: 1789261210, events: [{ id: 42, camera_id: "front-door", created_at: "2026-09-13T01:00:10Z", labels: ["person"] }, { id: 41, camera_id: "front-door", created_at: "2026-09-13T01:00:00Z", labels: [] }] } };
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    requests.push(path);
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/cameras")) return route.fulfill({ json: [{ id: "front-door", name: "Front Door" }] });
    if (path.endsWith("/config")) return route.fulfill({ json: {} });
    if (path.endsWith("/faces/people")) return route.fulfill({ json: [] });
    if (path.endsWith("/incidents/search")) return route.fulfill({ json: { items: [detail.incident], total: 1, facets: { camera_ids: ["front-door"], labels: ["person"], zones: ["Porch"] } } });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: { items: [{ incident_id: "incident-front-door-41", verdict: null }], total: 1, remaining: 1 } });
    if (path.includes("/incidents/notification/")) return route.fulfill({ status, json: detail });
    if (path.endsWith("/preview.jpg") && Number(new URL(route.request().url()).searchParams.get("epoch")) === detail.incident.last_epoch) {
      return route.fulfill({ status: 404 });
    }
    if (path.endsWith("/snapshot.jpg") || path.endsWith("/thumbnail.jpg") || path.endsWith("/preview.jpg")) return route.fulfill({ status: imageFailure ? 404 : 200, contentType: "image/svg+xml", body: imageFailure ? "" : svg });
    if (path.endsWith("/event-clip/settings")) return route.fulfill({ json: { before_seconds: 5, after_seconds: 5 } });
    return route.fulfill({ status: 404, json: {} });
  });
  if (width < 500) {
    // On phones the list is the gallery, and a picture opens this page.
    await page.goto(`${origin}/survng/incidents`);
    const filters = page.getByRole("button", { name: "Menu", exact: true });
    await filters.waitFor();
    await filters.click();
    await page.getByRole("checkbox", { name: "Front Door", exact: true }).check();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.getByRole("button", { name: "Reset filters" }).click();
    assert.equal(await page.getByRole("checkbox", { name: "Front Door", exact: true }).isChecked(), false);
    await page.getByRole("button", { name: "Done", exact: true }).click();
    await page.locator("#incident-results .live-activity-select").first().click();
    await page.waitForURL("**/survng/incidents/incident-front-door-41");
  } else {
    await page.goto(`${origin}/survng/incidents/incident-front-door-41`);
  }
  const heading = page.getByRole("heading", { level: 1, name: "Alex detected at Front Door." });
  await heading.waitFor();
  assert.equal(await page.locator(".assistant-panel").count(), 0);
  assert.ok(await page.locator(".app-shell .topbar").count(), "the detail page sits inside the workspace shell");
  assert.equal(await page.getByRole("link", { name: "Live view" }).getAttribute("href"), "/survng/?camera=front-door");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.getByText("No object detections for this frame.").waitFor();
  assert.ok(await page.getByRole("button", { name: "Previous" }).isDisabled());
  await page.locator(".story-sections").getByRole("button", { name: "Trail", exact: true }).click();
  const frames = page.locator(".incident-detail-frame:not(.incident-trail-candidate)");
  assert.equal(await frames.count(), 4);
  await frames.nth(1).click();
  const mainFrame = page.getByRole("region", { name: "Incident evidence" });
  const savedFrame = mainFrame.locator('.story-frame-image img[src*="/events/41/"]:visible');
  await savedFrame.waitFor();
  assert.equal(await savedFrame.getAttribute("src"), await frames.nth(1).locator("img").getAttribute("src"));
  assert.equal(await frames.nth(1).getAttribute("aria-pressed"), "true");
  assert.equal(await page.getByRole("dialog").count(), 0);
  const fallbackFrame = frames.nth(2).locator('img[src*="/events/42/thumbnail.jpg"]');
  await frames.nth(2).scrollIntoViewIfNeeded();
  await fallbackFrame.waitFor();
  await frames.nth(2).click();
  const shownFallback = mainFrame.locator('.story-frame-image img[src*="/events/42/thumbnail.jpg"]:visible');
  await shownFallback.waitFor();
  assert.equal(await shownFallback.getAttribute("src"), await fallbackFrame.getAttribute("src"));
  assert.equal(await frames.nth(2).getAttribute("aria-pressed"), "true");
  assert.equal(await frames.nth(1).getAttribute("aria-pressed"), "false");
  await mainFrame.getByRole("button", { name: "Original Incident" }).click();
  assert.equal(await frames.nth(2).getAttribute("aria-pressed"), "false");
  const play = page.getByRole("button", { name: "Play incident" });
  const box = await play.boundingBox();
  assert.ok(box.height >= 40);
  await play.click();
  await page.locator(".incident-recording-player").waitFor();
  assert.ok(requests.some((path) => path.includes("/recordings/window") || path.includes("/day.m3u8")));
  assert.equal(requests.some((path) => path.endsWith("/clip.mp4")), false);
  await page.getByRole("button", { name: "Close playback" }).click();
  status = 503;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.locator(".incident-detail-notice[role=alert]").waitFor();
  assert.ok(await heading.isVisible());
  status = 200;
  detail.notification.state = "complete";
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await page.getByRole("link", { name: "Live view" }).waitFor({ state: "detached" });
  imageFailure = true;
  detail.notification.revision++;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.locator(".story-frame").getByText("Image unavailable").waitFor();
  await frames.nth(2).scrollIntoViewIfNeeded();
  await frames.nth(2).getByText("Image unavailable").waitFor();
  status = 404;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.getByRole("heading", { name: "Incident unavailable" }).waitFor();
  if (width > 500) {
    await page.goto(`${origin}/survng/incidents/incident-%E0`);
    await page.getByRole("heading", { name: "Incident unavailable" }).waitFor();
  }
  assert.deepEqual(errors, []);
  await page.close();
}

// The storyboard incident through the five approved states.
function sightingsToggle(page) {
  return page.locator(".story-sections").getByRole("button", { name: /^Sightings/ });
}

async function storyChecks(width) {
  const page = await browser.newPage({ viewport: { width, height: 900 }, isMobile: width < 500, hasTouch: width < 500 });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  let incident = storyIncident();
  const queue = queueFor(incident.incident_id);
  const verdicts = [], corrections = [];
  let savedReview = { incident_id: incident.incident_id, revision: incident.revision, status: "ready",
    title: "Visitor steps out of the car at the front door", summary: "A visitor leaves the car and walks up to the entrance." };
  incident.ai_title = savedReview.title;
  incident.ai_title_revision = savedReview.revision;
  let releaseReview;
  const reviewRefresh = new Promise((resolve) => { releaseReview = resolve; });
  let finishGeneration;
  const generation = new Promise((resolve) => { finishGeneration = resolve; });
  const cameraOf = new Map(incident.scene_objects.flatMap((object) => object.observations.map((item) => [item.id, item.camera_id])));
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) {
      const id = decodeURIComponent(path.split("/").pop());
      return route.fulfill({ json: { incident: id === incident.incident_id ? incident : { ...storyIncident(), id, incident_id: id }, notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" } });
    }
    if (path.includes("/face-captures/by-incident/")) return route.fulfill({ json: { groups: [
      { id: 11, person_id: 7, person_name: "Alex", incident_faces: [51, 52], incident_face_quality: 21 },
      { id: 12, person_id: 7, person_name: "Alex", incident_faces: [53, 54], incident_face_quality: 39 },
      { id: 13, person_id: 8, person_name: "Ignored", ignored: true, incident_faces: [55] },
      { id: 14, person_name: null, incident_faces: [56] },
    ], person_samples: { 7: [{ id: 51, captured_epoch: BASE }, { id: 54, captured_epoch: BASE + 12 }, { id: 53, captured_epoch: BASE + 30 }] } } });
    if (/\/face-captures\/\d+\/image$/.test(path)) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queue });
    if (path.endsWith("/review")) {
      const id = decodeURIComponent(path.match(/incidents\/([^/]+)\/review$/)[1]);
      const body = route.request().postDataJSON(); verdicts.push([id, body.verdict]);
      const item = queue.items.find((candidate) => candidate.incident_id === id);
      if (item) item.verdict = body.verdict;
      return route.fulfill({ json: { incident_id: item?.incident_id, verdict: body.verdict } });
    }
    if (path.endsWith("/ai-review") && path.includes(incident.incident_id)) {
      if (incident.revision === savedReview.revision) return route.fulfill({ json: savedReview });
      await reviewRefresh;
      if (route.request().method() === "POST") {
        await generation;
        savedReview = { ...savedReview, revision: incident.revision, title: "Visitor passes a cat near the entrance",
          summary: "The visitor approaches the entrance while a cat is visible nearby." };
        incident.ai_title = savedReview.title;
        incident.ai_title_revision = savedReview.revision;
        return route.fulfill({ json: savedReview });
      }
      return route.fulfill({ json: { status: "available", revision: incident.revision, previous_review: savedReview } });
    }
    if (path.endsWith("/corrections")) {
      const body = route.request().postDataJSON(); corrections.push(body);
      if (body.operation === "associate") {
        const [keep, ...others] = body.object_ids;
        const folded = incident.scene_objects.filter((object) => others.includes(object.id));
        incident = { ...incident, revision: incident.revision + 1, scene_objects: incident.scene_objects.filter((object) => !others.includes(object.id)).map((object) => object.id === keep
          ? { ...object, observations: [...object.observations, ...folded.flatMap((item) => item.observations)], visible_intervals: [...object.visible_intervals, ...folded.flatMap((item) => item.visible_intervals)] } : object) };
        return route.fulfill({ json: incident });
      }
      incident = { ...incident, revision: incident.revision + 1, scene_objects: incident.scene_objects.map((object) => object.id === body.object_id ? { ...object, label: body.label, certainty: "observed" } : object) };
      return route.fulfill({ json: incident });
    }
    if (path.includes("/recordings/window")) {
      const start = Number(url.searchParams.get("start_epoch")), end = Number(url.searchParams.get("end_epoch"));
      return route.fulfill({ json: { camera_id: path.match(/cameras\/([^/]+)\//)[1], source: "main", start_epoch: start, end_epoch: end, recordings: [{ start_epoch: start, end_epoch: end, duration_seconds: end - start, name: "segment" }] } });
    }
    if (path.includes("/incidents/observations/")) return route.fulfill({ contentType: "image/svg+xml", body: sceneSvg(cameraOf.get(decodeURIComponent(path.split("/")[4]))) });
    if (path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  const base = `${origin}/survng/incidents/${incident.incident_id}`;
  await page.goto(base);
  // 1 · Open: best frame, full strength, nothing selected.
  await page.getByRole("heading", { level: 1, name: savedReview.title }).waitFor();
  await page.getByText(savedReview.summary).waitFor();
  const namedPeople = page.locator(".story-side-pane").getByRole("region", { name: "People in this incident" });
  const person = namedPeople.getByRole("button", { name: "Alex", exact: true });
  await person.waitFor();
  assert.ok(await person.evaluate(button => {
    const row = button.closest("li");
    const bounds = row.getBoundingClientRect();
    const name = button.querySelector("span").getBoundingClientRect();
    const lastImage = row.querySelector(".incident-face-sample:last-child button img").getBoundingClientRect();
    return Math.abs(bounds.left - name.left) <= 1 && Math.abs(bounds.right - lastImage.right) <= 1;
  }), "the name aligns left and the thumbnails align right");
  const thumbs = namedPeople.getByRole("button", { name: /^Enlarge Alex at/ });
  assert.deepEqual(await thumbs.locator("img").evaluateAll(images => images.map(img => img.getAttribute("src").split("/").at(-2))), ["51", "54", "53"]);
  if (width < 500) await thumbs.nth(1).tap();
  else await thumbs.nth(1).hover();
  const enlarged = namedPeople.locator(".incident-face-preview:popover-open");
  await enlarged.waitFor();
  assert.match(await enlarged.locator("img").getAttribute("src"), /face-captures\/54\/image$/);
  assert.equal(await enlarged.locator("time").getAttribute("datetime"), new Date((BASE + 12) * 1000).toISOString());
  const zoom = await enlarged.boundingBox();
  assert.ok(zoom.width >= 120 && zoom.x >= 0 && zoom.x + zoom.width <= width + 1);
  await page.keyboard.press("Escape");
  await enlarged.waitFor({ state: "hidden" });
  if (width >= 500) {
    await person.focus();
    await page.keyboard.press("Tab");
    await enlarged.waitFor();
    assert.match(await enlarged.locator("img").getAttribute("src"), /face-captures\/51\/image$/);
    await page.keyboard.press("Escape");
  }
  assert.ok(await namedPeople.evaluate(section => section.previousElementSibling.querySelector(".story-object-scores") !== null));
  await person.click();
  const actions = namedPeople.getByRole("navigation", { name: "Actions for Alex" });
  const link = actions.getByRole("link", { name: "Find more incidents" });
  const target = new URL(await link.getAttribute("href"), origin);
  assert.equal(target.pathname, "/survng/incidents");
  assert.equal(target.searchParams.get("person_id"), "7");
  assert.match(target.searchParams.get("day"), /^\d{4}-\d{2}-\d{2}$/);
  assert.equal(await actions.getByRole("link", { name: "Open People page" }).getAttribute("href"), "/survng/people");
  const popupBounds = await actions.boundingBox();
  assert.ok(popupBounds.x >= 0 && popupBounds.x + popupBounds.width <= width + 1, "person actions fit the viewport");
  await page.keyboard.press("Escape");
  await actions.waitFor({ state: "hidden" });
  const titleButton = page.getByRole("button", { name: "AI incident title generated" });
  const circle = await titleButton.evaluate((button) => {
    const { width, height } = button.getBoundingClientRect();
    return [width, height, getComputedStyle(button).borderRadius];
  });
  assert.deepEqual(circle, width < 500 ? [44, 44, "50%"] : [28, 28, "50%"], "the AI title button renders as a small circle");
  assert.match(await page.locator(".story-meta").innerText(), /1 min 42 s · 3 cameras/);
  const reviewToggle = page.getByRole("button", { name: "AI incident review", exact: true });
  assert.equal(await reviewToggle.getAttribute("aria-expanded"), "true");
  await reviewToggle.click();
  await page.getByText(savedReview.summary).waitFor({ state: "hidden" });
  await reviewToggle.press("Enter");
  await page.getByText(savedReview.summary).waitFor();
  const sections = page.locator(".story-sections");
  assert.deepEqual(await sections.locator("button[aria-expanded]").allTextContents(), ["Sightings (3)", "Trail"]);
  assert.equal(await sections.locator('button[aria-expanded="true"]').count(), 0);
  if (width === 1440) {
    const toggle = sightingsToggle(page);
    const panel = sections.locator(".story-section-panel").first();
    for (const opening of [true, false]) {
      const sizes = await toggle.evaluate(async (button) => {
        const body = document.getElementById(button.getAttribute("aria-controls"));
        const start = body.clientHeight;
        button.click();
        await Promise.resolve();
        const slide = body.getAnimations().find((animation) => animation.transitionProperty === "grid-template-rows");
        slide.pause();
        slide.currentTime = slide.effect.getTiming().duration / 2;
        const middle = body.clientHeight;
        slide.finish();
        return [start, middle, body.clientHeight];
      });
      const [start, middle, end] = sizes;
      assert.ok(opening ? start < middle && middle < end : start > middle && middle > end,
        `panel height should animate through an intermediate size: ${sizes}`);
    }
    await page.emulateMedia({ reducedMotion: "reduce" });
    await toggle.click();
    assert.equal(await panel.evaluate((element) => element.getAnimations().length), 0);
    await toggle.click();
    assert.equal(await panel.evaluate((element) => element.clientHeight), 0);
    await page.emulateMedia({ reducedMotion: "no-preference" });
  }
  await sightingsToggle(page).click();
  assert.equal(await page.getByText("Not recognized", { exact: false }).count(), 0);
  assert.match(await page.locator(".story-frame-chips").innerText(), /Front Driveway[\s\S]*Best frame/);
  assert.equal(await page.locator(".story-box").count(), 2);
  assert.equal(await page.locator(".story-card.dimmed, .story-box.dimmed").count(), 0);
  assert.deepEqual(await page.locator(".story-card-title").allInnerTexts(), ["Car", "Person", "Dog uncertain"]);
  await page.getByRole("heading", { name: "Observed objects" }).waitFor();
  const detectionRows = page.locator(".story-object-scores tbody tr");
  await detectionRows.first().waitFor();
  assert.ok(await page.locator(".story-object-scores :is(th, td)").evaluateAll(
    cells => cells.every(cell => {
      const style = getComputedStyle(cell);
      return style.verticalAlign === "middle" && style.textAlign === (cell.cellIndex === 0 ? "left" : "right");
    }),
  ), "object labels align left and confidence scores align right, both vertically centered");
  assert.ok(await detectionRows.evaluateAll(rows => rows.every(row => {
    const label = row.querySelector(".story-frame-object-label").getBoundingClientRect();
    const bounds = row.getBoundingClientRect();
    return Math.abs((label.top + label.bottom - bounds.top - bounds.bottom) / 2) <= 1;
  })), "object labels and icons sit in the vertical middle of each row");
  assert.deepEqual(await detectionRows.allTextContents(), ["Car82%", "Person82%"]);
  assert.equal(await detectionRows.locator("svg").count(), 2, "each frame detection has its object icon");
  assert.match(await page.locator(".story-chips").innerText(), /Side Yard analysis pending/);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  // Shortcuts are review-mode only.
  await page.keyboard.press("e");
  await page.waitForTimeout(300);
  assert.equal(verdicts.length, 0);
  // The evidence frame is contained in its box at every width (no cropped side).
  const frameBox = await page.locator(".story-frame").boundingBox();
  const imageBox = await page.locator(".story-frame-image").boundingBox();
  assert.ok(imageBox.x >= frameBox.x - 1 && imageBox.x + imageBox.width <= frameBox.x + frameBox.width + 1, `image ${JSON.stringify(imageBox)} inside frame ${JSON.stringify(frameBox)}`);
  assert.ok(imageBox.y >= frameBox.y - 1 && imageBox.y + imageBox.height <= frameBox.y + frameBox.height + 1);
  // 2 · Pick an object.
  await page.locator(".story-card", { hasText: "Person" }).click();
  await page.getByRole("heading", { name: "Person · path across cameras" }).waitFor();
  assert.equal(await page.locator(".story-card.dimmed").count(), 2);
  assert.equal(await page.locator(".story-box.vehicle.dimmed").count(), 1);
  assert.match(await page.locator(".story-frame-chips").innerText(), /Following Person/);
  assert.equal(await page.locator(".story-path li.active").innerText().then((text) => text.includes("Front Driveway")), true);
  // 3 · Follow the selected person from the first camera on their path.
  // Supply decoded-frame timestamps explicitly so this fixture needs no media codec.
  await page.evaluate(() => {
    localStorage.setItem("survng.recordingTransport", "original");
    HTMLVideoElement.prototype.requestVideoFrameCallback = function(callback) {
      window.presentIncidentFrame = (time) => callback(performance.now(), { mediaTime: time });
      return 1;
    };
    HTMLVideoElement.prototype.cancelVideoFrameCallback = () => { window.presentIncidentFrame = null; };
  });
  await page.route("**/recordings/segment.mp4?**", () => {});
  const windowRequested = page.waitForRequest((request) => request.url().includes("/cameras/front-driveway/recordings/window"));
  await page.getByRole("button", { name: "Follow Person" }).click();
  await windowRequested;
  await page.waitForFunction(() => document.querySelector(".story-frame .incident-recording-player")?.dataset.cameraId === "front-driveway");
  assert.equal(await page.locator(".story-frame-chip.strong").innerText(), "Front Driveway");
  await page.waitForFunction(() => typeof window.presentIncidentFrame === "function");
  const segmentStart = Number(new URL(await page.locator(".story-frame video[src]").getAttribute("src"), origin).searchParams.get("epoch"));
  await page.evaluate((time) => window.presentIncidentFrame(time), BASE + 30.5 - segmentStart);
  await detectionRows.filter({ hasText: "Car82%" }).waitFor();
  assert.equal(await detectionRows.count(), 2);
  const score = incident.scene_objects.find((object) => object.id === "object-car").observations.find((item) => item.id === "obs-cover-car");
  score.confidence = .83;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await detectionRows.filter({ hasText: "Car83%" }).waitFor();
  score.confidence = .82;
  await page.evaluate((time) => window.presentIncidentFrame(time), BASE + 31 - segmentStart);
  await page.getByText("No object detections for this frame.").waitFor();
  await page.getByRole("button", { name: "Close playback" }).click();
  // 4 · Correct the uncertain object.
  await page.locator(".story-card", { hasText: "Dog" }).click();
  await page.getByRole("heading", { name: "Correct this object" }).waitFor();
  assert.match(await page.locator(".story-frame-chips").innerText(), /Side Yard[\s\S]*Only supporting image/);
  assert.equal(await page.locator(".story-box.uncertain").count(), 1);
  await detectionRows.filter({ hasText: "Dog41%" }).waitFor();
  assert.equal(await detectionRows.count(), 1, "only the dog is observed on the side-yard image");
  await page.getByRole("button", { name: "Change label" }).click();
  await page.getByLabel("New label").fill("cat");
  await page.getByRole("button", { name: "Save label" }).click();
  await page.getByText("Label corrected.").waitFor();
  assert.equal(await reviewToggle.getAttribute("aria-expanded"), "false", "Sightings keeps the review closed across corrections");
  await reviewToggle.click();
  assert.equal(await sightingsToggle(page).getAttribute("aria-expanded"), "false");
  await page.getByText(savedReview.summary).waitFor();
  assert.ok(await page.getByRole("heading", { level: 1, name: savedReview.title }).isVisible());
  releaseReview();
  await page.getByRole("button", { name: "Update review" }).waitFor();
  assert.ok(await page.getByText(savedReview.summary).isVisible());
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "the correction and saved analysis fit the viewport");
  await page.getByRole("button", { name: "Update review" }).click();
  await page.getByText("Reviewing incident evidence…").waitFor();
  assert.ok(await page.getByText(savedReview.summary).isVisible(), "regeneration keeps the previous review readable");
  finishGeneration();
  await page.getByText("The visitor approaches the entrance while a cat is visible nearby.").waitFor();
  await page.getByRole("heading", { level: 1, name: savedReview.title }).waitFor();
  await sightingsToggle(page).click();
  assert.deepEqual(corrections.at(-1), { expected_revision: 7, operation: "label", object_id: "object-dog", label: "cat" });
  await page.locator(".story-card", { hasText: "Person" }).click();
  await page.getByRole("button", { name: "Correct this object" }).click();
  await page.getByRole("button", { name: "Same as another object" }).click();
  await page.getByLabel("Same object as").selectOption("object-car");
  await page.getByRole("button", { name: "Associate", exact: true }).click();
  // The person was folded into the car: the car stays selected, nothing is orphaned-dimmed.
  await page.waitForFunction(() => document.querySelectorAll(".story-card").length === 2);
  assert.deepEqual(corrections.at(-1).object_ids, ["object-car", "object-person"]);
  assert.equal(await page.locator(".story-card[aria-pressed=true]").innerText().then((text) => text.startsWith("Car")), true);
  assert.equal(await page.locator(".story-card.dimmed").count(), 1);
  await page.locator(".story-card", { hasText: "Car" }).click();
  await page.getByRole("heading", { name: "Observed objects" }).waitFor();
  assert.equal(await page.locator(".story-card.dimmed").count(), 0);
  // 5 · Review mode: one bar, verdicts by key, then the next undecided incident.
  await page.getByRole("button", { name: "Review mode" }).click();
  assert.match(page.url(), /review=1/);
  const reviewBar = page.getByRole("region", { name: "Review", exact: true });
  await reviewBar.waitFor();
  assert.match(await reviewBar.innerText(), /21 left/);
  assert.match(await page.locator(".story-crumb").innerText(), /5 of 25/);
  assert.ok(await page.getByRole("button", { name: "Exit review" }).isVisible());
  for (const name of ["Reviewed", "Keep for later", "Nothing here"]) assert.ok(await reviewBar.getByRole("button", { name: new RegExp(name) }).isVisible());
  // Typing in a field never triggers review shortcuts, even in review mode.
  await page.locator(".story-card", { hasText: "Cat" }).click();
  await page.getByRole("button", { name: "Correct this object" }).click();
  await page.getByRole("button", { name: "Change label" }).click();
  await page.getByLabel("New label").pressSequentially("exfjk");
  await page.waitForTimeout(300);
  assert.equal(verdicts.length, 0);
  assert.match(page.url(), /incident-story-1\?review=1/);
  await page.evaluate(() => document.activeElement.blur());
  const atUrl = (pattern) => page.waitForFunction((source) => new RegExp(source).test(location.href), pattern.source).catch((error) => { throw new Error(`${pattern} not reached; at ${page.url()}; ${error.message}`); });
  await page.keyboard.press("e");
  await atUrl(/incident-q-5\?review=1/);
  assert.deepEqual(verdicts, [["incident-story-1", "reviewed"]]);
  await page.waitForFunction(() => document.activeElement?.matches(".story-heading h1"));
  assert.match(await page.title(), /SurvNG$/);
  assert.equal(await sections.locator('button[aria-expanded="true"]').count(), 0, "a new incident starts with its sections collapsed");
  await page.getByRole("region", { name: "Review", exact: true }).waitFor();
  await page.keyboard.press("j");
  await atUrl(/incident-q-6\?review=1/);
  assert.equal(verdicts.length, 1);
  await page.keyboard.press("k");
  await atUrl(/incident-q-5\?review=1/);
  await page.goBack();
  await atUrl(/incident-q-6/);
  await page.getByRole("button", { name: "Exit review" }).click();
  assert.equal(await page.getByRole("region", { name: "Review", exact: true }).count(), 0);
  await page.keyboard.press("e");
  await page.waitForTimeout(300);
  assert.equal(verdicts.length, 1);
  assert.deepEqual(errors, []);
  await page.close();
}

// Generating a title is an explicit action, including while the incident is ongoing.
async function titleChecks() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const incident = storyIncident();
  const builtTitle = "Car arrives, person walks to Front Door";
  const aiTitle = "Car pulls in and a person walks to the front door";
  const ready = () => ({ incident_id: incident.incident_id, status: "ready", title: aiTitle, revision: incident.revision, current: true });
  let reply = { json: ready() };
  let saved = null;
  let requestCount = 0;
  let ongoing = false;
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: {
      incident: { ...incident, ai_title: saved?.title, ai_title_revision: saved?.revision },
      notification: { state: ongoing ? "active" : "complete" }, camera_name: "Front Driveway" } });
    if (path.endsWith("/ai-review") && saved && saved.revision < incident.revision) {
      return route.fulfill({ json: { incident_id: incident.incident_id, revision: incident.revision, status: "available",
        previous_review: { ...saved, summary: "The visitor walked from the driveway to the entrance." } } });
    }
    if (path.endsWith("/incident-story-1/title")) {
      if (reply.json?.status === "ready") saved = reply.json;
      requestCount++;
      return route.fulfill(reply);
    }
    return route.fulfill({ json: {} });
  });
  const url = `${origin}/survng/incidents/incident-story-1`;
  const heading = (name) => page.getByRole("heading", { level: 1, name, exact: true });
  const generate = page.getByRole("button", { name: "Generate AI incident title", exact: true });
  await page.goto(url);
  await heading(builtTitle).waitFor();
  await generate.waitFor();
  assert.equal(requestCount, 0, "opening an incident does not request a title");
  await generate.click();
  await heading(aiTitle).waitFor();
  assert.equal(requestCount, 1);
  assert.equal(await heading(aiTitle).getAttribute("title"), null);
  await page.addInitScript(() => {
    window.incidentHeadings = [];
    new MutationObserver(() => {
      const title = document.querySelector(".story-title-row h1")?.textContent;
      if (title) window.incidentHeadings.push(title);
    }).observe(document, { childList: true, subtree: true, characterData: true });
  });

  await page.reload();
  await heading(aiTitle).waitFor();
  assert.equal(requestCount, 1, "reopening restores the saved title without requesting generation");
  assert.deepEqual(await page.evaluate(() => [...new Set(window.incidentHeadings)]), [aiTitle], "first paint uses the saved incident title");

  incident.revision++;
  ongoing = true;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.getByText("Ongoing", { exact: true }).waitFor();
  assert.ok(await heading(aiTitle).isVisible(), "new evidence keeps the last saved title");
  await page.reload();
  await page.getByText("The visitor walked from the driveway to the entrance.").waitFor();
  assert.ok(await page.getByRole("button", { name: "Update review" }).isVisible(), "reopening after correction restores the previous review");
  reply = { json: ready() };
  await page.getByRole("button", { name: "Update AI incident title" }).click();
  await page.getByRole("button", { name: "AI incident title generated", exact: true }).waitFor();
  await heading(aiTitle).waitFor();
  assert.equal(requestCount, 2, "a reviewer can request a title for the ongoing revision");

  saved = null;
  for (const [response, message] of [
    [{ json: { status: "disabled" } }, "AI incident titles are disabled."],
    [{ json: { status: "busy" } }, "AI title service is busy. Try again shortly."],
    [{ json: { status: "failed", message: "AI title unavailable" } }, "AI title unavailable"],
    [{ json: { status: "failed", message: "AI provider needs setup" } }, "AI provider needs setup"],
    [{ status: 500, json: {} }, "AI title unavailable"],
  ]) {
    reply = response;
    const before = requestCount;
    await page.goto(url);
    await heading(builtTitle).waitFor();
    await generate.click();
    await page.getByText(message, { exact: false }).waitFor();
    assert.equal(requestCount, before + 1);
    assert.equal(await heading(builtTitle).isVisible(), true);
  }
  assert.deepEqual(errors, []);
  await page.close();
}

// Viewers cannot record verdicts, so a review link opens the plain page.
async function viewerChecks() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: true, user: { username: "guest", role: "viewer" } } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident: storyIncident(), notification: { state: "complete" }, camera_name: "Front Driveway" } });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queueFor("incident-story-1") });
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/incident-story-1?review=1`);
  await page.getByRole("heading", { level: 1, name: "Car arrives, person walks to Front Door" }).waitFor();
  assert.equal(await page.getByRole("region", { name: "Review", exact: true }).count(), 0);
  assert.equal(await page.getByRole("button", { name: /Review mode|Exit review/ }).count(), 0);
  await sightingsToggle(page).click();
  await page.locator(".story-card", { hasText: "Dog" }).click();
  await page.getByText("Only an administrator can correct objects.").waitFor();
  assert.deepEqual(errors, []);
  await page.close();
}

// Follow skips a camera with no recording; Auto theme on a dark OS keeps dark ink;
// an AI wording of an older revision does not replace the built-in title.
async function followThemeChecks() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "dark" });
  await page.addInitScript(() => localStorage.setItem("survng.theme", "auto"));
  let drivewayMode = "empty";
  const windowStarts = [];
  // 15-minute windows: the story's Front Door interval is moved to cross one.
  const BOUNDARY = Math.ceil((BASE + 60) / 900) * 900;
  const crossing = storyIncident();
  const door = crossing.scene_objects.find((object) => object.id === "object-person").visible_intervals[1];
  door.start_at = new Date((BOUNDARY - 30) * 1000).toISOString();
  door.end_at = new Date((BOUNDARY + 40) * 1000).toISOString();
  crossing.end_at = door.end_at; crossing.last_epoch = BOUNDARY + 40;
  crossing.episodes[1].end_at = door.end_at;
  const doorSightings = crossing.scene_objects.find((object) => object.id === "object-person").observations.filter((item) => item.camera_id === "front-door");
  doorSightings.forEach((item, index) => { item.captured_at = new Date((BOUNDARY - 25 + index * 25) * 1000).toISOString(); });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident: drivewayMode === "boundary" ? crossing : storyIncident(), notification: { state: "complete" }, camera_name: "Front Driveway" } });
    if (path.endsWith("/title")) return route.fulfill({ json: { incident_id: "incident-story-1", status: "ready", title: "Old wording", revision: 6, current: false } });
    if (path.includes("/recordings/window")) {
      const start = Number(url.searchParams.get("start_epoch")), end = Number(url.searchParams.get("end_epoch"));
      // The usual failure: main errors while the (unrecorded) sub stream answers empty.
      if (path.includes("/front-driveway/") && drivewayMode === "error" && url.searchParams.get("source") !== "live") return route.fulfill({ status: 500, json: {} });
      // A clip crossing a window boundary, recorded only in the later window.
      if (drivewayMode === "boundary" && path.includes("/front-door/")) {
        windowStarts.push(start);
        const rows = start >= BOUNDARY ? [{ start_epoch: start, end_epoch: end, duration_seconds: end - start, name: "segment" }] : [];
        return route.fulfill({ json: { camera_id: "front-door", source: "main", start_epoch: start, end_epoch: end, recordings: rows } });
      }
      const recordings = path.includes("/front-driveway/") ? [] : [{ start_epoch: start, end_epoch: end, duration_seconds: end - start, name: "segment" }];
      return route.fulfill({ json: { camera_id: "x", source: "main", start_epoch: start, end_epoch: end, recordings } });
    }
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/incident-story-1`);
  await page.getByRole("heading", { level: 1, name: "Car arrives, person walks to Front Door" }).waitFor();
  const staleTitle = page.waitForResponse((response) => response.url().endsWith("/incident-story-1/title"));
  await page.getByRole("button", { name: "Generate AI incident title" }).click();
  await staleTitle;
  await page.waitForFunction(() => !document.querySelector(".story-heading button")?.disabled);
  assert.equal(await page.getByText("Old wording").count(), 0);
  await sightingsToggle(page).click();
  assert.equal(await page.locator(".story-uncertain-tag").evaluate((el) => getComputedStyle(el).color), "rgb(196, 181, 253)");
  await page.locator(".story-card", { hasText: "Person" }).click();
  await page.getByRole("button", { name: "Follow Person" }).click();
  await page.waitForFunction(() => document.querySelector(".story-frame .incident-recording-player")?.dataset.cameraId === "front-door");
  assert.match(await page.locator(".story-frame [role=status]").innerText(), /No recording on Front Driveway; switched to Front Door/);
  // A failed request is not an empty recording: Follow stays on that camera.
  drivewayMode = "error";
  await page.reload();
  await sightingsToggle(page).click();
  await page.locator(".story-card", { hasText: "Person" }).click();
  await page.getByRole("button", { name: "Follow Person" }).click();
  await page.locator(".story-frame .incident-recording-player").getByText("No recording window found").waitFor();
  await page.waitForTimeout(500);
  assert.equal(await page.locator(".story-frame .incident-recording-player").getAttribute("data-camera-id"), "front-driveway");
  // Following into a clip that crosses a window boundary finds the later recording.
  drivewayMode = "boundary";
  await page.reload();
  await sightingsToggle(page).click();
  await page.locator(".story-card", { hasText: "Person" }).click();
  await page.getByRole("button", { name: "Follow Person" }).click();
  await page.waitForFunction(() => document.querySelector(".story-frame .incident-recording-player")?.dataset.cameraId === "front-door");
  for (let attempt = 0; attempt < 50 && !windowStarts.includes(BOUNDARY); attempt += 1) await page.waitForTimeout(100);
  assert.ok(windowStarts.includes(BOUNDARY - 900) && windowStarts.includes(BOUNDARY), JSON.stringify(windowStarts));
  // (The fixture's segment has no real media, so playback itself is not checked here.)
  await page.waitForTimeout(500);
  assert.equal(await page.locator(".story-frame .incident-recording-player").getAttribute("data-camera-id"), "front-door");
  assert.doesNotMatch(await page.locator(".story-frame [role=status]").innerText(), /No recording on Front Door/);
  assert.deepEqual(errors, []);
  await page.close();
}

async function stillEvidenceChecks() {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, timezoneId: "America/New_York", hasTouch: true });
  page.setDefaultTimeout(5000);
  const incident = storyIncident();
  const person = incident.scene_objects.find((object) => object.id === "object-person");
  const sighting = person.observations.find((observation) => observation.id === "obs-person-door-47");
  for (const observation of person.observations) observation.snapshot_available = false;
  sighting.confidence = 0.99;
  delete incident.snapshot_observation_id;
  delete incident.snapshot_url;
  incident.snapshot_path = "available";
  incident.snapshot_captured_at = new Date((BASE + 30.5) * 1000).toISOString();
  const requests = [];
  const original = Promise.withResolvers();
  const originalRequested = page.waitForRequest((request) => new URL(request.url()).pathname.endsWith("/events/930/snapshot.jpg"));
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, notification: { state: "complete" } } });
    if (path.endsWith("/preview.jpg")) {
      if (route.request().resourceType() === "fetch") requests.push([path, Number(url.searchParams.get("epoch")), url.searchParams.get("source")]);
      if (url.searchParams.get("source") === "main") return route.fulfill({ status: 500 });
      return route.fulfill({
        contentType: "image/svg+xml", body: svg,
        headers: { "X-SurvNG-Actual-Timestamp": String(BASE + 48) },
      });
    }
    if (path.endsWith("/snapshot.jpg")) return original.promise.then(() => route.fulfill({
      contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="3840" height="2160"/>',
    }));
    if (path.endsWith("/thumbnail.jpg") || path.endsWith("/snapshot")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/${incident.incident_id}`, { waitUntil: "domcontentloaded" });
  const frame = page.locator(".story-frame");
  await frame.getByText("Best frame", { exact: false }).waitFor();
  const picture = frame.locator(".story-frame-image");
  await originalRequested; // The upgrade starts before any zoom gesture.
  assert.equal(await picture.locator("img:visible").evaluate((image) => image.naturalWidth), 1280,
    "the lower-resolution cover is visible while the original is in flight");
  await picture.hover();
  await page.mouse.wheel(0, -240);
  await frame.locator(".story-frame-image.zoomed").waitFor();
  original.resolve();
  await picture.locator('img:visible[src*="/snapshot.jpg"]').waitFor();
  const source = await picture.locator("img").evaluate(async (image) => {
    await image.decode();
    return { path: new URL(image.currentSrc).pathname, width: image.naturalWidth };
  });
  const download = await frame.getByRole("link", { name: "Download snapshot" }).getAttribute("href");
  assert.deepEqual(source, { path: new URL(download, origin).pathname, width: 3840 }, "zoom uses the original saved event snapshot");
  assert.match(await frame.locator(".story-frame-chips time").getAttribute("datetime", { timeout: 1000 }), /15:24:50\.500Z/);
  await sightingsToggle(page).click();
  await page.locator(".story-card", { hasText: "Person" }).click();
  await frame.getByText("Nearby recording frame", { exact: false }).waitFor();
  assert.deepEqual(requests.map(([, epoch, source]) => [epoch, source]), [[BASE + 47, "main"], [BASE + 47, "live"]]);
  assert.match(requests[0][0], /\/front-door\//);
  // No analysed frame matches this picture, so nothing is drawn as observed;
  // the followed person is marked with an estimate only.
  assert.equal(await frame.locator(".story-box:not(.estimated)").count(), 0);
  assert.equal(await frame.locator(".story-box.person.estimated").count(), 1);
  assert.equal(await page.locator(".story-object-scores tbody tr").count(), 0, "an estimated position is not a detection from the decoded image");
  assert.match(await frame.locator(".story-frame-chips time").getAttribute("datetime"), /15:25:08\.000Z/);
  assert.match(await page.getByRole("link", { name: "View in Timeline" }).getAttribute("href"), /source=live/);
  await page.close();
}

async function reviewLayoutChecks() {
  const page = await browser.newPage({ viewport: { width: 1366, height: 768 } });
  const incident = storyIncident();
  incident.continuity_uncertain = true;
  let disconnected = false;
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return disconnected
      ? route.fulfill({ status: 503, json: {} })
      : route.fulfill({ json: { incident, notification: { state: "complete" } } });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queueFor(incident.incident_id) });
    if (path.endsWith("/snapshot")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/${incident.incident_id}?review=1`);
  await page.getByRole("button", { name: "Reviewed", exact: true }).waitFor();
  async function checkDesktopColumns() {
    const pane = await page.locator(".story-aside").boundingBox();
    const section = await page.locator(".story-sections").boundingBox();
    const picture = await page.locator(".story-frame").boundingBox();
    assert.ok(section.x >= picture.x + picture.width && Math.abs(section.x - pane.x) <= 1,
      "the four sections share the right-hand column with the incident details");
    assert.ok(pane.width <= 320, `right pane should be at most 320 px, got ${pane.width}`);
  }
  const initial = await page.locator(".story-frame").boundingBox();
  assert.ok(initial.y + initial.height <= 768, "the player fits in desktop Review mode");
  await checkDesktopColumns();
  await page.setViewportSize({ width: 1000, height: 768 });
  disconnected = true;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.getByRole("button", { name: "Retry" }).waitFor();
  await page.waitForFunction(() => document.querySelector(".story-frame").getBoundingClientRect().bottom <= innerHeight);
  disconnected = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await page.getByRole("button", { name: "Retry" }).waitFor({ state: "detached" });
  await page.getByRole("button", { name: "Exit review" }).click();
  await page.setViewportSize({ width: 2560, height: 1440 });
  await page.evaluate(() => window.scrollTo(0, 0));
  await checkDesktopColumns();
  async function checkTallViewport() {
    assert.equal(await page.getByRole("link", { name: "Open in the incident list" }).count(), 0);
    const section = await page.locator(".story-layout").boundingBox();
    const spaceBelow = 1440 - (section.y + section.height);
    assert.ok(spaceBelow >= 0 && spaceBelow <= 48, `collapsed evidence controls should leave at most 48 px of bottom space, got ${spaceBelow}`);
    const before = await page.locator(".story-frame").boundingBox();
    const trailToggle = page.locator(".story-sections").getByRole("button", { name: "Trail", exact: true });
    await trailToggle.click();
    assert.equal((await page.locator(".story-frame").boundingBox()).height, before.height, "expanding evidence should keep the player height");
    await trailToggle.click();
  }
  await checkTallViewport();
  incident.speech = { segments: 1, windows: [{ camera_id: incident.camera_id, start_at: incident.start_at, end_at: incident.end_at }] };
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  const speech = page.locator(".story-sections").getByRole("button", { name: "Speech", exact: true });
  await speech.waitFor();
  assert.deepEqual((await page.locator(".story-section-header h2").allTextContents()).slice(0, 2), ["Speech", "Sightings (3)"]);
  assert.equal(await speech.getAttribute("aria-expanded"), "false");
  await checkTallViewport();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => window.scrollTo(0, 0));
  await speech.click();
  await page.getByRole("region", { name: "Speech during this incident" }).waitFor();
  await sightingsToggle(page).click();
  assert.equal(await speech.getAttribute("aria-expanded"), "false");
  await page.waitForFunction(() => {
    const card = document.querySelector(".story-card").getBoundingClientRect();
    const bottomNav = document.querySelector(".mobile-workspace-nav").getBoundingClientRect();
    return card.bottom <= bottomNav.top;
  });
  await page.locator(".story-card", { hasText: "Person" }).click();
  const selectedCard = page.locator(".story-card.selected");
  const mobileDetails = page.getByRole("complementary", { name: "Selected sighting" });
  await mobileDetails.getByRole("button", { name: "Correct this object" }).waitFor();
  const belowCard = await selectedCard.evaluate((card) => {
    const context = card.parentElement.querySelector(".story-sighting-context");
    return context.getBoundingClientRect().top - card.getBoundingClientRect().bottom;
  });
  assert.ok(belowCard >= 0 && belowCard <= 12, "mobile sighting details open directly below their image");
  assert.ok(await page.getByText("Some sightings may show the same subject.", { exact: true }).isVisible());
  await page.getByRole("button", { name: "Clear selection" }).press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "Sightings (3)");
  await page.locator(".story-card", { hasText: "Person" }).press("Enter");
  await mobileDetails.getByRole("button", { name: "Correct this object" }).press("Enter");
  await page.waitForFunction(() => {
    const heading = document.activeElement;
    if (heading?.textContent !== "Correct this object" || heading.tagName !== "H2") return false;
    const box = heading.getBoundingClientRect();
    return box.top >= 0 && box.bottom <= innerHeight;
  });
  assert.ok(await page.getByRole("heading", { name: "Observed objects" }).isVisible(), "object summary remains available while editing");
  await page.close();
}

// The panel beside the picture has settled: no roll running and the same height
// over two frames. A switch starts its roll a frame after the content changes,
// so "no animation running" alone can be read in between, mid-switch.
async function asideSettled(page) {
  await page.evaluate(() => new Promise((resolve, reject) => {
    const aside = document.querySelector(".story-aside");
    if (!aside) { reject(new Error("no side panel")); return; }
    const giveUp = setTimeout(() => reject(new Error("the side panel did not settle")), 5000);
    let last = aside.getBoundingClientRect().height, steady = 0;
    const tick = () => {
      const height = aside.getBoundingClientRect().height;
      steady = !aside.getAnimations().length && Math.abs(height - last) < 0.5 ? steady + 1 : 0;
      last = height;
      if (steady >= 2) { clearTimeout(giveUp); resolve(); } else requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }));
}

async function reviewToolsChecks() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const incident = storyIncident();
  const posts = [];
  let failStart = false;
  // Side Yard never got a job; the other views are done.
  const episodes = incident.episodes.map((episode) => ({ episode_id: episode.id, camera_id: episode.camera_id, admission: episode.camera_id === "side-yard" ? null : "automatic",
    status: episode.camera_id === "side-yard" ? "unavailable" : "complete", startable: episode.camera_id === "side-yard", can_start: episode.camera_id === "side-yard" }));
  let analysis = { status: "partial", mode: "eager", enabled: false, remaining: 0, episodes };
  // A 4:3 picture, while the fixture's detection frames are 16:9.
  const tall = '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600"><rect width="800" height="600" fill="#30483d"/></svg>';
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" } });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queueFor(incident.incident_id) });
    if (path.endsWith("/analysis")) {
      if (route.request().method() === "POST") {
        posts.push(url.search);
        if (failStart) return route.fulfill({ status: 500, json: {} });
        if (url.searchParams.get("start") === "true") {
          analysis = { ...analysis, status: "queued", enabled: true, episodes: episodes.map((episode) => episode.camera_id === "side-yard"
            ? { ...episode, admission: "demand", status: "queued", startable: false, can_start: false } : episode) };
        }
      }
      return route.fulfill({ json: analysis });
    }
    if (path.includes("/incidents/observations/") || path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: tall });
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/${incident.incident_id}`);
  await page.getByRole("heading", { name: "Observed objects" }).waitFor();

  assert.equal(await page.getByRole("region", { name: "Storyline" }).count(), 0);
  assert.equal(await page.getByText("Activity, alert policy and corrections", { exact: true }).count(), 0);

  // The picture is shown in its own 4:3 shape, not stretched to the 16:9 detection frame.
  await page.waitForFunction(() => { const image = document.querySelector(".story-frame-image img"); return image?.complete && image.naturalWidth === 800; });
  await page.waitForFunction(() => { const box = document.querySelector(".story-frame-image").getBoundingClientRect(); return Math.abs(box.width / box.height - 4 / 3) < 0.02; });

  // The view that was never analyzed says so on a button; pressing it asks for the work.
  const chip = page.getByRole("button", { name: /Side Yard not analyzed/ });
  await chip.waitFor();
  assert.equal(await page.locator(".story-chip.action").count(), 1, "finished views offer nothing to start");
  // A start that fails says so and leaves the button to press again.
  failStart = true;
  await chip.click();
  await page.getByText("Could not start the analysis", { exact: false }).waitFor();
  await chip.waitFor();
  // Focus is back on the button that is still there.
  await page.waitForFunction(() => document.activeElement?.classList.contains("story-chip"));
  failStart = false;
  await chip.click();
  await page.locator(".story-chip", { hasText: "Side Yard analysis queued" }).waitFor();
  assert.deepEqual(posts, ["?start=true", "?start=true"]);
  assert.equal(await page.locator(".story-chip.action").count(), 0);
  await page.waitForFunction(() => document.activeElement?.classList.contains("story-chips"));

  // Each disclosure belongs to the selected image; opening or editing it leaves the object list in place.
  await sightingsToggle(page).click();
  const card = page.locator(".story-card").first();
  const row = card.locator("..");
  const panel = row.locator(".story-sighting-panel");
  // Seek the animated grid track to verify both directions independently of frame timing.
  async function sampleSlide() {
    return card.evaluate(async (button) => {
      const body = document.getElementById(button.getAttribute("aria-controls"));
      const start = body.clientHeight;
      button.click();
      await Promise.resolve();
      const slide = body.getAnimations().find((animation) => animation.transitionProperty === "grid-template-rows");
      slide.pause();
      slide.currentTime = slide.effect.getTiming().duration / 2;
      const middle = body.clientHeight;
      slide.finish();
      return [start, middle, body.clientHeight];
    });
  }
  const opening = await sampleSlide();
  assert.ok(opening[0] < opening[1] && opening[1] < opening[2], `sighting expands smoothly: ${opening}`);
  const aside = row.getByRole("complementary", { name: "Selected sighting" });
  const correct = aside.getByRole("button", { name: "Correct this object" });
  await correct.click();
  const correction = panel.getByRole("region", { name: "Correct this object" });
  const labelToggle = correction.getByRole("button", { name: "Change label" });
  await labelToggle.waitFor();
  const before = (await correction.boundingBox()).height;
  await labelToggle.click();
  await correction.getByLabel("New label").waitFor();
  const formSize = await correction.evaluate((element) => ({ visible: element.clientHeight, content: element.scrollHeight,
    height: element.getBoundingClientRect().height }));
  assert.ok(formSize.height > before, "the panel grows to fit the label editor");
  assert.equal(formSize.visible, formSize.content, "all correction controls fit without an inner scrollbar");
  await labelToggle.click();
  await correction.getByRole("button", { name: "Back to path" }).click();
  await correct.waitFor();
  assert.equal(await correct.evaluate((button) => document.activeElement === button), true);
  await page.waitForFunction(() => !document.querySelector(".story-sighting-context")?.getAnimations().length);
  const closing = await sampleSlide();
  assert.ok(closing[0] > closing[1] && closing[1] > closing[2], `sighting collapses smoothly: ${closing}`);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await card.click();
  assert.equal(await panel.evaluate((element) => element.getAnimations().length), 0);
  await page.getByRole("button", { name: "Clear selection" }).click();
  await page.getByRole("complementary", { name: "Incident details" }).getByRole("heading", { name: "Observed objects" }).waitFor();
  assert.deepEqual(errors, []);
  await page.close();
}

// On-demand mode: opening the incident asks for nothing; the chip's button does.
async function onDemandStartChecks() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const incident = storyIncident();
  const posts = [];
  let analysis = { status: "deferred", mode: "on_demand", enabled: true, remaining: 1,
    episodes: incident.episodes.map((episode) => ({ episode_id: episode.id, camera_id: episode.camera_id, admission: episode.camera_id === "side-yard" ? "deferred" : "automatic",
      status: episode.camera_id === "side-yard" ? "deferred" : "complete", startable: false, can_start: episode.camera_id === "side-yard" })) };
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" } });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queueFor(incident.incident_id) });
    if (path.endsWith("/analysis")) {
      if (route.request().method() === "POST") {
        posts.push(url.search);
        analysis = { ...analysis, status: "queued", remaining: 0, episodes: analysis.episodes.map((episode) => episode.status === "deferred" ? { ...episode, admission: "demand", status: "queued", can_start: false } : episode) };
      }
      return route.fulfill({ json: analysis });
    }
    if (path.includes("/incidents/observations/") || path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/${incident.incident_id}`);
  const chip = page.getByRole("button", { name: /Side Yard analysis pending/ });
  await chip.waitFor();
  // Long enough for the first status reads; an automatic start would have posted by now.
  await page.waitForTimeout(1500);
  assert.deepEqual(posts, [], "opening the incident starts nothing");
  assert.equal(await page.getByRole("button", { name: "Analyze extra details" }).count(), 0, "the chip is the one control");
  await chip.click();
  await page.locator(".story-chip", { hasText: "Side Yard analysis queued" }).waitFor();
  assert.deepEqual(posts, ["?start=true"]);
  await page.close();
}

// Measured once the phone layout's playback drawer has finished sliding.
async function settledTransitions(page) {
  await page.waitForFunction(() => document.getAnimations().every((animation) => !(animation instanceof CSSTransition)));
}

async function checkHudGeometry(frame) {
  await settledTransitions(frame.page());
  const { bounds, tools, media, drawer, controls } = await frame.evaluate((element) => {
    const buttons = element.querySelectorAll(".story-frame-tools :is(button, a), .story-technical > summary, .incident-recording-controls button, .incident-recording-close, .fisheye-view-controls button");
    return {
      bounds: element.getBoundingClientRect().toJSON(),
      tools: element.querySelector(".story-frame-tools").getBoundingClientRect().toJSON(),
      media: element.querySelector(".story-frame-media").getBoundingClientRect().toJSON(),
      drawer: element.querySelector(".story-frame-drawer.open")?.getBoundingClientRect().toJSON() || null,
      controls: Array.from(buttons, (button) => ({
        label: button.getAttribute("aria-label") || button.textContent.trim(),
        ...button.getBoundingClientRect().toJSON(),
      })).filter((button) => button.width && button.height),
    };
  });
  assert.ok(Math.abs(tools.top - bounds.top - 7) <= 1 && Math.abs(bounds.right - tools.right - 9) <= 1,
    "still and playback HUDs share the top-right inset");
  assert.ok(tools.bottom <= media.top, "the HUD sits above the image");
  if (await frame.page().evaluate(() => matchMedia("(max-width: 760px)").matches)) {
    assert.ok(media.height >= 180, "wrapped mobile controls leave space for the still image and playback");
  }
  const info = controls.find((control) => control.label === "Technical details");
  if (drawer?.height) {
    // Phone playback: the controls slide out under the video; technical details stays on the video.
    assert.ok(Math.abs(bounds.right - info.right - 9) <= 1 && Math.abs(drawer.top - info.bottom - 8) <= 1,
      "technical details sits at the video's lower-right inset, above the playback drawer");
    assert.ok(controls.some((control) => control.label === "Pause recording" || control.label === "Play recording") 
      && controls.filter((control) => /recording|10 seconds/.test(control.label)).every((control) => control.top >= drawer.top),
      "playback controls are in the drawer under the video");
  } else {
    assert.ok(Math.abs(bounds.right - info.right - 9) <= 1 && Math.abs(bounds.bottom - info.bottom - 9) <= 1,
      "technical details sits at the lower-right HUD inset");
  }
  for (const [index, control] of controls.entries()) {
    assert.equal(control.height, controls[0].height, `${control.label} has the same height as ${controls[0].label}`);
    assert.ok(control.left >= bounds.left && control.right <= bounds.right
      && control.top >= bounds.top && control.bottom <= bounds.bottom, `${control.label} fits inside the incident frame`);
    for (const other of controls.slice(0, index)) {
      assert.ok(control.right <= other.left || control.left >= other.right
        || control.bottom <= other.top || control.top >= other.bottom, `${control.label} overlaps ${other.label}`);
    }
  }
}

// Moved from the old incident viewer: replay analysis, related incidents, zones and zoom.
// Each control shows when its data exists, is off with a reason (or absent) when it does not,
// and nothing here asks for incident analysis.
async function viewerToolsChecks(width) {
  for (const withData of [false, true]) {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    page.setDefaultTimeout(10000);
    // Visual search covers the last 30 days only for an incident within them. The browser's clock starts
    // an hour after this one, whatever the real date, and runs on from there with its timers.
    await page.clock.install({ time: (BASE + 3600) * 1000 });
    const errors = [], posts = [], relatedRequests = [], traceRequests = [], visualSearches = [], chats = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const incident = storyIncident();
    // With data: a saved snapshot and searchable sightings. Without: neither, and a viewer's session.
    if (withData) incident.snapshot_path = "available";
    else for (const object of incident.scene_objects) object.source_event_id = null;
    if (withData) incident.events[0].object_tracking = { state: "complete", frame_width: 1280, frame_height: 720, sample_fps: 2,
      window_start_epoch: BASE, window_end_epoch: BASE + 60, analyzed_through: new Date((BASE + 45) * 1000).toISOString(),
      tracks: [{ track_id: 1, label: "car", box: { x1: 154, y1: 288, x2: 486, y2: 533 } }] };
    const config = withData ? { detector: { depth: { enabled: true, model_path: "/models/depth.xml" } }, cameras: [{ id: "front-driveway", live_view: { lens: { projection: "fisheye" } }, zones: [
      { name: "Driveway", points: [{ x: .05, y: .55 }, { x: .6, y: .5 }, { x: .7, y: .95 }] },
      { name: "Street", behavior: "ignore", points: [{ x: .6, y: .2 }, { x: .98, y: .2 }, { x: .98, y: .45 }] }] }] } : { detector: {}, cameras: [] };
    await page.route("**/api/**", async (route) => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      if (route.request().method() === "POST") posts.push(path);
      if (path.endsWith("/auth/session")) return route.fulfill({ json: withData ? { enabled: false }
        : { enabled: true, user: { id: "u2", username: "viewer", display_name: "Viewer", role: "viewer" } } });
      if (path.endsWith("/cross-camera-trace")) {
        traceRequests.push(path + url.search);
        return withData
          ? route.fulfill({ json: { summary: "One match on another camera.", matches: [{ event_id: 931, camera_id: "front-door", start_at: incident.start_at, match_strength: "appearance_similarity", appearance_similarity: .8 }], limitations: [] } })
          : route.fulfill({ status: 503, json: { detail: "Cross-camera trace is busy" } });
      }
      if (path.endsWith("/semantic-search/visual")) {
        visualSearches.push(JSON.parse(route.request().postData() || "{}"));
        return route.fulfill({ json: { results: [] } });
      }
      if (path.endsWith("/assistant/status")) return route.fulfill({ json: { configured: true, fast_model: "test", reasoning_model: "test" } });
      if (path.endsWith("/assistant/chat")) {
        chats.push(JSON.parse(route.request().postData() || "{}"));
        return route.fulfill({ json: { message: "The car arrived and stayed." } });
      }
      if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
      if (path.endsWith("/api/config")) return route.fulfill({ json: config });
      if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" } });
      if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queueFor(incident.incident_id) });
      if (path.endsWith("/related-incidents")) {
        relatedRequests.push(path + url.search);
        return route.fulfill({ json: { matches: [931, 932].map((id) => ({ event_id: id, camera_id: "front-door", created_at: incident.start_at, visually_similar: true })) } });
      }
      if (path.endsWith("/api/events/931")) return route.fulfill({ json: { id: 931, camera_id: "front-door",
        objects: [{ label: "bicycle", confidence: .94, snapshot_detection_confidence: .73 },
          { label: "bus", confidence: .82, snapshot_visible: false }] } });
      if (path.includes("/incidents/by-event/")) return route.fulfill({ json: { ...incident, id: "incident-related", incident_id: "incident-related", representative_event_id: 931 } });
      if (path.includes("/recordings/window")) {
        const start = Number(url.searchParams.get("start_epoch")), end = Number(url.searchParams.get("end_epoch"));
        return route.fulfill({ json: { camera_id: "front-driveway", source: "main", start_epoch: start, end_epoch: end, recordings: [{ start_epoch: start, end_epoch: end, duration_seconds: end - start, name: "segment" }] } });
      }
      if (path.includes("/incidents/observations/") || path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
      return route.fulfill({ json: {} });
    });
    await page.goto(`${origin}/survng/incidents/${incident.incident_id}`);
    const picture = page.locator(".story-frame-image");
    await picture.waitFor();
    await page.waitForTimeout(300);

    const frame = page.getByRole("region", { name: "Incident evidence" });
    const hud = frame.locator(".story-frame-tools");
    const modes = hud.getByRole("group", { name: "Replay analysis mode" });
    const play = hud.getByRole("button", { name: "Play incident", exact: true });
    await play.waitFor();
    await checkHudGeometry(frame);
    const technical = frame.locator("details.story-technical");
    const tracks = modes.getByRole("button", { name: "Tracks" });
    const depth = modes.getByRole("button", { name: "Depth" });
    assert.equal(await tracks.isEnabled(), withData);
    assert.equal(await depth.isEnabled(), withData);
    if (!withData) {
      assert.match(await tracks.getAttribute("title"), /No stored tracks/);
      assert.match(await depth.getAttribute("title"), /depth estimation/);
    } else {
      await depth.click();
      await hud.getByRole("group", { name: "Depth overlay layers" }).getByRole("button", { name: "Heatmap" }).click();
      await checkHudGeometry(frame);
      await tracks.click();
      assert.equal(await hud.getByRole("group", { name: "Depth overlay layers" }).count(), 0);
      await technical.locator("summary").click();
      await technical.getByRole("progressbar", { name: "Tracking analysis coverage" }).waitFor();
      assert.match(await technical.innerText(), /analyzed through .* 1 stored track · 2 FPS/);
      await technical.locator("summary").click();
      const phone = width <= 760;
      // The video and the camera/time chips above it, which must not move on a phone.
      const mediaTop = async () => {
        await settledTransitions(page);
        return frame.evaluate((element) => [".story-frame-media", ".story-frame-chip"]
          .map((selector) => Math.round(element.querySelector(selector).getBoundingClientRect().top)).join(","));
      };
      const stillTop = phone ? await mediaTop() : null;
      await play.click();
      await page.locator('.story-frame .incident-recording-player[data-analysis-mode="tracks"]').waitFor();
      if (phone) assert.equal(await mediaTop(), stillTop, "the video stays put when the playback drawer slides out");
      // On a phone the pressed mode button shows the mode; the chip would wrap a new line.
      await page.locator(".story-frame-chip", { hasText: "Tracks" }).waitFor({ state: phone ? "attached" : "visible" });
      if (phone) assert.equal(await tracks.getAttribute("aria-pressed"), "true");
      await depth.click();
      await checkHudGeometry(frame);
      await modes.getByRole("button", { name: "Clean" }).click();
      await frame.locator('.incident-recording-player[data-analysis-mode="clean"]').waitFor();
      await checkHudGeometry(frame);
      if (phone) assert.equal(await mediaTop(), stillTop, "the video does not move when playback starts on a phone");
      await frame.getByRole("button", { name: "Close playback" }).click();
      if (phone) {
        await frame.locator(".story-frame-image").waitFor();
        assert.equal(await mediaTop(), stillTop, "the video does not move when playback stops on a phone");
        assert.equal(await frame.locator(".story-frame-drawer").evaluate((element) => element.getBoundingClientRect().height), 0, "the drawer closes");
      }
      await page.reload();
      await picture.waitFor();
      await page.waitForTimeout(300);
    }

    // Zones: a toggle on the picture only where the camera has zones.
    const zones = page.getByRole("button", { name: "Show zones" });
    if (!withData) assert.equal(await zones.count(), 0, "no zones, no toggle");
    else {
      await zones.click();
      assert.equal(await picture.locator(".snapshot-zone-layer polygon").count(), 2);
      await page.getByRole("button", { name: "Hide zones" }).click();
      assert.equal(await picture.locator(".snapshot-zone-layer").count(), 0);
    }

    // Zoom: the wheel zooms the picture, not the page; a double-click resets it.
    await picture.scrollIntoViewIfNeeded();
    const box = await picture.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    const scrollBefore = await page.evaluate(() => scrollY);
    await page.mouse.wheel(0, -240);
    await page.locator(".story-frame-image.zoomed").waitFor();
    assert.equal(await page.evaluate(() => scrollY), scrollBefore, "zooming does not scroll the page");
    // Away from the boxes: a searchable sighting's box is a button.
    await page.mouse.dblclick(box.x + box.width * .85, box.y + box.height * .3);
    await page.waitForFunction(() => !document.querySelector(".story-frame-image.zoomed"));

    // One Trail section holds the incident's frames and the linked sightings on
    // other cameras; both searches load only when it is expanded.
    const related = page.locator(".story-sections");
    const trail = related.getByRole("button", { name: "Trail", exact: true });
    assert.equal(relatedRequests.length + traceRequests.length, 0, "the trail is fetched only when expanded");
    await trail.click();
    assert.equal(await trail.getAttribute("aria-expanded"), "true");
    const evidenceImage = page.locator(".incident-detail-frame:not(.incident-trail-candidate) img").first();
    await evidenceImage.scrollIntoViewIfNeeded();
    const evidenceSize = await evidenceImage.boundingBox();
    async function checkThumbnailSize(image) {
      await image.scrollIntoViewIfNeeded();
      await image.evaluate((img) => img.decode());
      const size = await image.boundingBox();
      assert.ok(Math.abs(size.width - evidenceSize.width) <= 2 && Math.abs(size.height - size.width * 10 / 16) <= 1,
        `linked thumbnail ${size.width} × ${size.height} matches the ${evidenceSize.width} px evidence size`);
    }
    const tiles = related.locator(".incident-trail-candidate");
    await tiles.first().waitFor();
    // Both searches name event 931: it is listed once, with the stronger grade.
    assert.equal(await tiles.count(), 2);
    assert.equal(relatedRequests.length, 1);
    assert.equal(traceRequests.length, 1);
    assert.deepEqual(await related.locator(".incident-trail-group h3").allTextContents(), ["This incident", "Meanwhile elsewhere"]);
    await checkThumbnailSize(tiles.first().locator("img"));
    assert.match(await tiles.first().innerText(), withData ? /Front Door · During this incident[\s\S]*Appearance 80%/ : /Front Door · During this incident[\s\S]*Appearance/);
    assert.match(await tiles.first().getAttribute("aria-label"), /Front Door.*Appearance/);
    assert.equal(new URL(await tiles.first().locator("img").getAttribute("src"), origin).pathname, "/survng/api/events/931/thumbnail.jpg");
    if (withData) assert.equal(await related.getByRole("alert").count(), 0);
    else await related.getByRole("alert").filter({ hasText: "Cross-camera trace is busy" }).waitFor();
    await tiles.first().click();
    const relatedImage = frame.locator('.story-frame-image img[src*="/events/931/thumbnail.jpg"]:visible');
    await relatedImage.waitFor();
    const observedRows = page.locator(".story-object-scores tbody tr");
    await observedRows.filter({ hasText: "Bicycle73%" }).waitFor();
    assert.equal(await observedRows.count(), 1);
    assert.equal(await tiles.first().getAttribute("aria-pressed"), "true");
    assert.equal(await page.getByRole("dialog").count(), 0);
    assert.equal(await frame.locator(".story-frame-chip.strong").innerText(), "Front Door");
    assert.equal(await frame.locator(".story-box").count(), 0, "the anchor's detection boxes do not carry over");
    assert.equal(new URL(await hud.getByRole("link", { name: "Download snapshot" }).getAttribute("href"), origin).pathname,
      "/survng/api/events/931/thumbnail.jpg");
    await hud.getByRole("button", { name: "Original Incident" }).click();
    await relatedImage.waitFor({ state: "detached" });
    assert.equal(await tiles.first().getAttribute("aria-pressed"), "false");
    assert.match(page.url(), new RegExp(`/incidents/${incident.incident_id}$`), "the incident page stays open");

    // A sighting that can be searched can be followed on its own: both
    // searches then anchor on its event and name it.
    const follow = related.getByRole("group", { name: "Follow" });
    if (!withData) assert.equal(await follow.count(), 0, "nothing to follow without a searchable sighting");
    else {
      assert.deepEqual(await follow.getByRole("button").allTextContents(), ["Whole incident", "Car", "Person", "Dog"]);
      assert.equal(await follow.getByRole("button", { name: "Whole incident" }).getAttribute("aria-pressed"), "true");
      await follow.getByRole("button", { name: "Dog" }).click();
      await related.locator(".incident-trail-group", { hasText: "Other frames" }).waitFor();
      assert.equal(await follow.getByRole("button", { name: "Dog" }).getAttribute("aria-pressed"), "true");
      assert.match(traceRequests.at(-1), /\/by-event\/974\/cross-camera-trace\?object_label=dog&scene_object_id=object-dog&/);
      assert.match(relatedRequests.at(-1), /\/events\/974\/related-incidents\?hours=24&limit=16&scene_object_id=object-dog&object_label=dog$/);
      assert.equal(traceRequests.length, 2);
      const groupFrames = (name) => related.locator(".incident-trail-group", { hasText: name }).locator(".incident-detail-frame:not(.incident-trail-candidate)");
      assert.ok(await groupFrames("This incident").count() > 0, "the dog's own frames stay in the incident");
      assert.ok(await groupFrames("Other frames").count() > 0, "frames of other subjects are kept apart");
      await follow.getByRole("button", { name: "Whole incident" }).click();
      await related.locator(".incident-trail-group", { hasText: "Other frames" }).waitFor({ state: "detached" });
      await tiles.first().waitFor();
    }

    // Snapshot download: the representative event's saved snapshot, or disabled with a reason.
    const snapshot = page.locator(".story-frame-tools").getByRole(withData ? "link" : "button", { name: "Download snapshot" });
    await snapshot.waitFor();
    if (withData) {
      assert.equal(await snapshot.getAttribute("href"), "/survng/api/events/930/snapshot.jpg?download=true");
      assert.notEqual(await snapshot.getAttribute("download"), null);
    } else {
      assert.equal(await snapshot.isDisabled(), true);
      assert.match(await snapshot.getAttribute("title"), /no saved snapshot/);
    }

    // Technical details: closed by default; times, the shown boxes and the loaded picture's size.
    assert.equal(await technical.evaluate((details) => details.open), false, "technical details start closed");
    await technical.locator("summary").click();
    const technicalText = await technical.innerText();
    assert.doesNotMatch(technicalText, /\bEvents\b|Additional motion/);
    assert.match(technicalText, /Car: 154, 288 → 486, 533/);
    assert.match(technicalText, /Loaded image\s+1280 × 800 px/);
    await technical.locator("summary").click();

    // Clicking a box opens the sighting's own Find similar; without a searchable sighting no box is a button.
    const boxButtons = picture.locator(".story-box-hit");
    if (!withData) assert.equal(await boxButtons.count(), 0, "no searchable sighting, no box button");
    else {
      await picture.getByRole("button", { name: "Find similar to Car" }).click();
      const aside = page.getByRole("complementary", { name: "Selected sighting" });
      // With no Smart Search status, the default 30-day window is searched first.
      await aside.getByText("No similar incidents in the last 30 days.").waitFor();
      assert.equal(await aside.getByRole("button", { name: "Find similar", exact: true }).getAttribute("aria-pressed"), "true", "the sighting's own Find similar is on");
      assert.equal(visualSearches.length, 1);
      assert.equal(visualSearches[0].event_id, 900);
      assert.ok(visualSearches[0].start_at, "the first search covers the window");
      assert.equal(visualSearches[0].end_at, "");
      await aside.getByRole("button", { name: "Search further back" }).click();
      await aside.getByText("No similar incidents in the indexes yet.").waitFor();
      assert.equal(visualSearches.length, 2);
      assert.equal(visualSearches[1].start_at, "");
      assert.equal(visualSearches[1].end_at, visualSearches[0].start_at, "further back ends where the window starts");
      assert.equal(await aside.getByRole("button", { name: "Search further back" }).count(), 0);
      await page.getByRole("button", { name: "Clear selection" }).click();
      await asideSettled(page);
    }

    if (withData) {
      // Selecting a sighting leaves the trail and puts the incident picture back.
      assert.equal(await trail.getAttribute("aria-expanded"), "false", "Find similar opened Sightings instead");
      await trail.click();
      await tiles.first().click();
      await relatedImage.waitFor();
      await sightingsToggle(page).click();
      assert.equal(await trail.getAttribute("aria-expanded"), "false");
      await page.locator(".story-card", { hasText: "Person" }).click();
      await page.getByRole("complementary", { name: "Selected sighting" }).waitFor();
      await relatedImage.waitFor({ state: "detached" });
      await sightingsToggle(page).click();
      assert.equal(await related.locator('.story-section-header button[aria-expanded="true"]').count(), 0, "the open section can be collapsed");
      await trail.click();
      assert.equal(await follow.getByRole("button", { name: "Person" }).getAttribute("aria-pressed"), "true", "the trail opens on the selected sighting");
      assert.match(traceRequests.at(-1), /scene_object_id=object-person/);
      await page.getByRole("button", { name: "Clear selection" }).click();
      assert.equal(await follow.getByRole("button", { name: "Person" }).getAttribute("aria-pressed"), "true", "clearing the selection keeps the trail's subject");
    }
    await tiles.first().waitFor();
    assert.equal(await related.locator('.story-section-header button[aria-expanded="true"]').count(), 1);

    // Measured once nothing is moving.
    await asideSettled(page);
    await page.waitForFunction(() => !document.getAnimations().some((animation) => animation.playState === "running"));
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `nothing overflows sideways at ${width} px`);

    const launcher = page.getByRole("button", { name: "Open SurvNG Assistant" });
    assert.equal(await page.getByRole("button", { name: "Ask assistant" }).count(), 0);
    if (!withData) {
      assert.equal(await launcher.count(), 0, "viewers have no assistant");
    } else {
      await launcher.click();
      const suggestions = page.locator(".assistant-welcome-actions");
      await suggestions.getByRole("button", { name: "Which other cameras may have seen the same activity?" }).waitFor();
      assert.equal(await suggestions.getByRole("button").count(), 3);
      assert.equal(chats.length, 0, "opening the assistant waits for a question");
      await suggestions.getByRole("button", { name: "What triggered this incident?" }).click();
      await page.getByText("The car arrived and stayed.").waitFor();
      assert.equal(chats.length, 1);
      assert.equal(chats[0].message, "What triggered this incident?");
      assert.equal(chats[0].context.page, "incidents");
      assert.equal(chats[0].context.incident_event_id, 930);
      assert.equal(chats[0].context.camera_id, "front-driveway");
      await page.getByRole("button", { name: "Close SurvNG Assistant" }).first().click();
    }

    assert.deepEqual(posts.filter((path) => /\/api\/incidents\/[^/]+\/analysis$/.test(path)), [], "nothing here asks for incident analysis");
    assert.deepEqual(posts.filter((path) => !/\/semantic-search\/visual$|\/assistant\/chat$/.test(path)), [], "the only requests sent are the ones asked for");
    assert.deepEqual(errors, []);
    await page.close();
  }
}

// Signing out leaves the incident page before the logout request, so no picture
// is asked for after it (the logout response empties the browser cache), and
// then reloads: the login screen comes from a fresh session read.
async function signOutChecks() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const incident = storyIncident();
  let signedIn = true, loggedOut = false, sessionReads = 0;
  const afterLogout = [];
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (loggedOut && !path.endsWith("/auth/session")) afterLogout.push(path);
    if (path.endsWith("/auth/session")) {
      sessionReads += 1;
      return route.fulfill({ json: signedIn ? { enabled: true, user: { id: "u1", username: "admin", display_name: "Admin", role: "admin" } } : { enabled: true, user: null } });
    }
    if (path.endsWith("/auth/logout")) { signedIn = false; loggedOut = true; return route.fulfill({ json: { ok: true }, headers: { "Clear-Site-Data": '"cache"' } }); }
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" } });
    if (path.endsWith("/incidents/review-queue")) return route.fulfill({ json: queueFor(incident.incident_id) });
    if (path.includes("/incidents/observations/") || path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  await page.goto(`${origin}/survng/incidents/${incident.incident_id}`);
  await page.locator(".story-frame-image img").waitFor();
  await page.getByRole("button", { name: "Account: Admin" }).click();
  // The sign-in screen shows at once; the reload follows the logout reply and reads the session afresh.
  const reread = page.waitForRequest((request) => loggedOut && request.url().endsWith("/api/auth/session"));
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await reread;
  await page.waitForLoadState("load");
  await page.locator(".login-submit").waitFor();
  assert.ok(sessionReads >= 2);
  assert.match(page.url(), new RegExp(`/survng/incidents/${incident.incident_id}$`), "the reload stays on the same address under the base path");
  assert.deepEqual(afterLogout, [], "nothing is requested after logout, so the cleared cache is not filled again");
  await page.close();
}

try {
  await signOutChecks();
  await reviewToolsChecks();
  await onDemandStartChecks();
  await viewerToolsChecks(1440);
  await viewerToolsChecks(1024);
  await viewerToolsChecks(390);
  await reviewLayoutChecks();
  await stillEvidenceChecks();
  await followThemeChecks();
  await viewerChecks();
  await titleChecks();
  for (const width of [360, 390, 1440]) await legacyChecks(width);
  for (const width of [390, 1440]) await storyChecks(width);
  console.log("Incident detail: storyboard states, review keys, corrections, mobile, playback, reconnect, missing image and expired link checks passed");
} finally { await browser.close(); await new Promise((resolve) => server.close(resolve)); }
