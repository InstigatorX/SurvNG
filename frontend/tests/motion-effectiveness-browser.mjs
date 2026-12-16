// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const url = new URL("/", process.env.LIVE_PREVIEW_URL).href;
  await page.route(url, async (route) => {
    const response = await route.fetch();
    const body = (await response.text()).replace("/src/App.jsx", "/tests/motion-effectiveness-preview.jsx");
    await route.fulfill({ response, body });
  });
  await page.addInitScript(() => {
    const original = window.fetch;
    window.pending = [];
    window.fetch = (url, options) => {
      if (!url.startsWith?.("/api/motion-effectiveness?")) return original(url, options);
      const params = new URL(url, location.origin).searchParams;
      // Deliberately allow late completion after an aborted camera request.
      return new Promise((resolve) => window.pending.push({
        camera: params.get("camera_id"), days: params.get("days"), signal: options.signal, resolve,
      }));
    };
  });
  async function expectRequests(start, camera, days = camera ? ["1", "7", "7"] : ["1", "7"]) {
    await page.waitForFunction((n) => window.pending.length >= n, start + days.length);
    const sent = await page.evaluate((i) => window.pending.slice(i).map(({ camera, days }) => [camera, days]), start);
    assert.deepEqual(sent.sort(), days.map((day) => [camera, day]));
  }
  async function finish(start, end, count, status = 200) {
    await page.evaluate(({ start, end, count, status }) => {
      for (const request of window.pending.slice(start, end)) {
        const stats = { allowed_events: count, depth_shadow: { decisions: count } };
        const by_camera = count ? { [request.camera || "first"]: { camera: stats } } : {};
        request.resolve(Response.json({ by_camera }, { status }));
      }
    }, { start, end, count, status });
  }
  await page.goto(url);
  await expectRequests(0, "first");
  await page.getByText("Loading motion history…").first().waitFor();
  await page.getByText("Switch", { exact: true }).click();
  // The prior camera still has telemetry. Neither panel may fall back to the site.
  await expectRequests(3, "gate & side+%/", ["7", "7"]);
  assert.equal(await page.getByText("Waiting for camera telemetry…", { exact: true }).count(), 2);
  assert.doesNotMatch(await page.locator("body").innerText(), /siteOnlyLabel|Detection at a glance/);
  await page.getByText("Telemetry arrived", { exact: true }).click();
  await expectRequests(5, "gate & side+%/", ["1"]);
  assert.doesNotMatch(await page.locator("body").innerText(), /siteOnlyLabel/);
  assert.ok(await page.evaluate(() => window.pending.slice(0, 3).every(({ signal }) => signal.aborted)));
  await finish(3, 6, 17);
  await page.getByText(/17 allowed/).waitFor();
  await page.getByText(/17 decisions/).waitFor();
  await finish(0, 3, 99);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expectRequests(6, "gate & side+%/");
  assert.doesNotMatch(await page.locator("body").innerText(), /99 allowed|99 decisions/);
  await finish(6, 9, 0, 503);
  await page.getByText("Effectiveness history unavailable").waitFor();
  await page.getByText("Depth shadow history unavailable").waitFor();
  await page.getByText("Motion history unavailable").waitFor();
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expectRequests(9, "gate & side+%/");
  await finish(9, 12, 0);
  await page.getByText(/No durable motion decisions/).waitFor();
  await page.getByText(/no recorded-frame correlations/).waitFor();
  await page.getByText("Site", { exact: true }).click();
  await expectRequests(12, null);
  await page.getByText(/siteOnlyLabel/).waitFor();
  await finish(12, 14, 31);
  await page.getByText(/31 decisions/).waitFor();
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
