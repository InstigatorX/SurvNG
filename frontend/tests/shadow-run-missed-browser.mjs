// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

// The missed-pair panel: a pair only today's system has shows, per camera,
// what the shadow run recorded and why no part opened, with loading, error
// (and retry) and empty states.
const T = 1_797_000_000;
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const asked = [];
  let doorCalls = 0;
  let releaseDoor;
  const doorHeld = new Promise((resolve) => { releaseDoor = resolve; });
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/survng/, "");
    if (path === "/api/auth/session") return route.fulfill({ json: { enabled: false } });
    if (path === "/api/shadow-run/day") {
      return route.fulfill({ json: {
        cameras: [{ id: "door", name: "Front door" }, { id: "drive", name: "Driveway" }],
        today: [{ incident_id: "incident-9", camera: "door", start: T, end: T + 40 }, { incident_id: "incident-9", camera: "drive", start: T + 10, end: T + 30 }],
        stretches: [], sounds: [], parked: [], gaps: [], today_available: true,
        start: T - 3600, end: T + 82800,
        totals: { today_incidents: 1, shadow_incidents: 0, would_be_sounds: 0, would_be_ai_calls: 0, movement_share: 0, alerts_sent: null, alerts_note: "", pictures: { written: 0 } },
      } });
    }
    if (path === "/api/shadow-run/pairs") {
      return route.fulfill({ json: { pairs: [{ key: "0123456789abcdef", class: "only_today", different_shape: false, start: T, end: T + 40, cameras: ["door", "drive"], verdict: null, shadow: [],
        today: [{ id: "incident-9", start: T, end: T + 40, cameras: ["door", "drive"],
          windows: [{ camera: "door", start: T, end: T + 40 }, { camera: "drive", start: T + 10, end: T + 30 }] }] }],
      thresholds: { pair_slack_s: 30, pair_duration_ratio: 2, pair_duration_min_diff_s: 60 } } });
    }
    if (path === "/api/shadow-run/live") return route.fulfill({ json: { at: T, stretches: [], incidents: [], running: true } });
    if (path === "/api/incidents/search") return route.fulfill({ json: { incidents: [], total: 0 } });
    const activity = /^\/api\/shadow-run\/cameras\/([^/]+)\/activity$/.exec(path);
    if (activity) {
      asked.push({ camera: activity[1], start: Number(url.searchParams.get("start")), end: Number(url.searchParams.get("end")) });
      if (activity[1] === "drive") {
        return route.fulfill({ json: { camera: "drive", camera_name: "Driveway", start: T - 20, end: T + 60, floor_confidence: 0.25, strong_confidence: 0.45,
          triggers: [], gaps: [], sweeps: [], looks: [], truncated: false,
          reason: { code: "no_input", text: "No trigger or sweep reached the shadow run on this camera then, so it did not look." } } });
      }
      doorCalls += 1;
      if (doorCalls === 1) { await doorHeld; return route.fulfill({ status: 500, json: { detail: "Shadow database is busy" } }); }
      return route.fulfill({ json: { camera: "door", camera_name: "Front door", start: T - 30, end: T + 70, floor_confidence: 0.25, strong_confidence: 0.45,
        triggers: [{ t: T + 1, source: "onvif:motion", absorbed: false }, { t: T + 4, source: "sweep", absorbed: true }],
        gaps: [{ start: T + 20, end: T + 25, reason: "camera feed stalled" }], sweeps: [{ t: T + 4 }], truncated: false,
        looks: [
          { t: T + 1, seq: 1, outcome: "counted", source: "live", role: "window", crop: false, present: [], at_spot: 1, weak_refused: true,
            detections: [{ label: "person", kind: "person", confidence: 0.31, out_of_zone: false, at_spot: true }, { label: "car", kind: "vehicle", confidence: 0.6, out_of_zone: true, at_spot: false }] },
          { t: T + 2, seq: 2, outcome: "shed", source: "live", role: "skipped", crop: false, present: [], at_spot: 0, weak_refused: false, detections: [] },
          { t: T + 3, seq: 3, outcome: "counted", source: "live", role: "window", crop: false, present: [], at_spot: 0, weak_refused: false, detections: [] },
        ],
        reason: { code: "weak_refused", text: "Only faint detections at a place that never had a clear one: the weak opening was refused." } } });
    }
    return route.continue();  // the preview server answers config, cameras and status
  });
  await page.goto(new URL("/shadow-run?day=2026-12-12", process.env.LIVE_PREVIEW_URL).href);
  await page.locator(".shadow-run-pair-head").first().waitFor();
  await page.locator(".shadow-run-pair-head").first().click();
  const panel = page.locator(".shadow-run-explained");
  const door = panel.locator(".shadow-run-missed", { hasText: "Front door" });
  const drive = panel.locator(".shadow-run-missed", { hasText: "Driveway" });
  await door.getByText("Loading what the shadow run recorded…").waitFor();
  await drive.getByText(/Why no part opened:.*No trigger or sweep/).waitFor();
  await drive.getByText("The shadow run recorded nothing on this camera in this window.").waitFor();
  releaseDoor();
  await door.getByText("Shadow database is busy").waitFor();
  await door.getByRole("button", { name: "Try again" }).click();
  await door.getByText(/weak opening was refused/).first().waitFor();
  const text = await door.innerText();
  assert.match(text, /onvif:motion/);
  assert.match(text, /background sweep · absorbed/);
  assert.match(text, /camera feed stalled/);
  assert.match(text, /person 0\.31 · at a staying spot/);
  assert.match(text, /vehicle 0\.60 · out of zone/);
  assert.match(text, /\(shed\)/);
  assert.equal(await door.locator(".shadow-run-tick").count(), 3);
  assert.deepEqual(asked.filter((item) => item.camera === "door")[0], { camera: "door", start: T - 30, end: T + 70 });
  assert.deepEqual(asked.find((item) => item.camera === "drive"), { camera: "drive", start: T - 20, end: T + 60 });
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
console.log("shadow run missed-pair panel browser test passed");
