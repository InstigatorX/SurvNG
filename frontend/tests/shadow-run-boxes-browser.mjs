// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

// The comparison page draws the detector's boxes over its pictures, shows
// every picture whole at its own 4:3 ratio, and asks for today's covers at
// the width they are shown at (times the pixel ratio, in fixed steps).
const T = Date.now() / 1000 - 3600;
const DETECTIONS = [
  { kind: "person", confidence: 0.87, box: [0.1, 0.2, 0.3, 0.8], in_zone: true, at_spot: false },
  { kind: "vehicle", confidence: 0.9, box: [0.5, 0.5, 0.9, 0.9], in_zone: true, at_spot: true },
];
const svg = (colour) => `<svg xmlns="http://www.w3.org/2000/svg" width="896" height="672"><rect width="896" height="672" fill="${colour}"/></svg>`;
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const context = await browser.newContext({ viewport: { width: 1280, height: 1000 }, deviceScaleFactor: 2 });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const todayUrls = [];
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/survng/, "");
    if (path === "/api/auth/session") return route.fulfill({ json: { enabled: false } });
    if (path === "/api/shadow-run/day") {
      return route.fulfill({ json: {
        cameras: [{ id: "door", name: "Front door" }],
        today: [{ incident_id: "incident-9", camera: "door", start: T, end: T + 40 }],
        stretches: [{ id: "s-1", camera: "door", incident_id: "i-1", opened_t: T + 1, seen_t: T, closed_t: T + 41, movement: false,
          follow_on: false, status: "", kinds: { person: {} } }],
        sounds: [], parked: [], gaps: [], today_available: true, start: T - 3600, end: T + 82800,
        totals: { today_incidents: 1, shadow_incidents: 1, would_be_sounds: 0, would_be_ai_calls: 0, movement_share: 0, alerts_sent: null, alerts_note: "", pictures: { written: 1 } },
      } });
    }
    if (path === "/api/shadow-run/pairs") {
      return route.fulfill({ json: { pairs: [{ key: "0123456789abcdef", class: "both", different_shape: false, start: T, end: T + 41,
        cameras: ["door"], verdict: null,
        today: [{ id: "incident-9", start: T, end: T + 40, cameras: ["door"], windows: [{ camera: "door", start: T, end: T + 40 }] }],
        shadow: [{ id: "i-1", start: T, end: T + 41, cameras: ["door"], card: { id: "i-1", start: T, decided: T + 1, end: T + 41,
          parts: [{ camera: "door", camera_name: "Front door", kinds: ["person"] }], status: "", stretch_ids: ["s-1"], follow_ons: 0,
          cover_picture_id: 5, cover: { id: 5, width: 896, height: 672, detections: DETECTIONS } } }] }],
      thresholds: { pair_slack_s: 30, pair_duration_ratio: 2, pair_duration_min_diff_s: 60 } } });
    }
    if (path === "/api/shadow-run/live") return route.fulfill({ json: { at: T, stretches: [], incidents: [], running: true } });
    if (path === "/api/incidents/search") {
      return route.fulfill({ json: { total: 1, items: [{ id: "incident-9", representative_event_id: 42, labels: ["person"],
        objects: [{ label: "person", confidence: 0.91, box: { x1: 89.6, y1: 67.2, x2: 268.8, y2: 604.8 },
          detection_frame_width: 896, detection_frame_height: 672 }] }] } });
    }
    if (path === "/api/events/42/thumbnail.jpg") {
      todayUrls.push(url);
      return route.fulfill({ contentType: "image/svg+xml", body: svg("#357") });
    }
    if (path === "/api/shadow-run/pictures/5") return route.fulfill({ contentType: "image/svg+xml", body: svg("#3a7") });
    if (path === "/api/shadow-run/incidents/i-1") {
      return route.fulfill({ json: { incident: { id: "i-1", start: T + 1, closed: T + 41, cameras: ["door"] }, card: null, sounds: [], pictures: [],
        stretches: [{ id: "s-1", camera: "door", incident_id: "i-1" }] } });
    }
    if (path === "/api/shadow-run/stretches/s-1") {
      return route.fulfill({ json: { camera_name: "Front door", looks: [], siblings: [],
        stretch: { id: "s-1", camera: "door", incident_id: "i-1", opened_t: T + 1, seen_t: T, closed_t: T + 41, status: "",
          fact_line: "person: at least 1", open_rule: "two strong frames (person)", end_reason: "quiet", joined_by: "", kinds: {} },
        pictures: [{ id: 5, stretch_id: "s-1", slot: "first", key: "first", reason: "", t: T + 1, width: 896, height: 672,
          source: "live", light: "colour", available: true, detections: DETECTIONS }] } });
    }
    return route.continue();
  });

  const shape = (locator) => locator.evaluate((img) => ({ w: img.clientWidth, h: img.clientHeight, nw: img.naturalWidth, nh: img.naturalHeight }));
  const firstBox = (scope) => scope.evaluate((root) => {
    const img = root.querySelector(".boxed-picture img").getBoundingClientRect();
    const rect = root.querySelector(".boxed-picture-overlay rect").getBoundingClientRect();
    return { x: (rect.left - img.left) / img.width, y: (rect.top - img.top) / img.height, w: rect.width / img.width, h: rect.height / img.height };
  });
  await page.goto(new URL("/shadow-run", process.env.LIVE_PREVIEW_URL).href);
  const shadowCard = page.locator(".shadow-run-card.shadow").first();
  const todayCard = page.locator(".shadow-run-card.today").first();
  await shadowCard.locator(".boxed-picture img").waitFor();
  await page.waitForFunction(() => [...document.querySelectorAll(".shadow-run-card .boxed-picture img")].every((img) => img.naturalWidth > 0)
    && document.querySelectorAll(".shadow-run-card .boxed-picture img").length >= 2);
  // Cards: the whole 4:3 frame, uncropped; the two cards of the pair the same width.
  for (const card of [shadowCard, todayCard]) {
    const s = await shape(card.locator(".boxed-picture img"));
    assert.ok(Math.abs(s.w / s.h - 4 / 3) < 0.02, JSON.stringify(s));
  }
  const widths = await Promise.all([shadowCard, todayCard].map((c) => c.evaluate((el) => el.getBoundingClientRect().width)));
  assert.ok(Math.abs(widths[0] - widths[1]) <= 1, JSON.stringify(widths));
  // The shadow cover's stored boxes, at their place: counted solid, ignored dashed and fainter, labelled.
  const box = await firstBox(shadowCard);
  assert.ok(Math.abs(box.x - 0.1) < 0.01 && Math.abs(box.y - 0.2) < 0.01 && Math.abs(box.w - 0.2) < 0.01 && Math.abs(box.h - 0.6) < 0.01, JSON.stringify(box));
  assert.equal(await shadowCard.locator("rect.counted").count(), 1);
  assert.equal(await shadowCard.locator("rect.ignored").getAttribute("stroke-dasharray"), "6 4");
  assert.match(await shadowCard.locator(".box-label").first().innerText(), /person 87%/);
  assert.match(await shadowCard.locator(".box-label.ignored").innerText(), /vehicle 90% · parked or staying/);
  // Today's cover: the Incidents page's boxes, and asked for at least the shown width x pixel ratio, in steps.
  const todayBox = await firstBox(todayCard);
  assert.ok(Math.abs(todayBox.x - 0.1) < 0.01 && Math.abs(todayBox.y - 0.1) < 0.01, JSON.stringify(todayBox));
  const shown = await todayCard.locator(".boxed-picture img").evaluate((img) => img.clientWidth);
  const asked = Number(todayUrls.at(-1).searchParams.get("width"));
  assert.ok([640, 960, 1280].includes(asked) && (asked >= shown * 2 || asked === 1280), `asked ${asked} for ${shown} px at 2x`);
  assert.equal(todayUrls.at(-1).searchParams.get("quality"), "85");
  // The explained panel's picture: whole 4:3 frame with its boxes.
  await page.locator(".shadow-run-pair-head").first().click();
  const panelPicture = page.locator(".shadow-run-explained .shadow-run-picture").first();
  await panelPicture.locator(".boxed-picture img").waitFor();
  await page.waitForFunction(() => document.querySelector(".shadow-run-explained .shadow-run-picture img")?.naturalWidth > 0);
  const p = await shape(panelPicture.locator(".boxed-picture img"));
  assert.ok(Math.abs(p.w / p.h - 4 / 3) < 0.02, JSON.stringify(p));
  const panelBox = await firstBox(panelPicture);
  assert.ok(Math.abs(panelBox.x - 0.1) < 0.01 && Math.abs(panelBox.h - 0.6) < 0.01, JSON.stringify(panelBox));
  // "Show boxes": hides every overlay, and stays off after a reload.
  await page.getByLabel("Show boxes").uncheck();
  assert.equal(await page.locator(".boxed-picture-overlay").count(), 0);
  await page.reload();
  await page.locator(".shadow-run-card.shadow .boxed-picture img").first().waitFor();
  assert.equal(await page.getByLabel("Show boxes").isChecked(), false);
  assert.equal(await page.locator(".boxed-picture-overlay").count(), 0);
  await page.getByLabel("Show boxes").check();
  await page.locator(".shadow-run-card.shadow .boxed-picture-overlay").waitFor();
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
console.log("shadow run boxes browser test passed");
