import React from "react";
import { priorityNames } from "../incidentPriority.mjs";
import "./incident-priority.css";

export function PriorityBadge({ incident, onExplain }) {
  const priority = Object.hasOwn(priorityNames, incident.priority) ? incident.priority : "normal";
  const name = priorityNames[priority];
  return <button type="button" className={`incident-priority-badge priority-${priority}`}
    aria-label={`Explain ${name.toLowerCase()} priority`} title={incident.priority_reason || "Explain priority"}
    onClick={() => onExplain(incident)}>{name}</button>;
}
