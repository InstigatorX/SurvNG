import { useCallback, useEffect, useRef, useState } from "react";
import { PICTURE_ZOOM_RESET, clampPictureZoom, pinchPictureZoom, zoomPictureAt } from "../incidentNavigation.mjs";

// Mouse-wheel zoom, drag to pan and double-click to reset on an incident
// picture, as the old incident viewer offered. On touch screens: pinch to
// zoom, drag with one finger to pan a zoomed picture and double-tap to zoom
// in or reset. Give ``ref`` to the picture: it receives the wheel, the drag
// and the touches, and its unscaled size bounds the pan. The listeners follow
// the element even when the picture is replaced.
const DOUBLE_TAP_MS = 300;
const TAP_SLOP = 10;
const DOUBLE_TAP_SCALE = 2.5;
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

  // Touch listeners are native: React's are passive, and a pinch or a pan of a
  // zoomed picture must not also zoom or scroll the page. Only fingers on the
  // picture count.
  useEffect(() => {
    const surface = element;
    if (!enabled || !surface) return undefined;
    let gesture = null;
    let lastTap = null;
    function pictureCenter() {
      const box = surface.getBoundingClientRect();
      return { x: box.left + box.width / 2 - zoomRef.current.x, y: box.top + box.height / 2 - zoomRef.current.y };
    }
    function pinchStart(touches) {
      const [a, b] = [touches[0], touches[1]];
      const center = pictureCenter();
      return {
        type: "pinch", center, start: zoomRef.current,
        distance: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
        mid: { x: (a.clientX + b.clientX) / 2 - center.x, y: (a.clientY + b.clientY) / 2 - center.y },
      };
    }
    function panStart(touch, moved = false) {
      return { type: "pan", id: touch.identifier, startX: touch.clientX, startY: touch.clientY, panX: zoomRef.current.x, panY: zoomRef.current.y, moved, at: performance.now() };
    }
    // targetTouches would count only fingers on the same child (the image or one box).
    function pictureTouches(event) {
      return Array.from(event.touches).filter((touch) => surface.contains(touch.target));
    }
    function onTouchStart(event) {
      const touches = pictureTouches(event);
      if (touches.length >= 2) {
        event.preventDefault();
        gesture = pinchStart(touches);
        lastTap = null;
      } else if (touches.length === 1) {
        gesture = panStart(touches[0]);
        // A tap on a detected object opens Find similar; it is not half of a double-tap.
        if (event.target.closest?.(".story-box-hit")) gesture.moved = true;
      }
    }
    function onTouchMove(event) {
      if (!gesture) return;
      const touches = pictureTouches(event);
      if (gesture.type === "pinch" && touches.length >= 2) {
        event.preventDefault();
        const [a, b] = [touches[0], touches[1]];
        const { center } = gesture;
        setZoom(pinchPictureZoom(gesture.start, gesture.distance, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY), gesture.mid,
          { x: (a.clientX + b.clientX) / 2 - center.x, y: (a.clientY + b.clientY) / 2 - center.y }));
        return;
      }
      const touch = gesture.type === "pan" && touches.find((item) => item.identifier === gesture.id);
      if (!touch) return;
      const dx = touch.clientX - gesture.startX;
      const dy = touch.clientY - gesture.startY;
      if (Math.hypot(dx, dy) > TAP_SLOP) gesture.moved = true;
      // An unzoomed picture leaves one finger to scroll the page.
      if (zoomRef.current.scale <= 1) return;
      event.preventDefault();
      setZoom({ scale: zoomRef.current.scale, x: gesture.panX + dx, y: gesture.panY + dy });
    }
    function onTouchEnd(event) {
      if (!gesture) return;
      const touches = pictureTouches(event);
      if (touches.length === 1) {
        // One finger lifted from a pinch: the other carries on panning.
        gesture = panStart(touches[0], true);
        return;
      }
      if (touches.length) return;
      const ended = gesture;
      gesture = null;
      if (event.type !== "touchend" || ended.type !== "pan" || ended.moved || performance.now() - ended.at > DOUBLE_TAP_MS) {
        lastTap = null;
        return;
      }
      const now = performance.now();
      const point = { x: ended.startX, y: ended.startY };
      if (lastTap && now - lastTap.at <= DOUBLE_TAP_MS && Math.hypot(point.x - lastTap.x, point.y - lastTap.y) <= TAP_SLOP * 3) {
        event.preventDefault();
        lastTap = null;
        if (zoomRef.current.scale > 1) {
          setZoom(PICTURE_ZOOM_RESET);
        } else {
          const center = pictureCenter();
          const anchor = { x: point.x - center.x, y: point.y - center.y };
          setZoom(pinchPictureZoom(PICTURE_ZOOM_RESET, 1, DOUBLE_TAP_SCALE, anchor, anchor));
        }
        return;
      }
      lastTap = { ...point, at: now };
    }
    // Safari's own pinch gesture would zoom the page instead.
    function onGesture(event) { event.preventDefault(); }
    surface.addEventListener("touchstart", onTouchStart, { passive: false });
    surface.addEventListener("touchmove", onTouchMove, { passive: false });
    surface.addEventListener("touchend", onTouchEnd, { passive: false });
    surface.addEventListener("touchcancel", onTouchEnd, { passive: false });
    surface.addEventListener("gesturestart", onGesture, { passive: false });
    surface.addEventListener("gesturechange", onGesture, { passive: false });
    return () => {
      surface.removeEventListener("touchstart", onTouchStart);
      surface.removeEventListener("touchmove", onTouchMove);
      surface.removeEventListener("touchend", onTouchEnd);
      surface.removeEventListener("touchcancel", onTouchEnd);
      surface.removeEventListener("gesturestart", onGesture);
      surface.removeEventListener("gesturechange", onGesture);
    };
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
