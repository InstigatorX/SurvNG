// The detector's boxes drawn over a picture, for evaluation. Pure, so the
// scaling, the styling and the labels are tested without a browser. Shared
// by the comparison page and the review page (BoxedPicture.jsx).

export const KIND_COLOURS = Object.freeze({ person: "#3fa7ff", vehicle: "#ffb020", animal: "#4cd07d" });
export const OTHER_COLOUR = "#c8c8c8";
export const FLOOR_CONFIDENCE = 0.25; // the shadow run's floor_confidence default
export const SHOW_BOXES_KEY = "survng.shadowRun.showBoxes";

const KIND_OF = Object.freeze({ car: "vehicle", truck: "vehicle", bus: "vehicle", vehicle: "vehicle", person: "person" });

function clamp(value) {
  return Math.max(0, Math.min(1, Number(value) || 0));
}

/** Why a box did not count, in words ("" when it counted). */
export function ignoredReason(det, floor = FLOOR_CONFIDENCE) {
  if (det.ignored === "crop_unbacked") return "zoomed pass only";
  if (det.at_spot) return "parked or staying";
  if (det.in_zone === false) return "outside zones";
  if (Number(det.confidence || 0) < floor) return "below floor";
  return "";
}

/**
 * Shadow pictures' stored detections (normalised boxes with kind,
 * confidence, in_zone, at_spot) as shapes in 0..1 of the picture: counted
 * boxes solid in the kind's colour, ignored ones dashed and fainter.
 */
export function boxShapes(detections = [], { floor = FLOOR_CONFIDENCE } = {}) {
  const shapes = [];
  for (const det of detections || []) {
    const [x1, y1, x2, y2] = (det?.box || []).map(clamp);
    if (!(x2 > x1 && y2 > y1)) continue;
    const kind = det.kind || KIND_OF[String(det.label || "").toLowerCase()] || "animal";
    const reason = ignoredReason(det, floor);
    shapes.push({
      x: x1, y: y1, width: x2 - x1, height: y2 - y1,
      kind, colour: KIND_COLOURS[kind] || OTHER_COLOUR,
      counted: !reason, dashed: Boolean(reason), opacity: reason ? 0.55 : 1,
      label: `${kind} ${Math.round(Number(det.confidence || 0) * 100)}%${reason ? ` · ${reason}` : ""}`,
    });
  }
  return shapes;
}

/**
 * Today's cover boxes (the Incidents page's objectBoxes, in the pixels of
 * each object's detection frame) as the same shapes. ``objects`` is the card's
 * own list, to find each box's frame size by objectIndex.
 */
export function todayBoxShapes(boxes = [], objects = []) {
  const shapes = [];
  for (const box of boxes || []) {
    const object = objects[box.objectIndex] || {};
    const width = Number(object.detection_frame_width);
    const height = Number(object.detection_frame_height);
    if (!(width > 0 && height > 0)) continue;
    const label = String(box.label || "").toLowerCase();
    const kind = KIND_OF[label] || (["dog", "cat", "bird", "horse", "deer", "fox", "animal"].includes(label) ? "animal" : "");
    const counted = object.incident_eligible !== false;
    shapes.push({
      x: clamp(box.x1 / width), y: clamp(box.y1 / height),
      width: clamp(box.x2 / width) - clamp(box.x1 / width), height: clamp(box.y2 / height) - clamp(box.y1 / height),
      kind: kind || label, colour: KIND_COLOURS[kind] || OTHER_COLOUR,
      counted, dashed: !counted, opacity: counted ? 1 : 0.55,
      label: `${box.label} ${Math.round(Number(box.confidence || 0) * 100)}%${counted ? "" : " · did not count"}`,
    });
  }
  return shapes;
}

export const COVER_WIDTH_STEPS = Object.freeze([640, 960, 1280]);

/** Today's cover width: displayed width x device pixel ratio, up to a fixed step (cacheable), at most 1280. */
export function coverRequestWidth(displayedWidth, pixelRatio = 1) {
  const wanted = Math.ceil(Math.max(1, Number(displayedWidth) || 0) * Math.max(1, Number(pixelRatio) || 1));
  return COVER_WIDTH_STEPS.find((step) => step >= wanted) || COVER_WIDTH_STEPS[COVER_WIDTH_STEPS.length - 1];
}

/** "Show boxes", remembered in this browser (on unless turned off). */
export function readShowBoxes(storage) {
  try {
    return storage?.getItem(SHOW_BOXES_KEY) !== "off";
  } catch {
    return true;
  }
}

export function writeShowBoxes(storage, on) {
  try {
    storage?.setItem(SHOW_BOXES_KEY, on ? "on" : "off");
  } catch { /* the page works without storage */ }
}
