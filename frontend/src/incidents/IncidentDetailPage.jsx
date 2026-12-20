import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Camera, ChevronLeft, ChevronRight, Download, ImageOff, Info, Pentagon, Play, RefreshCw, Sparkles } from "lucide-react";
import { eventCoverEpoch, incidentGalleryFrames, incidentEvidenceFrames } from "../incidentNavigation.mjs";
import { appUrl, fetch, recordingsHref } from "../shared/api.js";
import { formatDateTime, formatTimeOnly } from "../shared/format.js";
import { eventSnapshotDownloadUrl, eventSnapshotUrl, eventThumbnailUrl, recordingPreviewUrl } from "../shared/mediaUrls.js";
import { observationBoxStyle, incidentEpisodeClips } from "../incidentScene.mjs";
import {
  boxFindsSimilar, cardIdentities, epochOf, estimatedBox, findObservation, followSegments, formatSpan, frameBoxes, incidentAssistantContext, incidentStoryTitle,
  nearestObservation, objectBestObservation, objectName, observationSnapshotUrl, reviewKeyAction, reviewPosition, sameObservationFrame, snapshotDownloadEvent,
  storyObjects, storyline,
} from "../incidentStory.mjs";
import { IncidentRecordingPlayer } from "./IncidentRecordingPlayer.jsx";
import { ReplayAnalysisControls, ReplayAnalysisStats } from "./IncidentReplayAnalysis.jsx";
import { PriorityBadge } from "./PriorityBadge.jsx";
import { PriorityExplanation, PriorityRulesDialog } from "./IncidentPriority.jsx";
import { sightingRuleSeed } from "../incidentPriority.mjs";
import { IncidentAiReview } from "./IncidentAiReview.jsx";
import { IncidentSections } from "./IncidentSections.jsx";
import { IncidentTechnicalDetails } from "./IncidentTechnicalDetails.jsx";
import { usePictureZoom } from "./usePictureZoom.js";
import { useViewportQuery } from "../shared/hooks.js";
import { ZoneLayer, drawableZones } from "../shared/evidence.jsx";
import { depthReplayConfigured, replayModeAvailability, segmentReplayTracking, tracksControlState } from "../objectTrackReplay.mjs";
import { visualSearchObjects } from "../visualSearch.mjs";
import { relatedIncidentThumbnailPath } from "../relatedIncidents.mjs";
import { trailSubjects } from "../incidentTrail.mjs";
import { IncidentSpeechPanel } from "./IncidentSpeech.jsx";
import { CorrectPanel, ObjectCards, PathPanel, ObservedObjectsPanel } from "./IncidentStoryObjects.jsx";
import { IncidentPeople } from "../people/IncidentPeople.jsx";
import { useIncidentStill } from "./useIncidentStill.js";
import "./incident-detail.css";
import "./incident-story.css";

const VERDICTS = [
  { verdict: "reviewed", label: "Reviewed", key: "E" },
  { verdict: "keep", label: "Keep for later", key: "F" },
  { verdict: "nothing_here", label: "Nothing here", key: "X" },
];

const NEARBY_SECONDS = 2;
const SAME_MOMENT_SECONDS = 0.1;
const NO_DETECTIONS = [];

function eventThumbnail(eventId, revision, evidenceRevision) {
  if (!eventId) return "";
  const url = eventThumbnailUrl({ id: eventId, evidence_revision: evidenceRevision }, 1280, 85);
  return `${url}&revision=${encodeURIComponent(revision)}`;
}

function recordingCandidate(cameraId, epoch, source) {
  return { src: recordingPreviewUrl(encodeURIComponent(cameraId), epoch, source, { width: 1280, exact: true }), epoch, source };
}

function nearbyStill(observations, cameraId, epoch) {
  const candidates = observations.filter((observation) => observationSnapshotUrl(observation)
    && Math.abs(epochOf(observation.captured_at) - epoch) <= NEARBY_SECONDS);
  return nearestObservation({ observations: candidates }, epoch, cameraId);
}

function savedCandidate(observation) {
  return { src: observationSnapshotUrl(observation), epoch: epochOf(observation?.captured_at), observation };
}

function stillCandidates({ cameraId, epoch, saved, nearby }) {
  const frames = [];
  if (saved.src) frames.push(saved);
  if (cameraId && Number.isFinite(epoch)) {
    frames.push(recordingCandidate(cameraId, epoch, "main"), recordingCandidate(cameraId, epoch, "live"));
  }
  if (nearby.src && nearby.src !== saved.src) frames.push(nearby);
  return frames;
}

function StillImage({ still, label, onLoad }) {
  const [stage, setStage] = useState(still.thumbnail ? "thumbnail" : "original");
  return <>
    {stage !== "original" && <img src={appUrl(still.thumbnail)} alt={label}
      onLoad={(event) => { onLoad(event); setStage("upgrading"); }}
      onError={() => setStage("original")} />}
    {stage !== "thumbnail" && <img src={appUrl(still.src)} alt={label}
      style={stage === "upgrading" ? { display: "none" } : undefined}
      onLoad={(event) => { onLoad(event); setStage("original"); }}
      onError={stage === "original" ? still.onError : undefined} />}
  </>;
}

// A still frame with every object's box from the same capture, colored by object.
// A box whose sighting can be searched is a button: it opens Find similar for
// that sighting, as the sighting card's Find similar button does.
function StillFrame({ still, anchor, boxes, selectedId, legacyBoxes, label, onCover, cameraId = "", zones = null, onBoxSelect = null, onImageSize = null }) {
  // Once loaded, the picture's own shape wins. The detection frame can have
  // another one (a 4:3 analysis stream beside a 16:9 recording), and fitting
  // the picture to that stretched it sideways. Boxes are fractions of the
  // frame, so they stay on their subjects either way.
  // Until the next picture loads, the last picture from the same camera is
  // the best guess for its shape, so the frame does not flash to the
  // detection frame's shape and back on every change.
  const [natural, setNatural] = useState(null);
  // Scroll to zoom, drag to pan and double-click to reset, as the incident viewer did.
  const { zoom, handlers, ref: pictureRef } = usePictureZoom({ enabled: still.status !== "loading" && still.status !== "unavailable", resetKey: still.src });
  const loaded = natural?.src === still.src ? natural : null;
  const guess = loaded || (still.width && still.height ? null : natural?.cameraId === cameraId ? natural : null);
  const width = guess?.width || Number(still.width || anchor?.detection_frame_width || legacyBoxes?.[0]?.detection_frame_width) || 16;
  const height = guess?.height || Number(still.height || anchor?.detection_frame_height || legacyBoxes?.[0]?.detection_frame_height) || 9;
  if (still.status === "loading") return <span role="status" className="incident-detail-image-empty story-frame-empty">Loading recording frame…</span>;
  if (still.status === "unavailable") return <div className="incident-detail-image-empty story-frame-empty"><ImageOff size={28} />Image unavailable
    {onCover ? <button type="button" onClick={onCover}>Original Incident</button> : null}</div>;
  const zoomed = zoom.scale > 1;
  return <div ref={pictureRef} className={`story-frame-image${zoomed ? " zoomed" : ""}`} {...handlers}
    title={zoomed ? "Drag to pan. Double-click or double-tap to reset zoom." : "Scroll or pinch to zoom."}
    style={{ aspectRatio: `${width} / ${height}`, "--frame-w": width, "--frame-h": height, ...(zoomed ? { transform: `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})` } : {}) }}>
    <StillImage key={still.src} still={still} label={label}
      onLoad={(event) => {
        const image = event.currentTarget;
        if (image.naturalWidth <= 0 || image.naturalHeight <= 0) return;
        setNatural({ src: still.src, cameraId, width: image.naturalWidth, height: image.naturalHeight });
        onImageSize?.({ src: still.src, width: image.naturalWidth, height: image.naturalHeight });
      }} />
    {boxes.map(({ object, observation }) => {
      const style = observationBoxStyle(observation);
      if (!style) return null;
      const dimmed = selectedId != null && String(object.id) !== String(selectedId);
      return <span key={observation.id} className={`story-box ${object.kind}${dimmed ? " dimmed" : ""}${observation.estimated ? " estimated" : ""}`} style={style}>
        <span>{objectName(object)}{object.kind === "uncertain" ? "? · uncertain" : ""}{observation.estimated ? " · estimated" : ""}</span>
        {onBoxSelect && boxFindsSimilar(object) ? <button type="button" className="story-box-hit" aria-label={`Find similar to ${objectName(object)}`}
          title={`Find incidents similar to this ${objectName(object).toLowerCase()}`} onClick={() => onBoxSelect(object)} /> : null}
      </span>;
    })}
    {(legacyBoxes || []).map((item, index) => {
      const style = observationBoxStyle(item);
      return style ? <span key={`legacy-${index}`} className={`story-box ${item.label === "person" ? "person" : "other"}`} style={style}><span>{objectName(item)}</span></span> : null;
    })}
    {zones?.length ? <ZoneLayer zones={zones} frameWidth={width} frameHeight={height} /> : null}
  </div>;
}

// The phone layout's playback controls: a drawer under the video that slides
// open when playback starts and closed when it stops, so the video above it
// never moves. ``onSlot`` receives the element the controls render in.
function PlaybackDrawer({ open, onSlot }) {
  const drawerRef = useRef(null);
  const slotRef = useRef(null);
  const openRef = useRef(open);
  openRef.current = open;
  const openHeight = useRef(0);
  // Where an interrupted slide had got to, so the next one starts there.
  const resumeFrom = useRef(null);
  const mounted = useRef(false);
  const closing = useRef(false);
  const ghost = useRef(null);
  const removeGhost = useCallback(() => {
    ghost.current?.remove();
    ghost.current = null;
  }, []);
  const setSlot = useCallback((element) => {
    slotRef.current = element;
    onSlot(element);
  }, [onSlot]);

  // The player and its controls go as playback stops: keep a frozen, inert
  // copy of the controls in the drawer while it slides shut.
  useEffect(() => {
    const slot = slotRef.current;
    if (!slot) return undefined;
    const observer = new MutationObserver((records) => {
      if (openRef.current || !closing.current || ghost.current) return;
      const removed = records.flatMap((record) => [...record.removedNodes]).find((node) => node.nodeType === Node.ELEMENT_NODE);
      if (!removed) return;
      removed.setAttribute("inert", "");
      removed.setAttribute("aria-hidden", "true");
      slot.appendChild(removed);
      ghost.current = removed;
    });
    observer.observe(slot, { childList: true });
    return () => {
      observer.disconnect();
      removeGhost();
    };
  }, [removeGhost]);

  useLayoutEffect(() => {
    const drawer = drawerRef.current;
    if (!drawer) return undefined;
    if (open) removeGhost();
    // A drawer created mid-playback (the phone layout began) simply shows open.
    if (!mounted.current) {
      mounted.current = true;
      return undefined;
    }
    const animated = getComputedStyle(drawer).transitionDuration.split(",").some((value) => parseFloat(value) > 0);
    const from = resumeFrom.current ?? (open ? 0 : openHeight.current);
    resumeFrom.current = null;
    const to = open ? drawer.scrollHeight : 0;
    if (!animated || from === to) return undefined;
    closing.current = !open;
    // Animate between explicit heights, then let CSS size the open drawer
    // (height: auto) so a resize or a wrapped row still fits. The start is
    // placed without a transition: by now the drawer already has its new
    // class, and closing would otherwise start from the closed height.
    drawer.style.transition = "none";
    drawer.style.height = `${from}px`;
    void drawer.offsetHeight;
    drawer.style.transition = "";
    drawer.style.height = `${to}px`;
    let settled = false;
    const settle = (event) => {
      if (settled || (event && event.target !== drawer)) return;
      settled = true;
      closing.current = false;
      drawer.style.height = "";
      removeGhost();
    };
    drawer.addEventListener("transitionend", settle);
    const fallback = window.setTimeout(settle, 600);
    return () => {
      drawer.removeEventListener("transitionend", settle);
      window.clearTimeout(fallback);
      if (!settled) resumeFrom.current = drawer.getBoundingClientRect().height;
      closing.current = false;
      drawer.style.height = "";
    };
  }, [open, removeGhost]);

  useLayoutEffect(() => {
    const drawer = drawerRef.current;
    if (!open || !drawer) return undefined;
    // Its height while open, for the closing slide once the controls are gone.
    const remember = () => { openHeight.current = drawer.scrollHeight; };
    remember();
    const observer = new ResizeObserver(remember);
    observer.observe(drawer.firstElementChild);
    return () => observer.disconnect();
  }, [open]);
  return <div ref={drawerRef} className={`story-frame-drawer${open ? " open" : ""}`} aria-hidden={open ? undefined : true}>
    <div ref={setSlot} className="story-frame-playback" />
  </div>;
}

// Keep the following sighting cards in step with changes inside the selected card.
function SmoothAside({ children, ...props }) {
  const aside = useRef(null);
  const last = useRef(null);
  const observer = useRef(null);
  const observed = useRef(null);
  useLayoutEffect(() => {
    if (typeof ResizeObserver === "undefined") return undefined;
    observer.current = new ResizeObserver(() => {
      const element = aside.current;
      if (!element) return;
      const running = element.getAnimations().find((animation) => animation.id === "story-aside-height");
      // Mid-roll, carry on from where the panel is now towards the new height.
      const previous = running ? element.getBoundingClientRect().height : last.current;
      running?.cancel();
      const next = element.getBoundingClientRect().height;
      last.current = next;
      if (previous == null || Math.abs(next - previous) < 2 || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
      const animation = element.animate([{ height: `${previous}px`, overflow: "hidden" }, { height: `${next}px`, overflow: "hidden" }],
        { duration: 240, easing: "cubic-bezier(.22,.61,.36,1)" });
      animation.id = "story-aside-height";
    });
    return () => { observer.current?.disconnect(); observer.current = null; observed.current = null; };
  }, []);
  // The panel inside is replaced when its kind changes; follow it, without a new observer per render.
  useLayoutEffect(() => {
    const content = aside.current?.firstElementChild || null;
    if (!observer.current || content === observed.current) return;
    if (last.current == null) last.current = aside.current.getBoundingClientRect().height;
    if (observed.current) observer.current.unobserve(observed.current);
    observed.current = content;
    if (content) observer.current.observe(content);
  });
  return <aside ref={aside} {...props}>{children}</aside>;
}

function SightingDetails({ incident, object, objects, cameraName, timeZone, frameCamera, canCorrect, similarRequest, onOpenEvent, onCorrected, onSetPriority }) {
  const ruleSeed = canCorrect ? sightingRuleSeed(incident, object, frameCamera) : null;
  const findSimilar = similarRequest?.objectId === object.id ? similarRequest : null;
  const [correcting, setCorrecting] = useState(object.kind === "uncertain" && !findSimilar);
  const content = useRef(null);
  const focusAfterSwitch = useRef(false);
  useEffect(() => {
    if (findSimilar) setCorrecting(false);
  }, [findSimilar?.key]);

  function switchView(next) {
    focusAfterSwitch.current = true;
    setCorrecting(next);
  }

  useLayoutEffect(() => {
    const panel = content.current;
    const target = correcting ? panel.querySelector("h2") : panel.querySelector("button[data-correct]") || panel.querySelector("h2");
    if (focusAfterSwitch.current) {
      if (target.tagName === "H2") target.tabIndex = -1;
      target.focus({ preventScroll: true });
      focusAfterSwitch.current = false;
    }
    let active = true;
    const frame = requestAnimationFrame(async () => {
      const disclosure = panel.closest(".story-sighting-panel");
      const animations = [...disclosure.getAnimations(), ...panel.firstElementChild.getAnimations()];
      await Promise.allSettled(animations.map((animation) => animation.finished));
      if (active && !panel.closest("[inert]")) {
        target.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
      }
    });
    return () => { active = false; cancelAnimationFrame(frame); };
  }, [correcting, findSimilar?.key]);

  return <div ref={content}>
    <SmoothAside className="story-sighting-context" aria-label="Selected sighting">
      {correcting
        ? <CorrectPanel incident={incident} object={object} objects={objects} cameraName={cameraName} timeZone={timeZone}
          canCorrect={canCorrect} onCorrected={onCorrected} onDone={() => switchView(false)} />
        : <PathPanel object={object} cameraName={cameraName} timeZone={timeZone} activeCameraId={frameCamera} canCorrect={canCorrect}
          similarRequest={findSimilar} onSetPriority={ruleSeed ? () => onSetPriority(ruleSeed) : null} onCorrect={() => switchView(true)} onOpenEvent={onOpenEvent} />}
    </SmoothAside>
  </div>;
}

function localDay(epoch, timeZone) {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date(epoch * 1000));
  const get = (type) => parts.find((part) => part.type === type)?.value;
  return `${get("year")}-${get("month")}-${get("day")}`;
}

function dayLabel(epoch, timeZone) {
  return new Intl.DateTimeFormat("en-US", { timeZone, weekday: "short", month: "short", day: "numeric" }).format(new Date(epoch * 1000));
}

export function safeDecode(value) {
  try { return decodeURIComponent(value); } catch { return value; }
}

function routeState() {
  const params = new URLSearchParams(window.location.search);
  const match = window.location.pathname.match(/\/incidents\/(incident-[^/]+)\/?$/);
  return { id: match ? safeDecode(match[1]) : null, review: params.get("review") === "1" };
}

export function IncidentDetailPage({ incidentId, timeZone, canCorrectIncident = false, onAssistantContextChange = null }) {
  const [faceNames, setFaceNames] = useState([]);
  // Scene object id -> names from face capture (faces bound to that tracked person).
  const [faceObjects, setFaceObjects] = useState({});
  const [currentId, setCurrentId] = useState(incidentId);
  const [reviewRequested, setReview] = useState(() => routeState().review);
  // Review mode is for those who can record verdicts.
  const review = reviewRequested && canCorrectIncident;
  // Loaded data remembers which incident it belongs to, so a render right
  // after navigation never pairs the new incident with the previous details.
  const [loaded, setLoaded] = useState(null);
  const data = loaded?.id === currentId ? loaded.payload : null;
  // A correction response merges only into the incident it was made on.
  const updateIncident = (detail, forId) => setLoaded((current) => (current && current.id === forId
    ? { ...current, payload: { ...current.payload, incident: { ...current.payload.incident, ...detail } } } : current));
  const currentIdRef = useRef(incidentId);
  const incidentRevisionRef = useRef(0);
  incidentRevisionRef.current = Number(data?.incident?.revision) || 0;
  const titleRef = useRef(null);
  const topRef = useRef(null);
  const frameElementRef = useRef(null);
  const sightingsHeadingRef = useRef(null);
  const focusTitleRef = useRef(false);
  const [error, setError] = useState("");
  const [missing, setMissing] = useState(false);
  const [retry, setRetry] = useState(0);
  const [cameraNames, setCameraNames] = useState(() => new Map());
  const [selectedId, setSelectedId] = useState(null);
  const [expandedSection, setExpandedSection] = useState("ai-review");
  const [cursor, setCursor] = useState(null);
  // On phones the playback controls slide out in a drawer under the video, out of the picture.
  const compactFrame = useViewportQuery("(max-width: 760px)");
  const [playbackControlsSlot, setPlaybackControlsSlot] = useState(null);
  // On phones the HUD's tool rows keep their still-image height during playback
  // (they lose the play, zones and snapshot buttons), so the camera and time
  // chips and the video below them do not jump up.
  const [hudTools, setHudTools] = useState(null);
  const stillToolsHeight = useRef(0);
  // A lock left from an earlier phone-width session would be stale.
  useEffect(() => { if (!compactFrame) stillToolsHeight.current = 0; }, [compactFrame]);
  const [playback, setPlayback] = useState(null);
  useLayoutEffect(() => {
    const tools = hudTools;
    if (playback || !compactFrame || !tools) return undefined;
    // Measured only while the still shows; playback then holds this height.
    const measure = () => { stillToolsHeight.current = tools.offsetHeight; };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(tools);
    return () => observer.disconnect();
  }, [playback, compactFrame, hudTools]);
  const [notice, setNotice] = useState(null);
  const [queue, setQueue] = useState(null);
  const [queueRevision, setQueueRevision] = useState(0);
  const [showPriority, setShowPriority] = useState(false);
  const [ruleSeed, setRuleSeed] = useState(null);
  const [reviewBusy, setReviewBusy] = useState(false);
  const [reviewError, setReviewError] = useState("");
  const [selectedFrame, setSelectedFrame] = useState(null);
  const zone = timeZone || Intl.DateTimeFormat().resolvedOptions().timeZone;
  // Replay analysis, zones and related incidents, from the old incident viewer.
  const [appConfig, setAppConfig] = useState(null);
  const [analysisMode, setAnalysisMode] = useState("clean");
  // The Observed objects panel owns the incident's analysis; Tracks asks it to start.
  const [trackAnalysis, setTrackAnalysis] = useState(null);
  const [depthLayer, setDepthLayer] = useState("both");
  const [analysisStats, setAnalysisStats] = useState(null);
  const [zonesVisible, setZonesVisible] = useState(false);
  const [similarRequest, setSimilarRequest] = useState(null); // { objectId, key } from a box click
  const [imageSize, setImageSize] = useState(null); // the shown picture's loaded size

  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/cameras", { signal: controller.signal }).then((response) => response.ok ? response.json() : []).then((cameras) => {
      setCameraNames(new Map((Array.isArray(cameras) ? cameras : []).map((camera) => [camera.id, camera.name || camera.id])));
    }).catch(() => {});
    // Camera zones and whether depth replay is set up. Without it those controls stay off.
    fetch("/api/config", { signal: controller.signal }).then((response) => response.ok ? response.json() : null).then(setAppConfig).catch(() => {});
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const restore = () => {
      const state = routeState();
      if (state.id) setCurrentId(state.id);
      setReview(state.review);
    };
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, []);

  useEffect(() => {
    setMissing(false); setError("");
    currentIdRef.current = currentId;
    setSelectedId(null); setExpandedSection("ai-review"); setCursor(null); setPlayback(null); setNotice(null); setReviewError(""); setSelectedFrame(null);
    setFaceNames([]);
    setFaceObjects({}); // the next incident's faces are looked up afresh
    setSimilarRequest(null); setImageSize(null); setShowPriority(false); setRuleSeed(null);
  }, [currentId]);

  useEffect(() => {
    let alive = true;
    let busy = false;
    const controller = new AbortController();
    async function load() {
      if (busy || document.hidden) return;
      busy = true;
      try {
        const response = await fetch(`/api/incidents/notification/${encodeURIComponent(currentId)}`, { signal: controller.signal });
        if (response.status === 404) {
          if (alive) { setMissing(true); setLoaded(null); setError(""); }
          return;
        }
        if (!response.ok) throw new Error("Incident request failed");
        const result = await response.json();
        if (alive) {
          // A poll that started before a correction saved must not undo it.
          setLoaded((current) => (current?.id === currentId && Number(current.payload?.incident?.revision) > Number(result?.incident?.revision)
            ? current : { id: currentId, payload: result }));
          setError(""); setMissing(false);
        }
      } catch (failure) {
        if (alive && failure.name !== "AbortError") setError("Could not refresh this incident. Check your connection and try again.");
      } finally { busy = false; }
    }
    void load();
    const timer = window.setInterval(load, 5000);
    document.addEventListener("visibilitychange", load);
    window.addEventListener("online", load);
    return () => {
      alive = false;
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", load);
      window.removeEventListener("online", load);
    };
  }, [currentId, retry]);

  const incident = data?.incident;
  const notification = data?.notification;
  const cameraName = useCallback((id) => cameraNames.get(id) || (id === incident?.camera_id ? data?.camera_name : null) || id || "Camera",
    [cameraNames, data?.camera_name, incident?.camera_id]);
  const objects = useMemo(() => storyObjects(incident), [incident]);
  const assistantContext = useMemo(() => incidentAssistantContext(incident),
    [incident?.incident_id, incident?.representative_event_id, incident?.events?.[0]?.id, incident?.camera_id]);
  useEffect(() => {
    onAssistantContextChange?.(assistantContext);
  }, [assistantContext, onAssistantContextChange]);
  const observations = useMemo(() => objects.flatMap((object) => object.observations || []), [objects]);
  const selected = objects.find((object) => String(object.id) === String(selectedId)) || null;
  // A correction or a refresh can remove the selected object; then nothing is selected.
  const focusId = selected ? selectedId : null;
  const subjects = useMemo(() => trailSubjects(objects, objectName), [objects]);
  // The incident's own events are its frames in the trail, never candidates.
  const incidentEventKey = (incident?.event_ids || (incident?.events || []).map((event) => event.id)).join(",");
  const incidentEventIds = useMemo(() => (incidentEventKey ? incidentEventKey.split(",").map(Number) : []), [incidentEventKey]);
  const [startEpoch, endEpoch] = useMemo(() => {
    const start = epochOf(incident?.start_at) || Number(incident?.start_epoch);
    const end = epochOf(incident?.end_at) || Number(incident?.last_epoch);
    if (start && end) return [start, end];
    const bounds = storyline(incident, objects);
    return [start || bounds.start, end || bounds.end];
  }, [incident, objects]);
  const day = incident && Number.isFinite(startEpoch) && startEpoch > 0 ? localDay(startEpoch, zone) : "";

  useEffect(() => {
    if (!day) return undefined;
    const controller = new AbortController();
    fetch(`/api/incidents/review-queue?${new URLSearchParams({ day, time_zone: zone })}`, { signal: controller.signal })
      .then((response) => response.ok ? response.json() : null).then((result) => setQueue(result)).catch(() => {});
    return () => controller.abort();
  }, [day, zone, queueRevision]);
  const position = reviewPosition(queue, incident?.incident_id || currentId);

  const titleId = incident?.incident_id;
  const titleRevision = incident?.revision;
  const titleRequest = useRef(null);
  const [generatedTitle, setGeneratedTitle] = useState(null);
  const [titleFeedback, setTitleFeedback] = useState(null);
  const applyGeneratedTitle = useCallback((result) => {
    if (result?.status !== "ready" || !result.title || result.incident_id !== titleId ||
        result.current === false || Number(result.revision) !== Number(titleRevision)) return false;
    setGeneratedTitle(result);
    setTitleFeedback(null);
    return true;
  }, [titleId, titleRevision]);
  useEffect(() => () => {
    titleRequest.current?.abort();
    titleRequest.current = null;
  }, [currentId, titleId, titleRevision]);

  async function generateTitle() {
    if (!titleId || titleRequest.current) return;
    const controller = new AbortController();
    titleRequest.current = controller;
    const scope = { id: titleId, revision: titleRevision };
    setTitleFeedback({ ...scope, loading: true });
    try {
      const response = await fetch(`/api/incidents/${encodeURIComponent(titleId)}/title`, { signal: controller.signal });
      if (!response.ok) throw new Error("AI title unavailable");
      const result = await response.json();
      if (controller.signal.aborted) return;
      if (!applyGeneratedTitle(result)) {
        const messages = {
          disabled: "AI incident titles are disabled.",
          failed: result.message,
          skipped: "No observations or images available to title yet.",
          ready: "The incident has changed. Try again in a minute.",
          busy: "AI title service is busy. Try again shortly.",
          pending: "AI title service is busy. Try again shortly.",
        };
        setTitleFeedback({ ...scope, message: messages[result.status] || "AI title unavailable" });
      }
    } catch {
      if (!controller.signal.aborted) setTitleFeedback({ ...scope, message: "AI title unavailable" });
    } finally {
      if (titleRequest.current === controller) titleRequest.current = null;
    }
  }

  const navigate = useCallback((id, nextReview = review) => {
    if (!id) return;
    const url = appUrl(`/incidents/${encodeURIComponent(id)}${nextReview ? "?review=1" : ""}`);
    window.history.pushState(null, "", url);
    focusTitleRef.current = true;
    setReview(nextReview);
    setCurrentId(id);
  }, [review]);

  function toggleReview() {
    const next = !review;
    window.history.replaceState(null, "", appUrl(`/incidents/${encodeURIComponent(currentId)}${next ? "?review=1" : ""}`));
    setReview(next);
    setReviewError("");
  }

  async function decide(verdict) {
    if (!incident?.incident_id || reviewBusy) return;
    const requestedFor = currentId;
    setReviewBusy(true); setReviewError("");
    try {
      const response = await fetch(`/api/incidents/${encodeURIComponent(incident.incident_id)}/review`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ verdict }),
      });
      if (!response.ok) throw new Error(response.status === 403 ? "Only an administrator can record a verdict." : "Could not save the verdict. Try again.");
      setQueueRevision((value) => value + 1);
      const updated = queue && { ...queue, items: queue.items.map((item) => item.incident_id === incident.incident_id ? { ...item, verdict } : item) };
      if (updated) setQueue(updated);
      // Only act if the person is still reviewing the incident they decided.
      if (currentIdRef.current !== requestedFor || !reviewRef.current) return;
      if (!updated) { setReviewError("Verdict saved. The review queue is unavailable; use Next to continue."); return; }
      const target = reviewPosition(updated, incident.incident_id).nextUndecided;
      if (target) navigate(target, true);
      else setReviewError("Every incident on this day has a verdict.");
    } catch (failure) {
      if (currentIdRef.current === requestedFor) setReviewError(failure.message);
    } finally { setReviewBusy(false); }
  }

  const reviewRef = useRef(review);
  reviewRef.current = review;
  const keyHandler = useRef(null);
  keyHandler.current = (event) => {
    if (!review || ruleSeed || showPriority) return;
    const action = reviewKeyAction(event);
    if (!action) return;
    event.preventDefault();
    if (reviewBusy) return; // a verdict in flight decides where to go next
    if (action === "next") navigate(position.next, true);
    else if (action === "previous") navigate(position.previous, true);
    else if (canCorrectIncident) void decide(action);
  };
  useEffect(() => {
    const listener = (event) => keyHandler.current?.(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  useEffect(() => {
    if (!notice) return undefined;
    const timer = window.setTimeout(() => setNotice(null), 4000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  const relatedEventId = selectedFrame?.relatedEventId;
  const [relatedEvent, setRelatedEvent] = useState(null);
  useEffect(() => {
    if (!relatedEventId) return;
    const controller = new AbortController();
    fetch(`/api/events/${encodeURIComponent(relatedEventId)}`, { signal: controller.signal })
      .then((response) => response.ok ? response.json() : null)
      .then((event) => { if (!controller.signal.aborted) setRelatedEvent(event); })
      .catch(() => { if (!controller.signal.aborted) setRelatedEvent(null); });
    return () => controller.abort();
  }, [relatedEventId]);

  const cover = incident?.snapshot_observation_id ? findObservation(objects, incident.snapshot_observation_id)?.observation : null;
  const coverEvent = incident?.events?.find((event) => String(event.id) === String(incident.representative_event_id));
  const coverEpoch = epochOf(cover?.captured_at || incident?.snapshot_captured_at) || eventCoverEpoch(coverEvent || incident) || startEpoch;
  const revision = notification?.revision || incident?.end_at || 0;
  const selectedAnchor = selected && (cover && frameBoxes([selected], cover).length ? cover : objectBestObservation(selected));
  const targetCamera = selectedFrame?.cameraId || selectedAnchor?.camera_id || selected?.intervals[0]?.camera_id || cover?.camera_id || coverEvent?.camera_id || incident?.camera_id;
  const targetEpoch = selectedFrame ? selectedFrame.epoch : epochOf(selectedAnchor?.captured_at) || selected?.intervals[0]?.start || coverEpoch;
  const coverStill = cover ? savedCandidate(cover) : {
    src: eventSnapshotUrl(incident, revision),
    thumbnail: !incident?.snapshot_url ? eventThumbnail(incident?.representative_event_id, revision, incident?.evidence_revision) : "",
    epoch: coverEpoch,
    legacy: true,
  };
  const isCover = !selected;
  const sharedStill = selectedAnchor && !observationSnapshotUrl(selectedAnchor)
    ? observations.find((item) => observationSnapshotUrl(item) && sameObservationFrame(item, selectedAnchor)) : null;
  const saved = isCover ? coverStill : savedCandidate(sharedStill || selectedAnchor);
  const nearby = savedCandidate(nearbyStill(selected?.observations || [], targetCamera, targetEpoch));
  const candidates = selectedFrame ? [selectedFrame, selectedFrame.fallback].filter(Boolean)
    : stillCandidates({ cameraId: targetCamera, epoch: targetEpoch, saved, nearby });
  const still = useIncidentStill(playback ? [] : candidates);
  const anchor = still.observation;
  const shownBoxes = frameBoxes(objects, anchor);
  // A recording frame between analysed frames has no box of its own. Keep the
  // followed object marked with an estimate, shown as one.
  const estimate = selected && still.status === "ready" && !still.legacy
    && !shownBoxes.some(({ object }) => String(object.id) === String(selected.id))
    ? estimatedBox(selected, targetCamera, still.epoch ?? targetEpoch) : null;
  const boxes = estimate ? [...shownBoxes, { object: selected, observation: estimate }] : shownBoxes;
  const boxEvent = still.kind === "retained" || still.kind === "snapshot" ? still.event
    : still.legacy ? (incident?.objects ? incident : coverEvent)
      : relatedEventId && Number(relatedEvent?.id) === Number(relatedEventId) ? relatedEvent : null;
  const snapshotObjects = visualSearchObjects(boxEvent).filter((item) => item.label !== "face");
  const legacyBoxes = snapshotObjects.filter((item) => item.box);
  // Recording frames may be between analyzed samples. Only a matching decoded
  // timestamp on the same camera and stream establishes an observation.
  const recordingDetections = useMemo(() => {
    const frames = new Map();
    for (const object of objects) {
      for (const observation of object.observations || []) {
        const source = observation.image?.source || observation.frame_source;
        if (source !== "recorded_main" && source !== "recorded_live") continue;
        const stamp = epochOf(observation.captured_at);
        if (!Number.isFinite(stamp) || observation.image?.analyzed_frame === false || observation.frame_timestamp_exact === false) continue;
        const key = `${observation.camera_id}/${source}/${Math.round(stamp * 1000)}`;
        if (!frames.has(key)) frames.set(key, []);
        frames.get(key).push({ id: observation.id, label: object.label, observations: [observation] });
      }
    }
    return frames;
  }, [objects]);
  const recordingObjectsAt = useCallback((cameraId, source, epoch) => recordingDetections.get(
    `${cameraId}/recorded_${source}/${Math.round(epoch * 1000)}`,
  ) || NO_DETECTIONS, [recordingDetections]);
  const [playbackObjects, setPlaybackObjects] = useState(NO_DETECTIONS);
  const onVideoFrame = useCallback((cameraId, source, epoch) => {
    setPlaybackObjects(Number.isFinite(epoch) ? recordingObjectsAt(cameraId, source, epoch) : NO_DETECTIONS);
  }, [recordingObjectsAt]);
  function displayedObjects() {
    if (playback) return playbackObjects;
    if (still.status !== "ready" || imageSize?.src !== still.src) return NO_DETECTIONS;
    if (anchor?.image?.analyzed_frame === false) return NO_DETECTIONS;
    if (anchor) return objects.flatMap((object) => {
      const observation = object.observations?.find((item) => item.image?.analyzed_frame !== false && sameObservationFrame(item, anchor));
      return observation ? [{ id: object.id, label: object.label, observations: [observation] }] : [];
    });
    if (still.source && Number.isFinite(still.actual)) return recordingObjectsAt(targetCamera, still.source, still.actual);
    return snapshotObjects.map((object) => ({ label: object.label, confidence: object.snapshot_detection_confidence ?? object.confidence }));
  }
  const frameCamera = playback ? playback.segments[playback.index]?.cameraId : targetCamera;
  const shownEpoch = playback && Number.isFinite(cursor) ? cursor : (still.epoch ?? targetEpoch);
  let mode = selected ? `Following ${objectName(selected)}` : "Best frame";
  if (still.status === "ready" && still.source) {
    mode = still.actual == null ? "Recording frame · approximate time"
      : Math.abs(still.actual - targetEpoch) >= SAME_MOMENT_SECONDS ? "Nearby recording frame" : "Recording frame";
  } else if (still.status === "ready" && Math.abs(still.epoch - targetEpoch) >= SAME_MOMENT_SECONDS) {
    mode = "Nearby saved frame";
  } else if (still.status === "ready" && selected && selected.observations?.length === 1) {
    mode = "Only supporting image";
  }
  if (selected && still.status === "ready" && still.source) mode = `Following ${objectName(selected)} · ${mode.charAt(0).toLowerCase()}${mode.slice(1)}`;

  if (selectedFrame) mode = still.frameLabel || selectedFrame.frameLabel;

  function segmentsFor(object) {
    if (object) return followSegments(object, { start: startEpoch, end: endEpoch });
    return incidentEpisodeClips(incident).filter((episode) => episode.clip)
      .map((episode) => ({ cameraId: episode.camera_id, episodeId: episode.episode_id, start: episode.clip.start_epoch, end: episode.clip.last_epoch }));
  }
  const canPlay = segmentsFor(selected).length > 0;

  function startFollowing() {
    const segments = segmentsFor(selected);
    if (!segments.length) return;
    setSelectedFrame(null);
    setPlaybackObjects(NO_DETECTIONS);
    setCursor(segments[0].start);
    setPlayback({ segments, index: 0, initialEpoch: null, key: Date.now() });
  }

  function stopPlayback() {
    // The still frame shows its own moment again, not the last playhead.
    setPlayback(null);
    setCursor(null);
  }

  function playbackEnded(skipped = false) {
    const current = playback;
    if (!current) return;
    const next = current.index + 1;
    if (next >= current.segments.length) { stopPlayback(); return; }
    const from = current.segments[current.index].cameraId;
    const to = current.segments[next].cameraId;
    if (skipped) setNotice({ text: `No recording on ${cameraName(from)}; ${from !== to ? `switched to ${cameraName(to)}` : "moving on"}`, key: Date.now() });
    else if (from !== to) setNotice({ text: `Switched from ${cameraName(from)}`, key: Date.now() });
    setPlaybackObjects(NO_DETECTIONS);
    setPlayback({ ...current, index: next, initialEpoch: Math.max(current.segments[next].start, current.segments[current.index].end - 2), key: Date.now() });
  }

  function selectObject(id) {
    setSelectedFrame(null);
    setSelectedId(id);
    if (id != null) setExpandedSection("sightings");
    setSimilarRequest(null);
    setPlayback(null);
    setCursor(null);
    setNotice(null);
  }

  function findSimilarFromBox(object) {
    selectObject(object.id);
    setSimilarRequest({ objectId: object.id, key: Date.now() });
  }

  const evidenceFrames = useMemo(() => {
    if (!incident) return [];
    const seen = new Set();
    const events = [...(incident.events || [])].sort((a, b) => new Date(a.created_at) - new Date(b.created_at));
    const existing = events.flatMap((event) => incidentEvidenceFrames(event).map((frame) => {
      const cameraId = event.camera_id || incident.camera_id;
      const retained = frame.kind !== "snapshot" && nearbyStill(observations, cameraId, frame.epoch);
      const eventEpoch = eventCoverEpoch(event);
      const thumbnail = eventThumbnail(event.id, revision);
      const timeLabel = (epoch) => formatDateTime(new Date(epoch * 1000).toISOString(), zone);
      const src = frame.kind === "snapshot"
        ? thumbnail : recordingCandidate(cameraId, frame.epoch, "main").src;
      const fallback = retained
        ? { ...savedCandidate(retained), frameLabel: "Saved frame", label: `Saved frame · ${timeLabel(epochOf(retained.captured_at))}` }
        : frame.kind === "snapshot" ? null
          : Math.abs(eventEpoch - frame.epoch) <= NEARBY_SECONDS
            ? { src: thumbnail, event, kind: "snapshot", epoch: eventEpoch, frameLabel: "Saved frame", label: `Saved frame · ${timeLabel(eventEpoch)}` }
            : { ...recordingCandidate(cameraId, frame.epoch, "live"), frameLabel: "Sub-stream frame", label: `Sub-stream frame · ${timeLabel(frame.epoch)}` };
      const approximate = frame.kind === "recording" ? "around " : "";
      return { ...frame, event, cameraId, src, source: frame.kind === "recording" ? "main" : undefined, fallback, frameLabel: frame.label, label: `${frame.label} · ${approximate}${timeLabel(frame.epoch)}` };
    }));
    const gallery = incidentGalleryFrames(incident).map((frame) => ({ ...frame, cameraId: frame.event.camera_id || incident.camera_id, epoch: frame.epoch ?? epochOf(frame.event.created_at), frameLabel: frame.label, src: `${frame.event.snapshot_url}?width=1280&quality=85`, label: `${frame.label} · ${formatDateTime(frame.event.created_at, zone)}` }));
    return [...existing, ...gallery].filter((frame) => (seen.has(frame.src) ? false : (seen.add(frame.src), true)));
  }, [incident, observations, revision, zone]);

  const ongoing = ["active", "new", "updated"].includes(notification?.state || incident?.state);
  const identityNames = notification?.people || (incident?.identities || []).map((item) => item?.name).filter(Boolean);
  // Names from face capture join the incident's own identities.
  const people = [...new Set([...identityNames, ...faceNames])];
  // The first incident payload includes its saved title. A just-completed generation
  // remains usable while a poll started before that save is still in flight.
  const useGeneratedTitle = generatedTitle?.incident_id === titleId && generatedTitle?.title &&
    Number(generatedTitle.revision) >= Number(incident?.ai_title_revision ?? 0);
  const providerTitle = useGeneratedTitle ? generatedTitle.title : incident?.ai_title;
  const providerRevision = useGeneratedTitle ? generatedTitle.revision : incident?.ai_title_revision;
  const titleCurrent = Boolean(providerTitle) && Number(providerRevision) === Number(titleRevision);
  const titleResult = titleFeedback?.id === titleId && titleFeedback?.revision === titleRevision ? titleFeedback : null;
  const title = providerTitle || (incident ? incidentStoryTitle(incident, { cameraName, objects, people, fallback: notification?.summary || "" }) : "");
  const titleAction = titleResult?.loading ? "Generating AI incident title…" : titleCurrent ? "AI incident title generated" :
    providerTitle ? "Update AI incident title" : "Generate AI incident title";
  const cardNames = cardIdentities(objects, incident?.identities);
  const cameraCount = new Set((incident?.episodes || []).map((episode) => episode.camera_id).concat(incident?.episodes?.length ? [] : [incident?.camera_id])).size;
  const crumbDay = Number.isFinite(startEpoch) ? dayLabel(startEpoch, zone) : "";
  const timelineHref = recordingsHref({ cameraId: frameCamera, epoch: Number.isFinite(shownEpoch) ? shownEpoch : startEpoch, source: still.source || "main" });
  const segment = playback?.segments[playback.index];
  // Replay analysis follows the segment playing, or the one Play would start.
  const replaySegment = segment || segmentsFor(selected)[0] || null;
  const replayTracking = useMemo(() => segmentReplayTracking(incident, replaySegment),
    [incident, replaySegment?.cameraId, replaySegment?.episodeId, replaySegment?.start, replaySegment?.end]);
  const depthConfigured = depthReplayConfigured(appConfig);
  // A mode the current recording cannot show replays clean; the choice is kept for the next one.
  // Tracks is shown as chosen only with tracks to show or tracking under way:
  // a recording that could merely be tracked replays clean until asked.
  const replayTracks = tracksControlState(replayTracking?.object_tracking, trackAnalysis?.state, replaySegment?.cameraId);
  const replayModeOffered = analysisMode === "tracks" ? replayTracks.stored || replayTracks.running
    : replayModeAvailability(replayTracking?.object_tracking, depthConfigured)[analysisMode]?.enabled;
  const replayMode = replayModeOffered ? analysisMode : "clean";
  const replayModeLabel = { tracks: "Tracks", ai: "AI detection", depth: "Depth" }[replayMode];
  const frameZones = drawableZones((appConfig?.cameras || []).find((camera) => camera.id === frameCamera)?.zones);
  const relatedAnchorId = Number(incident?.representative_event_id) || Number((incident?.events || [])[0]?.id) || null;
  const snapshotEvent = snapshotDownloadEvent(incident);
  const snapshotHref = selectedFrame ? (still.status === "ready" ? appUrl(still.src) : "")
    : snapshotEvent ? eventSnapshotDownloadUrl(snapshotEvent) : "";
  // Technical details list the boxes on the picture shown and its event's trigger.
  const technicalEvent = {
    trigger_source: (selectedFrame ? selectedFrame.event : coverEvent || incident)?.trigger_source,
    objects: [...boxes.map(({ object, observation }) => ({ label: objectName(object), box: observation.box })),
      ...(legacyBoxes || []).map((item) => ({ label: item.label, box: item.box }))],
  };
  function showFrame(frame) {
    selectObject(null);
    setSelectedFrame(frame);
    frameElementRef.current?.focus({ preventScroll: true });
    frameElementRef.current?.scrollIntoView({ block: "start" });
  }

  function showRelated(match) {
    showFrame({
      relatedEventId: match.event_id,
      src: relatedIncidentThumbnailPath(match.event_id, 1280, 85),
      cameraId: match.camera_id,
      epoch: match.epoch,
      frameLabel: "Related incident",
    });
  }

  const hasDetails = Boolean(data && !missing);
  const errorNotice = error ? <div className="incident-detail-notice" role="alert"><span>{error}{data ? " Showing the last received details." : ""}</span><button onClick={() => setRetry((value) => value + 1)}><RefreshCw size={16} />Retry</button></div> : null;

  useLayoutEffect(() => {
    const top = topRef.current;
    if (!top) return undefined;
    const page = top.parentElement;
    const measure = () => page.style.setProperty("--story-top-height", `${top.getBoundingClientRect().height}px`);
    const observer = new ResizeObserver(measure);
    measure();
    observer.observe(top);
    return () => {
      observer.disconnect();
      page.style.removeProperty("--story-top-height");
    };
  }, [hasDetails]);

  useEffect(() => {
    if (!title) return;
    document.title = `${title} · SurvNG`;
    if (focusTitleRef.current) {
      focusTitleRef.current = false;
      titleRef.current?.focus();
    }
  }, [title, titleId]);

  return <main className="incident-story-page">
    {!hasDetails ? errorNotice : null}
    {missing ? <section className="incident-detail-empty"><ImageOff size={36} /><h1>Incident unavailable</h1><p>The incident may have expired or been removed.</p><button onClick={() => setRetry((value) => value + 1)}>Try again</button><a href={appUrl("/incidents")}>All incidents</a></section>
      : !data ? (!error && <section className="incident-detail-empty" aria-busy="true">Loading incident…</section>)
        : <>
          <div className="story-top" ref={topRef}>
            {errorNotice}
            <header className="story-header">
              <div className="story-heading">
                <nav className="story-crumb" aria-label="Breadcrumb">
                  {review ? <span><span className="story-wide-label">Review mode · </span>{position.index >= 0 ? `${position.index + 1} of ${position.total} · ` : ""}{crumbDay}</span>
                    : <><a href={appUrl("/incidents")}>Incidents</a><span aria-hidden="true"> / </span><span>{crumbDay}</span></>}
                </nav>
                <div className="story-title-row">
                  <h1 ref={titleRef} tabIndex={-1}>{title}</h1>
                  {titleId && <button type="button" className="story-title-ai" aria-label={titleAction} title={providerTitle || titleResult?.loading ? titleAction : "Generate a title using scene facts and available incident images"}
                    disabled={Boolean(titleResult?.loading || titleCurrent)} onClick={generateTitle}>
                    <Sparkles size={15} aria-hidden="true" />
                  </button>}
                </div>
                <p className="story-meta">
                  <time dateTime={incident.start_at}>{formatTimeOnly(startEpoch, zone)}</time> – <time dateTime={incident.end_at}>{formatTimeOnly(endEpoch, zone)}</time>
                  <span>· {formatSpan(endEpoch - startEpoch)}{cameraCount > 1 ? ` · ${cameraCount} cameras` : ""}</span>
                  <PriorityBadge incident={incident} onExplain={() => setShowPriority(true)} />
                  {ongoing ? <span className="story-status">Ongoing</span> : null}
                  <span role="status" className={titleResult?.message || titleResult?.loading ? "story-ai-note" : "sr-only"}>
                    {titleResult?.message || (titleResult?.loading ? "Generating AI title…" : providerTitle ? `AI title generated: ${providerTitle}` : "")}
                  </span>
                </p>
              </div>
              <div className="story-header-actions">
                <button type="button" className="story-nav-button" aria-label="Previous" disabled={!position.previous} onClick={() => navigate(position.previous)}><ChevronLeft size={16} aria-hidden="true" /><span>Previous</span></button>
                <button type="button" className="story-nav-button" aria-label="Next" disabled={!position.next} onClick={() => navigate(position.next)}><span>Next</span><ChevronRight size={16} aria-hidden="true" /></button>
                <a className="story-button" aria-label="View in Timeline" href={timelineHref}><span className="story-wide-label">View in </span>Timeline</a>
                {ongoing ? <a className="story-button" href={appUrl(`/?camera=${encodeURIComponent(incident.camera_id)}`)}><Camera size={16} />Live view</a> : null}
                {canCorrectIncident ? <button type="button" className="story-review-toggle" aria-label={review ? "Exit review" : "Review mode"} aria-pressed={review} onClick={toggleReview}>{review ? "Exit review" : <>Review<span className="story-wide-label"> mode</span></>}</button> : null}
              </div>
            </header>

            {review ? <section className="story-review-bar" aria-label="Review">
              <div className="story-review-progress">
                <span>{position.remaining} left {day === localDay(Date.now() / 1000, zone) ? "today" : `on ${crumbDay}`}<span className="story-wide-label"> · J and K move without deciding</span></span>
                <div className="story-progress" role="img" aria-label={`${position.decided} of ${position.total} decided`}><div style={{ width: `${position.total ? 100 * position.decided / position.total : 0}%` }} /></div>
              </div>
              {VERDICTS.map((item) => {
                const current = position.index >= 0 && queue?.items[position.index]?.verdict === item.verdict;
                return <button key={item.verdict} type="button" className={`story-verdict ${item.verdict}`} aria-pressed={current} disabled={reviewBusy} onClick={() => void decide(item.verdict)} aria-label={item.label} aria-keyshortcuts={item.key}>
                  {item.label}<kbd>{item.key}</kbd></button>;
              })}
              {reviewError ? <p role="alert" className="story-review-message">{reviewError}</p> : null}
            </section> : null}
          </div>

          <div className="story-layout">
            <section ref={frameElementRef} tabIndex={-1} className={`story-frame${playback ? " playing" : ""}`} aria-label="Incident evidence">
              <div className="story-frame-media">{/* Media alone in its slot: the player is remounted per camera. */}
              {playback && segment ? <IncidentRecordingPlayer key={playback.key} cameraId={segment.cameraId} startEpoch={segment.start} endEpoch={segment.end}
                initialEpoch={playback.initialEpoch} timeZone={zone} autoPlay onPlayhead={setCursor} onVideoFrame={onVideoFrame} onEnded={playbackEnded} onClose={stopPlayback}
                analysisMode={replayMode} depthLayer={depthLayer} trackingEvent={replayTracking} onAnalysisStats={setAnalysisStats}
                controlsContainer={compactFrame ? playbackControlsSlot : null}
                onUnavailable={() => { if (playback.index + 1 < playback.segments.length) playbackEnded(true); }}
                camera={(appConfig?.cameras || []).find((camera) => camera.id === segment.cameraId) || null} />
                : <StillFrame still={still} anchor={anchor} boxes={boxes} selectedId={focusId} legacyBoxes={legacyBoxes}
                  label={`${selectedFrame?.frameLabel || "Incident"} at ${cameraName(frameCamera)}`} cameraId={String(frameCamera || "")} onCover={!isCover ? () => selectObject(null) : null}
                  zones={zonesVisible ? frameZones : null} onBoxSelect={findSimilarFromBox} onImageSize={setImageSize} />}
              </div>
              <div className="story-frame-hud">
                <div className="story-frame-chips">
                  <span className="story-frame-chip strong">{cameraName(frameCamera)}</span>
                  <span className="story-frame-chip"><time dateTime={Number.isFinite(shownEpoch) ? new Date(shownEpoch * 1000).toISOString() : undefined}>{formatTimeOnly(shownEpoch, zone)}</time> · {playback ? (selected ? `Following ${objectName(selected)}` : "Playing incident") : mode}</span>
                  {playback && replayModeLabel ? <span className="story-frame-chip replay-mode">{replayModeLabel}</span> : null}
                </div>
                <div ref={setHudTools} className="story-frame-tools" style={playback && compactFrame && stillToolsHeight.current ? { minHeight: stillToolsHeight.current } : undefined}>
                  {selectedFrame ? <button type="button" onClick={() => selectObject(null)}>Original Incident</button> : null}
                  {!playback ? <button type="button" className="story-play" disabled={!canPlay} onClick={startFollowing}>
                    <Play size={16} fill="currentColor" />{selected ? `Follow ${objectName(selected)}` : "Play incident"}</button> : null}
                  {canPlay ? <ReplayAnalysisControls key={JSON.stringify([currentId, replaySegment?.cameraId, replaySegment?.episodeId])}
                    tracking={replayTracking?.object_tracking} analysisMode={replayMode} depthLayer={depthLayer} depthConfigured={depthConfigured}
                    analysis={trackAnalysis?.state} cameraId={replaySegment?.cameraId} onStartTracking={trackAnalysis?.start}
                    onAnalysisModeChange={(next) => { setAnalysisMode(next); setAnalysisStats(null); }} onDepthLayerChange={setDepthLayer} /> : null}
                  {!playback && <>
                    {frameZones.length ? <button type="button" aria-pressed={zonesVisible} onClick={() => setZonesVisible((visible) => !visible)}
                      title={zonesVisible ? "Hide zones" : "Show zones"} aria-label={zonesVisible ? "Hide zones" : "Show zones"}><Pentagon size={14} aria-hidden="true" /><span>Zones</span></button> : null}
                    {snapshotHref ? <a href={snapshotHref} download aria-label="Download snapshot" title={selectedFrame ? "Download the displayed image" : "Download the incident's saved snapshot at full size"}>
                      <Download size={14} aria-hidden="true" /><span>Snapshot</span></a>
                      : <button type="button" disabled aria-label="Download snapshot" title={selectedFrame ? "Selected image unavailable" : "This incident has no saved snapshot"}><Download size={14} aria-hidden="true" /><span>Snapshot</span></button>}
                  </>}
                </div>
              </div>
              {compactFrame ? <PlaybackDrawer open={Boolean(playback)} onSlot={setPlaybackControlsSlot} /> : null}
              <details className="story-technical">
                <summary aria-label="Technical details" title="Technical details"><Info size={17} aria-hidden="true" /></summary>
                <div className="story-technical-panel" role="region" aria-label="Technical details" tabIndex={0}>
                  <strong>Technical details</strong>
                  {canPlay && replayMode !== "clean" ? <div className="incident-replay-analysis story-analysis-stats">
                    <ReplayAnalysisStats tracking={replayTracking?.object_tracking} analysisMode={replayMode} analysisStats={analysisStats} timeZone={zone} analysis={trackAnalysis?.state} cameraId={replaySegment?.cameraId} />
                  </div> : null}
                  <IncidentTechnicalDetails incident={incident} event={technicalEvent} imageSize={!playback && still.status === "ready" && imageSize?.src === still.src ? imageSize : null} timeZone={zone} />
                </div>
              </details>
              <span className="sr-only" role="status" aria-live="polite">{notice?.text || ""}</span>
              {notice ? <div key={notice.key} className="story-switched" aria-hidden="true">{notice.text}</div> : null}
            </section>
            <div className="story-side-pane">
              <aside className="story-aside" aria-label="Incident details">
                <ObservedObjectsPanel incident={incident} cameraName={cameraName} detections={displayedObjects()} onAnalysis={setTrackAnalysis}
                  onAnalysisDetail={(detail) => {
                    // A read that started before a correction must not put the old evidence back.
                    if (detail && !(Number(detail.revision) < Number(incidentRevisionRef.current || 0))) updateIncident(detail, currentId);
                  }}>
                  <IncidentPeople key={currentId} day={day} timeZone={zone} incidentId={incident.incident_id || currentId} eventIds={incident.event_ids || (incident.events || []).map((event) => event.id)} revision={incident.revision} onNames={setFaceNames} onObjects={setFaceObjects} />
                  {incident.incident_id && <IncidentAiReview key={incident.incident_id} incidentId={incident.incident_id} revision={incident.revision}
                    timeZone={zone} onReady={applyGeneratedTitle} open={expandedSection === "ai-review"}
                    onToggle={() => setExpandedSection(section => section === "ai-review" ? null : "ai-review")} />}
                </ObservedObjectsPanel>
              </aside>
              <IncidentSections speech={incident.speech && <IncidentSpeechPanel incident={incident} timeZone={zone} />}
                expanded={expandedSection} onExpand={setExpandedSection} key={currentId} count={objects.length} sightingsHeadingRef={sightingsHeadingRef}
                onClear={selected ? () => {
                  selectObject(null);
                  sightingsHeadingRef.current?.focus({ preventScroll: true });
                } : null}
                trailSubjects={subjects} trailSubjectId={focusId}
                anchorEventId={relatedAnchorId} incidentEventIds={incidentEventIds} startEpoch={startEpoch} endEpoch={endEpoch} cameraNameById={{ get: cameraName }} timeZone={zone}
                selectedEventId={selectedFrame?.relatedEventId} onSelect={showRelated}
                evidenceFrames={evidenceFrames} selectedEvidenceSrc={selectedFrame?.selectionSrc || selectedFrame?.src} onSelectEvidence={showFrame}>
                {incident.continuity_uncertain ? <p className="story-muted small">Some sightings may show the same subject.</p> : null}
                {objects.length ? <ObjectCards objects={objects} selectedId={focusId} cameraName={cameraName} timeZone={zone} identities={cardNames} objectNames={faceObjects} onSelect={selectObject}
                  renderDetails={(object) => <SightingDetails incident={incident} object={object} objects={objects} cameraName={cameraName}
                    timeZone={zone} frameCamera={frameCamera} canCorrect={canCorrectIncident} similarRequest={similarRequest} onSetPriority={setRuleSeed}
                    onCorrected={(detail, keepId) => {
                      if (keepId && currentIdRef.current === currentId) {
                        setSelectedId((id) => id === object.id ? keepId : id);
                        setNotice({ text: "Objects associated", key: Date.now() });
                      }
                      updateIncident(detail, currentId);
                    }}
                    onOpenEvent={async (eventId) => {
                      if (!eventId) return;
                      const from = currentId;
                      const response = await fetch(`/api/incidents/by-event/${encodeURIComponent(eventId)}`).catch(() => null);
                      const target = response?.ok ? await response.json().catch(() => null) : null;
                      if (currentIdRef.current !== from) return;
                      if (target?.incident_id || target?.id) navigate(target.incident_id || target.id, false);
                      else setNotice({ text: "Could not open that incident. Try again.", key: Date.now() });
                    }} />} />
                  : <p className="story-muted small">No sightings in this incident.</p>}
              </IncidentSections>
            </div>
          </div>

          {showPriority && <PriorityExplanation incident={incident} onClose={() => setShowPriority(false)} />}
          {ruleSeed && canCorrectIncident && <PriorityRulesDialog seed={ruleSeed} timeZone={zone} onClose={() => setRuleSeed(null)}
            onChanged={() => setRetry((value) => value + 1)} />}
        </>}
  </main>;
}
