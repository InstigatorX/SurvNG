import assert from "node:assert/strict";
import { mergeTrailCandidates, trailGroups, trailPlacement, trailSubjects } from "../src/incidentTrail.mjs";

const at = (seconds) => new Date(Date.UTC(2026, 9, 4, 12, 0, seconds)).toISOString();
const epoch = (seconds) => Date.UTC(2026, 9, 4, 12, 0, seconds) / 1000;

// The same event from both sources is one entry with the strongest grade.
const candidates = mergeTrailCandidates({
  anchorEventId: 1,
  incidentEventIds: [1, 2],
  trace: { matches: [
    { event_id: 10, camera_id: "gate", start_at: at(-60), match_strength: "appearance_similarity", appearance_similarity: 0.8 },
    { event_id: 11, camera_id: "yard", start_at: at(200), match_strength: "confirmed_identity" },
    { event_id: 12, camera_id: "yard", start_at: at(30), match_strength: "context_candidate" },
    { event_id: 2, camera_id: "door", start_at: at(5), match_strength: "confirmed_identity" },
    { event_id: 15, camera_id: "side", start_at: at(-20), match_strength: "possible_identity" },
  ] },
  related: { matches: [
    { event_id: 10, camera_id: "gate", created_at: at(-58), relation_type: "appearance_route", route_name: "Gate to door", similarity: 0.87, visually_similar: true, sequence_delta_seconds: 58 },
    { event_id: 11, camera_id: "yard", created_at: at(200), relation_type: "expected_route", sequence_delta_seconds: 200 },
    { event_id: 13, camera_id: "garage", created_at: at(400), relation_type: "sequence_candidate", sequence_delta_seconds: 400 },
    { event_id: 14, camera_id: "garage", created_at: at(500), similarity: 0.9, visually_similar: false },
    { event_id: 1, camera_id: "door", created_at: at(0), visually_similar: true, similarity: 1 },
  ] },
});
assert.deepEqual(candidates.map((entry) => entry.eventId), [10, 15, 12, 11, 13]);
const byId = new Map(candidates.map((entry) => [entry.eventId, entry]));
assert.deepEqual(
  { grade: byId.get(10).grade, label: byId.get(10).gradeLabel, strong: byId.get(10).strong, route: byId.get(10).routeName, epoch: byId.get(10).epoch },
  { grade: "appearance_route", label: "Appearance 87% · expected route", strong: true, route: "Gate to door", epoch: epoch(-60) },
);
assert.equal(byId.get(11).gradeLabel, "Confirmed face", "a face link outranks a route-only link");
assert.equal(byId.get(12).gradeLabel, "Same class nearby");
assert.equal(byId.get(12).strong, false);
assert.equal(byId.get(13).gradeLabel, "Nearby in time");
assert.equal(byId.get(15).strong, false, "a possible face is not a link");

// An appearance link gains a route the other source found.
const [upgraded] = mergeTrailCandidates({
  anchorEventId: 1,
  trace: { matches: [{ event_id: 20, camera_id: "gate", start_at: at(-10), match_strength: "appearance_similarity", appearance_similarity: 0.7 }] },
  related: { matches: [{ event_id: 20, camera_id: "gate", created_at: at(-10), relation_type: "expected_route", route_name: "Gate to door" }] },
});
assert.equal(upgraded.gradeLabel, "Appearance 70% · expected route");
assert.deepEqual(mergeTrailCandidates({ anchorEventId: 1, trace: null, related: null }), []);

assert.deepEqual(trailPlacement(epoch(-60), epoch(0), epoch(90)), { group: "before", offset: "60 s before" });
assert.deepEqual(trailPlacement(epoch(30), epoch(0), epoch(90)), { group: "during", offset: "During this incident" });
assert.deepEqual(trailPlacement(epoch(90 + 600), epoch(0), epoch(90)), { group: "after", offset: "10 min after" });
assert.deepEqual(trailPlacement(epoch(90 + 7200), epoch(0), epoch(90)), { group: "after", offset: "2 h after" });
assert.deepEqual(trailPlacement(null, epoch(0), epoch(90)), { group: "unplaced", offset: "" });

const frames = [{ src: "a" }, { src: "b" }];
const groups = trailGroups({ candidates, frames, startEpoch: epoch(0), endEpoch: epoch(90) });
assert.deepEqual(groups.map((group) => [group.key, group.items.length]), [["before", 1], ["incident", 2], ["after", 1]]);
assert.equal(groups[0].items[0].offset, "60 s before");
const all = trailGroups({ candidates, frames, startEpoch: epoch(0), endEpoch: epoch(90), showPossible: true });
assert.deepEqual(all.map((group) => [group.key, group.items.length]), [["before", 2], ["incident", 2], ["during", 1], ["after", 2]]);
assert.deepEqual(trailGroups({ candidates: [], frames: [], startEpoch: epoch(0), endEpoch: epoch(90) }), []);

// Sightings that can be followed: each needs the event of its best observation.
const subjects = trailSubjects([
  { id: "a", label: "Mail carrier", source_event_id: 5, observations: [
    { event_id: 5, camera_id: "door", label: "person", confidence: .4, track_id: 3 },
    { event_id: 5, camera_id: "door", label: "person", confidence: .9, track_id: 12 },
    { event_id: 6, camera_id: "yard", label: "person", confidence: .95, track_id: 1 }] },
  { id: "b", label: "Mail carrier", source_event_id: 7, observations: [{ event_id: 7, camera_id: "gate", label: "person" }] },
  { id: "c", label: "car", source_event_id: null, observations: [] },
  { id: "d", label: "dog", source_event_id: 9 },
], (object) => object.label);
// The name is the reader's label; the search label and track are the detector's on that event.
assert.deepEqual(subjects.map((subject) => [subject.id, subject.name, subject.label, subject.trackId, subject.eventId, subject.eventIds, subject.cameraIds]), [
  ["a", "Mail carrier 1", "person", 12, 5, [5, 6], ["door", "yard"]],
  ["b", "Mail carrier 2", "person", null, 7, [7], ["gate"]],
  ["d", "dog", "dog", null, 9, [9], []],
]);
assert.deepEqual(trailSubjects(null, String), []);

// A subject's incident frames are those from events that saw it.
const subjectFrames = [{ src: "a", event: { id: 5 }, cameraId: "door" }, { src: "b", event: { id: 7 }, cameraId: "gate" }, { src: "c", event: { id: 8 }, cameraId: "yard" }];
const scoped = trailGroups({ candidates: [], frames: subjectFrames, startEpoch: epoch(0), endEpoch: epoch(90), subject: subjects[0] });
assert.deepEqual(scoped.map((group) => [group.key, group.items.map((item) => item.frame.src)]), [["incident", ["a"]], ["other", ["b", "c"]]]);
// No frame from such an event: the cameras that saw it decide.
const byCamera = trailGroups({ candidates: [], frames: subjectFrames.slice(1), startEpoch: epoch(0), endEpoch: epoch(90), subject: subjects[0] });
assert.deepEqual(byCamera.map((group) => [group.key, group.items.map((item) => item.frame.src)]), [["incident", ["c"]], ["other", ["b"]]]);

console.log("incident trail tests passed");
