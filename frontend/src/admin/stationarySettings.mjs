// Labels for the stationary-subject settings, shared by the global detection
// page and the per-camera panel. Stored values never change here; only the
// text shown for them.
export const STATIONARY_SETTINGS = [
  {
    field: "object_activity_attribution",
    label: "Parked and fixed objects",
    defaultValue: "enforce",
    options: [
      { value: "enforce", text: "Enforce" },
      { value: "shadow", text: "Shadow" },
      { value: "off", text: "Off" },
    ],
    help: "SurvNG can learn that an object keeps sitting in the same spot, like a parked car, and stop raising incidents for it. Enforce: learn and ignore them. Shadow: learn and record what would be ignored, without ignoring anything. Off: don't learn. Anything that moves, arrives or leaves still counts.",
  },
  {
    field: "stationary_subject_presence",
    label: "When a learned object is just sitting there",
    defaultValue: "ignore",
    options: [
      { value: "ignore", text: "Ignore it until it moves" },
      { value: "activity", text: "Count it anyway" },
    ],
    help: "Applies to objects SurvNG has learned are parked or fixed. 'Ignore it until it moves' is the usual choice. 'Count it anyway' lets a parked car raise incidents and alerts just by being in view.",
  },
  {
    field: "stationary_person_suppression",
    label: "People standing or sitting still",
    defaultValue: "exempt",
    options: [
      { value: "exempt", text: "Always count them" },
      { value: "suppress", text: "Ignore them like a parked car" },
    ],
    help: "Whether someone who stays in one place can raise an incident and alert. Use 'Always count them' outdoors, where a person waiting matters. Use 'Ignore them like a parked car' for rooms where people sit for long periods.",
  },
  {
    field: "parked_double_check_seconds",
    label: "Double-check a parked car before alerting",
    defaultValue: 5,
    options: [
      { value: 0, text: "Off" },
      { value: 3, text: "3 seconds" },
      { value: 5, text: "5 seconds" },
      { value: 10, text: "10 seconds" },
      { value: 30, text: "30 seconds" },
    ],
    help: "When the only sign of activity is a parked car SurvNG already knows looking slightly different (snow, rain, a light switching on or off), wait this long for a clearer look before alerting. If the car is still in its spot, the incident is dropped and no alert goes out. People, new arrivals and cars seen moving are never delayed. Off alerts straight away, as before.",
  },
];

export function stationarySetting(field) {
  return STATIONARY_SETTINGS.find((setting) => setting.field === field);
}

// The global value in force for a setting, falling back to its default.
// Option values may be numbers; a select reports strings, so compare as text.
function stationaryOption(setting, value) {
  return value == null || value === "" ? undefined : setting.options.find((option) => String(option.value) === String(value));
}

// The stored form of a select's value: numeric settings store numbers.
export function stationaryStoredValue(setting, value) {
  if (value === "inherit") return value;
  return stationaryOption(setting, value)?.value ?? value;
}

export function globalStationaryValue(setting, detector) {
  return stationaryOption(setting, detector?.[setting.field])?.value ?? setting.defaultValue;
}

// A camera's own value, or "inherit" when it has none (0 is a value of its own).
export function cameraStationaryValue(setting, camera) {
  const value = camera?.[setting.field];
  return value == null || value === "" ? "inherit" : value;
}

export function stationaryOptionText(setting, value) {
  return stationaryOption(setting, value)?.text
    ?? stationaryOption(setting, setting.defaultValue).text;
}

// Text of a camera's "inherit" option: the full option text of the global value.
export function inheritOptionText(setting, detector) {
  return `Use global setting: ${stationaryOptionText(setting, globalStationaryValue(setting, detector))}`;
}
