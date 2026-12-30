import assert from "node:assert/strict";
import {
  activityBuckets,
  activityCovers,
  activityDelta,
  activityModel,
  decodeActivity,
  localClock,
  ruleCandidates,
  silentCameras,
  stackHeights,
  zonedFormat,
} from "../src/activityAnalytics.mjs";

const zone = "America/New_York";
// Tuesday 2026-12-08 15:30 in New York (20:30 UTC).
const now = Date.UTC(2026, 11, 8, 20, 30) / 1000;
const at = (day, hour, minute = 0) => Date.UTC(2026, 11, day, hour + 5, minute) / 1000; // New York is UTC-5 in December

const payload = {
  generated_at: now,
  truncated: false,
  cameras: ["drive", "gate", "garage"],
  labels: ["car", "person", "dog"],
  zones: ["Driveway", "Side Gate"],
  rows: [
    [at(8, 9), 0, [0], [0], [0]], // today, car, unreviewed
    [at(8, 14), 1, [0, 1], [1], [0, 1]], // today, person on two cameras
    [at(8, 16), 0, [0], [0], [0]], // today but after "now": future rows are ignored
    [at(7, 2, 15), 0, [1], [1], [1]], // after hours person
    [at(7, 3, 5), 0, [1], [1], [1]], // after hours person
    [at(6, 3, 30), 0, [1], [1], [1]], // after hours person
    [at(5, 12), 1, [0], [2], []],
    [at(1, 10), 1, [0], [0], [0]], // previous week, Tuesday before "now"
    [at(1, 17), 1, [0], [0], [0]], // previous week, Tuesday after the same elapsed time: excluded
    [at(30 - 30 + 1, 0), 1, [0], [0], []],
  ],
};
// Garage was busy (6 a day) until 20 hours ago.
for (let day = 1; day <= 7; day += 1) for (let index = 0; index < 6; index += 1) payload.rows.push([at(day, 8 + index), 1, [2], [], []]);
payload.rows.push([now - 20 * 3600, 1, [2], [], []]);

const data = decodeActivity(payload);
assert.equal(data.incidents.length, payload.rows.length);
assert.deepEqual(data.incidents[1].cameras, ["drive", "gate"]);
assert.deepEqual(data.incidents[1].labels, ["person"]);
assert.equal(decodeActivity({ rows: [[null], "x"] }).incidents.length, 0);

const clock = localClock(zone);
assert.deepEqual(clock(at(8, 0)), { date: "2026-12-08", hour: 0, minute: 0, weekday: 1, hourKey: "2026-12-08T00" });
const week = activityBuckets(now, "7d", clock);
assert.deepEqual(week.keys, ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"]);
assert.equal(week.previousKeys[6], "2026-12-01");
const day = activityBuckets(now, "24h", clock);
assert.equal(day.keys[23], "2026-12-08T15");
assert.equal(day.keys[0], "2026-12-07T16");

const model = activityModel({ ...data, timeZone: zone, range: "7d", metric: "all" });
const kpi = Object.fromEntries(model.kpis.map((item) => [item.key, item]));
const garageThisWeek = 6 * 6 + 1; // Dec 2..7, plus the last one
assert.equal(kpi.all.value, 6 + garageThisWeek);
assert.equal(model.total, kpi.all.value);
assert.equal(model.chart.current.reduce((sum, value) => sum + value, 0), kpi.all.value);
assert.equal(model.heat.counts.flat().reduce((sum, value) => sum + value, 0), kpi.all.value);
assert.equal(kpi.all.previous, 1 + 6 + 1); // Dec 1: the 10:00 car, garage's six, the midnight row; not the 17:00 car
assert.equal(kpi.person.value, 4);
assert.equal(kpi.vehicle.value, 1);
assert.equal(kpi.night.value, 3);
assert.equal(kpi.night.problem, true);
assert.equal(kpi.unreviewed.value, 4);
assert.equal(kpi.unreviewed.problem, false);
// A two-camera incident counts once in the total and once on each camera.
assert.deepEqual(model.cameras.map((row) => [row.key, row.count]), [["garage", 37], ["drive", 3], ["gate", 4]].sort((a, b) => b[1] - a[1]));
assert.equal(model.cameras.find((row) => row.key === "garage").silentHours, 20);
assert.equal(model.heat.nightPeople[0][2], 1); // Monday 02:00

const people = activityModel({ ...data, timeZone: zone, range: "7d", metric: "person" });
assert.equal(people.total, 4);
assert.deepEqual(people.labels.map((row) => row.key), ["person"]);
const gate = activityModel({ ...data, timeZone: zone, range: "7d", metric: "all", camera: "gate" });
assert.equal(gate.total, 4);
assert.deepEqual(gate.cameras.map((row) => row.key), ["gate", "drive"]);
const cars = activityModel({ ...data, timeZone: zone, range: "24h", metric: "all", label: "car" });
assert.equal(cars.total, 1);
assert.equal(cars.chart.current[23 - 6], 1); // 09:00 is six hours before the 15:00 bucket

assert.deepEqual([...silentCameras(data.incidents, now)], [["garage", 20]]);
assert.deepEqual(activityDelta(7, 3), { text: "was 3", tone: "" });
assert.deepEqual(activityDelta(110, 100), { text: "+10%", tone: "" });
assert.deepEqual(activityDelta(110, 100, { lowerIsBetter: true }), { text: "+10%", tone: "down" });
assert.deepEqual(activityDelta(90, 100, { lowerIsBetter: true }), { text: "−10%", tone: "up" });
assert.deepEqual(activityDelta(100, 100), { text: "same", tone: "" });

// Rows fetched for 7 days must not be counted as 30 days.
assert.equal(data.days, 0);
assert.equal(activityCovers({ ...data, days: 15 }, "7d"), true);
assert.equal(activityCovers({ ...data, days: 15 }, "30d"), false);
assert.equal(activityCovers(null, "24h"), false);

// When clocks go back (New York, 2026-11-01 02:00 EDT -> 01:00 EST) the hour
// 01:00 happens twice: two buckets, one incident in each.
const fallBack = Date.UTC(2026, 10, 1, 10, 30) / 1000; // 05:30 EST
const firstOne = Date.UTC(2026, 10, 1, 5, 20) / 1000; // 01:20 EDT
const secondOne = Date.UTC(2026, 10, 1, 6, 20) / 1000; // 01:20 EST
const dst = activityModel({ now: fallBack, timeZone: zone, range: "24h", incidents: [firstOne, secondOne].map((t) => ({ t, reviewed: true, cameras: ["drive"], labels: [], zones: [] })) });
assert.equal(dst.total, 2);
const ones = dst.chart.starts.map((start, index) => [start, dst.chart.current[index]]).filter(([start]) => clock(start).hour === 1);
assert.deepEqual(ones.map(([, value]) => value), [1, 1]);

// Silent cameras: only configured ones, and none when truncation hides the usual rate.
assert.deepEqual([...silentCameras(data.incidents, now, { configured: ["drive", "gate"] })], []);
assert.deepEqual([...silentCameras(data.incidents, now, { configured: ["garage"] })], [["garage", 20]]);
const removed = activityModel({ ...data, timeZone: zone, range: "7d", configured: ["drive", "gate"] });
assert.equal(removed.cameras.find((row) => row.key === "garage").silentHours, 0);
const recent = data.incidents.filter((row) => row.t > now - 7.5 * 86400);
assert.deepEqual([...silentCameras(recent, now)], [["garage", 20]]); // enough rows for the usual rate...
assert.deepEqual([...silentCameras(recent, now, { truncated: true })], []); // ...but a cut cannot vouch for it

// Truncated rows that do not reach the previous period: no comparison at all.
const cut = activityModel({ ...data, incidents: data.incidents.filter((row) => row.t >= at(3, 0)), truncated: true, timeZone: zone, range: "7d" });
assert.equal(cut.comparable, false);
assert.equal(cut.chart.previous, null);
assert.ok(cut.kpis.every((item) => item.previous === null));
assert.equal(cut.kpis.find((item) => item.key === "night").problem, false);
assert.ok(cut.cameras.every((row) => row.previous === null));
assert.deepEqual(activityDelta(10, null), { text: "", tone: "" });
// Truncated rows that do reach back past the previous period still compare.
const reached = activityModel({ ...data, truncated: true, timeZone: zone, range: "24h" });
assert.equal(reached.comparable, true);
// 7d: the previous period is Nov 25 to Dec 1; rows reaching back to 23:59 on
// Nov 24 prove it complete (the old check wanted noon on Nov 24).
const lateRow = { t: at(-6, 23, 59), reviewed: true, cameras: ["drive"], labels: [], zones: [] };
const edge = activityModel({ ...data, incidents: [...data.incidents.filter((row) => row.t > lateRow.t), lateRow], truncated: true, timeZone: zone, range: "7d" });
assert.equal(edge.comparable, true);
// Across the fall-back change (Nov 1): 7d from Nov 10 15:45 EST compares with
// Oct 28-Nov 3, which starts at 00:00 EDT. Rows reaching only to 00:40 that day
// cannot prove it complete; rows reaching to 22:50 the night before can.
const dstNow = Date.UTC(2026, 10, 10, 20, 45) / 1000;
const dstRow = (t) => ({ t, reviewed: true, cameras: ["drive"], labels: [], zones: [] });
const recentRows = [dstRow(dstNow - 3600)];
assert.equal(activityModel({ now: dstNow, timeZone: zone, range: "7d", truncated: true, incidents: [...recentRows, dstRow(Date.UTC(2026, 9, 28, 4, 40) / 1000)] }).comparable, false);
assert.equal(activityModel({ now: dstNow, timeZone: zone, range: "7d", truncated: true, incidents: [...recentRows, dstRow(Date.UTC(2026, 9, 28, 2, 50) / 1000)] }).comparable, true);

// An unknown stored zone falls back to the browser's zone instead of throwing.
assert.doesNotThrow(() => zonedFormat("Not/AZone", { hour: "numeric" }).format(new Date()));
assert.doesNotThrow(() => activityModel({ ...data, timeZone: "Not/AZone", range: "24h" }));

// Half-hour zones: hourly buckets start on local hours (Kolkata is UTC+5:30).
const kolkata = localClock("Asia/Kolkata");
const kolkataNow = Date.UTC(2026, 11, 8, 10, 50) / 1000; // 16:20 IST
const kolkataDay = activityBuckets(kolkataNow, "24h", kolkata);
assert.equal(kolkataDay.current[23], Date.UTC(2026, 11, 8, 10, 30) / 1000); // 16:00 IST
assert.equal(kolkataDay.keys[23], "2026-12-08T16");
const nepal = localClock("Asia/Kathmandu");
const nepalNow = Date.UTC(2026, 11, 8, 10, 50) / 1000; // 16:35 NPT
assert.equal(activityBuckets(nepalNow, "24h", nepal).current[23], Date.UTC(2026, 11, 8, 10, 15) / 1000); // 16:00 NPT

// A cap can split incidents with the same start time at the inclusive boundary.
const firstPreviousHour = day.current[0] - 24 * 3600;
const hourlyCut = (t) => activityModel({ now, timeZone: zone, range: "24h", truncated: true, incidents: [dstRow(t)] });
assert.equal(hourlyCut(firstPreviousHour).comparable, false);
assert.equal(hourlyCut(firstPreviousHour - 1).comparable, true);

// Lord Howe changes its clocks by 30 minutes. The new hour starts at the
// transition, including the repeated half of 01:00 when summer time ends.
for (const transition of ["2026-10-03T15:30:00Z", "2026-04-04T15:00:00Z"]) {
  const start = Date.parse(transition) / 1000;
  const model = activityModel({ now: start + 15 * 60, timeZone: "Australia/Lord_Howe", range: "24h",
    incidents: [dstRow(start - 1), dstRow(start), dstRow(start + 15 * 60)] });
  assert.equal(model.chart.starts.at(-1), start);
  assert.deepEqual(model.chart.current.slice(-2), [1, 2]);
}

// Priority splits each bar: the levels add up to it, follow the chosen metric,
// and a row without one (an older server) is Medium.
const ranked = decodeActivity({ ...payload, rows: payload.rows.map((row, index) => (index < 5 ? [...row, [0, 2, 2, 2, 1][index]] : row)) });
const split = activityModel({ ...ranked, timeZone: zone, range: "7d" }).chart;
split.current.forEach((value, index) => assert.equal(split.priority.high[index] + split.priority.normal[index] + split.priority.low[index], value));
assert.deepEqual([split.priority.high[6], split.priority.high[5], split.priority.low[6]], [1, 1, 1]); // the row after "now" is not counted
const splitPeople = activityModel({ ...ranked, timeZone: zone, range: "7d", metric: "person" }).chart.priority;
assert.deepEqual([splitPeople.high, splitPeople.low].map((list) => list.reduce((sum, value) => sum + value, 0)), [2, 0]);

// Motion, doorbell and speech incidents are not counted anywhere, but they show
// that a camera is alive.
const plain = { t: now - 3600, reviewed: false, cameras: ["garage"], labels: [], zones: [], object: false };
const withMotion = activityModel({ ...data, incidents: [...data.incidents, plain], timeZone: zone, range: "7d" });
assert.deepEqual(withMotion.kpis, model.kpis);
assert.deepEqual(withMotion.chart, model.chart);
assert.deepEqual(withMotion.heat, model.heat);
assert.equal(withMotion.cameras.find((row) => row.key === "garage").count, 37);
assert.equal(withMotion.cameras.find((row) => row.key === "garage").silentHours, 0);
assert.deepEqual(decodeActivity({ rows: [[1, 0, [], [], [], 1, 0], [1, 0, [], [], [], 1, 1], [1, 0, [], [], []]] }).incidents.map((row) => row.object), [false, true, true]);

// Every name the detector or a correction uses for a vehicle counts once.
const named = (labels) => activityModel({ now, timeZone: zone, incidents: labels.map((label) => ({ t: now - 60, reviewed: true, cameras: [], labels: [label], zones: [] })) }).kpis[2].value;
assert.equal(named(["van", "SUV", "pickup", "motorbike", "delivery truck", "car"]), 6);
assert.equal(named(["person", "dog"]), 0);

// Hours compare after-hours incidents in the displayed metric.
const weekly = activityModel({ now, timeZone: zone, range: "30d", incidents: [at(8, 2), at(1, 2)].map((t) => ({ t, reviewed: true, cameras: [], labels: ["person"], zones: [] })) });
assert.deepEqual([weekly.heat.nightPeople[1][2], weekly.heat.nightProblem], [2, false]);
assert.equal(model.heat.nightProblem, true);

// High only has its own after-hours counts and comparison, even when there are
// many Medium incidents in the same cell or in the previous period.
const nightRows = (day, count, priority) => Array.from({ length: count }, (_, minute) =>
  ({ t: at(day, 2, minute), priority, cameras: ["drive"], labels: ["person"], zones: [] }));
const nightHeat = (incidents, options = {}) => activityModel({ now, timeZone: zone, incidents, ...options }).heat;
const mediumNights = nightHeat(nightRows(8, 5, "normal"));
assert.equal(mediumNights.nightProblem, true);
assert.deepEqual([mediumNights.highNightPeople[1][2], mediumNights.highNightProblem], [0, false]);
const busyHigh = [...nightRows(8, 3, "high"), ...nightRows(1, 5, "normal")];
const highNights = nightHeat(busyHigh);
assert.equal(highNights.nightProblem, false);
assert.deepEqual([highNights.highNightPeople[1][2], highNights.highNightProblem], [3, true]);
assert.equal(nightHeat([...busyHigh, ...nightRows(1, 2, "high")]).highNightProblem, false);
assert.equal(nightHeat(busyHigh, { truncated: true }).highNightProblem, false);
assert.equal(nightHeat(busyHigh, { metric: "vehicle" }).highNightProblem, false);
const mixed = nightRows(8, 3, "high");
mixed[0].labels.push("car");
mixed[1].labels.push("car");
assert.equal(nightHeat(mixed, { metric: "vehicle", priority: "high" }).nightProblem, false);
assert.equal(nightHeat(mixed, { metric: "vehicle" }).highNightProblem, false);

// The previous period ends at the same time of day across a clock change:
// Tuesday Nov 3 10:00 EST against Tuesday Oct 27, 10:00 EDT.
const afterChange = Date.UTC(2026, 10, 3, 15) / 1000;
const before = [[13, 59], [14, 0], [14, 30]].map(([hour, minute]) => dstRow(Date.UTC(2026, 9, 27, hour, minute) / 1000));
assert.equal(activityModel({ now: afterChange, timeZone: zone, range: "7d", incidents: before }).kpis[0].previous, 2);
// and in spring: Tuesday Mar 10 10:00 EDT against Tuesday Mar 3, 10:00 EST.
const spring = [[14, 30], [15, 0], [15, 30]].map(([hour, minute]) => dstRow(Date.UTC(2026, 2, 3, hour, minute) / 1000));
assert.equal(activityModel({ now: Date.UTC(2026, 2, 10, 14) / 1000, timeZone: zone, range: "7d", incidents: spring }).kpis[0].previous, 2);

// Unreviewed is flagged by High priority, however few or many there are.
const unreviewed = (priorities, reviewed = false) => activityModel({ now, timeZone: zone,
  incidents: priorities.map((priority) => ({ t: now - 60, reviewed, priority, cameras: ["drive"], labels: ["car"], zones: [] })) }).kpis.find((item) => item.key === "unreviewed");
assert.deepEqual([unreviewed(Array(40).fill("normal")).problem, unreviewed(["high", "low"]).problem, unreviewed(["high", "low"]).high], [false, true, 1]);
assert.equal(unreviewed(["high"], true).problem, false);

// One priority narrows every number; the legend's totals stay.
const everyLevel = activityModel({ ...ranked, timeZone: zone, range: "7d" });
const onlyHigh = activityModel({ ...ranked, timeZone: zone, range: "7d", priority: "high" });
assert.deepEqual(onlyHigh.priorityTotals, everyLevel.priorityTotals);
assert.equal(onlyHigh.total, everyLevel.priorityTotals.high);
assert.ok(onlyHigh.kpis.every((item) => item.value === item.high));
assert.equal(onlyHigh.heat.counts.flat().reduce((sum, value) => sum + value, 0), onlyHigh.total);
assert.deepEqual(onlyHigh.heat.counts, everyLevel.heat.high);
assert.deepEqual(everyLevel.chart.days, week.keys);
for (const row of [...everyLevel.cameras, ...everyLevel.labels, ...everyLevel.zones]) assert.equal(row.levels.high + row.levels.normal + row.levels.low, row.count);

// Rules are suggested for busy, nearly always Medium objects in a zone without one.
const seen = (count, label, zoneName, priority = "normal", cameras = ["drive"]) => Array.from({ length: count }, () => ({ cameras, labels: [label], zones: [zoneName], priority }));
const targets = [{ camera_id: "drive", zone: "Porch", object_classes: [] }, { camera_id: "drive", zone: "Road", object_classes: ["car"] }];
const suggested = (rows, rules = []) => ruleCandidates(rows, rules, targets).map((item) => [item.label, item.zone, item.count]);
assert.deepEqual(suggested([...seen(6, "person", "Porch"), ...seen(9, "car", "Road")]), [["car", "Road", 9], ["person", "Porch", 6]]);
assert.deepEqual(suggested(seen(4, "person", "Porch")), []); // too few
assert.deepEqual(suggested([...seen(6, "person", "Porch"), ...seen(2, "person", "Porch", "high")]), []); // already told apart
assert.deepEqual(suggested(seen(9, "person", "Road")), []); // the zone does not take people
assert.deepEqual(suggested(seen(9, "person", "Gone")), []); // no such zone now
assert.deepEqual(suggested(seen(9, "person", "Porch", "normal", ["drive", "gate"])), []); // which camera is unknown
assert.deepEqual(suggested(seen(9, "Person", "Porch"), [{ label: "person", priority: "normal", targets: [targets[0]] }]), []); // decided

// Suggest only what's in the chosen metric. Selecting Medium must not turn a
// mixed-priority zone into a candidate by removing other levels from the sample.
const ruleIncidents = [
  ...seen(6, "person", "Porch"), ...seen(2, "person", "Porch", "high"),
  ...seen(9, "car", "Road"), ...seen(1, "car", "Road", "low"),
].map((row) => ({ ...row, t: now - 60 }));
const ruleRows = (priority, metric = "all") => activityModel({ now, timeZone: zone, incidents: ruleIncidents, priority, metric }).ruleRows;
assert.deepEqual(suggested(ruleRows("", "person")), []);
assert.deepEqual(suggested(ruleRows("", "vehicle")), [["car", "Road", 10]]);
const mediumCandidates = ruleCandidates(ruleRows("normal"), [], targets, true);
assert.deepEqual(mediumCandidates.map(({ label, count }) => [label, count]), [["car", 9]]);
assert.equal(ruleRows("high"), null);
assert.equal(ruleRows("low"), null);

// Stacked heights fill the bar exactly and keep a rare level visible.
assert.deepEqual(stackHeights([0, 0, 0], 100), [0, 0, 0]);
assert.deepEqual(stackHeights([1, 2, 1], 100), [25, 50, 25]);
assert.deepEqual(stackHeights([1, 499, 0], 200), [4, 196, 0]);
assert.deepEqual(stackHeights([1, 1, 0], 3), [1.5, 1.5, 0]); // too short to raise: keep the proportions

console.log("activity analytics ok");
