export async function loadRelatedIncident(eventId, fetch) {
  const response = await fetch(`/api/incidents/by-event/${eventId}`);
  if (response.ok) return response.json();
  if (response.status !== 404) throw new Error("Could not load related incident. Please try again.");
  // Related matches include evidence that has not joined a canonical scene.
  const evidence = await fetch(`/api/events/${eventId}`);
  if (!evidence.ok) throw new Error(evidence.status === 404
    ? "This related event is no longer available."
    : "Could not load related evidence. Please try again.");
  const event = await evidence.json();
  return { ...event, representative_event_id: event.id, events: [event] };
}

export function relatedIncidentsPath(anchorEventId, limit = 16) {
  const eventId = Number(anchorEventId);
  const boundedLimit = Math.max(1, Math.min(100, Number(limit) || 16));
  return `/api/events/${eventId}/related-incidents?limit=${boundedLimit}`;
}

export function relatedIncidentThumbnailPath(eventId, width = 360, quality = 80) {
  const boundedWidth = Math.max(64, Math.min(1920, Number(width) || 360));
  const boundedQuality = Math.max(1, Math.min(100, Number(quality) || 80));
  return `/api/events/${Number(eventId)}/thumbnail.jpg?width=${boundedWidth}&quality=${boundedQuality}`;
}

export function visibleRelatedIncidents(payload, anchorEventId, limit = 8) {
  const anchor = Number(anchorEventId);
  const boundedLimit = Math.max(1, Math.min(24, Number(limit) || 8));
  const seen = new Set();
  return (Array.isArray(payload?.matches) ? payload.matches : [])
    .filter((match) => {
      const eventId = Number(match?.event_id);
      if (!["sequence_candidate", "expected_route"].includes(match?.relation_type)
        || !Number.isInteger(eventId) || eventId <= 0 || eventId === anchor || seen.has(eventId)) return false;
      seen.add(eventId);
      return true;
    })
    .sort((left, right) => {
      const rank = (item) => item.relation_type === "expected_route" ? 0 : 1;
      return rank(left) - rank(right)
        || Number(left.sequence_delta_seconds ?? Number.MAX_SAFE_INTEGER) - Number(right.sequence_delta_seconds ?? Number.MAX_SAFE_INTEGER);
    })
    .slice(0, boundedLimit);
}

export function relatedEvidenceReasons(match) {
  const relation = String(match?.relation_type || "");
  const reasons = [];
  if (relation === "expected_route") {
    reasons.push({ kind: "route", label: `Expected camera route${match?.route_name ? ` · ${match.route_name}` : ""}` });
  }
  if (["sequence_candidate", "expected_route"].includes(relation)) {
    const seconds = match?.sequence_delta_seconds;
    const gap = seconds != null && Number.isFinite(Number(seconds))
      ? ` · ${Math.round(Number(seconds))}s apart` : "";
    reasons.push({ kind: "time", label: `Nearby in time${gap}` });
  }
  return reasons.length ? reasons : [{ kind: "related", label: "Related incident" }];
}
