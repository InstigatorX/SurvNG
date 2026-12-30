import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import * as playback from "../src/recordingPlayback.mjs";
import { recordingSegmentAt, recordingSegmentLocalTime, recordingSeekToleranceSeconds, videoReachedSeekTarget, isRecordingCompatibilityError } from "../src/recordingPlayback.mjs";

const source = readFileSync(new URL("../src/timeline/TimelinePages.jsx", import.meta.url), "utf8");
function functionSource(name, nextName) {
  return source.slice(source.indexOf(`  function ${name}(`), source.indexOf(`  function ${nextName}(`));
}

// Crossing the detail-window boundary consumes already fetched rows, preserving
// the exact segment URL warmed by the second video instead of waiting for HTTP.
for (const autoplay of [true, false]) {
  const calls = [];
  const warmWindow = { start: 110, end: 1010, rows: [{ start_epoch: 110, end_epoch: 120, video_lead_seconds: .8 }] };
  const context = vm.createContext({
    frameStepSeekRef: { current: false }, frameStep: { leave() {} },
    Number, performance, recordingSegmentAt, snapToRecording: (value) => value,
    activeCameraId: "gate", isAllCameras: false, useSegmentPlayback: true,
    timelineView: { startEpoch: 0, endEpoch: 1010 },
    loadedPlaybackWindow: { start: 0, end: 110 }, playbackTimeline: [{ start_epoch: 100, end_epoch: 110 }],
    prefetchedNativeWindow: warmWindow, nativeSegment: { start_epoch: 100, end_epoch: 110 },
    windowAround: (start) => ({ start, end: start + 900 }), playbackRowsCoverEpoch: () => false,
    videoRef: { current: { paused: true, readyState: 4, pause() {} } }, autoplayRef: { current: true },
    desiredEpochRef: {}, pendingSeekEpochRef: {}, pendingSeekModeRef: {}, playbackRequestRef: { current: 1 },
    setHeroSeeking() {}, setFollowTarget() {}, setPlaybackError() {}, setPlaybackErrorStage() {},
    setPlayhead() {}, setPlaybackWindow() {}, setPlaybackNotice() {}, clearSeekWatchdog() {},
    setHeroPlaying: (value) => calls.push(["playing", value]),
    setPlaybackDetail: (value) => calls.push(["detail", value]),
    setNativeSegment: (value) => calls.push(["segment", value]),
    requestPlaybackWindow: () => { throw new Error("Warm window must not be fetched again"); },
  });
  vm.runInContext(functionSource("playAt", "selectPlaybackCamera"), context);
  context.playAt(110.01, autoplay);
  assert.equal(calls.find(([name]) => name === "detail")[1].rows, warmWindow.rows);
  assert.equal(calls.find(([name]) => name === "segment")[1].start_epoch, 110);
  assert.equal(calls.find(([name]) => name === "segment")[1].video_lead_seconds, .8);
  assert.equal(context.pendingSeekEpochRef.current, 110.01);
  assert.equal(context.autoplayRef.current, autoplay);
  if (!autoplay) assert.deepEqual(calls[0], ["playing", false]);
}

// A loading incoming video is paused even while the UI still intends to play.
// The Pause button must cancel that intent rather than issue another play().
const paused = [];
const toggle = vm.createContext({
  frameStep: { resume: () => null },
  videoRef: { current: { paused: true, pause: () => paused.push("pause") } },
  useSegmentPlayback: true, heroSeeking: true, autoplayRef: { current: true },
  setHeroPlaying: (value) => paused.push(value), requestRecordingPlay: () => paused.push("play"),
});
vm.runInContext(functionSource("toggleHeroPlayback", "beginFrameSearch"), toggle);
toggle.toggleHeroPlayback();
assert.deepEqual(paused, [false, "pause"]);
assert.equal(toggle.autoplayRef.current, false);

// A measured MP4 can finish displaying video before the element itself ends.
// Only the end of a past day's archive stops, and only Play rewinds it.
for (const kind of ["past", "next", "today"]) {
  const segment = { start_epoch: 100, end_epoch: 102, video_lead_seconds: .2 };
  const timeline = [segment];
  if (kind === "next") timeline.push({ start_epoch: 105, end_epoch: 115 });
  const video = { currentTime: 2.2, duration: 5, paused: true, ended: false };
  const calls = [];
  const context = vm.createContext({
    date: kind === "today" ? "today" : "yesterday", today: "today",
    useSegmentPlayback: true, nativeSegment: segment, timeline,
    recordingEpochAfterSegment: playback.recordingEpochAfterSegment,
    recordingSegmentVideoEnd: playback.recordingSegmentVideoEnd, recordingSegmentLocalTime,
    frameStep: { resume: () => null }, videoRef: { current: video },
    heroSeeking: false, autoplayRef: { current: true }, desiredEpochRef: {},
    setHeroPlaying: value => calls.push(["playing", value]),
    playAt: epoch => calls.push(["seek", epoch]),
    requestRecordingPlay: () => calls.push(["play", video.currentTime]),
    setFollowTarget: epoch => calls.push(["wait", epoch]), setPlaybackNotice() {},
  });
  vm.runInContext(functionSource("continueRecordingPlayback", "changeDate"), context);
  vm.runInContext(functionSource("toggleHeroPlayback", "beginFrameSearch"), context);
  context.continueRecordingPlayback();
  assert.equal(context.autoplayRef.current, kind !== "past");
  assert.equal(video.currentTime, 2.2, "hold the last displayed frame");
  if (kind === "past") {
    assert.deepEqual(calls, [["playing", false]]);
    context.toggleHeroPlayback();
    assert.deepEqual(calls[1], ["seek", segment.start_epoch]);
  } else {
    assert.deepEqual(calls, kind === "next" ? [["seek", 105]] : [["wait", 102.01]]);
  }
}

// A watchdog belonging to the outgoing element cannot seek or complete the
// incoming clip, including when the same element has been recycled for a URL.
for (const recycle of [false, true]) {
  const callbacks = [];
  let url = "first.mp4";
  const video = { getAttribute: () => url, currentTime: 0 };
  const context = vm.createContext({
    Number, clearSeekWatchdog() {}, seekWatchdogRef: {}, pendingSeekEpochRef: { current: 110 },
    videoRef: { current: video }, recordingSeekToleranceSeconds: () => .1, seekWatchdogDelayMs: () => 1000,
    window: { setTimeout: (callback) => callbacks.push(callback) },
    videoReachedSeekTarget: () => false,
    completePendingNativeSeek: () => { throw new Error("Stale seek completed"); },
  });
  vm.runInContext(functionSource("scheduleNativeSeekWatchdog", "handleNativeSegmentMetadata"), context);
  context.scheduleNativeSeekWatchdog(video, 5);
  if (recycle) url = "second.mp4";
  else context.videoRef.current = {};
  callbacks[0]();
  assert.equal(video.currentTime, 0);
  assert.equal(callbacks.length, 1);
}

// A delayed seeked event on the active element must not settle a newer scrub.
{
  const video = { currentTime: 2, duration: 12, seeking: false, paused: true };
  const calls = [];
  const context = vm.createContext({
    Number, performance, recordingSegmentLocalTime, recordingSeekToleranceSeconds, videoReachedSeekTarget,
    videoRef: { current: video }, nativeSegment: { start_epoch: 100, end_epoch: 110, video_lead_seconds: .8 },
    recordingSegmentEpoch: playback.recordingSegmentEpoch,
    pendingSeekEpochRef: { current: 108 }, pendingSeekModeRef: { current: "native-local" },
    desiredEpochRef: {}, ignorePauseUntilRef: {}, autoplayRef: { current: false },
    clearSeekWatchdog: () => calls.push("clear"), setPlayhead: (value) => calls.push(value),
    setHeroSeeking() {}, setPlaybackNotice() {}, ignorePauseAfterSeekMs: () => 0,
  });
  vm.runInContext(functionSource("completePendingNativeSeek", "scheduleNativeSeekWatchdog"), context);
  context.completePendingNativeSeek(video);
  assert.equal(context.pendingSeekEpochRef.current, 108);
  assert.deepEqual(calls, []);
  video.currentTime = 8.8;
  video.seeking = true;
  context.completePendingNativeSeek(video);
  assert.equal(context.pendingSeekEpochRef.current, 108);
  video.seeking = false;
  context.completePendingNativeSeek(video);
  assert.equal(context.pendingSeekEpochRef.current, null);
  assert.deepEqual(calls, ["clear", 108]);
  vm.runInContext(functionSource("handleNativeSegmentTimeUpdate", "requestRecordingPlay"), context);
  context.finishClipPreviewAtEnd = () => false;
  video.currentTime = 9.8;
  context.handleNativeSegmentTimeUpdate({ currentTarget: video });
  assert.equal(context.desiredEpochRef.current, 109);
  vm.runInContext(functionSource("currentPlaybackEpoch", "skipPlayback"), context);
  Object.assign(context, { playhead: 108, isAllCameras: false, useSegmentPlayback: true });
  assert.equal(context.currentPlaybackEpoch(), 109);
}

console.log("native Timeline handoff, pause intent, and stale seek tests passed");

// A camera change renders once before its reset effect. Never turn the old
// segment into a request for the new camera while its scoped detail is absent.
{
  const urlSource = source.slice(source.indexOf("  const nativeSegmentUrl ="), source.indexOf("  const nativeNextEpoch ="));
  for (const loadedPlaybackWindow of [null, { scope: "yard:main:today" }]) {
    const urls = [];
    const context = vm.createContext({
      useSegmentPlayback: true, isAllCameras: false, activeCameraId: "yard",
      loadedPlaybackWindow, nativeSegment: { start_epoch: 100 }, source: "main",
      useTranscodedPlayback: false, nativeSegmentRetryToken: 0,
      recordingSegmentUrl: (...args) => { urls.push(args); return "segment.mp4"; },
    });
    vm.runInContext(`${urlSource}\nglobalThis.result = nativeSegmentUrl;`, context);
    assert.equal(urls.length, loadedPlaybackWindow ? 1 : 0);
    assert.equal(Boolean(context.result), Boolean(loadedPlaybackWindow));
  }
}

// Sub compatibility failures try native Main, then transcode Main without
// cycling back to the already failed Sub recording.
{
  const calls = [];
  const context = vm.createContext({
    Number, console, source: "live", availableSources: ["main", "live"],
    activeCameraId: "gate", dayStart: 0, dayEnd: 900, nativeScope: "gate:live:0:900",
    useSegmentPlayback: true, useTranscodedPlayback: false,
    originalFallbackRef: {}, transcodeFallbackRef: {}, failedSubScopeRef: {}, codecFallbackRef: {},
    describePlaybackError: () => "unsupported", isRecordingCompatibilityError,
    setHeroSeeking() {}, setPlaybackNotice() {}, setPlaybackErrorStage() {},
    setPlaybackError: value => calls.push(["error", value]),
    setSource: value => calls.push(["source", value]),
    setTranscodeScope: value => calls.push(["transcode", value]),
    pendingSeekEpochRef: { current: 105 }, desiredEpochRef: { current: 105 }, pendingSeekModeRef: {},
    clearSeekWatchdog() {}, playbackRetryRef: { current: { attempts: 4, timer: null } },
    playbackTimeline: [{ start_epoch: 100, end_epoch: 110 }], recordingSegmentAt,
    setNativeSegment() {}, hasPlaybackMedia: false,
  });
  vm.runInContext(functionSource("handleRecordingError", "retryRecordingPlayback"), context);
  context.handleRecordingError({ code: 4 });
  assert.deepEqual(calls, [["source", "main"]]);
  context.source = "main";
  context.nativeScope = "gate:main:0:900";
  context.handleRecordingError({ code: 4 });
  assert.ok(calls.some(([kind]) => kind === "transcode"));
  assert.equal(context.pendingSeekEpochRef.current, 105);
  context.useTranscodedPlayback = true;
  context.handleRecordingError({ code: 4 });
  assert.equal(calls.filter(([kind]) => kind === "source").length, 1, "do not return to failed Sub");
}
