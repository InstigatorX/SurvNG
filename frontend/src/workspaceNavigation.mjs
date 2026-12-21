export const WORKSPACES = Object.freeze([
  Object.freeze({ id: "observations", label: "Observations", path: "/observations", paths: ["/observations"], legacyRoutes: {} }),
  Object.freeze({ id: "live", label: "Live", path: "/", paths: ["/"], legacyRoutes: { "/live": "/" } }),
  Object.freeze({ id: "property", label: "Property", path: "/property", paths: ["/property"], legacyRoutes: {} }),
  Object.freeze({ id: "incidents", label: "Incidents", path: "/incidents", paths: ["/incidents"], legacyRoutes: {} }),
  Object.freeze({ id: "timeline", label: "Timeline", path: "/timeline", paths: ["/timeline"], legacyRoutes: { "/recordings": "/timeline" } }),
  Object.freeze({ id: "exports", label: "Exports", path: "/exports", paths: ["/exports"], legacyRoutes: { "/timeline/exports": "/exports", "/recordings/exports": "/exports" } }),
  Object.freeze({ id: "search", label: "Search", path: "/search", paths: ["/search"], legacyRoutes: { "/recordings/search": "/search" } }),
  Object.freeze({ id: "people", label: "People", path: "/people", paths: ["/people"], legacyRoutes: { "/faces": "/people" } }),
  Object.freeze({ id: "classifier", label: "Classifier", path: "/classifier", paths: ["/classifier"], legacyRoutes: {} }),
  Object.freeze({ id: "admin", label: "Admin", path: "/admin", paths: ["/admin"], legacyRoutes: { "/config": "/admin" } }),
  // The shadow run comparison: linked only while shadow_run.enabled is on.
  Object.freeze({ id: "shadow", label: "Shadow run", path: "/shadow-run", paths: ["/shadow-run"], legacyRoutes: {} }),
  // Incident records (the review page): linked only while incident_records.enabled is on.
  Object.freeze({ id: "review", label: "Incidents (new)", path: "/review", paths: ["/review"], legacyRoutes: {} }),
]);

// Property is hidden from the navigation for now; /property still opens it.
export const DESKTOP_PRIMARY_WORKSPACES = Object.freeze([
  "live",
  "incidents",
  "timeline",
  "exports",
  "search",
  "people",
  "classifier",
]);

// Workspaces only an administrator can use: a viewer gets no link to them.
export const ADMIN_WORKSPACES = Object.freeze(["classifier", "shadow", "review", "admin"]);

/**
 * The top bar's workspace ids for a role: a viewer's leave out the administrators' workspaces.
 * ``shadowRun`` adds the shadow run comparison, which exists only while the shadow run is on;
 * ``incidentRecords`` adds the review page, which exists only while incident records are on.
 */
export function desktopWorkspacesFor(role, { shadowRun = false, incidentRecords = false } = {}) {
  const ids = [...DESKTOP_PRIMARY_WORKSPACES, ...(shadowRun ? ["shadow"] : []), ...(incidentRecords ? ["review"] : []), "admin"];
  return role === "viewer" ? ids.filter((id) => !ADMIN_WORKSPACES.includes(id)) : ids;
}

// Laptop-width top bar: these stay inline, the other desktop workspaces move
// under "More". The active workspace is always kept inline.
export const DESKTOP_COMPACT_WORKSPACES = Object.freeze([
  "live",
  "incidents",
  "timeline",
  "search",
  "admin",
]);

/** Split desktop workspace ids into inline links and the "More" menu for the compact top bar. */
export function compactDesktopNavigation(ids = [], page = "") {
  const inlineIds = new Set(DESKTOP_COMPACT_WORKSPACES);
  const inline = ids.filter((id) => inlineIds.has(id) || id === page);
  const overflow = ids.filter((id) => !inlineIds.has(id) && id !== page);
  return { inline, overflow };
}

export const MOBILE_PRIMARY_WORKSPACES = Object.freeze([
  "live",
  "incidents",
  "timeline",
  "search",
  "more",
]);

const WORKSPACE_BY_ID = new Map(WORKSPACES.map((workspace) => [workspace.id, workspace]));

function normalizedPath(pathname) {
  const path = String(pathname || "/").trim() || "/";
  if (!path.startsWith("/") || path.startsWith("//")) return "/";
  const withoutTrailingSlash = path.length > 1 ? path.replace(/\/+$/, "") : path;
  return withoutTrailingSlash || "/";
}

export function workspaceDefinition(workspaceId) {
  return WORKSPACE_BY_ID.get(workspaceId) || null;
}

export function resolveWorkspace(pathname) {
  const path = normalizedPath(pathname);
  const matched = WORKSPACES.find((workspace) => (
    workspace.paths.includes(path) || Object.hasOwn(workspace.legacyRoutes, path)
  ));
  if (matched) return matched;
  return null;
}

export function canonicalWorkspacePath(pathname) {
  const path = normalizedPath(pathname);
  for (const workspace of WORKSPACES) {
    if (Object.hasOwn(workspace.legacyRoutes, path)) return workspace.legacyRoutes[path];
  }
  return path;
}

export function canonicalWorkspaceUrl(pathname, search = "", hash = "") {
  const safeSearch = String(search || "").startsWith("?") ? String(search) : search ? `?${search}` : "";
  const safeHash = String(hash || "").startsWith("#") ? String(hash) : hash ? `#${hash}` : "";
  return `${canonicalWorkspacePath(pathname)}${safeSearch}${safeHash}`;
}

export function workspaceHref(workspaceId, params = {}) {
  const workspace = workspaceDefinition(workspaceId);
  if (!workspace) throw new Error(`Unknown SurvNG workspace: ${workspaceId}`);
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value === undefined || value === null || value === "") return;
    search.set(key, String(value));
  });
  return `${workspace.path}${search.size ? `?${search.toString()}` : ""}`;
}

export function timelineHref({
  cameraId,
  epoch,
  source,
  date,
  eventId,
  trailEventIds,
  queryMode,
} = {}) {
  const params = {};
  if (cameraId) params.camera = cameraId;
  if (Number.isFinite(Number(epoch))) params.at = Number(epoch);
  if (source) params.source = source;
  if (date) params.date = date;
  if (Number.isInteger(Number(eventId)) && Number(eventId) > 0) params.event = Number(eventId);
  const trail = Array.isArray(trailEventIds)
    ? trailEventIds.filter((id) => Number.isInteger(Number(id)) && Number(id) > 0)
    : [];
  if (trail.length) {
    const seen = new Set();
    params.trail = trail
      .map((id) => Number(id))
      .filter((id) => {
        if (seen.has(id)) return false;
        seen.add(id);
        return true;
      })
      .slice(0, 24)
      .join(",");
  }
  if (queryMode === "appearance" || queryMode === "visual") params.query_mode = queryMode;
  return workspaceHref("timeline", params);
}
