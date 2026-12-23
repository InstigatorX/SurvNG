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
  console.log("activity dashboard ok");
} finally {
  await browser.close();
}
