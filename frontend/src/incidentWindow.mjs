import { addDaysToDateKey, dateKeyForTimeZone } from "./shared/datetime.js";

// The incidents page lists one day by default. A range lists several days,
// start through end inclusive, at most this many (the server's limit too).
export const MAX_INCIDENT_RANGE_DAYS = 31;
export const INCIDENT_RANGE_PRESETS = [3, 7, 14, 30];
export const DEFAULT_INCIDENT_RANGE_DAYS = 7;

const DAY_MS = 86400000;

export function incidentRangeDays(start, end) {
  return Math.round((Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`)) / DAY_MS) + 1;
}

// A range that ends no later than today, starts no later than it ends, and
// covers at most MAX_INCIDENT_RANGE_DAYS. The end the person moved is kept;
// the other gives way.
export function clampIncidentRange(start, end, today, moved = "end") {
  let first = start <= today ? start : today;
  let last = end <= today ? end : today;
  if (first > last) {
    if (moved === "start") last = first;
    else first = last;
  }
  if (incidentRangeDays(first, last) > MAX_INCIDENT_RANGE_DAYS) {
    if (moved === "start") last = addDaysToDateKey(first, MAX_INCIDENT_RANGE_DAYS - 1);
    else first = addDaysToDateKey(last, 1 - MAX_INCIDENT_RANGE_DAYS);
  }
  if (last > today) last = today;
  return { start: first, end: last };
}

// The last `days` days, ending today.
export function incidentPresetRange(days, today) {
  return { start: addDaysToDateKey(today, 1 - days), end: today };
}

// The window before or after, the same length, never past today.
export function shiftIncidentRange(start, end, direction, today) {
  const length = incidentRangeDays(start, end);
  let last = addDaysToDateKey(end, direction * length);
  if (last > today) last = today;
  return { start: addDaysToDateKey(last, 1 - length), end: last };
}

// Query parameters naming the window: one day, or a range.
export function incidentWindowParams(rangeStart, day) {
  return rangeStart ? { start_day: rangeStart, end_day: day } : { day };
}

export function incidentDaysText(days) {
  return `${days} ${days === 1 ? "day" : "days"}`;
}

// "Fri, Dec 4" for a YYYY-MM-DD key, whatever the browser's time zone.
export function incidentDayLabel(dateKey, { weekday = "short" } = {}) {
  return new Intl.DateTimeFormat("en-US", { timeZone: "UTC", weekday, month: "short", day: "numeric" })
    .format(new Date(`${dateKey}T12:00:00Z`));
}

// Incidents in list order, split into runs of the same local day. One that
// began before firstDay and ran into it belongs to firstDay, as the server
// counts it.
export function groupIncidentsByDay(incidents, timeZone, firstDay = "") {
  const groups = [];
  for (const incident of incidents) {
    const at = incident?.start_at || incident?.created_at;
    const epoch = at ? Date.parse(at) : NaN;
    const started = Number.isFinite(epoch) ? dateKeyForTimeZone(epoch, timeZone) : "";
    const day = started && firstDay && started < firstDay ? firstDay : started;
    const last = groups.at(-1);
    if (last && last.day === day) last.incidents.push(incident);
    else groups.push({ day, incidents: [incident] });
  }
  return groups;
}

// Two toggles where both pressed means everything and one always stays
// pressed: turning off the only pressed one switches to the other.
export function togglePairedFilter(current, value, [first, second], both = "all") {
  const other = value === first ? second : first;
  if (current === both) return other;
  return current === value ? other : both;
}
