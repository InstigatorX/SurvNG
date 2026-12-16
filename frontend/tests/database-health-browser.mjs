// browser-test: preview-server
import assert from "node:assert/strict";
import { chromium } from "playwright";

const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  let resume;
  let requests = 0;
  const pending = new Promise((resolve) => { resume = resolve; });
  await page.route("**/api/maintenance/databases", async (route) => {
    assert.equal(route.request().method(), "GET");
    requests += 1;
    if (requests === 4) await pending;
    if ([1, 4].includes(requests)) return route.fulfill({ status: 503, json: {} });
    if (requests === 6) return route.fulfill({ status: 403, json: {} });
    const files = requests === 2 ? {} : {
      main: {
        status: "ready", version: 6, target_version: 6, bytes: 1048576, wal_bytes: 0,
        free_bytes: 4096, low_space: true, rapid_growth: true, trend: "growing", days_to_full: 3,
        growth_24h: 2048, growth_168h: 14336, daily_changes: Array(7).fill(2048),
        timing: { transaction_ms: { count: 321, p95_ms: 2, p99_ms: 8, max_ms: 37 } },
        history: [{ version: 6, name: "track semantic cache block revisions", applied_at: "2026-12-10T00:00:00Z" }],
        snapshot_claims: 0, motion_deletions: null,
      },
      exports: { status: "ready", version: 1, target_version: 1, free_bytes: 4096,
        pending_exports: requests === 3 ? 3 : 2, pending_bytes: 224,
        trend: "insufficient", history_hours: 7, growth_24h: -2048 },
      speech: { status: "missing" },
      face: { status: "ready", version: 2, target_version: 2, crop_deletions: 12, crop_held: 7 },
    };
    return route.fulfill({ json: { sampled_at: 1797033600, files,
      retention: { enabled: true, last_run: { dry_run: true, duration_seconds: 2,
        steps: { motion_audits: { eligible: 50, deleted: 0 } } } } } });
  });
  await page.goto(new URL("/admin?section=general&subsection=storage", process.env.LIVE_PREVIEW_URL).href);
  const tab = page.getByRole("button", { name: "Databases", exact: true });
  await tab.waitFor();
  assert.equal(requests, 0);
  await tab.click();
  const card = page.locator(".db-health");
  const refresh = card.getByRole("button", { name: "Refresh" });
  await card.getByRole("alert").waitFor();
  await refresh.click();
  await card.getByText("No database information available.").waitFor();
  await refresh.click();
  await card.getByText("Events & incidents").click();
  await card.getByText(/track semantic cache block revisions/).waitFor();
  assert.match(await card.innerText(), /−2.0KB/);
  assert.match(await card.innerText(), /Under 5% free/);
  assert.match(await card.innerText(), /about 3 days/);
  assert.match(await card.innerText(), /37ms/);
  assert.equal(await card.locator(".db-changes li").count(), 7);
  const queue = card.locator(".db-queue");
  assert.match(await queue.innerText(), /3 · 224B/);
  assert.match(await queue.innerText(), /Snapshot claims\s*0/);
  assert.match(await queue.innerText(), /Motion samples\s*—/);
  assert.match(await queue.innerText(), /Face crops\s*12 to retry · 7 held/);
  await card.getByText("Exports", { exact: true }).click();
  await card.getByText(/7 of 168/).waitFor();
  await card.getByText(/Database cleanup ·/).click();
  await card.getByText(/50 eligible · 0 deleted/).waitFor();
  await refresh.click();
  await card.getByRole("status").waitFor();
  assert.equal(await refresh.isDisabled(), true);
  resume();
  await card.getByText(/Showing the last result/).waitFor();
  assert.match(await queue.innerText(), /3 · 224B/);
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await queue.getByText(/2 · 224B/).waitFor();
  await card.getByRole("alert").waitFor({ state: "detached" });
  await page.evaluate(() => { document.documentElement.style.fontSize = "125%"; });
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await card.evaluate((el) => el.scrollWidth <= el.clientWidth + 1));
  assert.ok(await card.locator(".db-details").first().evaluate((el) => el.scrollWidth <= el.clientWidth + 1));
  await refresh.click();
  await card.getByText("Admin access is required.").waitFor();
  assert.equal(await queue.count(), 0);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
