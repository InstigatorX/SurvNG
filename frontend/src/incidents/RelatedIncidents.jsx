import React, { useEffect, useState } from "react";
import { SearchProgress } from "../shared/SearchProgress.jsx";
import { RelatedIncidentCard } from "./RelatedIncidentCard.jsx";
import { relatedEvidenceReasons, relatedIncidentsPath, visibleRelatedAppearances } from "../relatedIncidents.mjs";
import { appUrl, fetch } from "../shared/api.js";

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
        {selectedEventId && onReturn ? <button type="button" onClick={onReturn}>Selected incident</button> : null}
      </div>
      {loading ? <SearchProgress>Finding related incidents…</SearchProgress> : null}
      {!loading && error ? <p>Related incidents are unavailable.</p> : null}
      {!loading && !error && !matches.length ? <p>No related incidents were found in this time window.</p> : null}
      {matches.length ? <div className="incident-related-grid">
        {matches.map((match) => {
          const eventId = Number(match.event_id);
          return <RelatedIncidentCard key={eventId} eventId={eventId}
            camera={cameraNameById.get(match.camera_id) || match.camera_id || "Unknown camera"}
            timestamp={match.created_at} timeZone={timeZone}
            reasons={relatedEvidenceReasons(match).map((reason) => reason.label)}
            selected={eventId === Number(selectedEventId)} pending={eventId === Number(loadingEventId)}
            onSelect={() => onSelect(match)} />;
        })}
      </div> : null}
    </section>
  );
}
