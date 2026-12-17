// One chronological trail around an incident: the cross-camera trace and the
// related-incident search name many of the same events, so they are merged per
// event and graded by the strongest evidence either gives.
import { visibleRelatedAppearances } from "./relatedIncidents.mjs";

// Strongest first. `strong` links are shown at once; the rest are possible
// connections the reader asks to see.
const GRADES = {
  confirmed_face: { rank: 0, strong: true },
  automatic_face: { rank: 1, strong: true },
  appearance_route: { rank: 2, strong: true },
  appearance: { rank: 3, strong: true },
  possible_face: { rank: 4, strong: false },
  expected_route: { rank: 5, strong: false },
  nearby_time: { rank: 6, strong: false },
  same_class: { rank: 7, strong: false },
  related: { rank: 8, strong: false },
};

const TRACE_GRADE = {
  confirmed_identity: "confirmed_face",
  automatic_identity: "automatic_face",
  possible_identity: "possible_face",
  appearance_similarity: "appearance",
  context_candidate: "same_class",
};

function epochOf(value) {
  const epoch = Date.parse(value) / 1000;
  return Number.isFinite(epoch) ? epoch : null;
}

function finite(value) {
  return value != null && value !== "" && Number.isFinite(Number(value)) ? Number(value) : null;
}

function relatedGrade(match) {
  const relation = String(match?.relation_type || "");
  if (relation === "appearance_route") return "appearance_route";
  if (match?.visually_similar || relation === "appearance" || relation === "appearance_sequence") return "appearance";
  if (relation === "expected_route") return "expected_route";
  if (relation === "sequence_candidate") return "nearby_time";
  return "related";
}

export function trailGradeLabel(entry) {
  const percent = entry.similarity == null ? "" : ` ${Math.round(entry.similarity * 100)}%`;
  switch (entry.grade) {
    case "confirmed_face": return "Confirmed face";
    case "automatic_face": return "Automatic face match";
    case "appearance_route": return `Appearance${percent} · expected route`;
    case "appearance": return `Appearance${percent}`;
    case "possible_face": return "Possible face";
    case "expected_route": return "Expected route";
    case "nearby_time": return "Nearby in time";
    case "same_class": return "Same class nearby";
    default: return "Possible connection";
  }
}

// Candidates from both sources as one entry per event, oldest first. Events
// that belong to the incident itself are left to its own frames.
export function mergeTrailCandidates({ trace, related, anchorEventId, incidentEventIds = [], relatedLimit = 16 }) {
  const own = new Set([Number(anchorEventId), ...incidentEventIds.map(Number)]);
  const entries = new Map();
  function add(eventId, next) {
    if (!Number.isInteger(eventId) || eventId <= 0 || own.has(eventId)) return;
    const current = entries.get(eventId);
    if (!current) { entries.set(eventId, { eventId, ...next }); return; }
    const stronger = GRADES[next.grade].rank < GRADES[current.grade].rank;
    // A face link that is also on an expected route stays a face link, but an
    // appearance link gains the route either source found.
    let grade = stronger ? next.grade : current.grade;
    const grades = new Set([current.grade, next.grade]);
    if (grade === "appearance" && (grades.has("appearance_route") || grades.has("expected_route"))) grade = "appearance_route";
    entries.set(eventId, {
      eventId,
      cameraId: current.cameraId || next.cameraId,
      epoch: current.epoch ?? next.epoch,
      grade,
      similarity: Math.max(current.similarity ?? -1, next.similarity ?? -1) >= 0
        ? Math.max(current.similarity ?? -1, next.similarity ?? -1) : null,
      routeName: current.routeName || next.routeName,
    });
  }
  for (const match of Array.isArray(trace?.matches) ? trace.matches : []) {
    add(Number(match?.event_id), {
      cameraId: String(match?.camera_id || ""),
      epoch: epochOf(match?.start_at),
      grade: TRACE_GRADE[String(match?.match_strength || "")] || "related",
      similarity: finite(match?.appearance_similarity),
      routeName: "",
    });
  }
  for (const match of visibleRelatedAppearances(related, anchorEventId, relatedLimit)) {
    add(Number(match.event_id), {
      cameraId: String(match.camera_id || ""),
      epoch: epochOf(match.created_at),
      grade: relatedGrade(match),
      similarity: match.visually_similar ? finite(match.similarity) : null,
      routeName: String(match.route_name || ""),
    });
  }
  return [...entries.values()]
    .map((entry) => ({ ...entry, strong: GRADES[entry.grade].strong, gradeLabel: trailGradeLabel(entry) }))
    .sort((left, right) => (left.epoch ?? Infinity) - (right.epoch ?? Infinity)
      || GRADES[left.grade].rank - GRADES[right.grade].rank || left.eventId - right.eventId);
}

function offsetText(seconds) {
  const value = Math.max(0, Math.round(seconds));
  if (value < 90) return `${value} s`;
  if (value < 5400) return `${Math.round(value / 60)} min`;
  return `${Math.round(value / 360) / 10} h`;
}

// Where an entry sits against the incident, and how far from it.
export function trailPlacement(epoch, startEpoch, endEpoch) {
  const start = finite(startEpoch);
  const end = Math.max(finite(endEpoch) ?? start ?? 0, start ?? 0);
  if (epoch == null || start == null) return { group: "unplaced", offset: "" };
  if (epoch < start) return { group: "before", offset: `${offsetText(start - epoch)} before` };
  if (epoch > end) return { group: "after", offset: `${offsetText(epoch - end)} after` };
  return { group: "during", offset: "During this incident" };
}

export const TRAIL_GROUPS = [
  { key: "before", label: "Before" },
  { key: "incident", label: "This incident" },
  { key: "during", label: "Meanwhile elsewhere" },
  { key: "after", label: "After" },
  { key: "unplaced", label: "Time unknown" },
  { key: "other", label: "Other frames" },
];

// The sightings a trail can follow on their own: each needs the event that
// holds its best observation. Sightings with the same name are numbered.
export function trailSubjects(objects, nameOf) {
  const subjects = (Array.isArray(objects) ? objects : [])
    .filter((object) => object?.id != null && Number.isInteger(Number(object.source_event_id)) && Number(object.source_event_id) > 0)
    .map((object) => {
      // The searches need what the detector saw on that event: a corrected
      // label is the reader's word, and vectors are stored by track.
      const best = (object.observations || [])
        .filter((observation) => Number(observation?.event_id) === Number(object.source_event_id))
        .sort((left, right) => Number(right.confidence || 0) - Number(left.confidence || 0))[0];
      const trackId = best?.track_id;
      return {
      id: String(object.id),
      label: String(best?.label || object.label || "").toLowerCase(),
      trackId: trackId != null && trackId !== "" && Number.isInteger(Number(trackId)) ? Number(trackId) : null,
      name: nameOf(object),
      eventId: Number(object.source_event_id),
      eventIds: [...new Set([object.source_event_id, ...(object.observations || []).map((observation) => observation?.event_id)]
        .map(Number).filter((id) => Number.isInteger(id) && id > 0))],
      cameraIds: [...new Set((object.observations || []).map((observation) => String(observation?.camera_id || "")).filter(Boolean))],
      };
    });
  const total = new Map();
  for (const subject of subjects) total.set(subject.name, (total.get(subject.name) || 0) + 1);
  const seen = new Map();
  return subjects.map((subject) => {
    if (total.get(subject.name) < 2) return subject;
    seen.set(subject.name, (seen.get(subject.name) || 0) + 1);
    return { ...subject, name: `${subject.name} ${seen.get(subject.name)}` };
  });
}

// The trail as ordered groups. Possible connections are left out until asked
// for. With a subject, only frames from events that saw it are its incident
// frames; the rest stay available under their own heading.
export function trailGroups({ candidates, frames = [], startEpoch, endEpoch, showPossible = false, subject = null }) {
  const groups = Object.fromEntries(TRAIL_GROUPS.map(({ key }) => [key, []]));
  let own = () => true;
  if (subject) {
    const events = new Set(subject.eventIds);
    const cameras = new Set(subject.cameraIds);
    const byEvent = (frame) => events.has(Number(frame?.event?.id));
    // Where no frame is from an event that saw the subject, its cameras decide.
    own = frames.some(byEvent) ? byEvent : (frame) => cameras.has(String(frame?.cameraId || ""));
  }
  for (const frame of frames) groups[own(frame) ? "incident" : "other"].push({ kind: "frame", frame });
  for (const entry of candidates) {
    if (!entry.strong && !showPossible) continue;
    const { group, offset } = trailPlacement(entry.epoch, startEpoch, endEpoch);
    groups[group].push({ kind: "candidate", entry, offset });
  }
  return TRAIL_GROUPS.map(({ key, label }) => ({ key, label, items: groups[key] })).filter((group) => group.items.length);
}
