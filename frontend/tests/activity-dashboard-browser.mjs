// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage();
  const base = process.env.LIVE_PREVIEW_URL || "http://127.0.0.1:5182/";
  // Isolate the polling fallback from the preview's healthy camera events.
  await page.route("**/api/events/stream*", (route) => route.fulfill({ status: 204 }));
  let online = false;
  let enabled = true;
  await page.route("**/api/cameras", (route) => route.fulfill(online
    ? { json: [{ id: "workshop", expected_enabled: enabled }] }
    : { status: 503, json: {} }));

  await page.goto(new URL("/admin?section=telemetry&subsection=activity", base).href);
  const workshop = page.locator(".activity-row").filter({ hasText: "Workshop" });
  const silent = workshop.locator(".activity-chip");
  await workshop.waitFor();
  assert.equal(await silent.count(), 0, "unavailable camera status cannot establish silence");

  const refresh = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  online = true;
  await refresh();
  await silent.waitFor();
  enabled = false;
  await refresh();
  await silent.waitFor({ state: "detached" });
  await workshop.waitFor();

  // Keep the pointer on a late bucket while switching range with the keyboard.
  await page.getByRole("button", { name: "30 days", exact: true }).click();
  const buckets = page.locator('.activity-chart rect[fill="transparent"]');
  await buckets.nth(29).hover({ position: { x: 1, y: 1 } });
  const tip = page.locator(".activity-tip");
  await tip.waitFor();
  // The levels add up to the bar's total, and each has a segment to match.
  const numbers = (await tip.locator("span").allTextContents()).map((text) => /^(High|Normal|Low) ([\d,]+)$/.exec(text)).filter(Boolean);
  assert.deepEqual(numbers.map((match) => match[1]), ["High", "Normal", "Low"]);
  const count = (text) => Number(text.replace(/,/g, ""));
  assert.equal(numbers.reduce((sum, match) => sum + count(match[2]), 0), count(await tip.locator("b").textContent()));
  assert.equal(await page.locator(".activity-chart .bar").nth(29).locator("rect").count(), numbers.filter((match) => count(match[2])).length);
  await page.getByRole("button", { name: "7 days", exact: true }).focus();
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelectorAll('.activity-chart rect[fill="transparent"]').length === 7);

  // With more than eight cameras the silent one ranks last, but is still listed.
  const now = Math.floor(Date.now() / 1000);
  const many = Array.from({ length: 11 }, (_, index) => `cam-${index}`);
  const rows = [];
  for (let day = 0; day < 9; day += 1) many.forEach((_, camera) => {
    if (camera === 10 && day < 2) return;
    for (let index = 0; index < 6 + (10 - camera); index += 1) rows.push([now - day * 86400 - index * 60 - 60, 0, [camera], [0], [], 1, 1]);
  });
  await page.route("**/api/incidents/activity*", (route) => route.fulfill({ json: { generated_at: now, days: 62, cameras: many, labels: ["person"], zones: [], rows } }));
  await page.route("**/api/config", async (route) => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({ json: { ...config, cameras: many.map((id) => ({ ...config.cameras[0], id, name: id })) } });
  });
  await page.route("**/api/cameras", (route) => route.fulfill({ json: many.map((id) => ({ id, expected_enabled: true })) }));
  await page.reload();
  const cameras = page.locator(".activity-card").filter({ has: page.getByRole("heading", { name: "Cameras" }) });
  await cameras.locator("li").filter({ hasText: "cam-10" }).locator(".activity-chip").waitFor();
  assert.equal(await cameras.locator("li").count(), 9);
  await cameras.getByRole("button", { name: "Show all 11" }).click();
  assert.equal(await cameras.locator("li").count(), 11);
  await cameras.getByRole("button", { name: "Show fewer" }).click();
  assert.equal(await cameras.locator("li").count(), 9);
  console.log("activity dashboard ok");
} finally {
  await browser.close();
}
