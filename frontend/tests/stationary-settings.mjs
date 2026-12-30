import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { STATIONARY_SETTINGS, cameraStationaryValue, globalStationaryValue, inheritOptionText, stationarySetting, stationaryStoredValue } from "../src/admin/stationarySettings.mjs";

// Labels change; fields and stored values do not.
assert.deepEqual(STATIONARY_SETTINGS.map((setting) => [setting.field, setting.label, setting.defaultValue]), [
  ["object_activity_attribution", "Parked and fixed objects", "enforce"],
  ["stationary_subject_presence", "When a learned object is just sitting there", "ignore"],
  ["stationary_person_suppression", "People standing or sitting still", "exempt"],
  ["parked_double_check_seconds", "Double-check a parked car before alerting", 5],
]);
assert.deepEqual(STATIONARY_SETTINGS.map((setting) => setting.options.map((option) => [option.value, option.text])), [
  [["enforce", "Enforce"], ["shadow", "Shadow"], ["off", "Off"]],
  [["ignore", "Ignore it until it moves"], ["activity", "Count it anyway"]],
  [["exempt", "Always count them"], ["suppress", "Ignore them like a parked car"]],
  [[0, "Off"], [3, "3 seconds"], [5, "5 seconds"], [10, "10 seconds"], [30, "30 seconds"]],
]);

// The inherit option names the global value's full option text.
const attribution = stationarySetting("object_activity_attribution");
const presence = stationarySetting("stationary_subject_presence");
const person = stationarySetting("stationary_person_suppression");
assert.equal(inheritOptionText(attribution, undefined), "Use global setting: Enforce");
assert.equal(inheritOptionText(attribution, { object_activity_attribution: "shadow" }), "Use global setting: Shadow");
assert.equal(inheritOptionText(attribution, { object_activity_attribution: "off" }), "Use global setting: Off");
assert.equal(inheritOptionText(presence, {}), "Use global setting: Ignore it until it moves");
assert.equal(inheritOptionText(presence, { stationary_subject_presence: "activity" }), "Use global setting: Count it anyway");
assert.equal(inheritOptionText(person, {}), "Use global setting: Always count them");
assert.equal(inheritOptionText(person, { stationary_person_suppression: "suppress" }), "Use global setting: Ignore them like a parked car");
assert.equal(globalStationaryValue(attribution, { object_activity_attribution: "bogus" }), "enforce");

// The double-check stores numbers; 0 (Off) is a value of its own, not "inherit".
const doubleCheck = stationarySetting("parked_double_check_seconds");
assert.equal(inheritOptionText(doubleCheck, {}), "Use global setting: 5 seconds");
assert.equal(inheritOptionText(doubleCheck, { parked_double_check_seconds: 0 }), "Use global setting: Off");
assert.equal(globalStationaryValue(doubleCheck, { parked_double_check_seconds: 7 }), 5);
assert.equal(globalStationaryValue(doubleCheck, { parked_double_check_seconds: "10" }), 10);
assert.equal(stationaryStoredValue(doubleCheck, "0"), 0);
assert.equal(stationaryStoredValue(doubleCheck, "30"), 30);
assert.equal(stationaryStoredValue(doubleCheck, "inherit"), "inherit");
assert.equal(stationaryStoredValue(attribution, "shadow"), "shadow");
assert.equal(cameraStationaryValue(doubleCheck, { parked_double_check_seconds: 0 }), 0);
assert.equal(cameraStationaryValue(doubleCheck, {}), "inherit");
assert.equal(cameraStationaryValue(attribution, { object_activity_attribution: "" }), "inherit");

// Both the camera panel and the global page use the shared fields, and no old label remains.
const source = readFileSync(new URL("../src/admin/ConfigPage.jsx", import.meta.url), "utf8");
assert.match(source, /<StationarySettingsFields detector=\{config\.detector\} camera=\{selectedCamera\} onChange=\{\(field, value\) => updateCamera\(selectedCamera\.id, \[field\], value\)\} \/>/);
assert.match(source, /<StationarySettingsFields detector=\{config\.detector\} onChange=\{\(field, value\) => updateConfig\(\["detector", field\], value\)\} \/>/);
for (const old of ["Repeated scene context", "Stationary subject presence", "Still people", "Prevent false incident labels", "Observe only", "Prevent labels", "Only on movement", "Always count a person"]) {
  assert.equal(source.includes(old), false, old);
}
