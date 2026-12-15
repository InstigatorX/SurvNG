import React, { useEffect, useState } from "react";
import { crossCameraMatchCameraLabel, crossCameraMatchLabel, crossCameraTracePath } from "../crossCameraTrace.mjs";
import { appUrl, fetch } from "../shared/api.js";
import { formatDateTime } from "../shared/format.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

// Chronological matches of this incident on other cameras, from the trace API.
// Moved from the old incident viewer (IncidentCard.jsx) for the incident page.
export function CrossCameraTracePanel({
  anchorEventId,
  cameraNameById,
  timeZone,
  onSelect,
  loadingEventId,
  // Where a surrounding disclosure already names the panel and opening it is
  // the request, the panel asks for the trace at once and has no own toggle.
  headingHidden = false,
}) {
  const [trace, setTrace] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [open, setOpen] = useState(headingHidden);

  useEffect(() => {
    if (!open) {
      setTrace(null);
      setError("");
      setLoading(false);
      return undefined;
    }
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
  }, [anchorEventId, open, timeZone]);

  if (!Number.isInteger(Number(anchorEventId)) || Number(anchorEventId) <= 0) return null;

  return (
    <section className="incident-cross-camera-trace">
      {headingHidden ? null : <div className="incident-related-head">
        <div>
          <h3>Cross-camera trace</h3>
          <small>Chronological matches across cameras without using the assistant.</small>
        </div>
        <button type="button" onClick={() => setOpen((current) => !current)}>
          {open ? "Hide trace" : "Trace across cameras"}
        </button>
      </div>}
      {open && loading ? <p role="status">Finding cross-camera matches…</p> : null}
      {open && error ? <p role="alert" className="incident-cross-camera-trace-error">{error}</p> : null}
      {open && trace ? <>
        <p className="incident-cross-camera-trace-summary">{trace.summary}</p>
        <div className="assistant-timeline incident-cross-camera-timeline">
          {trace.matches?.length ? trace.matches.map((match) => {
            const eventId = Number(match.event_id);
            const pending = eventId === Number(loadingEventId);
            return (
              <button
                type="button"
                className="assistant-timeline-link"
                key={eventId}
                disabled={pending}
                onClick={() => onSelect?.(match)}
                title={`Open incident from ${crossCameraMatchCameraLabel(match, cameraNameById)}`}
              >
                <span>{formatDateTime(match.start_at, timeZone)}</span>
                <strong>{crossCameraMatchCameraLabel(match, cameraNameById)}</strong>
                <small>{pending ? "Loading…" : crossCameraMatchLabel(match)}</small>
              </button>
            );
          }) : <small>No related incidents were found in this time window.</small>}
        </div>
        {trace.limitations?.[3] ? <p className="incident-cross-camera-trace-limitations">{trace.limitations[3]}</p> : null}
      </> : null}
    </section>
  );
}
