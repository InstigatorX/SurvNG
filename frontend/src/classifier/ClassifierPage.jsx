import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { SearchProgress } from "../shared/SearchProgress.jsx";
import { Ban, Check, CircleAlert, EyeOff, Layers, PlayCircle, Plus, SlidersHorizontal, Zap, ListChecks, LoaderCircle, ScanSearch, Search, Tag, X } from "lucide-react";
import { appUrl } from "../shared/api.js";
import { formatDateTime, formatHudDateTime, formatTimeOnly } from "../shared/format.js";
import { useRuntimeState } from "../shared/runtimeState.jsx";
import { useIncidentDetails } from "../shared/polling.js";
import { EventOverlay } from "../shared/evidence.jsx";
import { effectiveSemanticSearchPeriod, normalizeSemanticSearchPeriod, semanticHorizonDate, semanticOlderReadText, semanticSearchOlderRead, semanticSearchStartMs, semanticSearchPeriodLabel, semanticSearchPeriods, semanticSearchStartAt } from "../semanticSearchState.mjs";
import {
  IGNORED, addProgressSample, liveStatus, mergeVisitPages, trainingBar, visitCrops, visitErrors, visitObjectIds, withoutAnswered, defaultSelection, hitObservationIds, nextStatusPoll, notLabel, progressChips, remainingSeconds,
  retainedSelection, selectedObjectIds, tickedText, trainingStatusLine, visitState, withoutTagged,
} from "../classifierPage.mjs";
import { cloneDraft, emptyDraft } from "../classifierManage.mjs";
import { call, cropUrl, logoUrl } from "./classifierApi.js";
import { ClassesTab, ClassifierActions, ClassifierRail, LogoControl, NewClassifierForm, SettingsTab } from "./ClassifierManage.jsx";

const PAGE_SIZE = 24;
const MAX_PAGE = 100; // the API's largest page
const SEARCH_LIMIT = 200; // the server caps it at Smart Search's result limit
const BULK_LIMIT = 100; // objects per tag request
const NOT_ANY = ""; // class key of "Not any of these"
const TABS = [
  ["review", "To review", ListChecks],
  ["search", "Search", ScanSearch],
  ["tagged", "Tagged", Tag],
  ["classes", "Classes", Layers],
  ["settings", "Settings", SlidersHorizontal],
];
// Tagging needs the classifier on; its classes and settings can be edited when off.
const TRAINING_TABS = new Set(["review", "search", "tagged"]);

// Opens an incident in the same preview overlay as Live and the Incidents gallery.
const OpenIncidentContext = createContext(null);

/** A plain click previews in the overlay; a modified or middle click still opens the page. */
function previewClick(event, open) {
  if (!open || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  open();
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
  return <ol className="classifier-progress" aria-label="Classes">
    {progressChips(classifier, named).map((chip) => <li key={chip.key || "none"} className={`${chip.learned ? "learned" : ""}${chip.key === activeKey ? " active" : ""}`}>
      <button type="button" className="classifier-progress-main" onClick={() => onShowTagged(chip.key)} title={chip.key === IGNORED ? "Show the visits you ignored" : `Show the visits tagged ${chip.label}`}>
        <ChipPicture chip={chip} classifierKey={classifier.key} />
        <span className="classifier-progress-text">
          <strong>{chip.label}{chip.learned ? <Check size={13} aria-label="learning" /> : null}</strong>
          <small>{[chip.text, chip.named].filter(Boolean).join(" · ")}</small>
        </span>
      </button>
      {chip.prompt ? <button type="button" className="icon-button classifier-find" onClick={() => onFind(chip)} title={`Find more ${chip.label}`} aria-label={`Find more ${chip.label}`}><Search size={14} /></button> : null}
    </li>)}
  </ol>;
}

function ChipPicture({ chip, classifierKey }) {
  if (chip.logo) return <img className="classifier-chip-picture logo" src={logoUrl(classifierKey, chip.key, chip.logo)} alt="" loading="lazy" />;
  if (chip.example) return <img className="classifier-chip-picture" src={cropUrl(chip.example)} alt="" loading="lazy" />;
  const Icon = chip.key === IGNORED ? EyeOff : chip.key === NOT_ANY ? Ban : Tag;
  return <span className="classifier-chip-picture empty" aria-hidden="true"><Icon size={16} /></span>;
}

const HIDDEN_POLL_MS = 60000; // a background tab checks less often

/**
 * Polls the classifier's training status: countdown to the retrain, re-walk
 * progress (with an estimate from its recent pace) and objects named per class.
 * ``poke`` checks at once (after a tag); ``onTrained`` runs when a retrain lands.
 */
function useTrainingStatus(classifierKey, onTrained) {
  const [status, setStatus] = useState(null);
  const [readAt, setReadAt] = useState(0);
  const [secondsLeft, setSecondsLeft] = useState(null);
  const [error, setError] = useState("");
  // When checks began failing since the last good read: the countdown freezes there.
  const [errorAt, setErrorAt] = useState(0);
  const pokeRef = useRef(() => {});
  const trainedRef = useRef(onTrained);
  trainedRef.current = onTrained;
  useEffect(() => {
    setStatus(null);
    setSecondsLeft(null);
    setError("");
    setErrorAt(0);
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
        setReadAt(Date.now());
        setSecondsLeft(remainingSeconds(samples));
        setError("");
        setErrorAt(0);
        next = nextStatusPoll(body);
      } catch (reason) {
        if (cancelled) return;
        setError(reason.message || "Could not check training status.");
        setErrorAt((current) => current || Date.now());
      }
      if (typeof document !== "undefined" && document.hidden) next = Math.max(next, HIDDEN_POLL_MS);
      if (!cancelled) timer = setTimeout(poll, next);
    };
    pokeRef.current = () => { if (!cancelled) void poll(); };
    void poll();
    return () => { cancelled = true; clearTimeout(timer); pokeRef.current = () => {}; };
  }, [classifierKey]);
  const poke = useCallback(() => pokeRef.current(), []);
  return { status, readAt, secondsLeft, error, errorAt, poke };
}

/** One second ticks while a countdown runs, so it moves between polls. */
function useTicking(active) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return undefined;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [active]);
  return now;
}

/** Status text and "Train now" for the tab row, and the colour-coded bar beneath it. */
function useTrainingControls({ classifier, training, timeZone }) {
  const [busy, setBusy] = useState(false);
  const [trainError, setTrainError] = useState("");
  // A Train now failure is news until the next status read, or another classifier.
  // The page renders before any classifier is loaded (and with none enabled).
  useEffect(() => { setTrainError(""); }, [training.readAt, classifier?.key]);
  const counting = training.status?.training_in !== null && training.status?.training_in !== undefined;
  // After a failed check the last read is stale: its countdown must not run on as if live.
  const stale = Boolean(training.error);
  const now = useTicking(counting && !stale);
  // Frozen where it stood when checks began failing, not back at the last read.
  const shownAt = stale ? training.errorAt || now : now;
  const status = liveStatus(training.status, training.readAt ? (shownAt - training.readAt) / 1000 : 0);
  const timeText = (value) => {
    const age = Date.now() - new Date(value).getTime();
    return Number.isFinite(age) && age < 20 * 3600 * 1000 ? formatTimeOnly(value, timeZone) : formatDateTime(value, timeZone);
  };
  const line = trainingStatusLine(status, { secondsLeft: training.secondsLeft, timeText });
  const bar = trainingBar(status);
  async function trainNow() {
    setBusy(true);
    try {
      await call(`/api/object-classifiers/${encodeURIComponent(classifier.key)}/train`, { method: "POST" });
      setTrainError("");
      training.poke();
    } catch (reason) {
      setTrainError(reason.message);
    } finally {
      setBusy(false);
    }
  }
  const text = trainError ? `Could not train now: ${trainError}`
    : stale ? (line ? `${line.text} · last checked before an error: ${training.error}` : `Could not check training: ${training.error}`)
      : line?.text || "Checking training…";
  return { bar, controls: <span className={`classifier-status ${trainError || stale ? "warn" : bar.kind}`} role="status" aria-live="polite">
    <span className="classifier-status-text">{text}</span>
    {counting && !stale && status.training_in >= 1 ? <button type="button" className="classifier-train" disabled={busy} onClick={() => void trainNow()}>
      {busy ? <LoaderCircle size={13} className="spinning" /> : <Zap size={13} />}Train now</button> : null}
  </span> };
}

function TrainingBar({ bar }) {
  return <div className={`classifier-bar ${bar.kind}`} aria-hidden="true"><span style={{ width: `${Math.round(bar.fraction * 1000) / 10}%` }} /></div>;
}

// Cards ---------------------------------------------------------------------

/** The classes as picture tiles (a tagged example of each), then "Not" and "Ignore"; a click tags. */
function ClassTiles({ classifier, classes, guess, busy, onTag, onIgnore, count = 0 }) {
  const many = count > 1 ? ` the ${count} selected` : "";
  return <div className={`classifier-tiles${count ? " bulk" : ""}`} role="group" aria-label={count ? `Tag${many} as` : "Tag as"}>
    {classes.map((item) => <button type="button" key={item.key} className={`classifier-tile${item.logo ? " has-logo" : ""}${item.key === guess ? " guess" : ""}`} disabled={busy}
      onClick={() => onTag(item.key)} title={`Tag${many} as ${item.label}`} aria-label={`Tag${many} as ${item.label}`}>
      {/* A logo when one was uploaded (carriers); otherwise the class's name. */}
      {item.logo ? <img className="logo" src={logoUrl(classifier.key, item.key, item.logo)} alt="" loading="lazy" />
        : <span className="classifier-tile-name">{item.label}</span>}
    </button>)}
    <button type="button" className="classifier-tile none" disabled={busy} onClick={() => onTag(NOT_ANY)} title={`Tag${many} as ${notLabel(classifier).toLowerCase()}`}
      aria-label={`Tag${many} as ${notLabel(classifier).toLowerCase()}`}>
      <Ban size={14} />{count ? <span className="classifier-tile-name">Not</span> : null}
    </button>
    {onIgnore ? <button type="button" className="classifier-tile ignore" disabled={busy} onClick={onIgnore} title={`Ignore${many}: can't tell, so leave out of review and training`}
      aria-label={`Ignore${many}`}>
      <EyeOff size={14} />{count ? <span className="classifier-tile-name">Ignore</span> : null}
    </button> : null}
  </div>;
}

function VisitCrop({ crop, minSide }) {
  const source = crop.frame_source === "recorded_main" ? "Main" : crop.frame_source?.startsWith("live") ? "Live" : "";
  const size = crop.width && crop.height ? `${crop.width} × ${crop.height}` : "";
  const below = size && Math.min(crop.width, crop.height) < minSide;
  const caption = [source, size].filter(Boolean).join(" · ");
  return <span className="classifier-crop" title={below ? `Below the ${minSide} px minimum for automatic naming` : caption}>
    <img src={cropUrl(crop.observation_id)} alt="" loading="lazy" />
    {caption && <small className={below ? "below-minimum" : ""}>{caption}</small>}
  </span>;
}

function VisitCard({ visit, classifier, classes, cameraName, timeZone, selected, onToggle, busy, onTag, onIgnore, onClear, clearLabel, error }) {
  const state = visitState(visit, classes, classifier);
  const openIncident = useContext(OpenIncidentContext);
  const href = appUrl(`/incidents/${encodeURIComponent(visit.incident_id)}`);
  const open = openIncident ? () => openIncident(visit.incident_id) : null;
  const crops = visitCrops(visit);
  // Objects past the pictures are not tagged by this card's answer; they show after it.
  const unpictured = (visit.objects || []).length - visitObjectIds(visit).length;
  const where = `${visit.camera_ids.map(cameraName).join(", ")} · ${formatHudDateTime(visit.start_epoch, timeZone)}`;
  return <article className={`classifier-visit${selected ? " selected" : ""}`}>
    <header>
      <label className="classifier-select">
        <input type="checkbox" checked={selected} onChange={onToggle} aria-label="Select this visit" />
      </label>
      {state.text ? <span className={`classifier-state ${state.kind}`}>{state.text}</span> : null}
      <small className="classifier-when" title={where}>{where}</small>
      <a className="classifier-incident" href={href} onClick={(event) => previewClick(event, open)}
        aria-label="Preview the incident" title="Preview the incident (Ctrl-click opens its page)"><PlayCircle size={15} /></a>
    </header>
    <a className={`classifier-media count-${crops.length}`} href={href} onClick={(event) => previewClick(event, open)} aria-label="Preview the incident">
      {crops.map((crop) => <VisitCrop key={crop.observation_id} crop={crop} minSide={classifier.min_side} />)}
    </a>
    {visit.alternate_match && <small className="classifier-more">Alternate match from this incident</small>}
    {onTag && unpictured > 0 ? <small className="classifier-more" title="An answer here tags the pictured objects; the others are listed after it">
      +{unpictured} more {unpictured === 1 ? "object" : "objects"} after this answer</small> : null}
    {onTag ? <ClassTiles classifier={classifier} classes={classes} guess={state.guess} busy={busy} onTag={onTag} onIgnore={onIgnore} /> : null}
    {onClear ? <button type="button" className="link-button" disabled={busy} onClick={onClear}><X size={14} />{clearLabel}</button> : null}
    {error ? <p className="classifier-card-error" role="alert"><CircleAlert size={14} /> {error}</p> : null}
  </article>;
}

function BulkBar({ count, classifier, classes, defaultClass, busy, onTag, onIgnore, onClear, clearLabel, onAll, onNone }) {
  return <div className="classifier-bulk" role="toolbar" aria-label="Selected visits">
    <strong>{count} selected</strong>
    <button type="button" className="link-button" disabled={busy} onClick={onAll}>All</button>
    <button type="button" className="link-button" disabled={busy} onClick={onNone}>None</button>
    {onTag ? <ClassTiles classifier={classifier} classes={classes} guess={defaultClass} busy={busy} onTag={onTag} onIgnore={onIgnore} count={count} /> : null}
    {onClear ? <button type="button" disabled={busy} onClick={onClear}><X size={14} />{clearLabel(count)}</button> : null}
    {busy ? <LoaderCircle size={16} className="spinning" aria-label="Working" /> : null}
  </div>;
}

/** Visit cards with ticks; the bulk bar shows once something is ticked. */
function VisitGrid({ classifier, classes, visits, cameraName, timeZone, initialSelection, selectionKey, defaultClass, onTagged, mode = "tag", empty }) {
  const [selected, setSelected] = useState(() => new Set());
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState("");
  // Why a card's last tag failed, by incident: shown on the card, where the click was.
  const [cardErrors, setCardErrors] = useState(() => new Map());
  // A new search (selectionKey) starts from its own selection; a reload, including
  // the search run again after a tag, keeps the ticks of what is still listed, so a
  // visit the user unticked as wrong is not ticked again behind their back.
  const appliedSelection = useRef(undefined);
  const previousVisits = useRef([]);
  useEffect(() => {
    const previous = previousVisits.current;
    previousVisits.current = visits;
    if (initialSelection && selectionKey !== appliedSelection.current) {
      appliedSelection.current = selectionKey;
      setSelected(initialSelection(visits));
      return;
    }
    setSelected((current) => retainedSelection(previous, visits, current));
  }, [visits, initialSelection, selectionKey]);

  async function run(objectIds, body, key, path = "tags") {
    setBusy(key);
    const bulk = key === "bulk";
    const touched = bulk ? visits.filter((visit) => visit.objects.some((item) => objectIds.includes(item.object_id))) : visits.filter((visit) => visit.incident_id === key);
    try {
      const result = await tagObjects(classifier.key, objectIds, body, path);
      // A visit still listed after an answer now pictures objects nobody ticked it
      // for (those past its pictures, or one that failed): it starts unticked again.
      const answered = new Set(touched.map((visit) => visit.incident_id));
      setSelected((current) => new Set([...current].filter((id) => !answered.has(id))));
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
  // A new answer tags only what the cards picture; removing one reaches every object.
  const chosen = selectedObjectIds(visits, selected, { pictured: mode === "tag" });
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
        const objects = mode === "tag" ? visitObjectIds(visit) : visit.objects.map((item) => item.object_id);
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
  // Visits wanted so far: scrolling asks for more, fetched by offset in pages of
  // at most MAX_PAGE, so every visit can be reached (a wrong tag past the newest
  // hundred can still be found and removed).
  const [wanted, setWanted] = useState(PAGE_SIZE);
  const [error, setError] = useState("");
  const sentinel = useRef(null);
  const latest = useRef(0);
  const load = useCallback(async () => {
    const request = ++latest.current;
    const separator = path.includes("?") ? "&" : "?";
    try {
      const pages = [];
      for (let offset = 0; offset < wanted; offset += MAX_PAGE) {
        const page = await call(`${path}${separator}limit=${Math.min(MAX_PAGE, wanted - offset)}&offset=${offset}`);
        pages.push(page);
        if (!page.has_more) break;
      }
      if (request !== latest.current) return; // a newer load (a tag, more scrolling) supersedes this one
      setListing(mergeVisitPages(pages));
      setError("");
    } catch (reason) {
      if (request === latest.current) setError(reason.message);
    }
  }, [path, wanted]);
  useEffect(() => { void load(); }, [load]);
  // Re-observed after every response, so a page that added no cards still asks for the next.
  useEffect(() => {
    const element = sentinel.current;
    if (!element || !listing?.has_more) return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setWanted((current) => Math.max(current, listing.visits.length) + PAGE_SIZE);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [listing]);
  const more = listing?.has_more ? <div ref={sentinel} className="people-more">Loading more…</div> : null;
  return { listing, setListing, load, error, more };
}

// Tabs ----------------------------------------------------------------------

function ReviewTab({ classifier, classes, cameraName, timeZone, onChanged, onCount }) {
  const { listing, setListing, load, error, more } = usePagedListing(`/api/object-classifiers/${encodeURIComponent(classifier.key)}/review`);
  useEffect(() => { onCount?.(listing ? listing.total : null); }, [listing, onCount]);
  async function tagged(result) {
    // The tagged cards go at once; the reload brings in the next ones.
    setListing((current) => ({ ...current, visits: withoutTagged(current.visits, result.tagged) }));
    onChanged(result.classifier);
    await load();
  }
  return <section>
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {listing ? <VisitGrid classifier={classifier} classes={classes} visits={listing.visits} cameraName={cameraName} timeZone={timeZone}
      onTagged={tagged} empty="Nothing to review. Use the search button on a class to find more." />
      : <p className="settings-help">Loading…</p>}
    {more}
  </section>;
}

function SearchTab({ classifier, classes, cameraName, timeZone, onChanged, request, onRequestConsumed }) {
  const [query, setQuery] = useState(request?.query || "");
  const [classKey, setClassKey] = useState(request?.classKey || "");
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // Smart Search status, for the default period (its in-memory window):
  // undefined while loading, null if unavailable.
  const [semanticStatus, setSemanticStatus] = useState(undefined);
  const [period, setPeriod] = useState(null);
  // The days of the results on screen, put back when a later search fails.
  const shownDays = useRef(null);
  // The input as typed, for a Find more that waited for the status.
  const queryRef = useRef(query);
  queryRef.current = query;
  useEffect(() => {
    let current = true;
    call("/api/semantic-search/status")
      .then((value) => { if (current) setSemanticStatus(value); })
      .catch(() => { if (current) setSemanticStatus(null); });
    // A slow status must not hold searches: then they use the default period.
    const timer = window.setTimeout(() => {
      if (current) setSemanticStatus((value) => (value === undefined ? null : value));
    }, 3000);
    return () => { current = false; window.clearTimeout(timer); };
  }, []);
  const searchPeriod = effectiveSemanticSearchPeriod(period, semanticStatus);
  const noteNow = Date.now();
  const olderReadNote = query.trim() || result
    ? semanticOlderReadText(
      semanticSearchOlderRead(semanticStatus, semanticSearchStartMs(searchPeriod, noteNow, semanticStatus), noteNow),
      (ms) => semanticHorizonDate(ms, timeZone),
    )
    : "";

  // Searches can overlap (Find more while one runs, a tag's search again): only
  // the latest may show its results, or a stale query's visits would sit under
  // the newer query and target class.
  const latest = useRef(0);
  const search = useCallback(async (text, { fresh = true, days = searchPeriod } = {}) => {
    const value = text.trim();
    if (!value) return;
    const request = ++latest.current;
    const startAt = semanticSearchStartAt(days, Date.now(), semanticStatus);
    setBusy(true);
    try {
      const found = await call("/api/semantic-search", {
        method: "POST", body: { query: value, classifier_key: classifier.key, object_labels: classifier.labels,
          limit: SEARCH_LIMIT, ...(startAt ? { start_at: startAt } : {}) },
      });
      const ids = hitObservationIds(found.results, classifier.labels);
      const grouped = ids.length
        ? await call(`/api/object-classifiers/${encodeURIComponent(classifier.key)}/visits`, { method: "POST", body: { observation_ids: ids } })
        : { visits: [] };
      if (request !== latest.current) return;
      // Already tagged or ignored: answered, so not offered again.
      const alternates = new Set(found.results.filter((hit) => hit.evidence?.alternate_match).map((hit) => hit.incident_id));
      const { visits, hidden } = withoutAnswered(grouped.visits.map((visit) =>
        alternates.has(visit.incident_id) ? { ...visit, alternate_match: true } : visit));
      // A new search starts from its default ticks; the same one run again after
      // a tag keeps the user's (selection stays the same key).
      setResult((current) => ({ query: value, hits: ids.length, visits, hidden,
        selection: fresh || !current ? request : current.selection }));
      // The days searched become the period shown and used again after a tag,
      // even if the server's default arrives later.
      setPeriod(days);
      shownDays.current = days;
      setError("");
    } catch (reason) {
      // Superseded: the newer search decides what is shown.
      if (request !== latest.current) return;
      setError(reason.message);
      // The results on screen are still the earlier period's.
      setPeriod(shownDays.current);
    } finally {
      if (request === latest.current) setBusy(false);
    }
  }, [classifier.key, classifier.labels, searchPeriod, semanticStatus]);
  // "Find more" on the strip: search for that class at once, once per click (a tag
  // refreshes the classifier, which must not repeat the search).
  const searchRef = useRef(search);
  searchRef.current = search;
  const appliedRequest = useRef(null);
  useEffect(() => {
    if (!request?.query) return;
    // Once per request: an edit made while the status loads is kept, and
    // searched.
    let text = request.query;
    if (appliedRequest.current !== request) {
      appliedRequest.current = request;
      setQuery(request.query);
      setClassKey(request.classKey || "");
    } else if (queryRef.current.trim()) {
      text = queryRef.current;
    }
    // Wait for the status (3 s at most), so the search covers the default period.
    if (semanticStatus === undefined) return;
    void searchRef.current(text);
    // Once per click: a return to this tab must not run it again over a newer search.
    onRequestConsumed?.();
  }, [request, onRequestConsumed, semanticStatus]);

  async function tagged(tagResult) {
    onChanged(tagResult.classifier);
    await search(result.query, { fresh: false }); // the same hits again, each with its new tag
  }
  const target = classes.find((item) => item.key === classKey);
  return <section>
    <form className="classifier-search" onSubmit={(event) => { event.preventDefault(); setClassKey(""); void search(query); }}>
      <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Describe it, e.g. a brown UPS truck" maxLength={500} aria-label="Smart Search" disabled={busy} />
      <select value={searchPeriod} onChange={(event) => {
        const days = normalizeSemanticSearchPeriod(event.target.value);
        setPeriod(days);
        // Like a tag: the search on screen is run again, here for the new period.
        if (result?.query) void search(result.query, { days: effectiveSemanticSearchPeriod(days, semanticStatus) });
        // Nothing on screen: this choice is what a failed later search keeps.
        else shownDays.current = days;
      }} disabled={busy} aria-label="Search period" className="classifier-search-period">
        {semanticSearchPeriods(semanticStatus, period).map((days) => <option key={days} value={days}>{semanticSearchPeriodLabel(days)}</option>)}
      </select>
      <button type="submit" className="primary" disabled={busy || !query.trim() || semanticStatus === undefined}><Search size={14} />Search</button>
    </form>
    {olderReadNote ? <p className="settings-help">{olderReadNote}</p> : null}
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {/* "Find more" waits up to 3 s for the status before it searches. */}
    {busy || (request?.query && semanticStatus === undefined)
      ? <SearchProgress />
      : null}
    {result ? <>
      {busy ? null : <p className="classifier-summary">
        {result.visits.length} to tag for “{result.query}”{result.hidden ? ` · ${result.hidden} already answered, hidden` : ""}
        {tickedText(result.visits, target)}
      </p>}
      <VisitGrid classifier={classifier} classes={classes} visits={result.visits} cameraName={cameraName} timeZone={timeZone}
        initialSelection={defaultSelection} selectionKey={result.selection} defaultClass={classKey} onTagged={tagged}
        empty={result.hidden ? "Everything this search found is already tagged or ignored. Try other words." : "No visits matched. Try other words."} />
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
      {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
      {listing ? <VisitGrid classifier={classifier} classes={classes} visits={listing.visits} cameraName={cameraName} timeZone={timeZone} mode="ignored"
        onTagged={async (result) => { onChanged(result.classifier); await load(); }} empty="Nothing is ignored. Ignore a visit you can't tell, to leave it out of review and training." />
        : <p className="settings-help">Loading…</p>}
      {more}
    </section>;
  }
  const item = classes.find((entry) => entry.key === classKey);
  return <section>
    {item ? <LogoControl classifier={classifier} item={item} onChanged={onChanged} /> : null}
    {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
    {listing ? <VisitGrid classifier={classifier} classes={classes} visits={listing.visits} cameraName={cameraName} timeZone={timeZone} mode="clear"
      onTagged={async (result) => { onChanged(result.classifier); await load(); }} empty={`Nothing is tagged with this yet. A class learns once it has tags from ${classifier.min_visits} visits at least 20 minutes apart.`} />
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
  const [reviewCount, setReviewCount] = useState(null);
  const [error, setError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const [loaded, setLoaded] = useState(false);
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
    } finally {
      setLoaded(true);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  // A new classifier's form ({ initial, clonedFrom }), in place of the selected one.
  const [creating, setCreating] = useState(null);

  // Every classifier is listed; one that is off can still be edited.
  const classifier = classifiers.find((item) => item.key === selectedKey)
    || classifiers.find((item) => item.enabled) || classifiers[0] || null;
  const classes = useMemo(() => (classifier?.classes || []).filter((item) => !item.archived), [classifier]);
  const trainable = Boolean(classifier?.enabled);
  const shownTab = !trainable && TRAINING_TABS.has(tab) ? "classes" : tab;
  const training = useTrainingStatus(trainable ? classifier.key : "", load);
  const { poke } = training;
  const onChanged = useCallback((updated) => {
    if (updated) setClassifiers((current) => current.map((item) => (item.key === updated.key ? updated : item)));
    poke(); // a tag schedules a retrain: show its countdown now
  }, [poke]);
  const select = (key) => {
    setCreating(null);
    setSelectedKey(key);
    setTaggedClass(null);
    setSearchRequest(null);
    setReviewCount(null);
  };
  const onCreated = (created) => {
    setClassifiers((current) => [...current.filter((item) => item.key !== created.key), created]);
    select(created.key);
    // Straight to finding examples of the first class, when it can be tagged.
    const first = (created.classes || []).find((item) => !item.archived);
    if (created.enabled && first) {
      setSearchRequest({ query: first.prompts?.[0] || first.label, classKey: first.key, at: Date.now() });
      setTab("search");
    } else {
      setTab("classes");
    }
  };
  const onRemoved = (key) => {
    setClassifiers((current) => current.filter((item) => item.key !== key));
    select("");
    setTab("review");
  };

  const consumeSearchRequest = useCallback(() => setSearchRequest(null), []);
  const status = useTrainingControls({ classifier, training, timeZone }); // before any return: it holds hooks
  if (!canEdit || forbidden) {
    return <main className="people-page"><p className="settings-help" role="alert"><CircleAlert size={14} /> {error || "Only administrators can train classifiers."}</p></main>;
  }
  const shownTagged = taggedClass ?? classes[0]?.key ?? NOT_ANY;
  const props = { classifier, classes, cameraName, timeZone, onChanged };
  const tabLabel = (value, label) => (value === "review" && reviewCount ? `${label} · ${reviewCount}` : label);
  const namedTotal = trainable ? classes.reduce((sum, item) => sum + (Number(training.status?.named?.[item.key]) || 0), 0) : 0;
  const startNew = () => setCreating({ initial: emptyDraft(), clonedFrom: "" });
  return <main className="people-page classifier-page">
    <div className={`classifier-layout${creating ? " creating" : ""}`}>
      {creating ? null : <ClassifierRail classifiers={classifiers} selectedKey={classifier?.key || ""} creating={Boolean(creating)} onSelect={select} onNew={startNew} />}
      <div className="classifier-main">
        {error ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {error}</p> : null}
        {creating ? <NewClassifierForm key={creating.clonedFrom || "new"} initial={creating.initial} clonedFrom={creating.clonedFrom}
          takenKeys={classifiers.map((item) => item.key)} onCancel={() => setCreating(null)} onCreated={onCreated} />
          : !classifier && !loaded ? <div className="classifier-empty">
            <h1>Classifier</h1>
            <p className="settings-help" role="status"><LoaderCircle size={14} className="spinning" /> Loading classifiers…</p>
          </div>
          : !classifier && error ? null
          : !classifier ? <div className="classifier-empty">
            <h1>Classifier</h1>
            <p>A classifier names detected objects more exactly: which carrier a car is, which uniform a person wears.</p>
            <button type="button" className="primary" onClick={startNew}><Plus size={14} />New classifier</button>
          </div>
            : <>
              <header className="classifier-head">
                <div className="classifier-title">
                  <h1>{classifier.name}</h1>
                  <span className={`classifier-state-pill ${classifier.state}`}>{classifier.state === "active" ? "Active" : classifier.state === "smart_search_off" ? "Paused" : "Off"}</span>
                  <span className="classifier-crumb">Names <strong>{classifier.labels.join(", ")}</strong> objects{namedTotal ? ` · ${namedTotal.toLocaleString()} named` : ""}</span>
                  <ClassifierActions classifier={classifier} onChanged={onChanged} onRemoved={onRemoved}
                    onClone={(item) => setCreating({ initial: cloneDraft(item), clonedFrom: item.name })} />
                </div>
                {classifier.state !== "active" ? <p className="settings-help" role="status"><CircleAlert size={14} /> {classifier.state === "smart_search_off"
                  ? "Smart Search or object classifiers are turned off, so nothing is named until they are on again."
                  : "This classifier is turned off. Turn it on to review and tag; its classes and settings can still be changed."}</p> : null}
                {trainable ? <ProgressStrip classifier={classifier} named={training.status?.named} activeKey={shownTab === "tagged" ? shownTagged : null}
                  onFind={(chip) => { setSearchRequest({ query: chip.prompt, classKey: chip.key, at: Date.now() }); setTab("search"); }}
                  onShowTagged={(key) => { setTaggedClass(key); setTab("tagged"); }} /> : null}
                <div className="classifier-toolbar">
                  <nav className="people-mode-tabs" aria-label="Classifier views">
                    {TABS.map(([value, label, Icon]) => {
                      const off = !trainable && TRAINING_TABS.has(value);
                      return <button type="button" key={value} className={shownTab === value ? "active" : ""} aria-pressed={shownTab === value}
                        disabled={off} title={off ? "Turn the classifier on to review and tag" : undefined} onClick={() => setTab(value)}>
                        <Icon size={15} />{tabLabel(value, label)}
                      </button>;
                    })}
                  </nav>
                  {trainable && status ? status.controls : null}
                </div>
                <TrainingBar bar={trainable && status ? status.bar : { kind: "idle", fraction: 0 }} />
              </header>
              {previewError ? <p className="settings-help" role="alert"><CircleAlert size={14} /> {previewError}</p> : null}
              {selectedEvent && !previewReady ? <p className="settings-help" role="status"><LoaderCircle size={14} className="spinning" /> Opening the incident…</p> : null}
              <OpenIncidentContext.Provider value={openIncident}>
                {shownTab === "review" ? <ReviewTab key={classifier.key} {...props} onCount={setReviewCount} />
                  : shownTab === "search" ? <SearchTab key={classifier.key} {...props} request={searchRequest} onRequestConsumed={consumeSearchRequest} />
                    : shownTab === "tagged" ? <TaggedTab key={`${classifier.key}:${shownTagged}`} {...props} classKey={shownTagged} />
                      : shownTab === "classes" ? <ClassesTab key={classifier.key} classifier={classifier} named={trainable ? training.status?.named : null} onChanged={onChanged} />
                        : <SettingsTab key={classifier.key} classifier={classifier} onChanged={onChanged} />}
              </OpenIncidentContext.Provider>
            </>}
      </div>
    </div>
    {previewReady ? <EventOverlay livePreview cameraNameById={{ get: cameraName }} event={selectedEvent} events={[selectedEvent]}
      timeZone={timeZone} canCorrectIncident={canEdit} onClose={closeIncidentOverlay} onSelect={() => {}} onRefresh={() => {}} /> : null}
  </main>;
}
