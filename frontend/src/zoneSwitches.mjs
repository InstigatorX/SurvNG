// A zone's two switches, as the zone editor shows them. The saved keys stay
// as they are: Motion is `exclude_from_ema` (Ignore = true) and Objects is
// `behavior` (Count = "incident", Ignore = "ignore", Label only = "none").

export const ZONE_MOTION_OPTIONS = [["count", "Count"], ["ignore", "Ignore"]];
export const ZONE_OBJECT_OPTIONS = [["count", "Count"], ["ignore", "Ignore"], ["label", "Label only"]];

const OBJECTS_BY_BEHAVIOR = { incident: "count", ignore: "ignore", none: "label" };
const BEHAVIOR_BY_OBJECTS = { count: "incident", ignore: "ignore", label: "none" };

export function zoneSwitches(zone) {
  return {
    motion: zone?.exclude_from_ema === true ? "ignore" : "count",
    // A zone saved without a behavior is an incident zone.
    objects: OBJECTS_BY_BEHAVIOR[zone?.behavior] || "count",
  };
}

// The saved fields for the switches given; a switch left out is not changed.
export function zoneSwitchPatch({ motion, objects } = {}) {
  const patch = {};
  if (motion === "count" || motion === "ignore") patch.exclude_from_ema = motion === "ignore";
  if (BEHAVIOR_BY_OBJECTS[objects]) patch.behavior = BEHAVIOR_BY_OBJECTS[objects];
  return patch;
}

export function applyZoneSwitches(zone, switches) {
  return { ...zone, ...zoneSwitchPatch(switches) };
}

// Classes and confidence decide which objects the zone counts or ignores.
export function zoneObjectFieldsApply(zone) {
  return zoneSwitches(zone).objects !== "label";
}

// "Motion ignored · Objects ignored (cat, dog)"
export function zoneSummary(zone) {
  const { motion, objects } = zoneSwitches(zone);
  const classes = (zone?.object_classes || []).map((item) => String(item).trim()).filter(Boolean);
  const listed = classes.length ? ` (${classes.join(", ")})` : "";
  const objectText = objects === "label" ? "Objects label only"
    : `Objects ${objects === "ignore" ? "ignored" : "counted"}${listed}`;
  return `Motion ${motion === "ignore" ? "ignored" : "counted"} · ${objectText}`;
}
