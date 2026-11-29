import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const directory = dirname(fileURLToPath(import.meta.url));
const evidence = readFileSync(join(directory, "../src/shared/evidence.jsx"), "utf8");
const incidentCard = readFileSync(join(directory, "../src/incidents/IncidentCard.jsx"), "utf8");
const incidentsPage = readFileSync(join(directory, "../src/incidents/IncidentsPage.jsx"), "utf8");
const livePage = readFileSync(join(directory, "../src/live/LivePage.jsx"), "utf8");

assert.match(incidentCard, /export function IncidentCard\(/);
assert.match(incidentCard, /export function IncidentInspector\(/);
assert.match(incidentCard, /const clipWindow = incidentClipWindow\(/);
assert.doesNotMatch(incidentCard, /const window = incidentClipWindow\(/);
assert.match(incidentCard, /window\.requestAnimationFrame\(/);
assert.match(incidentCard, /incident-workspace-chrome/);
assert.match(incidentCard, /active=\{findSimilarActive\}/);
assert.match(incidentCard, /visualAnchorEventId=\{visualAnchorEventId\}/);
assert.match(incidentCard, /appearanceAnchorEventId=\{appearanceAnchorEventId\}/);
assert.match(incidentCard, /incident-inspector-extra-analysis[\s\S]*<RelatedAppearanceIncidents anchorEventId=\{anchorEventId\}/);
// Names are on the object cards and the People section now, not an inspector box.
assert.doesNotMatch(incidentCard, /<h3>Faces<\/h3>/);
assert.doesNotMatch(incidentCard, /<RelatedAppearanceIncidents[^>]*\bactive=/);
assert.match(incidentCard, /isValidObjectIndex\(findSimilarObjectIndex\)/);
assert.doesNotMatch(
  incidentCard,
  /findSimilarActive = Number\.isInteger\(Number\(findSimilarObjectIndex\)\) && Number\(findSimilarObjectIndex\) >= 0/,
);
assert.match(incidentCard, /IncidentRecordingPlayer/);
assert.match(incidentCard, /<EvidenceTimeline/);
assert.doesNotMatch(incidentCard, /incident-events-toggle|subEventsOpen|showSubEvents/);
// Related incidents and the replay modes moved to their own modules for the incident page.
const relatedIncidents = readFileSync(join(directory, "../src/incidents/RelatedIncidents.jsx"), "utf8");
const replayAnalysis = readFileSync(join(directory, "../src/incidents/IncidentReplayAnalysis.jsx"), "utf8");
const incidentPage = readFileSync(join(directory, "../src/incidents/IncidentDetailPage.jsx"), "utf8");
assert.match(relatedIncidents, /export function RelatedAppearanceIncidents\(/);
assert.match(replayAnalysis, /export function ReplayAnalysisControls\(/);
assert.doesNotMatch(incidentCard, /export function RelatedAppearanceIncidents\(|<h3>Replay analysis<\/h3>\s*<div className="incident-analysis-modes"/);
assert.match(incidentCard, /import \{ RelatedAppearanceIncidents \} from "\.\/RelatedIncidents\.jsx"/);
assert.match(incidentPage, /<RelatedAppearanceIncidents[\s\S]*<ReplayAnalysisControls|<ReplayAnalysisControls[\s\S]*<RelatedAppearanceIncidents/);
// The cross-camera trace, technical details, snapshot download and Ask
// assistant moved to the incident page; the unmounted inspector no longer has them.
const crossCameraTrace = readFileSync(join(directory, "../src/incidents/CrossCameraTrace.jsx"), "utf8");
const technicalDetails = readFileSync(join(directory, "../src/incidents/IncidentTechnicalDetails.jsx"), "utf8");
assert.match(crossCameraTrace, /export function CrossCameraTracePanel\(/);
assert.match(technicalDetails, /export function IncidentTechnicalDetails\(/);
assert.doesNotMatch(incidentCard, /CrossCameraTracePanel|incident-technical-details|eventSnapshotDownloadUrl|onAskAssistant|incident-ask-assistant/);
assert.match(incidentPage, /import \{ CrossCameraTracePanel \} from "\.\/CrossCameraTrace\.jsx"/);
assert.match(incidentPage, /<CrossCameraTracePanel[\s\S]*headingHidden/);
assert.match(incidentPage, /<IncidentTechnicalDetails /);
assert.match(incidentPage, /eventSnapshotDownloadUrl\(snapshotEvent\)/);
assert.match(incidentPage, /onAskAssistant\("Analyze this incident"\)/);
// A box on the picture reaches the sighting's own Find similar, not a second search.
assert.match(incidentPage, /similarRequest=\{similarRequest\}/);
assert.equal((incidentPage.match(/<VisualSimilarIncidents/g) || []).length, 0);
assert.doesNotMatch(incidentCard, /export function IncidentListItem\(/);
assert.doesNotMatch(incidentCard, /export function IncidentClipLayer\(/);
assert.doesNotMatch(incidentCard, /prefersNativeMobilePlayback\(\)/);
assert.doesNotMatch(incidentCard, /playback\.mimeType === "video\/mp4" \? <video/);

assert.match(evidence, /export function IncidentListItem\(/);
assert.match(evidence, /export function SnapshotImage\(/);
assert.match(evidence, /export function EventOverlay\(/);
assert.doesNotMatch(evidence, /export function IncidentCard\(/);
assert.doesNotMatch(evidence, /export function IncidentInspector\(/);
assert.match(evidence, /IncidentRecordingPlayer/);
assert.doesNotMatch(evidence, /loadIncidentClipInfo\(/);
assert.doesNotMatch(evidence, /playback\.mimeType === "video\/mp4" \? <video/);

// The incident list is the gallery; the old side-by-side viewer is gone, and a
// link to one incident opens the same preview overlay a picture does.
assert.doesNotMatch(incidentsPage, /IncidentCard|IncidentInspector|IncidentAnalysisStatus|galleryExpanded/);
assert.match(incidentsPage, /setSelectedEvent\(detail\)/);
assert.match(livePage, /import \{ IncidentListItem, EventOverlay \} from "\.\.\/shared\/evidence\.jsx"/);
assert.match(livePage, /data\?\.reason === "operator_correction"/);
assert.match(livePage, /type === "resync"/);
assert.match(livePage, /\[selectedEvent, setSelectedEvent\]/);
assert.match(livePage, /setSelection\?\.\(\(current\) => incidentDetailQuery\(current\) === query \? detail : current\)/);

console.log("incident card module tests passed");
