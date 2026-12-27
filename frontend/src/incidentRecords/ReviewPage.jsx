import React, { useCallback, useEffect, useRef, useState } from "react";
import { Bookmark, Check, CircleAlert, RefreshCw } from "lucide-react";
import { clockText } from "../shadowRunView.mjs";
import {
  MARK_TEXT,
  ROLE_TEXT,
  cardFactLine,
  cardTitle,
  flagsText,
  keepSpansText,
  listItems,
  soundsText,
  thinRowText,
} from "../reviewView.mjs";
import { useVisiblePolling } from "../visibilityPolling.mjs";
import { aspectRatio, firstLargePicture, incidentPictures, stepPicture } from "./pictures.mjs";
import { BoxedPicture, ShowBoxesContext, ShowBoxesSwitch, useShowBoxes } from "../shadowRun/BoxedPicture.jsx";
import { boxShapes } from "../shadowRun/boxes.mjs";
import { reviewCall, reviewPictureUrl } from "./reviewApi.js";
import "./review.css";

const POLL_MS = 15_000;

function Notice({ tone = "info", children }) {
  return <div className={`review-notice ${tone}`} role={tone === "bad" ? "alert" : "status"}>{children}</div>;
}

function selectedFromUrl() {
  try {
    return new URLSearchParams(window.location.search).get("incident") || "";
  } catch {
    return "";
  }
}

function setSelectedInUrl(id) {
  try {
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("incident", id); else url.searchParams.delete("incident");
    window.history.replaceState(null, "", url);
  } catch { /* the page works without the URL */ }
}

function Card({ row, timeZone, onOpen, selected }) {
  return (
    <button type="button" className={`review-card${selected ? " selected" : ""}${row.mark ? ` marked-${row.mark}` : ""}`} onClick={() => onOpen(row.id)}>
      <span className="review-cover">
        {row.cover_picture_id ? <BoxedPicture src={reviewPictureUrl(row.cover_picture_id)} alt="" loading="lazy"
          shapes={boxShapes(row.cover?.detections)} /> : <span className="review-noimage">no picture</span>}
      </span>
      <span className="review-card-text">
        <strong>{cardTitle(row)}</strong>
        <span>{cardFactLine(row, timeZone)}</span>
        {row.mark ? <span className="review-mark">{row.mark === "keep" ? <Bookmark size={12} /> : <Check size={12} />} {MARK_TEXT[row.mark]}</span> : null}
      </span>
    </button>
  );
}

function DoneDivider({ doneToT, timeZone, busy, onConfirm }) {
  const [asking, setAsking] = useState(false);
  return (
    <div className="review-done-divider" role="separator">
      <span>Done to here{doneToT ? ` · reviewed to ${clockText(doneToT, timeZone)}` : ""}</span>
      {asking ? (
        <span className="review-confirm">
          Mark every incident until now Done? Kept ones stay Kept.
          <button type="button" className="nav-button" disabled={busy} onClick={() => { setAsking(false); onConfirm(); }}>Mark Done</button>
          <button type="button" className="nav-button" onClick={() => setAsking(false)}>Cancel</button>
        </span>
      ) : <button type="button" className="nav-button" disabled={busy} onClick={() => setAsking(true)}><Check size={14} /> Done to here</button>}
    </div>
  );
}

function LargePicture({ picture, timeZone, onStep }) {
  if (!picture) return null;
  const caption = `${picture.cameraName} · ${ROLE_TEXT[picture.role] || picture.role} · ${clockText(picture.t, timeZone)}`;
  return (
    <figure className="review-large" tabIndex={0} aria-label="Picture (arrow keys: previous and next)"
      onKeyDown={(event) => {
        if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
          event.preventDefault();
          onStep(event.key === "ArrowRight" ? 1 : -1);
        }
      }}>
      {picture.available ? (
        <a href={reviewPictureUrl(picture.id)} target="_blank" rel="noopener noreferrer" title="Open the original">
          <BoxedPicture src={reviewPictureUrl(picture.id)} alt={caption} shapes={boxShapes(picture.detections)} />
        </a>
      ) : <span className="review-large-frame" style={{ aspectRatio: aspectRatio(picture) }}><span className="review-noimage">picture no longer kept</span></span>}
      <figcaption>{caption}</figcaption>
    </figure>
  );
}

function IncidentPanel({ id, timeZone, revision, coverId, onMarked, onClose }) {
  const [state, setState] = useState({ loading: true });
  const [busy, setBusy] = useState(false);
  const [largeId, setLargeId] = useState(null);
  useEffect(() => {
    const controller = new AbortController();
    reviewCall(`/api/incident-records/incidents/${encodeURIComponent(id)}`, { signal: controller.signal })
      .then((body) => setState({ body }))
      .catch((error) => { if (!controller.signal.aborted) setState((current) => (current.body ? { ...current, staleError: error.message } : { error: error.message })); });
    return () => controller.abort();
  }, [id, revision]);
  async function mark(value) {
    setBusy(true);
    try {
      const result = await reviewCall(`/api/incident-records/incidents/${encodeURIComponent(id)}/mark`, { method: "POST", body: { mark: value } });
      setState((current) => ({ ...current, body: { ...current.body, mark: result.mark }, actionError: "" }));
      onMarked();
    } catch (error) {
      setState((current) => ({ ...current, actionError: error.message }));
    } finally {
      setBusy(false);
    }
  }
  if (state.loading && !state.body && !state.error) return <section className="review-panel" aria-busy="true"><p className="muted">Loading the incident…</p></section>;
  if (state.error) return <section className="review-panel"><Notice tone="bad">{state.error}</Notice><button type="button" className="nav-button" onClick={onClose}>Close</button></section>;
  const body = state.body;
  const pictures = incidentPictures(body);
  const large = pictures.find((p) => p.id === largeId) || firstLargePicture(pictures, coverId);
  const step = (delta) => {
    const next = stepPicture(pictures, large?.id, delta);
    if (next) setLargeId(next.id);
  };
  const onArrows = (event) => {
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      step(event.key === "ArrowRight" ? 1 : -1);
    }
  };
  return (
    <section className="review-panel" aria-label="Incident">
      <header className="review-panel-head">
        <h3>{body.movement ? "Movement" : "Incident"} · {clockText(body.start_t, timeZone)}{body.still_going ? " · still going" : ""}</h3>
        <div className="review-actions">
          <button type="button" className={`nav-button${body.mark === "done" ? " active" : ""}`} aria-pressed={body.mark === "done"} disabled={busy}
            onClick={() => mark(body.mark === "done" ? "clear" : "done")}><Check size={14} /> Done</button>
          <button type="button" className={`nav-button${body.mark === "keep" ? " active" : ""}`} aria-pressed={body.mark === "keep"} disabled={busy}
            onClick={() => mark(body.mark === "keep" ? "clear" : "keep")}><Bookmark size={14} /> Keep</button>
          <button type="button" className="nav-button" onClick={onClose}>Close</button>
        </div>
      </header>
      {state.staleError ? <Notice tone="warn">Showing what was last loaded; reconnecting… ({state.staleError})</Notice> : null}
      {state.actionError ? <Notice tone="bad">{state.actionError}</Notice> : null}
      {body.sounds.length ? <p className="muted">{soundsText(body.sounds, timeZone)}</p> : null}
      {pictures.length ? <LargePicture picture={large} timeZone={timeZone} onStep={step} /> : <p className="muted">No pictures.</p>}
      {body.cameras.map((camera) => (
        <div key={camera.camera} className="review-camera">
          <h4>{camera.name}</h4>
          {camera.parts.map((part) => (
            <div key={part.id} className="review-part">
              <p className="review-factline">{clockText(part.start_t, timeZone)}{part.end_t ? `-${clockText(part.end_t, timeZone)}` : " · still going"} · {part.fact_line}</p>
              {Object.keys(part.start_facts).length ? <p className="muted">Started: {Object.entries(part.start_facts).map(([kind, fact]) => `${kind} ${fact}`).join("; ")}</p> : null}
              {Object.keys(part.end_facts).length ? <p className="muted">Ended: {Object.entries(part.end_facts).map(([kind, fact]) => `${kind} ${fact}`).join("; ")}</p> : null}
              {part.flags.length ? <p className="review-flags">{flagsText(part.flags)}</p> : null}
              <div className="review-pictures" role="group" aria-label={`${camera.name} pictures`}>
                {part.pictures.length ? part.pictures.map((picture) => (
                  <button type="button" key={picture.id} className={`review-thumb${large?.id === picture.id ? " selected" : ""}`}
                    aria-pressed={large?.id === picture.id} onClick={() => setLargeId(picture.id)} onKeyDown={onArrows}>
                    {picture.available
                      ? <BoxedPicture src={reviewPictureUrl(picture.id)} alt="" loading="lazy" labels={false} shapes={boxShapes(picture.detections)} />
                      : <span className="review-thumb-frame" style={{ aspectRatio: aspectRatio(picture) }}><span className="review-noimage">picture no longer kept</span></span>}
                    <span className="review-thumb-caption">{ROLE_TEXT[picture.role] || picture.role} · {clockText(picture.t, timeZone)}</span>
                  </button>
                )) : <p className="muted">No pictures.</p>}
              </div>
            </div>
          ))}
        </div>
      ))}
      {body.keep_spans.length ? (
        <div className="review-keep">
          <h4>Keep would hold these recordings (nothing is held yet)</h4>
          <ul>{keepSpansText(body.keep_spans, timeZone).map((line) => <li key={line}>{line}</li>)}</ul>
        </div>
      ) : null}
    </section>
  );
}

export function ReviewPage({ timeZone }) {
  const [showBoxes, setShowBoxes] = useShowBoxes();
  const [state, setState] = useState({ loading: true });
  const [movement, setMovement] = useState(false);
  const [selected, setSelected] = useState(selectedFromUrl);
  const [busy, setBusy] = useState(false);
  const revisionRef = useRef(null);

  const query = useCallback((before) => {
    const params = new URLSearchParams({ limit: "200" });
    if (timeZone) params.set("time_zone", timeZone);
    if (movement) params.set("movement", "true");
    if (before != null) params.set("before", String(before));
    return params.toString();
  }, [timeZone, movement]);

  const load = useCallback(async (signal) => {
    try {
      const body = await reviewCall(`/api/incident-records/list?${query()}`, { signal });
      if (signal?.aborted) return;
      if (revisionRef.current === `${body.revision}|${query()}`) {
        setState((current) => (current.staleError ? { ...current, staleError: "" } : current));
        return;
      }
      revisionRef.current = `${body.revision}|${query()}`;
      setState({ body, rows: body.rows, next: body.next_before });
    } catch (error) {
      if (signal?.aborted) return;
      setState((current) => (current.body && !error.off && !error.forbidden
        ? { ...current, staleError: error.message }
        : { error: error.message, off: error.off, forbidden: error.forbidden, notRunning: error.notRunning }));
    }
  }, [query]);

  useVisiblePolling(load, POLL_MS, true, { restartKey: `${movement}|${timeZone}` });

  async function loadOlder() {
    try {
      const body = await reviewCall(`/api/incident-records/list?${query(state.next)}`);
      setState((current) => ({ ...current, rows: [...current.rows, ...body.rows], next: body.next_before }));
    } catch (error) {
      setState((current) => ({ ...current, actionError: error.message }));
    }
  }

  async function doneToHere() {
    setBusy(true);
    try {
      await reviewCall("/api/incident-records/done-to-here", { method: "POST", body: { t: Date.now() / 1000 } });
      revisionRef.current = null;
      await load();
    } catch (error) {
      setState((current) => ({ ...current, actionError: error.message }));
    } finally {
      setBusy(false);
    }
  }

  function open(id) {
    setSelected(id);
    setSelectedInUrl(id);
  }

  const header = (
    <header className="review-header">
      <h2>Incidents (new)</h2>
    </header>
  );
  if (state.forbidden) return <main className="review-page">{header}<Notice tone="bad"><CircleAlert size={16} /> {state.error}</Notice></main>;
  if (state.off) return <main className="review-page">{header}<Notice>Incident records are off. Turn on <code>incident_records.enabled</code> (with <code>shadow_run.enabled</code>) to use this page.</Notice></main>;
  if (state.notRunning) return <main className="review-page">{header}<Notice tone="warn">{state.error}</Notice></main>;

  const body = state.body;
  const items = body ? listItems(state.rows, { today: body.today }) : [];
  const doneIndex = body?.done_to_t != null ? items.findIndex((item) => item.kind === "row" && item.row.t < body.done_to_t) : -1;
  return (
    <ShowBoxesContext.Provider value={showBoxes}>
    <main className="review-page">
      {header}
      <div className="review-toolbar">
        <label><input type="checkbox" checked={movement} onChange={(event) => { setMovement(event.target.checked); revisionRef.current = null; }} /> Show Movement (something moved, nothing recognised)</label>
        <ShowBoxesSwitch show={showBoxes} onChange={setShowBoxes} />
        <button type="button" className="nav-button" onClick={() => { revisionRef.current = null; void load(); }}><RefreshCw size={14} /> Refresh</button>
      </div>
      {state.error && !body ? <Notice tone="bad">{state.error}</Notice> : null}
      {state.staleError && body ? <Notice tone="warn">Showing the last list loaded; reconnecting… ({state.staleError})</Notice> : null}
      {state.actionError ? <Notice tone="bad">{state.actionError}</Notice> : null}
      {!body ? (state.error ? null : <p className="muted" aria-busy="true">Loading…</p>) : (
        <div className={`review-layout${selected ? " with-panel" : ""}`}>
          <section className="review-list" aria-label="Incidents">
            <h3 className="review-today">Today <span className="review-count">Not done: {body.not_done}</span></h3>
            {doneIndex === -1 ? <DoneDivider doneToT={body.done_to_t} timeZone={timeZone} busy={busy} onConfirm={doneToHere} /> : null}
            {!items.length ? <p className="muted">Nothing yet.</p> : items.map((item, index) => (
              <React.Fragment key={item.key}>
                {index === doneIndex ? <DoneDivider doneToT={body.done_to_t} timeZone={timeZone} busy={busy} onConfirm={doneToHere} /> : null}
                {item.kind === "day" ? (item.label === "Today" ? null : <h3 className="review-day">{item.label}</h3>)
                  : item.row.type === "incident"
                    ? <Card row={item.row} timeZone={timeZone} onOpen={open} selected={selected === item.row.id} />
                    : <p className={`review-thin ${item.row.type}`}>{thinRowText(item.row, timeZone)}</p>}
              </React.Fragment>
            ))}
            {state.next != null ? <button type="button" className="nav-button" onClick={loadOlder}>Older</button> : null}
          </section>
          {selected ? <IncidentPanel key={selected} id={selected} timeZone={timeZone} revision={body.revision}
            coverId={(state.rows || []).find((row) => row.id === selected)?.cover_picture_id ?? null}
            onMarked={() => { revisionRef.current = null; void load(); }} onClose={() => open("")} /> : null}
        </div>
      )}
    </main>
    </ShowBoxesContext.Provider>
  );
}
