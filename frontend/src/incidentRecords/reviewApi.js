import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

/** A JSON call to the incident-records API. Errors carry ``off``, ``forbidden`` or ``notRunning``. */
export async function reviewCall(path, { method = "GET", body, signal } = {}) {
  const response = await fetch(path, {
    method,
    signal,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const payload = await response.json().catch(() => ({}));
  if (response.status === 404 && String(payload?.detail || "") === "Incident records are off") {
    throw Object.assign(new Error("Incident records are off."), { off: true });
  }
  if (response.status === 401 || (response.status === 403 && /^requires .* scope$/.test(String(payload?.detail || "")))) {
    throw Object.assign(new Error("Only administrators can open this page."), { forbidden: true });
  }
  if (response.status === 503) {
    throw Object.assign(new Error("Incident records are switched on but not running."), { notRunning: true });
  }
  if (!response.ok) throw new Error(apiErrorDetail(payload, "The request failed."));
  return payload;
}

export function reviewPictureUrl(pictureId) {
  return appUrl(`/api/incident-records/pictures/${encodeURIComponent(pictureId)}`);
}
