import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

/** A JSON call to the classifier API; a missing admin role throws with ``forbidden``. */
export async function call(path, { method = "GET", body } = {}) {
  const response = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const payload = await response.json().catch(() => ({}));
  // Only a missing role ("requires admin scope") means "not an administrator"; any
  // other 403 (an expired CSRF token, for example) keeps the server's own reason.
  if (response.status === 401 || (response.status === 403 && /^requires .* scope$/.test(String(payload?.detail || "")))) {
    throw Object.assign(new Error("Only administrators can train classifiers."), { forbidden: true });
  }
  if (!response.ok) throw new Error(apiErrorDetail(payload, "The request failed."));
  return payload;
}

export function classifierPath(classifierKey, rest = "") {
  return `/api/object-classifiers/${encodeURIComponent(classifierKey)}${rest}`;
}

export function logoUrl(classifierKey, classKey, version) {
  return appUrl(`${classifierPath(classifierKey, `/classes/${encodeURIComponent(classKey)}/logo`)}?v=${encodeURIComponent(version)}`);
}

export function cropUrl(observationId) {
  return appUrl(`/api/object-classifiers/crops/${encodeURIComponent(observationId)}`);
}
