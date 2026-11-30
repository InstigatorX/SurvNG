// Flattening a round fisheye picture in the viewer.
//
// The lens model is an equidistant fisheye: the distance of a point from the
// centre of the image circle grows in proportion to its angle from the lens
// axis. The flattened view is a virtual camera that looks in a direction
// (yaw, pitch) and uses a stereographic projection, which stays close to an
// ordinary lens when zoomed in and still holds a very wide view together.
//
// fisheyeSourcePoint() is the reference for the fragment shader in
// shared/fisheyeRenderer.mjs; the two must stay in step.

const RADIANS = Math.PI / 180;

export const FISHEYE_VIEW_LIMITS = Object.freeze({ minFov: 30, maxFov: 170 });
export const DEFAULT_FISHEYE_VIEW = Object.freeze({ yaw: 0, pitch: 0, fov: 140 });

function bounded(value, minimum, maximum, fallback) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(minimum, Math.min(maximum, number));
}

/** Lens settings of a camera, or null when its picture needs no flattening. */
export function cameraFisheyeLens(camera) {
  const lens = camera?.live_view?.lens;
  if (lens?.projection !== "fisheye") return null;
  return {
    fov: bounded(lens.fov_degrees, 90, 220, 180),
    centerX: bounded(lens.center_x, 0, 100, 50) / 100,
    centerY: bounded(lens.center_y, 0, 100, 50) / 100,
    radius: bounded(lens.radius, 10, 100, 50) / 100,
  };
}

/** Keep a look direction and zoom inside what the lens can show. */
export function clampFisheyeView(view, lens) {
  const fov = bounded(view?.fov, FISHEYE_VIEW_LIMITS.minFov, FISHEYE_VIEW_LIMITS.maxFov, DEFAULT_FISHEYE_VIEW.fov);
  // The centre of the view may travel until about half the view is past the
  // edge of the image circle.
  const reach = Math.max(0, (lens?.fov ?? 180) / 2 - fov / 4);
  return {
    yaw: bounded(view?.yaw, -reach, reach, 0),
    pitch: bounded(view?.pitch, -reach, reach, 0),
    fov,
  };
}

/** Half-extents of the view plane; the zoom angle spans the longer side. */
export function fisheyeViewScale(fov, aspect) {
  const scale = 2 * Math.tan((fov * RADIANS) / 4);
  const safeAspect = aspect > 0 ? aspect : 1;
  return safeAspect >= 1 ? { x: scale, y: scale / safeAspect } : { x: scale * safeAspect, y: scale };
}

/** Row-major rotation taking a view direction to a lens direction. */
export function fisheyeViewRotation(view) {
  const yaw = view.yaw * RADIANS;
  const pitch = view.pitch * RADIANS;
  const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
  return [
    cy, -sy * sp, sy * cp,
    0, cp, sp,
    -sy, -cy * sp, cy * cp,
  ];
}

/**
 * Where in the camera frame a point of the flattened view comes from.
 *
 * x and y run from -1 to 1 across the view (y up). Returns {u, v} as
 * fractions of the frame (v down), or null outside the image circle.
 */
export function fisheyeSourcePoint(view, lens, x, y, viewAspect, frameAspect) {
  const scale = fisheyeViewScale(view.fov, viewAspect);
  const px = x * scale.x;
  const py = y * scale.y;
  const r = Math.hypot(px, py);
  const theta = 2 * Math.atan(r / 2);
  const planar = r > 1e-9 ? Math.sin(theta) / r : 0;
  const dx = px * planar, dy = py * planar, dz = Math.cos(theta);
  const m = fisheyeViewRotation(view);
  const lx = m[0] * dx + m[1] * dy + m[2] * dz;
  const ly = m[3] * dx + m[4] * dy + m[5] * dz;
  const lz = m[6] * dx + m[7] * dy + m[8] * dz;
  const fromCentre = Math.acos(Math.max(-1, Math.min(1, lz))) / ((lens.fov / 2) * RADIANS);
  if (fromCentre > 1) return null;
  const length = Math.hypot(lx, ly);
  const ux = length > 1e-9 ? lx / length : 0;
  const uy = length > 1e-9 ? ly / length : 0;
  const u = lens.centerX + ux * fromCentre * lens.radius;
  const v = lens.centerY - uy * fromCentre * lens.radius * frameAspect;
  return u < 0 || u > 1 || v < 0 || v > 1 ? null : { u, v };
}

/** Move the view by a drag of (dx, dy) pixels across a view of the given size. */
export function panFisheyeView(view, lens, dx, dy, width, height) {
  const degreesPerPixel = view.fov / Math.max(1, Math.max(width, height));
  return clampFisheyeView({
    yaw: view.yaw - dx * degreesPerPixel,
    pitch: view.pitch + dy * degreesPerPixel,
    fov: view.fov,
  }, lens);
}

/** Zoom by a factor (above 1 narrows the view). */
export function zoomFisheyeView(view, lens, factor) {
  return clampFisheyeView({ ...view, fov: view.fov / (factor > 0 ? factor : 1) }, lens);
}

export function fisheyeViewStorageKey(cameraId) {
  return `survng.fisheyeView.${cameraId}`;
}

export function storedFisheyeView(storage, cameraId, lens) {
  try {
    const value = JSON.parse(storage?.getItem(fisheyeViewStorageKey(cameraId)) || "null");
    return clampFisheyeView(value && typeof value === "object" ? value : DEFAULT_FISHEYE_VIEW, lens);
  } catch {
    return clampFisheyeView(DEFAULT_FISHEYE_VIEW, lens);
  }
}

export function storeFisheyeView(storage, cameraId, view) {
  try {
    storage?.setItem(fisheyeViewStorageKey(cameraId), JSON.stringify({
      yaw: Math.round(view.yaw * 10) / 10,
      pitch: Math.round(view.pitch * 10) / 10,
      fov: Math.round(view.fov * 10) / 10,
    }));
  } catch {
    // Private browsing or a full store: the view simply is not remembered.
  }
}
