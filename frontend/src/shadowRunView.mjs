// Pure logic for the shadow run comparison page (tested by tests/shadow-run-view.mjs).
//
// Owner-facing words on the shadow side come only from the design's
// vocabulary: incident, Movement, still going, incomplete, could not look,
// parked, at least N.

export const AGREEMENT = Object.freeze({
  both: "both",
  only_today: "only today",
  only_shadow: "only shadow",
  different: "different shape",
});

const DIFFERENT = new Set(["longer", "shorter", "split", "merged", "mixed"]);

/** The agreement group of a pair class. */
export function agreementOf(pairClass) {
  if (pairClass === "both") return "both";
  if (pairClass === "only_today") return "only_today";
  if (pairClass === "only_shadow") return "only_shadow";
  return DIFFERENT.has(pairClass) ? "different" : "only_shadow";
}

export const PAIR_CLASS_TEXT = Object.freeze({
  both: "Both",
  only_today: "Only today's system",
  only_shadow: "Only the shadow run",
  longer: "Different shape: shadow longer",
  shorter: "Different shape: shadow shorter",
  split: "Different shape: split in the shadow run",
  merged: "Different shape: merged in the shadow run",
  mixed: "Different shape",
});

/** Map each incident id (today's and shadow) to its pair's agreement group. */
export function agreementByIncident(pairs = []) {
  const today = new Map();
  const shadow = new Map();
  for (const pair of pairs) {
    const group = agreementOf(pair.class);
    for (const side of pair.today || []) today.set(side.id, group);
    for (const side of pair.shadow || []) shadow.set(side.id, group);
  }
  return { today, shadow };
}

/** The visible time range: the whole day, or one hour of it. */
export function dayAxis(dayStart, dayEnd, zoomHour = null) {
  if (Number.isInteger(zoomHour) && zoomHour >= 0 && zoomHour < 24) {
    const from = dayStart + zoomHour * 3600;
    return { from, to: Math.min(dayEnd, from + 3600) };
  }
  return { from: dayStart, to: dayEnd };
}

/** Left and width, in percent of the axis, for an interval (clipped); null when outside. */
export function span(start, end, axis) {
  const total = axis.to - axis.from;
  if (!(total > 0)) return null;
  const s = Math.max(start, axis.from);
  const e = Math.min(end ?? axis.to, axis.to);
  if (e < axis.from || s > axis.to) return null;
  const left = ((s - axis.from) / total) * 100;
  const width = Math.max(0.15, ((Math.max(e, s) - s) / total) * 100);
  return { left: round(left), width: round(Math.min(width, 100 - left)) };
}

/** Left position in percent for an instant; null when outside the axis. */
export function at(t, axis) {
  if (t < axis.from || t > axis.to) return null;
  return round(((t - axis.from) / (axis.to - axis.from)) * 100);
}

function round(value) {
  return Math.round(value * 100) / 100;
}

/** Hour ticks for an axis. */
export function hourTicks(axis) {
  const ticks = [];
  const step = axis.to - axis.from <= 3600 ? 600 : 3600 * 3;
  for (let t = axis.from; t <= axis.to + 1; t += step) ticks.push(t);
  return ticks;
}

/** One lane per camera: today's windows above, shadow stretches below, plus markers. */
export function buildLanes(day, pairs = [], now = Date.now() / 1000) {
  const groups = agreementByIncident(pairs);
  const byCamera = new Map((day?.cameras || []).map((camera) => [camera.id, {
    camera: camera.id, name: camera.name, today: [], shadow: [], sounds: [], parked: [], gaps: [],
  }]));
  const lane = (camera) => {
    if (!byCamera.has(camera)) byCamera.set(camera, { camera, name: camera, today: [], shadow: [], sounds: [], parked: [], gaps: [] });
    return byCamera.get(camera);
  };
  for (const window of day?.today || []) {
    lane(window.camera).today.push({ id: window.incident_id, start: window.start, end: window.end,
      agreement: groups.today.get(window.incident_id) || "only_today" });
  }
  for (const stretch of day?.stretches || []) {
    lane(stretch.camera).shadow.push({
      id: stretch.id, incidentId: stretch.incident_id, start: stretch.opened_t, end: stretch.closed_t ?? now,
      movement: stretch.movement, followOn: stretch.follow_on, status: stretch.status,
      agreement: stretch.movement ? "movement" : (groups.shadow.get(stretch.incident_id) || "only_shadow"),
    });
  }
  for (const sound of day?.sounds || []) {
    for (const cause of sound.causes || []) lane(cause.camera).sounds.push({ t: sound.t, kind: cause.kind });
  }
  for (const band of day?.parked || []) lane(band.camera).parked.push({ start: band.start, end: band.end ?? now });
  for (const gap of day?.gaps || []) lane(gap.camera).gaps.push({ start: gap.start, end: gap.end ?? now, reason: gap.reason });
  return [...byCamera.values()];
}

/** Links between stretches of one shadow incident on different cameras: [{incidentId, points:[{camera,t}]}]. */
export function incidentLinks(stretches = []) {
  const byIncident = new Map();
  for (const stretch of stretches) {
    if (!stretch.incident_id || stretch.movement) continue;
    if (!byIncident.has(stretch.incident_id)) byIncident.set(stretch.incident_id, []);
    byIncident.get(stretch.incident_id).push({ camera: stretch.camera, t: stretch.opened_t });
  }
  return [...byIncident.entries()]
    .map(([incidentId, points]) => ({ incidentId, points: points.sort((a, b) => a.t - b.t) }))
    .filter((link) => new Set(link.points.map((p) => p.camera)).size > 1);
}

export function clockText(t, timeZone) {
  return new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, ...(timeZone ? { timeZone } : {}) })
    .format(new Date(t * 1000));
}

/** "2 min 10 s", "45 s", "1 h 05 min". */
export function durationText(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s} s`;
  if (s < 3600) {
    const rest = s % 60;
    return rest ? `${Math.floor(s / 60)} min ${rest} s` : `${Math.floor(s / 60)} min`;
  }
  const minutes = Math.floor((s % 3600) / 60);
  return `${Math.floor(s / 3600)} h ${String(minutes).padStart(2, "0")} min`;
}

/** The fact line as camera-and-kind pairs with time and duration. */
export function factLine(card, timeZone, now = Date.now() / 1000) {
  if (!card) return "";
  const parts = (card.parts || []).map((part) => {
    const kinds = [...(part.kinds || [])];
    if (part.doorbell && !kinds.length) kinds.push("doorbell");
    return `${part.camera_name || part.camera}: ${kinds.join(", ") || "Movement"}`;
  });
  const end = card.end ?? now;
  parts.push(clockText(card.start, timeZone));
  parts.push(durationText(end - card.start));
  return parts.join(" · ");
}

/** "still going" or "incomplete" for a card, or "". */
export function statusText(card) {
  return card?.status === "still going" || card?.status === "incomplete" ? card.status : "";
}

/** Filter pairs: kind ∈ all | only_today | only_shadow | different; camera; verdict ∈ any | none | shadow | today | unsure. */
export function filterPairs(pairs = [], { kind = "all", camera = "", verdict = "any" } = {}) {
  return pairs.filter((pair) => {
    if (kind !== "all" && agreementOf(pair.class) !== kind) return false;
    if (camera && !(pair.cameras || []).includes(camera)) return false;
    const mark = pair.verdict?.verdict || "none";
    if (verdict !== "any" && mark !== verdict) return false;
    return true;
  });
}

export const VERDICT_TEXT = Object.freeze({ shadow: "Shadow right", today: "Today right", unsure: "Unsure" });

/** The opening rule in plain words. */
export function ruleText(rule = "") {
  const text = String(rule);
  if (!text) return "";
  if (text === "doorbell") return "Opened at once by a doorbell press.";
  if (text === "Movement") return "Movement: something moved on two frames and nothing was recognised.";
  if (text === "follow-on") return "Continues the previous part, which reached 10 minutes still going.";
  const kind = (text.match(/\((?:[^,)]*, )?(person|vehicle|animal)\)/) || [])[1] || "subject";
  const base = text.startsWith("two strong frames")
    ? `Opened when a ${kind} was seen clearly on two frames at least 0.4 s apart.`
    : text.startsWith("two clear frames")
      ? "Opened when a large person was seen very clearly on two frames at least 0.4 s apart, before moving."
    : text.startsWith("3 of 5 weak")
      ? `Opened when a faint ${kind} was seen on 3 of 5 looks in a row.`
      : text.startsWith("4 of 5 beside a spot")
        ? `Opened when a ${kind} beside a parked place was seen on 4 of 5 looks over 5 s.`
        : text.startsWith("Movement promotion")
          ? `Movement became an incident when a ${kind} was confirmed.`
          : text;
  if (text.startsWith("Movement promotion") && !text.includes("doorbell")) return base;
  if (text === "Movement promotion (doorbell)") return "Movement became an incident at a doorbell press.";
  return base;
}

/** The end of a stretch in plain words. */
export function closeText(stretch) {
  switch (stretch?.end_reason) {
    case "quiet": return "Closed after 30 s of looks without the subject.";
    case "bound": return "Reached 10 minutes still going; a follow-on started at once.";
    case "bound_unseen": return "Reached 10 minutes, but nothing was seen in the last 30 s (looks missed): incomplete.";
    case "interrupted": return "Interrupted by a restart: incomplete.";
    case "movement_end": return "Movement watch ended after 60 s.";
    case null: case undefined: return "Still going.";
    default: return String(stretch.end_reason);
  }
}

/** The grouping reason in plain words. */
export function groupingText(stretch, cameraNames = {}) {
  const why = String(stretch?.joined_by || "");
  if (!why) return "Started its own incident.";
  const [cameraId, ...rest] = why.split(" ");
  const camera = cameraNames[cameraId] || cameraId;
  const what = rest.join(" ");
  if (what === "opened") return `Joined because ${camera} had just opened (within 30 s).`;
  if (what.startsWith("confirmed")) return `Joined because ${camera} had just confirmed a ${what.split(" ")[1]} (within 30 s).`;
  if (what.startsWith("ceased")) return `Joined because ${camera} had just stopped seeing a ${what.split(" ")[1]} (within 60 s).`;
  return `Joined: ${why}.`;
}

/** One tick of the look strip. */
export function lookTick(look) {
  if (look.outcome === "shed") return { tone: "shed", label: "shed (detector busy)" };
  if (look.outcome === "failed") return { tone: "shed", label: "failed" };
  if (look.outcome === "repeat") return { tone: "repeat", label: "repeated frame" };
  const kinds = look.present || [];
  const found = (look.detections || []).length;
  const parts = [];
  if (kinds.length) parts.push(kinds.join(", "));
  else if (found) parts.push(`${found} box${found === 1 ? "" : "es"}, none present`);
  else parts.push("nothing found");
  if (look.role === "still" || look.still) parts.push("in view, not moving");
  if (look.at_spot) parts.push(`${look.at_spot} at a parked place`);
  if (look.source === "ring") parts.push("earlier frame");
  const tone = look.role === "open" ? "open" : look.role === "close" ? "close"
    : kinds.length ? "present" : (look.at_spot || look.role === "still") ? "spot" : "empty";
  return { tone, label: parts.join(" · "), role: look.role || "" };
}

export const SLOT_TEXT = Object.freeze({ before: "Before", first: "First", middle: "Middle", last: "Last", after: "After" });

/** The phone-style preview the design would send (nothing is sent). */
export function notificationPreview(incident, timeZone) {
  if (!incident) return null;
  const parts = (incident.parts || []).map((part) => `${part.camera_name || part.camera}: ${(part.kinds || []).join(", ") || (part.doorbell ? "doorbell" : "Movement")}`);
  return {
    title: `${parts.join(" · ")} · ${clockText(incident.start, timeZone)}`,
    pictureId: incident.pictureId ?? null,
    note: "Preview only. Nothing is sent.",
  };
}

/** Live: group open stretches into incidents for the strip. */
export function liveIncidents(live) {
  const byIncident = new Map();
  for (const stretch of live?.stretches || []) {
    if (stretch.movement || !stretch.incident_id) continue;
    if (!byIncident.has(stretch.incident_id)) byIncident.set(stretch.incident_id, { id: stretch.incident_id, start: stretch.opened_t, parts: [], pictureId: null });
    const incident = byIncident.get(stretch.incident_id);
    incident.start = Math.min(incident.start, stretch.opened_t);
    incident.parts.push({ camera: stretch.camera, camera_name: stretch.camera_name,
      kinds: ["vehicle", "person", "animal"].filter((k) => k in (stretch.kinds || {})), doorbell: Boolean(stretch.doorbell) });
    if (incident.pictureId == null) incident.pictureId = stretch.first_picture_id ?? null;
  }
  return [...byIncident.values()].sort((a, b) => a.start - b.start);
}

/** Overlay boxes for a picture: percent geometry and a short label. */
export function overlayBoxes(picture) {
  return (picture?.detections || []).map((det) => {
    const [x1, y1, x2, y2] = det.box || [0, 0, 0, 0];
    return {
      left: round(x1 * 100), top: round(y1 * 100), width: round((x2 - x1) * 100), height: round((y2 - y1) * 100),
      label: `${det.kind} ${Math.round((det.confidence || 0) * 100)}%${det.at_spot ? " · parked place" : ""}${det.in_zone ? "" : " · outside zones"}`,
      tone: det.at_spot ? "spot" : det.in_zone ? det.kind : "outside",
    };
  });
}

/** The selected day as YYYY-MM-DD in the viewer's time zone. */
export function todayIso(timeZone, now = new Date()) {
  const parts = new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", day: "2-digit", ...(timeZone ? { timeZone } : {}) }).format(now);
  return parts;
}

/** The activity route's limit: one camera, at most two hours. */
export const MISSED_MAX_S = 2 * 3600;

/**
 * For a pair only today's system has: one window per camera of its
 * incidents, padded ``pad`` seconds either side, merged per camera and
 * capped at the activity route's two hours.
 */
export function missedWindows(pair, pad = 30) {
  const byCamera = new Map();
  for (const side of pair?.today || []) {
    const windows = side.windows?.length
      ? side.windows
      : (side.cameras || []).map((camera) => ({ camera, start: side.start, end: side.end }));
    for (const window of windows) {
      const start = Number(window.start) - pad;
      const end = Math.max(Number(window.end), Number(window.start)) + pad;
      if (!window.camera || !Number.isFinite(start) || !Number.isFinite(end)) continue;
      const current = byCamera.get(window.camera);
      byCamera.set(window.camera, current
        ? { camera: window.camera, start: Math.min(current.start, start), end: Math.max(current.end, end) }
        : { camera: window.camera, start, end });
    }
  }
  return [...byCamera.values()]
    .map((window) => ({ ...window, end: Math.min(window.end, window.start + MISSED_MAX_S),
      capped: window.end - window.start > MISSED_MAX_S }))
    .sort((a, b) => a.start - b.start || a.camera.localeCompare(b.camera));
}

/** One detection on a look, in words: kind, confidence, at spot, out of zone. */
export function detectionText(det, floor = 0.25) {
  const parts = [`${det.kind || `${det.label || "unknown"} (not a kind the shadow run counts)`} ${Number(det.confidence || 0).toFixed(2)}`];
  if (Number(det.confidence || 0) < floor) parts.push("below floor");
  if (det.at_spot) parts.push("at a staying spot");
  if (det.out_of_zone) parts.push("out of zone");
  return parts.join(" · ");
}

/** A trigger in words: its source and whether an open look window absorbed it. */
export function triggerText(trigger) {
  const source = trigger.source === "sweep" ? "background sweep" : String(trigger.source || "trigger");
  return `${source}${trigger.absorbed ? " · absorbed (already looking)" : ""}`;
}

/** A clock with seconds: "13:40:22". */
export function secondsText(t, timeZone) {
  return new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, ...(timeZone ? { timeZone } : {}) })
    .format(new Date(t * 1000));
}

/** "seen 13:40:22 · decided 13:40:24" when first sight came before the decision, else "". */
export function seenDecidedText(stretch, timeZone) {
  const seen = Number(stretch?.seen_t);
  const decided = Number(stretch?.opened_t);
  if (!Number.isFinite(seen) || !Number.isFinite(decided) || decided - seen < 0.5) return "";
  return `seen ${secondsText(seen, timeZone)} · decided ${secondsText(decided, timeZone)}`;
}
