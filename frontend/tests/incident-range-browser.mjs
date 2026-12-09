import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

// The incidents page opens on one day. Range lists several days under a
// heading each; a heading opens its day alone. Zones and people offered
// follow the chosen cameras and objects.
const root = process.env.SURVNG_FRONTEND_BUILD ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`) : new URL("../../survng/static/", import.meta.url);
const server = createServer(async (req, res) => {
  try {
    const path = new URL(req.url, "http://localhost").pathname;
    const file = path.startsWith("/static/") ? path.slice(8) : "index.html";
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : file.endsWith(".woff2") ? "font/woff2" : "text/html");
    res.end(await readFile(new URL(file, root)));
  } catch { res.writeHead(404); res.end(); }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720"><rect width="1280" height="720" fill="#30483d"/></svg>';
const CAMERAS = [{ id: "front-door", name: "Front Door" }, { id: "driveway", name: "Front Driveway" }];
const PER_DAY = 3;
const addDays = (key, days) => new Date(Date.parse(`${key}T12:00:00Z`) + days * 86400000).toISOString().slice(0, 10);
const daysOf = (params) => {
  const end = params.get("end_day") || params.get("day");
  const start = params.get("start_day") || end;
  const days = [];
  for (let day = end; day >= start; day = addDays(day, -1)) days.push(day);
  return days;
};
// Noon UTC and the two hours before stay on the same date in any time zone the page may use.
const incidentsFor = (days) => days.flatMap((day) => Array.from({ length: PER_DAY }, (_, index) => {
  const at = `${day}T${String(12 - index).padStart(2, "0")}:00:00Z`;
  const id = `${day}-${index}`;
  const camera = CAMERAS[index % 2].id;
  return { id, incident_id: id, revision: 1, camera_id: camera, camera_ids: [camera], created_at: at, start_at: at, end_at: at, duration_seconds: 20,
    representative_event_id: Number(day.replaceAll("-", "")) * 10 + index, event_ids: [], review_verdict: null, labels: ["person"], has_objects: true, zones: ["Entry"],
    snapshot_path: "cover.webp", objects: [{ label: "person", confidence: .9, box: { x1: 300, y1: 200, x2: 600, y2: 600 }, detection_frame_width: 1280, detection_frame_height: 720 }] };
}));

try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [], searches = [], peopleQueries = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.endsWith("/face-names")) return route.fulfill({ json: { people: [{ id: 7, name: "Alex" }, { id: 9, name: "Sam" }] } });
    if (path.endsWith("/incidents/people")) {
      peopleQueries.push(Object.fromEntries(url.searchParams));
      return route.fulfill({ json: { person_ids: url.searchParams.get("camera_id") === "front-door" ? [7] : [7, 9], complete: true } });
    }
    if (path.endsWith("/incidents/search")) {
      const params = url.searchParams;
      searches.push(Object.fromEntries(params));
      const limit = Number(params.get("limit")), offset = Number(params.get("offset"));
      const camera = params.get("camera_id");
      const matched = incidentsFor(daysOf(params)).filter((item) => !camera || camera.split(",").includes(item.camera_id));
      const ranged = params.has("start_day");
      const counts = {};
      for (const item of matched) counts[item.start_at.slice(0, 10)] = (counts[item.start_at.slice(0, 10)] || 0) + 1;
      return route.fulfill({ json: { items: matched.slice(offset, offset + limit), total: matched.length,
        ...(ranged && offset === 0 ? { day_counts: counts } : {}),
        facets: { camera_ids: CAMERAS.map((item) => item.id), labels: ["person"], zones: camera === "front-door" ? ["Entry"] : ["Entry", "Yard"] } } });
    }
    if (path.endsWith(".jpg") || path.endsWith(".webp") || path.endsWith("/snapshot")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  const tiles = page.locator("#incident-results .live-activity-item");
  const headings = page.locator("#incident-results .incident-day-heading");
  const pane = page.getByRole("complementary", { name: "Incident filters" });
  const mode = pane.getByRole("group", { name: "Date view" });
  const lastSearch = () => searches.at(-1);
  const settle = async (check) => {
    for (let waited = 0; !check(lastSearch()) && waited < 5000; waited += 100) await page.waitForTimeout(100);
    assert.ok(check(lastSearch()), JSON.stringify(lastSearch()));
  };

  // One day is the default: no headings, and the list asks for that day.
  await page.goto(`${origin}/incidents`);
  await tiles.first().waitFor();
  const today = await page.getByLabel("Incident day").inputValue();
  assert.equal(await mode.getByRole("button", { name: "Day" }).getAttribute("aria-pressed"), "true");
  assert.equal(lastSearch().day, today);
  assert.equal(lastSearch().start_day, undefined);
  assert.equal(await headings.count(), 0);
  assert.equal(await tiles.count(), PER_DAY);

  // Range starts as the week ending on the day shown, a heading per day.
  await mode.getByRole("button", { name: "Range" }).click();
  await settle((search) => search.start_day === addDays(today, -6) && search.end_day === today && !search.day);
  await page.waitForFunction((count) => document.querySelectorAll("#incident-results .live-activity-item").length === count, 7 * PER_DAY);
  assert.equal(await headings.count(), 7);
  assert.match(await headings.first().innerText(), new RegExp(`^Today · [A-Z][a-z]{2}, [A-Z][a-z]{2} \\d{1,2}\\s+${PER_DAY} incidents\\s+Open this day$`));
  assert.equal(await page.getByLabel("Range start").inputValue(), addDays(today, -6));
  assert.equal(await page.getByLabel("Range end").inputValue(), today);
  assert.match(await page.locator(".shown-bubble").innerText(), /· 7 days$/);
  assert.match(await page.locator(".incident-gallery-status").innerText(), /in this range/);
  assert.equal(await pane.getByRole("button", { name: "Last 7 days" }).getAttribute("aria-pressed"), "true");
  // Each heading stays in view while its day's pictures scroll under it.
  assert.equal(await headings.first().evaluate((element) => getComputedStyle(element).position), "sticky");
  // A day's pictures start a new row below its heading.
  const firstOfSecondDay = await tiles.nth(PER_DAY).boundingBox();
  const lastOfFirstDay = await tiles.nth(PER_DAY - 1).boundingBox();
  assert.ok(firstOfSecondDay.y > lastOfFirstDay.y + lastOfFirstDay.height, "the next day starts below the last");
  // Arrow down goes to the nearest picture of the next row, across a heading.
  await tiles.first().locator(".live-activity-select").focus();
  await page.keyboard.press("ArrowDown");
  assert.equal(await page.evaluate(() => [...document.querySelectorAll("#incident-results .live-activity-select")].indexOf(document.activeElement)), PER_DAY);

  // Presets end today; the arrows move the whole range by its length.
  await pane.getByRole("button", { name: "Last 3 days" }).click();
  await settle((search) => search.start_day === addDays(today, -2) && search.end_day === today);
  assert.equal(await pane.getByRole("button", { name: "Next 3 days" }).isDisabled(), true);
  await pane.getByRole("button", { name: "Previous 3 days" }).click();
  await settle((search) => search.start_day === addDays(today, -5) && search.end_day === addDays(today, -3));
  // Moving the end before the start brings the start along.
  await page.getByLabel("Range end").fill(addDays(today, -8));
  await settle((search) => search.start_day === addDays(today, -8) && search.end_day === addDays(today, -8));
  await pane.getByRole("button", { name: "Last 3 days" }).click();
  await settle((search) => search.start_day === addDays(today, -2));
  // The end of a range offers the day before its first.
  await page.waitForFunction((count) => document.querySelectorAll("#incident-results .live-activity-item").length === count, 3 * PER_DAY);
  await page.locator(".incident-gallery-status").getByRole("button", { name: /^Add [A-Z][a-z]{2}, [A-Z][a-z]{2} \d{1,2} to range$/ }).click();
  await settle((search) => search.start_day === addDays(today, -3) && search.end_day === today);

  // A heading opens its day in the default day view.
  const secondHeading = headings.nth(1);
  await secondHeading.waitFor();
  await secondHeading.getByRole("button", { name: /in day view$/ }).click();
  await settle((search) => search.day === addDays(today, -1) && !search.start_day);
  assert.equal(await mode.getByRole("button", { name: "Day" }).getAttribute("aria-pressed"), "true");
  assert.equal(await page.getByLabel("Incident day").inputValue(), addDays(today, -1));
  await page.waitForFunction(() => !document.querySelector("#incident-results .incident-day-heading"));

  // Zones and people offered follow the chosen cameras.
  await pane.locator("summary", { hasText: "Zones" }).click();
  await pane.locator("summary", { hasText: "People" }).click();
  await pane.getByRole("checkbox", { name: "Sam" }).waitFor();
  assert.equal(await pane.getByRole("checkbox", { name: "Yard" }).count(), 1);
  await pane.getByRole("checkbox", { name: "Front Door" }).check();
  await page.waitForFunction(() => ![...document.querySelectorAll(".incident-filter-pane label")].some((label) => label.textContent.trim() === "Yard"));
  await page.waitForFunction(() => ![...document.querySelectorAll(".incident-filter-pane label")].some((label) => label.textContent.trim() === "Sam"));
  assert.equal(await pane.getByRole("checkbox", { name: "Alex" }).count(), 1);
  assert.equal(peopleQueries.at(-1).camera_id, "front-door");
  assert.equal(peopleQueries.at(-1).day, addDays(today, -1));
  // A person link opens their incidents, including reviewed ones, on the source incident's day.
  const linkedDay = addDays(today, -2);
  searches.length = 0;
  await page.goto(`${origin}/incidents?person_id=7&day=${linkedDay}`);
  await tiles.first().waitFor();
  assert.equal(searches[0].person_id, "7");
  assert.equal(searches[0].day, linkedDay);
  assert.equal(searches[0].review, undefined);
  assert.equal(searches[0].event_type, "all");
  assert.equal(await pane.getByRole("checkbox", { name: "Alex" }).isChecked(), true);
  await page.getByLabel("Incident day").fill(addDays(today, -1));
  await settle(search => search.day === addDays(today, -1) && search.person_id === "7");
  assert.deepEqual(errors, []);
  console.log("Incident range: day view by default, range with headings, presets, arrows, widening, open a day, narrowed zones and people passed");
} finally {
  await browser.close();
  server.close();
}
