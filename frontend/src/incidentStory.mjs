// Incident detail ("story") read models: title, storyline lanes, object
// cards, cross-camera paths and review-mode keys. Pure functions over the
// scene payload, so the view and its tests share one source of truth.
import { incidentSceneObjects } from "./incidentScene.mjs";
import { formatTimeOnly } from "./shared/format.js";
import { kindHeadline } from "./incidentKind.mjs";

const VEHICLES = new Set(["car", "truck", "bus", "motorcycle", "van", "vehicle", "boat", "bicycle", "suv", "pickup"]);

export function epochOf(value) {
  if (typeof value === "number") return value;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed / 1000 : NaN;
}

export function isUncertainObject(object) {
  return ["possible", "uncertain"].includes(object?.certainty);
}

// Color family for bars, boxes and cards. Uncertainty wins over the label.
export function objectKind(object) {
  if (isUncertainObject(object)) return "uncertain";
  const label = String(object?.label || "").toLowerCase();
  if (label === "person") return "person";
  if (VEHICLES.has(label)) return "vehicle";
  return "other";
}

export function objectName(object) {
  const label = String(object?.label || "object").replaceAll("_", " ");
  return label.charAt(0).toUpperCase() + label.slice(1);
}

export function formatSpan(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) return `${total} s`;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = total % 60;
  if (hours) return `${hours} h${minutes ? ` ${minutes} min` : ""}`;
  return `${minutes} min${rest ? ` ${rest} s` : ""}`;
}

// Server intervals when present. Older payloads (and historical event-only
// incidents) fall back to one observed span per camera; that is coarser, so
// it never claims a stationary stretch.
export function objectIntervals(object) {
  if (Array.isArray(object?.visible_intervals) && object.visible_intervals.length) {
    return object.visible_intervals.map((interval) => ({ ...interval, start: epochOf(interval.start_at), end: epochOf(interval.end_at) }))
      .filter((interval) => Number.isFinite(interval.start) && Number.isFinite(interval.end))
      .sort((left, right) => left.start - right.start);
  }
  const byCamera = new Map();
  for (const observation of object?.observations || []) {
    const epoch = epochOf(observation.captured_at);
    if (!Number.isFinite(epoch)) continue;
    const key = observation.camera_id || "";
    const current = byCamera.get(key) || { camera_id: key, episode_id: null, start: epoch, end: epoch, state: "observed", observation_id: observation.id, last_observation_id: observation.id, zones: [] };
    if (epoch < current.start) Object.assign(current, { start: epoch, observation_id: observation.id });
    if (epoch > current.end) Object.assign(current, { end: epoch, last_observation_id: observation.id });
    for (const zone of observation.zones || []) if (!current.zones.includes(zone)) current.zones.push(zone);
    byCamera.set(key, current);
  }
  if (!byCamera.size && Number.isFinite(epochOf(object?.first_seen_at))) {
    return [{ camera_id: object.camera_id || "", episode_id: null, start: epochOf(object.first_seen_at), end: epochOf(object.last_seen_at || object.first_seen_at), state: "observed", zones: [] }];
  }
  return [...byCamera.values()].sort((left, right) => left.start - right.start);
}

export function storyObjects(incident) {
  return incidentSceneObjects(incident)
    .filter((object) => String(object?.label || "").toLowerCase() !== "face")
    .map((object) => ({ ...object, kind: objectKind(object), intervals: objectIntervals(object) }))
    .sort((left, right) => (left.intervals[0]?.start ?? Infinity) - (right.intervals[0]?.start ?? Infinity));
}

// Lanes follow camera episodes. A second episode on the same camera gets its
// own lane, labelled with its start so the two can be told apart.
export function storyline(incident, objects = storyObjects(incident)) {
  const episodes = [...(incident?.episodes || [])]
    .map((episode) => ({ ...episode, start: epochOf(episode.start_at), end: epochOf(episode.end_at) }))
    .filter((episode) => Number.isFinite(episode.start))
    .sort((left, right) => left.start - right.start);
  const lanes = episodes.map((episode) => ({ key: episode.id, episodeId: episode.id, cameraId: episode.camera_id, start: episode.start, end: Number.isFinite(episode.end) ? episode.end : episode.start, coverage: episode.coverage || null, bars: [] }));
  const laneFor = (interval) => {
    let lane = lanes.find((candidate) => interval.episode_id && candidate.episodeId === interval.episode_id)
      || lanes.find((candidate) => candidate.cameraId === interval.camera_id && interval.start >= candidate.start - 1 && interval.start <= candidate.end + 1)
      || lanes.find((candidate) => candidate.cameraId === interval.camera_id);
    if (!lane) {
      lane = { key: `camera-${interval.camera_id}`, episodeId: null, cameraId: interval.camera_id, start: interval.start, end: interval.end, coverage: null, bars: [] };
      lanes.push(lane);
    }
    return lane;
  };
  for (const object of objects) {
    for (const interval of object.intervals) {
      laneFor(interval).bars.push({ objectId: object.id, kind: object.kind, label: object.label, uncertain: object.kind === "uncertain", ...interval });
    }
  }
  const times = [
    epochOf(incident?.start_at), epochOf(incident?.end_at),
    ...lanes.flatMap((lane) => [lane.start, lane.end, ...lane.bars.flatMap((bar) => [bar.start, bar.end])]),
  ].filter(Number.isFinite);
  const start = times.length ? Math.min(...times) : 0;
  const end = times.length ? Math.max(start + 1, ...times) : 1;
  const sameCamera = new Map();
  for (const lane of lanes) sameCamera.set(lane.cameraId, (sameCamera.get(lane.cameraId) || 0) + 1);
  for (const lane of lanes) {
    lane.repeated = sameCamera.get(lane.cameraId) > 1;
    lane.bars.sort((left, right) => left.start - right.start);
  }
  lanes.sort((left, right) => left.start - right.start);
  return { start, end, lanes };
}

export function layoutStoryLane(bars, start, end, trackWidth) {
  const rightEdges = [];
  const positioned = bars.map((bar) => {
    const startX = fraction(bar.start, start, end) * trackWidth;
    const endX = fraction(bar.end, start, end) * trackWidth;
    const minimum = Math.min(24, trackWidth);
    const left = Math.min(startX, trackWidth - minimum);
    const right = Math.max(endX, left + minimum);
    const width = right - left;
    const availableRow = rightEdges.findIndex((right) => right <= left);
    const row = availableRow < 0 ? rightEdges.length : availableRow;
    rightEdges[row] = right;
    return { bar, row, left, width, startX, endX };
  });
  return { bars: positioned, rows: Math.max(1, rightEdges.length) };
}

export function timelineTicks(start, end, count = 5) {
  if (!(end > start)) return [{ epoch: start, fraction: 0 }];
  return Array.from({ length: count }, (_, index) => ({ epoch: start + (end - start) * index / (count - 1), fraction: index / (count - 1) }));
}

export function fraction(epoch, start, end) {
  if (!(end > start) || !Number.isFinite(epoch)) return 0;
  return Math.max(0, Math.min(1, (epoch - start) / (end - start)));
}

function cameraLabel(cameraId, cameraName) {
  return cameraName?.(cameraId) || cameraId || "camera";
}

// Steps of one object across cameras: consecutive intervals on one camera
// collapse into one step; association notes describe the hand-off.
export function objectPath(object, cameraName) {
  const steps = [];
  for (const interval of object?.intervals || objectIntervals(object)) {
    const last = steps[steps.length - 1];
    if (last && last.cameraId === interval.camera_id) {
      last.end = Math.max(last.end, interval.end);
      for (const zone of interval.zones || []) if (!last.zones.includes(zone)) last.zones.push(zone);
      last.intervals.push(interval);
      continue;
    }
    steps.push({ cameraId: interval.camera_id, camera: cameraLabel(interval.camera_id, cameraName), start: interval.start, end: interval.end, zones: [...(interval.zones || [])], intervals: [interval] });
  }
  return steps.map((step, index) => {
    const next = steps[index + 1];
    let note = "";
    if (next) {
      const delta = next.start - step.end;
      const timing = delta <= 0 ? `${formatSpan(-delta)} overlap` : `${formatSpan(delta)} gap`;
      note = `${timing} · ${object?.association_corrected ? "associated by a correction" : "associated automatically"}`;
      if (object?.continuity_uncertain) note += " · may be another sighting";
    } else if (steps.length > 1 || index === 0) {
      note = steps.length > 1 ? "Left view. Not seen on another camera." : "Not seen on another camera.";
    }
    return { ...step, number: index + 1, note };
  });
}

// Incident-level names only identify a card when it is the sole person sighting.
export function cardIdentities(objects, identities) {
  const list = Array.isArray(identities) ? identities : [];
  const people = (objects || []).filter((object) => object.kind === "person").length;
  return people === 1 || !list.length ? list : null;
}

export function objectSummary(object, { cameraName, timeZone, identities = null } = {}) {
  const [first] = object?.intervals || objectIntervals(object);
  const names = object?.kind === "person" ? (identities || []).map((item) => item?.name).filter(Boolean) : [];
  return [...names, first && cameraLabel(first.camera_id, cameraName), first && formatTimeOnly(first.start, timeZone)].filter(Boolean).join(" · ");
}

function headlineClass(objects) {
  const names = new Set();
  for (const object of objects) {
    for (const item of object.classifications || []) {
      if (item.label) names.add([item.label, item.noun].filter(Boolean).join(" "));
    }
  }
  return names.size === 1 ? [...names][0] : "";
}

function clause(object, cameraName, person = "") {
  const intervals = object.intervals;
  const label = object.kind === "person" && person ? person : headlineClass([object]) || String(object.label || "object").replaceAll("_", " ");
  const cameras = [...new Set(intervals.map((item) => item.camera_id))];
  const states = intervals.map((item) => item.state);
  const lastCamera = cameraLabel(cameras[cameras.length - 1], cameraName);
  const zones = [...new Set(intervals.flatMap((item) => item.zones || []))];
  if (cameras.length > 1) return `${label} ${object.kind === "person" ? "walks" : object.kind === "vehicle" ? "drives" : "moves"} to ${lastCamera}`;
  if (states[0] === "moving" && states[states.length - 1] === "stationary") return `${label} arrives`;
  if (states.length && states.every((state) => state === "stationary")) return `${label} stationary at ${lastCamera}`;
  return zones.length ? `${label} in ${zones[0]}` : `${label} at ${lastCamera}`;
}

// Deterministic plain-language title from objects, cameras and zones.
// A single recognized name stands in for the one person; an existing summary
// is kept for incidents without observed objects (motion-only, historical).
// A motion incident that saw objects that did not qualify says so first.
export function incidentStoryTitle(incident, { cameraName, objects = storyObjects(incident), people = [], fallback = "" } = {}) {
  const certain = objects.filter((object) => object.kind !== "uncertain" && object.intervals.length);
  const persons = certain.filter((object) => object.kind === "person");
  const name = people.length === 1 && persons.length === 1 ? String(people[0]) : "";
  let text;
  if (certain.length) {
    const labels = new Set(certain.map((object) => object.label));
    const cameras = new Set(certain.flatMap((object) => object.intervals.map((interval) => interval.camera_id)));
    if (certain.length > 1 && labels.size === 1 && cameras.size === 1) {
      const subject = headlineClass(certain) || objectName(certain[0]);
      text = `${subject} activity in ${cameraLabel(cameras.values().next().value, cameraName)}`;
    } else {
      const clauses = [...new Set(certain.map((object) => clause(object, cameraName, name)))];
      text = clauses.slice(0, 2).join(", ");
      if (clauses.length > 2) text += ` and ${clauses.length - 2} more`;
    }
  } else if (objects.length) {
    const object = objects[0];
    const zone = object.intervals.flatMap((item) => item.zones || [])[0];
    const subject = headlineClass([object]) || String(object.label || "object").replaceAll("_", " ");
    text = `possible ${subject} ${zone ? `in ${zone}` : `at ${cameraLabel(object.intervals[0]?.camera_id || incident?.camera_id, cameraName)}`}`;
  } else if (fallback) {
    return fallback;
  } else {
    text = `motion at ${cameraLabel(incident?.camera_id, cameraName)}`;
  }
  return kindHeadline(incident, text, objects.length > 0);
}

// Playback plan that follows one object: one segment per path step,
// padded a little so the hand-off is visible, clamped to the incident.
export function followSegments(object, { start, end, pad = 2 } = {}) {
  return objectPath(object).map((step) => ({
    cameraId: step.cameraId,
    start: Math.max(Number.isFinite(start) ? start : -Infinity, step.start - pad),
    end: Math.min(Number.isFinite(end) ? end : Infinity, Math.max(step.end + pad, step.start + 1)),
  }));
}

// The observation of an object closest to a moment, optionally on one camera.
export function nearestObservation(object, epoch, cameraId = null) {
  let best = null;
  for (const observation of object?.observations || []) {
    if (cameraId && observation.camera_id !== cameraId) continue;
    const distance = Math.abs(epochOf(observation.captured_at) - epoch);
    if (!Number.isFinite(distance)) continue;
    const rank = [distance, observation.snapshot_available === false ? 1 : 0];
    if (!best || rank[0] < best.rank[0] - 0.01 || (Math.abs(rank[0] - best.rank[0]) <= 0.01 && rank[1] < best.rank[1])) best = { observation, rank };
  }
  return best?.observation || null;
}

export function objectBestObservation(object) {
  const observations = object?.observations || [];
  return [...observations].sort((left, right) => (Number(right.snapshot_available !== false) - Number(left.snapshot_available !== false))
    || (Number(right.confidence || 0) - Number(left.confidence || 0)))[0] || null;
}

export function sameObservationFrame(observation, anchor) {
  const source = anchor.image?.source || anchor.frame_source;
  const observedSource = observation.image?.source || observation.frame_source;
  return observation.camera_id === anchor.camera_id && epochOf(observation.captured_at) === epochOf(anchor.captured_at)
    && (!source || !observedSource || source === observedSource);
}

// Every object's box in the same captured frame as ``anchor``.
export function frameBoxes(objects, anchor) {
  if (!anchor) return [];
  return objects.flatMap((object) => (object.observations || [])
    .filter((observation) => observation.box && sameObservationFrame(observation, anchor))
    .map((observation) => ({ object, observation })));
}

// Where the object's box would be at ``epoch`` on one camera, when no analysed
// frame matches the shown picture. Bracketing observations are interpolated;
// a lone neighbour is only trusted when it is very close in time. The result is
// an estimate and callers must present it as one.
export const ESTIMATE_BRACKET_SECONDS = 20;
export const ESTIMATE_SIGHTING_SECONDS = 60;
export const ESTIMATE_NEAR_SECONDS = 3;
export function estimatedBox(object, cameraId, epoch) {
  if (!Number.isFinite(epoch)) return null;
  const usable = (object?.observations || [])
    .filter((item) => item.camera_id === cameraId && item.box && Number(item.detection_frame_width) > 0 && Number(item.detection_frame_height) > 0)
    .map((item) => ({ item, at: epochOf(item.captured_at) }))
    .filter(({ at }) => Number.isFinite(at))
    .sort((left, right) => left.at - right.at);
  let before = null, after = null;
  for (const entry of usable) {
    if (entry.at <= epoch) before = entry;
    else { after = entry; break; }
  }
  const frame = (entry) => ({ detection_frame_width: Number(entry.item.detection_frame_width), detection_frame_height: Number(entry.item.detection_frame_height) });
  const sameFrame = before && after && frame(before).detection_frame_width === frame(after).detection_frame_width
    && frame(before).detection_frame_height === frame(after).detection_frame_height;
  // Inside one continuous sighting the object was in view the whole time, so a
  // wider gap between analysed frames can still be bridged.
  const continuous = (object?.intervals || []).some((interval) => interval.camera_id === cameraId && interval.start <= epoch && epoch <= interval.end);
  if (sameFrame && after.at - before.at <= (continuous ? ESTIMATE_SIGHTING_SECONDS : ESTIMATE_BRACKET_SECONDS)) {
    const t = after.at === before.at ? 0 : (epoch - before.at) / (after.at - before.at);
    const mix = (key) => Number(before.item.box[key]) + (Number(after.item.box[key]) - Number(before.item.box[key])) * t;
    const box = { x1: mix("x1"), y1: mix("y1"), x2: mix("x2"), y2: mix("y2") };
    if (!Object.values(box).every(Number.isFinite)) return null;
    return { id: `estimate-${object.id}-${cameraId}`, camera_id: cameraId, box, ...frame(before), estimated: true };
  }
  const near = [before, after].filter(Boolean).sort((left, right) => Math.abs(left.at - epoch) - Math.abs(right.at - epoch))[0];
  if (!near || Math.abs(near.at - epoch) > ESTIMATE_NEAR_SECONDS) return null;
  return { id: `estimate-${object.id}-${cameraId}`, camera_id: cameraId, box: near.item.box, ...frame(near), estimated: true };
}

// Camera views whose analysis has not finished. A missing object there does
// not mean it was absent, so the first screen says which views are affected.
// "Pending" is only said where recorded analysis is expected: not for a view
// that was only ever sampled, and for motion with no objects only while a
// recorded analysis job is queued or deferred (not one that ended or failed).
export function coverageChips(incident, cameraName) {
  const chips = [];
  // Seen objects count even in a motion incident: their analysis is expected.
  const hasObjects = Boolean(incident?.kind === "object" || incident?.scene_objects?.length || incident?.labels?.length || incident?.has_objects);
  for (const episode of incident?.episodes || []) {
    const state = episode.coverage?.state;
    if (!state || ["sampled", "historical"].includes(state)) continue;
    const gaps = episode.coverage?.gaps?.length;
    const reason = String(episode.coverage?.reason || "");
    const waiting = reason === "recorded analysis queued" || reason === "recorded analysis deferred until viewed";
    const notComing = reason.startsWith("sampled detector frames") || (!hasObjects && !waiting);
    if (!gaps && notComing) continue;
    chips.push({ tone: "warn", text: `${cameraName(episode.camera_id)} analysis ${gaps ? "incomplete" : "pending"}` });
  }
  return chips.filter((chip, index) => chips.findIndex((other) => other.text === chip.text) === index);
}

// The same chips from the analysis status itself, which knows what each view
// is doing. A chip with ``start`` can be pressed to begin that work. Views of
// one camera in the same state share a chip, startable if any of them is.
export function analysisChips(state, cameraName) {
  const chips = new Map();
  const add = (tone, text, start = false) => chips.set(text, { tone, text, start: start || Boolean(chips.get(text)?.start) });
  for (const episode of state?.episodes || []) {
    const name = cameraName(episode.camera_id);
    const start = Boolean(episode.can_start);
    if (episode.status === "running") add("info", `${name} analysis running`);
    else if (episode.status === "queued") add("info", `${name} analysis queued`);
    else if (episode.status === "deferred") add("warn", `${name} analysis pending`, start);
    else if (episode.status === "partial") add("warn", `${name} analysis incomplete`);
    else if (episode.status === "unavailable" && start) add("warn", `${name} not analyzed`, true);
  }
  return [...chips.values()];
}

export function findObservation(objects, observationId) {
  for (const object of objects) {
    const observation = (object.observations || []).find((item) => String(item.id) === String(observationId));
    if (observation) return { object, observation };
  }
  return null;
}

export const REVIEW_KEYS = Object.freeze({ e: "reviewed", f: "keep", x: "nothing_here", j: "next", k: "previous" });

// Review shortcuts never fire while typing or with a modifier held.
export function reviewKeyAction(event) {
  if (!event || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.repeat) return null;
  const target = event.target;
  const tag = String(target?.tagName || "").toLowerCase();
  if (target?.isContentEditable || ["input", "textarea", "select"].includes(tag) || target?.closest?.('dialog[open], [role="dialog"], #survng-assistant, .assistant-launcher-wrap')) return null;
  return REVIEW_KEYS[String(event.key || "").toLowerCase()] || null;
}

// Position and next targets in the day queue (list order, newest first).
export function reviewPosition(queue, incidentId) {
  const items = queue?.items || [];
  const index = items.findIndex((item) => String(item.incident_id) === String(incidentId));
  const decided = items.filter((item) => item.verdict).length;
  const afterCurrent = index >= 0 ? [...items.slice(index + 1), ...items.slice(0, index)] : items;
  return {
    index, total: items.length, decided,
    remaining: items.filter((item) => !item.verdict).length,
    previous: index > 0 ? items[index - 1].incident_id : null,
    next: index >= 0 && index < items.length - 1 ? items[index + 1].incident_id : null,
    nextUndecided: afterCurrent.find((item) => !item.verdict && String(item.incident_id) !== String(incidentId))?.incident_id || null,
  };
}

export function establishmentReasonText(incident, cameraName) {
  const establishment = incident?.establishment;
  const zones = [...new Set((incident?.zones || []).map(String))];
  const cameras = [...new Set((incident?.episodes || []).map((episode) => episode.camera_id))];
  const first = cameraLabel(cameras[0] || incident?.camera_id, cameraName);
  if (!establishment?.status) return "This incident predates activity establishment; its retained observations are shown as recorded.";
  if (establishment.status !== "established") return null;
  const where = zones.length ? `in the ${zones[0]} zone on ${first}` : `on ${first}`;
  const joined = cameras.slice(1).map((id) => cameraLabel(id, cameraName));
  const tail = joined.length ? ` ${joined.join(", ")} joined because ${joined.length > 1 ? "their" : "its"} activity overlapped in time.` : "";
  return `${establishment.summary || "Physical activity confirmed"}${establishment.summary ? "" : ` ${where}`}.${tail}`.replace("..", ".");
}

export function observationSnapshotUrl(observation) {
  if (!observation) return "";
  if (observation.snapshot_url) return observation.snapshot_url;
  return observation.id && observation.snapshot_available !== false ? `/api/incidents/observations/${encodeURIComponent(observation.id)}/snapshot` : "";
}

// Background crop of a detection, expanded to the thumbnail's aspect so the
// subject is not stretched. Returns null when the box cannot be placed.
export function cropBackgroundStyle(observation, aspect = 1, padding = 0.25) {
  const width = Number(observation?.detection_frame_width), height = Number(observation?.detection_frame_height);
  const box = observation?.box;
  if (!(width > 0 && height > 0) || !box) return null;
  const [x1, y1, x2, y2] = [box.x1, box.y1, box.x2, box.y2].map(Number);
  if (![x1, y1, x2, y2].every(Number.isFinite) || x2 <= x1 || y2 <= y1) return null;
  let w = (x2 - x1) * (1 + 2 * padding), h = (y2 - y1) * (1 + 2 * padding);
  if (w / h < aspect) w = h * aspect; else h = w / aspect;
  w = Math.min(w, width); h = Math.min(h, height);
  const left = Math.max(0, Math.min(width - w, (x1 + x2) / 2 - w / 2));
  const top = Math.max(0, Math.min(height - h, (y1 + y2) / 2 - h / 2));
  const fw = w / width, fh = h / height;
  return {
    backgroundSize: `${100 / fw}% ${100 / fh}%`,
    backgroundPosition: `${fw < 1 ? (left / width) / (1 - fw) * 100 : 0}% ${fh < 1 ? (top / height) / (1 - fh) * 100 : 0}%`,
  };
}

// A subject that continued only because ReID recognised it after a gap says
// so quietly, so a reader can judge that join for themselves.
export function appearanceJoinNote(object) {
  const joins = (Array.isArray(object?.appearance_joins) ? object.appearance_joins : [])
    .filter((join) => Number.isFinite(Number(join?.gap_seconds)));
  if (!joins.length) return "";
  const longest = Math.max(...joins.map((join) => Number(join.gap_seconds)));
  const gap = `${Math.max(1, Math.round(longest))} s`;
  return joins.length === 1
    ? `Linked by appearance: out of view for ${gap}, then recognised as the same one`
    : `Linked by appearance ${joins.length} times: out of view for up to ${gap}`;
}

// Find similar starts from the object's own detection: its source event and
// its index there. A sighting card and a click on its box both need this.
export function canFindSimilar(object) {
  return Boolean(object?.source_event_id) && Number.isInteger(object?.object_index);
}

// A box on the picture opens Find similar for its sighting. Uncertain sightings
// open their correction instead, which has no Find similar.
export function boxFindsSimilar(object) {
  return canFindSimilar(object) && objectKind(object) !== "uncertain";
}

// The event whose saved snapshot the picture's download button offers: the
// incident's representative event, when the incident has a saved snapshot.
// No version is sent, so the download is always the current file.
export function snapshotDownloadEvent(incident) {
  const id = Number(incident?.representative_event_id);
  if (!Number.isInteger(id) || id <= 0) return null;
  const event = (incident.events || []).find((item) => Number(item?.id) === id);
  return incident.snapshot_path || incident.image_available || event?.snapshot_path ? { id } : null;
}

// What the assistant is told when asked about this incident from its page.
export function incidentAssistantContext(incident) {
  const eventId = Number(incident?.representative_event_id || incident?.events?.[0]?.id);
  return {
    page: "incidents",
    camera_id: String(incident?.camera_id || ""),
    incident_event_id: Number.isInteger(eventId) && eventId > 0 ? eventId : null,
    filters: incident?.incident_id ? { incident_id: String(incident.incident_id) } : {},
  };
}
