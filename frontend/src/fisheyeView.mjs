// Flattening a round fisheye picture, or a wide panorama strip, in the viewer.
//
// A fisheye is modelled as equidistant: the distance of a point from the
// centre of the image circle grows in proportion to its angle from the lens
// axis. A panorama is modelled as a strip in which the angle to the side
// grows evenly across the frame and the angle up and down evenly along its
// height. The flattened view is a virtual camera that looks in a direction
// (yaw, pitch) and uses a stereographic projection, which stays close to an
// ordinary lens when zoomed in and still holds a very wide view together.
//
// fisheyeSourcePoint() is the reference for the fragment shader in
// shared/fisheyeRenderer.mjs; the two must stay in step.

const RADIANS = Math.PI / 180;

export const FISHEYE_VIEW_LIMITS = Object.freeze({ minFov: 30, maxFov: 170 });
export const DEFAULT_FISHEYE_VIEW = Object.freeze({ yaw: 0, pitch: 0, fov: 140 });
// A panorama starts as wide as its strip allows (see clampPanoramaView).
export const DEFAULT_PANORAMA_VIEW = Object.freeze({ yaw: 0, pitch: 0, fov: 170 });

/** The straight-ahead view a lens starts from and resets to. */
export function defaultFisheyeView(lens) {
  return clampFisheyeView(lens?.panorama ? DEFAULT_PANORAMA_VIEW : DEFAULT_FISHEYE_VIEW, lens);
}

/** Angle a panorama covers top to bottom, in degrees. */
export function panoramaVerticalFov(lens, frameAspect) {
  if (lens.vfov) return lens.vfov;
  return Math.max(20, Math.min(180, lens.fov / (frameAspect > 0 ? frameAspect : 2)));
}

function bounded(value, minimum, maximum, fallback) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(minimum, Math.min(maximum, number));
}

/** Lens settings of a camera, or null when its picture needs no flattening. */
export function cameraFisheyeLens(camera) {
  const lens = camera?.live_view?.lens;
  if (lens?.projection !== "fisheye" && lens?.projection !== "panorama") return null;
  const panorama = lens.projection === "panorama";
  return {
    panorama,
    // Null leaves a panorama's height to be worked out from the frame shape.
    vfov: panorama && Number(lens.vertical_fov_degrees) > 0 ? bounded(lens.vertical_fov_degrees, 20, 180, null) : null,
    fov: bounded(lens.fov_degrees, 90, 220, 180),
    centerX: bounded(lens.center_x, 0, 100, 50) / 100,
    centerY: bounded(lens.center_y, 0, 100, 50) / 100,
    radius: bounded(lens.radius, 10, 100, 50) / 100,
  };
}

/**
 * Keep a panorama view wholly inside the strip, so no empty band shows.
 *
 * A strip is much wider than it is tall, and a view that keeps shapes true
 * cannot show more height than the strip has. The widest allowed view is the
 * one whose middle just reaches the top and bottom of the strip.
 */
function clampPanoramaView(view, lens, fit) {
  const aspect = fit.viewAspect > 0 ? fit.viewAspect : 1;
  const height = panoramaVerticalFov(lens, fit.frameAspect);
  const tallest = aspect >= 1 ? 4 * Math.atan(aspect * Math.tan((height * RADIANS) / 4)) / RADIANS : height;
  const widest = aspect >= 1 ? lens.fov : 4 * Math.atan(Math.tan((lens.fov * RADIANS) / 4) / aspect) / RADIANS;
  const fov = bounded(view?.fov, FISHEYE_VIEW_LIMITS.minFov,
    Math.max(FISHEYE_VIEW_LIMITS.minFov, Math.min(FISHEYE_VIEW_LIMITS.maxFov, tallest, widest)), DEFAULT_PANORAMA_VIEW.fov);
  const scale = fisheyeViewScale(fov, aspect);
  // How far up, down and to the side the edge of the view reaches when it is
  // tilted by a pitch. Turning (yaw) only shifts the sideways reach.
  const extent = (pitch) => {
    const cp = Math.cos(pitch * RADIANS), sp = Math.sin(pitch * RADIANS);
    let up = -90, down = 90, side = 0;
    for (let step = -4; step <= 4; step += 1) {
      for (const [x, y] of [[step / 4, 1], [step / 4, -1], [1, step / 4]]) {
        const px = x * scale.x, py = y * scale.y;
        const spread = 1 + (px * px + py * py) / 4;
        const dx = px / spread, dy = py / spread, dz = (2 - spread) / spread;
        const latitude = Math.asin(Math.max(-1, Math.min(1, dy * cp + dz * sp))) / RADIANS;
        up = Math.max(up, latitude);
        down = Math.min(down, latitude);
        side = Math.max(side, Math.abs(Math.atan2(dx, dz * cp - dy * sp)) / RADIANS);
      }
    }
    return { up, down, side };
  };
  const fits = (pitch) => {
    const reached = extent(pitch);
    return reached.up <= height / 2 && reached.down >= -height / 2;
  };
  let lift = 0;
  if (fits(0)) {
    let beyond = height / 2;
    for (let pass = 0; pass < 24; pass += 1) {
      const middle = (lift + beyond) / 2;
      if (fits(middle)) lift = middle; else beyond = middle;
    }
  }
  const pitch = bounded(view?.pitch, -lift, lift, 0);
  const reach = Math.max(0, lens.fov / 2 - extent(pitch).side);
  return {
    yaw: bounded(view?.yaw, -reach, reach, 0),
    pitch,
    fov,
  };
}

/**
 * Keep a look direction and zoom inside what the lens can show.
 *
 * fit ({ viewAspect, frameAspect }) is known once a frame is on screen; with
 * it a panorama view is held inside the strip.
 */
export function clampFisheyeView(view, lens, fit = null) {
  if (lens?.panorama && fit) return clampPanoramaView(view, lens, fit);
  const fov = bounded(view?.fov, FISHEYE_VIEW_LIMITS.minFov, FISHEYE_VIEW_LIMITS.maxFov, DEFAULT_FISHEYE_VIEW.fov);
  // The centre of the view may travel until about half the view is past the
  // edge of the picture.
  const reach = Math.max(0, (lens?.fov ?? 180) / 2 - fov / 4);
  const lift = lens?.panorama ? Math.max(0, (lens.vfov ?? 80) / 2 - fov / 8) : reach;
  return {
    yaw: bounded(view?.yaw, -reach, reach, 0),
    pitch: bounded(view?.pitch, -lift, lift, 0),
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
  return fisheyeDirectionSourcePoint(lens, [lx, ly, lz], frameAspect);
}

/** Where in the camera frame a direction in front of the lens is drawn. */
export function fisheyeDirectionSourcePoint(lens, [lx, ly, lz], frameAspect) {
  if (lens.panorama) {
    const u = lens.centerX + Math.atan2(lx, lz) / (lens.fov * RADIANS);
    const v = lens.centerY - Math.asin(Math.max(-1, Math.min(1, ly))) / (panoramaVerticalFov(lens, frameAspect) * RADIANS);
    return u < 0 || u > 1 || v < 0 || v > 1 ? null : { u, v };
  }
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

// Fit: the whole picture at once, laid out as a cylinder unrolled flat.
// Across, the angle to the side grows evenly. Up and down it follows
// y = 2 tan(latitude / 2), which keeps shapes true near the horizon without
// stretching the top and bottom of a tall fisheye as far as Mercator would.

const MAX_FIT_LATITUDE = 80 * RADIANS;

/**
 * How far the picture reaches to the side and up/down, in radians.
 *
 * For a fisheye whose circle is cut by the frame, the cut decides; the reach
 * is measured straight ahead, where the picture reaches furthest.
 */
export function fisheyeFitExtent(lens, frameAspect) {
  const aspect = frameAspect > 0 ? frameAspect : 1;
  const half = (lens.fov / 2) * RADIANS;
  if (lens.panorama) {
    return {
      side: half,
      up: Math.min(MAX_FIT_LATITUDE, (panoramaVerticalFov(lens, aspect) / 2) * RADIANS),
    };
  }
  const sideways = Math.min(lens.centerX, 1 - lens.centerX) / lens.radius;
  const upward = Math.min(lens.centerY, 1 - lens.centerY) / (lens.radius * aspect);
  return {
    side: Math.min(half, sideways * half),
    up: Math.min(MAX_FIT_LATITUDE, half, upward * half),
  };
}

/** Half-extents of the fitted layout across a view of the given shape. */
export function fisheyeFitScale(extent, viewAspect) {
  const aspect = viewAspect > 0 ? viewAspect : 1;
  const width = extent.side;
  const height = 2 * Math.tan(extent.up / 2);
  return width / height > aspect
    ? { x: width, y: width / aspect }
    : { x: height * aspect, y: height };
}

/**
 * Where in the camera frame a point of the fitted layout comes from.
 *
 * Same arguments and result as fisheyeSourcePoint(), without a view.
 */
export function fisheyeFitSourcePoint(lens, x, y, viewAspect, frameAspect) {
  const extent = fisheyeFitExtent(lens, frameAspect);
  const scale = fisheyeFitScale(extent, viewAspect);
  const longitude = x * scale.x;
  const latitude = 2 * Math.atan((y * scale.y) / 2);
  if (Math.abs(longitude) > extent.side + 1e-9 || Math.abs(latitude) > extent.up + 1e-9) return null;
  // A straight-ahead view whose direction is the one asked for.
  return fisheyeDirectionSourcePoint(lens, [
    Math.cos(latitude) * Math.sin(longitude),
    Math.sin(latitude),
    Math.cos(latitude) * Math.cos(longitude),
  ], frameAspect);
}

export const FISHEYE_LAYOUT_STORAGE_KEY = "survng.fisheyeLayout";

/** "pan" (drag to look around) or "fit" (the whole picture), as last chosen. */
export function storedFisheyeLayout(storage) {
  try {
    return storage?.getItem(FISHEYE_LAYOUT_STORAGE_KEY) === "fit" ? "fit" : "pan";
  } catch {
    return "pan";
  }
}

export function storeFisheyeLayout(storage, layout) {
  try {
    storage?.setItem(FISHEYE_LAYOUT_STORAGE_KEY, layout === "fit" ? "fit" : "pan");
  } catch {
    // Private browsing or a full store: the choice lasts for this page only.
  }
}
