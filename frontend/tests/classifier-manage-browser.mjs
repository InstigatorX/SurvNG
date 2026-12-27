import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

// The Classifier page lists every classifier on the left; the selected one has
// Classes and Settings tabs, and "New classifier" (or Clone) opens a four-step
// form. Every API answer here is a stub: nothing reaches a server.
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

const klass = (key, label, prompts, extra = {}) => ({ key, label, prompts, archived: false, measured: true, samples: 4, visits: 3, in_probe: true, example: null, logo: null, ...extra });
function classifier(fields) {
  const enabled = fields.enabled !== false;
  return {
    noun: "", background: "tagged", other_prompts: [], min_side: 64, revision: 1, other_tags: { visits: 2 }, ignored: { visits: 0 },
    other_example: null, min_visits: 2, ...fields, enabled, state: enabled ? "active" : "disabled",
  };
}

async function open(viewport = { width: 1440, height: 900 }) {
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("dialog", (dialog) => void dialog.accept());
  const sent = [];
  const store = new Map([
    ["delivery_vehicle", classifier({ key: "delivery_vehicle", name: "Delivery vehicle", ignored: { visits: 1 }, labels: ["car"], noun: "vehicle", background: "auto", other_prompts: ["a car"],
      classes: [klass("fedex", "FedEx", ["a FedEx truck"]), klass("ups", "UPS", ["a brown UPS truck"]), klass("dhl", "DHL", ["a yellow DHL van"], { archived: true })] })],
    ["uniform", classifier({ key: "uniform", name: "Uniform", labels: ["person"], enabled: false, classes: [klass("mail", "Mail carrier", ["a mail carrier"])] })],
  ]);
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/survng/, "");
    const method = request.method();
    const body = method === "GET" || method === "DELETE" ? null : request.postDataJSON();
    if (method !== "GET") sent.push({ method, path, body });
    if (path === "/api/auth/session") return route.fulfill({ json: { enabled: false } });
    if (path === "/api/semantic-search/status") return route.fulfill({ json: {} });
    if (path === "/api/semantic-search") return route.fulfill({ json: { results: [1, 2, 3].map((n) => ({
      incident_id: `visit-${n}`,
      evidence: { observation_id: `observation-${n}`, object_label: body.object_labels?.[0] },
    })) } });
    if (path.startsWith("/api/object-classifiers/crops/")) return route.fulfill({
      contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="248" height="95"><rect width="248" height="95" fill="#224"/></svg>',
    });
    if (path === "/api/object-classifiers") {
      if (method === "POST") {
        const created = classifier({ ...body, classes: body.classes.map((item) => klass(item.key, item.label, item.prompts, { visits: 0, samples: 0 })) });
        store.set(created.key, created);
        return route.fulfill({ json: created });
      }
      return route.fulfill({ json: { classifiers: [...store.values()] } });
    }
    const match = /^\/api\/object-classifiers\/([^/]+)(\/.*)?$/.exec(path);
    const item = match && store.get(match[1]);
    if (!item) return route.fulfill({ status: 404, json: { detail: "classifier was not found" } });
    const rest = match[2] || "";
    const save = (next) => { const value = { ...next, revision: next.revision + 1, state: next.enabled ? "active" : "disabled" }; store.set(item.key, value); return route.fulfill({ json: value }); };
    if (!rest && method === "PATCH") return save({ ...item, ...body });
    if (!rest && method === "DELETE") { store.delete(item.key); return route.fulfill({ json: { removed: item.key } }); }
    if (rest === "/status") return route.fulfill({ json: { named: Object.fromEntries(item.classes.map((entry) => [entry.key, 10])), trained_at: "2026-03-08T12:00:00Z", training_in: null, scoring: null } });
    if (rest === "/ignored" && method === "POST") {
      item.ignored.visits = 0;
      return route.fulfill({ json: { tagged: body.objects, failed: [], classifier: item } });
    }
    if (rest === "/ignored" && item.ignored.visits) return route.fulfill({ json: { total: 1, has_more: false, visits: [{
      incident_id: "visit-1", start_epoch: 1798052449, camera_ids: [],
      objects: [{ object_id: "car-1", ignored: true, crops: [] }],
    }] } });
    if (rest.startsWith("/review") || rest.startsWith("/tagged") || rest.startsWith("/ignored")) return route.fulfill({ json: { total: 0, has_more: false, visits: [] } });
    if (rest === "/search") return route.fulfill({ json: { hidden: 2, visits: [{
      incident_id: "visit-1", start_epoch: 1798052449, camera_ids: ["drive"], answered: body.query === "delivery truck",
      objects: [{ object_id: "car-1", crops: [
        { observation_id: "observation-1", frame_source: "recorded_main", width: 248, height: 95 },
        { observation_id: "observation-2", frame_source: "live_fast_path", width: 160, height: 74 },
      ] }],
    }] } });
    if (rest === "/classes" && method === "POST") {
      const known = item.classes.find((entry) => entry.key === body.key);
      const classes = known ? item.classes.map((entry) => (entry.key === body.key ? { ...entry, archived: false } : entry)) : [...item.classes, klass(body.key, body.label, body.prompts, { visits: 0 })];
      return save({ ...item, classes });
    }
    const classMatch = /^\/classes\/([^/]+)$/.exec(rest);
    if (classMatch && method === "PATCH") return save({ ...item, classes: item.classes.map((entry) => (entry.key === classMatch[1] ? { ...entry, ...body } : entry)) });
    if (classMatch && method === "DELETE") return save({ ...item, classes: item.classes.map((entry) => (entry.key === classMatch[1] ? { ...entry, archived: true } : entry)) });
    return route.fulfill({ status: 404, json: { detail: "not stubbed" } });
  });
  await page.goto(`${origin}/survng/classifier`);
  await page.locator(".classifier-rail-item").first().waitFor();
  return { page, errors, sent, store };
}
const tab = (page, name) => page.getByRole("navigation", { name: "Classifier views" }).getByRole("button", { name: new RegExp(`^${name}`) });
const last = (sent, method, path) => [...sent].reverse().find((item) => item.method === method && item.path === path);

try {
  for (const width of [1440, 390]) {
    const { page, errors, sent } = await open({ width, height: 900 });
    await tab(page, "Search").click();
    const input = page.getByLabel("Smart Search", { exact: true });
    await input.fill("pickup truck");
    await page.locator(".classifier-search button[type=submit]").click();
    const card = page.locator(".classifier-visit").first();
    await card.waitFor();
    // One request finds the visits; what is already answered is counted, not shown.
    assert.deepEqual(sent.map((item) => item.path), ["/api/object-classifiers/delivery_vehicle/search"]);
    assert.equal(sent[0].body.query, "pickup truck");
    assert.match(await page.locator(".classifier-summary").textContent(), /1 to tag for “pickup truck” · 2 already answered, hidden/);
    assert.deepEqual(await card.locator(".classifier-crop small").allTextContents(), ["Main · 248 × 95", "Live · 160 × 74"]);
    assert.equal(await card.locator("img").first().evaluate((img) => getComputedStyle(img).objectFit), "contain");
    await card.getByRole("checkbox", { checked: true }).waitFor();
    await input.fill("delivery truck");
    await page.locator(".classifier-search button[type=submit]").click();
    await card.getByText("Another object here is answered").waitFor();
    await card.getByRole("checkbox", { checked: false }).waitFor();
    assert.equal(await page.getByRole("toolbar", { name: "Selected visits" }).count(), 0);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.deepEqual(errors, []);
    await page.close();
  }

  // Ignoring a visit can be undone after its pictures expire.
  {
    const { page, sent, errors } = await open();
    await page.getByTitle("Show the visits you ignored").click();
    const card = page.locator(".classifier-visit");
    await card.waitFor();
    assert.match(await card.innerText(), /No retained picture/);
    assert.doesNotMatch(await card.locator(".classifier-when").innerText(), /^·/);
    await card.getByRole("button", { name: "Stop ignoring" }).click();
    await card.waitFor({ state: "detached" });
    assert.deepEqual(last(sent, "POST", "/api/object-classifiers/delivery_vehicle/ignored").body,
      { ignored: false, objects: ["car-1"] });
    assert.deepEqual(errors, []);
    await page.close();
  }

  // The list: every classifier, grouped by label, the one that is on chosen first.
  {
    const { page, errors, sent } = await open();
    const rail = page.locator(".classifier-rail");
    assert.deepEqual((await rail.locator(".classifier-rail-section h3").allTextContents()).map((text) => text.toLowerCase()), ["car", "person"]);
    assert.equal(await rail.locator(".classifier-rail-item").count(), 2);
    assert.match(await rail.locator(".classifier-rail-item.active").textContent(), /Delivery vehicle/);
    assert.match(await rail.locator(".classifier-rail-item", { hasText: "Uniform" }).textContent(), /Off · 1 class/);
    assert.equal(await page.locator(".classifier-state-pill").textContent(), "Active");
    assert.match(await page.locator(".classifier-crumb").textContent(), /Names car objects · 20 named/);

    // Classes: archived ones are listed apart; edit, archive, add and restore.
    await tab(page, "Classes").click();
    assert.equal(await page.locator(".classifier-classes tbody tr").count(), 3, "two classes and “Not any of these”");
    assert.match(await page.locator(".classifier-archived").textContent(), /DHL/);
    await page.getByRole("button", { name: "Edit UPS" }).click();
    await page.locator(".classifier-classes textarea").fill("a brown UPS truck\na UPS package car");
    await page.getByRole("button", { name: "Save" }).click();
    await page.getByRole("button", { name: "Edit UPS" }).waitFor();
    assert.deepEqual(last(sent, "PATCH", "/api/object-classifiers/delivery_vehicle/classes/ups").body, { label: "UPS", prompts: ["a brown UPS truck", "a UPS package car"] });
    await page.getByRole("button", { name: "Archive UPS" }).click();
    await page.locator(".classifier-archived", { hasText: "UPS" }).waitFor();
    assert.ok(last(sent, "DELETE", "/api/object-classifiers/delivery_vehicle/classes/ups"));
    await page.locator(".classifier-archived li", { hasText: "DHL" }).getByRole("button", { name: "Restore" }).click();
    await page.getByRole("button", { name: "Edit DHL" }).waitFor();
    assert.equal(last(sent, "POST", "/api/object-classifiers/delivery_vehicle/classes").body.key, "dhl", "Restore re-adds the same key");
    await page.getByRole("button", { name: "Add class", exact: true }).click();
    await page.getByRole("button", { name: "Add class", exact: true }).click();
    assert.ok(await page.locator(".classifier-add-class .classifier-field-error").first().isVisible(), "an empty class is not sent");
    await page.locator(".classifier-add-class input").fill("Amazon");
    await page.locator(".classifier-add-class textarea").fill("a blue Amazon van");
    await page.getByRole("button", { name: "Add class", exact: true }).click();
    await page.getByRole("button", { name: "Edit Amazon" }).waitFor();
    assert.deepEqual(last(sent, "POST", "/api/object-classifiers/delivery_vehicle/classes").body, { key: "amazon", label: "Amazon", prompts: ["a blue Amazon van"] });

    // Settings: only what changed is sent; Discard puts it back.
    await tab(page, "Settings").click();
    const name = page.getByLabel("Name", { exact: true });
    await name.fill("Delivery van");
    await page.getByLabel("Add a detector label").fill("truck");
    await page.getByLabel("Add a detector label").press("Enter");
    assert.match(await page.locator(".classifier-save-bar").textContent(), /Unsaved: name, labels/);
    await page.getByRole("button", { name: "Discard" }).click();
    assert.equal(await name.inputValue(), "Delivery vehicle");
    await name.fill("Delivery van");
    await page.getByRole("button", { name: "Save" }).click();
    await page.locator(".classifier-title h1", { hasText: "Delivery van" }).waitFor();
    assert.deepEqual(last(sent, "PATCH", "/api/object-classifiers/delivery_vehicle").body, { name: "Delivery van" });

    // An off classifier: training tabs wait, Classes and Settings stay open; Turn on.
    await page.locator(".classifier-rail-item", { hasText: "Uniform" }).click();
    assert.equal(await page.locator(".classifier-state-pill").textContent(), "Off");
    assert.ok(await tab(page, "To review").isDisabled());
    assert.equal(await tab(page, "Settings").getAttribute("aria-pressed"), "true", "Settings stays open");
    // Unsaved settings outlive a change made elsewhere on the page.
    await page.getByLabel(/^Name/).fill("Mail uniform");
    await page.getByRole("button", { name: "Turn on" }).click();
    await page.getByRole("button", { name: "Turn off" }).waitFor();
    assert.deepEqual(last(sent, "PATCH", "/api/object-classifiers/uniform").body, { enabled: true });
    assert.equal(await page.getByLabel(/^Name/).inputValue(), "Mail uniform", "Turn on keeps unsaved settings");
    await page.getByRole("button", { name: "Discard" }).click();
    assert.equal(await page.getByLabel(/^Name/).inputValue(), "Uniform");

    // Remove asks first, then the list moves on to the other classifier.
    await page.getByRole("button", { name: "Remove", exact: true }).click();
    await page.locator(".classifier-title h1", { hasText: "Delivery van" }).waitFor();
    assert.ok(last(sent, "DELETE", "/api/object-classifiers/uniform"));
    assert.equal(await page.locator(".classifier-rail-item").count(), 1);
    assert.deepEqual(errors, []);
    await page.close();
  }

  // New classifier: four steps, each checked before the next; then its Search tab.
  {
    const { page, errors, sent } = await open();
    await page.locator(".classifier-rail-new").click();
    assert.equal(await page.locator(".classifier-rail").count(), 0, "the form takes the page");
    await page.getByRole("button", { name: /^Next/ }).click();
    assert.equal(await page.locator(".classifier-field-error").count(), 2, "name and labels");
    await page.getByLabel(/^Name/).fill("Delivery vehicle");
    await page.getByLabel("Add a detector label").fill("car");
    await page.getByLabel("Add a detector label").press("Enter");
    await page.getByRole("button", { name: /^Next/ }).click();
    assert.match(await page.locator(".classifier-steps li.done").textContent(), /Delivery vehicle · car/);
    const card = page.locator(".classifier-draft-class").first();
    assert.equal(await page.locator(".classifier-new-aside h3").first().textContent(), "What this class finds", "no quotes before it has a name");
    await card.getByLabel("Class name").fill("FedEx");
    await card.getByLabel(/Text prompts/).pressSequentially("a FedEx truck", { delay: 20 });
    await page.locator(".classifier-preview-grid img").first().waitFor({ state: "attached" });
    assert.equal(sent.filter((item) => item.path === "/api/semantic-search").length, 1, "one search when typing pauses");
    await card.getByLabel(/Text prompts/).fill("a FedEx truck\na white van with a purple logo");
    const preview = last(sent, "POST", "/api/semantic-search").body;
    assert.equal(preview.query, "a FedEx truck");
    assert.deepEqual(preview.object_labels, ["car"]);
    await page.getByRole("button", { name: /^Next/ }).click();
    await page.getByRole("radio", { name: /Text prompts only/ }).check();
    await page.getByRole("button", { name: /^Next/ }).click();
    assert.ok(await page.locator(".classifier-field-error").first().isVisible(), "text prompts only needs other prompts");
    await page.getByLabel(/Other text prompts/).fill("a parked car");
    await page.getByRole("button", { name: /^Next/ }).click();
    await page.getByRole("button", { name: "Create classifier" }).click();
    await page.locator(".classifier-title h1", { hasText: "Delivery vehicle" }).last().waitFor();
    assert.deepEqual(last(sent, "POST", "/api/object-classifiers").body, {
      key: "delivery_vehicle_2", name: "Delivery vehicle", labels: ["car"], noun: "", background: "auto", other_prompts: ["a parked car"],
      classes: [{ key: "fedex", label: "FedEx", prompts: ["a FedEx truck", "a white van with a purple logo"] }], min_side: 64, enabled: true,
    });
    assert.equal(await tab(page, "Search").getAttribute("aria-pressed"), "true", "it opens on Search");
    assert.equal(await page.locator(".classifier-search input").first().inputValue(), "a FedEx truck");
    assert.equal(await page.locator(".classifier-rail-item").count(), 3);

    // Clone starts from the selected classifier's names and prompts.
    await page.getByRole("button", { name: "Clone" }).click();
    assert.equal(await page.getByLabel("Name", { exact: true }).inputValue(), "Copy of Delivery vehicle");
    assert.match(await page.locator(".classifier-new-head").textContent(), /tags and logos are not/);
    await page.getByRole("button", { name: "Classifiers" }).click();
    await page.locator(".classifier-rail").waitFor();
    assert.deepEqual(errors, []);
    await page.close();
  }

  // A phone: the list is a row above the page, and nothing is wider than the screen.
  {
    const { page, errors } = await open({ width: 390, height: 844 });
    for (const name of ["Classes", "Settings"]) {
      await tab(page, name).click();
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390, `${name} fits a phone`);
    }
    await page.locator(".classifier-rail-new").click();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390, "the form fits a phone");
    assert.deepEqual(errors, []);
    await page.close();
  }
} finally {
  await browser.close();
  server.close();
}
console.log("Classifier list, classes, settings, turn on, remove, new classifier, clone and phone layout passed");
