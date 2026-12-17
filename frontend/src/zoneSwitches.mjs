// A zone's two switches, as the zone editor shows them. Motion is
// `exclude_from_ema` (Ignore = true) with `motion_incidents` (Detect only =
// false: motion still helps find objects but opens no motion incident), and
// Objects is `behavior` (Count = "incident", Ignore = "ignore", No effect = "none").

export const ZONE_MOTION_OPTIONS = [["count", "Count"], ["detect", "Detect only"], ["ignore", "Ignore"]];
export const ZONE_OBJECT_OPTIONS = [["count", "Count"], ["ignore", "Ignore"], ["none", "No effect"]];

const OBJECTS_BY_BEHAVIOR = { incident: "count", ignore: "ignore", none: "none" };
const BEHAVIOR_BY_OBJECTS = { count: "incident", ignore: "ignore", none: "none" };
const MOTION_FIELDS = {
  count: { exclude_from_ema: false, motion_incidents: true },
  detect: { exclude_from_ema: false, motion_incidents: false },
  ignore: { exclude_from_ema: true, motion_incidents: true },
};
const MOTION_TEXT = { count: "Motion counted", detect: "Motion for detection only", ignore: "Motion ignored" };

export function zoneSwitches(zone) {
  return {
    motion: zone?.exclude_from_ema === true ? "ignore" : zone?.motion_incidents === false ? "detect" : "count",
    // A zone saved without a behavior is an incident zone.
    objects: OBJECTS_BY_BEHAVIOR[zone?.behavior] || "count",
  };
}

// The saved fields for the switches given; a switch left out is not changed.
export function zoneSwitchPatch({ motion, objects } = {}) {
  const patch = {};
  if (MOTION_FIELDS[motion]) Object.assign(patch, MOTION_FIELDS[motion]);
  if (BEHAVIOR_BY_OBJECTS[objects]) patch.behavior = BEHAVIOR_BY_OBJECTS[objects];
  return patch;
}

export function applyZoneSwitches(zone, switches) {
  return { ...zone, ...zoneSwitchPatch(switches) };
}

// Classes and confidence decide which objects the zone counts or ignores.
export function zoneObjectFieldsApply(zone) {
  return zoneSwitches(zone).objects !== "none";
}

// "Motion ignored · Objects ignored (cat, dog)"
export function zoneSummary(zone) {
  const { motion, objects } = zoneSwitches(zone);
  const classes = (zone?.object_classes || []).map((item) => String(item).trim()).filter(Boolean);
  const listed = classes.length ? ` (${classes.join(", ")})` : "";
  const objectText = objects === "none" ? "Objects unaffected"
    : `Objects ${objects === "ignore" ? "ignored" : "counted"}${listed}`;
  return `${MOTION_TEXT[motion]} · ${objectText}`;
}
