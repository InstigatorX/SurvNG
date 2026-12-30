import assert from "node:assert/strict";
import { chromium } from "playwright";

const root = process.env.SURVNG_FRONTEND_BUILD
  ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`)
  : new URL("../../survng/static/", import.meta.url);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage();
  const events = [{
    seq: 1, camera_id: "field", topic: "tns1:RuleEngine/FieldDetector/ObjectsInside",
    classification: "motion", rule_class: "vehicle", recognized: true, changed: true,
    active: true, reported_state: true, simple_items: [{ name: "objectid", value: "67" }],
  }];
  const cameras = {
    field: {
      classes: { motion: { active: true }, person: { active: true } },
      rules: { person: { active: true }, vehicle: { active: true }, animal: { active: false } },
    },
  };
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/onvif-inspector/state") return route.fulfill({ json: { cameras } });
    if (url.pathname === "/api/onvif-inspector/events") {
      const after = Number(url.searchParams.get("after"));
      return route.fulfill({ json: { events: events.filter((e) => e.seq > after), next: 1 } });
    }
    if (url.pathname.startsWith("/static/")) {
      return route.fulfill({ path: new URL(url.pathname.slice(8), root).pathname });
    }
    return route.abort();
  });
  await page.goto("http://inspector.test/static/onvif.html");
  const cells = page.locator(".table-scroll:not(.event-list) tbody td.state");
  await cells.first().waitFor();
  assert.deepEqual(await cells.allInnerTexts(), ["●", "●", "● rule", "○ rule", "·"]);
  await page.locator(".search input").fill("vehicle rule");
  const row = page.locator(".event-row");
  await row.click();
  assert.equal(await row.locator(".rule-marker").innerText(), "rule");
  const detail = await page.locator(".detail").innerText();
  assert.match(detail, /Classification\s+motion/i);
  assert.match(detail, /Camera rule\s+vehicle rule/i);
  assert.match(detail, /does not confirm an object detection/i);
  assert.match(detail, /objectid\s+67/i);
} finally {
  await browser.close();
}
