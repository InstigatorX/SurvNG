import assert from "node:assert/strict";
import {
  MAX_INCIDENT_RANGE_DAYS,
  clampIncidentRange,
  groupIncidentsByDay,
  incidentDayLabel,
  incidentDaysText,
  incidentPresetRange,
  incidentRangeDays,
  incidentWindowParams,
  shiftIncidentRange,
  togglePairedFilter,
} from "../src/incidentWindow.mjs";

const today = "2026-12-05";

assert.equal(incidentRangeDays("2026-12-05", "2026-12-05"), 1);
assert.equal(incidentRangeDays("2026-11-29", "2026-12-05"), 7);
// Across a daylight-saving change the count is still whole days.
assert.equal(incidentRangeDays("2026-10-31", "2026-11-02"), 3);

assert.deepEqual(incidentPresetRange(7, today), { start: "2026-11-29", end: today });
assert.deepEqual(incidentPresetRange(30, today), { start: "2026-11-06", end: today });

// The end the person moved is kept; the other gives way.
assert.deepEqual(clampIncidentRange("2026-12-04", "2026-12-01", today, "end"), { start: "2026-12-01", end: "2026-12-01" });
assert.deepEqual(clampIncidentRange("2026-12-04", "2026-12-01", today, "start"), { start: "2026-12-04", end: "2026-12-04" });
assert.deepEqual(clampIncidentRange("2026-10-01", "2026-12-05", today, "start"), { start: "2026-10-01", end: "2026-10-31" });
assert.deepEqual(clampIncidentRange("2026-10-01", "2026-12-05", today, "end"), { start: "2026-11-05", end: today });
assert.equal(incidentRangeDays(...Object.values(clampIncidentRange("2026-01-01", today, today))), MAX_INCIDENT_RANGE_DAYS);
// Never past today.
assert.deepEqual(clampIncidentRange("2026-12-01", "2026-12-09", today), { start: "2026-12-01", end: today });
assert.deepEqual(clampIncidentRange("2026-12-08", "2026-12-09", today, "start"), { start: today, end: today });

// Arrows move the whole window by its length, stopping at today.
assert.deepEqual(shiftIncidentRange("2026-11-29", today, -1, today), { start: "2026-11-22", end: "2026-11-28" });
assert.deepEqual(shiftIncidentRange("2026-11-22", "2026-11-28", 1, today), { start: "2026-11-29", end: today });
assert.deepEqual(shiftIncidentRange("2026-11-25", "2026-12-01", 1, today), { start: "2026-11-29", end: today });

assert.deepEqual(incidentWindowParams("", today), { day: today });
assert.deepEqual(incidentWindowParams("2026-11-29", today), { start_day: "2026-11-29", end_day: today });

assert.equal(incidentDayLabel("2026-12-04"), "Fri, Dec 4");
assert.equal(incidentDayLabel("2026-12-04", { weekday: "long" }), "Friday, Dec 4");

// Days follow the incidents' local start, in list order.
const groups = groupIncidentsByDay([
  { id: 1, start_at: "2026-12-05T14:00:00Z" },
  { id: 2, start_at: "2026-12-05T05:30:00Z" },
  { id: 3, start_at: "2026-12-05T04:30:00Z" },
  { id: 4, created_at: "2026-12-03T12:00:00Z" },
], "America/New_York");
assert.deepEqual(groups.map((group) => [group.day, group.incidents.map((incident) => incident.id)]),
  [["2026-12-05", [1, 2]], ["2026-12-04", [3]], ["2026-12-03", [4]]]);
assert.deepEqual(groupIncidentsByDay([], "UTC"), []);
// An incident running into the first day from the night before is that day's.
assert.deepEqual(groupIncidentsByDay([
  { id: 5, start_at: "2026-12-04T10:00:00Z" },
  { id: 6, start_at: "2026-12-03T23:50:00Z" },
], "UTC", "2026-12-04").map((group) => [group.day, group.incidents.length]), [["2026-12-04", 2]]);
assert.equal(incidentDaysText(1), "1 day");
assert.equal(incidentDaysText(7), "7 days");

// Objects and motion: both pressed shows both; one always stays pressed.
const kinds = ["object", "motion"];
assert.equal(togglePairedFilter("object", "motion", kinds), "all");
assert.equal(togglePairedFilter("all", "object", kinds), "motion");
assert.equal(togglePairedFilter("all", "motion", kinds), "object");
assert.equal(togglePairedFilter("object", "object", kinds), "motion");
assert.equal(togglePairedFilter("motion", "motion", kinds), "object");
