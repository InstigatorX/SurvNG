// An incident's kind comes from what established it: "object" when an object
// qualified, "motion" when validated motion did and no object qualified, or
// "doorbell" / "speech". A motion incident can still have seen objects (an
// ignored cat, a car below its threshold); they are shown, but it stays a
// motion incident. Payloads without a kind fall back to whether objects were
// detected, as before.

const KINDS = new Set(["object", "motion", "doorbell", "speech"]);

// The incident's kind, or "" when the payload has none.
export function incidentKind(incident) {
  const kind = String(incident?.kind || "");
  return KINDS.has(kind) ? kind : "";
}

// A motion incident whose seen objects did not qualify.
export function motionIncidentWithObjects(incident, labels) {
  return incidentKind(incident) === "motion" && Array.isArray(labels) && labels.length > 0;
}

// Whether to present the incident as an object incident. `detected` is the
// old answer (objects were detected), kept for doorbell, speech and payloads
// without a kind.
export function isObjectIncident(incident, detected) {
  const kind = incidentKind(incident);
  if (kind === "object") return true;
  if (kind === "motion") return false;
  return Boolean(detected);
}

// "cat, dog" for an object incident, "Motion · cat, dog" for a motion
// incident that saw them, and "Motion only" with no objects.
export function incidentActivityText(incident, labels) {
  const names = (labels || []).filter(Boolean);
  if (!names.length) return "Motion only";
  const text = names.join(", ");
  return motionIncidentWithObjects(incident, names) ? `Motion · ${text}` : text;
}

// Marks a headline built from seen objects as a motion incident's, then
// capitalizes it: "Motion · cat in Lawn".
export function kindHeadline(incident, text, hasObjects = true) {
  const value = String(text || "");
  const marked = hasObjects && incidentKind(incident) === "motion" ? `motion · ${value}` : value;
  return marked.charAt(0).toUpperCase() + marked.slice(1);
}
