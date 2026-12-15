import { useCallback, useEffect, useRef, useState } from "react";
import { fetch } from "../shared/api.js";
import {
  FOLLOW_HOLD_SECONDS, FOLLOW_LOOKAHEAD_SECONDS, FOLLOW_MAX_SCALE, FULL_VIEW, MANUAL_MAX_SCALE,
  advanceView, clampView, createDetectionGate, followLayout, followTargetView, followTrackSets, followedSubjects,
  movingDetectionSubjects, panView, sameView, stagePointToFrame, storedSubjectsAt, storedTracksCover,
  subjectAtPoint, viewTransform, withLookahead, zoomViewAround,
} from "../followCamera.mjs";
import { timelineIdentityDetailEventId } from "../timelineWorkspace.mjs";

// Detector requests while following footage that has no stored tracks: one
// at a time, and no more often than this. The detector is shared with the
// cameras' own analysis, so this stays slower than the AI overlay.
const DETECTION_SAMPLE_MS = 400;
const DETECTION_CONFIDENCE = 0.45;
const DETECTION_FRAME_WIDTH = 960;
// After this many failures in a row the detector is left alone for a while.
const DETECTION_FAILURE_LIMIT = 3;
const DETECTION_RETRY_MS = 15_000;
// A jump in the picture's time this large (beyond what playing covers) is a
// seek: earlier detections are of other footage.
const SEEK_SECONDS = 3;
// Detections this old, while the picture plays, no longer say what is in it.
const DETECTION_STALE_MS = 3000;
// A locked object that has been gone this long is given up.
const LOCK_LOST_MS = 3000;
const TRACK_CACHE_LIMIT = 40;
// An incident whose tracks could not be loaded is not asked for again sooner
// than this, nor waited for longer than the timeout.
const TRACK_RETRY_MS = 60_000;
const TRACK_TIMEOUT_MS = 15_000;

const incidentKey = (incident) => {
  const eventId = timelineIdentityDetailEventId(incident);
  return eventId ? `${eventId}:${incident.last_epoch ?? ""}:${incident.event_count ?? ""}:${incident.revision ?? ""}` : "";
};
const sameLayout = (a, b) => Boolean(a && b) && a.stageWidth === b.stageWidth && a.stageHeight === b.stageHeight
  && a.pictureWidth === b.pictureWidth && a.pictureHeight === b.pictureHeight;

// A gesture on the picture itself, not on a control drawn over it.
const onPicture = (event, stage) => event.target === stage || ["VIDEO", "CANVAS", "IMG"].includes(event.target?.tagName);

/**
 * Zoom and pan of the Timeline player's picture (the camera selected, not
 * the grid). By hand: wheel or pinch to zoom, drag to move, double-click for
 * the whole picture. With `following`, the view frames the objects in the
 * picture and moves with them: from the tracks stored with the camera's
 * incidents where there are any, else from the detector run on the playing
 * picture. A click on an object follows that one alone.
 *
 * The view is written to the player element as CSS variables (timeline.css
 * moves the picture), so playback does not render the page.
 *
 * `available`     the picture can be zoomed here
 * `following`     Follow is on
 * `onManual()`    a person moved the view themselves: Follow should go off
 * `scope`         changes when the picture becomes another camera's
 * `incidents`     the camera's incidents near the picture's time
 * `currentEpoch()` the time of the picture on show
 * `detecting`     the picture is playing, so the detector may be asked
 * `sharedDetections` the AI overlay is on: it asks the detector while the
 *                 picture plays and passes what it finds to `acceptDetections`
 */
export function useFollowCamera({
  stageRef, videoRef, available, following, onManual, cameraId, scope, incidents, currentEpoch, detecting, sharedDetections,
}) {
  const [zoomed, setZoomed] = useState(false);
  const [status, setStatus] = useState("off");
  const [lockedLabel, setLockedLabel] = useState("");
  const viewRef = useRef({ ...FULL_VIEW });
  const shownRef = useRef({ ...FULL_VIEW });
  const subjectsRef = useRef([]);
  const lockRef = useRef({ id: null, lostAt: null });
  const keepViewRef = useRef(false);
  const cacheRef = useRef(new Map());
  const setsRef = useRef([]);
  const loadingRef = useRef(false);
  const frameRef = useRef(null);
  const wantedRef = useRef([]);
  const requestsRef = useRef(new Set());
  const trackFailuresRef = useRef({ at: new Map(), warned: false });
  const shownLayoutRef = useRef(null);
  const reportedRef = useRef({ zoomed: false, status: "off" });
  // `clears` counts each time what the detector saw stopped applying, so an
  // answer still on its way from before is recognised and dropped.
  const detectionRef = useRef({ subjects: [], gate: createDetectionGate(), answeredAt: -Infinity, failures: 0, unavailable: false, denied: false, clears: 0 });
  const [retry, setRetry] = useState(0);
  const retryTimerRef = useRef(null);
  const latestSetsRef = useRef(new Map());
  const live = useRef({});
  live.current = { following, onManual, cameraId, incidents, currentEpoch, detecting, sharedDetections };

  const layout = useCallback(() => {
    const stage = stageRef.current;
    const video = videoRef.current;
    if (!stage) return null;
    // The player has no size of its own while it loads the next stretch of
    // the recording: the picture is then the size it last was.
    if (video?.videoWidth > 0 && video?.videoHeight > 0) frameRef.current = { width: video.videoWidth, height: video.videoHeight };
    const stored = setsRef.current[0];
    const frame = frameRef.current || (stored ? { width: stored.width, height: stored.height } : null);
    return followLayout({ width: stage.clientWidth, height: stage.clientHeight }, frame);
  }, [stageRef, videoRef]);

  const show = useCallback((view, currentLayout) => {
    const stage = stageRef.current;
    if (!stage) return;
    const { scale, x, y } = viewTransform(view, currentLayout);
    shownRef.current = view;
    shownLayoutRef.current = currentLayout;
    if (scale > 1) {
      stage.style.setProperty("--timeline-view-scale", scale.toFixed(4));
      stage.style.setProperty("--timeline-view-x", `${x.toFixed(2)}px`);
      stage.style.setProperty("--timeline-view-y", `${y.toFixed(2)}px`);
      stage.dataset.viewZoomed = "true";
    } else {
      stage.style.removeProperty("--timeline-view-scale");
      stage.style.removeProperty("--timeline-view-x");
      stage.style.removeProperty("--timeline-view-y");
      delete stage.dataset.viewZoomed;
    }
    if (reportedRef.current.zoomed !== scale > 1) {
      reportedRef.current.zoomed = scale > 1;
      setZoomed(scale > 1);
    }
  }, [stageRef]);

  const report = useCallback((next) => {
    if (reportedRef.current.status === next) return;
    reportedRef.current.status = next;
    setStatus(next);
  }, []);

  const clearLock = useCallback(() => {
    lockRef.current = { id: null, lostAt: null };
    setLockedLabel("");
  }, []);

  const clearDetections = useCallback(() => {
    const detection = detectionRef.current;
    detection.subjects = [];
    detection.gate.objects = [];
    detection.clears += 1;
  }, []);

  const resetView = useCallback(() => {
    viewRef.current = { ...FULL_VIEW };
    show(viewRef.current, layout());
  }, [layout, show]);

  // Another picture: its view starts whole, and nothing seen before applies.
  useEffect(() => {
    clearLock();
    clearDetections();
    detectionRef.current.failures = 0;
    detectionRef.current.unavailable = false;
    subjectsRef.current = [];
    frameRef.current = null;
    resetView();
  }, [available, scope, clearDetections, clearLock, resetView]);

  // Stored tracks of the incidents near the picture's time.
  // A request outlives the incidents wanted when it was made (the picture
  // moves on and comes back), so only leaving the page abandons one.
  const incidentKeys = (incidents || []).map(incidentKey).filter(Boolean).join(",");
  useEffect(() => {
    const requests = requestsRef.current;
    return () => {
      for (const request of requests) request.abort();
      requests.clear();
      window.clearTimeout(retryTimerRef.current);
    };
  }, []);
  useEffect(() => {
    const cache = cacheRef.current;
    const failures = trackFailuresRef.current;
    const wanted = !following || !available || !cameraId ? [] : (live.current.incidents || []).flatMap((incident) => {
      const key = incidentKey(incident);
      return key ? [{ incident, key: `${cameraId}:${key}`, eventKey: `${cameraId}:${timelineIdentityDetailEventId(incident)}` }] : [];
    });
    wantedRef.current = wanted;
    const refresh = () => {
      setsRef.current = wantedRef.current.flatMap(({ key }) => cache.get(key)?.sets || []);
      // Waiting matters only where nothing is known yet.
      loadingRef.current = wantedRef.current.some(({ key }) => cache.get(key)?.loading && !cache.get(key).sets);
    };
    const now = Date.now();
    for (const { incident, key, eventKey } of wanted) {
      if (cache.has(key)) continue;
      // The Timeline's own copy of the incident may already hold its tracks.
      const local = followTrackSets(incident, cameraId);
      if (local) {
        cache.set(key, { sets: local });
        continue;
      }
      // Its tracks could not be loaded a moment ago: leave it be for now.
      // (A running incident is a new key at every update, so this is by event.)
      if (now - (failures.at.get(eventKey) ?? -Infinity) < TRACK_RETRY_MS) continue;
      // A running incident is asked for again as it grows: until the answer
      // comes, what was known of it goes on being followed.
      const entry = { sets: latestSetsRef.current.get(eventKey) || null, loading: true };
      cache.set(key, entry);
      const request = new AbortController();
      let timedOut = false;
      const timeout = window.setTimeout(() => { timedOut = true; request.abort(); }, TRACK_TIMEOUT_MS);
      requestsRef.current.add(request);
      fetch(`/api/incidents/by-event/${encodeURIComponent(timelineIdentityDetailEventId(incident))}`, { signal: request.signal })
        .then((response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.json();
        })
        .then((detail) => {
          entry.sets = followTrackSets(detail, cameraId);
          entry.loading = false;
          if (entry.sets) latestSetsRef.current.set(eventKey, entry.sets);
          else latestSetsRef.current.delete(eventKey);
          failures.at.delete(eventKey);
          failures.warned = false;
        })
        .catch((error) => {
          // Left out of the cache, so that the incident is asked for again
          // once the picture is near it after the wait above.
          cache.delete(key);
          if (error.name === "AbortError" && !timedOut) return;
          failures.at.set(eventKey, Date.now());
          // Said once per run of failures: Follow goes on without these tracks.
          if (!failures.warned) console.warn("Follow could not load an incident's stored tracks", timedOut ? "timed out" : error);
          failures.warned = true;
          // Try again after the wait, even if the picture stays where it is.
          window.clearTimeout(retryTimerRef.current);
          retryTimerRef.current = window.setTimeout(() => setRetry((count) => count + 1), TRACK_RETRY_MS + 250);
        })
        .finally(() => {
          window.clearTimeout(timeout);
          requestsRef.current.delete(request);
          if (!request.signal.aborted || timedOut) refresh();
        });
    }
    // Forget the oldest tracks, never ones the picture is at.
    const keep = new Set(wanted.map(({ key }) => key));
    for (const key of cache.keys()) {
      if (cache.size <= TRACK_CACHE_LIMIT) break;
      if (!keep.has(key)) cache.delete(key);
    }
    while (failures.at.size > TRACK_CACHE_LIMIT) failures.at.delete(failures.at.keys().next().value);
    while (latestSetsRef.current.size > TRACK_CACHE_LIMIT) latestSetsRef.current.delete(latestSetsRef.current.keys().next().value);
    refresh();
  }, [available, cameraId, following, incidentKeys, retry]);

  const noteDetections = useCallback((detections, frame, now) => {
    const detection = detectionRef.current;
    // `now` is when the frame was taken; the answer has only just come.
    detection.answeredAt = performance.now();
    detection.subjects = movingDetectionSubjects(detection.gate, detections, frame, now);
  }, []);

  /** What the AI overlay found in the picture (its tracks, in pixels of `frame`). */
  const acceptDetections = useCallback((tracks, frame) => {
    if (!live.current.following || !live.current.sharedDetections || !frame) return;
    detectionRef.current.failures = 0;
    detectionRef.current.unavailable = false;
    noteDetections(tracks, frame, performance.now());
  }, [noteDetections]);

  // The detector, for footage that has no stored tracks.
  useEffect(() => {
    // What the overlay saw and what this hook saw are remembered apart.
    if (following) clearDetections();
    const detection = detectionRef.current;
    // Asking again would only be refused again.
    if (!following || !available || sharedDetections || detection.denied) return undefined;
    const capture = document.createElement("canvas");
    let disposed = false;
    let timer = null;
    let controller = null;
    const again = (delay) => { if (!disposed) timer = window.setTimeout(sample, delay); };
    async function sample() {
      const video = videoRef.current;
      const epoch = live.current.currentEpoch?.();
      if (!live.current.detecting || !video || video.readyState < 2 || video.paused || document.hidden
        || loadingRef.current || storedTracksCover(setsRef.current, epoch)) {
        again(DETECTION_SAMPLE_MS);
        return;
      }
      const startedAt = performance.now();
      const clears = detection.clears;
      const width = Math.min(DETECTION_FRAME_WIDTH, video.videoWidth || DETECTION_FRAME_WIDTH);
      const height = Math.max(1, Math.round(width * (video.videoHeight || 9) / (video.videoWidth || 16)));
      capture.width = width;
      capture.height = height;
      try {
        capture.getContext("2d").drawImage(video, 0, 0, width, height);
        const blob = await new Promise((resolve) => capture.toBlob(resolve, "image/jpeg", 0.78));
        if (disposed) return;
        if (!blob) throw new Error("the picture could not be read");
        controller = new AbortController();
        const response = await fetch(`/api/detector/frame?confidence=${DETECTION_CONFIDENCE.toFixed(2)}`, {
          method: "POST", headers: { "Content-Type": "image/jpeg" }, body: blob, signal: controller.signal,
        });
        if (response.status === 401 || response.status === 403) {
          // The detector is an administrator's to use (as the AI overlay
          // is): this account follows stored tracks only.
          detection.denied = true;
          clearDetections();
          return;
        }
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        if (disposed) return;
        detection.failures = 0;
        detection.unavailable = false;
        // The picture has moved on since this frame was sent (a seek, or
        // stored tracks took over): what was in it no longer applies.
        if (detection.clears === clears) {
          noteDetections(payload.objects || [], { width: payload.width || width, height: payload.height || height }, startedAt);
        }
      } catch (error) {
        if (disposed || error.name === "AbortError") return;
        detection.failures += 1;
        if (detection.failures >= DETECTION_FAILURE_LIMIT) {
          // Said once per run of failures, and shown on the Follow control.
          if (!detection.unavailable) console.warn("Follow could not use the detector on this recording", error);
          detection.unavailable = true;
          clearDetections();
          again(DETECTION_RETRY_MS);
          return;
        }
      }
      again(Math.max(0, DETECTION_SAMPLE_MS - (performance.now() - startedAt)));
    }
    sample();
    return () => {
      disposed = true;
      controller?.abort();
      window.clearTimeout(timer);
    };
  }, [available, clearDetections, following, noteDetections, sharedDetections, videoRef]);

  // Follow: every frame, move the view toward the objects in the picture.
  useEffect(() => {
    if (!following || !available) {
      report("off");
      return undefined;
    }
    let frameId = null;
    let last = performance.now();
    let lastEpoch = null;
    let lastSubjectAt = -Infinity;
    let detectingSince = null;
    let target = { ...FULL_VIEW };
    viewRef.current = shownRef.current;
    function tick(now) {
      frameId = window.requestAnimationFrame(tick);
      const elapsed = Math.max(0, (now - last) / 1000);
      const seconds = Math.min(0.1, elapsed);
      last = now;
      // A person has just taken the view: Follow is about to go off.
      if (keepViewRef.current) return;
      const currentLayout = layout();
      const epoch = live.current.currentEpoch?.();
      if (!currentLayout || !Number.isFinite(epoch)) return;
      // (At 4x on a slow machine a frame of playing covers a lot of time.)
      if (lastEpoch !== null && Math.abs(epoch - lastEpoch) > SEEK_SECONDS + elapsed * 4) clearDetections();
      lastEpoch = epoch;
      const sets = setsRef.current;
      const detection = detectionRef.current;
      const stored = storedTracksCover(sets, epoch);
      // What the detector saw before these tracks began is not what follows them.
      if (stored && detection.gate.objects.length) clearDetections();
      // The detector has gone quiet while the picture plays on (it failed,
      // or the AI overlay that was asking it did): what it last saw is no
      // longer what is in the picture.
      if (!live.current.detecting) detectingSince = null;
      else if (detectingSince === null) detectingSince = now;
      const quiet = detectingSince !== null && now - Math.max(detectingSince, detection.answeredAt) > DETECTION_STALE_MS;
      if (quiet && !stored && detection.gate.objects.length) clearDetections();
      const subjects = stored
        ? withLookahead(storedSubjectsAt(sets, epoch), storedSubjectsAt(sets, epoch + FOLLOW_LOOKAHEAD_SECONDS))
        : detection.subjects;
      subjectsRef.current = subjects;
      const shared = live.current.sharedDetections;
      report(stored ? "tracks" : detection.denied && !shared ? "denied" : (shared ? quiet : detection.unavailable) ? "unavailable"
        : live.current.detecting && !loadingRef.current ? "detection" : "waiting");
      const lock = lockRef.current;
      if (lock.id !== null) {
        if (subjects.some((subject) => subject.id === lock.id)) lock.lostAt = null;
        else if (lock.lostAt === null) lock.lostAt = now;
        else if (now - lock.lostAt > LOCK_LOST_MS) clearLock();
      }
      // While a locked object is out of sight for a moment, wait for it
      // rather than swing to the others.
      const chosen = lock.id !== null && lock.lostAt !== null ? [] : followedSubjects(subjects, lock.id);
      if (chosen.length) {
        lastSubjectAt = now;
        const next = followTargetView(chosen.map((subject) => subject.box), currentLayout, { maxScale: FOLLOW_MAX_SCALE });
        // A box breathes a little between samples: do not zoom for that.
        if (target.scale > 1 && next.scale > 1 && Math.abs(Math.log(next.scale / target.scale)) < 0.06) next.scale = target.scale;
        target = next;
      } else if (now - lastSubjectAt > FOLLOW_HOLD_SECONDS * 1000) {
        target = { ...FULL_VIEW };
      }
      viewRef.current = advanceView(viewRef.current, target, seconds);
      const shown = clampView(viewRef.current, currentLayout, FOLLOW_MAX_SCALE);
      // The transform is in the player's pixels: a resized player needs it
      // again even where the view itself has not moved.
      if (!sameView(shown, shownRef.current) || !sameLayout(currentLayout, shownLayoutRef.current)) show(shown, currentLayout);
    }
    frameId = window.requestAnimationFrame(tick);
    return () => {
      window.cancelAnimationFrame(frameId);
      subjectsRef.current = [];
      clearLock();
      // Follow switched off shows the whole picture again; a person who
      // moved the view themselves keeps the view they made.
      if (keepViewRef.current) keepViewRef.current = false;
      else resetView();
    };
  }, [available, clearDetections, clearLock, following, layout, report, resetView, scope, show]);

  // By hand: wheel, pinch, drag, double-click; and a click to choose an object.
  useEffect(() => {
    const stage = stageRef.current;
    if (!available || !stage) return undefined;
    const gesture = { mode: null, pointerId: null, x: 0, y: 0, distance: 0, moved: false };
    const pointOf = (source) => {
      const box = stage.getBoundingClientRect();
      return { x: source.clientX - box.left, y: source.clientY - box.top };
    };
    // The view a gesture starts from is the one on show; Follow lets go of it.
    const takeOver = () => {
      viewRef.current = shownRef.current;
      if (live.current.following) {
        keepViewRef.current = true;
        live.current.onManual?.();
      }
    };
    const setView = (view) => {
      viewRef.current = view;
      show(view, layout());
    };
    const wheel = (event) => {
      if (!onPicture(event, stage)) return;
      const currentLayout = layout();
      // A sideways scroll is not a zoom.
      if (!currentLayout || !event.deltaY) return;
      const factor = Math.exp(-Math.max(-120, Math.min(120, event.deltaY)) * 0.0017);
      if (shownRef.current.scale <= 1) {
        // Nothing to zoom out of: leave the wheel to the page. And a page
        // scrolled down is being scrolled back up, not zoomed, unless the
        // wheel is a pinch (which arrives with Ctrl held).
        if (factor < 1) return;
        if (!event.ctrlKey && (document.scrollingElement?.scrollTop || 0) > 0) return;
      }
      event.preventDefault();
      takeOver();
      setView(zoomViewAround(viewRef.current, currentLayout, pointOf(event), factor));
    };
    const pointerDown = (event) => {
      if (event.pointerType === "touch" || event.button !== 0 || !onPicture(event, stage)) return;
      gesture.moved = false;
      if (shownRef.current.scale <= 1) return;
      Object.assign(gesture, { mode: "drag", pointerId: event.pointerId, x: event.clientX, y: event.clientY });
      try { stage.setPointerCapture(event.pointerId); } catch { /* not capturable */ }
    };
    const pointerMove = (event) => {
      if (gesture.mode !== "drag" || gesture.pointerId !== event.pointerId) return;
      const dx = event.clientX - gesture.x;
      const dy = event.clientY - gesture.y;
      if (!gesture.moved && Math.hypot(dx, dy) < 4) return;
      if (!gesture.moved) takeOver();
      gesture.moved = true;
      gesture.x = event.clientX;
      gesture.y = event.clientY;
      setView(panView(viewRef.current, layout(), dx, dy));
    };
    const pointerUp = (event) => {
      if (gesture.pointerId !== event.pointerId) return;
      gesture.mode = null;
      gesture.pointerId = null;
    };
    const touchDistance = (touches) => Math.hypot(touches[0].clientX - touches[1].clientX, touches[0].clientY - touches[1].clientY);
    const touchCentre = (touches) => ({ clientX: (touches[0].clientX + touches[1].clientX) / 2, clientY: (touches[0].clientY + touches[1].clientY) / 2 });
    const touchStart = (event) => {
      if (!onPicture(event, stage)) return;
      if (event.touches.length === 2) {
        event.preventDefault();
        const centre = touchCentre(event.touches);
        Object.assign(gesture, { mode: "pinch", distance: touchDistance(event.touches), x: centre.clientX, y: centre.clientY, moved: true });
        takeOver();
      } else if (event.touches.length === 1 && shownRef.current.scale > 1) {
        // One finger moves a zoomed picture; unzoomed it scrolls the page.
        event.preventDefault();
        Object.assign(gesture, { mode: "touch-pan", x: event.touches[0].clientX, y: event.touches[0].clientY, moved: false });
      } else {
        gesture.mode = null;
        gesture.moved = false;
      }
    };
    const touchMove = (event) => {
      const currentLayout = layout();
      if (gesture.mode === "pinch" && event.touches.length === 2 && gesture.distance > 0 && currentLayout) {
        event.preventDefault();
        const centre = touchCentre(event.touches);
        const distance = touchDistance(event.touches);
        const moved = panView(viewRef.current, currentLayout, centre.clientX - gesture.x, centre.clientY - gesture.y);
        setView(zoomViewAround(moved, currentLayout, pointOf(centre), distance / gesture.distance));
        Object.assign(gesture, { distance, x: centre.clientX, y: centre.clientY });
      } else if (gesture.mode === "touch-pan" && event.touches.length === 1) {
        event.preventDefault();
        const touch = event.touches[0];
        const dx = touch.clientX - gesture.x;
        const dy = touch.clientY - gesture.y;
        if (!gesture.moved && Math.hypot(dx, dy) < 4) return;
        if (!gesture.moved) takeOver();
        gesture.moved = true;
        gesture.x = touch.clientX;
        gesture.y = touch.clientY;
        setView(panView(viewRef.current, currentLayout, dx, dy));
      }
    };
    const touchEnd = (event) => {
      if (event.touches.length === 1 && shownRef.current.scale > 1 && gesture.mode === "pinch") {
        // One finger of a pinch stays down: it goes on to move the picture.
        Object.assign(gesture, { mode: "touch-pan", x: event.touches[0].clientX, y: event.touches[0].clientY, moved: true });
      } else if (!event.touches.length) {
        // A tap on a zoomed picture: its touch was taken for a drag, so no
        // click follows it.
        if (gesture.mode === "touch-pan" && !gesture.moved && event.changedTouches[0]) choose(pointOf(event.changedTouches[0]));
        gesture.mode = null;
      }
    };
    // Follow the object under a click alone; a click on none follows them all again.
    const choose = (point) => {
      if (!live.current.following) return;
      const subject = subjectAtPoint(subjectsRef.current, stagePointToFrame(point, shownRef.current, layout()));
      if (subject) {
        lockRef.current = { id: subject.id, lostAt: null };
        setLockedLabel(subject.label);
      } else {
        clearLock();
      }
    };
    const click = (event) => {
      if (!onPicture(event, stage)) return;
      if (gesture.moved) {
        gesture.moved = false;
        return;
      }
      choose(pointOf(event));
    };
    const doubleClick = (event) => {
      if (!onPicture(event, stage)) return;
      // The whole picture, and it stays: Follow would only zoom back in.
      if (live.current.following) live.current.onManual?.();
      resetView();
    };
    // A view by hand is in the player's pixels: keep it inside a resized player.
    // (Follow sees a resize itself, on its next frame.)
    const refit = () => {
      if (live.current.following || shownRef.current.scale <= 1) return;
      setView(clampView(viewRef.current, layout(), MANUAL_MAX_SCALE));
    };
    const resized = new ResizeObserver(refit);
    resized.observe(stage);
    // The picture itself changed shape (another stream of the camera).
    // Media events do not bubble, so they are caught on the way down.
    stage.addEventListener("resize", refit, true);
    stage.addEventListener("loadedmetadata", refit, true);
    stage.addEventListener("wheel", wheel, { passive: false });
    stage.addEventListener("pointerdown", pointerDown);
    stage.addEventListener("pointermove", pointerMove);
    stage.addEventListener("pointerup", pointerUp);
    stage.addEventListener("pointercancel", pointerUp);
    stage.addEventListener("touchstart", touchStart, { passive: false });
    stage.addEventListener("touchmove", touchMove, { passive: false });
    stage.addEventListener("touchend", touchEnd);
    stage.addEventListener("touchcancel", touchEnd);
    stage.addEventListener("click", click);
    stage.addEventListener("dblclick", doubleClick);
    return () => {
      resized.disconnect();
      stage.removeEventListener("resize", refit, true);
      stage.removeEventListener("loadedmetadata", refit, true);
      stage.removeEventListener("wheel", wheel);
      stage.removeEventListener("pointerdown", pointerDown);
      stage.removeEventListener("pointermove", pointerMove);
      stage.removeEventListener("pointerup", pointerUp);
      stage.removeEventListener("pointercancel", pointerUp);
      stage.removeEventListener("touchstart", touchStart);
      stage.removeEventListener("touchmove", touchMove);
      stage.removeEventListener("touchend", touchEnd);
      stage.removeEventListener("touchcancel", touchEnd);
      stage.removeEventListener("click", click);
      stage.removeEventListener("dblclick", doubleClick);
    };
  }, [available, clearLock, layout, resetView, show, stageRef]);

  // Off is known at once; the stored status follows a render later.
  return { zoomed, status: following && available ? status : "off", lockedLabel, resetView, acceptDetections };
}
