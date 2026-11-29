import React, { useEffect, useState } from "react";
import { Clock3, Link2, Route, ScanEye } from "lucide-react";
import { relatedEvidenceReasons, relatedIncidentThumbnailPath, relatedIncidentsPath, visibleRelatedAppearances } from "../relatedIncidents.mjs";
import { appUrl, fetch } from "../shared/api.js";
import { formatDateTime } from "../shared/format.js";

// Incidents near this one in time that look alike, share a route or are linked.
export function RelatedAppearanceIncidents({
  anchorEventId,
  selectedEventId,
  loadingEventId,
  cameraNameById,
  timeZone,
  onSelect,
  onReturn,
  // Where a surrounding disclosure already names the panel.
  headingHidden = false,
}) {
  const [matches, setMatches] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (!Number.isInteger(Number(anchorEventId)) || Number(anchorEventId) <= 0) {
      setMatches([]);
      setLoading(false);
      setError(false);
      return undefined;
    }
    const controller = new AbortController();
    let cancelled = false;
    setLoading(true);
    setError(false);
    setMatches([]);
    fetch(appUrl(relatedIncidentsPath(anchorEventId)), {
      signal: controller.signal,
    })
      .then((response) => response.ok ? response.json() : Promise.reject(new Error("Related incidents unavailable")))
      .then((payload) => {
        if (!cancelled) setMatches(visibleRelatedAppearances(payload, anchorEventId, 8));
      })
      .catch((requestError) => {
        if (!cancelled && requestError?.name !== "AbortError") {
          setMatches([]);
          setError(true);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [anchorEventId]);

  return (
    <section className="incident-related">
      <div className="incident-related-head">
        <h3 className={headingHidden ? "sr-only" : undefined}>Related incidents</h3>
        {selectedEventId ? <button type="button" onClick={onReturn}>Selected incident</button> : null}
      </div>
      {loading ? <p>Finding related incidents…</p> : null}
      {!loading && error ? <p>Related incidents are unavailable.</p> : null}
      {!loading && !error && !matches.length ? <p>No related incidents were found in this time window.</p> : null}
      {matches.length ? <div className="incident-related-grid">
        {matches.map((match) => {
          const eventId = Number(match.event_id);
          const selected = eventId === Number(selectedEventId);
          const pending = eventId === Number(loadingEventId);
          const reasons = relatedEvidenceReasons(match);
          const relatedTitle = `${cameraNameById.get(match.camera_id) || match.camera_id}: ${reasons.map((reason) => reason.label).join("; ")}`;
          return (
            <button type="button" className={selected ? "selected" : ""} key={eventId} onClick={() => onSelect(match)} disabled={pending} aria-pressed={selected} title={relatedTitle} aria-label={relatedTitle}>
              <img src={appUrl(relatedIncidentThumbnailPath(eventId))} alt={`${cameraNameById.get(match.camera_id) || match.camera_id} related incident`} loading="lazy" />
              <span className="incident-related-reasons">
                {reasons.map(({ kind, label }) => {
                  const Icon = { appearance: ScanEye, route: Route, time: Clock3, related: Link2 }[kind];
                  return <span key={kind} title={label} role="img" aria-label={label}><Icon size={12} aria-hidden="true" /></span>;
                })}
              </span>
              <strong>{cameraNameById.get(match.camera_id) || match.camera_id}</strong>
              <small>{pending ? "Loading…" : formatDateTime(match.created_at, timeZone)}</small>
            </button>
          );
        })}
      </div> : null}
    </section>
  );
}
