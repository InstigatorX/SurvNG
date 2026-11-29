import React from "react";
import { incidentTriggerLabel } from "../incidentNavigation.mjs";
import { formatDuration, formatTimeOnly } from "../shared/format.js";
import { visualSearchObjects } from "../visualSearch.mjs";

// Box coordinates, counts, trigger, times and the loaded picture's size.
// Moved from the old incident viewer's inspector for the incident page.
// ``event`` gives the trigger and the objects whose boxes are listed; objects
// without a box (scene objects carry theirs on observations) are left out.
export function IncidentTechnicalDetails({ incident, event = incident, imageSize = null, timeZone }) {
  const objects = visualSearchObjects(event).filter((object) => object.box);
  return (
    <div className="incident-technical-body">
      {objects.length ? <div className="incident-technical-objects">{objects.map((object, index) => {
        const box = object.box || {};
        return <code key={`${object.label}-${index}`}>{object.label}: {Math.round(Number(box.x1 || 0))}, {Math.round(Number(box.y1 || 0))} → {Math.round(Number(box.x2 || 0))}, {Math.round(Number(box.y2 || 0))}</code>;
      })}</div> : null}
      <dl>
        <div><dt>Events</dt><dd>{incident.event_count || incident.events?.length || 1}</dd></div>
        <div><dt>Selected trigger</dt><dd>{incidentTriggerLabel(event)}</dd></div>
        <div><dt>Additional motion</dt><dd>{incident.motion_observation_count || incident.motion_observations?.length || 0}</dd></div>
        <div><dt>Duration</dt><dd>{formatDuration(incident.duration_seconds || 0)}</dd></div>
        <div><dt>Start</dt><dd>{formatTimeOnly(incident.start_at || incident.created_at, timeZone)}</dd></div>
        <div><dt>End</dt><dd>{formatTimeOnly(incident.end_at || incident.created_at, timeZone)}</dd></div>
        <div><dt>Loaded image</dt><dd>{imageSize?.width && imageSize?.height ? `${imageSize.width} × ${imageSize.height} px` : "—"}</dd></div>
      </dl>
    </div>
  );
}
