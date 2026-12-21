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
    same_kinds_since: T + 600, cover_picture_id: null, mark: "", presses: 0, sounds: 1, movement: false,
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
      ];
      return route.fulfill({ json: { revision: listCalls + (phase === "full" ? 100 : 0) + (mark ? 1000 : 0) + (doneTo ? 5000 : 0), now: NOW, today,
        done_to_t: doneTo, not_done: mark ? 0 : rows.filter((r) => r.type === "incident" && !r.movement).length, not_done_today: 0, rows, next_before: null } });
    }
    if (path === "/api/incident-records/incidents/i-garden") {
      return route.fulfill({ json: { id: "i-garden", start_t: T, end_t: null, still_going: true, movement: false, kinds: ["person"],
        mark, marked_t: null, revision: 1, follow_ons: ["i-garden~a", "i-garden~b"], keep_pins_nothing: true,
        sounds: [{ n: 1, t: T + 5 }],
        keep_spans: [{ camera: "back_yard", name: "Back yard", start_t: T, end_t: T + 600, why: "first 10 minutes" }],
        cameras: [{ camera: "back_yard", name: "Back yard", parts: [{ id: "s1", camera: "back_yard", start_t: T, end_t: T + 600, state: "closed",
          kinds: { person: 1 }, start_facts: { person: "appeared in Lawn" }, end_facts: { person: "still going" }, zones: ["Lawn"],
          fact_line: "person: at least 1 · appeared in Lawn · still going", flags: ["still_going", "camera_waking"], presses: 0, follow_on: false,
          pictures: [{ id: 7, role: "first", n: 2, t: T + 1, width: 1280, height: 720, light: "colour", available: false, kept: false, detections: [] }] }] }] } });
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
  await page.getByText("Loading…").waitFor();
  releaseFirst();
  await page.getByText("Nothing yet.").waitFor();
  await page.getByText("Not done: 0").waitFor();
  phase = "full";
  await page.getByRole("button", { name: "Refresh" }).click();
  const list = page.locator(".review-list");
  await list.getByText("Back yard: person", { exact: true }).waitFor();
  assert.match(await list.innerText(), /Back yard: person · \d\d:\d\d-\d\d:\d\d · still going · same kinds since \d\d:\d\d/);
  assert.match(await list.innerText(), /Could not look, Garage, \d\d:\d\d-\d\d:\d\d \(camera feed stalled\)/);
  assert.match(await list.innerText(), /Not done: 1/);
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
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
console.log("review page browser test passed");
