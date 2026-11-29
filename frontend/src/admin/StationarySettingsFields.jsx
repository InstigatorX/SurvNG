import React from "react";
import { STATIONARY_SETTINGS, inheritOptionText, globalStationaryValue, stationarySetting } from "./stationarySettings.mjs";

const ATTRIBUTION = stationarySetting("object_activity_attribution");

// The three stationary-subject selects under one heading. With `camera`, each
// offers "inherit" (shown as the global value's option text) and writes the
// camera's own field; otherwise it edits the global detector value. While the
// effective "Parked and fixed objects" value is Off the other two have no
// effect, so they are disabled; their stored values are left as they are.
export function StationarySettingsFields({ detector, camera = null, onChange }) {
  const globalAttribution = globalStationaryValue(ATTRIBUTION, detector);
  const ownAttribution = camera?.[ATTRIBUTION.field];
  const attributionOff = (camera && ownAttribution && ownAttribution !== "inherit" ? ownAttribution : globalAttribution) === "off";
  return <>
    <div className="detection-settings-subhead"><strong>Things that don't move</strong></div>
    {STATIONARY_SETTINGS.map((setting) => {
      const value = camera
        ? camera[setting.field] || "inherit"
        : globalStationaryValue(setting, detector);
      const disabled = attributionOff && setting !== ATTRIBUTION;
      return <label key={setting.field}>{setting.label}<select value={value} disabled={disabled} onChange={(event) => onChange(setting.field, event.target.value)}>
        {camera ? <option value="inherit">{inheritOptionText(setting, detector)}</option> : null}
        {setting.options.map((option) => <option key={option.value} value={option.value}>{option.text}</option>)}
      </select>{disabled ? <small>No effect while Parked and fixed objects is Off</small> : null}<small>{setting.help}</small></label>;
    })}
  </>;
}
