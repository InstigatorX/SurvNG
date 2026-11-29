import assert from "node:assert/strict";
import {
  cameraFisheyeLens,
  clampFisheyeView,
  DEFAULT_FISHEYE_VIEW,
  fisheyeSourcePoint,
  fisheyeViewStorageKey,
  panFisheyeView,
  storedFisheyeView,
  storeFisheyeView,
  zoomFisheyeView,
} from "../src/fisheyeView.mjs";

const near = (actual, expected, message) => assert.ok(Math.abs(actual - expected) < 1e-6, `${message}: ${actual} != ${expected}`);

// Only a camera marked as a fisheye is flattened; settings are bounded.
assert.equal(cameraFisheyeLens({}), null);
assert.equal(cameraFisheyeLens({ live_view: { lens: { projection: "standard", fov_degrees: 180 } } }), null);
assert.deepEqual(cameraFisheyeLens({ live_view: { lens: { projection: "fisheye" } } }),
  { fov: 180, centerX: 0.5, centerY: 0.5, radius: 0.5 });
assert.deepEqual(cameraFisheyeLens({ live_view: { lens: { projection: "fisheye", fov_degrees: 999, center_x: 40, center_y: -3, radius: 28 } } }),
  { fov: 220, centerX: 0.4, centerY: 0, radius: 0.28 });

const lens = { fov: 180, centerX: 0.5, centerY: 0.5, radius: 0.5 };
const frameAspect = 4 / 3;
const ahead = { yaw: 0, pitch: 0, fov: 120 };

// Looking straight ahead, the middle of the view is the middle of the circle.
const centre = fisheyeSourcePoint(ahead, lens, 0, 0, 16 / 9, frameAspect);
near(centre.u, 0.5, "centre u");
near(centre.v, 0.5, "centre v");

// The right edge of a 120-degree view is 60 degrees off axis: two thirds of
// the way to the rim of a 180-degree circle, on the same row.
const right = fisheyeSourcePoint(ahead, lens, 1, 0, 16 / 9, frameAspect);
near(right.u, 0.5 + (60 / 90) * 0.5, "right edge u");
near(right.v, 0.5, "right edge v");

// Up in the view is up in the frame (smaller v), scaled by the frame shape.
const up = fisheyeSourcePoint({ yaw: 0, pitch: 0, fov: 60 }, lens, 0, 1, 1, frameAspect);
near(up.u, 0.5, "top edge u");
near(up.v, 0.5 - (30 / 90) * 0.5 * frameAspect, "top edge v");

// Turning the view moves its centre across the circle by the same angle.
const turned = fisheyeSourcePoint({ yaw: 45, pitch: 0, fov: 60 }, lens, 0, 0, 1, frameAspect);
near(turned.u, 0.75, "yaw u");
near(turned.v, 0.5, "yaw v");
const raised = fisheyeSourcePoint({ yaw: 0, pitch: 18, fov: 60 }, lens, 0, 0, 1, frameAspect);
near(raised.v, 0.5 - (18 / 90) * 0.5 * frameAspect, "pitch v");

// Beyond the circle, or where the circle is cut by the frame, there is no picture.
assert.equal(fisheyeSourcePoint({ yaw: 80, pitch: 0, fov: 120 }, lens, 1, 0, 1, frameAspect), null);
assert.equal(fisheyeSourcePoint({ yaw: 0, pitch: 80, fov: 60 }, lens, 0, 0, 1, frameAspect), null);

// Views stay inside the zoom range and near the image circle.
assert.deepEqual(clampFisheyeView({ yaw: 500, pitch: -500, fov: 5 }, lens), { yaw: 82.5, pitch: -82.5, fov: 30 });
assert.deepEqual(clampFisheyeView({ yaw: "x", fov: 900 }, lens), { yaw: 0, pitch: 0, fov: 170 });
assert.deepEqual(clampFisheyeView(null, lens), DEFAULT_FISHEYE_VIEW);

// Dragging right turns the view left, dragging down turns it up.
const panned = panFisheyeView({ yaw: 0, pitch: 0, fov: 100 }, lens, 80, 40, 800, 600);
near(panned.yaw, -10, "pan yaw");
near(panned.pitch, 5, "pan pitch");
assert.equal(zoomFisheyeView({ yaw: 0, pitch: 0, fov: 100 }, lens, 2).fov, 50);
assert.equal(zoomFisheyeView({ yaw: 0, pitch: 0, fov: 100 }, lens, 0.1).fov, 170);

// The chosen view is remembered per camera and survives a broken store.
const values = new Map();
const storage = { getItem: (key) => values.get(key) ?? null, setItem: (key, value) => values.set(key, value) };
storeFisheyeView(storage, "door", { yaw: 12.34, pitch: -5.06, fov: 95 });
assert.equal(values.get(fisheyeViewStorageKey("door")), JSON.stringify({ yaw: 12.3, pitch: -5.1, fov: 95 }));
assert.deepEqual(storedFisheyeView(storage, "door", lens), { yaw: 12.3, pitch: -5.1, fov: 95 });
assert.deepEqual(storedFisheyeView(storage, "other", lens), DEFAULT_FISHEYE_VIEW);
values.set(fisheyeViewStorageKey("door"), "{broken");
assert.deepEqual(storedFisheyeView(storage, "door", lens), DEFAULT_FISHEYE_VIEW);
assert.deepEqual(storedFisheyeView({ getItem() { throw new Error("blocked"); } }, "door", lens), DEFAULT_FISHEYE_VIEW);

console.log("fisheye view tests passed");
