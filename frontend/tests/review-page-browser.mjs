// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

// The review page (incident records): loading, empty, error and reconnect,
// Movement hidden by default, an incident's page with Done and Keep, and
// "Done to here" with its confirmation; phone width without sideways scroll.
const NOW = Date.now() / 1000;
const T = NOW - 3600;
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  let phase = "empty";
  let listCalls = 0;
  let releaseFirst;
  const firstHeld = new Promise((resolve) => { releaseFirst = resolve; });
  const posts = [];
  let mark = "";
  let doneTo = null;
  const card = {
    type: "incident", id: "i-garden", t: T, day: "", start_t: T, end_t: null, last_t: NOW - 60, still_going: true,
    cameras: [{ camera: "back_yard", name: "Back yard", kinds: ["person"] }], kinds: ["person"], follow_ons: 2,
    same_kinds_since: T + 600, cover_picture_id: 7,
    cover: { id: 7, width: 896, height: 672, detections: [{ kind: "person", confidence: 0.87, box: [0.1, 0.2, 0.3, 0.8], in_zone: true, at_spot: false }] }, mark: "", presses: 0, sounds: 1, movement: false,
  };
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/survng/, "");
    if (path === "/api/auth/session") return route.fulfill({ json: { enabled: false } });
    if (path === "/api/incident-records/list") {
      listCalls += 1;
      if (listCalls === 1) await firstHeld;
      if (phase === "error") return route.fulfill({ status: 500, json: { detail: "records file busy" } });
      const today = new Intl.DateTimeFormat("en-CA", { timeZone: url.searchParams.get("time_zone") || undefined }).format(new Date());
      const rows = phase === "empty" ? [] : [
        { ...card, day: today, mark },
        ...(url.searchParams.get("movement") === "true" ? [{ ...card, id: "m-1", movement: true, follow_ons: 0, still_going: false, end_t: T - 100, start_t: T - 200, t: T - 200, day: today, cameras: [{ camera: "yard", name: "Yard", kinds: [] }] }] : []),
        { type: "gap", t: T - 300, day: today, camera: "garage", name: "Garage", start_t: T - 300, end_t: T - 60, reason: "camera feed stalled" },
        { ...card, id: "i-other", t: T - 400, start_t: T - 400, end_t: T - 350, still_going: false, follow_ons: 0, day: today, mark: "done",
          cover_picture_id: null, cameras: [{ camera: "drive", name: "Driveway", kinds: ["vehicle"] }] },
        // A long day: enough rows for the list to scroll past the pane.
        ...Array.from({ length: 40 }, (_, i) => ({ type: "gap", t: T - 500 - i * 60, day: today, camera: "shed", name: "Shed",
          start_t: T - 500 - i * 60, end_t: T - 480 - i * 60, reason: "camera feed stalled" })),
      ];
      return route.fulfill({ json: { revision: listCalls + (phase === "full" ? 100 : 0) + (mark ? 1000 : 0) + (doneTo ? 5000 : 0), now: NOW, today,
        done_to_t: doneTo, not_done: rows.filter((r) => r.type === "incident" && !r.movement && !r.mark).length, not_done_today: 0, rows, next_before: null } });
    }
    if (path === "/api/incident-records/incidents/i-garden") {
      return route.fulfill({ json: { id: "i-garden", start_t: T, end_t: null, still_going: true, movement: false, kinds: ["person"],
        mark, marked_t: null, revision: 1, follow_ons: ["i-garden~a", "i-garden~b"], keep_pins_nothing: true,
        sounds: [{ n: 1, t: T + 5 }],
        // A long incident: enough lines for the pane to scroll inside itself.
        keep_spans: [{ camera: "back_yard", name: "Back yard", start_t: T, end_t: T + 600, why: "first 10 minutes" },
          ...Array.from({ length: 40 }, (_, i) => ({ camera: "back_yard", name: "Back yard", start_t: T + 700 + i * 90,
            end_t: T + 760 + i * 90, why: "person came" }))],
        cameras: [{ camera: "back_yard", name: "Back yard", parts: [{ id: "s1", camera: "back_yard", start_t: T, end_t: T + 600, state: "closed",
          kinds: { person: 1 }, start_facts: { person: "appeared in Lawn" }, end_facts: { person: "still going" }, zones: ["Lawn"],
          fact_line: "person: at least 1 · appeared in Lawn · still going", flags: ["still_going", "camera_waking"], presses: 0, follow_on: false,
          pictures: [
            { id: 6, role: "before", n: 1, t: T - 2, width: 896, height: 672, light: "colour", available: false, kept: false, detections: [] },
            { id: 7, role: "first", n: 2, t: T + 1, width: 896, height: 672, light: "colour", available: true, kept: false,
              detections: [{ kind: "person", confidence: 0.87, box: [0.1, 0.2, 0.3, 0.8], in_zone: true, at_spot: false }] },
            { id: 8, role: "middle", n: 3, t: T + 10, width: 896, height: 672, light: "colour", available: true, kept: false,
              detections: [{ kind: "person", confidence: 0.6, box: [0.5, 0.1, 0.7, 0.5], in_zone: false, at_spot: false }] },
          ] }] }] } });
    }
    const picture = /^\/api\/incident-records\/pictures\/(\d+)$/.exec(path);
    if (picture) {  // the stored file: 896x672 (the owner's 4:3 cameras), a colour per picture
      const colour = { 7: "#3a7", 8: "#a73" }[picture[1]] || "#777";
      return route.fulfill({ contentType: "image/svg+xml",
        body: `<svg xmlns="http://www.w3.org/2000/svg" width="896" height="672"><rect width="896" height="672" fill="${colour}"/></svg>` });
    }
    if (path === "/api/incident-records/incidents/i-other") {
      return route.fulfill({ json: { id: "i-other", start_t: T - 400, end_t: T - 350, still_going: false, movement: false,
        kinds: ["vehicle"], mark: "done", marked_t: NOW, revision: 1, follow_ons: [], keep_pins_nothing: true, sounds: [],
        keep_spans: [], cameras: [{ camera: "drive", name: "Driveway", parts: [{ id: "s9", camera: "drive", start_t: T - 400,
          end_t: T - 350, state: "closed", kinds: { vehicle: 1 }, start_facts: { vehicle: "appeared in Driveway" },
          end_facts: { vehicle: "no longer seen in Driveway" }, zones: ["Driveway"], fact_line: "vehicle: at least 1",
          flags: [], presses: 0, follow_on: false, pictures: [] }] }] } });
    }
    if (path === "/api/incident-records/incidents/i-garden/mark") {
      posts.push(request.postDataJSON());
      mark = request.postDataJSON().mark === "clear" ? "" : request.postDataJSON().mark;
      return route.fulfill({ json: { id: "i-garden", mark, marked_t: NOW } });
    }
    if (path === "/api/incident-records/done-to-here") {
      posts.push(request.postDataJSON());
      doneTo = request.postDataJSON().t;
      return route.fulfill({ json: { done: 1, done_to_t: doneTo } });
    }
    return route.continue();
  });
  await page.goto(new URL("/review", process.env.LIVE_PREVIEW_URL).href);
  const coverShape = async () => page.locator(".review-card").first().evaluate((card) => {
    const img = card.querySelector(".review-cover img");
    const title = card.querySelector("strong");
    return { w: img.clientWidth, h: img.clientHeight, card: card.clientWidth, imgTop: img.getBoundingClientRect().top,
      titleTop: title.getBoundingClientRect().top };
  });
  await page.getByText("Loading…").waitFor();
  releaseFirst();
  await page.getByText("Nothing yet.").waitFor();
  assert.equal(await page.getByText("The new incident design, built beside today's system").count(), 0);  // the subheading is gone
  assert.equal((await page.locator(".review-header h2").innerText()).trim(), "Incidents (new)");  // the title stays
  await page.getByText("Not done: 0").waitFor();
  phase = "full";
  await page.getByRole("button", { name: "Refresh" }).click();
  const list = page.locator(".review-list");
  await list.getByText("Back yard: person", { exact: true }).waitFor();
  assert.match(await list.innerText(), /Back yard: person · \d\d:\d\d-\d\d:\d\d · still going · same kinds since \d\d:\d\d/);
  assert.match(await list.innerText(), /Could not look, Garage, \d\d:\d\d-\d\d:\d\d \(camera feed stalled\)/);
  assert.match(await list.innerText(), /Not done: 1/);
  // The list cover: about 280 px wide, at the picture's own 4:3 ratio (no 16:9 crop).
  await page.waitForFunction(() => document.querySelector(".review-card .review-cover img")?.naturalWidth > 0);
  const wide = await coverShape();
  assert.ok(wide.w >= 240 && wide.w <= 280 && Math.abs(wide.w / wide.h - 4 / 3) < 0.02, JSON.stringify(wide));
  assert.equal(await list.getByText("Yard: Movement", { exact: true }).count(), 0);  // hidden by default
  await page.getByLabel(/Show Movement/).check();
  await list.getByText("Yard: Movement", { exact: true }).waitFor();
  await page.getByLabel(/Show Movement/).uncheck();
  await list.getByText("Yard: Movement", { exact: true }).waitFor({ state: "detached" });
  // The incident page: pictures in order, facts, flags, sounds, Keep spans; Keep.
  await list.locator(".review-card").first().click();
  const panel = page.locator(".review-panel");
  await panel.getByText("Would sound: 1 at", { exact: false }).waitFor();
  const text = await panel.innerText();
  assert.match(text, /Started: person appeared in Lawn/);
  assert.match(text, /still going · camera waking/);
  assert.match(text, /First · \d\d:\d\d/);
  // One large picture at the panel's width: the cover, not lazy, opening the original in a new tab.
  const large = panel.locator(".review-large img");
  await large.waitFor();
  assert.match(await large.getAttribute("src"), /\/api\/incident-records\/pictures\/7$/);
  assert.equal(await large.getAttribute("loading"), null);
  const link = panel.locator(".review-large a");
  assert.equal(await link.getAttribute("target"), "_blank");
  assert.match(await link.getAttribute("href"), /\/pictures\/7$/);
  await page.waitForFunction(() => document.querySelector(".review-large img")?.naturalWidth > 0);
  const shape = await large.evaluate((img) => ({ w: img.clientWidth, h: img.clientHeight, nw: img.naturalWidth, nh: img.naturalHeight,
    panel: img.closest(".review-panel").clientWidth }));
  assert.ok(Math.abs(shape.w / shape.h - shape.nw / shape.nh) < 0.02, JSON.stringify(shape));  // not cropped: 4:3
  assert.ok(shape.w > shape.panel * 0.85, JSON.stringify(shape));  // the panel's width
  // Boxes: over the large picture at their place, labelled; on thumbnails without labels.
  const boxIn = (scope) => scope.evaluate((root) => {
    const img = root.querySelector(".boxed-picture img").getBoundingClientRect();
    const rect = root.querySelector(".boxed-picture-overlay rect").getBoundingClientRect();
    return { x: (rect.left - img.left) / img.width, y: (rect.top - img.top) / img.height, w: rect.width / img.width, h: rect.height / img.height };
  });
  const largeBox = await boxIn(panel.locator(".review-large"));
  assert.ok(Math.abs(largeBox.x - 0.1) < 0.01 && Math.abs(largeBox.y - 0.2) < 0.01 && Math.abs(largeBox.h - 0.6) < 0.01, JSON.stringify(largeBox));
  assert.match(await panel.locator(".review-large .box-label").innerText(), /person 87%/);
  assert.ok(await panel.locator(".review-thumb .boxed-picture-overlay rect").count() >= 2);
  assert.equal(await panel.locator(".review-thumb .box-label").count(), 0);
  // The list cover's boxes too.
  assert.equal(await list.locator(".review-card").first().locator(".boxed-picture-overlay rect.counted").count(), 1);
  // Thumbnails: buttons, lazy, about 200 px, at their own ratio; clicking one shows it large.
  const thumbs = panel.locator(".review-thumb");
  assert.equal(await thumbs.count(), 3);
  assert.equal(await thumbs.nth(1).locator("img").getAttribute("loading"), "lazy");
  const thumb = await thumbs.nth(1).locator("img").boundingBox();
  assert.ok(thumb.width >= 150 && thumb.width <= 200 && Math.abs(thumb.width / thumb.height - 4 / 3) < 0.03, JSON.stringify(thumb));
  await thumbs.nth(2).click();
  assert.match(await large.getAttribute("src"), /\/pictures\/8$/);
  // The boxes follow the large picture: picture 8's box, dashed (outside zones).
  await page.waitForFunction(() => document.querySelector(".review-large img")?.naturalWidth > 0);
  const followed = await boxIn(panel.locator(".review-large"));
  assert.ok(Math.abs(followed.x - 0.5) < 0.01 && Math.abs(followed.y - 0.1) < 0.01, JSON.stringify(followed));
  assert.equal(await panel.locator(".review-large rect.ignored").getAttribute("stroke-dasharray"), "6 4");
  assert.match(await panel.locator(".review-large .box-label").innerText(), /person 60% · outside zones/);
  assert.equal(await thumbs.nth(2).getAttribute("aria-pressed"), "true");
  // Arrow keys move the large picture: back to 7, then to 6, which is no longer kept.
  await panel.locator(".review-large").focus();
  await page.keyboard.press("ArrowLeft");
  assert.match(await large.getAttribute("src"), /\/pictures\/7$/);
  await page.keyboard.press("ArrowLeft");
  await panel.locator(".review-large .review-noimage").getByText("picture no longer kept").waitFor();
  await page.keyboard.press("ArrowRight");
  await large.waitFor();
  assert.match(text, /picture no longer kept/);
  assert.match(text, /Keep would hold these recordings \(nothing is held yet\)/);
  assert.match(text, /Back yard \d\d:\d\d-\d\d:\d\d \(first 10 minutes\)/);
  for (const internal of ["stretch", "spot", "anchor"]) assert.ok(!text.toLowerCase().includes(internal), internal);
  assert.ok(page.url().includes("incident=i-garden"));
  await panel.getByRole("button", { name: "Keep" }).click();
  await panel.getByRole("button", { name: "Keep", pressed: true }).waitFor();
  await list.getByText("Keep", { exact: true }).waitFor();
  assert.deepEqual(posts.at(-1), { mark: "keep" });
  // "Done to here": asks first, then marks everything until now.
  await page.getByRole("button", { name: "Done to here" }).click();
  await page.getByText("Mark every incident until now Done? Kept ones stay Kept.").waitFor();
  await page.getByRole("button", { name: "Cancel" }).click();
  assert.equal(posts.length, 1);
  await page.getByRole("button", { name: "Done to here" }).click();
  await page.getByRole("button", { name: "Mark Done" }).click();
  await page.getByText(/reviewed to \d\d:\d\d/).waitFor();
  assert.ok(Math.abs(posts.at(-1).t - Date.now() / 1000) < 60);
  // A failing refresh keeps the list and says it is reconnecting; the next one clears it.
  phase = "error";
  await page.getByRole("button", { name: "Refresh" }).click();
  await page.getByText(/reconnecting/).first().waitFor();
  await list.getByText("Back yard: person", { exact: true }).waitFor();
  phase = "full";
  await page.getByRole("button", { name: "Refresh" }).click();
  await page.locator(".review-page > .review-notice.warn").waitFor({ state: "detached" });
  // Wide screens: the incident stays in place while the list scrolls, and scrolls inside itself.
  await page.setViewportSize({ width: 1280, height: 900 });
  await list.locator(".review-card").first().click();
  const pane = page.locator(".review-panel");
  await pane.getByText("Would sound: 1 at", { exact: false }).waitFor();
  const scroller = await page.evaluate(() => {
    // Whichever element scrolls the page: the document or the shell's main area.
    const candidates = [document.scrollingElement, ...document.querySelectorAll("main, .workspace-main, .shell-main")];
    return candidates.findIndex((el) => el && el.scrollHeight > el.clientHeight + 200 && getComputedStyle(el).overflowY !== "hidden");
  });
  assert.ok(scroller >= 0, "the page should be long enough to scroll");
  const scrollBy = (delta) => page.evaluate(([index, by]) => {
    const candidates = [document.scrollingElement, ...document.querySelectorAll("main, .workspace-main, .shell-main")];
    candidates[index].scrollTop += by;
  }, [scroller, delta]);
  await scrollBy(300);  // past the page header: the pane now sits under the top bar
  await page.waitForTimeout(100);
  const before = await pane.evaluate((el) => el.getBoundingClientRect().top);
  const cardBefore = await list.locator(".review-thin").last().evaluate((el) => el.getBoundingClientRect().top);
  await scrollBy(700);
  await page.waitForTimeout(100);
  const after = await pane.evaluate((el) => el.getBoundingClientRect().top);
  const cardAfter = await list.locator(".review-thin").last().evaluate((el) => el.getBoundingClientRect().top);
  assert.ok(cardBefore - cardAfter > 300, `the list scrolled (${cardBefore} -> ${cardAfter})`);
  assert.ok(Math.abs(after - before) <= 2, `the pane stays in place (${before} -> ${after})`);
  const topbar = await page.evaluate(() => parseFloat(getComputedStyle(document.querySelector(".review-panel")).top));
  assert.ok(Math.abs(after - topbar) <= 2, `under the top bar (${after} vs ${topbar})`);
  const inner = await pane.evaluate((el) => ({ sticky: getComputedStyle(el).position, scroll: el.scrollHeight, client: el.clientHeight,
    bottom: el.getBoundingClientRect().bottom, view: window.innerHeight }));
  assert.equal(inner.sticky, "sticky");
  assert.ok(inner.scroll > inner.client + 100 && inner.bottom <= inner.view + 1, JSON.stringify(inner));  // scrolls inside itself
  await pane.evaluate((el) => { el.scrollTop = 400; });
  assert.ok(await pane.evaluate((el) => el.scrollTop) > 0);
  // Opening another incident starts it at the top.
  await list.locator(".review-card").nth(1).click();
  await pane.getByText("vehicle: at least 1").waitFor();
  assert.equal(await page.locator(".review-panel").evaluate((el) => el.scrollTop), 0);
  // Keyboard stepping still works in the pane.
  await list.locator(".review-card").first().click();
  await page.locator(".review-large img").waitFor();
  await page.locator(".review-large").focus();
  await page.keyboard.press("ArrowRight");
  assert.match(await page.locator(".review-large img").getAttribute("src"), /\/pictures\/8$/);
  // The stacked layout under 900 px keeps the page flow: no sticky pane.
  await page.setViewportSize({ width: 820, height: 900 });
  assert.equal(await page.locator(".review-panel").evaluate((el) => getComputedStyle(el).position), "static");
  assert.equal(await page.locator(".review-panel").evaluate((el) => getComputedStyle(el).overflowY), "visible");
  // "Show boxes": hides every overlay on the page, and stays off after a reload.
  await page.getByLabel("Show boxes").uncheck();
  assert.equal(await page.locator(".boxed-picture-overlay").count(), 0);
  await page.reload();
  await page.locator(".review-card .boxed-picture img").first().waitFor();
  assert.equal(await page.getByLabel("Show boxes").isChecked(), false);
  assert.equal(await page.locator(".boxed-picture-overlay").count(), 0);
  await page.getByLabel("Show boxes").check();
  await page.locator(".review-card .boxed-picture-overlay").first().waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  // Phones: the cover spans the card above the text.
  const phone = await coverShape();
  assert.ok(phone.w > phone.card * 0.85 && phone.imgTop < phone.titleTop && Math.abs(phone.w / phone.h - 4 / 3) < 0.02,
    JSON.stringify(phone));
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
console.log("review page browser test passed");
