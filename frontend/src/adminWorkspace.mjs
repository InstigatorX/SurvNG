import { apiErrorDetail } from "./shared/apiErrors.mjs";

export const ADMIN_WORKSPACES = Object.freeze([
  { id: "home", label: "Overview" },
  { id: "general", label: "Settings" },
  { id: "cameras", label: "Cameras" },
  { id: "audit", label: "Motion Audit" },
  { id: "calibration", label: "System review" },
  { id: "telemetry", label: "Telemetry" },
  { id: "maintenance", label: "Maintenance" },
  { id: "logs", label: "Logs" },
]);

export const ADMIN_RESPONSIBILITY_GROUPS = Object.freeze([
  {
    id: "configure",
    label: "Configure",
    items: [
      { id: "cameras", label: "Cameras", workspace: "cameras" },
      { id: "detection", label: "Detection", workspace: "general", subsection: "detection" },
      { id: "storage", label: "Storage", workspace: "general", subsection: "storage" },
      { id: "integrations", label: "Integrations", workspace: "general", subsection: "mqtt" },
      { id: "access", label: "Access", workspace: "general", subsection: "access" },
      { id: "homekit", label: "HomeKit", workspace: "general", subsection: "homekit" },
      { id: "server", label: "Server", workspace: "general", subsection: "general", secondary: true },
    ],
  },
  {
    id: "observe",
    label: "Observe",
    items: [
      { id: "health", label: "Health", workspace: "telemetry" },
      { id: "audit", label: "Audit", workspace: "audit" },
      { id: "logs", label: "Logs", workspace: "logs" },
      { id: "activity", label: "Activity", workspace: "telemetry", subsection: "activity" },
    ],
  },
  {
    id: "act",
    label: "Act",
    items: [
      { id: "tuneup", label: "System review", workspace: "calibration" },
      { id: "diagnostics", label: "Diagnostics", workspace: "telemetry", subsection: "diagnostics" },
      { id: "maintenance", label: "Maintenance", workspace: "maintenance" },
    ],
  },
]);

// Operator-facing navigation. Keep the older responsibility map above as the
// compatibility source for deep links and destination resolution, while this
// map groups destinations into Overview, Setup, Observe and Maintain.
export const ADMIN_NAV_GROUPS = Object.freeze([
  { id: "overview", label: "", items: [
    { id: "home", label: "Overview", workspace: "home", description: "What needs attention, camera status and recent activity." },
  ] },
  { id: "setup", label: "Setup", items: [
    { id: "cameras", label: "Cameras", workspace: "cameras", description: "Add cameras, tune video, motion, and zones." },
    { id: "detection", label: "Detection", workspace: "general", subsection: "detection", description: "Models, confidence, and object recognition." },
    { id: "storage", label: "Storage & Retention", workspace: "general", subsection: "storage", description: "Locations, retention plans, and cleanup." },
    { id: "integrations", label: "Integrations", workspace: "general", subsection: "mqtt", description: "API tokens, MQTT and Home Assistant." },
    { id: "homekit", label: "HomeKit", workspace: "general", subsection: "homekit", description: "Pair cameras with Apple Home and configure motion triggers." },
    { id: "access", label: "Users & Access", workspace: "general", subsection: "access", description: "Accounts, sessions, and API tokens." },
    { id: "server", label: "Server", workspace: "general", subsection: "general", description: "Timezone, appearance, and server behavior." },
  ] },
  { id: "observe", label: "Observe", items: [
    { id: "activity", label: "Activity", workspace: "telemetry", subsection: "activity", description: "Incidents by camera, object, zone and hour." },
    { id: "health", label: "Health", workspace: "telemetry", description: "Runtime health across cameras and services." },
    { id: "audit", label: "Motion Audit", workspace: "audit", description: "Inspect motion decisions and outcomes." },
    { id: "logs", label: "Logs", workspace: "logs", description: "Review server activity and errors." },
  ] },
  { id: "maintain", label: "Maintain", items: [
    { id: "tuneup", label: "System review", workspace: "calibration", description: "Read the site briefing and apply the changes you want." },
    { id: "diagnostics", label: "Diagnostics", workspace: "telemetry", subsection: "diagnostics", description: "Capture bounded troubleshooting data." },
    { id: "maintenance", label: "Storage Maintenance", workspace: "maintenance", description: "Reconcile and repair the media index." },
  ] },
]);

export function normalizeTelemetrySection(value = "") {
  const candidate = String(value || "");
  if (candidate === "diagnostics") return "diagnostics";
  if (candidate === "occupancy") return "occupancy";
  if (candidate === "activity") return "activity";
  return "health";
}

// The Telemetry workspace's three destinations: Activity, Health (with its
// Detection at a glance tab) and Diagnostics.
export function telemetryDestinationGroup(value = "") {
  const section = normalizeTelemetrySection(value);
  return section === "occupancy" ? "health" : section;
}

export function telemetryLocationOptions(section = "health", camera = "") {
  const normalized = normalizeTelemetrySection(section);
  if (normalized === "diagnostics") return { subsection: "diagnostics" };
  if (normalized === "occupancy") return { subsection: "occupancy", camera };
  if (normalized === "activity") return { subsection: "activity", camera };
  // Health is named in the URL: without a subsection, the Telemetry workspace
  // opens on the person's last tab (Activity by default).
  return { subsection: "health", camera };
}

export function adminDestination(workspace, { generalSection = "general", telemetrySection = "health" } = {}) {
  if (workspace === "home") return ADMIN_NAV_GROUPS[0].items[0];
  const telemetryObserve = telemetryDestinationGroup(telemetrySection);
  return ADMIN_RESPONSIBILITY_GROUPS
    .flatMap((group) => group.items)
    .find((item) => item.workspace === workspace && (
      workspace === "general"
        ? (item.subsection || "general") === generalSection
        : workspace === "telemetry"
          ? telemetryDestinationGroup(item.subsection) === telemetryObserve
          : true
    )) || ADMIN_RESPONSIBILITY_GROUPS[0].items[0];
}

export const GENERAL_SECTION_LABELS = Object.freeze({
  general: "Server",
  storage: "Storage & Retention",
  mqtt: "Integrations",
  homekit: "HomeKit",
  access: "Access",
  detection: "Object Detection",
});

export function nextTabId(ids, selected, key) {
  const values = Array.isArray(ids) ? ids.filter(Boolean) : [];
  if (!values.length || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(key)) return null;
  const currentIndex = Math.max(0, values.indexOf(selected));
  if (key === "Home") return values[0];
  if (key === "End") return values.at(-1);
  const offset = key === "ArrowLeft" ? -1 : 1;
  return values[(currentIndex + offset + values.length) % values.length];
}

export function adminWorkspaceId(value, fallback = "general") {
  const candidate = String(value || "");
  return ADMIN_WORKSPACES.some((item) => item.id === candidate) ? candidate : fallback;
}

export function readAdminWorkspace(search = "", stored = "general") {
  const params = new URLSearchParams(String(search || "").replace(/^\?/, ""));
  return adminWorkspaceId(params.get("section"), adminWorkspaceId(stored));
}

export function resolveAdminWorkspace(search = "", stored = "general") {
  const params = new URLSearchParams(String(search || "").replace(/^\?/, ""));
  if (params.get("subsection") === "motion-review") return "calibration";
  return readAdminWorkspace(search, stored);
}

export function adminWorkspaceSearch(section, currentSearch = "", { subsection = "", camera = "" } = {}) {
  const id = adminWorkspaceId(section);
  const current = new URLSearchParams(String(currentSearch || "").replace(/^\?/, ""));
  const next = new URLSearchParams();
  if (id !== "general" || subsection || camera) next.set("section", id);
  if (subsection) next.set("subsection", String(subsection));
  if (camera) next.set("camera", String(camera));
  if (id === "audit" && current.get("audit_id")) next.set("audit_id", current.get("audit_id"));
  const query = next.toString();
  return query ? `?${query}` : "";
}

export function readAdminSubsection(search = "", allowed = [], fallback = "") {
  const params = new URLSearchParams(String(search || "").replace(/^\?/, ""));
  const candidate = String(params.get("subsection") || "");
  return allowed.includes(candidate) ? candidate : fallback;
}

export function comparableSystemConfig(config) {
  if (!config || typeof config !== "object") return null;
  const { cameras: _cameras, ...system } = config;
  return system;
}

export function configValuesEqual(left, right) {
  return JSON.stringify(left ?? null) === JSON.stringify(right ?? null);
}

// Per-camera speech switches save with the Detection system settings.
export function cameraSpeechDirty(cameras = [], baselineCameras = []) {
  const baseline = new Map((baselineCameras || []).map((camera) => [camera.id, camera]));
  return (cameras || []).some((camera) => !configValuesEqual(
    camera?.speech ?? null,
    baseline.get(camera?.id)?.speech ?? null,
  ));
}

export function comparableCameraSettings(camera) {
  if (!camera || typeof camera !== "object") return null;
  const { zones: _zones, ...settings } = camera;
  return settings;
}

export function cameraConfigDirtyState(cameras = [], baselineCameras = []) {
  const baseline = new Map((baselineCameras || []).map((camera) => [camera.id, camera]));
  const settings = (cameras || []).some((camera) => !configValuesEqual(
    comparableCameraSettings(camera),
    comparableCameraSettings(baseline.get(camera.id)),
  ));
  const zones = (cameras || []).some((camera) => !configValuesEqual(
    camera.zones || [],
    baseline.get(camera.id)?.zones || [],
  ));
  return { settings, zones };
}

export function perCameraDirtyState(cameras = [], baselineCameras = []) {
  const baseline = new Map((baselineCameras || []).map((camera) => [camera.id, camera]));
  const dirty = {};
  for (const camera of cameras || []) {
    const baselineCamera = baseline.get(camera.id);
    dirty[camera.id] = {
      settings: !configValuesEqual(
        comparableCameraSettings(camera),
        comparableCameraSettings(baselineCamera),
      ),
      zones: !configValuesEqual(camera.zones || [], baselineCamera?.zones || []),
    };
  }
  return dirty;
}

// The saved-state baseline after a batch camera save. ``sentCameras`` are the
// cameras as sent, ``savedById`` the server's saved cameras keyed by the id each
// was sent with. Matches are looked up in the baseline from before the save: a
// new camera's assigned id can equal another sent camera's client id, and must
// not replace that camera's entry.
// The message for a refused save: the server's detail when it sent one (a
// refusal that changed nothing says so and asks for a retry; a validation
// failure names the field), otherwise the body as before, or the fallback with
// the status when the body is empty.
export async function saveFailureMessage(response, fallback) {
  const text = await response.text().catch(() => "");
  try {
    const detail = apiErrorDetail(JSON.parse(text), "");
    if (detail) return detail;
  } catch {
    // Not JSON: show the body itself.
  }
  return text.trim() || `${fallback} (HTTP ${response.status})`;
}

export function baselineCamerasAfterSave(baselineCameras = [], sentCameras = [], savedById = new Map()) {
  const before = new Map(baselineCameras.map((camera) => [camera.id, camera]));
  const replaced = new Map();
  const added = [];
  for (const camera of sentCameras) {
    const saved = savedById.get(camera.id);
    if (!saved) continue;
    const previous = before.get(camera.id);
    // A new camera is stored without zones; its zones count as saved only
    // once the zones request that follows succeeds.
    const entry = {
      ...structuredClone(saved),
      zones: structuredClone(previous ? previous.zones || [] : []),
    };
    if (previous) replaced.set(camera.id, entry);
    else added.push(entry);
  }
  return [...baselineCameras.map((camera) => replaced.get(camera.id) ?? camera), ...added];
}

export function dirtyCameraCount(perCameraDirty = {}) {
  return Object.values(perCameraDirty).filter((item) => item?.settings || item?.zones).length;
}

export function preferredStoredValue(initialValue, storedValue, preferInitial = false) {
  return preferInitial ? initialValue : storedValue;
}
