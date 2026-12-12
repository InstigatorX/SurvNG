// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  let request = 0;
  let checks = 0;
  let resume;
  const pending = new Promise((resolve) => { resume = resolve; });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/maintenance/databases", async (route) => {
    request += 1;
    if (request === 4) await pending;
    if (request === 1) return route.fulfill({ status: 503, json: {} });
    const files = request === 2 ? {} : {
      main: {
        status: "ready", version: 2, bytes: 1048576, wal_bytes: 1024,
        pending_frames: 0, journal: "wal", growth_24h: -2048, growth_168h: 1024,
        timing: { transaction_ms: { p95_ms: 2, p99_ms: 8 } },
        rows: { events: { count: 100000, more: true } },
        history: [{ version: 2, name: "complete classifier hints", applied_at: "2026-12-10T00:00:00Z" }],
      },
      speech: { status: "missing" },
    };
    return route.fulfill({ json: { sampled_at: 1797033600, files, retention: { enabled: true } } });
  });
  await page.route("**/api/maintenance/databases/main/check", (route) => {
    assert.equal(route.request().method(), "POST");
    checks++;
    return route.fulfill({ json: { at: 1797033600, status: "ok" } });
  });
  await page.goto(new URL("/admin?section=general&subsection=storage", process.env.LIVE_PREVIEW_URL).href);
  await page.getByRole("button", { name: "Databases", exact: true }).click();
  const card = page.locator(".db-health");
  await card.getByRole("alert").waitFor();
  await card.getByRole("button", { name: "Refresh" }).click();
  await card.getByText("No database information available.").waitFor();
  await card.getByRole("button", { name: "Refresh" }).click();
  await card.getByText("Events & incidents").click();
  await card.getByText(/complete classifier hints/).waitFor();
  assert.match(await card.innerText(), /−2.0KB/);
  assert.equal(checks, 0);
  await card.getByRole("button", { name: "Refresh" }).click();
  await card.getByRole("status").waitFor();
  assert.ok(await card.getByRole("button", { name: "Run quick check" }).isDisabled());
  resume();
  await card.getByRole("status").waitFor({ state: "detached" });
  await card.getByRole("button", { name: "Run quick check" }).click();
  await card.getByText(/^ok ·/).waitFor();
  assert.equal(checks, 1);
  await page.evaluate(() => { document.documentElement.style.fontSize = "125%"; });
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await card.evaluate((el) => el.scrollWidth <= el.clientWidth + 1));
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
