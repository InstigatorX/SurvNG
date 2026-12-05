import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { Ban, Check, CircleAlert, CircleCheck, EyeOff, PlayCircle, ListChecks, LoaderCircle, ScanSearch, Search, Tag, X } from "lucide-react";
import { appUrl, fetch } from "../shared/api.js";
import { formatDateTime, formatTimeOnly } from "../shared/format.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { useRuntimeState } from "../shared/runtimeState.jsx";
import { useIncidentDetails } from "../shared/polling.js";
import { EventOverlay } from "../shared/evidence.jsx";
import {
  IGNORED, addProgressSample, classifierSections, visitErrors, defaultSelection, hitObservationIds, nextStatusPoll, notLabel, progressChips, remainingSeconds,
  selectedObjectIds, trainingStatusLine, visitState, withoutTagged,
} from "../classifierPage.mjs";

const PAGE_SIZE = 24;
const MAX_PAGE = 100; // the API's largest page
const SEARCH_LIMIT = 200; // the server caps it at Smart Search's result limit
const BULK_LIMIT = 100; // objects per tag request
const NOT_ANY = ""; // class key of "Not any of these"
const TABS = [
  ["review", "To review", ListChecks],
  ["search", "Search", ScanSearch],
  ["tagged", "Tagged", Tag],
];

async function call(path, { method = "GET", body } = {}) {
  const response = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const payload = await response.json().catch(() => ({}));
  // Only a missing role ("requires admin scope") means "not an administrator"; any
  // other 403 (an expired CSRF token, for example) keeps the server's own reason.
  if (response.status === 401 || (response.status === 403 && /^requires .* scope$/.test(String(payload?.detail || "")))) {
    throw Object.assign(new Error("Only administrators can train classifiers."), { forbidden: true });
  }
  if (!response.ok) throw new Error(apiErrorDetail(payload, "The request failed."));
  return payload;
}

// Opens an incident in the same preview overlay as Live and the Incidents gallery.
const OpenIncidentContext = createContext(null);

/** A plain click previews in the overlay; a modified or middle click still opens the page. */
function previewClick(event, open) {
  if (!open || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  open();
}

function cropUrl(observationId) {
  return appUrl(`/api/object-classifiers/crops/${encodeURIComponent(observationId)}`);
}

function useCameraName() {
  const cameras = useRuntimeState()?.cameras;
  return useMemo(() => {
    const names = new Map((cameras || []).map((camera) => [camera.id, camera.name || camera.id]));
    return (id) => names.get(id) || id;
  }, [cameras]);
}

/** Tags (or ignores, with path "ignored") in chunks the API accepts; one result for all of them. */
async function tagObjects(classifierKey, objectIds, body, path = "tags") {
  const result = { tagged: [], failed: [], classifier: null };
  for (let start = 0; start < objectIds.length; start += BULK_LIMIT) {
    const part = await call(`/api/object-classifiers/${encodeURIComponent(classifierKey)}/${path}`, {
      method: "POST", body: { ...body, objects: objectIds.slice(start, start + BULK_LIMIT) },
    });
    result.tagged.push(...part.tagged);
    result.failed.push(...part.failed);
    result.classifier = part.classifier;
  }
  return result;
}

const tagBody = (classKey) => ({ class: classKey === NOT_ANY ? null : classKey });

// Progress strip ------------------------------------------------------------

function ProgressStrip({ classifier, named, activeKey, onFind, onShowTagged }) {
  return <ol className="classifier-progress" aria-label="Training progress">
    {progressChips(classifier, named).map((chip) => <li key={chip.key || "none"} className={`${chip.learned ? "learned" : ""}${chip.key === activeKey ? " active" : ""}`}>
      <button type="button" className="classifier-progress-main" onClick={() => onShowTagged(chip.key)} title={chip.key === IGNORED ? "Show the visits you ignored" : "Show the visits tagged with this"}>
        <strong>{chip.learned ? <Check size={14} aria-hidden="true" /> : null}{chip.label}</strong>
        <small>{chip.text}</small>
        {chip.named ? <small>{chip.named}</small> : null}
      </button>
      {chip.prompt ? <button type="button" className="link-button" onClick={() => onFind(chip)}><Search size={12} />Find more</button> : null}
    </li>)}
  </ol>;
}

const HIDDEN_POLL_MS = 60000; // a background tab checks less often

/**
 * Polls the classifier's training status: countdown to the retrain, re-walk
 * progress (with an estimate from its recent pace) and objects named per class.
 * ``poke`` checks at once (after a tag); ``onTrained`` runs when a retrain lands.
 */
function useTrainingStatus(classifierKey, onTrained) {
  const [status, setStatus] = useState(null);
  const [secondsLeft, setSecondsLeft] = useState(null);
  const [error, setError] = useState("");
  const pokeRef = useRef(() => {});
  const trainedRef = useRef(onTrained);
  trainedRef.current = onTrained;
  useEffect(() => {
    setStatus(null);
    setSecondsLeft(null);
    setError("");
    if (!classifierKey) return undefined;
    let cancelled = false;
    let timer = null;
    let samples = [];
    let trainedAt;
    const poll = async () => {
      clearTimeout(timer);
      let next = 15000;
      try {
        const body = await call(`/api/object-classifiers/${encodeURIComponent(classifierKey)}/status`);
        if (cancelled) return;
        samples = body.scoring && !body.scoring.done ? addProgressSample(samples, Number(body.scoring.fraction), Date.now()) : [];
        if (trainedAt !== undefined && body.trained_at !== trainedAt) trainedRef.current?.();
        trainedAt = body.trained_at;
        setStatus(body);
        setSecondsLeft(remainingSeconds(samples));
        setError("");
        next = nextStatusPoll(body);
      } catch (reason) {
        if (cancelled) return;
        setError(reason.message || "Could not check training status.");
      }
      if (typeof document !== "undefined" && document.hidden) next = Math.max(next, HIDDEN_POLL_MS);
      if (!cancelled) timer = setTimeout(poll, next);
    };
    pokeRef.current = () => { if (!cancelled) void poll(); };
    void poll();
    return () => { cancelled = true; clearTimeout(timer); pokeRef.current = () => {}; };
  }, [classifierKey]);
  const poke = useCallback(() => pokeRef.current(), []);
  return { status, secondsLeft, error, poke };
}

function TrainingStatus({ training, timeZone }) {
  const timeText = (value) => {
    const age = Date.now() - new Date(value).getTime();
    return Number.isFinite(age) && age < 20 * 3600 * 1000 ? formatTimeOnly(value, timeZone) : formatDateTime(value, timeZone);
  };
  const line = trainingStatusLine(training.status, { secondsLeft: training.secondsLeft, timeText });
  if (training.error && !line) return <p className="classifier-status warn" role="status"><CircleAlert size={14} /> Could not check training status: {training.error}</p>;
  if (!line) return <p className="classifier-status" role="status"><LoaderCircle size={14} className="spinning" /> Checking training status…</p>;
  const Icon = line.kind === "busy" ? LoaderCircle : line.kind === "done" ? CircleCheck : CircleAlert;
  return <p className={`classifier-status ${line.kind}`} role="status" aria-live="polite">
    <Icon size={14} className={line.kind === "busy" ? "spinning" : undefined} aria-hidden="true" /> {line.text}
    {training.error ? <span className="classifier-status-stale"> (last checked before an error)</span> : null}
  </p>;
}

// Cards ---------------------------------------------------------------------

/** The remaining classes as one menu; choosing one tags at once. */
function OtherMenu({ classes, exclude, busy, onTag, label = "Other…" }) {
  return <select className="classifier-other" value="" disabled={busy} aria-label="Tag as another class"
    onChange={(event) => { if (event.target.value) onTag(event.target.value); }}>
    <option value="">{label}</option>
    {classes.filter((item) => item.key !== exclude).map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
  </select>;
}

function VisitCard({ visit, classifier, classes, cameraName, timeZone, selected, onToggle, busy, onTag, onIgnore, onClear, clearLabel, error }) {
  const state = visitState(visit, classes, classifier);
  const guess = state.guess ? classes.find((item) => item.key === state.guess) : null;
  const openIncident = useContext(OpenIncidentContext);
  const href = appUrl(`/incidents/${encodeURIComponent(visit.incident_id)}`);
  const open = openIncident ? () => openIncident(visit.incident_id) : null;
  return <article className={`classifier-visit${selected ? " selected" : ""}`}>
    <header>
      <label className="classifier-select">
        <input type="checkbox" checked={selected} onChange={onToggle} aria-label="Select this visit" />
      </label>
      {state.text ? <span className={`classifier-state ${state.kind}`}>{state.text}</span> : null}
      <a className="classifier-incident" href={href} onClick={(event) => previewClick(event, open)}
        aria-label="Preview the incident" title="Preview the incident (Ctrl-click opens its page)"><PlayCircle size={15} /></a>
    </header>
    {visit.objects.map((item) => <a className="classifier-crops" key={item.object_id} href={href} onClick={(event) => previewClick(event, open)}
      aria-label="Preview the incident">
      {item.crops.map((crop) => <img key={crop.observation_id} src={cropUrl(crop.observation_id)} alt="" loading="lazy" />)}
    </a>)}
    <small>{visit.camera_ids.map(cameraName).join(", ")} · {formatDateTime(visit.start_epoch, timeZone)}</small>
    {onTag ? <div className="classifier-answers">
      {guess ? <button type="button" className="primary" disabled={busy} onClick={() => onTag(guess.key)}><Check size={14} />{guess.label}</button> : null}
      <OtherMenu classes={classes} exclude={guess?.key} busy={busy} onTag={onTag} label={guess ? "Other…" : "Tag as…"} />
      <button type="button" disabled={busy} onClick={() => onTag(NOT_ANY)}><Ban size={14} />{notLabel(classifier)}</button>
      {onIgnore ? <button type="button" disabled={busy} onClick={onIgnore} title="Can't tell: leave it out of the queue and out of training"><EyeOff size={14} />Ignore</button> : null}
    </div> : null}
    {onClear ? <button type="button" className="link-button" disabled={busy} onClick={onClear}><X size={14} />{clearLabel}</button> : null}
    {error ? <p className="classifier-card-error" role="alert"><CircleAlert size={14} /> {error}</p> : null}
  </article>;
}

function BulkBar({ count, classifier, classes, defaultClass, busy, onTag, onIgnore, onClear, clearLabel, onAll, onNone }) {
  const [classKey, setClassKey] = useState(defaultClass || classes[0]?.key || "");
  useEffect(() => { if (defaultClass) setClassKey(defaultClass); }, [defaultClass]);
  return <div className="classifier-bulk" role="toolbar" aria-label="Selected visits">
    <strong>{count} selected</strong>
    <button type="button" className="link-button" disabled={busy} onClick={onAll}>Select all</button>
    <button type="button" className="link-button" disabled={busy} onClick={onNone}>Clear selection</button>
    <span className="classifier-bulk-actions">
      {onTag ? <>
        <label>Tag as <select value={classKey} disabled={busy} onChange={(event) => setClassKey(event.target.value)}>
          {classes.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
        </select></label>
        <button type="button" className="primary" disabled={busy || !classKey} onClick={() => onTag(classKey)}><Tag size={14} />Tag {count}</button>
        <button type="button" disabled={busy} onClick={() => onTag(NOT_ANY)}><Ban size={14} />{notLabel(classifier)}</button>
        {onIgnore ? <button type="button" disabled={busy} onClick={onIgnore}><EyeOff size={14} />Ignore {count}</button> : null}
      </> : null}
      {onClear ? <button type="button" disabled={busy} onClick={onClear}><X size={14} />{clearLabel(count)}</button> : null}
    </span>
    {busy ? <LoaderCircle size={16} className="spinning" aria-label="Working" /> : null}
  </div>;
}

/** Visit cards with ticks; the bulk bar shows once something is ticked. */
function VisitGrid({ classifier, classes, visits, cameraName, timeZone, initialSelection, defaultClass, onTagged, mode = "tag", empty }) {
  const [selected, setSelected] = useState(() => new Set());
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState("");
  // Why a card's last tag failed, by incident: shown on the card, where the click was.
  const [cardErrors, setCardErrors] = useState(() => new Map());
  // A reload keeps what is still listed (scrolling adds pages); a search starts from its own selection.
  useEffect(() => {
    setSelected((current) => {
      if (initialSelection) return initialSelection(visits);
      const listed = new Set(visits.map((visit) => visit.incident_id));
      return new Set([...current].filter((id) => listed.has(id)));
    });
  }, [visits, initialSelection]);

  async function run(objectIds, body, key, path = "tags") {
    setBusy(key);
    const bulk = key === "bulk";
    const touched = bulk ? visits.filter((visit) => visit.objects.some((item) => objectIds.includes(item.object_id))) : visits.filter((visit) => visit.incident_id === key);
    try {
      const result = await tagObjects(classifier.key, objectIds, body, path);
      setCardErrors((current) => visitErrors(current, touched, result.failed));
      setError(bulk && result.failed.length ? `${result.failed.length} could not be tagged: ${result.failed[0].detail}` : "");
      await onTagged(result);
    } catch (reason) {
      if (bulk) setError(reason.message);
      else setCardErrors((current) => new Map(current).set(key, reason.message));
    } finally {
      setBusy(null);
    }
  }
  // "clear" removes tags; "ignored" lists ignored visits, and clearing stops ignoring them.
  const clear = (objectIds, key) => (mode === "ignored" ? run(objectIds, { ignored: false }, key, "ignored") : run(objectIds, { clear: true }, key));
  if (!visits.length) return <p className="settings-help">{empty}</p>;
  const chosen = selectedObjectIds(visits, selected);
  const count = visits.filter((visit) => selected.has(visit.incident_id)).length;
  return <>
    {count ? <BulkBar count={count} classifier={classifier} classes={classes} defaultClass={defaultClass} busy={busy === "bulk"}
      onAll={() => setSelected(new Set(visits.map((visit) => visit.incident_id)))} onNone={() => setSelected(new Set())}
      onTag={mode === "tag" ? (classKey) => run(chosen, tagBody(classKey), "bulk") : null}
      onIgnore={mode === "tag" ? () => run(chosen, { ignored: true }, "bulk", "ignored") : null}
      onClear={mode === "tag" ? null : () => clear(chosen, "bulk")}
      clearLabel={(n) => (mode === "ignored" ? `Stop ignoring ${n}` : `Remove ${n} ${n === 1 ? "tag" : "tags"}`)} /> : null}
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    <div className="classifier-grid">
      {visits.map((visit) => {
        const objects = visit.objects.map((item) => item.object_id);
        return <VisitCard key={visit.incident_id} visit={visit} classifier={classifier} classes={classes} cameraName={cameraName} timeZone={timeZone}
          selected={selected.has(visit.incident_id)} busy={Boolean(busy)}
          onToggle={() => setSelected((current) => {
            const next = new Set(current);
            if (next.has(visit.incident_id)) next.delete(visit.incident_id); else next.add(visit.incident_id);
            return next;
          })}
          onTag={mode === "tag" ? (classKey) => run(objects, tagBody(classKey), visit.incident_id) : null}
          onIgnore={mode === "tag" ? () => run(objects, { ignored: true }, visit.incident_id, "ignored") : null}
          onClear={mode === "tag" ? null : () => clear(objects, visit.incident_id)}
          clearLabel={mode === "ignored" ? "Stop ignoring" : "Remove tag"}
          error={cardErrors.get(visit.incident_id) || ""} />;
      })}
    </div>
  </>;
}

/** A paged listing that loads more as its end scrolls into view. */
function usePagedListing(path) {
  const [listing, setListing] = useState(null);
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [error, setError] = useState("");
  const sentinel = useRef(null);
  const load = useCallback(async () => {
    try {
      setListing(await call(`${path}${path.includes("?") ? "&" : "?"}limit=${limit}`));
      setError("");
    } catch (reason) {
      setError(reason.message);
    }
  }, [path, limit]);
  useEffect(() => { void load(); }, [load]);
  // Re-observed after every response, so a page that added no cards still asks for the next.
  useEffect(() => {
    const element = sentinel.current;
    if (!element || !listing?.has_more || limit >= MAX_PAGE) return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setLimit((current) => Math.min(MAX_PAGE, current + PAGE_SIZE));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [listing, limit]);
  const more = listing?.has_more && limit < MAX_PAGE ? <div ref={sentinel} className="people-more">Loading more…</div> : null;
  return { listing, setListing, load, error, more };
}

// Tabs ----------------------------------------------------------------------

function ReviewTab({ classifier, classes, cameraName, timeZone, onChanged }) {
  const { listing, setListing, load, error, more } = usePagedListing(`/api/object-classifiers/${encodeURIComponent(classifier.key)}/review`);
  async function tagged(result) {
    // The tagged cards go at once; the reload brings in the next ones.
    setListing((current) => ({ ...current, visits: withoutTagged(current.visits, result.tagged) }));
    onChanged(result.classifier);
    await load();
  }
  return <section>
    <p className="settings-help">Vehicles the classifier almost named, surest first. Confirm its guess, pick another class, or say it is {notLabel(classifier).toLowerCase()}. Can't tell? <strong>Ignore</strong> leaves it out of the queue without teaching anything. Tick several cards to tag them together.</p>
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {listing ? <>
      {listing.total ? <p className="settings-help">{listing.total} to review.</p> : null}
      <VisitGrid classifier={classifier} classes={classes} visits={listing.visits} cameraName={cameraName} timeZone={timeZone}
        onTagged={tagged} empty="Nothing to review right now. Use “Find more” above to look for examples instead." />
    </> : <p className="settings-help">Loading…</p>}
    {more}
  </section>;
}

function SearchTab({ classifier, classes, cameraName, timeZone, onChanged, request }) {
  const [query, setQuery] = useState(request?.query || "");
  const [classKey, setClassKey] = useState(request?.classKey || "");
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const search = useCallback(async (text) => {
    const value = text.trim();
    if (!value) return;
    setBusy(true);
    try {
      const found = await call("/api/semantic-search", {
        method: "POST", body: { query: value, object_labels: classifier.labels, limit: SEARCH_LIMIT },
      });
      const ids = hitObservationIds(found.results, classifier.labels);
      const grouped = ids.length
        ? await call(`/api/object-classifiers/${encodeURIComponent(classifier.key)}/visits`, { method: "POST", body: { observation_ids: ids } })
        : { visits: [] };
      setResult({ query: value, hits: ids.length, visits: grouped.visits });
      setError("");
    } catch (reason) {
      setError(reason.message);
    } finally {
      setBusy(false);
    }
  }, [classifier.key, classifier.labels]);
  // "Find more" on the strip: search for that class at once, once per click (a tag
  // refreshes the classifier, which must not repeat the search).
  const searchRef = useRef(search);
  searchRef.current = search;
  useEffect(() => {
    if (!request?.query) return;
    setQuery(request.query);
    setClassKey(request.classKey || "");
    void searchRef.current(request.query);
  }, [request]);

  async function tagged(tagResult) {
    onChanged(tagResult.classifier);
    await search(result.query); // the same hits again, each with its new tag
  }
  const target = classes.find((item) => item.key === classKey);
  return <section>
    <form className="classifier-search" onSubmit={(event) => { event.preventDefault(); setClassKey(""); void search(query); }}>
      <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Describe it, e.g. a brown UPS truck" maxLength={500} aria-label="Smart Search" disabled={busy} />
      <button type="submit" className="primary" disabled={busy || !query.trim()}><Search size={14} />Search</button>
    </form>
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {busy && !result ? <p className="settings-help">Searching…</p> : null}
    {!busy && !result ? <p className="settings-help">Search for examples to tag, or use “Find more” on a class above.</p> : null}
    {result ? <>
      <p className="settings-help">
        {result.visits.length} {result.visits.length === 1 ? "visit" : "visits"} for “{result.query}”.
        {result.visits.length ? ` Visits you haven't tagged are ticked: untick any that ${target ? `are not ${target.label}` : "are wrong"}, then tag the rest together.` : ""}
      </p>
      <VisitGrid classifier={classifier} classes={classes} visits={result.visits} cameraName={cameraName} timeZone={timeZone}
        initialSelection={defaultSelection} defaultClass={classKey} onTagged={tagged} empty="No visits matched. Try other words." />
    </> : null}
  </section>;
}

function TaggedTab({ classifier, classes, cameraName, timeZone, onChanged, classKey }) {
  const base = `/api/object-classifiers/${encodeURIComponent(classifier.key)}`;
  const ignored = classKey === IGNORED;
  const path = ignored ? `${base}/ignored` : `${base}/tagged?class=${encodeURIComponent(classKey)}`;
  const { listing, load, error, more } = usePagedListing(path);
  if (ignored) {
    return <section>
      <p className="settings-help">Visits you ignored because you could not tell. They stay out of <strong>To review</strong> and teach the classifier nothing. Stop ignoring one to hand it back to the queue, or tag it from <strong>Search</strong> later.</p>
      {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
      {listing ? <VisitGrid classifier={classifier} classes={classes} visits={listing.visits} cameraName={cameraName} timeZone={timeZone} mode="ignored"
        onTagged={async (result) => { onChanged(result.classifier); await load(); }} empty="Nothing is ignored." />
        : <p className="settings-help">Loading…</p>}
      {more}
    </section>;
  }
  const name = classKey === NOT_ANY ? notLabel(classifier) : classes.find((item) => item.key === classKey)?.label || classKey;
  return <section>
    <p className="settings-help">Visits tagged <strong>{name}</strong>. Pick another class in the strip above to see its tags. A class learns once its tags come from {classifier.min_visits} visits at least 20 minutes apart; removing a tag hands the visit back to the classifier.</p>
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {listing ? <VisitGrid classifier={classifier} classes={classes} visits={listing.visits} cameraName={cameraName} timeZone={timeZone} mode="clear"
      onTagged={async (result) => { onChanged(result.classifier); await load(); }} empty="Nothing is tagged with this yet." />
      : <p className="settings-help">Loading…</p>}
    {more}
  </section>;
}

// Page ----------------------------------------------------------------------

export function ClassifierPage({ timeZone, canEdit = true }) {
  const [classifiers, setClassifiers] = useState([]);
  const [selectedKey, setSelectedKey] = useState("");
  const [tab, setTab] = useState("review");
  const [searchRequest, setSearchRequest] = useState(null);
  const [taggedClass, setTaggedClass] = useState(null);
  const [error, setError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const cameraName = useCameraName();
  const { selectedEvent, incidentPreviewLoading, openIncidentOverlay, closeIncidentOverlay } = useIncidentDetails();
  const [previewError, setPreviewError] = useState("");
  // The hook's functions are new each render; the cards get one stable opener.
  const overlayRef = useRef({ openIncidentOverlay, closeIncidentOverlay });
  overlayRef.current = { openIncidentOverlay, closeIncidentOverlay };
  const openIncident = useCallback((incidentId) => {
    setPreviewError("");
    void overlayRef.current.openIncidentOverlay({ incident_id: incidentId, revision: 0 });
  }, []);
  // The stub is replaced by the incident once it loads; a failed load leaves the stub.
  const previewReady = Boolean(selectedEvent?.events) && !incidentPreviewLoading;
  useEffect(() => {
    if (selectedEvent && !incidentPreviewLoading && !selectedEvent.events) {
      closeIncidentOverlay();
      setPreviewError("Could not open that incident.");
    }
  }, [selectedEvent, incidentPreviewLoading, closeIncidentOverlay]);

  const load = useCallback(async () => {
    try {
      const listing = await call("/api/object-classifiers");
      setClassifiers(listing.classifiers || []);
      setError("");
    } catch (reason) {
      setForbidden(Boolean(reason.forbidden));
      setError(reason.message);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const usable = classifiers.filter((item) => item.enabled);
  const classifier = usable.find((item) => item.key === selectedKey) || usable[0] || null;
  const classes = useMemo(() => (classifier?.classes || []).filter((item) => !item.archived), [classifier]);
  const sections = classifierSections(usable);
  const training = useTrainingStatus(classifier?.key || "", load);
  const { poke } = training;
  const onChanged = useCallback((updated) => {
    if (updated) setClassifiers((current) => current.map((item) => (item.key === updated.key ? updated : item)));
    poke(); // a tag schedules a retrain: show its countdown now
  }, [poke]);

  if (!canEdit || forbidden) {
    return <main className="people-page"><p className="settings-help" role="alert"><CircleAlert size={14} /> {error || "Only administrators can train classifiers."}</p></main>;
  }
  const shownTagged = taggedClass ?? classes[0]?.key ?? NOT_ANY;
  const props = { classifier, classes, cameraName, timeZone, onChanged };
  return <main className="people-page classifier-page">
    <header className="people-header">
      <h1>Classifier</h1>
      <p className="settings-help">Teach SurvNG to tell kinds of objects apart. Each class learns from the visits you tag; once a class has tags from {classifier?.min_visits || 2} visits, it starts naming similar ones by itself.</p>
      {sections.length > 1 || sections[0]?.classifiers.length > 1 ? <nav className="classifier-sections" aria-label="Classifiers">
        {sections.map((section) => <div key={section.label} className="classifier-section">
          <span>{section.title}</span>
          {section.classifiers.map((item) => <button type="button" key={item.key} className={item.key === classifier?.key ? "active" : ""}
            aria-pressed={item.key === classifier?.key} onClick={() => { setSelectedKey(item.key); setTaggedClass(null); setSearchRequest(null); }}>{item.name}</button>)}
        </div>)}
      </nav> : classifier ? <p className="classifier-crumb">{sections[0]?.title} › <strong>{classifier.name}</strong></p> : null}
      {classifier ? <ProgressStrip classifier={classifier} named={training.status?.named} activeKey={tab === "tagged" ? shownTagged : null}
        onFind={(chip) => { setSearchRequest({ query: chip.prompt, classKey: chip.key, at: Date.now() }); setTab("search"); }}
        onShowTagged={(key) => { setTaggedClass(key); setTab("tagged"); }} /> : null}
      {classifier && classifier.state !== "active" ? <p className="settings-help" role="status"><CircleAlert size={14} /> {classifier.state === "smart_search_off"
        ? "Smart Search or object classifiers are turned off, so nothing is named until they are on again."
        : "This classifier is turned off."}</p> : null}
      {classifier && classifier.state === "active" ? <TrainingStatus training={training} timeZone={timeZone} /> : null}
      <nav className="people-mode-tabs" aria-label="Classifier views">
        {TABS.map(([value, label, Icon]) => <button type="button" key={value} className={tab === value ? "active" : ""} aria-pressed={tab === value} onClick={() => setTab(value)}>
          <Icon size={15} />{label}
        </button>)}
      </nav>
    </header>
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {previewError ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {previewError}</p> : null}
    {selectedEvent && !previewReady ? <p className="settings-help" role="status"><LoaderCircle size={14} className="spinning" /> Opening the incident…</p> : null}
    <OpenIncidentContext.Provider value={openIncident}>
      {!classifier ? <p className="settings-help">No classifier is set up.</p>
        : tab === "review" ? <ReviewTab key={classifier.key} {...props} />
          : tab === "search" ? <SearchTab key={classifier.key} {...props} request={searchRequest} />
            : <TaggedTab key={`${classifier.key}:${shownTagged}`} {...props} classKey={shownTagged} />}
    </OpenIncidentContext.Provider>
    {previewReady ? <EventOverlay livePreview cameraNameById={{ get: cameraName }} event={selectedEvent} events={[selectedEvent]}
      timeZone={timeZone} canCorrectIncident={canEdit} onClose={closeIncidentOverlay} onSelect={() => {}} onRefresh={() => {}} /> : null}
  </main>;
}
