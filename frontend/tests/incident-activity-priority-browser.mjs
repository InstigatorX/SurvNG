import assert from "node:assert/strict";
import { chromium } from "playwright";
import { CAMERAS, storyIncident } from "./fixtures/incident-story.mjs";

const root = process.env.SURVNG_FRONTEND_BUILD ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`) : new URL("../../survng/static/", import.meta.url);
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const incident = { ...storyIncident(), priority: "high", priority_reason: "Car was active in Driveway on Front Driveway.",
    priority_candidates: [{ object_id: "object-car", observation_id: "obs-car-0", label: "car", camera_id: "front-driveway", zone: "Driveway" }] };
  const targets = [
    { camera_id: "front-driveway", camera_name: "Front Driveway", zone: "Driveway" },
    { camera_id: "lower-garage", camera_name: "Lower Garage", zone: "Driveway" },
  ];
  let rules = [];
  let lastPreview;
  let membershipQuery;
  let semanticPriority;
  let failNextPage = true;
  const ordinary = Array.from({ length: 1001 }, (_, i) => ({ id: `incident-ordinary-${i}`, priority: "normal" }));
  let viewer = false;
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("https://survng.test/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    if (path.startsWith("/static/") || !path.startsWith("/api/")) {
      const file = path.startsWith("/static/") ? path.slice(8) : "index.html";
      return route.fulfill({ path: new URL(file, root).pathname });
    }
    if (path === "/api/auth/session") return route.fulfill({ json: viewer ? { enabled: true, authenticated: true, user: { role: "viewer" } } : { enabled: false } });
    if (path === "/api/cameras") return route.fulfill({ json: CAMERAS });
    if (path === "/api/incidents/feed" && url.searchParams.get("priority") === "low,high") {
      if (Number(url.searchParams.get("offset")) === 0) {
        return route.fulfill({ json: { items: [incident], has_more: true } });
      }
      if (failNextPage) return route.fulfill({ status: 503, json: {} });
      return route.fulfill({ json: { items: [], has_more: false } });
    }
    if (path === "/api/incident-priority-rules/preview") {
      lastPreview = route.request().postDataJSON();
      return route.fulfill({ json: { matches: [{ incident_id: incident.id, start_at: incident.start_at, ...targets[0] }], scanned: 7, limit: 100 } });
    }
    if (path === "/api/incident-priority-rules") {
      if (method === "GET") return route.fulfill({ json: { rules, targets } });
      if (method === "POST") {
        rules = [{ ...route.request().postDataJSON(), id: 1 }];
        return route.fulfill({ json: rules[0] });
      }
    }
    if (path === "/api/incident-priority-rules/1") {
      if (method === "PUT") rules[0] = { ...route.request().postDataJSON(), id: 1 };
      if (method === "DELETE") rules = [];
      return route.fulfill({ json: rules[0] || {} });
    }
    if (path.includes("/incidents/notification/")) return route.fulfill({ json: { incident, notification: { state: "complete", revision: incident.revision } } });
    if (path === "/api/semantic-search" && method === "POST") {
      semanticPriority = route.request().postDataJSON().priority;
      return route.fulfill({ json: { results: [{ event: { id: 930 }, score: .9 }] } });
    }
    if (path === "/api/incidents/by-event/930") return route.fulfill({ json: incident });
    if (path === "/api/incidents/search" && url.searchParams.get("limit") === "100") {
      // The high-priority visual hit comes after the membership scan's 1,000-row
      // cap until the server applies the priority filter before pagination.
      membershipQuery = url.searchParams;
      const rows = membershipQuery.get("priority") === "high" ? [incident] : [...ordinary, incident];
      const offset = Number(membershipQuery.get("offset"));
      return route.fulfill({ json: { items: rows.slice(offset, offset + 100), total: rows.length } });
    }
    if (path === "/api/incidents/search") {
      return route.fulfill({ json: { items: [incident], total: 1, facets: { labels: ["car"], camera_ids: ["front-driveway"], zones: ["Driveway"] } } });
    }
    if (path.endsWith("/snapshot") || path.endsWith(".jpg")) return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"/>' });
    return route.fulfill({ json: {} });
  });

  const priorities = page.getByRole("group", { name: "Priority filter" });
  const level = (name) => priorities.getByRole("button", { name, exact: true });
  const selected = () => priorities.getByRole("button", { pressed: true }).allTextContents();
  const feed = (priority) => page.waitForRequest((request) => {
    const url = new URL(request.url());
    return url.pathname === "/api/incidents/feed" && url.searchParams.get("priority") === priority;
  });
  await Promise.all([feed("normal,high"), page.goto("https://survng.test/live")]);
  await page.locator(".live-activity-filters summary").click();
  assert.deepEqual(await selected(), ["Normal", "High"]);
  await Promise.all([feed(null), level("Low").click()]);
  await Promise.all([feed("low,high"), level("Normal").click()]);
  assert.deepEqual(await selected(), ["Low", "High"]);
  await page.locator(".live-activity-item").first().waitFor();
  await page.locator(".incident-pager").getByRole("button", { name: "Next" }).click();
  // A failed page change must not hide Retry behind the previous page's cards.
  const retry = page.locator(".live-activity-error").getByRole("button", { name: "Retry" });
  await retry.waitFor();
  failNextPage = false;
  await retry.click();
  await page.getByText("No incidents match the current filters.").waitFor();
  await page.goto(`https://survng.test/incidents/${incident.id}`);
  await page.getByRole("button", { name: "Explain high priority" }).click();
  let dialog = page.getByRole("dialog");
  assert.equal(await dialog.getByText(incident.priority_reason).isVisible(), true);
  await dialog.getByRole("button", { name: "Close" }).click();
  await page.locator(".story-sections").getByRole("button", { name: /^Sightings/ }).click();
  await page.locator(".story-card").filter({ hasText: "Car" }).first().click();
  await page.getByRole("button", { name: "Set priority for similar activity" }).click();
  dialog = page.getByRole("dialog");
  await dialog.getByLabel("Object", { exact: true }).waitFor();
  assert.equal(await dialog.getByLabel("Object", { exact: true }).inputValue(), "car");
  assert.ok(await dialog.getByLabel("Driveway · Front Driveway").isChecked());
  await dialog.getByLabel("Driveway · Lower Garage").check();
  await dialog.getByLabel("Priority", { exact: true }).selectOption("high");
  await dialog.getByRole("button", { name: "Preview matches" }).click();
  await dialog.getByRole("link").waitFor();
  assert.equal(new URL(await dialog.getByRole("link").getAttribute("href"), page.url()).pathname, `/incidents/${incident.id}`);
  assert.deepEqual(lastPreview, { label: "car", priority: "high", targets: targets.map(({ camera_id, zone }) => ({ camera_id, zone })) });
  assert.equal(rules.length, 0);
  await dialog.getByRole("button", { name: "Save rule" }).click();
  await dialog.getByText("Rule saved.").waitFor();

  await page.goto("https://survng.test/incidents");
  const filtered = Promise.all(["/api/incidents/search", "/api/incidents/people"].map((path) =>
    page.waitForResponse((response) => {
      const url = new URL(response.url());
      return url.pathname === path && url.searchParams.get("priority") === "high";
    })));
  await priorities.waitFor();
  assert.deepEqual(await selected(), ["Low", "Normal", "High"]);
  await level("Low").click();
  assert.deepEqual(await selected(), ["Normal", "High"]);
  await level("Normal").click();
  await filtered;
  const query = page.getByLabel("Describe incidents to find");
  await query.fill("car pulling into the driveway");
  await query.press("Enter");
  await page.getByText("All 1 match.", { exact: true }).waitFor();
  assert.equal(semanticPriority, "high");
  assert.equal(membershipQuery.get("priority"), "high");
  assert.equal(membershipQuery.get("review"), "unreviewed");
  assert.equal(await page.locator("#incident-results").getByRole("button", { name: "Explain high priority" }).count(), 1);
  await page.getByRole("button", { name: "Reset semantic incident search" }).click();
  await level("High").click();
  assert.deepEqual(await selected(), ["Low", "Normal"]);
  await page.getByRole("button", { name: "Priority rules", exact: true }).click();
  await dialog.getByRole("button", { name: "Edit", exact: true }).click();
  await dialog.getByLabel("Priority", { exact: true }).selectOption("low");
  await dialog.getByRole("button", { name: "Save rule" }).click();
  await dialog.getByText("car · Low").waitFor();
  await dialog.getByRole("button", { name: "Edit", exact: true }).click();
  await dialog.getByRole("button", { name: "Remove rule", exact: true }).click();
  await dialog.getByRole("button", { name: "Confirm removal" }).click();
  await dialog.getByText("No priority rules yet.").waitFor();
  viewer = true;
  await page.reload();
  await page.getByRole("button", { name: "Explain high priority" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Priority rules", exact: true }).count(), 0);
  assert.deepEqual(errors, []);
  console.log("Incident priority gallery, rules, preview and viewer permissions passed");
} finally { await browser.close(); }
