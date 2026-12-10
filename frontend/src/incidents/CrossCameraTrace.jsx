import React, { useEffect, useState } from "react";
import { SearchProgress } from "../shared/SearchProgress.jsx";
import { crossCameraMatchCameraLabel, crossCameraMatchLabel, crossCameraTracePath } from "../crossCameraTrace.mjs";
import { RelatedIncidentCard } from "./RelatedIncidentCard.jsx";
import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

// Chronological matches of this incident on other cameras, from the trace API.
// Moved from the old incident viewer (IncidentCard.jsx) for the incident page.
export function CrossCameraTracePanel({
  anchorEventId,
  cameraNameById,
  timeZone,
  onSelect,
  loadingEventId,
  selectedEventId,
}) {
  const [trace, setTrace] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!Number.isInteger(Number(anchorEventId)) || Number(anchorEventId) <= 0) {
      setTrace(null);
      return undefined;
    }
    const controller = new AbortController();
    let cancelled = false;
    setLoading(true);
    setError("");
    fetch(appUrl(crossCameraTracePath(anchorEventId, { time_zone: timeZone })), {
      signal: controller.signal,
    })
      .then((response) => response.ok ? response.json() : response.json().then((payload) => Promise.reject(new Error(apiErrorDetail(payload, "Cross-camera trace unavailable")))))
      .then((payload) => {
        if (!cancelled) setTrace(payload);
      })
      .catch((requestError) => {
        if (!cancelled && requestError?.name !== "AbortError") {
          setTrace(null);
          setError(requestError.message || "Cross-camera trace unavailable");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [anchorEventId, timeZone]);

  if (!Number.isInteger(Number(anchorEventId)) || Number(anchorEventId) <= 0) return null;

  return (
    <section className="incident-cross-camera-trace">
      {loading ? <SearchProgress>Finding cross-camera matches…</SearchProgress> : null}
      {error ? <p role="alert" className="incident-cross-camera-trace-error">{error}</p> : null}
      {trace ? <>
        {trace.matches?.length ? <div className="incident-related-grid">
          {trace.matches.map((match) => {
            const eventId = Number(match.event_id);
            return <RelatedIncidentCard key={eventId} eventId={eventId}
              camera={crossCameraMatchCameraLabel(match, cameraNameById)}
              timestamp={match.start_at} timeZone={timeZone} reasons={[crossCameraMatchLabel(match)]}
              selected={eventId === Number(selectedEventId)} pending={eventId === Number(loadingEventId)}
              onSelect={() => onSelect?.(match)} />;
          })}
        </div> : <small>No related incidents were found in this time window.</small>}
        <p className="incident-cross-camera-trace-summary">{trace.summary}</p>
        {trace.limitations?.[3] ? <p className="incident-cross-camera-trace-limitations">{trace.limitations[3]}</p> : null}
      </> : null}
    </section>
  );
}
