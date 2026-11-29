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
];

export function stationarySetting(field) {
  return STATIONARY_SETTINGS.find((setting) => setting.field === field);
}

// The global value in force for a setting, falling back to its default.
export function globalStationaryValue(setting, detector) {
  const value = detector?.[setting.field];
  return setting.options.some((option) => option.value === value) ? value : setting.defaultValue;
}

export function stationaryOptionText(setting, value) {
  return setting.options.find((option) => option.value === value)?.text
    ?? setting.options.find((option) => option.value === setting.defaultValue).text;
}

// Text of a camera's "inherit" option: the full option text of the global value.
export function inheritOptionText(setting, detector) {
  return `Use global setting: ${stationaryOptionText(setting, globalStationaryValue(setting, detector))}`;
}
