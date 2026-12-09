// Activity dashboard model: incidents counted by period, camera, object, zone and
// hour, from the compact rows /api/incidents/activity returns. Pure functions so
// that each number on the screen can be checked against the others in tests.
//
// Periods are local calendar days (hours for 24h) in the display time zone the
// UI is set to (survng.timeZone; the browser's zone when unset). Each incident is
// counted once, on its start time. The previous period is the same length, cut at the same elapsed time, so a day in
// progress is compared with the same part of the day a period earlier.

export const ACTIVITY_RANGES = Object.freeze({
  "24h": { label: "24h", buckets: 24, hourly: true, fetchDays: 9, base: "yesterday", previous: "Previous 24h" },
  "7d": { label: "7 days", buckets: 7, hourly: false, fetchDays: 15, base: "last week", previous: "Previous 7 days" },
  "30d": { label: "30 days", buckets: 30, hourly: false, fetchDays: 61, base: "prev 30d", previous: "Previous 30 days" },
});
export const UNREVIEWED_TARGET = 20;
export const VEHICLE_LABELS = new Set(["car", "truck", "bus", "motorcycle", "bicycle", "vehicle"]);
const NIGHT = (hour) => hour >= 22 || hour < 6;
const HOUR = 3600;
const DAY = 86400;

export const ACTIVITY_METRICS = Object.freeze([
  { key: "all", name: "Incidents", match: () => true, help: "Incidents that started in the range, each counted once on its start time." },
  { key: "person", name: "People", match: (row) => row.labels.includes("person"), help: "Incidents with a person." },
  { key: "vehicle", name: "Vehicles", match: (row) => row.labels.some((label) => VEHICLE_LABELS.has(label)), help: "Incidents with a car, truck, bus, motorcycle or bicycle." },
  { key: "unreviewed", name: "Unreviewed", lowerIsBetter: true, match: (row) => !row.reviewed,
    help: `Incidents not yet marked Reviewed or Nothing here. Flagged above ${UNREVIEWED_TARGET}.` },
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
    .map((row) => ({ t: Number(row[0]), reviewed: Boolean(row[1]), cameras: pick(cameras, row[2]), labels: pick(labels, row[3]), zones: pick(zones, row[4]) }));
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
    // Start of the current local hour: zones with :30 and :45 offsets do not
    // start their hours on UTC hours. Offsets are whole quarter hours.
    const quarter = Math.floor(now / 900) * 900;
    const top = quarter - clock(quarter).minute * 60;
    const current = Array.from({ length: n }, (_, index) => top - (n - 1 - index) * HOUR);
    return { spec, length: n * HOUR, current, keys: current.map((t) => clock(t).hourKey), previousKeys: current.map((t) => clock(t - n * HOUR).hourKey) };
  }
  // Anchor at local noon so stepping whole days never lands on a DST edge.
  const anchor = now - (clock(now).hour - 12) * HOUR;
  const current = Array.from({ length: n }, (_, index) => anchor - (n - 1 - index) * DAY);
  return { spec, length: n * DAY, current, keys: current.map((t) => clock(t).date), previousKeys: current.map((t) => clock(t - n * DAY).date) };
}

function tally(map, key, field) {
  const entry = map.get(key) || { key, count: 0, previous: 0 };
  entry[field] += 1;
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

export function metricProblem(metric, value, previous) {
  if (metric.key === "unreviewed") return value > UNREVIEWED_TARGET;
  if (metric.key === "night") return previous != null && value >= 3 && value > 2 * previous;
  return false;
}

// ``configured`` lists the camera ids in the current config (silent cameras);
// ``truncated`` marks rows the server cut to its newest: when the cut reaches
// into the previous period, comparisons are left out (previous is null) rather
// than measured against a partial count.
export function activityModel({ incidents = [], now, timeZone = "", range = "7d", metric = "all", camera = "", label = "", configured = null, truncated = false }) {
  const clock = localClock(timeZone);
  const buckets = activityBuckets(now, range, clock);
  const chosen = ACTIVITY_METRICS.find((item) => item.key === metric) || ACTIVITY_METRICS[0];
  const indexOf = new Map(buckets.keys.map((key, index) => [key, index]));
  const previousIndexOf = new Map(buckets.previousKeys.map((key, index) => [key, index]));
  const hourly = buckets.spec.hourly;
  // Earliest time the previous period can hold: its first hour, or local
  // midnight of its first day (found from that day's own clock, so a DST change
  // between the periods cannot shift it), less an hour for a change that day.
  const previousFirst = buckets.current[0] - buckets.length;
  const previousStart = hourly ? previousFirst : (() => {
    const quarter = Math.floor(previousFirst / 900) * 900;
    const local = clock(quarter);
    return quarter - local.hour * HOUR - local.minute * 60 - HOUR;
  })();
  const comparable = !truncated || incidents.some((row) => row.t <= previousStart);
  const current = [];
  const previous = [];
  for (const row of incidents) {
    if (camera && !row.cameras.includes(camera)) continue;
    if (label && !row.labels.includes(label)) continue;
    const local = clock(row.t);
    if (hourly) {
      // By elapsed hours, not local hour names: the repeated hour when clocks
      // go back is two buckets, as it is two hours.
      const first = buckets.current[0];
      const index = Math.floor((row.t - first) / HOUR);
      const earlier = Math.floor((row.t + buckets.length - first) / HOUR);
      if (index >= 0 && index < buckets.keys.length && row.t <= now) current.push({ row, local, index });
      else if (earlier >= 0 && earlier < buckets.keys.length && row.t <= now - buckets.length) previous.push({ row, local, index: earlier });
      continue;
    }
    const key = local.date;
    if (indexOf.has(key) && row.t <= now) current.push({ row, local, index: indexOf.get(key) });
    else if (previousIndexOf.has(key) && row.t <= now - buckets.length) previous.push({ row, local, index: previousIndexOf.get(key) });
  }
  if (!comparable) previous.length = 0;
  const kpis = ACTIVITY_METRICS.map((item) => {
    const value = current.filter(({ row, local }) => item.match(row, local)).length;
    const before = comparable ? previous.filter(({ row, local }) => item.match(row, local)).length : null;
    return { key: item.key, name: item.name, help: item.help, lowerIsBetter: Boolean(item.lowerIsBetter), value, previous: before, problem: metricProblem(item, value, before) };
  });
  const currentRows = current.filter(({ row, local }) => chosen.match(row, local));
  const previousRows = previous.filter(({ row, local }) => chosen.match(row, local));
  const series = Array(buckets.keys.length).fill(0);
  const previousSeries = Array(buckets.keys.length).fill(0);
  currentRows.forEach(({ index }) => { series[index] += 1; });
  previousRows.forEach(({ index }) => { previousSeries[index] += 1; });
  const groups = { cameras: new Map(), labels: new Map(), zones: new Map() };
  for (const [rows, field] of [[currentRows, "count"], [previousRows, "previous"]]) {
    for (const { row } of rows) {
      row.cameras.forEach((value) => tally(groups.cameras, value, field));
      row.labels.forEach((value) => tally(groups.labels, value, field));
      row.zones.forEach((value) => tally(groups.zones, value, field));
    }
  }
  const silent = silentCameras(incidents, now, { configured, truncated });
  for (const id of silent.keys()) if (!groups.cameras.has(id) && (!camera || camera === id)) groups.cameras.set(id, { key: id, count: 0, previous: 0 });
  const ranked = (map) => [...map.values()].filter((entry) => entry.count || entry.previous || silent.has(entry.key))
    .map((entry) => ({ ...entry, previous: comparable ? entry.previous : null, silentHours: silent.get(entry.key) || 0 }))
    .sort((a, b) => b.count - a.count || b.silentHours - a.silentHours || String(a.key).localeCompare(String(b.key)));
  const heat = Array.from({ length: 7 }, () => Array(24).fill(0));
  const nightPeople = Array.from({ length: 7 }, () => Array(24).fill(0));
  for (const { row, local } of currentRows) {
    heat[local.weekday][local.hour] += 1;
    if (row.labels.includes("person") && NIGHT(local.hour)) nightPeople[local.weekday][local.hour] += 1;
  }
  return {
    range: buckets.spec,
    metric: chosen,
    comparable,
    kpis,
    total: currentRows.length,
    chart: { starts: buckets.current, current: series, previous: comparable ? previousSeries : null },
    cameras: ranked(groups.cameras),
    labels: ranked(groups.labels).map((entry) => ({ ...entry, silentHours: 0 })),
    zones: ranked(groups.zones).map((entry) => ({ ...entry, silentHours: 0 })),
    heat: { counts: heat, nightPeople },
  };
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
