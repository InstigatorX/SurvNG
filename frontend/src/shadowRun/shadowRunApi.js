import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

/** A JSON call to the shadow run API. Errors carry ``off``, ``forbidden`` or ``notRunning``. */
export async function shadowCall(path, { method = "GET", body, signal } = {}) {
  const response = await fetch(path, {
    method,
    signal,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const payload = await response.json().catch(() => ({}));
  if (response.status === 404 && String(payload?.detail || "") === "Shadow run is off") {
    throw Object.assign(new Error("The shadow run is off."), { off: true });
  }
  if (response.status === 401 || (response.status === 403 && /^requires .* scope$/.test(String(payload?.detail || "")))) {
    throw Object.assign(new Error("Only administrators can open the shadow run comparison."), { forbidden: true });
  }
  if (response.status === 503) {
    throw Object.assign(new Error("The shadow run is switched on but not running."), { notRunning: true });
  }
  if (!response.ok) throw new Error(apiErrorDetail(payload, "The request failed."));
  return payload;
}

export function pictureUrl(pictureId) {
  return appUrl(`/api/shadow-run/pictures/${encodeURIComponent(pictureId)}`);
}

/** Today's incident cards for a day, from the existing incident search API. */
export async function todayCards(day, timeZone, signal) {
  const cards = new Map();
  for (let page = 0; page < 5; page += 1) {
    const params = new URLSearchParams({ day, compact: "true", limit: "100", offset: String(page * 100) });
    if (timeZone) params.set("time_zone", timeZone);
    const response = await fetch(`/api/incidents/search?${params}`, { signal });
    if (!response.ok) break;
    const payload = await response.json().catch(() => ({}));
    for (const item of payload.items || []) cards.set(item.id || item.incident_id, item);
    if ((payload.items || []).length < 100) break;
  }
  return cards;
}
