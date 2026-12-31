import React, { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PriorityExplanation, PriorityRulesDialog } from "./IncidentPriority.jsx";
import { PriorityFilter } from "./PriorityFilter.jsx";
import { SearchProgress } from "../shared/SearchProgress.jsx";
import {
  ChevronLeft,
  ChevronRight,
  PanelLeftOpen,
  Radar,
  ScanSearch,
  Search,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { useVisiblePolling } from "../visibilityPolling.mjs";
import { incidentDetailQuery, incidentReturnPath, incidentGalleryColumns, INCIDENT_GALLERY_CHUNK, incidentClassOptions, incidentFilterValues, keepIncidentIdentity, pruneIncidentClassFilter, mergeIncidentHead, toggleIncidentFilterValue, linkedIncidentEventFilter, linkedIncidentList } from "../incidentNavigation.mjs";
import { keepListedIncidents, mapWithConcurrency, rankSemanticIncidentDetails, semanticIncidentRequest } from "../incidentSemanticSearch.mjs";
import { appUrl, incidentRecordingContext, fetch } from "../shared/api.js";
import { eventThumbnailUrl, thumbnailWidthFor } from "../shared/mediaUrls.js";
import { INCIDENT_REFRESH_FALLBACK_MS } from "../shared/constants.js";
import { dateKeyForTimeZone, addDaysToDateKey, zonedDateSecondToEpoch } from "../shared/datetime.js";
import { DEFAULT_INCIDENT_RANGE_DAYS, INCIDENT_RANGE_PRESETS, MAX_INCIDENT_RANGE_DAYS, clampIncidentRange, groupIncidentsByDay, incidentDayLabel, incidentDaysText, incidentPresetRange, incidentRangeDays, incidentWindowParams, shiftIncidentRange, togglePairedFilter } from "../incidentWindow.mjs";
import { useStoredState, isMobileViewport } from "../shared/hooks.js";
import { clearLegacyIncidentFilterStorage } from "../shared/cameras.js";
import { useAppEvents } from "../shared/events.js";
import { usePollingData, useIncidentDetails } from "../shared/polling.js";
import { IncidentListItem, IncidentObjectIcon, EventOverlay } from "../shared/evidence.jsx";
import { PersonAttributeChips, PersonAttributeGroups, personAttributeChipKeys, personAttributeChipText, personAttributeGroupsWithSelection } from "../search/PersonAttributes.jsx";
import { availableSemanticAttributes, mergeSemanticAttributeLabels, normalizeSemanticAttributes, semanticAttributeGroups, semanticAttributeLabels, semanticAttributesSettled, semanticSearchSummary, toggleSemanticAttribute, semanticHorizonDate, semanticOlderReadText, semanticSearchOlderRead } from "../semanticSearchState.mjs";
import "./mobile-incidents.css";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

// A link to one incident (?incident_id=… or ?event_ids=…) opens the gallery on
// that incident's day with its preview open, as selecting its picture does.
const INCIDENT_LINK_PARAMS = ["incident_id", "event_ids"];
function incidentLinkParams() {
  if (typeof window === "undefined") return null;
  const params = new URLSearchParams(window.location.search);
  const incidentId = params.get("incident_id");
  const eventIds = incidentId ? null : params.get("event_ids");
  return incidentId || eventIds ? { incidentId, eventIds } : null;
}

function linkedPersonFilters() {
  const params = new URLSearchParams(window.location.search);
  const personId = params.get("person_id");
  if (!/^[1-9]\d*$/.test(personId) || !Number.isSafeInteger(Number(personId))) return null;
  const day = params.get("day");
  const epoch = Date.parse(`${day}T00:00:00Z`);
  const validDay = Number.isFinite(epoch) && new Date(epoch).toISOString().slice(0, 10) === day;
  return { personId, day: validDay ? day : null };
}

const REVIEWED_VERDICTS = new Set(["reviewed", "nothing_here"]);
// A long gallery re-renders often, and most tiles have not changed.
const IncidentTile = memo(IncidentListItem);
const FILTER_PANE_WIDTH = 264;

// One multi-select filter: any checked value matches, and nothing checked means all.
function IncidentFilterChecks({ title, options, filter, onChange, columns = false, collapsed = false, empty }) {
  const chosen = incidentFilterValues(filter);
  // A list that starts collapsed still opens when it already narrows the results.
  const [open, setOpen] = useState(() => !collapsed || chosen.length > 0);
  // A choice made on another day stays listed so it can be cleared.
  const known = new Set(options.map((option) => String(option.value)));
  const listed = [...options, ...chosen.filter((value) => !known.has(value)).map((value) => ({ value, label: value }))];
  return (
    <details className="incident-filter-section incident-filter-group" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary><h3>{title}</h3><span className="incident-filter-count">{chosen.length ? `${chosen.length} selected` : "All"}</span></summary>
      {listed.length ? (
        <div className={`incident-filter-checks${columns ? " columns" : ""}`} role="group" aria-label={title}>
          {listed.map((option) => (
            <label className="incident-filter-check" key={option.value}>
              <input type="checkbox" value={option.value} checked={chosen.includes(String(option.value))} onChange={() => onChange(toggleIncidentFilterValue(filter, option.value))} />
              {option.icon || null}
              <span>{option.label}</span>
            </label>
          ))}
        </div>
      ) : <small>{empty}</small>}
    </details>
  );
}

// Person attributes in the filter pane: the same groups, checks and hint as
// Smart Search, inside the pane's own collapsible section.
function IncidentAttributeFilter({ groups, selected, onToggle }) {
  // Like the other lists, it starts collapsed but opens when it narrows the results.
  const [open, setOpen] = useState(() => selected.length > 0);
  useEffect(() => { if (selected.length) setOpen(true); }, [selected.length]);
  return (
    <details className="incident-filter-section incident-filter-group incident-filter-attributes" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary><h3>Person attributes</h3><span className="incident-filter-count">{selected.length ? `${selected.length} selected` : "All"}</span></summary>
      <PersonAttributeGroups groups={groups} selected={selected} onToggle={onToggle} idPrefix="incident-attribute" />
    </details>
  );
}

// Status re-checks while attributes are unsettled or the status is unreachable:
// 5 s, doubling to once a minute, as on Smart Search.
const SEMANTIC_STATUS_RETRY_MS = 5000;
const SEMANTIC_STATUS_RETRY_MAX_MS = 60000;

export function IncidentsPage({ timeZone, canCorrectIncident = false, onRecordingContextChange, onAssistantContextChange, onAskAssistant = null }) {
  const { cameras, appConfig, refresh: refreshBase } = usePollingData();
  const thumbnailAnnotations = appConfig?.incident_thumbnail_annotations ?? false;
  const thumbnailObjectFocus = appConfig?.incident_thumbnail_object_focus ?? "off";
  const thumbnailObjectFocusZoom = appConfig?.incident_thumbnail_object_focus_zoom ?? 1;
  const [listLink] = useState(() => linkedIncidentList(window.location.search));
  const [activityScope, setActivityScope] = useState(listLink?.scope || null);
  const [priorityFilter, setPriorityFilter] = useState(listLink?.priority || "all");
  const [explainedIncident, setExplainedIncident] = useState(null);
  const [managingPriority, setManagingPriority] = useState(false);
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);
  const [personLink] = useState(linkedPersonFilters);
  const [eventFilter, setEventFilter] = useState(personLink ? "all" : "object");
  const [incidentCameraFilter, setIncidentCameraFilter] = useState(listLink?.camera || "all");
  const [incidentObjectFilter, setIncidentObjectFilter] = useState(listLink?.object || "all");
  const [incidentZoneFilter, setIncidentZoneFilter] = useState("all");
  const [incidentClassFilter, setIncidentClassFilter] = useState("all");
  // Object classifiers, for the Class filter's names and which objects they work on.
  const [objectClassifiers, setObjectClassifiers] = useState([]);
  const [incidentPersonFilter, setIncidentPersonFilter] = useState(personLink?.personId || "all");
  // Percent. The slider moves the draft; the search follows once it settles.
  const [incidentMinConfidence, setIncidentMinConfidence] = useState(0);
  const [confidenceDraft, setConfidenceDraft] = useState(0);
  // Which incidents to list by review mark. The page opens on what is still to look at.
  const [reviewFilter, setReviewFilter] = useState(personLink ? "all" : listLink?.review || "unreviewed");
  // "reviewed" or "unreviewed" while a mark-all is waiting to be confirmed.
  const [bulkReview, setBulkReview] = useState(null);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [incidentPeople, setIncidentPeople] = useState([]);
  const today = dateKeyForTimeZone(Date.now(), timeZone);
  const [incidentDay, setIncidentDay] = useState(() => {
    const linkedDay = personLink?.day || listLink?.day;
    return linkedDay && linkedDay <= today ? linkedDay : today;
  });
  // Day view by default. A range lists incidentRangeStart through incidentDay.
  const [incidentRangeStart, setIncidentRangeStart] = useState("");
  const incidentRangeActive = Boolean(incidentRangeStart);
  const incidentWindowStart = incidentRangeStart || incidentDay || today;
  // Incidents per day of a range, from the list's first page; null when not known.
  const [incidentDayCounts, setIncidentDayCounts] = useState(null);
  // Ids of the named people seen in the listed days with the chosen cameras
  // and objects; null when not known, and then every named person is offered.
  const [incidentPeopleInScope, setIncidentPeopleInScope] = useState(null);
  const [incidents, setIncidents] = useState([]);
  const [incidentTotal, setIncidentTotal] = useState(0);
  const [incidentFacets, setIncidentFacets] = useState(null);
  const [incidentLoading, setIncidentLoading] = useState(true);
  const [incidentLoadError, setIncidentLoadError] = useState("");
  const [incidentRefreshToken, setIncidentRefreshToken] = useState(0);
  const [semanticIncidentQuery, setSemanticIncidentQuery] = useState("");
  const [semanticIncidentActiveQuery, setSemanticIncidentActiveQuery] = useState("");
  const [semanticIncidentResults, setSemanticIncidentResults] = useState([]);
  const [semanticIncidentLoading, setSemanticIncidentLoading] = useState(false);
  const [semanticIncidentError, setSemanticIncidentError] = useState("");
  const semanticIncidentRequestRef = useRef(null);
  // Person attribute filters apply at once, like the other filter checks; any
  // ticked attribute makes the list a semantic search of person crops.
  const [incidentAttributes, setIncidentAttributes] = useState([]);
  const [semanticStatus, setSemanticStatus] = useState(null);
  const semanticStatusRetryRef = useRef(null);
  const semanticStatusRetryCountRef = useRef(0);
  const nextStatusRetryDelay = () => Math.min(SEMANTIC_STATUS_RETRY_MS * 2 ** semanticStatusRetryCountRef.current++, SEMANTIC_STATUS_RETRY_MAX_MS);
  // Whether the offered attributes were settled at the last check, so a
  // search refused while they were not can run again once they are.
  const attributesWereSettledRef = useRef(false);
  const incidentEventRefreshTimer = useRef(null);
  const pendingRefreshLimit = useRef(0);
  const streamConnected = useRef(false);
  const incidentEvidenceRefreshSequence = useRef(0);
  const {
    incidentDetailCacheRef,
    setIncidentDetails,
    incidentSelectionRequestRef,
    selectedEvent,
    setSelectedEvent,
    incidentPreviewLoading,
    openIncidentOverlay,
    closeIncidentOverlay,
  } = useIncidentDetails();
  const [linkedIncidentError, setLinkedIncidentError] = useState("");
  const [linkedIncidentLoading, setLinkedIncidentLoading] = useState(() => Boolean(incidentLinkParams()));
  const incidentRailListRef = useRef(null);
  const [storedGalleryColumns, setStoredGalleryColumns] = useStoredState("survng.incidentGalleryColumns.v1", 4);
  const galleryColumns = incidentGalleryColumns(storedGalleryColumns);
  // How many incidents the gallery has asked for. Scrolling near the end asks for more.
  // The count belongs to one set of filters. Under any other it starts over, in
  // the same render as the filter change, so a change costs one search and not
  // a first one for the old count followed by a second for the reset.
  const galleryScope = [activityScope?.activity, activityScope?.activity_labels, eventFilter, incidentCameraFilter, incidentObjectFilter, incidentClassFilter, incidentZoneFilter, priorityFilter, incidentPersonFilter,
    incidentMinConfidence, reviewFilter, incidentDay, incidentRangeStart, semanticIncidentActiveQuery, incidentAttributes.join(",")].join("\u0001");
  const [galleryWantedState, setGalleryWantedState] = useState({ scope: galleryScope, count: INCIDENT_GALLERY_CHUNK });
  const galleryWanted = galleryWantedState.scope === galleryScope ? galleryWantedState.count : INCIDENT_GALLERY_CHUNK;
  // Listeners made in an earlier render call this too, so it reads the scope
  // of the latest render rather than the one it was created in.
  const galleryScopeRef = useRef(galleryScope);
  galleryScopeRef.current = galleryScope;
  const setGalleryWanted = (next) => setGalleryWantedState((current) => {
    const scope = galleryScopeRef.current;
    const base = current.scope === scope ? current.count : INCIDENT_GALLERY_CHUNK;
    const count = typeof next === "function" ? next(base) : next;
    return count === base && current.scope === scope ? current : { scope, count };
  });
  const [galleryMoreError, setGalleryMoreError] = useState("");
  const galleryLoadedRef = useRef({ key: "", token: -1, items: [] });
  const galleryGrowthRef = useRef({ count: 0, total: 0, wanted: INCIDENT_GALLERY_CHUNK });
  // The next chunk, fetched before it is needed: { key, token, offset, limit, promise }.
  const galleryAheadRef = useRef(null);
  const warmedImagesRef = useRef([]);
  // Rows to reconcile from the top. Infinity means re-read everything shown.
  const galleryRefreshLimit = useRef(Infinity);
  const galleryRequestRef = useRef(null);
  const refreshPollCountRef = useRef(0);
  const [viewportWidth, setViewportWidth] = useState(() => (typeof window !== "undefined" ? window.innerWidth : 1440));
  const mobileView = isMobileViewport();
  const cameraNameById = useMemo(() => new Map(cameras.map((camera) => [camera.id, camera.name || camera.id])), [cameras]);
  const incidentCameraOptions = incidentFacets?.camera_ids || [];
  const incidentObjectOptions = incidentFacets?.labels || [];
  const incidentZoneOptions = incidentFacets?.zones || [];
  const incidentClassFilterOptions = useMemo(() => incidentClassOptions(incidentFacets?.object_classes || [], objectClassifiers, incidentObjectFilter),
    [incidentFacets?.object_classes, objectClassifiers, incidentObjectFilter]);
  const semanticIncidentActive = Boolean(semanticIncidentActiveQuery) || incidentAttributes.length > 0;
  // Groups change identity only when their content does, so a new status
  // object (polling, resync) does not rebuild chips or re-render tiles.
  const attributeGroupsJson = JSON.stringify(semanticAttributeGroups(semanticStatus));
  const attributeGroups = useMemo(() => JSON.parse(attributeGroupsJson), [attributeGroupsJson]);
  // What is offered now (for hiding stale tags) and the names to show (kept
  // for attributes not offered for a while).
  const offeredAttributeLabels = useMemo(() => semanticAttributeLabels(attributeGroups), [attributeGroups]);
  const knownAttributeLabelsRef = useRef(new Map());
  const attributeLabels = useMemo(() => {
    knownAttributeLabelsRef.current = mergeSemanticAttributeLabels(knownAttributeLabelsRef.current, attributeGroups);
    return knownAttributeLabelsRef.current;
  }, [attributeGroups]);
  const attributesSettled = semanticAttributesSettled(semanticStatus);
  const confidenceApplies = eventFilter !== "motion";
  const activeIncidentFilterCount = [incidentCameraFilter, incidentObjectFilter, incidentClassFilter, incidentZoneFilter, priorityFilter, incidentPersonFilter].filter((value) => value !== "all").length
    + (activityScope ? 1 : 0) + (confidenceApplies && incidentMinConfidence > 0 ? 1 : 0) + (incidentAttributes.length ? 1 : 0);
  const incidentResultSource = semanticIncidentActive ? semanticIncidentResults : incidents;
  const displayedIncidentTotal = semanticIncidentActive ? semanticIncidentResults.length : incidentTotal;
  const displayedIncidentLoading = semanticIncidentActive ? semanticIncidentLoading : incidentLoading;
  const displayedIncidentError = semanticIncidentActive ? semanticIncidentError : incidentLoadError;

  // A linked incident is opened once: afterwards the address is the plain gallery's.
  function forgetIncidentLink() {
    const url = new URL(window.location.href);
    if (INCIDENT_LINK_PARAMS.some((name) => url.searchParams.has(name))) {
      for (const name of INCIDENT_LINK_PARAMS) url.searchParams.delete(name);
      window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    }
  }

  function closeOpenedIncident() {
    const returnTo = incidentReturnPath(window.location.search);
    closeIncidentOverlay();
    if (returnTo) {
      window.location.assign(appUrl(returnTo));
      return;
    }
    forgetIncidentLink();
  }

  // Visual search ranks every match at once; the gallery shows as many as it has asked for.
  const visibleIncidents = semanticIncidentActive ? incidentResultSource.slice(0, galleryWanted) : incidentResultSource;
  const sameIncidentId = (left, right) => left != null && right != null && String(left) === String(right);
  // Tiles are memoized, so they get handlers that never change identity.
  const tileHandlersRef = useRef({});
  const selectTile = useCallback((incident) => tileHandlersRef.current.select(incident), []);
  const previewTile = useCallback((incident) => tileHandlersRef.current.preview(incident), []);
  galleryGrowthRef.current = { count: visibleIncidents.length, total: displayedIncidentTotal, wanted: galleryWanted };
  // Ask for pictures near the size they are shown at, not one large size for every layout.
  const pixelRatio = typeof window !== "undefined" ? window.devicePixelRatio : 1;
  const tileCssWidth = mobileView ? viewportWidth - 40
    : (viewportWidth - FILTER_PANE_WIDTH - 16 - 8 * (galleryColumns - 1)) / galleryColumns;
  // A phone shows one picture per row; past 1.5x the extra detail is not worth the bytes on a mobile link.
  const tileThumbnailWidth = thumbnailWidthFor(tileCssWidth, mobileView ? Math.min(1.5, pixelRatio) : pixelRatio);
  const tileImageRef = useRef({});
  tileImageRef.current = { width: tileThumbnailWidth, columns: mobileView ? 2 : galleryColumns, plain: thumbnailObjectFocus === "off" };

  // Review marks: the checkbox answers at once, then the server confirms.
  const [reviewOverrides, setReviewOverrides] = useState({});
  const [reviewError, setReviewError] = useState("");
  const isReviewed = (incident) => reviewOverrides[String(incident.id)] ?? REVIEWED_VERDICTS.has(incident.review_verdict);
  // The verdict as far as this page knows: a mark made here, or the listed one.
  const knownVerdict = (incident) => {
    const override = reviewOverrides[String(incident.id)];
    return override === undefined ? incident.review_verdict || null : override ? "reviewed" : null;
  };
  const reviewSavesRef = useRef(new Map());
  const reviewConfirmedRef = useRef(new Map());
  const reviewVersion = useRef(0);
  function invalidateReviewPages() {
    reviewVersion.current += 1;
    galleryAheadRef.current = null;
  }
  async function changeReview(incident, checked) {
    const key = String(incident.id);
    setReviewError("");
    setReviewOverrides((current) => ({ ...current, [key]: checked }));
    // Saves for one incident go in the order they were asked for.
    const save = (reviewSavesRef.current.get(key) || Promise.resolve()).then(async () => {
      const response = await fetch(`/api/incidents/${encodeURIComponent(incident.incident_id || incident.id)}/review`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ verdict: checked ? "reviewed" : null }),
      });
      if (!response.ok) throw new Error(response.status === 403 ? "Only an administrator can mark incidents as reviewed." : "Could not save the review mark. Try again.");
      reviewConfirmedRef.current.set(key, checked);
      invalidateReviewPages();
    });
    const settled = save.catch(() => {});
    reviewSavesRef.current.set(key, settled);
    try {
      await save;
    } catch (failure) {
      // Back to the last mark the server accepted here, or else the listed one,
      // unless a later change has replaced this one.
      const confirmed = reviewConfirmedRef.current.get(key);
      setReviewOverrides((current) => {
        if (current[key] !== checked) return current;
        const next = { ...current };
        if (confirmed === undefined) delete next[key]; else next[key] = confirmed;
        return next;
      });
      setReviewError(failure.message || "Could not save the review mark. Try again.");
    } finally {
      if (reviewSavesRef.current.get(key) === settled) reviewSavesRef.current.delete(key);
    }
  }
  const reviewTile = useCallback((incident, checked) => tileHandlersRef.current.review(incident, checked), []);
  // Marking everything shown changes only what needs changing. "Reviewed" leaves
  // alone what is already decided or kept for later; "Unreviewed" clears only a
  // Reviewed mark, never Keep for later or Nothing here.
  const bulkTargets = (target) => visibleIncidents.filter((incident) => {
    if (!(incident.incident_id || incident.id)) return false;
    const verdict = knownVerdict(incident);
    return target === "reviewed" ? verdict === null : verdict === "reviewed";
  });
  async function markAllShown(target) {
    const shown = bulkTargets(target);
    if (!shown.length || bulkBusy) return;
    const checked = target === "reviewed";
    setBulkBusy(true);
    setReviewError("");
    let saved = 0;
    try {
      // The server takes up to 500 at a time; each batch is saved together or not at all.
      for (; saved < shown.length; saved += 500) {
        const batch = shown.slice(saved, saved + 500);
        const response = await fetch("/api/incidents/reviews", {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ incident_ids: batch.map((incident) => incident.incident_id || incident.id), verdict: checked ? "reviewed" : null }),
        });
        if (!response.ok) throw Object.assign(new Error("refused"), { forbidden: response.status === 403 });
        for (const incident of batch) reviewConfirmedRef.current.set(String(incident.id), checked);
        invalidateReviewPages();
        setReviewOverrides((current) => ({ ...current, ...Object.fromEntries(batch.map((incident) => [String(incident.id), checked])) }));
      }
    } catch (failure) {
      setReviewError(failure?.forbidden ? "Only an administrator can mark incidents as reviewed."
        : saved ? `Could not save all the review marks. ${saved} of ${shown.length} were saved.` : "Could not save the review marks. Nothing was changed.");
    } finally {
      if (saved) refreshIncidentEvidence();
      setBulkBusy(false);
      setBulkReview(null);
    }
  }
  // A mark the list now agrees with no longer needs remembering here.
  useEffect(() => {
    setReviewOverrides((current) => {
      const settled = incidents.filter((incident) => !reviewSavesRef.current.has(String(incident.id))
        && current[String(incident.id)] === REVIEWED_VERDICTS.has(incident.review_verdict)
        && (current[String(incident.id)] || !incident.review_verdict));
      if (!settled.length) return current;
      const next = { ...current };
      for (const incident of settled) {
        delete next[String(incident.id)];
        // The list is the reference again; a later failed save falls back to it.
        reviewConfirmedRef.current.delete(String(incident.id));
      }
      return next;
    });
  }, [incidents]);
  // A message about a failed save or link does not outstay the moment.
  useEffect(() => {
    if (!reviewError) return undefined;
    const timer = window.setTimeout(() => setReviewError(""), 8000);
    return () => window.clearTimeout(timer);
  }, [reviewError]);
  useEffect(() => {
    if (!linkedIncidentError) return undefined;
    const timer = window.setTimeout(() => setLinkedIncidentError(""), 8000);
    return () => window.clearTimeout(timer);
  }, [linkedIncidentError]);

  useEffect(() => {
    onAssistantContextChange?.({
      page: "incidents",
      camera_id: incidentFilterValues(incidentCameraFilter).length === 1 ? incidentCameraFilter : "",
      incident_event_id: null,
      filters: {
        day: incidentDay,
        ...(incidentRangeStart ? { start_day: incidentRangeStart } : {}),
        event_type: eventFilter,
        camera: incidentCameraFilter,
        object: incidentObjectFilter,
        zone: incidentZoneFilter,
        priority: priorityFilter,
      },
    });
  }, [eventFilter, incidentCameraFilter, incidentDay, incidentRangeStart, incidentObjectFilter, incidentZoneFilter, priorityFilter, onAssistantContextChange]);

  useEffect(() => {
    const link = incidentLinkParams();
    if (!link) {
      setLinkedIncidentLoading(false);
      return undefined;
    }
    let cancelled = false;
    // A picture opened while the link loads wins over the link.
    const selection = incidentSelectionRequestRef.current;
    setLinkedIncidentLoading(true);
    setLinkedIncidentError("");
    const query = new URLSearchParams(link.incidentId ? { incident_id: link.incidentId } : { event_ids: link.eventIds, gap_seconds: "45" });
    fetch(`/api/incidents/detail?${query}`)
      .then((response) => response.ok ? response.json() : Promise.reject(new Error("Linked incident unavailable")))
      .then((detail) => {
        if (cancelled) return;
        setLinkedIncidentLoading(false);
        if (selection !== incidentSelectionRequestRef.current) return;
        // The gallery behind the preview shows the incident's day and kind.
        const linkedEpoch = new Date(detail.start_at || detail.created_at || 0).getTime();
        if (Number.isFinite(linkedEpoch) && linkedEpoch > 0) {
          setIncidentRangeStart("");
          setIncidentDay(dateKeyForTimeZone(linkedEpoch, timeZone));
        }
        setEventFilter((current) => current === "all" ? current : linkedIncidentEventFilter(detail));
        setSelectedEvent(detail);
      })
      .catch(() => {
        if (cancelled) return;
        setLinkedIncidentLoading(false);
        setLinkedIncidentError("Linked incident unavailable.");
        forgetIncidentLink();
      });
    return () => { cancelled = true; };
  }, [timeZone]);

  useEffect(() => {
    clearLegacyIncidentFilterStorage();
  }, []);

  useEffect(() => {
    if (mobileView) return undefined;
    const rail = incidentRailListRef.current;
    if (!rail) return undefined;
    let resizeTimer;
    function updateRailSize() {
      const rect = rail.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      setViewportWidth(window.innerWidth);
      // A taller or wider list may need more rows.
      loadMoreGalleryIfNearEnd();
    }
    function scheduleResize() {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(updateRailSize, 100);
    }
    scheduleResize();
    const observer = new ResizeObserver(scheduleResize);
    observer.observe(rail);
    return () => { observer.disconnect(); window.clearTimeout(resizeTimer); };
  }, [mobileView]);

  // Arrow keys move between pictures in the gallery; Enter or Space opens one as usual.
  function onGalleryKeyDown(event) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const current = event.target instanceof HTMLElement ? event.target.closest(".live-activity-select") : null;
    if (!current) return;
    const columns = mobileView ? 1 : galleryColumns;
    const tiles = [...event.currentTarget.querySelectorAll(".live-activity-select")];
    const index = tiles.indexOf(current);
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns }[event.key];
    let target = event.key === "Home" ? 0 : event.key === "End" ? tiles.length - 1 : step == null ? null : index + step;
    if (incidentRangeActive && !semanticIncidentActive && (event.key === "ArrowUp" || event.key === "ArrowDown") && index >= 0) {
      // Days start new rows, so a row's length is not a fixed step: go to the
      // nearest picture in the next row up or down.
      target = verticalNeighbour(tiles, index, event.key === "ArrowDown");
    }
    if (target == null || index < 0) return;
    event.preventDefault();
    tiles[Math.max(0, Math.min(tiles.length - 1, target))]?.focus();
  }

  function verticalNeighbour(tiles, index, down) {
    const here = tiles[index].getBoundingClientRect();
    const middle = here.left + here.width / 2;
    let best = index, bestRow = Infinity, bestOffset = Infinity;
    tiles.forEach((tile, position) => {
      const box = tile.getBoundingClientRect();
      const distance = down ? box.top - here.bottom : here.top - box.bottom;
      if (distance < -1) return;
      const offset = Math.abs(box.left + box.width / 2 - middle);
      // Rows are compared by their top edge, to the pixel.
      const row = Math.round(down ? box.top : -box.bottom);
      if (row < bestRow || (row === bestRow && offset < bestOffset)) {
        best = position; bestRow = row; bestOffset = offset;
      }
    });
    return best;
  }

  function loadMoreGalleryIfNearEnd() {
    // The desktop gallery scrolls inside its own list. On a phone the list
    // scrolls too when the layout bounds it, and otherwise the page does.
    const list = incidentRailListRef.current || document.getElementById("incident-results");
    const scroller = list && list.scrollHeight > list.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(list).overflowY)
      ? list : document.scrollingElement;
    const growth = galleryGrowthRef.current;
    if (!scroller) return;
    // Fewer shown than asked for means a load is in flight or has failed.
    if (growth.count >= growth.total || growth.count < growth.wanted) return;
    // Start early: the next incidents are already fetched, so appending them is immediate.
    if (scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight > Math.max(600, scroller.clientHeight * 1.5)) return;
    setGalleryWanted((wanted) => (wanted === growth.wanted ? wanted + INCIDENT_GALLERY_CHUNK : wanted));
  }

  useEffect(() => {
    const frame = window.requestAnimationFrame(() => loadMoreGalleryIfNearEnd());
    return () => window.cancelAnimationFrame(frame);
  }, [incidentResultSource, displayedIncidentTotal, galleryColumns, galleryWanted, semanticIncidentActive]);

  useEffect(() => {
    if (!mobileView) return undefined;
    const onScroll = () => loadMoreGalleryIfNearEnd();
    const onResize = () => setViewportWidth(window.innerWidth);
    // Capture, so a scroll inside the list is heard as well as a page scroll.
    window.addEventListener("scroll", onScroll, { passive: true, capture: true });
    window.addEventListener("resize", onResize);
    return () => { window.removeEventListener("scroll", onScroll, { capture: true }); window.removeEventListener("resize", onResize); };
  }, [mobileView]);

  useEffect(() => {
    if (confidenceDraft === incidentMinConfidence) return undefined;
    const timer = window.setTimeout(() => setIncidentMinConfidence(confidenceDraft), 300);
    return () => window.clearTimeout(timer);
  }, [confidenceDraft, incidentMinConfidence]);

  function refresh() {
    refreshBase();
    refreshIncidentEvidence();
  }

  function refreshIncidentEvidence(limit = Infinity) {
    // Background updates can arrive faster than a search completes. Let it
    // display its results, then reconcile once with the strongest request.
    const active = galleryRequestRef.current;
    if (active) {
      active.refresh = Math.max(active.refresh, limit);
    } else {
      galleryRefreshLimit.current = Math.max(galleryRefreshLimit.current, limit);
      setIncidentRefreshToken((value) => value + 1);
    }
    const sequence = ++incidentEvidenceRefreshSequence.current;
    incidentDetailCacheRef.current.clear();
    // Keep visible evidence until its replacement arrives, including on failure.
    // Drop only inactive details so future selections fetch fresh evidence.
    const selections = [
      [selectedEvent, setSelectedEvent],
    ];
    const retainedQueries = new Set(selections.map(([selection]) => incidentDetailQuery(selection)).filter(Boolean));
    setIncidentDetails((current) => Object.fromEntries(
      Object.entries(current).filter(([query]) => retainedQueries.has(query)),
    ));
    for (const [selection, setSelection] of selections) {
      const query = incidentDetailQuery(selection);
      if (!query) continue;
      incidentDetailCacheRef.current.load(query).then((detail) => {
        if (sequence !== incidentEvidenceRefreshSequence.current) return;
        setIncidentDetails((current) => ({ ...current, [query]: detail }));
        setSelection?.((current) => incidentDetailQuery(current) === query ? detail : current);
      }).catch(() => {
        // SSE reconnect or the fallback poll retries without hiding the selection.
      });
    }
  }

  async function runSemanticIncidentSearch(event, requestedQuery = semanticIncidentQuery, requestedAttributes = incidentAttributes) {
    event?.preventDefault();
    const queryText = String(requestedQuery || "").trim();
    const attributes = normalizeSemanticAttributes(requestedAttributes);
    if (!queryText && !attributes.length) return;
    semanticIncidentRequestRef.current?.abort();
    const controller = new AbortController();
    semanticIncidentRequestRef.current = controller;
    // Only a submit writes the box; a filter change must not erase what is typed.
    if (event) setSemanticIncidentQuery(queryText);
    setSemanticIncidentActiveQuery(queryText);
    setSemanticIncidentResults([]);
    setSemanticIncidentLoading(true);
    setSemanticIncidentError("");
    setEventFilter("object");
    try {
      const nextDay = addDaysToDateKey(incidentDay || today, 1);
      const startEpoch = zonedDateSecondToEpoch(incidentWindowStart, 0, timeZone);
      const endEpoch = zonedDateSecondToEpoch(nextDay, 0, timeZone);
      const response = await fetch("/api/semantic-search", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify(semanticIncidentRequest({
          query: queryText,
          cameraFilter: incidentCameraFilter,
          objectFilter: incidentObjectFilter,
          priorityFilter,
          startAt: new Date(startEpoch * 1000).toISOString(),
          endAt: new Date(endEpoch * 1000).toISOString(),
          attributes,
        })),
      });
      const payload = await response.json();
      if (!response.ok) {
        // Attributes the page thought were offered were refused: check what
        // the server offers now, so the filter list follows it.
        if (attributes.length && [400, 503].includes(response.status)) void loadSemanticStatus();
        throw new Error(apiErrorDetail(payload, "Semantic incident search failed"));
      }
      const hits = Array.isArray(payload.results) ? payload.results : [];
      const hydrated = await mapWithConcurrency(hits, 6, async (hit) => {
        const eventId = Number(hit?.event?.id);
        if (!Number.isInteger(eventId) || eventId <= 0) return null;
        const detailResponse = await fetch(`/api/incidents/by-event/${eventId}`, { signal: controller.signal });
        if (!detailResponse.ok) return null;
        const detail = await detailResponse.json();
        return {
          ...detail,
          semantic_search: {
            query: queryText,
            score: Number(hit.score),
            rank_score: Number(hit.rank_score ?? hit.score),
            match_strength: hit.match_strength || "visual_similarity",
            component_scores: hit.component_scores || null,
            evidence: hit.evidence || null,
            attributes: hit.attributes || null,
            event_id: eventId,
          },
        };
      });
      if (semanticIncidentRequestRef.current !== controller) return;
      // The review and people filters are decided by the list itself, so ask it
      // which of the day's incidents pass them, and for their review marks.
      const listed = new Map();
      const listFilters = new URLSearchParams({ ...activityScope, ...incidentWindowParams(incidentRangeStart, incidentDay || today), time_zone: timeZone, event_type: "object", gap_seconds: "45", compact: "true", limit: "100" });
      // Check the actual hits, including matches beyond the first 1,000 incidents of a busy day.
      const hitIds = [...new Set(hydrated.map((item) => item?.incident_id || item?.id).filter(Boolean))];
      if (incidentCameraFilter !== "all") listFilters.set("camera_id", incidentCameraFilter);
      if (activityScope && incidentObjectFilter !== "all") listFilters.set("object_label", incidentObjectFilter);
      if (reviewFilter !== "all") listFilters.set("review", reviewFilter);
      if (priorityFilter !== "all") listFilters.set("priority", priorityFilter);
      if (incidentPersonFilter !== "all") listFilters.set("person_id", incidentPersonFilter);
      if (incidentClassFilter !== "all") listFilters.set("object_class", incidentClassFilter);
      for (let offset = 0; offset < hitIds.length; offset += 100) {
        listFilters.set("incident_ids", hitIds.slice(offset, offset + 100).join(","));
        const listResponse = await fetch(`/api/incidents/search?${listFilters}`, { signal: controller.signal });
        if (!listResponse.ok) throw new Error("Could not apply the review, people and class filters to the matches.");
        const page = (await listResponse.json()).items || [];
        for (const item of page) listed.set(String(item.incident_id || item.id), item.review_verdict ?? null);
      }
      if (semanticIncidentRequestRef.current !== controller) return;
      // With no review, people or class filter the list only supplies marks, so a match it did not reach is kept.
      const unfiltered = !activityScope && reviewFilter === "all" && incidentPersonFilter === "all" && incidentClassFilter === "all";
      const matchingPriority = priorityFilter === "all" ? hydrated : hydrated.filter((item) => item && priorityFilter.split(",").includes(item.priority || "normal"));
      setSemanticIncidentResults(rankSemanticIncidentDetails(keepListedIncidents(matchingPriority, listed, { keepUnlisted: unfiltered }), incidentZoneFilter, {
        minConfidence: incidentMinConfidence / 100, labels: incidentFilterValues(incidentObjectFilter),
      }));
    } catch (error) {
      if (error?.name !== "AbortError") setSemanticIncidentError(error.message || "Semantic incident search failed");
    } finally {
      if (semanticIncidentRequestRef.current === controller) {
        semanticIncidentRequestRef.current = null;
        setSemanticIncidentLoading(false);
      }
    }
  }

  function resetSemanticIncidentSearch() {
    setSemanticIncidentQuery("");
    setSemanticIncidentActiveQuery("");
    setIncidentAttributes([]);
    clearSemanticIncidentResults();
  }

  // Back to the plain list, keeping what is typed in the search box.
  function clearSemanticIncidentResults() {
    semanticIncidentRequestRef.current?.abort();
    semanticIncidentRequestRef.current = null;
    setSemanticIncidentResults([]);
    setSemanticIncidentLoading(false);
    setSemanticIncidentError("");
  }

  async function loadSemanticStatus() {
    window.clearTimeout(semanticStatusRetryRef.current);
    try {
      const response = await fetch("/api/semantic-search/status");
      if (!response.ok) throw new Error("Search status is unavailable.");
      setSemanticStatus(await response.json());
    } catch {
      // The server may be restarting: keep the last status (plain searches
      // still work) and try again, so the attribute section can appear.
      semanticStatusRetryRef.current = window.setTimeout(() => void loadSemanticStatus(), nextStatusRetryDelay());
    }
  }

  function toggleIncidentAttribute(key) {
    // Like Smart Search, ticking refines what is typed when nothing was searched yet.
    const typed = semanticIncidentQuery.trim();
    if (!semanticIncidentActiveQuery && typed) setSemanticIncidentActiveQuery(typed);
    setIncidentAttributes((current) => toggleSemanticAttribute(current, key));
  }

  // A class that cannot apply to the newly chosen objects is dropped with the change.
  function changeIncidentObjectFilter(next) {
    setIncidentObjectFilter(next);
    setIncidentClassFilter((current) => pruneIncidentClassFilter(current, objectClassifiers, next));
  }

  function clearIncidentFilters() {
    setActivityScope(null);
    setIncidentAttributes([]);
    setIncidentCameraFilter("all");
    setIncidentObjectFilter("all");
    setIncidentClassFilter("all");
    setIncidentZoneFilter("all");
    setPriorityFilter("all");
    setIncidentPersonFilter("all");
    setConfidenceDraft(0);
    setIncidentMinConfidence(0);
  }

  useEffect(() => () => semanticIncidentRequestRef.current?.abort(), []);

  useEffect(() => {
    let cancelled = false;
    // Only names and objects come from here: without it the Class filter
    // still lists the day's classes, by key and for every object.
    fetch("/api/object-classifiers")
      .then((response) => (response.ok ? response.json() : null))
      .then((payload) => { if (!cancelled && payload) setObjectClassifiers(payload.classifiers || []); })
      .catch(() => {});
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    if (semanticIncidentActiveQuery || incidentAttributes.length) {
      runSemanticIncidentSearch(null, semanticIncidentActiveQuery, incidentAttributes);
      return;
    }
    // The last attribute was unticked with nothing typed: back to the list.
    if (semanticIncidentRequestRef.current || semanticIncidentResults.length || semanticIncidentError) clearSemanticIncidentResults();
  }, [incidentAttributes, incidentCameraFilter, incidentDay, incidentRangeStart, incidentObjectFilter, incidentClassFilter, incidentZoneFilter, activityScope, priorityFilter, incidentMinConfidence, incidentPersonFilter, reviewFilter]);

  useEffect(() => {
    void loadSemanticStatus();
    return () => window.clearTimeout(semanticStatusRetryRef.current);
  }, []);
  useEffect(() => {
    // Smart Search starting, or briefly failing to encode attribute prompts:
    // check again until the offered attributes are settled.
    if (attributesSettled) semanticStatusRetryCountRef.current = 0;
    if (!semanticStatus || attributesSettled) return undefined;
    const timer = window.setTimeout(() => {
      if (document.hidden) setSemanticStatus((current) => (current ? { ...current } : current));
      else void loadSemanticStatus();
    }, nextStatusRetryDelay());
    return () => window.clearTimeout(timer);
  }, [semanticStatus, attributesSettled]);
  useEffect(() => {
    // Once settled, drop attributes the server no longer offers. A search
    // refused while they were not settled runs again (a changed attribute
    // list re-runs it through the filter effect above).
    const justSettled = attributesSettled && !attributesWereSettledRef.current;
    attributesWereSettledRef.current = attributesSettled;
    if (!attributesSettled) return;
    const usable = availableSemanticAttributes(attributeGroups, incidentAttributes);
    if (usable.length !== incidentAttributes.length) {
      setIncidentAttributes(usable);
      return;
    }
    if (justSettled && semanticIncidentError && !semanticIncidentRequestRef.current && (semanticIncidentActiveQuery || usable.length)) {
      runSemanticIncidentSearch(null, semanticIncidentActiveQuery, usable);
    }
  }, [attributeGroups, attributesSettled]);

  useAppEvents(({ type, data }) => {
    // After a reconnect the offered attributes may have changed (restart, recalibration).
    // A shared stream may already have connected before this page mounted.
    // Once rows are visible even our first resync can cover missed changes.
    const reconnect = type === "resync" && (streamConnected.current || galleryLoadedRef.current.items.length > 0);
    if (type === "resync") streamConnected.current = true;
    if (reconnect) void loadSemanticStatus();
    if (document.hidden || (type !== "incident" && type !== "object_class_update" && type !== "resync")) return;
    const affectedId = Number(data?.event_id);
    const affectedIncidentId = data?.incident_id;
    const forceReconcile = data?.reason === "operator_correction";
    const affected = (incident) => (
      sameIncidentId(incident?.incident_id || incident?.id, affectedIncidentId)
      || Number(incident?.representative_event_id) === affectedId
      || Number(incident?.id) === affectedId
      || incident?.events?.some((event) => Number(event.id) === affectedId)
      || incident?.event_ids?.some((eventId) => Number(eventId) === affectedId)
    );
    const index = incidents.findLastIndex(affected);
    if (type !== "resync" && !forceReconcile && index < 0 && !affected(selectedEvent) && incidentDay !== today) return;
    // The first connection can race the initial query. Recheck recent cards,
    // extending through the oldest changed card plus a neighbor for overlap.
    // A reconnect or correction can invalidate unrelated rows anywhere.
    const limit = reconnect || forceReconcile ? Infinity : Math.max(16, index + 2);
    pendingRefreshLimit.current = Math.max(pendingRefreshLimit.current, limit);
    if (incidentEventRefreshTimer.current) return;
    incidentEventRefreshTimer.current = window.setTimeout(
      () => {
        incidentEventRefreshTimer.current = null;
        refreshIncidentEvidence(pendingRefreshLimit.current);
        pendingRefreshLimit.current = 0;
      },
      1000,
    );
  }, true, ["incident", "object_class_update"]);

  useEffect(() => () => {
    window.clearTimeout(incidentEventRefreshTimer.current);
    incidentEvidenceRefreshSequence.current += 1;
  }, []);

  useVisiblePolling(
    // The fallback poll re-reads the newest incidents; every fourth one re-reads
    // everything shown, in case an event about an older incident was missed.
    () => refreshIncidentEvidence((refreshPollCountRef.current += 1) % 4 === 0 ? Infinity : INCIDENT_GALLERY_CHUNK),
    INCIDENT_REFRESH_FALLBACK_MS,
    true,
    { immediate: false },
  );

  useEffect(() => {
    if (incidentDay > today) setIncidentDay(today);
    if (incidentRangeStart > today) setIncidentRangeStart(today);
  }, [incidentDay, incidentRangeStart, setIncidentDay, today]);

  useEffect(() => {
    // People offered follow the listed days and the chosen cameras and objects.
    const controller = new AbortController();
    const query = new URLSearchParams({ ...activityScope, ...incidentWindowParams(incidentRangeStart, incidentDay || today), time_zone: timeZone });
    if (incidentCameraFilter !== "all") query.set("camera_id", incidentCameraFilter);
    if (incidentObjectFilter !== "all") query.set("object_label", incidentObjectFilter);
    if (incidentClassFilter !== "all") query.set("object_class", incidentClassFilter);
    if (priorityFilter !== "all") query.set("priority", priorityFilter);
    fetch(`/api/incidents/people?${query}`, { signal: controller.signal })
      .then((response) => response.ok ? response.json() : null)
      .then((payload) => {
        if (controller.signal.aborted) return;
        setIncidentPeopleInScope(payload?.complete === true && Array.isArray(payload.person_ids) ? new Set(payload.person_ids.map(String)) : null);
      })
      .catch(() => {
        if (!controller.signal.aborted) setIncidentPeopleInScope(null);
      });
    return () => controller.abort();
  }, [incidentDay, incidentRangeStart, today, timeZone, incidentCameraFilter, incidentObjectFilter, incidentClassFilter, activityScope, priorityFilter]);

  useEffect(() => {
    const controller = new AbortController();
    // People named on the People page (face capture), id and name only.
    fetch("/api/face-names", { signal: controller.signal })
      .then((response) => response.ok ? response.json() : {})
      .then((payload) => {
        if (!controller.signal.aborted) setIncidentPeople(Array.isArray(payload?.people) ? payload.people : []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setIncidentPeople([]);
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    let cancelled = false;
    // A change of filters still supersedes a pending search immediately.
    const request = { refresh: 0 };
    galleryRequestRef.current = request;
    const superseded = new AbortController();
    async function searchPage(filters, limit, offset, signal = superseded.signal) {
      const query = new URLSearchParams(filters);
      query.set("limit", String(limit));
      query.set("offset", String(offset));
      // A stalled request must eventually release any queued refresh.
      const timeout = AbortSignal.timeout(45_000);
      const response = await fetch(`/api/incidents/search?${query}`, {
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      });
      if (!response.ok) throw new Error("Unable to load incidents");
      return response.json();
    }
    // Keep one chunk in hand so reaching the end shows more at once, and start
    // the pictures of its first rows. A failure here is silent: the same
    // request is made again, and reported, when the incidents are needed.
    function fetchAhead(filters, baseKey, offset) {
      const current = galleryAheadRef.current;
      if (current && current.key === baseKey && current.token === incidentRefreshToken && current.offset === offset) return;
      // Fetched for later use, so it outlives the load that asked for it.
      const promise = searchPage(filters, INCIDENT_GALLERY_CHUNK, offset, null).then((payload) => {
        const tile = tileImageRef.current;
        if (tile.plain && galleryAheadRef.current?.promise === promise) {
          warmedImagesRef.current = (payload.items || []).slice(0, tile.columns * 2).map((incident) => {
            const image = new Image();
            image.decoding = "async";
            image.src = eventThumbnailUrl(incident, tile.width);
            return image;
          });
        }
        return payload;
      }).catch(() => null);
      galleryAheadRef.current = { key: baseKey, token: incidentRefreshToken, offset, limit: INCIDENT_GALLERY_CHUNK, promise };
    }
    async function loadGallery(filters) {
      // Committed marks move filtered offsets. Retry the read if even one
      // lands while we wait, including during a refresh or a mark then undo.
      const version = reviewVersion.current;
      const moved = () => reviewFilter !== "all" && (reviewSavesRef.current.size || reviewVersion.current !== version);
      const baseKey = `gallery:${filters}`;
      const loaded = galleryLoadedRef.current;
      const sameList = loaded.key === baseKey && loaded.token === incidentRefreshToken;
      if (sameList && loaded.items.length >= galleryWanted) {
        // Back to a list already held: an interrupted load for other filters left this set.
        setIncidentLoading(false);
        return;
      }
      const previous = loaded.key === baseKey ? loaded.items : [];
      const foregroundLoad = loaded.key !== baseKey;
      function showResults(items, payload, offset, dayCounts, partial = false) {
        galleryLoadedRef.current = { key: baseKey, token: incidentRefreshToken, items, partial, total: Number(payload.total) };
        setIncidents(items);
        // Keep retained review tiles in the displayed total. At a chunk
        // boundary the last unseen server row would otherwise be unreachable.
        const retained = Math.max(0, items.length - offset);
        setIncidentTotal(Math.max(Number(payload.total || 0) + retained, items.length));
        setIncidentFacets(payload.facets ?? null);
        if (dayCounts) setIncidentDayCounts(dayCounts);
        else if (!sameList) setIncidentDayCounts(null);
        setIncidentLoadError("");
      }
      if (foregroundLoad) {
        setIncidentLoading(true);
        setIncidentLoadError("");
      }
      setGalleryMoreError("");
      try {
        // Scrolling adds to the end. A filter change reads again from the top. A
        // routine refresh re-reads the newest incidents and keeps the rest.
        // An incident with a saved mark stays in view until the next refresh but has
        // already left the server's filtered list, so it does not count towards
        // the position to read from.
        const departed = (list) => reviewFilter === "all" ? 0 : list.filter((item) => {
          const marked = reviewConfirmedRef.current.get(String(item.id));
          return marked !== undefined && marked !== (reviewFilter === "reviewed");
        }).length;
        let items = sameList ? loaded.items : [];
        let offset = items.length - departed(items);
        let payload = null;
        // A range's per-day counts come with its first page.
        let dayCounts;
        const refreshLimit = galleryRefreshLimit.current;
        if (!sameList && previous.length && refreshLimit <= 100 && !departed(previous)) {
          const head = await searchPage(filters, refreshLimit || INCIDENT_GALLERY_CHUNK, 0);
          if (cancelled) return;
          if (moved()) return "retry";
          // A burst can push a changed row past the extra neighbor, or the
          // total can reveal a deletion below this page. In either case
          // continue reading from the fresh page instead of reusing the tail.
          const shift = Number(head.total) - loaded.total;
          const merged = mergeIncidentHead(previous, head.items || [], Number(head.total));
          items = merged && shift <= 1 && merged.length - previous.length === shift ? merged : head.items || [];
          payload = head;
          offset = items.length;
          if (head.day_counts) dayCounts = head.day_counts;
        }
        while (items.length < galleryWanted) {
          if (payload && offset >= Number(payload.total || 0)) break;
          // On opening, show the first few rows while the rest of the
          // chunk loads. Keep the usual page size for scrolling and refresh.
          const opening = !loaded.key && items.length === 0;
          const limit = Math.min(opening ? (mobileView ? 8 : 16) : 100, galleryWanted - items.length);
          const ahead = galleryAheadRef.current;
          const prepared = ahead && ahead.key === baseKey && ahead.token === incidentRefreshToken && ahead.offset === offset && ahead.limit === limit
            ? await ahead.promise : null;
          // Filter choices come with the rest of the chunk. A short list
          // still returns its choices with the only request it needs.
          const pageFilters = opening && limit < galleryWanted ? new URLSearchParams(filters) : filters;
          if (pageFilters !== filters) pageFilters.set("defer_facets", "true");
          const result = prepared || await searchPage(pageFilters, limit, offset);
          if (cancelled) return;
          if (moved()) return "retry";
          payload = result;
          if (payload.day_counts) dayCounts = payload.day_counts;
          const page = payload.items || [];
          const seen = new Set(items.map((item) => String(item.id)));
          items = [...items, ...page.filter((item) => !seen.has(String(item.id)))];
          offset += page.length;
          if (page.length < limit || offset >= Number(payload.total || 0)) break;
          if (opening) {
            showResults(items, payload, offset, dayCounts, true);
            setIncidentLoading(false);
          }
        }
        if (!payload) return;
        if (!sameList) {
          items = keepIncidentIdentity(previous, items);
          galleryRefreshLimit.current = 0;
        }
        showResults(items, payload, offset, dayCounts);
        // Prefetch on opening and scrolling only. Background reconciliation
        // invalidates old pages, but need not fetch another unseen chunk.
        if ((foregroundLoad || sameList) && !request.refresh && offset < Number(payload.total || 0)) fetchAhead(filters, baseKey, offset);
      } catch (error) {
        if (cancelled) return;
        const partial = galleryLoadedRef.current.key === baseKey && galleryLoadedRef.current.partial;
        if (foregroundLoad && !partial) {
          galleryLoadedRef.current = { key: "", token: -1, items: [] };
          setIncidents([]);
          setIncidentTotal(0);
          setIncidentLoadError(error.message || "Unable to load incidents");
        } else if (sameList || partial || previous.length < Math.min(galleryWanted, galleryGrowthRef.current.total)) {
          // Keep what is shown; say that the rest did not arrive.
          setGalleryMoreError("Could not load more incidents.");
        }
      } finally {
        // Any run that finishes leaves the list current, including one that
        // returned to filters whose interrupted predecessor set this.
        if (!cancelled) setIncidentLoading(false);
      }
    }
    async function loadIncidentPage() {
      const filters = new URLSearchParams({
        ...activityScope,
        ...incidentWindowParams(incidentRangeStart, incidentDay || today),
        time_zone: timeZone,
        event_type: eventFilter,
        gap_seconds: "45",
      });
      if (incidentCameraFilter !== "all") filters.set("camera_id", incidentCameraFilter);
      if (incidentObjectFilter !== "all") filters.set("object_label", incidentObjectFilter);
      if (priorityFilter !== "all") filters.set("priority", priorityFilter);
      if (incidentZoneFilter !== "all") filters.set("zone", incidentZoneFilter);
      if (incidentPersonFilter !== "all") filters.set("person_id", incidentPersonFilter);
      if (incidentClassFilter !== "all") filters.set("object_class", incidentClassFilter);
      if (confidenceApplies && incidentMinConfidence > 0) filters.set("min_confidence", String(incidentMinConfidence / 100));
      if (reviewFilter !== "all") filters.set("review", reviewFilter);
      // Gallery tiles do not draw the per-event list, which is most of a busy incident's card.
      filters.set("compact", "true");
      do {
        while (reviewFilter !== "all" && reviewSavesRef.current.size) {
          await Promise.all([...reviewSavesRef.current.values()]);
          if (cancelled) return;
        }
      } while (await loadGallery(filters) === "retry" && !cancelled);
    }
    loadIncidentPage().finally(() => {
      if (cancelled) return;
      galleryRequestRef.current = null;
      if (request.refresh) {
        galleryRefreshLimit.current = Math.max(galleryRefreshLimit.current, request.refresh);
        setIncidentRefreshToken((value) => value + 1);
      }
    });
    return () => {
      cancelled = true;
      // Scrolling can supersede a load with a larger request for the same
      // filters. Carry its queued refresh into that read instead of appending
      // to stale rows or reusing a page fetched before the correction.
      if (galleryRequestRef.current === request && request.refresh) {
        galleryRefreshLimit.current = Math.max(galleryRefreshLimit.current, request.refresh);
        galleryLoadedRef.current.token = -1;
        galleryAheadRef.current = null;
      }
      galleryRequestRef.current = null;
      superseded.abort();
    };
  }, [incidentDay, incidentRangeStart, today, timeZone, eventFilter, incidentCameraFilter, incidentObjectFilter, incidentClassFilter, incidentZoneFilter, activityScope, priorityFilter, incidentPersonFilter, incidentMinConfidence, confidenceApplies, reviewFilter, galleryWanted, incidentRefreshToken]);

  useEffect(() => {
    const list = incidentRailListRef.current || document.getElementById("incident-results");
    if (list) list.scrollTop = 0;
  }, [eventFilter, incidentCameraFilter, incidentObjectFilter, incidentClassFilter, incidentZoneFilter, activityScope, priorityFilter, incidentPersonFilter, incidentMinConfidence, reviewFilter, incidentDay, incidentRangeStart]);

  useEffect(() => {
    const context = incidentRecordingContext(selectedEvent);
    if (context) onRecordingContextChange(context);
  }, [selectedEvent?.id, onRecordingContextChange]);

  // On a desktop a picture opens the incident preview; on a phone, the incident's own page.
  function openIncidentPage(incident) {
    window.location.assign(appUrl(`/incidents/${encodeURIComponent(incident.id)}`));
  }
  tileHandlersRef.current = { select: mobileView ? openIncidentPage : openIncidentOverlay, preview: openIncidentOverlay, review: changeReview };

  function shiftIncidentDay(days) {
    const next = addDaysToDateKey(incidentDay || today, days);
    if (next <= today) setIncidentDay(next);
  }

  function showIncidentDay(day) {
    setIncidentRangeStart("");
    setIncidentDay(day);
  }

  function setIncidentRange({ start, end }) {
    setIncidentDay(end);
    setIncidentRangeStart(start);
  }

  function showIncidentRange() {
    // A week ending on the day shown.
    const end = incidentDay || today;
    setIncidentRange(clampIncidentRange(addDaysToDateKey(end, 1 - DEFAULT_INCIDENT_RANGE_DAYS), end, today));
  }

  function incidentDayControl() {
    const day = incidentDay || today;
    const rangeDays = incidentRangeDays(incidentWindowStart, day);
    const step = (direction) => incidentRangeActive
      ? setIncidentRange(shiftIncidentRange(incidentWindowStart, day, direction, today))
      : shiftIncidentDay(direction);
    const previousLabel = incidentRangeActive ? `Previous ${rangeDays} days` : "Previous day";
    const nextLabel = incidentRangeActive ? `Next ${rangeDays} days` : "Next day";
    const previous = <button type="button" className="incident-day-step" onClick={() => step(-1)} aria-label={previousLabel} title={previousLabel}><ChevronLeft size={16} /></button>;
    const next = <button type="button" className="incident-day-step" onClick={() => step(1)} disabled={day >= today} aria-label={nextLabel} title={nextLabel}><ChevronRight size={16} /></button>;
    return (
      <div className={`incident-day-field${incidentRangeActive ? " ranged" : ""}`}>
        <div className="incident-day-head">
          <span>Date</span>
          <div className="incident-day-mode" role="group" aria-label="Date view">
            <button type="button" className={incidentRangeActive ? "" : "active"} aria-pressed={!incidentRangeActive} onClick={() => showIncidentDay(day)}>Day</button>
            <button type="button" className={incidentRangeActive ? "active" : ""} aria-pressed={incidentRangeActive} onClick={() => { if (!incidentRangeActive) showIncidentRange(); }}>Range</button>
          </div>
        </div>
        {incidentRangeActive ? <>
          <label className="incident-range-input"><span>From</span>
            <input type="date" value={incidentWindowStart} max={today} onChange={(event) => event.target.value && setIncidentRange(clampIncidentRange(event.target.value, day, today, "start"))} aria-label="Range start" />
          </label>
          <label className="incident-range-input"><span>To</span>
            <input type="date" value={day} max={today} onChange={(event) => event.target.value && setIncidentRange(clampIncidentRange(incidentWindowStart, event.target.value, today, "end"))} aria-label="Range end" />
          </label>
          <div className="incident-day-stepper">
            {previous}
            <div className="incident-range-presets" role="group" aria-label="Range presets">
              {INCIDENT_RANGE_PRESETS.map((days) => {
                const pressed = day === today && rangeDays === days;
                return <button key={days} type="button" className={pressed ? "active" : ""} aria-pressed={pressed} aria-label={`Last ${days} days`} title={`Last ${days} days`} onClick={() => setIncidentRange(incidentPresetRange(days, today))}>{days}d</button>;
              })}
            </div>
            {next}
          </div>
        </> : (
          <div className="incident-day-stepper">
            {previous}
            <input type="date" value={day} max={today} onChange={(event) => setIncidentDay(event.target.value || today)} aria-label="Incident day" />
            {next}
          </div>
        )}
      </div>
    );
  }

  // Days before the server's in-memory window are read from the database.
  const semanticOlderNote = semanticIncidentQuery.trim() || semanticIncidentActive
    ? semanticOlderReadText(
      semanticSearchOlderRead(semanticStatus, zonedDateSecondToEpoch(incidentWindowStart, 0, timeZone) * 1000),
      (ms) => semanticHorizonDate(ms, timeZone),
    )
    : "";
  const semanticIncidentControl = (
    <div className={`incident-semantic-search ${semanticIncidentActive ? "active" : ""} ${semanticIncidentError ? "error" : ""}`}>
      <form onSubmit={runSemanticIncidentSearch} role="search" aria-label="Semantic incident search">
        <Search size={15} aria-hidden="true" />
        {/* Enter searches; the gallery says when it is searching. */}
        <input type="search" enterKeyHint="search" placeholder="Describe what to find" value={semanticIncidentQuery} onChange={(event) => setSemanticIncidentQuery(event.target.value)} aria-label="Describe incidents to find" disabled={semanticIncidentLoading} />
        {semanticIncidentActive ? <button type="button" className="secondary" onClick={resetSemanticIncidentSearch} aria-label="Reset semantic incident search">Reset</button> : null}
      </form>
      {semanticIncidentError ? <small>{semanticIncidentError}</small> : semanticIncidentActive ? <small>Showing visual matches for {semanticSearchSummary(semanticIncidentActiveQuery, incidentAttributes, attributeLabels)} using the selected {incidentRangeActive ? "days" : "day"} and filters.</small> : null}
      {semanticOlderNote && !semanticIncidentError ? <small className="incident-semantic-older-note">{semanticOlderNote}</small> : null}
    </div>
  );

  // Chips for each semantic match, built once per result set so the
  // memoized tiles are not re-rendered by unrelated page updates.
  const attributeChipsById = useMemo(() => {
    const chips = new Map();
    if (!semanticIncidentActive) return chips;
    const offered = attributesSettled ? offeredAttributeLabels : null;
    for (const incident of semanticIncidentResults) {
      const attributes = incident?.semantic_search?.attributes;
      const keys = personAttributeChipKeys(attributes, { offered, first: incidentAttributes });
      if (!keys.length) continue;
      chips.set(incident.id, {
        element: <PersonAttributeChips attributes={attributes} labels={attributeLabels} offered={offered} first={incidentAttributes} variant="hud" />,
        label: `person attributes ${personAttributeChipText(keys, attributeLabels)}`,
      });
    }
    return chips;
  }, [semanticIncidentActive, semanticIncidentResults, attributeLabels, offeredAttributeLabels, attributesSettled, incidentAttributes]);

  function renderTile(incident) {
    const chips = attributeChipsById.get(incident.id);
    return <IncidentTile key={incident.id} incident={incident} cameraName={cameraNameById.get(incident.camera_id) || incident.camera_id} timeZone={timeZone}
      thumbnailAnnotations={thumbnailAnnotations} thumbnailObjectFocus={thumbnailObjectFocus}
      thumbnailObjectFocusZoom={thumbnailObjectFocusZoom} thumbnailWidth={tileThumbnailWidth} hud
      reviewed={isReviewed(incident)} reviewDisabled={!canCorrectIncident} onReviewChange={reviewTile} onExplainPriority={setExplainedIncident}
      onSelect={selectTile} onOpenOverlay={previewTile}
      hudBadges={chips?.element || null} hudBadgesLabel={chips?.label || ""} />;
  }
  // A range is shown a day at a time, each under its own heading. A day's
  // heading opens that day alone, in the default day view.
  function openIncidentDay(day) {
    showIncidentDay(day);
    const list = incidentRailListRef.current || document.getElementById("incident-results");
    if (list) list.scrollTop = 0;
    window.scrollTo(0, 0);
  }
  function renderGallery() {
    if (!incidentRangeActive || semanticIncidentActive) return visibleIncidents.map(renderTile);
    return groupIncidentsByDay(visibleIncidents, timeZone, incidentWindowStart).flatMap(({ day, incidents: dayIncidents }) => {
      const count = Number(incidentDayCounts?.[day]);
      const label = day === today ? `Today · ${incidentDayLabel(day)}` : incidentDayLabel(day, { weekday: "long" });
      return [
        <div key={`day-${day}`} className="incident-day-heading">
          <h3>{label}</h3>
          {Number.isFinite(count) && count > 0 ? <span>{count} {count === 1 ? "incident" : "incidents"}</span> : null}
          {day ? <button type="button" onClick={() => openIncidentDay(day)} aria-label={`Open ${incidentDayLabel(day, { weekday: "long" })} in day view`}>Open this day</button> : null}
        </div>,
        ...dayIncidents.map(renderTile),
      ];
    });
  }
  // The list covers one day. Its end offers the day before, one step away; a
  // range's end offers to take in the day before its first.
  const earlierDay = addDaysToDateKey(incidentWindowStart, -1);
  const earlierDayLabel = incidentDayLabel(earlierDay, { weekday: incidentRangeActive ? "short" : "long" });
  const canWidenRange = incidentRangeActive && incidentRangeDays(earlierDay, incidentDay || today) <= MAX_INCIDENT_RANGE_DAYS;
  const dayComplete = !semanticIncidentActive && !displayedIncidentLoading && !displayedIncidentError && visibleIncidents.length >= displayedIncidentTotal
    && (!incidentRangeActive || canWidenRange);
  function openEarlierDay() {
    if (incidentRangeActive) {
      setIncidentRangeStart(earlierDay);
      return;
    }
    openIncidentDay(earlierDay);
  }
  // A list still on screen while its replacement loads: say so at once.
  const listUpdating = Boolean(displayedIncidentLoading && visibleIncidents.length);
  const filterStatus = displayedIncidentLoading ? (
    <SearchProgress>{semanticIncidentActive ? "Searching incidents…" : "Filtering incidents…"}</SearchProgress>
  ) : null;
  const galleryStatus = (
    <div className="incident-gallery-status" role="status">
      {reviewError ? <span className="incident-gallery-error">{reviewError}</span> : null}
      {linkedIncidentError ? <span className="incident-gallery-error">{linkedIncidentError}</span> : null}
      {galleryMoreError ? <><span>{galleryMoreError}</span><button type="button" onClick={() => setIncidentRefreshToken((value) => value + 1)}>Retry</button></>
        : displayedIncidentLoading ? null
        : visibleIncidents.length && visibleIncidents.length < displayedIncidentTotal ? <span>Showing {visibleIncidents.length} of {displayedIncidentTotal}. Scroll for more.</span>
        : visibleIncidents.length && semanticIncidentActive ? <span>All {displayedIncidentTotal} {displayedIncidentTotal === 1 ? "match" : "matches"}.</span>
        : visibleIncidents.length ? <span>All {displayedIncidentTotal} {displayedIncidentTotal === 1 ? "incident" : "incidents"} {incidentRangeActive ? "in this range" : "for this day"}.</span> : null}
      {dayComplete ? <button type="button" className="incident-earlier-day" onClick={openEarlierDay}>{incidentRangeActive ? `Add ${earlierDayLabel} to range` : `Earlier: ${earlierDayLabel}`}</button> : null}
    </div>
  );
  // Objects and motion work as the review toggles do: both pressed lists both.
  // Visual search finds objects only, so showing motion as well ends it.
  function changeEventFilter(next) {
    if (next !== "object") {
      resetSemanticIncidentSearch();
      setActivityScope(null);
    }
    setEventFilter(next);
  }
  // Two toggles; both pressed shows everything. One always stays pressed:
  // turning off the only pressed one switches to the other.
  const toggleReviewFilter = (value) => setReviewFilter((current) => {
    const other = value === "reviewed" ? "unreviewed" : "reviewed";
    if (current === "all") return other;
    return current === value ? other : "all";
  });
  const reviewFilterControl = (
    <div className="incident-filter-toggle compact incident-filter-segments" role="group" aria-label="Review filter">
      {[["unreviewed", "Unreviewed"], ["reviewed", "Reviewed"]].map(([value, label]) => {
        const pressed = reviewFilter === value || reviewFilter === "all";
        return <button key={value} type="button" className={pressed ? "active" : ""} aria-pressed={pressed} onClick={() => toggleReviewFilter(value)}>{label}</button>;
      })}
    </div>
  );
  // Marking everything shown changes shared state for many incidents, so it asks first.
  const shownCount = visibleIncidents.length;
  // Closing the prompt puts keyboard focus back on the group's first usable button.
  const bulkGroupRef = useRef(null);
  const bulkWasOpenRef = useRef(false);
  useEffect(() => {
    // Only when focus was left nowhere, or in the group: not taken from where the person went meanwhile.
    const adrift = document.activeElement === document.body || bulkGroupRef.current?.contains(document.activeElement);
    if (bulkWasOpenRef.current && !bulkReview && adrift) (bulkGroupRef.current?.querySelector("button:not(:disabled)") || bulkGroupRef.current)?.focus();
    bulkWasOpenRef.current = Boolean(bulkReview);
  }, [bulkReview]);
  const bulkCount = { reviewed: bulkTargets("reviewed").length, unreviewed: bulkTargets("unreviewed").length };
  const bulkReviewControl = semanticIncidentActive ? null : (
    <div className="incident-bulk-review" role="group" aria-label="Mark all shown" ref={bulkGroupRef} tabIndex={-1}>
      {bulkReview ? <>
        <span>Mark {bulkCount[bulkReview]} shown as {bulkReview}?</span>
        <button key="confirm" type="button" className="primary" disabled={bulkBusy || !bulkCount[bulkReview]} onClick={() => void markAllShown(bulkReview)}>{bulkBusy ? "Saving…" : "Confirm"}</button>
        <button key="cancel" type="button" autoFocus disabled={bulkBusy} onClick={() => setBulkReview(null)}>Cancel</button>
      </> : <>
        <span>Mark all shown</span>
        <button key="reviewed" type="button" disabled={!canCorrectIncident || !bulkCount.reviewed} title="Incidents kept for later are left as they are" onClick={() => setBulkReview("reviewed")}>Reviewed</button>
        <button key="unreviewed" type="button" disabled={!canCorrectIncident || !bulkCount.unreviewed} title="Clears Reviewed marks only" onClick={() => setBulkReview("unreviewed")}>Unreviewed</button>
      </>}
    </div>
  );
  const activityControl = activityScope && (
    <button type="button" className="incident-filter-reset" aria-label="Remove Activity filter"
      title="Show all incidents overlapping the selected days, including background objects"
      onClick={() => setActivityScope(null)}>
      Activity · {activityScope.activity === "night" ? "After hours" : activityScope.activity_labels === "person" ? "People"
        : activityScope.activity_labels ? "Vehicles" : "Started in range"} <X size={14} aria-hidden="true" />
    </button>
  );
  const priorityControl = <PriorityFilter value={priorityFilter} onChange={setPriorityFilter}>
    {canCorrectIncident && <button type="button" onClick={() => setManagingPriority(true)} aria-label="Priority rules">Rules</button>}
  </PriorityFilter>;
  const priorityDialog = explainedIncident
    ? <PriorityExplanation incident={explainedIncident} onClose={() => setExplainedIncident(null)} />
    : managingPriority && canCorrectIncident
      ? <PriorityRulesDialog labels={incidentObjectOptions} timeZone={timeZone} onClose={() => setManagingPriority(false)}
          onChanged={() => refreshIncidentEvidence()} /> : null;
  const confidenceControl = (
    <section className="incident-filter-section incident-filter-confidence">
      <h3 id="incident-confidence-heading">Confidence threshold</h3>
      <input type="range" min={0} max={95} step={5} value={confidenceApplies ? confidenceDraft : 0} disabled={!confidenceApplies} onChange={(event) => setConfidenceDraft(Number(event.target.value))} onPointerUp={(event) => setIncidentMinConfidence(Number(event.currentTarget.value))} onKeyUp={(event) => setIncidentMinConfidence(Number(event.currentTarget.value))} aria-labelledby="incident-confidence-heading" aria-valuetext={confidenceApplies && confidenceDraft > 0 ? `${confidenceDraft}% or higher` : "Any confidence"} style={{ "--fill": `${(confidenceApplies ? confidenceDraft : 0) / 95 * 100}%` }} />
      <div className="incident-filter-confidence-readout">
        <span>{displayedIncidentTotal} {displayedIncidentTotal === 1 ? "result" : "results"}</span>
        <output>{confidenceApplies && confidenceDraft > 0 ? `${confidenceDraft}%` : "Any"}</output>
      </div>
      {!confidenceApplies ? <small>Motion incidents are listed at any confidence.</small>
        : eventFilter === "all" && confidenceDraft > 0 ? <small>Motion-only incidents are listed at any threshold.</small> : null}
    </section>
  );
  // Offered attributes, plus any ticked one not offered now so it can be cleared.
  const attributeSectionGroups = personAttributeGroupsWithSelection(attributeGroups, incidentAttributes, attributeLabels);
  const facetStatus = incidentFacets ? "" : (incidentLoadError || galleryMoreError) ? "Filters unavailable." : "Loading filters…";
  const onTheseDays = incidentRangeActive ? "in these days" : "on this day";
  // Named people seen with the chosen cameras and objects, and any already chosen.
  const chosenPeople = new Set(incidentFilterValues(incidentPersonFilter));
  const offeredIncidentPeople = incidentPeopleInScope
    ? incidentPeople.filter((person) => incidentPeopleInScope.has(String(person.id)) || chosenPeople.has(String(person.id)))
    : incidentPeople;
  const filterLists = (
    <>
      <IncidentFilterChecks title="Cameras" filter={incidentCameraFilter} onChange={setIncidentCameraFilter}
        options={incidentCameraOptions.map((id) => ({ value: id, label: cameraNameById.get(id) || id }))} empty={facetStatus || `No cameras ${onTheseDays}.`} />
      <IncidentFilterChecks title="Objects" filter={incidentObjectFilter} onChange={changeIncidentObjectFilter} columns
        options={incidentObjectOptions.map((label) => ({ value: label, label: label.replaceAll("_", " "), icon: <IncidentObjectIcon label={label} size={19} /> }))} empty={facetStatus || `No objects ${onTheseDays}.`} />
      {confidenceControl}
      <IncidentFilterChecks title="Class" filter={incidentClassFilter} onChange={setIncidentClassFilter} columns
        options={incidentClassFilterOptions} empty={facetStatus || (incidentObjectFilter === "all" ? `No classes ${onTheseDays}.` : `No classes for these objects ${onTheseDays}.`)} />
      <IncidentFilterChecks title="Zones" collapsed filter={incidentZoneFilter} onChange={setIncidentZoneFilter}
        options={incidentZoneOptions.map((zone) => ({ value: zone, label: zone }))} empty={facetStatus || `No zones ${onTheseDays}.`} />
      <IncidentFilterChecks title="People" collapsed filter={incidentPersonFilter} onChange={setIncidentPersonFilter}
        options={offeredIncidentPeople.map((person) => ({ value: String(person.id), label: person.name }))}
        empty={incidentPeople.length ? "No named people in these incidents." : "No named people yet."} />
      {eventFilter !== "motion" && attributeSectionGroups.length
        ? <IncidentAttributeFilter groups={attributeSectionGroups} selected={incidentAttributes} onToggle={toggleIncidentAttribute} />
        : null}
    </>
  );

  if (!mobileView) {
    return (
      <main className="incidents-desktop-page with-inspector gallery-expanded">
        <section className="bento-card incidents-desktop-shell">
          <aside className="incident-filter-pane" aria-label="Incident filters">
            <div className="incident-filter-pane-top">
              <div className="incident-filter-toggle compact incident-filter-segments" role="group" aria-label="Incident type filter">
                {[["object", "Objects", ScanSearch], ["motion", "Motion", Radar]].map(([value, label, Icon]) => {
                  const pressed = eventFilter === value || eventFilter === "all";
                  return <button key={value} type="button" className={pressed ? "active" : ""} aria-pressed={pressed} onClick={() => changeEventFilter(togglePairedFilter(eventFilter, value, ["object", "motion"]))}><Icon size={15} aria-hidden="true" />{label}</button>;
                })}
              </div>
              {reviewFilterControl}
              {priorityControl}
              {activityControl}
              {semanticIncidentControl}
              {incidentDayControl()}
            </div>
            <div className="incident-filter-pane-scroll">
              {filterLists}
            </div>
            <div className="incident-filter-pane-foot incident-toolbar-summary" aria-label={`${activeIncidentFilterCount} active filters`}>
              <button type="button" onClick={clearIncidentFilters} disabled={!activeIncidentFilterCount}>Clear filters{activeIncidentFilterCount ? ` (${activeIncidentFilterCount})` : ""}</button>
            </div>
          </aside>

          <div className="incidents-desktop-workspace">
            <aside className="incident-rail">
              <div className="incident-rail-head">
                {filterStatus || <span className="shown-bubble">{displayedIncidentTotal} {semanticIncidentActive ? "matches" : "shown"}{incidentRangeActive ? ` · ${incidentDaysText(incidentRangeDays(incidentWindowStart, incidentDay || today))}` : ""}</span>}
                {bulkReviewControl}
                <label className="incident-gallery-columns">
                  <span>Per row</span>
                  <input type="range" min={2} max={8} step={1} value={galleryColumns} onChange={(event) => setStoredGalleryColumns(incidentGalleryColumns(event.target.value))} aria-label="Incidents per row" style={{ "--fill": `${(galleryColumns - 2) / 6 * 100}%` }} />
                  <output>{galleryColumns}</output>
                </label>
              </div>
              <div id="incident-results" className={`incident-rail-list${listUpdating ? " updating" : ""}`} aria-busy={displayedIncidentLoading} ref={incidentRailListRef} aria-label="Incidents" onKeyDown={onGalleryKeyDown} onScroll={loadMoreGalleryIfNearEnd} style={{ "--incident-gallery-columns": galleryColumns }}>
                {!visibleIncidents.length && displayedIncidentError ? <div className="empty-state">{displayedIncidentError}</div> : null}
                {visibleIncidents.length ? renderGallery() : null}
                {!displayedIncidentLoading && !displayedIncidentError && !visibleIncidents.length ? (
                  <div className="empty-state">
                    {linkedIncidentLoading
                      ? "Opening linked incident…"
                      : (semanticIncidentActive ? "No semantic matches for the selected filters." : "No other incidents.")}
                  </div>
                ) : null}
              </div>
              {galleryStatus}
            </aside>
          </div>
        </section>
        {priorityDialog}
        {/* The same incident overlay the Live page opens. */}
        {selectedEvent ? <EventOverlay livePreview loading={incidentPreviewLoading} cameraNameById={cameraNameById} event={selectedEvent} events={visibleIncidents}
          timeZone={timeZone} canCorrectIncident={canCorrectIncident} onClose={closeOpenedIncident} onSelect={openIncidentOverlay} onRefresh={refresh} /> : null}
      </main>
    );
  }

  const mobileFiltersActive = Boolean(activeIncidentFilterCount || incidentDay !== today || incidentRangeActive || eventFilter !== "object" || semanticIncidentActive);
  return (
    <main className="bento-grid incidents-grid">
      <section className="bento-card events-zone incidents-page-zone mobile-incidents">
        {/* Like Admin on phones: one slim bar, with filters and bulk review in a side menu. */}
        <header className="incident-mobile-toolbar">
          <button type="button" className="mobile-filter-button" aria-expanded={mobileFiltersOpen} aria-controls="mobile-incident-filters" onClick={() => setMobileFiltersOpen(true)}>
            <PanelLeftOpen size={18} aria-hidden="true" />Menu{mobileFiltersActive ? <span className="mobile-filter-active" aria-label="Filters active" /> : null}
          </button>
          <h2>Incidents</h2>
          {filterStatus && !mobileFiltersOpen ? filterStatus : displayedIncidentTotal ? <small>{displayedIncidentTotal}</small> : null}
        </header>
        <button type="button" className={`incident-mobile-backdrop${mobileFiltersOpen ? " open" : ""}`} aria-label="Close incident menu" tabIndex={-1} onClick={() => setMobileFiltersOpen(false)} />
        <aside id="mobile-incident-filters" className={`incident-mobile-drawer${mobileFiltersOpen ? " open" : ""}`} aria-label="Incident filters" aria-hidden={!mobileFiltersOpen}
          onKeyDown={(event) => { if (event.key === "Escape") setMobileFiltersOpen(false); }}>
          <div className="incident-mobile-drawer-head">
            <strong>Filters</strong>
            {mobileFiltersOpen && filterStatus}
            <button type="button" aria-label="Close incident menu" onClick={() => setMobileFiltersOpen(false)}><X size={18} /></button>
          </div>
        {mobileFiltersOpen ? <div className="event-filter incident-filter-panel">
          <div className="incident-filter-selects">
            <label><span>Activity</span><select value={eventFilter} aria-label="Incident type" onChange={(event) => changeEventFilter(event.target.value)}><option value="object">Objects</option><option value="motion">Motion</option><option value="all">Objects and motion</option></select></label>
            {incidentDayControl()}
          </div>
          {reviewFilterControl}
          {priorityControl}
          {activityControl}
          {semanticIncidentControl}
          <div className="mobile-filter-actions">
            <button type="button" onClick={() => { clearIncidentFilters(); showIncidentDay(today); setEventFilter("object"); resetSemanticIncidentSearch(); }}>Reset filters</button>
            <button type="button" onClick={() => setMobileFiltersOpen(false)}>Done</button>
          </div>
          <div className="mobile-filter-lists">{filterLists}</div>
        </div> : null}
        {mobileFiltersOpen && bulkReviewControl ? <div className="incident-mobile-drawer-review">{bulkReviewControl}</div> : null}
        </aside>
        <div id="incident-results" className={`incident-gallery incident-phone-gallery${listUpdating ? " updating" : ""}`} aria-busy={displayedIncidentLoading} aria-label="Incidents" onKeyDown={onGalleryKeyDown}>
          {!visibleIncidents.length && displayedIncidentError ? <div className="empty-state">{displayedIncidentError}</div> : null}
          {visibleIncidents.length ? renderGallery() : null}
          {!displayedIncidentLoading && !displayedIncidentError && !visibleIncidents.length ? <div className="empty-state">{semanticIncidentActive ? "No semantic matches for the selected filters." : "No incidents match the current filters."}</div> : null}
        </div>
        {galleryStatus}
      </section>
      {priorityDialog}
      {selectedEvent ? <EventOverlay event={selectedEvent} events={visibleIncidents} timeZone={timeZone} canCorrectIncident={canCorrectIncident} onClose={closeOpenedIncident} onSelect={openIncidentOverlay} onRefresh={refresh} /> : null}
    </main>
  );
}
