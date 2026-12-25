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
  const workshop = page.locator("button.activity-row").filter({ hasText: "Workshop" });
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
  const numbers = (await tip.locator("span").allTextContents()).map((text) => /^(High|Medium|Low) ([\d,]+)$/.exec(text)).filter(Boolean);
  assert.deepEqual(numbers.map((match) => match[1]), ["High", "Medium", "Low"]);
  const count = (text) => Number(text.replace(/,/g, ""));
  assert.equal(numbers.reduce((sum, match) => sum + count(match[2]), 0), count(await tip.locator("b").textContent()));
  assert.equal(await page.locator(".activity-chart .bar").nth(29).locator("rect").count(), numbers.filter((match) => count(match[2])).length);

  // A legend entry narrows the page to its level and keeps the others' totals.
  const legend = page.getByRole("group", { name: "Priority", exact: true });
  const legendText = await legend.getByRole("button").allTextContents();
  const highLegend = legend.getByRole("button", { name: /^High/ });
  await highLegend.click();
  await page.getByRole("button", { name: "Remove priority filter High" }).waitFor();
  assert.deepEqual(await legend.getByRole("button").allTextContents(), legendText);
  assert.equal(await page.locator(".activity-chart .bar rect.priority-normal, .activity-chart .bar rect.priority-low").count(), 0);
  assert.equal(await page.getByRole("button", { name: "High only" }).count(), 0);
  assert.equal(await page.getByRole("heading", { name: "Priority rules to consider" }).count(), 0);
  await highLegend.click();
  await page.locator(".activity-chart .bar rect.priority-normal").first().waitFor();

  // Hour of day can show High alone.
  await page.getByRole("button", { name: "High only" }).click();
  await page.getByRole("grid", { name: /^High priority: .* by weekday and hour$/ }).waitFor();

  // A suggestion opens the rule editor on that object and zone; nothing is saved yet.
  await page.getByRole("button", { name: /^Set priority for / }).first().click();
  const editor = page.getByRole("dialog");
  await editor.getByText("Camera zones (1 selected)").waitFor();
  assert.notEqual(await editor.getByLabel("Object").inputValue(), "");
  await editor.getByRole("button", { name: "Close" }).click();

  // A bar opens its day in Incidents, and a colour opens only that level.
  const address = async (link) => new URL(await link.getAttribute("href"), base).searchParams;
  const dayLinks = page.getByRole("link", { name: /^Open the incidents of / });
  await page.locator("button.activity-kpi").filter({ hasText: "Vehicles" }).click();
  // The category must still cover types absent from the selected camera or priority.
  assert.ok((await address(dayLinks.first())).get("activity_labels").split(",").includes("deliverytruck"));
  await page.locator("button.activity-kpi").filter({ hasText: "Incidents" }).click();
  // The latest day with incidents: today has none yet early in the morning.
  const lastBar = page.locator(".activity-chart .bar").filter({ has: page.locator("a") }).last().locator("a");
  const day = (await address(dayLinks.last())).get("day");
  assert.match(day, /^\d{4}-\d\d-\d\d$/);
  const listed = page.waitForRequest((request) => request.url().includes("/api/incidents/search") && request.url().includes("priority="));
  await lastBar.first().click();
  const search = new URL((await listed).url()).searchParams;
  assert.deepEqual([search.get("day"), search.get("event_type")], [day, "object"]);
  assert.equal(search.get("activity"), "day");
  assert.ok(["high", "normal", "low"].includes(search.get("priority")));
  assert.equal(new URL(page.url()).pathname, "/incidents");
  const cleared = page.waitForRequest((request) => request.url().includes("/api/incidents/search") && !request.url().includes("activity="));
  await page.getByRole("button", { name: "Remove Activity filter" }).click();
  assert.equal(new URL((await cleared).url()).searchParams.get("priority"), search.get("priority"));
  await page.goBack();
  await workshop.waitFor();

  // On a touch screen the first tap shows the numbers and the second opens the day.
  const phone = await browser.newContext({ hasTouch: true, viewport: { width: 390, height: 844 } });
  const touch = await phone.newPage();
  await touch.goto(new URL("/admin?section=telemetry&subsection=activity", base).href);
  const slot = touch.getByRole("link", { name: /^Open the incidents of / }).last();
  await slot.waitFor();
  await slot.scrollIntoViewIfNeeded();
  await slot.tap({ position: { x: 4, y: 4 } });
  await touch.locator(".activity-tip").waitFor();
  assert.equal(new URL(touch.url()).pathname, "/admin");
  await slot.tap({ position: { x: 4, y: 4 } });
  await touch.waitForURL("**/incidents?*");
  await phone.close();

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
  // Include two Medium people in every hour, regardless of the browser's zone.
  for (let hour = 0; hour < 24; hour += 1) {
    for (const offset of [60, 120]) rows.push([now - hour * 3600 - offset, 0, [0], [0], [], 1, 1]);
  }
  rows.push([now - 300, 0, [0], [0, 1], [], 1, 1]);
  await page.route("**/api/incidents/activity*", (route) => route.fulfill({ json: { generated_at: now, days: 62, cameras: many, labels: ["person", "dog"], zones: [], rows } }));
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
  // Every incident in this fixture is Medium, including those after hours.
  assert.ok(await page.locator(".activity-hours .cell[title*='with people']").count());
  await page.getByRole("button", { name: "High only" }).click();
  await page.getByRole("grid", { name: /^High priority:/ }).waitFor();
  assert.equal(await page.locator(".activity-hours .cell.warn, .activity-hours .cell[title*='with people']").count(), 0);
  await page.locator("button.activity-kpi").filter({ hasText: "People" }).click();
  await page.locator("button.activity-row").filter({ hasText: "dog" }).click();
  const filtered = page.waitForRequest((request) => request.url().includes("/api/incidents/search"));
  await page.locator(".activity-chart .bar a").first().click();
  const query = new URL((await filtered).url()).searchParams;
  assert.deepEqual([query.get("activity_labels"), query.get("object_label")], ["person", "dog"]);
  console.log("activity dashboard ok");
} finally {
  await browser.close();
}
