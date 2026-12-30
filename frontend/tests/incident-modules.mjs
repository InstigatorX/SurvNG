import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const directory = dirname(fileURLToPath(import.meta.url));
const evidence = readFileSync(join(directory, "../src/shared/evidence.jsx"), "utf8");
const incidentsPage = readFileSync(join(directory, "../src/incidents/IncidentsPage.jsx"), "utf8");
const livePage = readFileSync(join(directory, "../src/live/LivePage.jsx"), "utf8");

// Related incidents, the replay modes, the cross-camera trace, technical details
// and the snapshot download belong to the incident page.
const relatedIncidents = readFileSync(join(directory, "../src/incidents/RelatedIncidents.jsx"), "utf8");
const replayAnalysis = readFileSync(join(directory, "../src/incidents/IncidentReplayAnalysis.jsx"), "utf8");
const incidentPage = readFileSync(join(directory, "../src/incidents/IncidentDetailPage.jsx"), "utf8");
assert.match(relatedIncidents, /export function RelatedIncidents\(/);
assert.match(replayAnalysis, /export function ReplayAnalysisControls\(/);
const relatedViews = readFileSync(join(directory, "../src/incidents/IncidentSections.jsx"), "utf8");
assert.match(incidentPage, /<ReplayAnalysisControls /);
assert.match(incidentPage, /<IncidentSections /);
assert.match(relatedViews, /<RelatedIncidents /);
const crossCameraTrace = readFileSync(join(directory, "../src/incidents/CrossCameraTrace.jsx"), "utf8");
const technicalDetails = readFileSync(join(directory, "../src/incidents/IncidentTechnicalDetails.jsx"), "utf8");
assert.match(crossCameraTrace, /export function CrossCameraTracePanel\(/);
assert.match(technicalDetails, /export function IncidentTechnicalDetails\(/);
assert.match(relatedViews, /<CrossCameraTracePanel /);
assert.match(incidentPage, /<IncidentTechnicalDetails /);
assert.match(incidentPage, /eventSnapshotDownloadUrl\(snapshotEvent\)/);
assert.doesNotMatch(incidentPage, /onAskAssistant/);
// A box on the picture reaches the sighting's own Find similar, not a second search.
assert.match(incidentPage, /similarRequest=\{similarRequest\}/);
assert.equal((incidentPage.match(/<VisualSimilarIncidents/g) || []).length, 0);

assert.match(evidence, /export function IncidentListItem\(/);
assert.match(evidence, /export function SnapshotImage\(/);
assert.match(evidence, /export function EventOverlay\(/);
assert.match(evidence, /IncidentRecordingPlayer/);
assert.doesNotMatch(evidence, /loadIncidentClipInfo\(/);
assert.doesNotMatch(evidence, /playback\.mimeType === "video\/mp4" \? <video/);

// A link to one incident opens the same preview overlay a picture in the list does.
assert.match(incidentsPage, /setSelectedEvent\(detail\)/);
assert.match(livePage, /import \{ IncidentListItem, EventOverlay \} from "\.\.\/shared\/evidence\.jsx"/);
assert.match(livePage, /data\?\.reason === "operator_correction"/);
assert.match(livePage, /type === "resync"/);
assert.match(livePage, /\[selectedEvent, setSelectedEvent\]/);
assert.match(livePage, /setSelection\?\.\(\(current\) => incidentDetailQuery\(current\) === query \? detail : current\)/);

console.log("incident module tests passed");
