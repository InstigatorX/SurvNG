import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { loadTodayCards } from "./todayCards.mjs";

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

/** Today's incident cards for a day: ``{cards, error}`` (see todayCards.mjs). */
export function todayCards(day, timeZone, signal) {
  return loadTodayCards(fetch, day, timeZone, signal);
}
