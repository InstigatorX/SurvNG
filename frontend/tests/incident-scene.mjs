import assert from "node:assert/strict";
import { incidentEpisodeClips, incidentEpisodeMediaUrl, incidentSceneObjects, observationBoxStyle, observationImageDescription, playbackSelectionIndex, sceneActivityText, sceneCoverageText, sceneEstablishmentText, sceneNotificationSummary, sceneObjectDetection, sceneObjectLabel, canonicalIncidentHref } from "../src/incidentScene.mjs";
import { incidentDetailQuery } from "../src/incidentNavigation.mjs";

const canonical = [{ id: "person-1", label: "person", certainty: "supported", observations: [] }];
assert.equal(sceneObjectDetection({ label: "cat", confidence: .9, observations: [{ label: "dog", confidence: .9 }] }).confidence, null);
assert.equal(sceneObjectDetection({ confidence: null, observations: [{ confidence: "" }] }).confidence, null);
assert.equal(sceneObjectDetection({ confidence: 0 }).confidence, 0);
assert.equal(sceneObjectDetection({ confidence: 0, observations: [{}] }).confidence, null);
assert.equal(sceneObjectDetection({ confidence: 0, observations: [{ confidence: 0 }] }).confidence, 0);
assert.deepEqual(sceneObjectDetection({ label: "robot_lawnmower", confidence: 0.433 }), { label: "robot lawnmower", confidence: 0.433 });
assert.deepEqual(sceneObjectDetection({ label: "person", observations: [{ confidence: 0.2 }, { confidence: 0.75 }] }), { label: "person", confidence: 0.75 });
assert.equal(sceneObjectLabel({ label: "person", certainty: "possible" }), "Possible person");
assert.equal(sceneObjectLabel({ label: "person", certainty: "supported", continuity_uncertain: true }), "person");
assert.equal(sceneEstablishmentText(undefined), null);
assert.match(sceneEstablishmentText({ status: "not_established" }).explanation, /preserves.*observations/);
assert.match(sceneEstablishmentText({ status: "incomplete" }).explanation, /does not establish that nothing happened/);
assert.match(sceneEstablishmentText({ status: "unverified" }).title, /unverified/);
assert.match(observationImageDescription({ width: 896, height: 512, source: "live_substream", analyzed_frame: true }), /896 × 512 · live substream · Analyzed frame/);
assert.match(observationImageDescription({ width: 2560, height: 1440, analyzed_frame: false }), /not the analyzed frame/);
assert.match(observationImageDescription(undefined), /provenance unknown/);
assert.equal(incidentSceneObjects({ scene_objects: canonical, objects: [{ label: "car" }] }), canonical);
assert.deepEqual(incidentSceneObjects({ scene_objects: [], objects: [{ label: "car" }] }), []);
const legacy = incidentSceneObjects({ events: [
  { id: 1, objects: [{ label: "person", incident_eligible: false }] },
  { id: 2, objects: [{}, { label: "car", snapshot_visible: false }] },
] });
assert.deepEqual(legacy.map((object) => object.label), ["person", "car"]);
assert.equal(legacy[1].object_index, 1);
assert.equal(legacy[1].observations[0].snapshot_available, false, "do not substitute a cover as supporting evidence");
assert.equal(legacy[0].certainty, "uncertain", "historical lack of confirmation stays explicit");
assert.deepEqual(observationBoxStyle({ detection_frame_width: 1280, detection_frame_height: 800, box: { x1: 128, y1: 160, x2: 640, y2: 560 } }), { left: "10%", top: "20%", width: "40%", height: "50%" });
assert.equal(observationBoxStyle({ box: { x1: 0, y1: 0, x2: 100, y2: 100 } }), null);
assert.match(sceneCoverageText({ state: "sampled", gaps: [{ reason: "missing_video" }] }), /incomplete/);
assert.match(sceneCoverageText({ state: "historical" }), /unknown/);
assert.equal(canonicalIncidentHref({ incident_id: "scene-1" }), "/incidents?incident_id=scene-1");
assert.equal(incidentDetailQuery({ incident_id: "scene-1", revision: 2, events: [] }), "incident_id=scene-1");
const start = "2026-09-24T20:25:00Z";
const clips = incidentEpisodeClips({ camera_id: "a", events: [
  { id: 1, camera_id: "a", created_at: start },
  { id: 2, camera_id: "b", created_at: "2026-09-24T20:26:00Z" },
], episodes: [
  { id: "second", camera_id: "b", start_at: "2026-09-24T20:26:00Z", end_at: "2026-09-24T20:26:12Z", event_ids: [2] },
  { id: "first", camera_id: "a", start_at: start, end_at: "2026-09-24T20:25:10Z", event_ids: [1] },
  { id: "missing", camera_id: "c", start_at: start, end_at: start, event_ids: [999] },
] });
assert.deepEqual(clips.filter((episode) => episode.clip).map((episode) => episode.clip.representative_event_id), [1, 2]);
assert.equal(clips[0].clip.scene_clip_window.end - clips[0].clip.scene_clip_window.start, 10);
assert.equal(clips.find((episode) => episode.id === "second").clip.events.length, 1, "other-camera events never expand an episode clip");
assert.equal(clips.find((episode) => episode.id === "missing").clip, null);
const handoff = {
  events: [
    { id: 2, camera_id: "a", created_at: "2026-09-24T20:25:08Z" },
    { id: 1, camera_id: "a", created_at: start },
  ],
  episodes: [
    { id: "arrival", camera_id: "a", start_at: start, end_at: "2026-09-24T20:25:01Z", event_ids: [1] },
    { id: "exit", camera_id: "a", start_at: "2026-09-24T20:25:08Z", end_at: "2026-09-24T20:25:20Z", event_ids: [2] },
  ],
};
const separate = incidentEpisodeClips(handoff);
assert.equal(separate.length, 2, "the browser cannot infer continuity from camera and time");
handoff.playback_episodes = [{ ...handoff.episodes[0], end_at: handoff.episodes[1].end_at, event_ids: [1, 2] }];
const joined = incidentEpisodeClips(handoff);
assert.equal(joined.length, 1, "play a confirmed handoff once including the transition");
assert.equal(joined[0].clip.last_epoch - joined[0].clip.start_epoch, 20);
assert.equal(joined[0].clip.scene_clip_window.episode_id, "arrival");
assert.deepEqual(joined[0].clip.events.map((event) => event.id), [1, 2]);
assert.equal(handoff.episodes.length, 2, "corrections still address individual episodes");
const playing = { episodeId: "exit", clip: separate[1].clip };
assert.equal(playbackSelectionIndex(joined, playing), 0, "a live refresh preserves a playing handoff");
assert.equal(playbackSelectionIndex(separate.slice(0, 1), playing), -1, "a removed event no longer plays");
const entire = { episodeId: "arrival", clip: joined[0].clip };
assert.equal(playbackSelectionIndex(separate, entire), -1, "a split invalidates a pinned window even if its ID survives");
assert.equal(playbackSelectionIndex(joined, entire), 0);
assert.equal(playbackSelectionIndex([], null), -1);
handoff.events[0].created_at = start;
assert.equal(incidentEpisodeClips(handoff)[0].clip.representative_event_id, 1, "server chooses the anchor on a tie");
const longEpisode = incidentEpisodeClips({ id: 1, camera_id: "a", created_at: start, start_at: start, end_at: "2026-09-24T22:25:00Z" })[0];
assert.equal(longEpisode.clip, null, "never silently truncate a long episode at the server's one-hour bound");
assert.match(longEpisode.playback_note, /recording timeline/);
const longClips = incidentEpisodeClips({ camera_id: "a", events: [{ id: 1, camera_id: "a", created_at: start }], episodes: [{ id: "long", camera_id: "a", start_at: start, end_at: "2026-09-24T22:25:00Z", event_ids: [1] }] });
assert.equal(longClips.length, 8, "two hours play as bounded fifteen-minute requests");
for (let index = 0; index < longClips.length; index += 1) {
  const bounds = longClips[index].clip.scene_clip_window;
  assert.equal(bounds.episode_id, "long");
  assert.equal(bounds.end - bounds.start, 900);
  assert.equal(bounds.start, Date.parse(start) / 1000 + index * 900);
  assert.equal(longClips[index].clip.representative_event_id, 1);
}
const chunkUrl = new URL(incidentEpisodeMediaUrl("/api/events/1/clip.mp4?source=main", longClips[7].clip), "http://localhost");
assert.equal(chunkUrl.searchParams.get("episode_id"), "long");
assert.equal(Number(chunkUrl.searchParams.get("start_epoch")), Date.parse(start) / 1000 + 6300);
assert.equal(incidentEpisodeMediaUrl("/legacy.mp4", { scene_clip_window: { start: 0, end: 10 } }), "/legacy.mp4");
assert.equal(sceneActivityText({ kind: "last_seen", label: "person" }), "person last observed");
assert.equal(sceneActivityText({ kind: "zone_changed", label: "person", from_zones: ["Road"], to_zones: ["Driveway"] }), "person zone changed: Road → Driveway");
assert.match(sceneNotificationSummary([{ eligible: false, objects: [{ label: "person", eligible: false }] }]), /^No observations met/);
assert.match(sceneNotificationSummary([{ eligible: true }]), /^Some observations met/);
console.log("incident scene inventory, source geometry, coverage, and canonical navigation tests passed");
