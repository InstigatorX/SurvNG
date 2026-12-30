// Smart Search person attribute filters against mocked APIs: attribute-only
// search, chips, camera retention, refreshing a restored search whose filter
// is no longer offered, and keeping filters while the status is unsettled.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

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
const base = `http://127.0.0.1:${server.address().port}/survng/search`;
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });

const GROUPS = [
  { key: "gender", label: "Gender", attributes: [{ key: "male", label: "Male" }, { key: "female", label: "Female" }] },
  { key: "headwear", label: "Headwear", attributes: [{ key: "hat", label: "Hat" }] },
];
const ALL_GROUPS = [
  ...GROUPS,
  { key: "bag", label: "Bag", attributes: [{ key: "handbag", label: "Handbag" }] },
  { key: "glasses", label: "Glasses", attributes: [{ key: "glasses", label: "Glasses" }] },
  { key: "face_covering", label: "Face covering", attributes: [{ key: "mask", label: "Mask" }] },
  { key: "upper_clothing", label: "Upper clothing", attributes: [{ key: "short_sleeves", label: "Short sleeves" }, { key: "long_sleeves", label: "Long sleeves" }] },
  { key: "lower_clothing", label: "Lower clothing", attributes: [{ key: "trousers", label: "Trousers" }, { key: "shorts", label: "Shorts" }, { key: "skirt_dress", label: "Skirt or dress" }] },
];
const STATES = {
  full: { state: "ready", detail: "", groups: ALL_GROUPS },
  ready: { state: "ready", detail: "", groups: GROUPS },
  nohat: { state: "ready", detail: "", groups: [GROUPS[0]] },
  mismatch: { state: "model_mismatch", detail: "The attribute calibration is for a different Smart Search model.", groups: [] },
  waiting: { state: "waiting", detail: "Smart Search is not ready.", groups: [] },
  error: { state: "error", detail: "Person attribute prompts could not be encoded; retrying shortly.", groups: [] },
};

async function openPage(viewport = { width: 1360, height: 900 }) {
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(10000);
  const harness = { page, statuses: ["ready"], current: "ready", requests: [], periods: [], errors: [], emptyWithAttributes: false, refuseAttributes: false, failWith503: false, statusReads: 0, extraCameras: [] };
  page.on("pageerror", (error) => harness.errors.push(error.message));
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: [{ id: "gate", name: "Front Gate", running: true }, ...harness.extraCameras] });
    if (path.endsWith("/api/speech/status")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/semantic-search/status")) {
      // Each status read takes the next queued state; the last one repeats.
      const state = harness.statuses.length > 1 ? harness.statuses.shift() : harness.statuses[0];
      harness.current = state;
      harness.statusReads += 1;
      return route.fulfill({ json: { enabled: true, state: "ready", event_count: 3, attributes: STATES[state] } });
    }
    if (path.endsWith("/api/semantic-search") && route.request().method() === "POST") {
      const body = JSON.parse(route.request().postData());
      // The period (start_at, and days in the URL) is checked once below;
      // elsewhere these checks are about attributes.
      harness.periods.push(body.start_at);
      const { start_at: _startAt, ...attributeRequest } = body;
      harness.requests.push(attributeRequest);
      // Like the server: attribute requests are refused until attributes
      // are offered (400 while starting, 503 during a prompt-encode backoff).
      if (body.attributes.length && harness.current === "waiting") return route.fulfill({ status: 400, json: { detail: "Smart Search is not ready." } });
      if (body.attributes.length && harness.current === "error") return route.fulfill({ status: 503, json: { detail: "Person attributes are temporarily unavailable." } });
      if (harness.failWith503) return route.fulfill({ status: 503, json: { detail: "Smart Search is busy." } });
      if (body.attributes.length && harness.refuseAttributes) return route.fulfill({ status: 400, json: { detail: "The attribute calibration is for a different Smart Search model." } });
      const results = harness.emptyWithAttributes && body.attributes.length ? [] : [{
        score: 0.3, match_strength: "visual_similarity", attributes: { hat: 0.81, male: 0.92 },
        event: { id: 7, camera_id: "gate", created_at: "2026-11-30T15:00:00Z" },
      }];
      return route.fulfill({ json: { query: body.query, attributes: body.attributes, count: results.length, results } });
    }
    return route.fulfill({ json: {} });
  });
  return harness;
}

const search = (url) => {
  const params = new URL(url).searchParams;
  params.delete("days");
  const text = params.toString();
  return text ? `?${text}` : "";
};
const chips = (page) => page.locator(".person-attribute-chips li").allTextContents();

try {
  // Attribute-only search, chips and URL; unticking the last attribute keeps the camera.
  {
    const { page, requests, periods, errors } = await openPage();
    await page.goto(base);
    await page.getByRole("button", { name: "Front Gate", exact: true }).click();
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.getByText("1 visual matches for Hat").waitFor();
    assert.deepEqual(requests.at(-1), { query: "", camera_ids: ["gate"], attributes: ["hat"], limit: 100 });
    assert.equal(search(page.url()), "?camera=gate&attr=hat");
    // With no search_cache in the status, the default 30-day window is searched.
    assert.equal(new URL(page.url()).searchParams.get("days"), "30");
    assert.ok(Math.abs(Date.now() - 30 * 86_400_000 - Date.parse(periods.at(-1))) < 60_000, "start_at is 30 days back");
    assert.deepEqual(await chips(page), ["Hat", "Male"]);
    await page.getByRole("checkbox", { name: "Hat" }).uncheck();
    await page.waitForFunction(() => !document.querySelector(".semantic-search-results article"));
    assert.equal(search(page.url()), "?camera=gate");
    assert.equal(await page.getByRole("button", { name: "Front Gate", exact: true }).getAttribute("aria-pressed"), "true");
    assert.deepEqual(errors, []);
    await page.close();
  }

  // A restored search whose filter is no longer offered is refreshed without it,
  // including one that had no results; stale chips are hidden.
  for (const emptyWithAttributes of [false, true]) {
    const harness = await openPage();
    const { page, requests } = harness;
    harness.emptyWithAttributes = emptyWithAttributes;
    await page.goto(base);
    await page.getByLabel("Describe what to find").fill("red car");
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.waitForFunction(() => new URL(location.href).searchParams.get("attr") === "hat");
    harness.statuses = ["mismatch"];
    harness.emptyWithAttributes = false;
    requests.length = 0;
    await page.reload();
    await page.getByText("different Smart Search model").waitFor();
    await page.getByText("1 visual matches for “red car”").waitFor();
    assert.deepEqual(requests, [{ query: "red car", camera_ids: [], attributes: [], limit: 100 }]);
    assert.equal(search(page.url()), "?q=red+car");
    assert.deepEqual(await chips(page), [], "no chips for attributes that are not offered");
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // While the status is unsettled nothing is dropped: the refused search keeps
  // its filter as a removable chip, the page checks again, and once attributes
  // are offered the search runs again by itself.
  {
    const harness = await openPage();
    const { page, requests } = harness;
    harness.statuses = ["waiting", "ready"];
    await page.goto(`${base}?q=man&attr=hat`);
    await page.getByText("Smart Search is not ready.").first().waitFor();
    await page.getByRole("button", { name: "Remove hat filter" }).waitFor();
    assert.deepEqual(requests, [{ query: "man", camera_ids: [], attributes: ["hat"], limit: 100 }]);
    await page.getByText("1 visual matches for “man” · Hat").waitFor({ timeout: 12000 });
    assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), true, "the filter survives until offered");
    assert.deepEqual(requests.at(-1), { query: "man", camera_ids: [], attributes: ["hat"], limit: 100 });
    assert.equal(await page.locator(".semantic-search-error").count(), 0, "the refusal is cleared by the re-run");
    assert.deepEqual(harness.errors, []);
    await page.close();
  }
  // A recent search clicked while unsettled is refused, keeps its filter as a
  // chip, and is replayed exactly (camera and attributes) once settled.
  {
    const harness = await openPage();
    const { page, requests } = harness;
    await page.addInitScript(() => localStorage.setItem("survng.semanticSearchHistory.v1", JSON.stringify([
      { query: "", cameraId: "gate", attributes: ["hat"], searchedAt: "" },
    ])));
    harness.statuses = ["waiting", "ready"];
    await page.goto(base);
    await page.getByRole("button", { name: "hat Front Gate" }).click();
    await page.getByRole("button", { name: "Remove hat filter" }).waitFor();
    await page.getByText("1 visual matches for Hat").waitFor({ timeout: 12000 });
    assert.deepEqual(requests, [
      { query: "", camera_ids: ["gate"], attributes: ["hat"], limit: 100 },
      { query: "", camera_ids: ["gate"], attributes: ["hat"], limit: 100 },
    ]);
    assert.equal(await page.locator(".semantic-search-error").count(), 0);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // After a refusal the user's own changes win: a removed chip or Reset is not
  // undone by the retry, and a camera picked meanwhile is the one searched.
  for (const action of ["remove-chip", "reset", "camera"]) {
    const harness = await openPage();
    const { page, requests } = harness;
    await page.addInitScript(() => localStorage.setItem("survng.semanticSearchHistory.v1", JSON.stringify([
      { query: "", cameraId: "gate", attributes: ["hat"], searchedAt: "" },
    ])));
    harness.statuses = ["waiting", "ready"];
    await page.goto(base);
    await page.getByRole("button", { name: "hat Front Gate" }).click();
    await page.getByRole("button", { name: "Remove hat filter" }).waitFor();
    if (action === "remove-chip") await page.getByRole("button", { name: "Remove hat filter" }).click();
    if (action === "reset") await page.getByRole("button", { name: "Reset" }).click();
    if (action === "camera") await page.getByRole("button", { name: "All cameras", exact: true }).click();
    await page.getByRole("checkbox", { name: "Hat" }).waitFor({ timeout: 12000 });
    await page.waitForTimeout(500);
    if (action === "camera") {
      assert.deepEqual(requests.at(-1), { query: "", camera_ids: [], attributes: ["hat"], limit: 100 });
      assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), true);
    } else {
      assert.equal(requests.length, 1, `${action}: the discarded search is not retried`);
      assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), false);
      assert.equal(await page.locator(".semantic-search-results article").count(), 0);
    }
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A camera picked after a refusal refines the refused search, not the last
  // search that succeeded.
  {
    const harness = await openPage();
    const { page, requests } = harness;
    await page.addInitScript(() => localStorage.setItem("survng.semanticSearchHistory.v1", JSON.stringify([
      { query: "man", cameraId: "", attributes: ["hat"], searchedAt: "" },
    ])));
    harness.statuses = ["waiting", "ready"];
    await page.goto(base);
    await page.getByLabel("Describe what to find").fill("red car");
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await page.getByText("1 visual matches for “red car”").waitFor();
    await page.getByRole("button", { name: /man.*hat/ }).click();
    await page.getByRole("button", { name: "Remove hat filter" }).waitFor();
    await page.getByRole("button", { name: "Front Gate", exact: true }).click();
    await page.getByText("1 visual matches for “man” · Hat").waitFor({ timeout: 12000 });
    assert.deepEqual(requests[2], { query: "man", camera_ids: ["gate"], attributes: ["hat"], limit: 100 });
    assert.deepEqual(requests.at(-1), { query: "man", camera_ids: ["gate"], attributes: ["hat"], limit: 100 });
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // Attributes the page thought were offered are refused (the server changed):
  // the page checks status again and stops offering them.
  {
    const harness = await openPage();
    const { page } = harness;
    await page.goto(base);
    await page.getByRole("checkbox", { name: "Hat" }).waitFor();
    harness.refuseAttributes = true;
    harness.statuses = ["mismatch"];
    // click(), not check(): the refusal unticks the box again, and check()
    // fails when that happens before it has confirmed the tick.
    await page.getByRole("checkbox", { name: "Hat" }).click();
    await page.getByText("different Smart Search model").first().waitFor();
    await page.getByRole("checkbox", { name: "Hat" }).waitFor({ state: "detached" });
    assert.equal(harness.statusReads, 2, "one load, one re-check after the refusal");
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A refused search left with nothing to search (its filter is not offered
  // after all, or its last chip is removed) gives way to the search on screen.
  for (const ending of ["not-offered", "remove-chip"]) {
    const harness = await openPage();
    const { page, requests } = harness;
    await page.addInitScript(() => localStorage.setItem("survng.semanticSearchHistory.v1", JSON.stringify([
      { query: "", cameraId: "gate", attributes: ["hat"], searchedAt: "" },
    ])));
    harness.statuses = ["waiting", "nohat"];
    await page.goto(base);
    await page.getByLabel("Describe what to find").fill("red car");
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await page.getByText("1 visual matches for “red car”").waitFor();
    await page.getByRole("button", { name: "hat Front Gate" }).click();
    await page.getByRole("button", { name: "Remove hat filter" }).waitFor();
    if (ending === "remove-chip") await page.getByRole("button", { name: "Remove hat filter" }).click();
    await page.getByRole("checkbox", { name: "Male", exact: true }).waitFor({ timeout: 12000 });
    await page.waitForTimeout(300);
    assert.equal(await page.getByLabel("Describe what to find").inputValue(), "red car", ending);
    assert.equal(await page.getByRole("button", { name: "All cameras", exact: true }).getAttribute("aria-pressed"), "true", ending);
    assert.equal(await page.locator(".semantic-search-error").count(), 0, ending);
    assert.equal(await page.locator(".semantic-search-results article").count(), 1, ending);
    assert.equal(search(page.url()), "?q=red+car", ending);
    assert.equal(requests.length, 2, `${ending}: nothing else is searched`);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A refused search from the URL with nothing on screen to go back to is
  // cleared when given up: by removing its chip, or because its filter is not
  // offered once settled. No URL filter or stale heading is left behind.
  for (const ending of ["remove-chip", "not-offered"]) {
    const harness = await openPage();
    const { page, requests } = harness;
    harness.statuses = ["waiting", "nohat"];
    await page.goto(`${base}?attr=hat`);
    await page.getByRole("button", { name: "Remove hat filter" }).waitFor();
    if (ending === "remove-chip") {
      await page.getByRole("button", { name: "Remove hat filter" }).click();
      await page.getByRole("button", { name: "Remove hat filter" }).waitFor({ state: "detached" });
    }
    await page.getByRole("checkbox", { name: "Male", exact: true }).waitFor({ timeout: 12000 });
    await page.waitForTimeout(300);
    assert.equal(search(page.url()), "", ending);
    assert.equal(await page.locator(".search-results-heading strong").textContent(), "Visual matches", ending);
    assert.equal(await page.locator(".semantic-search-error").count(), 0, ending);
    assert.equal(requests.length, 1, `${ending}: nothing else is searched`);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A URL filter that is not offered when the page loads is dropped from the
  // URL too (the camera stays), and nothing is searched.
  {
    const harness = await openPage();
    const { page, requests } = harness;
    harness.statuses = ["nohat"];
    await page.goto(`${base}?attr=hat&camera=gate`);
    await page.getByRole("checkbox", { name: "Male", exact: true }).waitFor();
    await page.waitForFunction(() => !new URL(location.href).searchParams.has("attr"));
    assert.equal(search(page.url()), "?camera=gate");
    assert.equal(requests.length, 0);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // Cameras, every attribute group and a full recent-search list all stay
  // whole on laptop and landscape screens: the side column scrolls instead of
  // squeezing any of them.
  for (const viewport of [{ width: 1280, height: 720 }, { width: 844, height: 390 }]) {
    const harness = await openPage(viewport);
    const { page } = harness;
    harness.statuses = ["full"];
    harness.extraCameras = ["yard", "drive", "porch", "garage", "side"].map((id) => ({ id, name: id, running: true }));
    await page.addInitScript(() => localStorage.setItem("survng.semanticSearchHistory.v1", JSON.stringify(
      ["red car", "man", "van", "dog", "bike"].map((query) => ({ query, cameraId: "", attributes: [], searchedAt: "" })),
    )));
    await page.goto(base);
    await page.getByRole("checkbox", { name: "Skirt or dress" }).waitFor({ state: "attached" });
    const layout = await page.evaluate(() => {
      const whole = (selector) => {
        const element = document.querySelector(selector);
        return element ? element.clientHeight >= element.scrollHeight - 1 : null;
      };
      const column = document.querySelector(".search-scope-panel");
      return {
        cameras: whole(".search-camera-list"),
        attributes: whole(".search-attribute-panel"),
        history: whole(".search-history-panel"),
        columnScrolls: getComputedStyle(column).overflowY,
      };
    });
    assert.deepEqual(layout, { cameras: true, attributes: true, history: true, columnScrolls: "auto" }, JSON.stringify(viewport));
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // With only a calibration notice (after a model upgrade) the column also
  // scrolls as a whole instead of squeezing cameras and recent searches.
  {
    const harness = await openPage({ width: 844, height: 390 });
    const { page } = harness;
    harness.statuses = ["mismatch"];
    harness.extraCameras = ["yard", "drive", "porch"].map((id) => ({ id, name: id, running: true }));
    await page.addInitScript(() => localStorage.setItem("survng.semanticSearchHistory.v1", JSON.stringify(
      ["red car", "man", "van", "dog", "bike"].map((query) => ({ query, cameraId: "", attributes: [], searchedAt: "" })),
    )));
    await page.goto(base);
    await page.getByText("different Smart Search model").waitFor();
    const whole = await page.evaluate(() => [".search-camera-list", ".search-history-panel"].map((selector) => {
      const element = document.querySelector(selector);
      return element.clientHeight >= element.scrollHeight - 1;
    }));
    assert.deepEqual(whole, [true, true]);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // After unticking the last attribute, a failed search keeps the camera.
  {
    const harness = await openPage();
    const { page } = harness;
    await page.goto(base);
    await page.getByRole("button", { name: "Front Gate", exact: true }).click();
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.getByText("1 visual matches for Hat").waitFor();
    await page.getByRole("checkbox", { name: "Hat" }).uncheck();
    await page.waitForFunction((expected) => { const params = new URL(location.href).searchParams; params.delete("days"); return `?${params}` === expected; }, "?camera=gate");
    harness.failWith503 = true;
    // click(), not check(): the failed search unticks the box again (see above).
    await page.getByRole("checkbox", { name: "Hat" }).click();
    await page.locator(".semantic-search-error").waitFor();
    assert.equal(await page.getByRole("button", { name: "Front Gate", exact: true }).getAttribute("aria-pressed"), "true");
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A committed search with no results that loses a filter is refreshed too,
  // so the dead filter leaves the URL.
  {
    const harness = await openPage();
    const { page, requests } = harness;
    harness.emptyWithAttributes = true;
    await page.goto(base);
    await page.getByLabel("Describe what to find").fill("red car");
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.waitForFunction(() => new URL(location.href).searchParams.get("attr") === "hat");
    harness.refuseAttributes = true;
    harness.statuses = ["nohat"];
    // click(), not check(): the refusal unticks the box again (see above).
    await page.getByRole("checkbox", { name: "Male", exact: true }).click();
    await page.waitForFunction((expected) => { const params = new URL(location.href).searchParams; params.delete("days"); return `?${params}` === expected; }, "?q=red+car");
    assert.deepEqual(requests.at(-1), { query: "red car", camera_ids: [], attributes: [], limit: 100 });
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // With restored results on screen, a refused camera change is replayed too.
  {
    const harness = await openPage();
    const { page, requests } = harness;
    await page.goto(base);
    await page.getByLabel("Describe what to find").fill("man");
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.getByText("1 visual matches for “man” · Hat").waitFor();
    harness.statuses = ["waiting", "ready"];
    requests.length = 0;
    await page.reload();
    await page.getByText("1 visual matches for “man” · hat").waitFor();
    await page.getByRole("button", { name: "Front Gate", exact: true }).click();
    await page.getByText("Smart Search is not ready.").first().waitFor();
    await page.waitForFunction(() => new URL(location.href).searchParams.get("camera") === "gate", null, { timeout: 12000 });
    assert.deepEqual(requests.at(-1), { query: "man", camera_ids: ["gate"], attributes: ["hat"], limit: 100 });
    assert.equal(requests.length, 2);
    assert.equal(await page.locator(".semantic-search-error").count(), 0);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  {
    const harness = await openPage();
    const { page, requests } = harness;
    harness.statuses = ["error"];
    await page.goto(`${base}?q=man&attr=hat`);
    await page.getByRole("button", { name: "Remove hat filter" }).click();
    await page.waitForFunction(() => !new URL(location.href).searchParams.has("attr"));
    assert.deepEqual(requests.at(-1), { query: "man", camera_ids: [], attributes: [], limit: 100 });
    assert.deepEqual(harness.errors, []);
    await page.close();
  }
} finally {
  await browser.close();
  server.close();
}
console.log("smart search attribute browser tests passed");
