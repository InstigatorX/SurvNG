import assert from "node:assert/strict";
import { chromium } from "playwright";
import { createServer } from "vite";
import react from "@vitejs/plugin-react";
import { mkdtemp, writeFile, rm } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// Renders the stationary-subject fields as the per-camera panel and the global
// page use them. Set STATIONARY_SCREENSHOT_DIR to keep screenshots of both.
const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const directory = await mkdtemp(join(root, ".stationary-ui-test-"));
let server;
let browser;
try {
  await writeFile(join(directory, "index.html"), '<html><body><div id="root"></div><script type="module" src="./preview.jsx"></script></body></html>');
  await writeFile(join(directory, "preview.jsx"), `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { StationarySettingsFields } from "../src/admin/StationarySettingsFields.jsx";
    import "../src/styles.css";
    import "../src/admin/admin.css";
    import "../src/admin/workspace.css";
    function Preview() {
      const [config, setConfig] = useState({ detector: {}, cameras: [{ id: "porch", name: "Porch",
        object_activity_attribution: "inherit", stationary_subject_presence: "activity" }] });
      const camera = config.cameras[0];
      const setDetector = (field, value) => setConfig((current) => ({ ...current, detector: { ...current.detector, [field]: value } }));
      const setCamera = (field, value) => setConfig((current) => ({ ...current, cameras: [{ ...current.cameras[0], [field]: value }] }));
      return <main className="bento-grid config-grid settings-grid" style={{ display: "block", maxWidth: 1100, margin: "20px auto", padding: 24 }}>
        <div id="camera-settings-panel" className="config-form" data-testid="camera">
          <div className="field-row camera-object-policy-fields">
            <StationarySettingsFields detector={config.detector} camera={camera} onChange={setCamera} />
          </div>
        </div>
        <div className="detection-settings subsection-workspace" data-testid="global">
          <section className="detection-settings-card detection-feature-card wide-card">
            <div className="detection-field-grid">
              <StationarySettingsFields detector={config.detector} onChange={setDetector} />
            </div>
          </section>
        </div>
        <output data-testid="config" hidden>{JSON.stringify(config)}</output>
      </main>;
    }
    createRoot(document.getElementById("root")).render(<Preview />);
  `);
  server = await createServer({ root, configFile: false, logLevel: "error", plugins: [react()], server: { host: "127.0.0.1", port: 0 } });
  await server.listen();
  const port = server.httpServer.address().port;
  const url = `http://127.0.0.1:${port}/${directory.split("/").at(-1)}/index.html`;
  browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  const page = await browser.newPage({ viewport: { width: 1280, height: 1100 } });
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.goto(url);
  const camera = page.getByTestId("camera");
  const global = page.getByTestId("global");
  const config = async () => JSON.parse(await page.getByTestId("config").textContent());
  const starts = (text) => new RegExp(`^${text}`);
  const options = (scope, label) => scope.getByLabel(starts(label)).locator("option").allTextContents();
  const parked = "Parked and fixed objects";
  const sitting = "When a learned object is just sitting there";
  const people = "People standing or sitting still";
  const check = "Double-check a parked car before alerting";
  await global.getByLabel(starts(parked)).waitFor();

  assert.deepEqual(await options(global, parked), ["Enforce", "Shadow", "Off"]);
  assert.deepEqual(await options(global, sitting), ["Ignore it until it moves", "Count it anyway"]);
  assert.deepEqual(await options(global, people), ["Always count them", "Ignore them like a parked car"]);
  assert.deepEqual(await options(camera, parked), ["Use global setting: Enforce", "Enforce", "Shadow", "Off"]);
  assert.deepEqual(await options(camera, sitting), ["Use global setting: Ignore it until it moves", "Ignore it until it moves", "Count it anyway"]);
  assert.deepEqual(await options(camera, people), ["Use global setting: Always count them", "Always count them", "Ignore them like a parked car"]);
  assert.deepEqual(await options(global, check), ["Off", "3 seconds", "5 seconds", "10 seconds", "30 seconds"]);
  assert.deepEqual(await options(camera, check), ["Use global setting: 5 seconds", "Off", "3 seconds", "5 seconds", "10 seconds", "30 seconds"]);
  assert.equal(await global.getByLabel(starts(check)).inputValue(), "5");
  for (const scope of [camera, global]) {
    assert.match(await scope.getByText(/SurvNG can learn that an object keeps sitting/).textContent(), /Anything that moves, arrives or leaves still counts\.$/);
    await scope.getByText(/Applies to objects SurvNG has learned are parked or fixed\./).waitFor();
    await scope.getByText(/Whether someone who stays in one place can raise an incident and alert\./).waitFor();
    await scope.getByText(/wait this long for a clearer look before alerting\./).waitFor();
  }

  // The camera's inherit option follows the global value.
  await global.getByLabel(starts(parked)).selectOption({ label: "Shadow" });
  await global.getByLabel(starts(sitting)).selectOption({ label: "Count it anyway" });
  await global.getByLabel(starts(people)).selectOption({ label: "Ignore them like a parked car" });
  assert.equal((await options(camera, parked))[0], "Use global setting: Shadow");
  assert.equal((await options(camera, sitting))[0], "Use global setting: Count it anyway");
  assert.equal((await options(camera, people))[0], "Use global setting: Ignore them like a parked car");
  assert.deepEqual((await config()).detector, { object_activity_attribution: "shadow", stationary_subject_presence: "activity", stationary_person_suppression: "suppress" });

  // Saved values are the same stored values as before.
  await camera.getByLabel(starts(sitting)).selectOption({ label: "Ignore it until it moves" });
  await camera.getByLabel(starts(people)).selectOption({ label: "Always count them" });
  await camera.getByLabel(starts(parked)).selectOption({ label: "Off" });
  let saved = (await config()).cameras[0];
  assert.deepEqual([saved.object_activity_attribution, saved.stationary_subject_presence, saved.stationary_person_suppression], ["off", "ignore", "exempt"]);
  await camera.getByLabel(starts(parked)).selectOption({ label: "Use global setting: Shadow" });
  saved = (await config()).cameras[0];
  assert.equal(saved.object_activity_attribution, "inherit");
  await global.getByLabel(starts(parked)).selectOption({ label: "Enforce" });
  assert.equal((await config()).detector.object_activity_attribution, "enforce");

  // The double-check stores numbers, and a camera's Off (0) stays Off, not inherit.
  await global.getByLabel(starts(check)).selectOption({ label: "10 seconds" });
  assert.equal((await config()).detector.parked_double_check_seconds, 10);
  assert.equal((await options(camera, check))[0], "Use global setting: 10 seconds");
  await camera.getByLabel(starts(check)).selectOption({ label: "Off" });
  assert.equal((await config()).cameras[0].parked_double_check_seconds, 0);
  assert.equal(await camera.getByLabel(starts(check)).inputValue(), "0");
  await camera.getByLabel(starts(check)).selectOption({ label: "Use global setting: 10 seconds" });
  assert.equal((await config()).cameras[0].parked_double_check_seconds, "inherit");

  const shots = process.env.STATIONARY_SCREENSHOT_DIR;
  if (shots) {
    await camera.screenshot({ path: join(shots, "stationary-camera.png") });
    await global.screenshot({ path: join(shots, "stationary-global.png") });
  }

  // One group heading on each page, the four controls after it in order.
  for (const scope of [camera, global]) {
    assert.equal(await scope.getByText("Things that don't move", { exact: true }).count(), 1);
    const labels = await scope.locator("label").evaluateAll((nodes) => nodes.map((node) => node.firstChild.textContent));
    assert.deepEqual(labels, [parked, sitting, people, check]);
  }

  // Settings 2 to 4 are disabled while setting 1 is effectively Off; values stay.
  const note = "No effect while Parked and fixed objects is Off";
  const enabled = async (scope) => [await scope.getByLabel(starts(sitting)).isEnabled(), await scope.getByLabel(starts(people)).isEnabled(),
    await scope.getByLabel(starts(check)).isEnabled()];
  const values = async () => {
    const current = await config();
    const pick = (source) => [source.stationary_subject_presence, source.stationary_person_suppression];
    return { global: pick(current.detector), camera: pick(current.cameras[0]) };
  };
  await global.getByLabel(starts(sitting)).selectOption({ label: "Count it anyway" });
  await camera.getByLabel(starts(people)).selectOption({ label: "Ignore them like a parked car" });
  const before = await values();
  assert.deepEqual(before, { global: ["activity", "suppress"], camera: ["ignore", "suppress"] });
  assert.deepEqual([await enabled(camera), await enabled(global)], [[true, true, true], [true, true, true]]);
  assert.equal(await page.getByText(note).count(), 0);

  await global.getByLabel(starts(parked)).selectOption({ label: "Off" });
  assert.deepEqual(await enabled(global), [false, false, false], "global page follows the global value");
  assert.deepEqual(await enabled(camera), [false, false, false], "an inheriting camera follows the global value");
  assert.equal(await global.getByText(note).count(), 3);
  assert.equal(await camera.getByText(note).count(), 3);
  assert.equal(await global.getByLabel(starts(parked)).isEnabled(), true);
  assert.equal(await camera.getByLabel(starts(parked)).isEnabled(), true);
  assert.equal((await options(camera, parked))[0], "Use global setting: Off");
  assert.deepEqual(await global.getByLabel(starts(sitting)).inputValue(), "activity");
  assert.deepEqual(await camera.getByLabel(starts(people)).inputValue(), "suppress");
  if (shots) {
    await camera.screenshot({ path: join(shots, "stationary-camera-off.png") });
    await global.screenshot({ path: join(shots, "stationary-global-off.png") });
  }

  await camera.getByLabel(starts(parked)).selectOption({ label: "Enforce" });
  assert.deepEqual(await enabled(camera), [true, true, true], "a camera's own value overrides an Off global value");
  assert.deepEqual(await enabled(global), [false, false, false]);
  assert.equal(await camera.getByText(note).count(), 0);

  await global.getByLabel(starts(parked)).selectOption({ label: "Shadow" });
  await camera.getByLabel(starts(parked)).selectOption({ label: "Off" });
  assert.deepEqual(await enabled(camera), [false, false, false], "a camera's own Off disables its settings");
  assert.deepEqual(await enabled(global), [true, true, true]);
  assert.deepEqual(await values(), before, "disabling never changes or clears stored values");
  assert.deepEqual(pageErrors, []);
  console.log("Stationary settings labels, inherit text, stored values, grouping, and Off disabling passed on both pages");
} finally {
  await browser?.close();
  await server?.close();
  await rm(directory, { recursive: true, force: true });
}
