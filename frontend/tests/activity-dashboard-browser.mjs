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
  await page.locator(".activity-tip").waitFor();
  await page.getByRole("button", { name: "7 days", exact: true }).focus();
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelectorAll('.activity-chart rect[fill="transparent"]').length === 7);
  console.log("activity dashboard ok");
} finally {
  await browser.close();
}
