// Today's incident cards on the shadow run page, from the existing incident
// search API. Pictures use the same shared helper as the Incidents page.
import { eventThumbnailUrl } from "../shared/mediaUrls.js";

// The quality the Incidents page uses for its large covers.
export const TODAY_COVER_QUALITY = 85;

/** The cover the Incidents page shows for this incident ("" when none), at ``width`` px. */
export function todayCardPicture(card, width = 640, quality = TODAY_COVER_QUALITY) {
  if (!card) return "";
  return eventThumbnailUrl(card, width, quality) || "";
}

/** The AI title when there is one, else what was detected, else "Incident". */
export function todayCardTitle(card) {
  if (card?.ai_title) return card.ai_title;
  const labels = Array.isArray(card?.labels) ? card.labels.filter(Boolean) : [];
  return labels.length ? `Incident: ${[...new Set(labels)].join(", ")}` : "Incident";
}

export const TODAY_CARDS_MAX_PAGES = 5;
export const TODAY_CARDS_PAGE_SIZE = 100;

/** The search parameters for one page of today's incidents (every kind). */
export function todayCardsQuery(day, timeZone, page) {
  // event_type=all: the search route defaults to "motion", which leaves out
  // every incident with a detected person, vehicle or animal (the ones that
  // pair with shadow incidents).
  const params = new URLSearchParams({
    day, event_type: "all", compact: "true",
    limit: String(TODAY_CARDS_PAGE_SIZE), offset: String(page * TODAY_CARDS_PAGE_SIZE),
  });
  if (timeZone) params.set("time_zone", timeZone);
  return params;
}

/**
 * Today's incident cards for a day: ``{cards: Map, error, total, truncated}``.
 * A failed lookup is reported, never mistaken for "no picture"; so is a day
 * with more incidents than were loaded.
 */
export async function loadTodayCards(fetchFn, day, timeZone, signal) {
  const cards = new Map();
  let total = 0;
  for (let page = 0; page < TODAY_CARDS_MAX_PAGES; page += 1) {
    const params = todayCardsQuery(day, timeZone, page);
    let response;
    try {
      response = await fetchFn(`/api/incidents/search?${params}`, { signal });
    } catch (error) {
      if (signal?.aborted) throw error;
      return { cards, error: "Today's incident pictures and titles could not be loaded (no connection).", total, truncated: false };
    }
    if (!response.ok) {
      return { cards, error: `Today's incident pictures and titles could not be loaded (HTTP ${response.status}).`, total, truncated: false };
    }
    const payload = await response.json().catch(() => null);
    if (!payload || !Array.isArray(payload.items)) {
      return { cards, error: "Today's incident pictures and titles could not be loaded (unexpected reply).", total, truncated: false };
    }
    for (const item of payload.items) cards.set(item.id || item.incident_id, item);
    total = Math.max(total, Number(payload.total) || 0, cards.size);
    if (payload.items.length < TODAY_CARDS_PAGE_SIZE) break;
  }
  return { cards, error: "", total, truncated: total > cards.size };
}
