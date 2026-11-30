import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  cameraFisheyeLens,
  clampFisheyeView,
  DEFAULT_FISHEYE_VIEW,
  panFisheyeView,
  storedFisheyeView,
  storeFisheyeView,
  zoomFisheyeView,
} from "../fisheyeView.mjs";
import { createFisheyeRenderer } from "./fisheyeRenderer.mjs";

const VIEW_EVENT = "survng-fisheye-view";
const STREAMED_IMAGE_INTERVAL_MS = 200;

function browserStorage() {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

function shown(element) {
  if (element.hidden || element.classList.contains("standby")) return false;
  return element.checkVisibility ? element.checkVisibility({ visibilityProperty: true }) : true;
}

/** The picture currently on show in a container: its video, else its still. */
function pickMedia(root, canvas, selector) {
  let image = null;
  let video = null;
  for (const element of root.querySelectorAll(selector)) {
    if (element === canvas || !shown(element)) continue;
    if (element.tagName === "VIDEO" && element.videoWidth > 0) video = element;
    else if (element.tagName === "IMG" && element.complete && element.naturalWidth > 0) image = element;
  }
  return video || image;
}

function FisheyeCanvas({ cameraId, lens, interactive, sources }) {
  const canvasRef = useRef(null);
  const viewRef = useRef(null);
  const redrawRef = useRef(true);
  const gestureRef = useRef({ pointers: new Map(), moved: false, pinch: 0 });
  const [flat, setFlat] = useState(true);
  const [drawn, setDrawn] = useState(false);
  const [failed, setFailed] = useState(false);
  // Only a view that can be dragged keeps where it was left. Tiles always
  // look straight ahead, so a dashboard shows every camera's middle.
  const startingView = () => interactive
    ? storedFisheyeView(browserStorage(), cameraId, lens)
    : clampFisheyeView(DEFAULT_FISHEYE_VIEW, lens);
  if (!viewRef.current) viewRef.current = startingView();

  useEffect(() => {
    viewRef.current = startingView();
    redrawRef.current = true;
    if (!interactive) return undefined;
    // Every view of this camera on the page follows the one being dragged.
    const follow = (event) => {
      if (event.detail?.cameraId !== cameraId || event.detail.origin === canvasRef.current) return;
      viewRef.current = clampFisheyeView(event.detail.view, lens);
      redrawRef.current = true;
    };
    window.addEventListener(VIEW_EVENT, follow);
    return () => window.removeEventListener(VIEW_EVENT, follow);
  }, [cameraId, lens, interactive]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!flat || failed || !canvas) return undefined;
    const fail = (error) => {
      console.warn("Fisheye flattening is unavailable; showing the camera picture as sent.", error);
      setFailed(true);
    };
    let renderer;
    try {
      renderer = createFisheyeRenderer(canvas);
    } catch (error) {
      fail(error);
      return undefined;
    }
    if (!renderer) {
      fail(new Error("WebGL is not available"));
      return undefined;
    }

    let animation = 0;
    let lost = false;
    let media = null;
    let uploadedMedia = null;
    let uploadedKey = null;
    let frame = 0;
    let visible = false;

    const resize = () => {
      const ratio = Math.min(2, window.devicePixelRatio || 1);
      const width = Math.max(1, Math.round(canvas.clientWidth * ratio));
      const height = Math.max(1, Math.round(canvas.clientHeight * ratio));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
        redrawRef.current = true;
      }
    };
    const observer = new ResizeObserver(resize);
    observer.observe(canvas);
    resize();

    const onLost = (event) => { event.preventDefault(); lost = true; };
    const onRestored = () => {
      try {
        renderer.restore();
        lost = false;
        uploadedMedia = null;
      } catch (error) {
        fail(error);
      }
    };
    canvas.addEventListener("webglcontextlost", onLost);
    canvas.addEventListener("webglcontextrestored", onRestored);

    const tick = (now) => {
      animation = window.requestAnimationFrame(tick);
      if (lost) return;
      frame += 1;
      if (!media || !media.isConnected || frame % 15 === 0) media = pickMedia(canvas.parentElement, canvas, sources);
      if (!media) {
        // Nothing to flatten (connecting, offline, a gap): show what is underneath.
        if (visible) { visible = false; uploadedMedia = null; setDrawn(false); }
        return;
      }
      try {
        const isVideo = media.tagName === "VIDEO";
        const streamed = !isVideo && /\.mjpe?g(\?|$)/.test(media.currentSrc || media.src || "");
        const key = isVideo ? media.currentTime
          : streamed ? Math.floor(now / STREAMED_IMAGE_INTERVAL_MS)
          : media.currentSrc || media.src;
        const ready = isVideo ? media.readyState >= 2 : media.complete;
        if (ready && (media !== uploadedMedia || key !== uploadedKey) && renderer.upload(media)) {
          uploadedMedia = media;
          uploadedKey = key;
          redrawRef.current = true;
        }
        if (redrawRef.current && renderer.hasFrame()) {
          renderer.draw(viewRef.current, lens);
          redrawRef.current = false;
          if (!visible) { visible = true; setDrawn(true); }
        }
      } catch (error) {
        window.cancelAnimationFrame(animation);
        fail(error);
      }
    };
    animation = window.requestAnimationFrame(tick);

    return () => {
      window.cancelAnimationFrame(animation);
      observer.disconnect();
      canvas.removeEventListener("webglcontextlost", onLost);
      canvas.removeEventListener("webglcontextrestored", onRestored);
      // Free the GPU context once the canvas has really left the page.
      if (!canvas.isConnected) renderer.dispose();
      setDrawn(false);
    };
  }, [flat, failed, lens, sources]);

  const applyView = (next, remember) => {
    viewRef.current = next;
    redrawRef.current = true;
    window.dispatchEvent(new CustomEvent(VIEW_EVENT, { detail: { cameraId, view: next, origin: canvasRef.current } }));
    if (remember) storeFisheyeView(browserStorage(), cameraId, next);
  };

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!interactive || !flat || failed || !canvas) return undefined;
    let rememberTimer = 0;
    const wheel = (event) => {
      event.preventDefault();
      applyView(zoomFisheyeView(viewRef.current, lens, Math.exp(-event.deltaY * 0.0015)), false);
      window.clearTimeout(rememberTimer);
      rememberTimer = window.setTimeout(() => storeFisheyeView(browserStorage(), cameraId, viewRef.current), 400);
    };
    canvas.addEventListener("wheel", wheel, { passive: false });
    return () => {
      window.clearTimeout(rememberTimer);
      canvas.removeEventListener("wheel", wheel);
    };
  }, [interactive, flat, failed, lens, cameraId]);

  if (failed) return null;

  const pinchDistance = (pointers) => {
    const [a, b] = [...pointers.values()];
    return Math.hypot(a.x - b.x, a.y - b.y);
  };
  const handlers = interactive ? {
    onPointerDown: (event) => {
      const gesture = gestureRef.current;
      if (!gesture.pointers.size) gesture.moved = false;
      gesture.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (gesture.pointers.size === 2) gesture.pinch = pinchDistance(gesture.pointers);
      event.currentTarget.setPointerCapture?.(event.pointerId);
    },
    onPointerMove: (event) => {
      const gesture = gestureRef.current;
      const previous = gesture.pointers.get(event.pointerId);
      if (!previous) return;
      const dx = event.clientX - previous.x;
      const dy = event.clientY - previous.y;
      if (!gesture.moved && Math.hypot(dx, dy) < 3 && gesture.pointers.size === 1) return;
      gesture.moved = true;
      gesture.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      const canvas = event.currentTarget;
      if (gesture.pointers.size === 1) {
        applyView(panFisheyeView(viewRef.current, lens, dx, dy, canvas.clientWidth, canvas.clientHeight), false);
      } else if (gesture.pointers.size === 2) {
        const distance = pinchDistance(gesture.pointers);
        if (gesture.pinch > 0 && distance > 0) applyView(zoomFisheyeView(viewRef.current, lens, distance / gesture.pinch), false);
        gesture.pinch = distance;
      }
    },
    onPointerUp: (event) => {
      const gesture = gestureRef.current;
      gesture.pointers.delete(event.pointerId);
      if (!gesture.pointers.size && gesture.moved) storeFisheyeView(browserStorage(), cameraId, viewRef.current);
    },
    onPointerCancel: (event) => gestureRef.current.pointers.delete(event.pointerId),
    // A drag must not also count as a click on the player underneath.
    onClickCapture: (event) => {
      if (gestureRef.current.moved) {
        gestureRef.current.moved = false;
        event.stopPropagation();
        event.preventDefault();
      }
    },
    onDoubleClick: (event) => {
      event.stopPropagation();
      applyView(clampFisheyeView(DEFAULT_FISHEYE_VIEW, lens), true);
    },
  } : {};

  return <>
    {flat ? <canvas
      ref={canvasRef}
      className={`fisheye-view${drawn ? " drawn" : ""}${interactive ? " interactive" : ""}`}
      aria-label={interactive ? "Flattened camera picture. Drag to look around, scroll or pinch to zoom, double-click to reset." : undefined}
      aria-hidden={interactive ? undefined : "true"}
      {...handlers}
    /> : null}
    {interactive ? <button
      type="button"
      className="fisheye-view-toggle"
      aria-pressed={flat}
      title={flat ? "Show the round picture as the camera sends it" : "Flatten the round picture"}
      onClick={(event) => { event.stopPropagation(); setFlat((value) => !value); }}
    >{flat ? "Flat" : "Round"}</button> : null}
  </>;
}

/**
 * Flattens the round picture of a fisheye camera over the media of its parent.
 *
 * Render it inside the positioned element that holds the camera's <video> or
 * still. It draws nothing for a camera with an ordinary lens. Overlays drawn
 * in camera-frame coordinates do not line up with the flattened picture, so
 * pass disabled while one is on show.
 */
export function FisheyeView({ camera, interactive = false, sources = "video, img", disabled = false }) {
  const settings = camera?.live_view?.lens;
  const lens = useMemo(
    () => cameraFisheyeLens(camera),
    [settings?.projection, settings?.fov_degrees, settings?.center_x, settings?.center_y, settings?.radius],
  );
  if (!lens || disabled || !camera?.id) return null;
  return <FisheyeCanvas cameraId={camera.id} lens={lens} interactive={interactive} sources={sources} />;
}
