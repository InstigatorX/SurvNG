import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  cameraFisheyeLens,
  clampFisheyeView,
  defaultFisheyeView,
  panFisheyeView,
  storedFisheyeLayout,
  storeFisheyeLayout,
  zoomFisheyeView,
} from "../fisheyeView.mjs";
import { createFisheyeRenderer } from "./fisheyeRenderer.mjs";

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

/**
 * The picture currently on show in a container: its video, else its still.
 *
 * media is null while the picture is only loading (a reconnecting stream, a
 * still being refreshed); present says whether any picture element is on show.
 */
function pickMedia(root, canvas, selector) {
  let image = null;
  let video = null;
  let present = false;
  for (const element of root.querySelectorAll(selector)) {
    if (element === canvas || !shown(element)) continue;
    if (element.tagName === "VIDEO") {
      present = true;
      if (element.videoWidth > 0) video = element;
    } else if (element.tagName === "IMG") {
      present = true;
      if (element.complete && element.naturalWidth > 0) image = element;
    }
  }
  return { media: video || image, present };
}

function FisheyeCanvas({ cameraId, lens, interactive, sources, onDrawnChange }) {
  const canvasRef = useRef(null);
  const viewRef = useRef(null);
  const redrawRef = useRef(true);
  const gestureRef = useRef({ pointers: new Map(), moved: false, pinch: 0 });
  const [flat, setFlat] = useState(true);
  // Only a view a person can drag offers the choice; tiles always pan.
  const [layout, setLayout] = useState(() => (interactive ? storedFisheyeLayout(browserStorage()) : "pan"));
  const fit = interactive && layout === "fit";
  const fitRef = useRef(fit);
  if (fitRef.current !== fit) { fitRef.current = fit; redrawRef.current = true; }
  const [drawn, setDrawn] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!drawn || failed || !flat || !onDrawnChange) return;
    onDrawnChange(true);
    return () => onDrawnChange(false);
  }, [drawn, failed, flat, onDrawnChange]);

  // The view lasts only while this camera stays on show here: it starts
  // straight ahead and returns there when the camera changes or the view closes.
  if (!viewRef.current) viewRef.current = defaultFisheyeView(lens);

  useEffect(() => {
    viewRef.current = defaultFisheyeView(lens);
    redrawRef.current = true;
  }, [cameraId, lens]);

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
      if (!media || !media.isConnected || frame % 15 === 0) {
        const picked = pickMedia(canvas.parentElement, canvas, sources);
        media = picked.media;
        // No picture element at all: show what is underneath. While one is
        // only loading, keep the last flattened frame so the round picture
        // does not flash through on every refresh or reconnect.
        if (!picked.present && visible) { visible = false; uploadedMedia = null; setDrawn(false); }
      }
      if (!media) return;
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
          // The limits of a view depend on the shape of the frame and of
          // this canvas, which are only known here.
          if (fitRef.current) {
            renderer.draw(null, lens);
          } else {
            viewRef.current = clampFisheyeView(viewRef.current, lens, {
              viewAspect: canvas.width / canvas.height,
              frameAspect: renderer.frameAspect(),
            });
            renderer.draw(viewRef.current, lens);
          }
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

  const applyView = (next) => {
    viewRef.current = next;
    redrawRef.current = true;
  };

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!interactive || !flat || failed || !canvas) return undefined;
    const wheel = (event) => {
      event.preventDefault();
      event.stopPropagation();
      if (fit) return;
      // A sideways trackpad swipe often includes a little vertical drift.
      // Keep vertical scrolling and browser pinch (Ctrl+wheel) for zoom.
      if (!event.ctrlKey && Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
        applyView(panFisheyeView(viewRef.current, lens, -event.deltaX, 0, canvas.clientWidth, canvas.clientHeight));
      } else if (event.deltaY) {
        applyView(zoomFisheyeView(viewRef.current, lens, Math.exp(-event.deltaY * 0.0015)));
      }
    };
    canvas.addEventListener("wheel", wheel, { passive: false });
    return () => {
      canvas.removeEventListener("wheel", wheel);
      // Changing layout or removing the canvas can bypass pointerup altogether.
      gestureRef.current.pointers.clear();
    };
  }, [interactive, fit, flat, failed, lens, cameraId]);

  if (failed) return null;

  const pinchDistance = (pointers) => {
    const [a, b] = [...pointers.values()];
    return Math.hypot(a.x - b.x, a.y - b.y);
  };
  // Gestures on the flattened picture stay here, so a player's own zoom and
  // pan (the incident preview's) do not also act. A plain click still
  // reaches the player, which may start playback.
  const keep = (event) => event.stopPropagation();
  const handlers = interactive && fit ? {
    onPointerDown: keep,
    onPointerMove: keep,
    onPointerUp: keep,
    onTouchStart: keep,
    onTouchMove: keep,
    onTouchEnd: keep,
    onDoubleClick: keep,
  } : interactive ? {
    onTouchStart: keep,
    onTouchMove: keep,
    onTouchEnd: keep,
    onPointerDown: (event) => {
      event.stopPropagation();
      const gesture = gestureRef.current;
      if (!gesture.pointers.size) gesture.moved = false;
      gesture.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (gesture.pointers.size === 2) gesture.pinch = pinchDistance(gesture.pointers);
      event.currentTarget.setPointerCapture?.(event.pointerId);
    },
    onPointerMove: (event) => {
      event.stopPropagation();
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
        applyView(panFisheyeView(viewRef.current, lens, dx, dy, canvas.clientWidth, canvas.clientHeight));
      } else if (gesture.pointers.size === 2) {
        const distance = pinchDistance(gesture.pointers);
        if (gesture.pinch > 0 && distance > 0) applyView(zoomFisheyeView(viewRef.current, lens, distance / gesture.pinch));
        gesture.pinch = distance;
      }
    },
    onPointerUp: (event) => {
      event.stopPropagation();
      gestureRef.current.pointers.delete(event.pointerId);
    },
    onPointerCancel: (event) => gestureRef.current.pointers.delete(event.pointerId),
    // Capture can end before pointerup, leaving the next drag looking like a pinch.
    onLostPointerCapture: (event) => gestureRef.current.pointers.delete(event.pointerId),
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
      applyView(defaultFisheyeView(lens));
    },
  } : {};

  const chooseLayout = (event, next) => {
    event.stopPropagation();
    setLayout(next);
    storeFisheyeLayout(browserStorage(), next);
  };

  return <>
    {flat ? <canvas
      ref={canvasRef}
      className={`fisheye-view${drawn ? " drawn" : ""}${interactive ? " interactive" : ""}${fit ? " fit" : ""}`}
      aria-label={!interactive ? undefined
        : fit ? "Flattened camera picture, whole view fitted to the player."
        : "Flattened camera picture. Drag to look around, scroll or pinch to zoom, double-click to reset."}
      aria-hidden={interactive ? undefined : "true"}
      {...handlers}
    /> : null}
    {interactive ? <div className="fisheye-view-controls">
      {flat ? <div className="fisheye-view-layout" role="group" aria-label="Flattened picture layout">
        <button
          type="button"
          aria-pressed={fit}
          title="Show the whole picture fitted to the player"
          onClick={(event) => chooseLayout(event, "fit")}
        >Fit</button>
        <button
          type="button"
          aria-pressed={!fit}
          title="Drag to look around, scroll or pinch to zoom"
          onClick={(event) => chooseLayout(event, "pan")}
        >Pan</button>
      </div> : null}
      <button
        type="button"
        className="fisheye-view-toggle"
        aria-pressed={flat}
        title={flat ? "Show the round picture as the camera sends it" : "Flatten the round picture"}
        onClick={(event) => { event.stopPropagation(); setFlat((value) => !value); }}
      >{flat ? "Flat" : "Round"}</button>
    </div> : null}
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
export function FisheyeView({ camera, interactive = false, sources = "video, img", disabled = false, onDrawnChange }) {
  const settings = camera?.live_view?.lens;
  const lens = useMemo(
    () => cameraFisheyeLens(camera),
    [settings?.projection, settings?.fov_degrees, settings?.center_x, settings?.center_y, settings?.radius, settings?.vertical_fov_degrees],
  );
  if (!lens || disabled || !camera?.id) return null;
  return <FisheyeCanvas cameraId={camera.id} lens={lens} interactive={interactive} sources={sources} onDrawnChange={onDrawnChange} />;
}
