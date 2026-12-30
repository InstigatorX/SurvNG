// A zone's two switches, as the zone editor shows them. Motion is
// `exclude_from_ema` (Ignore = true) with `motion_incidents` (Detect = false:
// motion still helps find objects but reports no motion incident), and
// Objects is `behavior` (Report = "incident", Ignore = "ignore", No Effect = "none").

export const ZONE_MOTION_OPTIONS = [["report", "Report"], ["detect", "Detect"], ["ignore", "Ignore"]];
export const ZONE_OBJECT_OPTIONS = [["report", "Report"], ["ignore", "Ignore"], ["none", "No Effect"]];

const OBJECTS_BY_BEHAVIOR = { incident: "report", ignore: "ignore", none: "none" };
const BEHAVIOR_BY_OBJECTS = { report: "incident", ignore: "ignore", none: "none" };
const MOTION_FIELDS = {
  report: { exclude_from_ema: false, motion_incidents: true },
  detect: { exclude_from_ema: false, motion_incidents: false },
  ignore: { exclude_from_ema: true, motion_incidents: true },
};
const MOTION_LABELS = Object.fromEntries(ZONE_MOTION_OPTIONS);
const OBJECT_LABELS = Object.fromEntries(ZONE_OBJECT_OPTIONS);

export function zoneSwitches(zone) {
  return {
    motion: zone?.exclude_from_ema === true ? "ignore" : zone?.motion_incidents === false ? "detect" : "report",
    // A zone saved without a behavior is an incident zone.
    objects: OBJECTS_BY_BEHAVIOR[zone?.behavior] || "report",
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

// Classes and confidence decide which objects the zone reports or ignores.
export function zoneObjectFieldsApply(zone) {
  return zoneSwitches(zone).objects !== "none";
}

// "Motion: Ignore · Objects: Ignore (cat, dog)"
export function zoneSummary(zone) {
  const { motion, objects } = zoneSwitches(zone);
  const classes = (zone?.object_classes || []).map((item) => String(item).trim()).filter(Boolean);
  const listed = classes.length && objects !== "none" ? ` (${classes.join(", ")})` : "";
  return `Motion: ${MOTION_LABELS[motion]} · Objects: ${OBJECT_LABELS[objects]}${listed}`;
}
