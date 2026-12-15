import React from "react";
import { relatedIncidentThumbnailPath } from "../relatedIncidents.mjs";
import { appUrl } from "../shared/api.js";
import { formatDateTime } from "../shared/format.js";

export function RelatedIncidentCard({ eventId, camera, timestamp, timeZone, reasons, selected, pending, onSelect }) {
  const label = [camera, formatDateTime(timestamp, timeZone), ...reasons].filter(Boolean).join(" · ");
  return <button type="button" className={selected ? "selected" : undefined}
    aria-label={label} title={label} aria-busy={pending} aria-pressed={selected} disabled={pending} onClick={onSelect}>
    <img src={appUrl(relatedIncidentThumbnailPath(eventId))} alt="" loading="lazy" />
  </button>;
}
