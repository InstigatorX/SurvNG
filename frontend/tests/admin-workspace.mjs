import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { ADMIN_RESPONSIBILITY_GROUPS, adminDestination, ADMIN_NAV_GROUPS, adminWorkspaceId, adminWorkspaceSearch, baselineCamerasAfterSave, cameraConfigDirtyState, cameraSpeechDirty, comparableCameraSettings, comparableSystemConfig, configValuesEqual, dirtyCameraCount, nextTabId, normalizeTelemetrySection, perCameraDirtyState, preferredStoredValue, readAdminSubsection, readAdminWorkspace, resolveAdminWorkspace, saveFailureMessage, telemetryDestinationGroup, telemetryLocationOptions } from "../src/adminWorkspace.mjs";

assert.deepEqual(ADMIN_RESPONSIBILITY_GROUPS.map((group) => group.label), ["Configure", "Observe", "Act"]);
assert.deepEqual(ADMIN_RESPONSIBILITY_GROUPS[0].items.slice(0, 5).map((item) => item.label), ["Cameras", "Detection", "Storage", "Integrations", "Access"]);
assert.deepEqual(ADMIN_RESPONSIBILITY_GROUPS[1].items.slice(0, 2).map((item) => item.label), ["Health", "Audit"]);
assert.equal(adminDestination("general", { generalSection: "storage" }).id, "storage");
assert.deepEqual(ADMIN_NAV_GROUPS.map((group) => group.label), ["", "Setup", "Observe", "Maintain"]);
assert.deepEqual(ADMIN_NAV_GROUPS.flatMap((group) => group.items.map((item) => item.id)), [
  "home", "cameras", "detection", "storage", "integrations", "homekit", "access", "server",
  "activity", "health", "audit", "logs", "tuneup", "diagnostics", "maintenance",
]);
assert.equal(adminDestination("home").label, "Overview");
assert.equal(adminDestination("home").id, "home");
assert.equal(adminDestination("telemetry", { telemetrySection: "diagnostics" }).id, "diagnostics");
assert.equal(adminDestination("telemetry", { telemetrySection: "health" }).id, "health");
assert.equal(adminDestination("telemetry", { telemetrySection: "occupancy" }).id, "health");
assert.equal(adminDestination("telemetry", { telemetrySection: "activity" }).id, "activity");
assert.equal(normalizeTelemetrySection("activity"), "activity");
assert.deepEqual(["activity", "health", "occupancy", "diagnostics", ""].map(telemetryDestinationGroup), ["activity", "health", "health", "diagnostics", "health"]);
assert.deepEqual(telemetryLocationOptions("activity", "porch"), { subsection: "activity", camera: "porch" });
assert.equal(normalizeTelemetrySection("overview"), "health");
assert.equal(normalizeTelemetrySection("cameras"), "health");
assert.equal(normalizeTelemetrySection("occupancy"), "occupancy");
assert.equal(normalizeTelemetrySection("diagnostics"), "diagnostics");
assert.deepEqual(telemetryLocationOptions("health", "porch"), { subsection: "health", camera: "porch" });
assert.equal(adminWorkspaceSearch("telemetry", "", telemetryLocationOptions("health", "porch")), "?section=telemetry&subsection=health&camera=porch");
assert.deepEqual(telemetryLocationOptions("occupancy", "porch"), { subsection: "occupancy", camera: "porch" });
assert.deepEqual(telemetryLocationOptions("diagnostics"), { subsection: "diagnostics" });
assert.equal(adminDestination("logs").id, "logs");

assert.equal(adminWorkspaceId("telemetry"), "telemetry");
assert.equal(adminWorkspaceId("invalid"), "general");
assert.equal(readAdminWorkspace("?section=audit&audit_id=12", "logs"), "audit");
assert.equal(resolveAdminWorkspace("?section=general&subsection=motion-review", "general"), "calibration");
assert.equal(resolveAdminWorkspace("?section=audit", "general"), "audit");
assert.equal(readAdminWorkspace("", "logs"), "logs");
assert.equal(adminWorkspaceSearch("general", "?audit_id=12"), "");
assert.equal(adminWorkspaceSearch("general", "", { subsection: "storage" }), "?section=general&subsection=storage");
assert.equal(adminWorkspaceSearch("audit", "?audit_id=12"), "?section=audit&audit_id=12");
assert.equal(adminWorkspaceSearch("telemetry", "?audit_id=12"), "?section=telemetry");
assert.equal(adminWorkspaceSearch("telemetry", "", { subsection: "occupancy", camera: "porch" }), "?section=telemetry&subsection=occupancy&camera=porch");
assert.equal(adminWorkspaceSearch("cameras", "", { subsection: "zones", camera: "gate" }), "?section=cameras&subsection=zones&camera=gate");
assert.equal(adminWorkspaceSearch("audit", "", { camera: "gate" }), "?section=audit&camera=gate");
assert.equal(readAdminSubsection("?subsection=zones", ["settings", "zones"], "settings"), "zones");
assert.equal(readAdminSubsection("?subsection=invalid", ["settings", "zones"], "settings"), "settings");
assert.equal(preferredStoredValue("telemetry", "logs", true), "telemetry");
assert.equal(preferredStoredValue("telemetry", "logs", false), "logs");
assert.deepEqual(comparableSystemConfig({ cameras: [{ id: "gate" }], detector: { confidence: 0.7 } }), { detector: { confidence: 0.7 } });
assert.equal(configValuesEqual({ a: 1 }, { a: 1 }), true);
assert.equal(configValuesEqual({ a: 1 }, { a: 2 }), false);
assert.deepEqual(comparableCameraSettings({ id: "gate", zones: [{ name: "drive" }] }), { id: "gate" });
assert.deepEqual(cameraConfigDirtyState(
  [{ id: "one", name: "Changed", zones: [] }, { id: "two", name: "Two", zones: [{ name: "new" }] }],
  [{ id: "one", name: "One", zones: [] }, { id: "two", name: "Two", zones: [] }],
), { settings: true, zones: true });
assert.deepEqual(perCameraDirtyState(
  [{ id: "one", name: "Changed", zones: [] }, { id: "two", name: "Two", zones: [{ name: "new" }] }],
  [{ id: "one", name: "One", zones: [] }, { id: "two", name: "Two", zones: [] }],
), {
  one: { settings: true, zones: false },
  two: { settings: false, zones: true },
});
assert.equal(dirtyCameraCount({
  one: { settings: true, zones: false },
  two: { settings: false, zones: false },
}), 1);
assert.deepEqual(cameraConfigDirtyState([{ id: "new", name: "New", zones: [] }], []), { settings: true, zones: false });
assert.equal(nextTabId(["one", "two", "three"], "two", "ArrowRight"), "three");
assert.equal(nextTabId(["one", "two", "three"], "one", "ArrowLeft"), "three");
assert.equal(nextTabId(["one", "two", "three"], "two", "Home"), "one");
assert.equal(nextTabId(["one", "two", "three"], "two", "End"), "three");
assert.equal(nextTabId(["one"], "one", "Tab"), null);

const configPageSource = readFileSync(new URL("../src/admin/ConfigPage.jsx", import.meta.url), "utf8");
assert.match(configPageSource, /detectionSection === "faces" \? <FaceCaptureSettings /);
const faceCaptureSource = readFileSync(new URL("../src/admin/FaceCaptureSettings.jsx", import.meta.url), "utf8");
assert.match(faceCaptureSource, /Face capture enabled/);
assert.match(faceCaptureSource, /Process previous incidents/);
// The previous face pipeline and its settings card are gone.
assert.doesNotMatch(configPageSource, /face_recognition_enabled|face_detection_model_path|Legacy face detection/);
assert.doesNotMatch(configPageSource, /<h3>Face recognition<\/h3>/);
assert.match(configPageSource, /\["faces", "Faces"/);

// Camera speech switches are edited on the Detection page and saved with it.
assert.equal(cameraSpeechDirty([{ id: "gate", speech: { enabled: true } }], [{ id: "gate", speech: { enabled: false } }]), true);
assert.equal(cameraSpeechDirty([{ id: "gate", speech: { enabled: false }, name: "Renamed" }], [{ id: "gate", speech: { enabled: false }, name: "Gate" }]), false);
assert.equal(cameraSpeechDirty([], []), false);
assert.match(configPageSource, /\["speech", "Speech", Mic\]/);
// Tracking settings open with the switch and when it runs; best cover has its
// own card with object detection, off by default.
const trackingBlock = configPageSource.match(/detectionSection === "tracking" \? <SettingsCard icon=\{Activity\} title="Tracking">[\s\S]*?<\/SettingsCard> : null\}/);
assert.ok(trackingBlock, "tracking settings block exists");
assert.match(trackingBlock[0], /"tracking", "enabled"[\s\S]*analysis_mode[\s\S]*excluded_labels/);
assert.doesNotMatch(trackingBlock[0], /best_cover_pass_enabled|deferred_reid_enabled|camera_transition_routes/);
const coverBlock = configPageSource.match(/detectionSection === "object" \? <SettingsCard icon=\{Activity\} title="Incident cover">[\s\S]*?<\/SettingsCard> : null\}/);
assert.ok(coverBlock, "incident cover card exists");
assert.match(coverBlock[0], /checked=\{config\.detector\?\.best_cover_pass_enabled \?\? false\}/);
assert.match(coverBlock[0], /updateConfig\(\["detector", "best_cover_max_frames"\], Number\(event\.target\.value\)\)/);
assert.match(configPageSource, /detectionSection === "search" \? <SettingsCard icon=\{Activity\} title="Appearance search for untracked incidents">[\s\S]*?deferred_reid_enabled/);
assert.match(configPageSource, /detectionSection === "tracking" \? <SettingsCard icon=\{Activity\} title="Across cameras">[\s\S]*?camera_transition_routes/);

console.log("admin workspace tests passed");

assert.equal(adminDestination("general", { generalSection: "homekit" }).id, "homekit");
const homekitBefore = { cameras: [{ id: "gate", homekit: { enabled: false } }] };
const homekitAfter = { cameras: [{ id: "gate", homekit: { enabled: true } }] };
assert.equal(configValuesEqual(comparableSystemConfig(homekitBefore), comparableSystemConfig(homekitAfter)), true);
assert.equal(cameraConfigDirtyState(homekitAfter.cameras, homekitBefore.cameras).settings, true);

// One Save sends every changed camera in one request. A change that reloads
// the manager restarts all cameras, so per-camera requests restarted them all
// once per camera (and a reload landing on the previous one could fail).
const saveAllBlock = configPageSource.match(/async function saveCurrentAdminChanges\(\) \{[\s\S]*?\n  \}\n/);
assert.ok(saveAllBlock, "saveCurrentAdminChanges is present");
assert.match(saveAllBlock[0], /saveCameras\(changedSettings\)/);
// Zones follow the id the batch saved, which changes for a new camera.
assert.match(saveAllBlock[0], /savedById\.get\(camera\.id\)\?\.id \?\? camera\.id/);
assert.doesNotMatch(saveAllBlock[0], /for \(const camera[^]*?saveCameras\(/);
assert.match(configPageSource, /fetch\("\/api\/config\/cameras", \{\s*method: "PUT"/);
assert.doesNotMatch(
  configPageSource,
  /fetch\(`\/api\/config\/cameras\/\$\{encodeURIComponent\(camera\.id\)\}`, \{\s*method: "PUT"/,
);

// After a batch save the baseline must hold every saved camera, even when a new
// camera's assigned id equals another new camera's client id.
{
  const zone = { id: "z1" };
  const baseline = [{ id: "front", name: "Front", zones: [zone] }];
  const sent = [
    { id: "front", name: "Front door", zones: [] },
    { id: "camera", name: "Camera 2", zones: [{ id: "drawn" }] },
    { id: "camera-2", name: "Camera 2", zones: [] },
  ];
  const savedById = new Map([
    ["front", { id: "front", name: "Front door" }],
    ["camera", { id: "camera-2", name: "Camera 2" }],
    ["camera-2", { id: "camera-2-2", name: "Camera 2" }],
  ]);
  const after = baselineCamerasAfterSave(baseline, sent, savedById);
  assert.deepEqual(after.map((camera) => camera.id), ["front", "camera-2", "camera-2-2"]);
  assert.equal(after[0].name, "Front door");
  assert.deepEqual(after[0].zones, [zone]); // saved zones stay in the baseline
  assert.notEqual(after[0].zones[0], zone); // and are copies, not shared state
  assert.deepEqual(baseline.map((camera) => camera.id), ["front"]); // input untouched
  assert.deepEqual(after[1].zones, []); // a new camera's zones are saved separately
  // Nothing is left looking unsaved.
  assert.equal(dirtyCameraCount(perCameraDirtyState(
    [
      { id: "front", name: "Front door", zones: [zone] },
      { id: "camera-2", name: "Camera 2", zones: [] },
      { id: "camera-2-2", name: "Camera 2", zones: [] },
    ],
    after,
  )), 0);
  // Its drawn zones still need their own save.
  assert.equal(dirtyCameraCount(perCameraDirtyState(
    [{ id: "camera-2", name: "Camera 2", zones: [{ id: "drawn" }] }],
    after,
  )), 1);
}

// Camera order after a batch save uses the saved ids and is saved only when it
// still differs from the saved baseline.
assert.match(saveAllBlock[0], /const orderIds = cameras\.map\(\(camera\) => savedById\.get\(camera\.id\)\?\.id \?\? camera\.id\)/);
assert.match(saveAllBlock[0], /if \(!configValuesEqual\(orderIds, savedOrder\)\) await saveCameraOrder\(orderIds\)/);
assert.doesNotMatch(saveAllBlock[0], /if \(cameraOrderDirty\)/);

// A save SurvNG refused for a moment (busy finishing other requests) shows the
// server's plain message, and the camera edits stay unsaved so Save retries.
{
  const busy = "The change was not saved: SurvNG was still finishing other requests (such as live view images) and could not apply it in time. Nothing was saved or changed. Wait a few seconds and try again.";
  const refused = new Response(JSON.stringify({ detail: busy, retryable: true }), {
    status: 503,
    headers: { "Content-Type": "application/json", "Retry-After": "5" },
  });
  assert.equal(await saveFailureMessage(refused, "Unable to save camera settings."), busy);
  // Other bodies keep what the page showed before; an empty one says the status.
  assert.equal(await saveFailureMessage(new Response("Internal Server Error", { status: 500 }), "Unable to save."), "Internal Server Error");
  // A validation failure names the field instead of showing the raw body.
  const invalid = JSON.stringify({ detail: [{ loc: ["body", "cameras", 0, "name"], msg: "Field required" }] });
  assert.equal(await saveFailureMessage(new Response(invalid, { status: 422 }), "Unable to save."), "cameras › 0 › name: Field required");
  assert.equal(await saveFailureMessage(new Response("", { status: 503 }), "Unable to save camera settings."), "Unable to save camera settings. (HTTP 503)");

  const saveCamerasBlock = configPageSource.match(/async function saveCameras\(cameras\) \{[\s\S]*?\n  \}\n/);
  assert.ok(saveCamerasBlock, "saveCameras is present");
  const body = saveCamerasBlock[0];
  const refusedAt = body.indexOf("if (!response.ok) throw new Error(await saveFailureMessage(response, ");
  assert.ok(refusedAt > 0, "a refused camera save shows the server message");
  // Nothing about the edits or the saved baseline changes before the refusal.
  assert.ok(refusedAt < body.indexOf("setConfig("));
  assert.ok(refusedAt < body.indexOf("baselineConfigRef.current.cameras ="));
  const failure = body.slice(body.indexOf("} catch (error) {"));
  assert.doesNotMatch(failure, /setConfig|baselineConfigRef|setSelectedId/);
  assert.match(failure, /setSaveNotice\(\{ state: "error", text: error\.message/);
  // With the baseline untouched the edited camera still counts as unsaved.
  const baseline = [{ id: "gate", name: "Gate", stream_url: "rtsp://camera/main", zones: [] }];
  const edited = [{ ...baseline[0], stream_url: "rtsp://camera/replacement" }];
  assert.equal(dirtyCameraCount(perCameraDirtyState(edited, baseline)), 1);
}
