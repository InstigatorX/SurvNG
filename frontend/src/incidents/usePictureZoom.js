import { useCallback, useEffect, useRef, useState } from "react";
import { PICTURE_ZOOM_RESET, clampPictureZoom, zoomPictureAt } from "../incidentNavigation.mjs";

// Mouse-wheel zoom, drag to pan and double-click to reset on an incident
// picture, as the old incident viewer offered. Give ``ref`` to the picture:
// it receives the wheel and the drag, and its unscaled size bounds the pan.
// The listener follows the element even when the picture is replaced. Touch
// is left to the browser.
export function usePictureZoom({ enabled = true, resetKey = null } = {}) {
  const [element, setElement] = useState(null);
  const pictureRef = useRef(null);
  pictureRef.current = element;
  const [zoom, setZoomState] = useState(PICTURE_ZOOM_RESET);
  const zoomRef = useRef(zoom);
  const gestureRef = useRef({ pointerId: null, startX: 0, startY: 0, panX: 0, panY: 0 });
  const setZoom = useCallback((next) => {
    const picture = pictureRef.current;
    const clamped = clampPictureZoom(next, picture?.offsetWidth, picture?.offsetHeight);
    zoomRef.current = clamped;
    setZoomState(clamped);
  }, []);
  const reset = useCallback(() => setZoom(PICTURE_ZOOM_RESET), [setZoom]);
  useEffect(() => { reset(); }, [resetKey, enabled, element, reset]);

  // React's wheel handler is passive and cannot stop the page scrolling.
  useEffect(() => {
    const surface = element;
    if (!enabled || !surface) return undefined;
    function onWheel(event) {
      const picture = pictureRef.current;
      if (!picture) return;
      event.preventDefault();
      const box = picture.getBoundingClientRect();
      // The box is the scaled picture; its centre is the unscaled centre moved by the pan.
      const centerX = box.left + box.width / 2 - zoomRef.current.x;
      const centerY = box.top + box.height / 2 - zoomRef.current.y;
      setZoom(zoomPictureAt(zoomRef.current, event.deltaY, event.clientX - centerX, event.clientY - centerY));
    }
    surface.addEventListener("wheel", onWheel, { passive: false });
    return () => surface.removeEventListener("wheel", onWheel);
  }, [enabled, element, setZoom]);

  const handlers = enabled ? {
    onPointerDown(event) {
      if (event.pointerType === "touch" || zoomRef.current.scale <= 1) return;
      event.preventDefault();
      event.currentTarget.setPointerCapture?.(event.pointerId);
      gestureRef.current = { pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, panX: zoomRef.current.x, panY: zoomRef.current.y };
    },
    onPointerMove(event) {
      const gesture = gestureRef.current;
      if (gesture.pointerId !== event.pointerId || zoomRef.current.scale <= 1) return;
      event.preventDefault();
      setZoom({ scale: zoomRef.current.scale, x: gesture.panX + event.clientX - gesture.startX, y: gesture.panY + event.clientY - gesture.startY });
    },
    onPointerUp(event) {
      if (gestureRef.current.pointerId === event.pointerId) gestureRef.current.pointerId = null;
    },
    onPointerCancel(event) {
      if (gestureRef.current.pointerId === event.pointerId) gestureRef.current.pointerId = null;
    },
    onDoubleClick(event) {
      if (zoomRef.current.scale <= 1) return;
      event.preventDefault();
      reset();
    },
  } : {};
  return { zoom, reset, handlers, ref: setElement };
}
