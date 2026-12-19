// Today's incident cards on the shadow run page, from the existing incident
// search API. Pictures use the same shared helper as the Incidents page.
import { eventThumbnailUrl } from "../shared/mediaUrls.js";

/** The cover the Incidents page shows for this incident ("" when none). */
export function todayCardPicture(card, width = 480) {
  if (!card) return "";
  return eventThumbnailUrl(card, width) || "";
}

/** The AI title when there is one, else what was detected, else "Incident". */
export function todayCardTitle(card) {
  if (card?.ai_title) return card.ai_title;
  const labels = Array.isArray(card?.labels) ? card.labels.filter(Boolean) : [];
  return labels.length ? `Incident: ${[...new Set(labels)].join(", ")}` : "Incident";
}

/**
 * Today's incident cards for a day: ``{cards: Map, error: string}``.
 * A failed lookup is reported, never mistaken for "no picture".
 */
export async function loadTodayCards(fetchFn, day, timeZone, signal) {
  const cards = new Map();
  for (let page = 0; page < 5; page += 1) {
    const params = new URLSearchParams({ day, compact: "true", limit: "100", offset: String(page * 100) });
    if (timeZone) params.set("time_zone", timeZone);
    let response;
    try {
      response = await fetchFn(`/api/incidents/search?${params}`, { signal });
    } catch (error) {
      if (signal?.aborted) throw error;
      return { cards, error: "Today's incident pictures and titles could not be loaded (no connection)." };
    }
    if (!response.ok) {
      return { cards, error: `Today's incident pictures and titles could not be loaded (HTTP ${response.status}).` };
    }
    const payload = await response.json().catch(() => null);
    if (!payload || !Array.isArray(payload.items)) {
      return { cards, error: "Today's incident pictures and titles could not be loaded (unexpected reply)." };
    }
    for (const item of payload.items) cards.set(item.id || item.incident_id, item);
    if (payload.items.length < 100) break;
  }
  return { cards, error: "" };
}
