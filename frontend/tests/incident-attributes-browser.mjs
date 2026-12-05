// Person attribute filters in the Incidents filter pane, against mocked APIs:
// the same groups and chips as Smart Search, applied at once like the other
// filter checks.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

const root = process.env.SURVNG_FRONTEND_BUILD ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`) : new URL("../../survng/static/", import.meta.url);
const server = createServer(async (req, res) => {
  try {
    const path = new URL(req.url, "http://localhost").pathname;
    const file = path.startsWith("/survng/static/") ? path.slice(15) : "index.html";
    let body = await readFile(new URL(file, root));
    if (file === "index.html") body = Buffer.from(body.toString().replaceAll('="/static/', '="/survng/static/').replace("<head>", '<head><script>window.__SURVNG_BASE_PATH__="/survng"</script>'));
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : file.endsWith(".woff2") ? "font/woff2" : "text/html");
    res.end(body);
  } catch { res.writeHead(404); res.end(); }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });

const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720"><rect width="1280" height="720" fill="#30483d"/></svg>';
const CAMERAS = [{ id: "front-door", name: "Front Door" }, { id: "driveway", name: "Front Driveway" }];
const START = Date.parse("2026-03-08T23:31:00Z");
const incidents = Array.from({ length: 8 }, (_, index) => {
  const at = new Date(START - index * 1500000).toISOString();
  const camera = CAMERAS[index % 2].id;
  return { id: `incident-${index}`, incident_id: `incident-${index}`, revision: 1, camera_id: camera, camera_ids: [camera], created_at: at, start_at: at, end_at: at,
    duration_seconds: 20, representative_event_id: 1000 + index, event_ids: [1000 + index], review_verdict: null, image_version: `v${index}`, labels: ["person"], has_objects: true, zones: ["Entry"],
    objects: [{ label: "person", confidence: .9, box: { x1: 300, y1: 200, x2: 600, y2: 600 }, detection_frame_width: 1280, detection_frame_height: 720 }] };
});
const GROUPS = [
  { key: "gender", label: "Gender", attributes: [{ key: "male", label: "Male" }, { key: "female", label: "Female" }] },
  { key: "headwear", label: "Headwear", attributes: [{ key: "hat", label: "Hat" }] },
  { key: "bag", label: "Bag", attributes: [{ key: "backpack", label: "Backpack" }] },
  { key: "glasses", label: "Glasses", attributes: [{ key: "glasses", label: "Glasses" }] },
  { key: "upper_clothing", label: "Upper clothing", attributes: [{ key: "long_sleeves", label: "Long sleeves" }] },
  { key: "lower_clothing", label: "Lower clothing", attributes: [{ key: "trousers", label: "Trousers" }] },
];
const LONG_GROUPS = [
  { key: "headwear", label: "Headwear", attributes: [{ key: "hat", label: "Hat with an unusually long descriptive calibration label" }] },
  GROUPS[0],
];
const STATES = {
  long: { state: "ready", detail: "", groups: LONG_GROUPS },
  ready: { state: "ready", detail: "", groups: GROUPS },
  missing: { state: "missing", detail: "no calibration file", groups: [] },
  error: { state: "error", detail: "Person attribute prompts could not be encoded; retrying shortly.", groups: [] },
};

async function openPage(viewport = { width: 1440, height: 900 }) {
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(10000);
  const harness = { page, statuses: ["ready"], posts: [], statusReads: 0, refuse: 0, errors: [], tags: { male: .9, hat: .8 } };
  page.on("pageerror", (error) => harness.errors.push(error.message));
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/api/cameras")) return route.fulfill({ json: CAMERAS });
    if (path.endsWith("/semantic-search/status")) {
      harness.statusReads += 1;
      const state = harness.statuses.length > 1 ? harness.statuses.shift() : harness.statuses[0];
      return route.fulfill({ json: { enabled: true, state: "ready", event_count: 8, attributes: STATES[state] } });
    }
    if (path.endsWith("/semantic-search")) {
      const body = route.request().postDataJSON();
      harness.posts.push(body);
      if (harness.refuse) return route.fulfill({ status: harness.refuse, json: { detail: "Person attributes are temporarily unavailable." } });
      return route.fulfill({ json: { results: [1000, 1001].map((id, rank) => ({ event: { id }, score: .9 - rank / 10, attributes: harness.tags })) } });
    }
    if (path.includes("/incidents/by-event/")) return route.fulfill({ json: incidents[Number(path.split("/").pop()) - 1000] });
    if (path.endsWith("/incidents/search")) {
      return route.fulfill({ json: { items: incidents, total: incidents.length, facets: { camera_ids: CAMERAS.map((camera) => camera.id), labels: ["person"], zones: ["Entry"] } } });
    }
    if (path.endsWith(".jpg") || path.endsWith(".webp") || path.endsWith("/snapshot")) return route.fulfill({ contentType: "image/svg+xml", body: svg });
    return route.fulfill({ json: {} });
  });
  return harness;
}

// Poll a condition on the test side (requests seen by the mock).
async function until(condition, message, timeout = 10000) {
  const deadline = Date.now() + timeout;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`timed out: ${message}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}
const shown = (page, text) => page.locator(".shown-bubble", { hasText: text });
const tiles = (page) => page.locator("#incident-results .live-activity-item");
const section = (page) => page.locator(".incident-filter-attributes");
const openSection = (page) => section(page).locator("summary").click();

try {
  // Without a calibration there is no attribute section.
  {
    const harness = await openPage();
    const { page } = harness;
    harness.statuses = ["missing"];
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await page.waitForTimeout(300);
    assert.equal(await section(page).count(), 0);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // Ticking an attribute searches person crops at once, with no description;
  // tiles carry the same chips as Smart Search; unticking goes back to the list.
  {
    const harness = await openPage();
    const { page, posts } = harness;
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    assert.equal(await section(page).getAttribute("open"), null, "the section starts collapsed like Zones and People");
    assert.equal(await section(page).locator(".incident-filter-count").textContent(), "All");
    await openSection(page);
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await shown(page, "2 matches").waitFor();
    assert.equal(posts.length, 1);
    assert.equal(posts[0].query, "");
    assert.deepEqual(posts[0].attributes, ["hat"]);
    assert.equal(await tiles(page).count(), 2);
    // The attribute filtered on comes first, so a clipped row still shows it.
    assert.deepEqual(await tiles(page).first().locator(".person-attribute-chips > span").allTextContents(), ["Hat", "Male"]);
    assert.equal(await tiles(page).first().locator(".person-attribute-chips").getAttribute("title"), "Hat, Male");
    assert.match(await tiles(page).first().locator(".live-activity-select").getAttribute("aria-label"), /person attributes Hat, Male$/);
    assert.match(await page.locator(".incident-semantic-search > small").textContent(), /visual matches for Hat using/);
    assert.equal(await section(page).locator(".incident-filter-count").textContent(), "1 selected");
    assert.equal(await page.getByRole("button", { name: /Clear filters/ }).textContent(), "Clear filters (1)");
    // Same group widens, another group narrows: both sent together.
    await page.getByRole("checkbox", { name: "Male", exact: true }).check();
    await until(() => posts.length === 2, "second search");
    assert.deepEqual(posts.at(-1).attributes, ["hat", "male"]);
    // Unticking everything returns to the day's list.
    await page.getByRole("checkbox", { name: "Male", exact: true }).uncheck();
    await page.getByRole("checkbox", { name: "Hat" }).uncheck();
    await shown(page, "8 shown").waitFor();
    assert.equal(await tiles(page).first().locator(".person-attribute-chips").count(), 0);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // Clear filters and showing motion both drop the attributes.
  {
    const harness = await openPage();
    const { page } = harness;
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await openSection(page);
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await shown(page, "2 matches").waitFor();
    await page.getByRole("button", { name: /Clear filters/ }).click();
    await shown(page, "8 shown").waitFor();
    assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), false);
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await shown(page, "2 matches").waitFor();
    // Motion as well: a visual search finds objects only, so it ends; the
    // attributes stay offered for the objects still listed.
    await page.getByRole("button", { name: "Motion" }).click();
    await shown(page, "8 shown").waitFor();
    assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), false);
    // Motion alone: attributes describe objects, not motion.
    await page.getByRole("button", { name: "Objects" }).click();
    await page.waitForTimeout(300);
    assert.equal(await section(page).count(), 0, "attributes describe objects, not motion");
    await page.getByRole("button", { name: "Motion" }).click();
    await openSection(page);
    assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), false);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A refused attribute search re-checks status; a ticked attribute that is not
  // offered right now stays listed so it can be cleared.
  {
    const harness = await openPage();
    const { page, posts } = harness;
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await openSection(page);
    harness.refuse = 503;
    harness.statuses = ["error"];
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.getByText("Person attributes are temporarily unavailable.").first().waitFor();
    await page.getByText("Not offered now").waitFor();
    // It keeps its name while not offered.
    assert.equal(await section(page).locator(".person-attribute-check span").last().textContent(), "Hat");
    assert.equal(harness.statusReads, 2, "one load, one re-check after the refusal");
    harness.refuse = 0;
    // Unticking it clears the search; with nothing offered the section goes too.
    await page.getByRole("checkbox", { name: "hat" }).click();
    await shown(page, "8 shown").waitFor();
    assert.equal(await section(page).count(), 0);
    assert.equal(await page.locator(".incident-semantic-search.error").count(), 0);
    assert.equal(posts.length, 1);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }
  // A tile with more tags than fit shows only whole chips, filtered ones first.
  {
    const harness = await openPage({ width: 1280, height: 800 });
    const { page } = harness;
    harness.tags = { male: .9, backpack: .8, glasses: .8, hat: .8, long_sleeves: .8, trousers: .8 };
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await openSection(page);
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await shown(page, "2 matches").waitFor();
    const chips = await tiles(page).first().locator(".person-attribute-chips").evaluate((row) => {
      const box = row.getBoundingClientRect();
      return [...row.children].map((chip) => {
        const rect = chip.getBoundingClientRect();
        return { text: chip.textContent, visible: rect.top < box.bottom, whole: rect.right <= box.right + 0.5 };
      });
    });
    const visible = chips.filter((chip) => chip.visible);
    assert.equal(visible[0].text, "Hat");
    assert.ok(visible.length < chips.length, "some chips are hidden at this width");
    assert.ok(visible.every((chip) => chip.whole), JSON.stringify(chips));
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A first chip longer than the row stays inside it (ending in an ellipsis).
  {
    const harness = await openPage({ width: 1280, height: 800 });
    const { page } = harness;
    harness.statuses = ["long"];
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await openSection(page);
    await page.getByRole("checkbox", { name: /Hat/ }).check();
    await shown(page, "2 matches").waitFor();
    const fit = await tiles(page).first().locator(".person-attribute-chips").evaluate((row) => {
      const chip = row.firstElementChild;
      const box = row.getBoundingClientRect(), rect = chip.getBoundingClientRect();
      return { inside: rect.right <= box.right + 0.5, ellipsis: getComputedStyle(chip).textOverflow, truncated: chip.scrollWidth > chip.clientWidth };
    });
    assert.deepEqual(fit, { inside: true, ellipsis: "ellipsis", truncated: true });
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // Ticking refines what is typed but not yet searched, and leaves it in the box.
  {
    const harness = await openPage();
    const { page, posts } = harness;
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await page.getByLabel("Describe incidents to find").fill("red jacket");
    await openSection(page);
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await shown(page, "2 matches").waitFor();
    assert.deepEqual([posts[0].query, posts[0].attributes], ["red jacket", ["hat"]]);
    assert.equal(await page.getByLabel("Describe incidents to find").inputValue(), "red jacket");
    // Reset clears the search and the attributes.
    await page.getByRole("button", { name: "Reset semantic incident search" }).click();
    await shown(page, "8 shown").waitFor();
    assert.equal(await page.getByRole("checkbox", { name: "Hat" }).isChecked(), false);
    assert.equal(await page.getByLabel("Describe incidents to find").inputValue(), "");
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // A search refused while Smart Search is not ready runs again once it is.
  {
    const harness = await openPage();
    const { page, posts } = harness;
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await openSection(page);
    harness.refuse = 503;
    harness.statuses = ["error", "ready"];
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await page.getByText("Person attributes are temporarily unavailable.").first().waitFor();
    harness.refuse = 0;
    await shown(page, "2 matches").waitFor({ timeout: 12000 });
    assert.equal(posts.length, 2);
    assert.deepEqual(posts[1].attributes, ["hat"]);
    assert.equal(await page.locator(".incident-semantic-search.error").count(), 0);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }

  // The mobile filter sheet has the same section and applies ticks at once.
  {
    const harness = await openPage({ width: 390, height: 844 });
    const { page, posts } = harness;
    await page.goto(`${origin}/survng/incidents`);
    await tiles(page).first().waitFor();
    await page.getByRole("button", { name: /Filters/ }).click();
    await openSection(page);
    await page.getByRole("checkbox", { name: "Hat" }).check();
    await until(() => posts.length === 1, "mobile search");
    assert.deepEqual(posts[0].attributes, ["hat"]);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(overflow <= 0, `no horizontal scroll (${overflow})`);
    assert.deepEqual(harness.errors, []);
    await page.close();
  }
} finally {
  await browser.close();
  server.close();
}
console.log("incident person attribute browser tests passed");
