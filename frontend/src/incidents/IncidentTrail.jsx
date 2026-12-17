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

const NO_SUBJECTS = [];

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
  subjects = NO_SUBJECTS, initialSubjectId = null,
}) {
  const [state, setState] = useState({ loading: false, trace: null, related: null, errors: [] });
  const [showPossible, setShowPossible] = useState(false);
  // The trail opens on the sighting selected on the page, if it can be followed.
  const [subjectId, setSubjectId] = useState(initialSubjectId == null ? null : String(initialSubjectId));
  // A correction can remove the subject; then the whole incident is traced.
  const subject = subjects.find((item) => item.id === subjectId) || null;
  const anchorId = subject ? subject.eventId : anchorEventId;
  const anchor = Number.isInteger(Number(anchorId)) && Number(anchorId) > 0 ? Number(anchorId) : null;
  const sceneObjectId = subject?.id || "";
  const objectLabel = subject?.label || "";
  const trackId = subject?.trackId ?? null;

  useEffect(() => {
    if (!anchor) {
      setState({ loading: false, trace: null, related: null, errors: [] });
      return undefined;
    }
    const controller = new AbortController();
    setState({ loading: true, trace: null, related: null, errors: [] });
    Promise.allSettled([
      loadJson(crossCameraTracePath(anchor, { time_zone: timeZone, scene_object_id: sceneObjectId, object_label: sceneObjectId ? objectLabel : "", track_id: trackId }),
        controller.signal, "Cross-camera trace unavailable"),
      loadJson(relatedIncidentsPath(anchor, 24, 16, sceneObjectId ? { sceneObjectId, objectLabel, trackId } : null),
        controller.signal, "Related incidents are unavailable."),
    ]).then(([trace, related]) => {
      if (controller.signal.aborted) return;
      setState({
        loading: false,
        trace: trace.status === "fulfilled" ? trace.value : null,
        related: related.status === "fulfilled" ? related.value : null,
        // One search failing still leaves the other's sightings on the trail.
        errors: trace.status === "rejected" && related.status === "rejected"
          ? ["Sightings elsewhere are unavailable."]
          : [trace, related].filter((result) => result.status === "rejected")
            .map((result) => result.reason?.message || "Part of the trail is unavailable."),
      });
    });
    return () => controller.abort();
  }, [anchor, timeZone, sceneObjectId, objectLabel, trackId]);

  const candidates = useMemo(() => mergeTrailCandidates({
    trace: state.trace, related: state.related, anchorEventId: anchor, incidentEventIds,
  }), [state.trace, state.related, anchor, incidentEventIds]);
  const possible = candidates.filter((entry) => !entry.strong).length;
  const groups = trailGroups({ candidates, frames, startEpoch, endEpoch, showPossible, subject });
  const linked = candidates.length - possible;
  const settled = anchor && !state.loading;

  return <div className="incident-trail">
    {subjects.length ? <div className="incident-trail-subjects" role="group" aria-label="Follow">
      {[{ id: null, name: "Whole incident" }, ...subjects].map((item) => <button type="button" key={item.id ?? "all"}
        className="story-chip action" aria-pressed={(subject?.id ?? null) === item.id}
        onClick={() => { setSubjectId(item.id); setShowPossible(false); }}>{item.name}</button>)}
    </div> : null}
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
    {!frames.length && !state.loading ? <p className="story-muted small">No evidence images are available.</p> : null}
    {!anchor ? <p className="story-muted small">No event is available for matching.</p> : null}
    {settled && !state.errors.length && !linked ? <p className="story-muted small">
      No linked sightings elsewhere in this time window.</p> : null}
    {possible ? <button type="button" className="story-link-button" onClick={() => setShowPossible(!showPossible)}>
      {showPossible ? "Hide" : "Show"} possible connections ({possible})</button> : null}
    {candidates.length ? <p className="incident-detail-hint">Links are leads, not proof of identity.</p> : null}
    {frames.length ? <p className="incident-detail-hint">Frames from expired recordings may be unavailable.</p> : null}
  </div>;
}
