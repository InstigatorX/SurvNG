export function crossCameraTracePath(anchorEventId, params = {}) {
  const eventId = Number(anchorEventId);
  const search = new URLSearchParams();
  if (params.start_at) search.set("start_at", String(params.start_at));
  if (params.end_at) search.set("end_at", String(params.end_at));
  if (params.object_label) search.set("object_label", String(params.object_label));
  if (params.face_name) search.set("face_name", String(params.face_name));
  if (params.scene_object_id) search.set("scene_object_id", String(params.scene_object_id));
  if (params.track_id != null) search.set("track_id", String(params.track_id));
  if (params.time_zone) search.set("time_zone", String(params.time_zone));
  if (params.limit) search.set("limit", String(Math.max(1, Math.min(12, Number(params.limit) || 12))));
  const query = search.toString();
  return `/api/incidents/by-event/${eventId}/cross-camera-trace${query ? `?${query}` : ""}`;
}
