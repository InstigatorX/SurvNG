import React, { useEffect, useId, useRef, useState } from "react";
import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { formatTimeOnly } from "../shared/format.js";
import { recordingPreviewUrl } from "../shared/mediaUrls.js";
import { IncidentObjectIcon } from "../shared/evidence.jsx";
import { sceneEstablishmentText, sceneObjectDetection } from "../incidentScene.mjs";
import {
  analysisChips, appearanceJoinNote, canFindSimilar, coverageChips, cropBackgroundStyle, epochOf, objectBestObservation, objectName, objectPath,
  objectSummary, observationSnapshotUrl,
} from "../incidentStory.mjs";
import { SlidingPanel } from "./IncidentSections.jsx";
import { VisualSimilarIncidents } from "./IncidentCard.jsx";
import { IncidentAnalysisStatus } from "./IncidentAnalysisStatus.jsx";

function ObjectThumb({ object }) {
  const observation = objectBestObservation(object);
  const still = appUrl(observationSnapshotUrl(observation));
  const epoch = epochOf(observation?.captured_at);
  const previews = observation?.camera_id && Number.isFinite(epoch)
    ? ["main", "live"].map((source) => recordingPreviewUrl(encodeURIComponent(observation.camera_id), epoch, source, { width: 320, exact: true }))
    : [];
  const urls = [still, ...previews].filter(Boolean);
  const key = urls.join("\n");
  const [error, setError] = useState(null);
  const index = error?.key === key ? error.index : 0;
  const src = urls[index];
  const tall = object.kind === "person";
  const crop = src && src === still ? cropBackgroundStyle(observation, tall ? 36 / 42 : 36 / 34) : null;
  let style;
  if (crop) {
    const [width, height] = crop.backgroundSize.split(" ").map(parseFloat);
    const [x, y] = crop.backgroundPosition.split(" ").map(parseFloat);
    style = { width: `${width}%`, height: `${height}%`, left: `${(100 - width) * x / 100}%`, top: `${(100 - height) * y / 100}%` };
  }
  return <span className={`story-thumb${tall ? " tall" : ""}`} aria-hidden="true">
    {src ? <img key={src} src={src} alt="" loading="lazy" style={style} onError={() => setError({ key, index: index + 1 })} /> : null}
  </span>;
}

function ObjectClassTags({ object }) {
  const classes = Array.isArray(object.classifications) ? object.classifications : [];
  return classes.map((item) => {
    const automatic = item.status !== "confirmed";
    return <React.Fragment key={item.value}> <span className="story-class-tag"
      title={`${item.classifier_name}: ${item.label}${automatic ? " (automatic, not confirmed)" : " (confirmed)"}`}>
      {item.label}{automatic ? " · automatic" : ""}</span></React.Fragment>;
  });
}

export function ObjectCards({ objects, selectedId, cameraName, timeZone, identities, objectNames = null, onSelect, renderDetails }) {
  const listId = useId();
  return <div className="story-cards">
    {objects.map((object) => {
      const selected = String(object.id) === String(selectedId);
      const dimmed = selectedId != null && !selected;
      const detailId = `${listId}-${object.id}`;
      // Prefer a name bound to this track, then any unambiguous incident name.
      const bound = objectNames?.[object.id];
      const cardIdentities = bound?.length ? bound.map((name) => ({ name })) : bound ? (identities || []) : identities;
      return <div className="story-sighting" key={object.id}>
        <button type="button" className={`story-card ${object.kind}${selected ? " selected" : ""}${dimmed ? " dimmed" : ""}`}
          aria-pressed={selected} aria-expanded={selected} aria-controls={detailId} onClick={() => onSelect(selected ? null : object.id)}>
          <ObjectThumb object={object} />
          <span className="story-card-body">
            <span className="story-card-title">{objectName(object)}{object.kind === "uncertain" ? <> <span className="story-uncertain-tag">uncertain</span></> : null}<ObjectClassTags object={object} /></span>
            <span className="story-card-summary">{objectSummary(object, { cameraName, timeZone, identities: cardIdentities })}</span>
          </span>
        </button>
        <SlidingPanel id={detailId} open={selected} className="story-sighting-panel">{renderDetails(object)}</SlidingPanel>
      </div>;
    })}
  </div>;
}

export function ObservedObjectsPanel({ children, incident, detections, cameraName, hidden = false, onAnalysisDetail = null, onAnalysis = null }) {
  const establishment = sceneEstablishmentText(incident?.establishment);
  const reviewable = establishment && establishment.status !== "established";
  // The analysis status says what each view is doing; the stored coverage is
  // the fallback until it answers, or where it is not offered.
  const [analysis, setAnalysis] = useState(null);
  const [starting, setStarting] = useState(false);
  const [startNote, setStartNote] = useState("");
  const analysisControl = useRef(null);
  const chipsRef = useRef(null);
  const coverage = analysis?.episodes ? analysisChips(analysis, cameraName) : coverageChips(incident, cameraName);
  const startable = coverage.filter((chip) => chip.start).length;
  const startingRef = useRef(false);
  // The note only stands while something is still waiting to be started.
  const showStartNote = startNote && analysis?.episodes?.some((episode) => episode.can_start);
  // One request covers every view of this incident that can be started.
  const restoreFocusRef = useRef(false);
  async function startAnalysis() {
    if (startingRef.current) return;
    startingRef.current = true;
    // Disabling the pressed button drops keyboard focus to the page; remember to give it back.
    restoreFocusRef.current = Boolean(chipsRef.current?.contains(document.activeElement));
    setStarting(true);
    setStartNote("");
    try {
      const answer = await analysisControl.current?.startUnanalyzed();
      if (answer?.episodes?.some((episode) => episode.can_start)) setStartNote("Some views could not be started just now. Try again shortly.");
    } finally {
      startingRef.current = false;
      setStarting(false);
    }
  }
  // The replay's Tracks control starts the same request and shows its status.
  const startRef = useRef(startAnalysis);
  startRef.current = startAnalysis;
  const reportRef = useRef(onAnalysis);
  reportRef.current = onAnalysis;
  useEffect(() => { reportRef.current?.({ state: analysis, start: () => startRef.current() }); }, [analysis]);
  useEffect(() => () => { reportRef.current?.(null); }, []);
  // Once the row has been drawn again: back to a button that is still there,
  // or to the row. The answer reaches the chips a moment after the request
  // ends and can remove the button just focused, so this holds for a short
  // while. Only if focus was in the row when pressed and has gone nowhere
  // since, and without scrolling the page.
  const restoreUntilRef = useRef(0);
  useEffect(() => {
    if (starting) return;
    if (restoreFocusRef.current) { restoreFocusRef.current = false; restoreUntilRef.current = Date.now() + 1500; }
    if (Date.now() > restoreUntilRef.current) return;
    const row = chipsRef.current;
    if (!row || (document.activeElement !== document.body && !row.contains(document.activeElement))) { restoreUntilRef.current = 0; return; }
    (row.querySelector("button.story-chip.action:not(:disabled)") || row).focus({ preventScroll: true });
  }, [starting, startable]);
  const hasGaps = incident?.coverage?.gaps?.length || incident?.episodes?.some((episode) => episode.coverage?.gaps?.length);
  return <div className="story-context" hidden={hidden}>
    <section className="story-context-section" aria-label="Observed objects">
      <h2 className="story-context-heading">Observed objects</h2>
      {detections.length ? <table className="story-object-scores">
        <thead><tr><th scope="col">Object</th><th scope="col" title="Detector confidence in this frame">Confidence</th></tr></thead>
        <tbody>{detections.map((object, index) => {
          const { confidence } = sceneObjectDetection(object);
          return <tr key={object.id ?? index}><th scope="row"><span className="story-frame-object-label"><IncidentObjectIcon label={object.label} size={16} />{objectName(object)}</span></th>
            <td>{confidence === null ? "Unavailable" : `${Math.round(confidence * 100)}%`}</td></tr>;
        })}</tbody>
      </table> : <p>No object detections for this frame.</p>}
    </section>
    {children}
    {reviewable ? <h3>{establishment.title}</h3> : null}
    {hasGaps || coverage.length ? <div className="story-chips" ref={chipsRef} tabIndex={-1} role="group" aria-label="Recording analysis">
      {coverage.map((chip) => chip.start
        ? <button key={chip.text} type="button" className={`story-chip action ${chip.tone}`} disabled={starting} onClick={() => void startAnalysis()}
          title={startable > 1 ? "Analyze every view of this incident that has not been analyzed" : "Analyze this view's recording"}
          aria-label={`${chip.text}. ${startable > 1 ? "Analyze all" : "Analyze"}`}>{chip.text}{starting ? <span className="story-chip-action">Starting…</span> : null}</button>
        : <span key={chip.text} className={`story-chip ${chip.tone}`}>{chip.text}</span>)}
      {hasGaps && !coverage.length ? <span className="story-chip warn">Recording analysis has gaps</span> : null}
    </div> : null}
    {showStartNote ? <p role="status" className="story-muted small">{startNote}</p> : null}
    {reviewable ? <a className="story-link" href={appUrl("/observations")}>Review observations</a> : null}
    {/* Opening an incident starts nothing: the chip above is the way to ask for analysis. */}
    <IncidentAnalysisStatus hideComplete errorsOnly autoStart={false} startButton={false} key={incident.incident_id || incident.id} incidentId={incident.incident_id || incident.id} onState={setAnalysis} controlRef={analysisControl} onDetail={onAnalysisDetail} />
  </div>;
}

// ``similarRequest`` ({ objectId, key }) opens Find similar for that object:
// a click on its box in the picture asks for it.
export function PathPanel({ object, cameraName, timeZone, activeCameraId, canCorrect, onCorrect, onOpenEvent, onSetPriority = null, similarRequest = null }) {
  const [similar, setSimilar] = useState(false);
  useEffect(() => setSimilar(false), [object.id]);
  const searchable = canFindSimilar(object);
  useEffect(() => {
    if (searchable && similarRequest && String(similarRequest.objectId) === String(object.id)) setSimilar(true);
  }, [similarRequest?.key, object.id]);
  const steps = objectPath(object, cameraName);
  const activeIndex = Math.max(0, steps.findIndex((step) => step.cameraId === activeCameraId));
  const title = `${objectName(object)} ${steps.length > 1 ? "· path across cameras" : "sighting"}`;
  const stepTime = (step) => `${formatTimeOnly(step.start, timeZone)}${step.end > step.start ? ` – ${formatTimeOnly(step.end, timeZone)}` : ""}${step.zones.length ? ` · ${step.zones.join(", ")} zone` : ""}`;
  return <section className="story-context" aria-label={title}>
    <h2>{title}</h2>
    {searchable || canCorrect ? <div className="story-actions">
      {searchable ? <button type="button" aria-pressed={similar} onClick={() => setSimilar((current) => !current)}>Find similar</button> : null}
      {onSetPriority && <button type="button" onClick={onSetPriority}>Set priority for similar activity</button>}
      {canCorrect ? <button type="button" data-correct onClick={onCorrect}>Correct this object</button> : null}
    </div> : null}
    {steps.length === 1 ? <p className="story-single-step">{steps[0].camera} · {stepTime(steps[0])}</p> : null}
    {steps.length > 1 ? <ol className="story-path">
      {steps.map((step, index) => <li key={`${step.cameraId}-${index}`} className={index === activeIndex ? "active" : ""} aria-current={index === activeIndex ? "step" : undefined}>
        <div className="story-step"><span className="story-step-number">{step.number}</span>
          <span className="story-step-text"><strong>{step.camera}</strong><small>{stepTime(step)}</small></span></div>
        {step.note ? <p className="story-step-note">{step.note}</p> : null}
      </li>)}
    </ol> : null}
    {appearanceJoinNote(object) ? <p className="story-muted small" title="Tracking lost this one and started a new ID. ReID judged the new ID to look the same, so this incident shows them as one. Correcting this object shows the two parts separately again.">{appearanceJoinNote(object)}</p> : null}
    {similar ? <VisualSimilarIncidents active anchorEventId={Number(object.source_event_id)} objectIndex={object.object_index} objectLabel={object.label}
      trackId={objectBestObservation(object)?.track_id ?? null} anchorAt={object.first_seen_at || objectBestObservation(object)?.captured_at || null}
      cameraNameById={{ get: cameraName }} timeZone={timeZone}
      onSelect={(row) => onOpenEvent?.(row?.id ?? row?.event_id)} onClear={() => setSimilar(false)} /> : null}
  </section>;
}

// Enabled classifiers, fetched once per page for the tagging rows.
let classifierRequest = null;
function useObjectClassifiers(enabled) {
  const [classifiers, setClassifiers] = useState([]);
  useEffect(() => {
    if (!enabled) return undefined;
    let live = true;
    if (!classifierRequest) {
      classifierRequest = fetch("/api/object-classifiers").then((response) => (response.ok ? response.json() : { classifiers: [] }))
        .catch(() => ({ classifiers: [] })).finally(() => { setTimeout(() => { classifierRequest = null; }, 60_000); });
    }
    classifierRequest.then((body) => { if (live) setClassifiers(Array.isArray(body?.classifiers) ? body.classifiers : []); });
    return () => { live = false; };
  }, [enabled]);
  return classifiers;
}

export function CorrectPanel({ incident, object, objects, cameraName, timeZone, canCorrect, onCorrected, onDone }) {
  const [mode, setMode] = useState("");
  const [label, setLabel] = useState(object.label || "");
  const [other, setOther] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // Reset only when another object is chosen; a saved correction changes
  // this object's label and must keep its confirmation visible.
  useEffect(() => { setMode(""); setLabel(object.label || ""); setOther(""); setError(""); setNotice(""); }, [object.id]);
  const classifiers = useObjectClassifiers(canCorrect);
  const cameras = [...new Set(object.intervals.map((interval) => cameraName(interval.camera_id)))];
  const count = object.observation_count || object.observations?.length || 0;
  const others = objects.filter((item) => item.id !== object.id);
  async function submit(body, done, keepId = null, request = null) {
    setBusy(true); setError(""); setNotice("");
    try {
      const response = await (request ? request() : fetch(`/api/incidents/${encodeURIComponent(incident.incident_id)}/corrections`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: incident.revision, ...body }),
      }));
      if (response.status === 409) throw new Error("This incident changed. Its latest evidence is loading; review it and try again.");
      if (!response.ok && request) {
        // A tag is refused for many reasons (no Smart Search pictures yet, Smart
        // Search not loaded, a classifier for another label or one since removed):
        // say the server's, as the Classifier page does.
        const payload = await response.json().catch(() => ({}));
        throw new Error(`This object cannot be tagged: ${apiErrorDetail(payload, "the server refused the tag")}.`);
      }
      if (!response.ok) throw new Error("Could not save the correction. The evidence has not been changed.");
      const detail = await response.json();
      setMode(""); setNotice(done);
      onCorrected?.(detail, keepId);
    } catch (failure) { setError(failure.message); }
    finally { setBusy(false); }
  }
  const correctable = canCorrect && incident?.incident_id && Number.isFinite(Number(incident?.revision)) && !String(object.id).startsWith("historical-");
  const classPath = `/api/incidents/${encodeURIComponent(incident?.incident_id)}/objects/${encodeURIComponent(object.id)}/class`;
  const tagClass = (classifier, classKey, done) => submit(null, done, null, () => fetch(classPath, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ classifier: classifier.key, class: classKey, expected_revision: incident.revision }),
  }));
  const clearClass = (classifier) => submit(null, `${classifier.name} tag removed.`, null, () => fetch(
    `${classPath}?${new URLSearchParams({ classifier: classifier.key, expected_revision: String(incident.revision) })}`, { method: "DELETE" }));
  const objectLabel = String(object.label || "").toLowerCase();
  const applicable = classifiers.filter((classifier) => classifier.enabled && classifier.labels.includes(objectLabel));
  return <section className={`story-context story-correction${object.kind === "uncertain" ? " uncertain" : ""}`} aria-label="Correct this object">
    <h2>Correct this object</h2>
    <p>{count === 1 ? "One supporting image" : `${count} supporting images`} from {cameras.join(", ") || "this incident"}.{object.kind === "uncertain" ? " Detector confidence is low, so the label is shown as uncertain." : ""}</p>
    {correctable ? <>
      <div className="story-actions">
        {object.kind === "uncertain" ? <button type="button" className="confirm" disabled={busy} onClick={() => submit({ operation: "label", object_id: object.id, label: object.label }, "Label confirmed.")}>Yes, a {String(object.label || "object").replaceAll("_", " ")}</button> : null}
        <button type="button" aria-expanded={mode === "label"} onClick={() => setMode(mode === "label" ? "" : "label")}>Change label</button>
        {others.length ? <button type="button" aria-expanded={mode === "associate"} onClick={() => setMode(mode === "associate" ? "" : "associate")}>Same as another object</button> : null}
      </div>
      {applicable.map((classifier) => {
        const current = (object.classifications || []).find((item) => item.classifier === classifier.key);
        return <div key={classifier.key} className="story-class-row" role="group" aria-label={classifier.name}>
          <span className="story-muted small">{classifier.name}{current ? `: ${current.label}${current.status === "confirmed" ? "" : " (automatic)"}` : ""}</span>
          <div className="story-actions">
            {classifier.classes.filter((item) => !item.archived).map((item) => <button key={item.key} type="button" disabled={busy}
              aria-pressed={current?.class === item.key && current?.status === "confirmed"}
              onClick={() => void tagClass(classifier, item.key, `Tagged ${item.label}.`)}>{item.label}</button>)}
            <button type="button" disabled={busy} onClick={() => void tagClass(classifier, null, `Tagged as not any of these.`)}>Not any of these</button>
            <button type="button" className="story-link-button" disabled={busy} onClick={() => void clearClass(classifier)}>Clear tag</button>
          </div>
        </div>;
      })}
      {mode === "label" ? <form className="story-correct-form" onSubmit={(event) => { event.preventDefault(); if (label.trim()) void submit({ operation: "label", object_id: object.id, label: label.trim() }, "Label corrected."); }}>
        <label>New label<input value={label} maxLength={100} onChange={(event) => setLabel(event.target.value)} required /></label>
        <button type="submit" disabled={busy}>{busy ? "Saving…" : "Save label"}</button>
      </form> : null}
      {mode === "associate" ? <form className="story-correct-form" onSubmit={(event) => { event.preventDefault(); if (other) void submit({ operation: "associate", object_ids: [other, object.id] }, "Objects associated.", other); }}>
        <label>Same object as<select value={other} onChange={(event) => setOther(event.target.value)} required>
          <option value="">Choose an object</option>
          {others.map((item) => <option key={item.id} value={item.id}>{objectName(item)} · {formatTimeOnly(item.intervals[0]?.start, timeZone)}</option>)}
        </select></label>
        <button type="submit" disabled={busy}>{busy ? "Saving…" : "Associate"}</button>
      </form> : null}
    </> : <p className="story-muted">{canCorrect ? "This historical record cannot be corrected here." : "Only an administrator can correct objects."}</p>}
    {error ? <p role="alert" className="story-error">{error}</p> : null}
    {notice ? <p role="status" className="story-muted">{notice}</p> : null}
    <span className="story-muted small">Corrections keep the original observations and old incident links.</span>
    {onDone ? <button type="button" className="story-link-button" onClick={onDone}>Back to path</button> : null}
  </section>;
}
