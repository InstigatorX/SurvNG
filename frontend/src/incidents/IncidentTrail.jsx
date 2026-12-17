import React, { useEffect, useMemo, useState } from "react";
import { ImageOff } from "lucide-react";
import { SearchProgress } from "../shared/SearchProgress.jsx";
import { crossCameraTracePath } from "../crossCameraTrace.mjs";
import { mergeTrailCandidates, trailGroups } from "../incidentTrail.mjs";
import { relatedIncidentThumbnailPath, relatedIncidentsPath } from "../relatedIncidents.mjs";
import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { formatDateTime } from "../shared/format.js";

function TrailFrame({ frame, selected, onSelect }) {
  const [attempt, setAttempt] = useState(0);
  const candidate = [frame, frame.fallback][attempt];
  const label = candidate?.label || frame.label;
  function select() {
    if (candidate && candidate !== frame) {
      onSelect({ ...candidate, cameraId: frame.cameraId, event: frame.event, selectionSrc: frame.src });
    } else {
      onSelect(frame);
    }
  }
  return <button type="button" className="incident-detail-frame" aria-label={label} aria-pressed={selected} onClick={select}>
    {candidate?.src ? <img key={candidate.src} loading="lazy" src={appUrl(candidate.src)} alt="" onError={() => setAttempt(attempt + 1)} />
      : <span className="incident-detail-image-empty"><ImageOff size={28} />Image unavailable</span>}
    <span>{label}</span>
  </button>;
}

// A sighting elsewhere that may be the same subject, with how it is linked.
function TrailCandidate({ entry, offset, camera, timeZone, selected, onSelect }) {
  const when = entry.epoch == null ? "" : formatDateTime(entry.epoch, timeZone);
  const label = [camera, when, offset, entry.gradeLabel, entry.routeName].filter(Boolean).join(" · ");
  return <button type="button" className="incident-detail-frame incident-trail-candidate" aria-label={label} aria-pressed={selected} onClick={onSelect}>
    <img src={appUrl(relatedIncidentThumbnailPath(entry.eventId))} alt="" loading="lazy" />
    <span>
      <span className="incident-trail-where">{camera}{offset ? ` · ${offset}` : ""}</span>
      {when ? <span className="incident-trail-when">{when}</span> : null}
      <span className={`incident-trail-grade${entry.strong ? " strong" : ""}`}>{entry.gradeLabel}{entry.routeName ? ` · ${entry.routeName}` : ""}</span>
    </span>
  </button>;
}

async function loadJson(path, signal, fallback) {
  const response = await fetch(appUrl(path), { signal });
  const payload = await response.json().catch(() => null);
  if (!response.ok) throw new Error(apiErrorDetail(payload, fallback));
  return payload;
}

// The incident's own frames in the middle of everything that may be the same
// subject before, during and after it, on any camera.
export function IncidentTrail({
  anchorEventId, incidentEventIds, startEpoch, endEpoch, cameraNameById, timeZone,
  selectedEventId, onSelect, frames, selectedFrameSrc, onSelectFrame,
}) {
  const [state, setState] = useState({ loading: false, trace: null, related: null, errors: [] });
  const [showPossible, setShowPossible] = useState(false);
  const anchor = Number.isInteger(Number(anchorEventId)) && Number(anchorEventId) > 0 ? Number(anchorEventId) : null;

  useEffect(() => {
    if (!anchor) {
      setState({ loading: false, trace: null, related: null, errors: [] });
      return undefined;
    }
    const controller = new AbortController();
    setState({ loading: true, trace: null, related: null, errors: [] });
    Promise.allSettled([
      loadJson(crossCameraTracePath(anchor, { time_zone: timeZone }), controller.signal, "Cross-camera trace unavailable"),
      loadJson(relatedIncidentsPath(anchor), controller.signal, "Related incidents are unavailable."),
    ]).then(([trace, related]) => {
      if (controller.signal.aborted) return;
      setState({
        loading: false,
        trace: trace.status === "fulfilled" ? trace.value : null,
        related: related.status === "fulfilled" ? related.value : null,
        // One search failing still leaves the other's sightings on the trail.
        errors: trace.status === "rejected" && related.status === "rejected"
          ? ["Sightings on other cameras are unavailable."]
          : [trace, related].filter((result) => result.status === "rejected")
            .map((result) => result.reason?.message || "Part of the trail is unavailable."),
      });
    });
    return () => controller.abort();
  }, [anchor, timeZone]);

  const candidates = useMemo(() => mergeTrailCandidates({
    trace: state.trace, related: state.related, anchorEventId: anchor, incidentEventIds,
  }), [state.trace, state.related, anchor, incidentEventIds]);
  const possible = candidates.filter((entry) => !entry.strong).length;
  const groups = trailGroups({ candidates, frames, startEpoch, endEpoch, showPossible });
  const linked = candidates.length - possible;
  const settled = anchor && !state.loading;

  return <div className="incident-trail">
    {state.loading ? <SearchProgress>Tracing this incident across cameras…</SearchProgress> : null}
    {state.errors.map((message, index) => <p role="alert" className="incident-trail-error" key={index}>{message}</p>)}
    {groups.map((group) => <section className="incident-trail-group" key={group.key} aria-label={group.label}>
      <h3>{group.label}</h3>
      <div className="incident-detail-frames">
        {group.items.map((item) => item.kind === "frame"
          ? <TrailFrame key={`frame-${item.frame.src}`} frame={item.frame} selected={selectedFrameSrc === item.frame.src} onSelect={onSelectFrame} />
          : <TrailCandidate key={`event-${item.entry.eventId}`} entry={item.entry} offset={item.offset} timeZone={timeZone}
            camera={cameraNameById?.get?.(item.entry.cameraId) || item.entry.cameraId || "Unknown camera"}
            selected={item.entry.eventId === Number(selectedEventId)}
            onSelect={() => onSelect({ event_id: item.entry.eventId, camera_id: item.entry.cameraId, epoch: item.entry.epoch })} />)}
      </div>
    </section>)}
    {!groups.length && !state.loading ? <p className="story-muted small">No evidence images are available.</p> : null}
    {!anchor ? <p className="story-muted small">No event is available for matching.</p> : null}
    {settled && !state.errors.length && !linked ? <p className="story-muted small">
      No linked sightings on other cameras in this time window.</p> : null}
    {possible ? <button type="button" className="story-link-button" aria-pressed={showPossible} onClick={() => setShowPossible(!showPossible)}>
      {showPossible ? "Hide" : "Show"} possible connections ({possible})</button> : null}
    {candidates.length ? <p className="incident-detail-hint">Links are leads, not proof of identity.
      {state.trace?.limitations?.[3] ? ` ${state.trace.limitations[3]}` : ""}</p> : null}
    {frames.length ? <p className="incident-detail-hint">Frames from expired recordings may be unavailable.</p> : null}
  </div>;
}
