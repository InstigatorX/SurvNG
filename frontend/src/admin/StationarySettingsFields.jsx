import React from "react";
import { STATIONARY_SETTINGS, inheritOptionText, globalStationaryValue } from "./stationarySettings.mjs";

// The three stationary-subject selects. With `camera`, each offers "inherit"
// (shown as the global value's option text) and writes the camera's own field;
// otherwise it edits the global detector value.
export function StationarySettingsFields({ detector, camera = null, onChange }) {
  return STATIONARY_SETTINGS.map((setting) => {
    const value = camera
      ? camera[setting.field] || "inherit"
      : globalStationaryValue(setting, detector);
    return <label key={setting.field}>{setting.label}<select value={value} onChange={(event) => onChange(setting.field, event.target.value)}>
      {camera ? <option value="inherit">{inheritOptionText(setting, detector)}</option> : null}
      {setting.options.map((option) => <option key={option.value} value={option.value}>{option.text}</option>)}
    </select><small>{setting.help}</small></label>;
  });
}
