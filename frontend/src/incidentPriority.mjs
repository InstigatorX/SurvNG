export const priorityNames = { low: "Low", normal: "Normal", high: "High" };

export function sightingRuleSeed(incident, object, cameraId) {
  const candidates = (incident.priority_candidates || []).filter((candidate) =>
    object.id != null && candidate.object_id === object.id && candidate.label && candidate.zone && candidate.camera_id);
  const onCamera = candidates.filter((candidate) => candidate.camera_id === cameraId);
  const choices = onCamera.length ? onCamera : candidates;
  if (!choices.length) return null;
  // Multiple qualifying zones can overlap. Let the operator choose which one
  // to use if the selected sighting does not identify a single rule target.
  const { label, camera_id, zone } = choices[0];
  const unambiguous = choices.every((item) => item.camera_id === camera_id && item.zone === zone && item.label === label);
  return { label, priority: "normal", targets: unambiguous ? [{ camera_id, zone }] : [] };
}
