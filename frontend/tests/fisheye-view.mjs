import assert from "node:assert/strict";
import {
  cameraFisheyeLens,
  clampFisheyeView,
  fisheyeFitExtent,
  fisheyeFitScale,
  fisheyeFitSourcePoint,
  DEFAULT_FISHEYE_VIEW,
  defaultFisheyeView,
  fisheyeSourcePoint,
  panFisheyeView,
  panoramaVerticalFov,
  storedFisheyeLayout,
  storeFisheyeLayout,
  zoomFisheyeView,
} from "../src/fisheyeView.mjs";

const near = (actual, expected, message) => assert.ok(Math.abs(actual - expected) < 1e-6, `${message}: ${actual} != ${expected}`);

// Only a camera marked as a fisheye is flattened; settings are bounded.
assert.equal(cameraFisheyeLens({}), null);
assert.equal(cameraFisheyeLens({ live_view: { lens: { projection: "standard", fov_degrees: 180 } } }), null);
assert.deepEqual(cameraFisheyeLens({ live_view: { lens: { projection: "fisheye" } } }),
  { panorama: false, vfov: null, fov: 180, centerX: 0.5, centerY: 0.5, radius: 0.5 });
assert.deepEqual(cameraFisheyeLens({ live_view: { lens: { projection: "fisheye", fov_degrees: 999, center_x: 40, center_y: -3, radius: 28 } } }),
  { panorama: false, vfov: null, fov: 220, centerX: 0.4, centerY: 0, radius: 0.28 });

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

// A panorama strip: angle grows evenly across and up the frame.
const strip = cameraFisheyeLens({ live_view: { lens: { projection: "panorama", fov_degrees: 180 } } });
assert.deepEqual(strip, { panorama: true, vfov: null, fov: 180, centerX: 0.5, centerY: 0.5, radius: 0.5 });
const stripAspect = 2.25;
near(panoramaVerticalFov(strip, stripAspect), 80, "automatic panorama height");
near(panoramaVerticalFov({ ...strip, vfov: 70 }, stripAspect), 70, "set panorama height");
const stripCentre = fisheyeSourcePoint({ yaw: 0, pitch: 0, fov: 100 }, strip, 0, 0, 2, stripAspect);
near(stripCentre.u, 0.5, "panorama centre u");
near(stripCentre.v, 0.5, "panorama centre v");
// Turning 45 degrees right is a quarter of a 180-degree strip; 20 degrees up
// is a quarter of its 80-degree height.
const stripTurned = fisheyeSourcePoint({ yaw: 45, pitch: 20, fov: 60 }, strip, 0, 0, 1, stripAspect);
near(stripTurned.u, 0.75, "panorama yaw u");
near(stripTurned.v, 0.25, "panorama pitch v");
assert.equal(fisheyeSourcePoint({ yaw: 0, pitch: 0, fov: 60 }, strip, 0, 1, 0.3, stripAspect) === null, false);
assert.equal(fisheyeSourcePoint({ yaw: 0, pitch: 45, fov: 60 }, strip, 0, 0, 1, stripAspect), null);
// A panorama starts wider, and its view cannot be lifted off the short strip.
assert.deepEqual(defaultFisheyeView(strip), { yaw: 0, pitch: 0, fov: 170 });

// Once the frame and view shapes are known, a panorama view is held inside
// the strip: no point of the view falls outside the picture.
const shortStrip = { ...strip, vfov: 48 };
const insideStrip = (view, viewAspect) => [-1, -0.5, 0, 0.5, 1].every((x) => [-1, 0, 1].every((y) =>
  fisheyeSourcePoint({ ...view, yaw: view.yaw * 0.9999, pitch: view.pitch * 0.9999, fov: view.fov * 0.9999 }, shortStrip, x, y, viewAspect, stripAspect) !== null));
for (const viewAspect of [2.28, 16 / 9, 1, 0.6]) {
  const fit = { viewAspect, frameAspect: stripAspect };
  const widest = clampFisheyeView({ yaw: 0, pitch: 0, fov: 170 }, shortStrip, fit);
  assert.ok(insideStrip(widest, viewAspect), `widest view fills at aspect ${viewAspect}`);
  assert.equal(widest.pitch, 0);
  for (const corner of [{ yaw: 500, pitch: 500 }, { yaw: -500, pitch: -500 }]) {
    for (const fov of [170, 60, 30]) {
      const held = clampFisheyeView({ ...corner, fov }, shortStrip, fit);
      assert.ok(insideStrip(held, viewAspect), `view held in strip at aspect ${viewAspect}, fov ${fov}`);
    }
  }
}
// A 48-degree strip in a 2.28:1 view allows about 104 degrees across.
near(clampFisheyeView({ fov: 170 }, shortStrip, { viewAspect: 2.28, frameAspect: stripAspect }).fov,
  4 * Math.atan(2.28 * Math.tan(12 * Math.PI / 180)) * 180 / Math.PI, "widest view of a short strip");
// Zoomed in, the view can travel almost to the ends of the strip.
assert.ok(clampFisheyeView({ yaw: 500, fov: 30 }, shortStrip, { viewAspect: 2.28, frameAspect: stripAspect }).yaw > 70);
assert.deepEqual(defaultFisheyeView(lens), DEFAULT_FISHEYE_VIEW);
assert.deepEqual(clampFisheyeView({ yaw: 500, pitch: 500, fov: 80 }, strip), { yaw: 70, pitch: 30, fov: 80 });

// Fit: the whole picture, unrolled. A D260-style circle that spans a 4:3
// frame's width reaches 90 degrees to each side and 67.5 degrees up.
const circleFit = fisheyeFitExtent(lens, frameAspect);
near(circleFit.side, Math.PI / 2, "fisheye fit side");
near(circleFit.up, (67.5 * Math.PI) / 180, "fisheye fit up");
const fitCentre = fisheyeFitSourcePoint(lens, 0, 0, 16 / 9, frameAspect);
near(fitCentre.u, 0.5, "fit centre u");
near(fitCentre.v, 0.5, "fit centre v");
// The layout is about square, so in a 16:9 player it is held by its height:
// the top middle is the top of the frame, and the sides are past the picture.
const fitTop = fisheyeFitSourcePoint(lens, 0, 0.9999, 16 / 9, frameAspect);
assert.ok(fitTop && fitTop.v < 0.001, "fit reaches the top of the frame");
assert.equal(fisheyeFitSourcePoint(lens, 0.95, 0, 16 / 9, frameAspect), null);
const fitScale = fisheyeFitScale(circleFit, 16 / 9);
const fitEdge = fisheyeFitSourcePoint(lens, (circleFit.side / fitScale.x) * 0.9999, 0, 16 / 9, frameAspect);
assert.ok(fitEdge && fitEdge.u > 0.999, "fit reaches the side of the circle");
// A panorama fills the width; its top and bottom are the strip's.
const stripFit = fisheyeFitExtent({ ...strip, vfov: 48 }, stripAspect);
near(stripFit.side, Math.PI / 2, "panorama fit side");
near(stripFit.up, (24 * Math.PI) / 180, "panorama fit up");
const stripRight = fisheyeFitSourcePoint({ ...strip, vfov: 48 }, 0.9999, 0, 16 / 9, stripAspect);
assert.ok(stripRight && stripRight.u > 0.999, "panorama fit reaches the end of the strip");
const stripScale = fisheyeFitScale(stripFit, 16 / 9);
assert.ok(stripScale.y > 2 * Math.tan(stripFit.up / 2), "a panorama is letterboxed in a 16:9 player");

// The Fit / Pan choice is remembered per browser and defaults to Pan.
const layouts = new Map();
const layoutStorage = { getItem: (key) => layouts.get(key) ?? null, setItem: (key, value) => layouts.set(key, value) };
assert.equal(storedFisheyeLayout(layoutStorage), "pan");
storeFisheyeLayout(layoutStorage, "fit");
assert.equal(storedFisheyeLayout(layoutStorage), "fit");
storeFisheyeLayout(layoutStorage, "anything");
assert.equal(storedFisheyeLayout(layoutStorage), "pan");
assert.equal(storedFisheyeLayout({ getItem() { throw new Error("blocked"); } }), "pan");
storeFisheyeLayout({ setItem() { throw new Error("full"); } }, "fit");

console.log("fisheye view tests passed");
