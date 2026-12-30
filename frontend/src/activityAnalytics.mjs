// Activity dashboard model: object incidents counted by period, camera, object, zone and
// hour, from the compact rows /api/incidents/activity returns. Pure functions so
// that each number on the screen can be checked against the others in tests.
//
// Periods are local calendar days (hours for 24h) in the display time zone the
// UI is set to (survng.timeZone; the browser's zone when unset). Each incident is
// counted once, on its start time. Motion, doorbell and speech incidents are not
// counted, as on the Incidents page's Objects filter; they only show that a
// camera is not silent. The previous period is the same length, cut at the same
// time of day, so a day in progress is compared with the same part of the day a period earlier.

export const ACTIVITY_RANGES = Object.freeze({
  "24h": { label: "24h", buckets: 24, hourly: true, fetchDays: 9, base: "yesterday", previous: "Previous 24h" },
  "7d": { label: "7 days", buckets: 7, hourly: false, fetchDays: 15, base: "last week", previous: "Previous 7 days" },
  "30d": { label: "30 days", buckets: 30, hourly: false, fetchDays: 61, base: "prev 30d", previous: "Previous 30 days" },
});
export const VEHICLE_LABELS = new Set([
  "vehicle", "car", "van", "suv", "pickup", "truck", "deliverytruck", "bus", "motorcycle", "motorbike", "bicycle", "bike", "boat",
]);
export const isVehicle = (label) => VEHICLE_LABELS.has(label.toLowerCase().replace(/[\s_-]/g, ""));
const NIGHT = (hour) => hour >= 22 || hour < 6;
const HOUR = 3600;
// Rows carry priority as 0 low, 1 normal, 2 high. The chart stacks High on the
// baseline, where its heights can be compared from bar to bar.
const PRIORITY_RANKS = ["low", "normal", "high"];
export const PRIORITY_STACK = Object.freeze(["high", "normal", "low"]);
const DAY = 86400;

export const ACTIVITY_METRICS = Object.freeze([
  { key: "all", name: "Incidents", match: () => true, help: "Incidents with an object that started in the range, each counted once on its start time. Motion alone is not counted." },
  { key: "person", name: "People", match: (row) => row.labels.includes("person"), help: "Incidents with a person." },
  { key: "vehicle", name: "Vehicles", match: (row) => row.labels.some(isVehicle), help: "Incidents with a car, van, truck, bus, motorcycle, bicycle or other vehicle. Parked ones in the background are not counted." },
  { key: "unreviewed", name: "Unreviewed", lowerIsBetter: true, match: (row) => !row.reviewed,
    help: "Incidents not yet marked Reviewed or Nothing here. Flagged when any of them is High priority." },
  { key: "night", name: "After hours", lowerIsBetter: true, match: (row, local) => row.labels.includes("person") && NIGHT(local.hour),
    help: "Incidents with a person starting between 22:00 and 06:00. Flagged at 3 or more and over twice the previous period." },
]);

export function decodeActivity(payload) {
  const names = (list) => (Array.isArray(list) ? list.map(String) : []);
  const cameras = names(payload?.cameras);
  const labels = names(payload?.labels);
  const zones = names(payload?.zones);
  const pick = (table, indexes) => (Array.isArray(indexes) ? indexes.map((index) => table[index]).filter(Boolean) : []);
  const incidents = (Array.isArray(payload?.rows) ? payload.rows : [])
    .filter((row) => Array.isArray(row) && typeof row[0] === "number" && Number.isFinite(row[0]))
    .map((row) => ({ t: Number(row[0]), reviewed: Boolean(row[1]), cameras: pick(cameras, row[2]), labels: pick(labels, row[3]), zones: pick(zones, row[4]), priority: PRIORITY_RANKS[row[5]] || "normal", object: row[6] !== 0 }));
  return { now: Number(payload?.generated_at) || Date.now() / 1000, days: Number(payload?.days) || 0, truncated: Boolean(payload?.truncated), incidents };
}

// Whether loaded rows reach back far enough for a range's two periods.
export function activityCovers(data, range) {
  return Boolean(data) && data.days >= (ACTIVITY_RANGES[range] || ACTIVITY_RANGES["7d"]).fetchDays;
}

// A DateTimeFormat in the given zone, or in the browser's zone when the stored
// zone is not one this browser knows (an invalid zone throws a RangeError).
export function zonedFormat(timeZone, options, locale = undefined) {
  if (timeZone) {
    try {
      return new Intl.DateTimeFormat(locale, { ...options, timeZone });
    } catch {
      // fall through to the browser's zone
    }
  }
  return new Intl.DateTimeFormat(locale, options);
}

// Local date, hour and weekday (0 = Monday) of an epoch in seconds. Results are
// cached per quarter hour (zones with :30 and :45 offsets), so a 60-day window
// costs at most about 6,000 formatter calls however many incidents it holds.
export function localClock(timeZone) {
  const format = zonedFormat(timeZone, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23", weekday: "short" }, "en-US");
  const cache = new Map();
  const days = { Mon: 0, Tue: 1, Wed: 2, Thu: 3, Fri: 4, Sat: 5, Sun: 6 };
  return (epoch) => {
    const key = Math.floor(epoch / 900);
    let value = cache.get(key);
    if (!value) {
      const parts = Object.fromEntries(format.formatToParts(new Date(key * 900 * 1000)).map((part) => [part.type, part.value]));
      const hour = Number(parts.hour) % 24;
      const date = `${parts.year}-${parts.month}-${parts.day}`;
      // minute is the local minute at the start of the quarter hour.
      value = { date, hour, minute: Number(parts.minute) || 0, weekday: days[parts.weekday] ?? 0, hourKey: `${date}T${String(hour).padStart(2, "0")}` };
      cache.set(key, value);
    }
    return value;
  };
}

// Bucket keys for the current and previous period, oldest first.
export function activityBuckets(now, range, clock) {
  const spec = ACTIVITY_RANGES[range] || ACTIVITY_RANGES["7d"];
  const n = spec.buckets;
  if (spec.hourly) {
    // Map elapsed quarter hours to their displayed hour. A DST change can
    // start a new bucket at :30, or repeat an hour under the same name.
    const starts = Array(2 * n);
    const byQuarter = new Map();
    let quarter = Math.floor(now / 900);
    for (let index = starts.length - 1; index >= 0; index -= 1) {
      let local;
      let before;
      do {
        byQuarter.set(quarter, index);
        starts[index] = quarter * 900;
        local = clock(starts[index]);
        quarter -= 1;
        before = clock(quarter * 900);
      } while (before.hourKey === local.hourKey && before.minute < local.minute);
    }
    const current = starts.slice(n);
    const previous = starts.slice(0, n);
    return {
      spec, current, keys: current.map((t) => clock(t).hourKey), previousKeys: previous.map((t) => clock(t).hourKey),
      byQuarter, previousStart: previous[0], previousEnd: previous[n - 1] + (now - current[n - 1]),
    };
  }
  // Anchor at local noon so stepping whole days never lands on a DST edge.
  const anchor = now - (clock(now).hour - 12) * HOUR;
  const current = Array.from({ length: n }, (_, index) => anchor - (n - 1 - index) * DAY);
  return { spec, current, keys: current.map((t) => clock(t).date), previousKeys: current.map((t) => clock(t - n * DAY).date) };
}

const levelOf = (row) => row.priority || "normal";
const noLevels = () => ({ high: 0, normal: 0, low: 0 });

function tally(map, key, field, level) {
  const entry = map.get(key) || { key, count: 0, previous: 0, levels: noLevels() };
  entry[field] += 1;
  if (field === "count") entry.levels[level] += 1;
  map.set(key, entry);
}

// A camera that usually records (5+ incidents a day over the week before
// yesterday) but has had none for 12 hours. Hours since its last incident.
// Only cameras in ``configured`` (when given) can be silent: a removed camera
// stops recording by design. Rows cut short by truncation cannot tell a usual
// rate, so nothing is flagged when the oldest row is newer than eight days.
export function silentCameras(incidents, now, { configured = null, truncated = false } = {}) {
  if (truncated && !incidents.some((row) => row.t <= now - 8 * DAY)) return new Map();
  const known = configured ? new Set(configured) : null;
  const last = new Map();
  const usual = new Map();
  for (const row of incidents) {
    for (const camera of row.cameras) {
      if (!last.has(camera) || last.get(camera) < row.t) last.set(camera, row.t);
      if (row.t > now - 8 * DAY && row.t <= now - DAY) usual.set(camera, (usual.get(camera) || 0) + 1);
    }
  }
  const silent = new Map();
  for (const [camera, at] of last) {
    const gap = now - at;
    if (known && !known.has(camera)) continue;
    if (gap > 12 * HOUR && (usual.get(camera) || 0) / 7 >= 5) silent.set(camera, Math.floor(gap / HOUR));
  }
  return silent;
}

// ``high`` is how many of the ``value`` incidents are High priority.
export function metricProblem(metric, value, previous, high = 0) {
  if (metric.key === "unreviewed") return high > 0;
  if (metric.key === "night") return previous != null && value >= 3 && value > 2 * previous;
  return false;
}

// Objects a priority rule could tell apart: at least RULE_MIN incidents in one
// camera zone, nearly all Medium, and no rule for that object there. A rule that
// says Medium is a decision too, so it ends the suggestion. Only an incident with
// one camera and one object says for certain which object was in which zone.
const RULE_MIN = 5;
const RULE_NORMAL_SHARE = 0.9;
export function ruleCandidates(rows, rules = [], targets = [], mediumOnly = false) {
  const id = (label, camera, zone) => JSON.stringify([label.trim().toLowerCase(), camera, zone]);
  const ruled = new Set(rules.flatMap((rule) => rule.targets.map((target) => id(rule.label, target.camera_id, target.zone))));
  const open = new Map(targets.map((target) => [id("", target.camera_id, target.zone), target.object_classes || []]));
  const found = new Map();
  for (const row of rows) {
    if (row.cameras.length !== 1 || row.labels.length !== 1) continue;
    const [camera] = row.cameras;
    const label = row.labels[0].trim().toLowerCase();
    for (const zone of row.zones) {
      const classes = open.get(id("", camera, zone));
      const key = id(label, camera, zone);
      if (!classes || (classes.length && !classes.includes(label)) || ruled.has(key)) continue;
      const entry = found.get(key) || { key, label, camera, zone, count: 0, normal: 0 };
      entry.count += 1;
      if (levelOf(row) === "normal") entry.normal += 1;
      found.set(key, entry);
    }
  }
  // Test the share against every priority before counting just the selected level.
  return [...found.values()].filter((entry) => entry.normal / entry.count >= RULE_NORMAL_SHARE)
    .map((entry) => mediumOnly ? { ...entry, count: entry.normal } : entry)
    .filter((entry) => entry.count >= RULE_MIN)
    .sort((a, b) => b.count - a.count || a.key.localeCompare(b.key));
}

// ``priority`` narrows everything to one level except the legend's totals, which
// stay so another level can be chosen. ``configured`` lists the camera ids in the
// current config (silent cameras); ``truncated`` marks rows the server cut to its
// newest: when the cut reaches into the previous period, comparisons are left out
// (previous is null) rather than measured against a partial count.
export function activityModel({ incidents = [], now, timeZone = "", range = "7d", metric = "all", camera = "", label = "", priority = "", configured = null, truncated = false }) {
  const clock = localClock(timeZone);
  const buckets = activityBuckets(now, range, clock);
  const chosen = ACTIVITY_METRICS.find((item) => item.key === metric) || ACTIVITY_METRICS[0];
  const indexOf = new Map(buckets.keys.map((key, index) => [key, index]));
  const previousIndexOf = new Map(buckets.previousKeys.map((key, index) => [key, index]));
  const hourly = buckets.spec.hourly;
  // The cap may split a group of incidents with identical timestamps.
  // Only a retained incident strictly before the window proves full coverage.
  const oldest = truncated ? incidents.reduce((min, row) => Math.min(min, row.t), Infinity) : Infinity;
  const comparable = !truncated || (Number.isFinite(oldest) && (hourly
    ? oldest < buckets.previousStart
    : clock(oldest).date < buckets.previousKeys[0]));
  const everyCurrent = [];
  const everyPrevious = [];
  // Clock changes make days 23 or 25 hours long: compare times of day, not elapsed time.
  const timeOfDay = (t) => clock(t).hour * HOUR + clock(t).minute * 60 + (t % 900);
  for (const row of incidents) {
    if (row.object === false) continue;
    if (camera && !row.cameras.includes(camera)) continue;
    if (label && !row.labels.includes(label)) continue;
    const local = clock(row.t);
    if (hourly) {
      const slot = buckets.byQuarter.get(Math.floor(row.t / 900));
      if (slot === undefined || row.t > now) continue;
      const n = buckets.current.length;
      if (slot >= n) everyCurrent.push({ row, local, index: slot - n });
      else if (comparable && row.t <= buckets.previousEnd) everyPrevious.push({ row, local, index: slot });
      continue;
    }
    const key = local.date;
    if (indexOf.has(key) && row.t <= now) everyCurrent.push({ row, local, index: indexOf.get(key) });
    else if (comparable && previousIndexOf.has(key) && (key !== buckets.previousKeys.at(-1) || timeOfDay(row.t) <= timeOfDay(now))) everyPrevious.push({ row, local, index: previousIndexOf.get(key) });
  }
  const inPriority = ({ row }) => !priority || levelOf(row) === priority;
  const current = everyCurrent.filter(inPriority);
  const previous = everyPrevious.filter(inPriority);
  const metricRows = everyCurrent.filter(({ row, local }) => chosen.match(row, local));
  const priorityTotals = noLevels();
  for (const { row } of metricRows) priorityTotals[levelOf(row)] += 1;
  const kpis = ACTIVITY_METRICS.map((item) => {
    const matching = current.filter(({ row, local }) => item.match(row, local));
    const value = matching.length;
    const high = matching.filter(({ row }) => levelOf(row) === "high").length;
    const before = comparable ? previous.filter(({ row, local }) => item.match(row, local)).length : null;
    return { key: item.key, name: item.name, help: item.help, lowerIsBetter: Boolean(item.lowerIsBetter), value, high, previous: before, problem: metricProblem(item, value, before, high) };
  });
  const currentRows = priority ? metricRows.filter(inPriority) : metricRows;
  const previousRows = previous.filter(({ row, local }) => chosen.match(row, local));
  const series = Array(buckets.keys.length).fill(0);
  const previousSeries = Array(buckets.keys.length).fill(0);
  const levels = Object.fromEntries(PRIORITY_STACK.map((level) => [level, Array(buckets.keys.length).fill(0)]));
  currentRows.forEach(({ row, index }) => {
    series[index] += 1;
    levels[levelOf(row)][index] += 1;
  });
  previousRows.forEach(({ index }) => { previousSeries[index] += 1; });
  const groups = { cameras: new Map(), labels: new Map(), zones: new Map() };
  for (const [rows, field] of [[currentRows, "count"], [previousRows, "previous"]]) {
    for (const { row } of rows) {
      row.cameras.forEach((value) => tally(groups.cameras, value, field, levelOf(row)));
      row.labels.forEach((value) => tally(groups.labels, value, field, levelOf(row)));
      row.zones.forEach((value) => tally(groups.zones, value, field, levelOf(row)));
    }
  }
  const silent = silentCameras(incidents, now, { configured, truncated });
  for (const id of silent.keys()) if (!groups.cameras.has(id) && (!camera || camera === id)) groups.cameras.set(id, { key: id, count: 0, previous: 0, levels: noLevels() });
  const ranked = (map) => [...map.values()].filter((entry) => entry.count || entry.previous || silent.has(entry.key))
    .map((entry) => ({ ...entry, previous: comparable ? entry.previous : null, silentHours: silent.get(entry.key) || 0 }))
    .sort((a, b) => b.count - a.count || b.silentHours - a.silentHours || String(a.key).localeCompare(String(b.key)));
  const hours = () => Array.from({ length: 7 }, () => Array(24).fill(0));
  const heat = hours();
  const high = hours();
  const nightPeople = hours();
  const highNightPeople = hours();
  const night = ACTIVITY_METRICS.find((item) => item.key === "night");
  let nights = 0;
  let highNights = 0;
  for (const { row, local } of currentRows) {
    heat[local.weekday][local.hour] += 1;
    const isHigh = levelOf(row) === "high";
    if (isHigh) high[local.weekday][local.hour] += 1;
    if (night.match(row, local)) {
      nights += 1;
      nightPeople[local.weekday][local.hour] += 1;
      if (isHigh) {
        highNightPeople[local.weekday][local.hour] += 1;
        highNights += 1;
      }
    }
  }
  const previousNights = comparable ? previousRows.filter(({ row, local }) => night.match(row, local)) : null;
  const previousHighNights = previousNights?.filter(({ row }) => levelOf(row) === "high").length;
  return {
    range: buckets.spec,
    metric: chosen,
    comparable,
    kpis,
    total: currentRows.length,
    chart: { starts: buckets.current, current: series, previous: comparable ? previousSeries : null, priority: levels, days: buckets.current.map((t) => clock(t).date) },
    priorityTotals,
    ruleRows: !priority || priority === "normal" ? metricRows.map(({ row }) => row) : null,
    cameras: ranked(groups.cameras),
    labels: ranked(groups.labels).map((entry) => ({ ...entry, silentHours: 0 })),
    zones: ranked(groups.zones).map((entry) => ({ ...entry, silentHours: 0 })),
    // High only compares the same metric's High incidents across both periods.
    heat: { counts: heat, high, nightPeople, nightProblem: metricProblem(night, nights, previousNights?.length),
      highNightPeople, highNightProblem: metricProblem(night, highNights, previousHighNights) },
  };
}

// Pixel heights for one stacked bar of ``height``, in the order of ``counts``.
// They always add up to the bar. A level with incidents gets at least ``minimum``
// pixels, taken from the tallest, so one High among hundreds can still be seen.
export function stackHeights(counts, height, minimum = 4) {
  const total = counts.reduce((sum, value) => sum + value, 0);
  if (!total) return counts.map(() => 0);
  const heights = counts.map((value) => (value / total) * height);
  if (height < minimum * counts.filter(Boolean).length * 2) return heights;
  const raised = heights.map((value, index) => (counts[index] ? Math.max(value, minimum) : 0));
  raised[raised.indexOf(Math.max(...raised))] -= raised.reduce((sum, value) => sum + value, 0) - height;
  return raised;
}

// "+12%", "was 3" or "same"; lower-is-better metrics colour the other way.
// No previous count (comparison unavailable) gives no text.
export function activityDelta(value, previous, { lowerIsBetter = false } = {}) {
  if (previous == null) return { text: "", tone: "" };
  if (previous < 5) return { text: `was ${previous}`, tone: "" };
  const change = ((value - previous) / previous) * 100;
  if (Math.abs(change) < 1) return { text: "same", tone: "" };
  const text = `${change > 0 ? "+" : "−"}${Math.round(Math.abs(change))}%`;
  if (!lowerIsBetter) return { text, tone: "" };
  return { text, tone: change > 0 ? "down" : "up" };
}
