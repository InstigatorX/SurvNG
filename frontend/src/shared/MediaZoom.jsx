import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { cameraFisheyeLens } from "../fisheyeView.mjs";
import { PICTURE_ZOOM_RESET, clampPictureZoom, zoomPictureAt, zoomPictureBy } from "../incidentNavigation.mjs";

const ZOOM_PROPERTY = "--media-zoom";

// The size of the recording's picture letterboxed in the player (object-fit:
// contain), so the pan stops at the picture's edges, not the black bands.
function containedPicture(parent, width, height) {
  const video = [...(parent?.querySelectorAll(":scope > video") || [])]
    .find((element) => !element.classList.contains("standby") && element.videoWidth > 0);
  if (!video || !width || !height) return [width, height];
  const scale = Math.min(width / video.videoWidth, height / video.videoHeight);
  return [video.videoWidth * scale, video.videoHeight * scale];
}

function ZoomSurface() {
  const surfaceRef = useRef(null);
  const zoomRef = useRef(PICTURE_ZOOM_RESET);
  const gestureRef = useRef({ pointers: new Map(), moved: false, pinch: 0 });
  const [zoomed, setZoomed] = useState(false);

  // The zoom is a transform on the player's own pictures (see styles.css),
  // set on the shared parent so it follows a <video> the player replaces.
  const setZoom = useCallback((next) => {
    const surface = surfaceRef.current;
    if (!surface) return;
    const parent = surface.parentElement;
    const width = surface.clientWidth;
    const height = surface.clientHeight;
    const [pictureWidth, pictureHeight] = containedPicture(parent, width, height);
    const zoom = clampPictureZoom(next, width, height, pictureWidth, pictureHeight);
    zoomRef.current = zoom;
    if (zoom.scale === 1) parent?.style.removeProperty(ZOOM_PROPERTY);
    else parent?.style.setProperty(ZOOM_PROPERTY, `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})`);
    setZoomed(zoom.scale > 1);
  }, []);

  useLayoutEffect(() => {
    const surface = surfaceRef.current;
    const parent = surface?.parentElement;
    if (!surface) return undefined;
    // The pan's limits follow the player's size and the picture's shape
    // (another stream can have another shape).
    const refit = () => setZoom(zoomRef.current);
    const observer = new ResizeObserver(refit);
    observer.observe(surface);
    parent?.addEventListener("loadedmetadata", refit, true);
    parent?.addEventListener("resize", refit, true);
    return () => {
      observer.disconnect();
      parent?.removeEventListener("loadedmetadata", refit, true);
      parent?.removeEventListener("resize", refit, true);
      parent?.style.removeProperty(ZOOM_PROPERTY);
    };
  }, [setZoom]);

  // An offset from the centre of the player, where the zoom is anchored.
  const fromCenter = (clientX, clientY) => {
    const box = surfaceRef.current.getBoundingClientRect();
    return [clientX - box.left - box.width / 2, clientY - box.top - box.height / 2];
  };

  // React's wheel handler is passive and cannot stop the page scrolling.
  useEffect(() => {
    const surface = surfaceRef.current;
    if (!surface) return undefined;
    // Every wheel stays here, as on a fisheye picture in the same players:
    // one passed on would reach the still-picture zoom of the incident
    // preview underneath, or the page behind a modal that cannot scroll.
    const wheel = (event) => {
      event.preventDefault();
      event.stopPropagation();
      if (event.deltaY) setZoom(zoomPictureAt(zoomRef.current, event.deltaY, ...fromCenter(event.clientX, event.clientY)));
    };
    surface.addEventListener("wheel", wheel, { passive: false });
    return () => surface.removeEventListener("wheel", wheel);
  }, [setZoom]);

  const pinchDistance = (pointers) => {
    const [a, b] = [...pointers.values()];
    return Math.hypot(a.x - b.x, a.y - b.y);
  };
  const keep = (event) => event.stopPropagation();

  const reset = (event) => {
    event.stopPropagation();
    setZoom(PICTURE_ZOOM_RESET);
  };

  // Gestures here stay here, so a player's own zoom and pan (the incident
  // preview's) do not also act. A plain click still reaches the player.
  return <>
    <div
      ref={surfaceRef}
      className={`media-zoom-surface${zoomed ? " zoomed" : ""}`}
      aria-label={zoomed
        ? "Zoomed recording. Drag to move around, scroll or pinch to zoom, double-click to reset."
        : "Recording. Scroll or pinch to zoom."}
      onTouchStart={keep}
      onTouchMove={keep}
      onTouchEnd={keep}
      onPointerDown={(event) => {
        event.stopPropagation();
        const gesture = gestureRef.current;
        if (!gesture.pointers.size) gesture.moved = false;
        gesture.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
        if (gesture.pointers.size === 2) gesture.pinch = pinchDistance(gesture.pointers);
        event.currentTarget.setPointerCapture?.(event.pointerId);
      }}
      onPointerMove={(event) => {
        event.stopPropagation();
        const gesture = gestureRef.current;
        const previous = gesture.pointers.get(event.pointerId);
        if (!previous) return;
        const dx = event.clientX - previous.x;
        const dy = event.clientY - previous.y;
        if (!gesture.moved && Math.hypot(dx, dy) < 3 && gesture.pointers.size === 1) return;
        const current = zoomRef.current;
        if (gesture.pointers.size === 1) {
          // Nothing to move at full size: leave the click to the player.
          if (current.scale <= 1) return;
          gesture.moved = true;
          gesture.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
          setZoom({ scale: current.scale, x: current.x + dx, y: current.y + dy });
        } else if (gesture.pointers.size === 2) {
          gesture.moved = true;
          gesture.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
          const [a, b] = [...gesture.pointers.values()];
          const distance = pinchDistance(gesture.pointers);
          if (gesture.pinch > 0 && distance > 0) {
            setZoom(zoomPictureBy(current, distance / gesture.pinch, ...fromCenter((a.x + b.x) / 2, (a.y + b.y) / 2)));
          }
          gesture.pinch = distance;
        }
      }}
      onPointerUp={(event) => {
        event.stopPropagation();
        gestureRef.current.pointers.delete(event.pointerId);
      }}
      onPointerCancel={(event) => gestureRef.current.pointers.delete(event.pointerId)}
      // A drag must not also count as a click on the player underneath.
      onClickCapture={(event) => {
        if (gestureRef.current.moved) {
          gestureRef.current.moved = false;
          event.stopPropagation();
          event.preventDefault();
        }
      }}
      onDoubleClick={reset}
    />
    {zoomed ? <div className="fisheye-view-controls media-zoom-controls">
      <button type="button" className="fisheye-view-toggle" title="Show the whole picture again" onClick={reset}>Reset zoom</button>
    </div> : null}
  </>;
}

/**
 * Scroll or pinch to zoom, and drag to move around, an incident recording
 * from a camera with an ordinary lens, as the Timeline player allows
 * (useFollowCamera); a fisheye or panorama camera has FisheyeView instead.
 *
 * Render it inside the positioned element that holds the player's <video>
 * elements, next to FisheyeView. The zoom lasts until resetKey changes or the
 * player closes. Overlays drawn in camera-frame coordinates do not follow the
 * zoom, so pass disabled while one is on show. Nothing is drawn without
 * camera (its settings), so a player that does not pass one is unchanged.
 */
export function MediaZoom({ camera, resetKey = null, disabled = false }) {
  // Without the camera's settings its lens is unknown: no zoom until then.
  if (disabled || !camera || cameraFisheyeLens(camera)) return null;
  return <ZoomSurface key={resetKey ?? ""} />;
}
