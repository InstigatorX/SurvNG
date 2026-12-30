import React from "react";
import { priorityNames } from "../incidentPriority.mjs";
import "./incident-priority.css";

const levels = Object.keys(priorityNames);

function togglePriority(current, level) {
  const selected = current === "all" ? levels : current.split(",");
  // As with the review toggles, switching off the last level selects the others.
  if (selected.length === 1 && selected[0] === level) {
    return levels.filter((value) => value !== level).join(",");
  }
  const next = selected.includes(level)
    ? selected.filter((value) => value !== level)
    : levels.filter((value) => selected.includes(value) || value === level);
  return next.length === levels.length ? "all" : next.join(",");
}

export function PriorityFilter({ value, onChange, children }) {
  return <section className="priority-filter" aria-label="Priority">
    <div><strong>Priority</strong>{children}</div>
    <div className="incident-filter-toggle compact incident-filter-segments priority-levels" role="group" aria-label="Priority filter">
      {levels.map((level) => {
        const pressed = value === "all" || value.split(",").includes(level);
        return <button key={level} type="button" aria-pressed={pressed} className={pressed ? "active" : ""}
          onClick={() => onChange(togglePriority(value, level))}>{level === "normal" ? "Med" : priorityNames[level]}</button>;
      })}
    </div>
  </section>;
}
