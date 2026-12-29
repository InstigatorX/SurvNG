import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { clipPreviewReachedEnd } from "../src/recordingClipSelection.mjs";
import { extendedPlaybackRows, isChromiumBrowser, supportsNativeRecordingHls, recordingTransportOverride, RECORDING_TRANSPORT_STORAGE_KEY, recordingPlaybackTransport, seekVideoToTime, isRecordingCompatibilityError, describePlaybackError, recordingSegmentAt, recordingSegmentLocalTime, playbackRowsCoverEpoch, videoReachedSeekTarget, recordingSeekToleranceSeconds, nativePlaylistStart, nativePlaylistStartStep } from "../src/recordingPlayback.mjs";

for (const error of [{ code: 3 }, { code: 4 }, { code: 4032, category: 4 }, { code: 3014, data: [3] }, { code: 3015, data: [{ name: "NotSupportedError" }] }, { code: 3016, data: [3] }, { code: 3016, data: [4] }, new Error("This browser does not support Shaka Player")]) {
  assert.equal(isRecordingCompatibilityError(error), true, JSON.stringify(error));
}
for (const error of [{ code: 2 }, { code: 4, category: 1 }, { code: 1001, data: [4] }, { code: 1002 }, { code: 3014, data: [2] }, { code: 3015, data: [{ name: "InvalidStateError" }] }, { code: 3016, data: [2, 4] }, { code: 6001, data: [4] }, { code: 7000 }, new Error("Network error")]) {
  assert.equal(isRecordingCompatibilityError(error), false, JSON.stringify(error));
}
const source = readFileSync(new URL("../src/timeline/TimelinePages.jsx", import.meta.url), "utf8");
const mediaSource = readFileSync(new URL("../src/shared/media.jsx", import.meta.url), "utf8");
const shakaLoadEffect = mediaSource.slice(
  mediaSource.indexOf("    if (!runtime?.player || !src)"),
  mediaSource.indexOf("  const { onPointerDown"),
);
assert.match(shakaLoadEffect, /let loadReady = false/);
assert.match(shakaLoadEffect, /if \(!cancelled && loadReady\)/);
assert.match(shakaLoadEffect, /loadReady = true/);
const handler = source.slice(source.indexOf("  function handleRecordingError("), source.indexOf("  function retryRecordingPlayback("));
function fixture({ playing = true, pending = null, rows = true, transcoded = false, original = false } = {}) {
  const calls = [];
  const context = vm.createContext({
    Number, Math, performance, console: { warn() {} }, isRecordingCompatibilityError, describePlaybackError, recordingSegmentAt,
    useTranscodedPlayback: transcoded, useSegmentPlayback: transcoded || original, nativeScope: "gate:main:100:900", activeCameraId: "gate", source: "main",
    originalFallbackRef: { current: original ? "gate:main:100:900" : null },
    transcodeFallbackRef: { current: transcoded ? "gate:main:100:900" : null },
    codecFallbackRef: { current: false }, availableSources: ["main", "live"],
    desiredEpochRef: { current: 105 }, pendingSeekEpochRef: { current: pending }, pendingSeekModeRef: {},
    ignorePauseUntilRef: { current: 0 },
    autoplayRef: { current: playing }, playbackRetryRef: { current: { attempts: 0, timer: 9 } },
    playbackTimeline: rows ? [{ start_epoch: 100, end_epoch: 110 }] : [], hasPlaybackMedia: true,
    clearSeekWatchdog: () => calls.push(["clearSeek"]),
    setHeroSeeking: (x) => calls.push(["seeking", x]), setNativeSegment: (x) => calls.push(["segment", x]),
    setOriginalScope: (x) => calls.push(["originalScope", x]), setTranscodeScope: (x) => calls.push(["transcodeScope", x]), setPlaybackError() {}, setPlaybackErrorStage() {}, setPlaybackNotice() {},
    requestPlaybackWindow: (x) => calls.push(["window", x]), windowAround: (x) => ({ start: x - 10, end: x + 10 }),
    setSource: (x) => calls.push(["source", x]), setManifestRetryToken: () => calls.push(["hlsRetry"]),
    setNativeSegmentRetryToken: () => calls.push(["mp4Retry"]),
    window: { clearTimeout: (x) => calls.push(["clearTimer", x]), setTimeout: (callback) => { calls.push(["retry"]); callback(); } },
  });
  vm.runInContext(handler, context);
  return { context, calls };
}
for (const playing of [true, false]) {
  for (const pending of [null, 107.25]) {
    const { context, calls } = fixture({ playing, pending });
    context.handleRecordingError({ code: 4032 });
    assert.equal(context.autoplayRef.current, playing);
    assert.equal(context.pendingSeekEpochRef.current, pending ?? 105);
    assert.equal(context.pendingSeekModeRef.current, "native-ready");
    assert.equal(calls.find(([name]) => name === "segment")[1].start_epoch, 100);
    assert.equal(calls.find(([name]) => name === "originalScope")[1], "gate:main:100:900");
    assert.ok(!calls.some(([name]) => name === "source" || name === "window"));
    assert.equal(context.playbackRetryRef.current.attempts, 0);
    const count = calls.length;
    context.handleRecordingError({ code: 4 });
    assert.equal(calls.length, count, "duplicate outgoing errors must not start another handoff");
  }
}
{
  const { context, calls } = fixture({ rows: false, pending: 125 });
  context.handleRecordingError({ code: 3 });
  assert.equal(context.pendingSeekModeRef.current, "window");
  assert.equal(calls.find(([name]) => name === "window")[1].start, 115);
}
for (const error of [{ code: 1001, category: 1 }, { code: 4, category: 1 }]) {
  const { context, calls } = fixture();
  context.playbackRetryRef.current.timer = null;
  context.handleRecordingError(error);
  assert.ok(calls.some(([name]) => name === "hlsRetry"));
  assert.ok(!calls.some(([name]) => ["originalScope", "transcodeScope", "source", "mp4Retry"].includes(name)));
  assert.equal(context.pendingSeekEpochRef.current, 105);
  assert.equal(context.pendingSeekModeRef.current, "window-ready");
  assert.equal(context.autoplayRef.current, true);
}
// Only an original-file decode failure may start the encoder. Its network
// failures retry the original-file player, and retained intent is unchanged.
for (const playing of [true, false]) {
  const { context, calls } = fixture({ original: true, playing });
  context.handleRecordingError({ code: 3 });
  assert.ok(calls.some(([name]) => name === "transcodeScope"));
  assert.ok(!calls.some(([name]) => name === "originalScope" || name === "source"));
  assert.equal(context.autoplayRef.current, playing);
  assert.equal(context.pendingSeekEpochRef.current, 105);
  const count = calls.length;
  context.handleRecordingError({ code: 3 });
  assert.equal(calls.length, count);
}
{
  const { context, calls } = fixture({ original: true });
  context.playbackRetryRef.current.timer = null;
  context.handleRecordingError({ code: 2 });
  assert.ok(calls.some(([name]) => name === "mp4Retry"));
  assert.ok(!calls.some(([name]) => name === "transcodeScope"));
}

// Browsers may report a missing MP4 as format error4. Check HTTP availability
// before codec escalation; ignore a response for a replaced source or camera.
const nativeErrorHandler = source.slice(source.indexOf("  async function handleNativeRecordingError("), source.indexOf("  function handleRecordingError("));
for (const result of [200, 404, 503, "offline"]) {
  for (const stale of [false, true]) {
    const calls = [];
    let src = "original.mp4";
    const video = { error: { code: 4 }, getAttribute: () => src };
    const context = vm.createContext({
      AbortController, videoRef: { current: video }, nativeScope: "gate", transport: "original",
      playbackTransportRef: { current: { scope: "gate", mode: "original" } },
      isRecordingCompatibilityError, handleRecordingError: (error) => calls.push(error),
      window: { setTimeout: () => 1, clearTimeout() {} },
      fetch: async (_url, options) => {
        assert.equal(options.headers.Range, "bytes=0-0");
        if (stale) src = "new.mp4";
        if (result === "offline") throw new Error("Network unavailable");
        return { ok: result === 200, status: result, body: { cancel: async () => {} } };
      },
    });
    vm.runInContext(nativeErrorHandler, context);
    await context.handleNativeRecordingError({ currentTarget: video });
    assert.equal(calls.length, stale ? 0 : 1);
    if (!stale) assert.equal(isRecordingCompatibilityError(calls[0]), result === 200);
  }
}

// Native HLS is Safari's. Chromium also answers canPlayType for HLS, but its
// built-in player cannot seek back across recording discontinuities, so it
// stays on Shaka. iOS browsers are WebKit whatever their brand.
const userAgents = {
  desktopChrome: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
  androidChrome: "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36",
  edge: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36 Edg/141.0.0.0",
  macSafari: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
  iphoneSafari: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
  iphoneChrome: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/141.0.0.0 Mobile/15E148 Safari/604.1",
};
for (const name of ["desktopChrome", "androidChrome", "edge"]) assert.equal(isChromiumBrowser({ userAgent: userAgents[name] }), true, name);
for (const name of ["macSafari", "iphoneSafari", "iphoneChrome"]) assert.equal(isChromiumBrowser({ userAgent: userAgents[name] }), false, name);
assert.equal(isChromiumBrowser({ userAgent: "", userAgentData: { brands: [{ brand: "Chromium", version: "141" }] } }), true, "client hints identify Chromium without a UA string");
{
  const previousDocument = globalThis.document;
  globalThis.document = { createElement: () => ({ canPlayType: (type) => (type === "application/vnd.apple.mpegurl" ? "maybe" : "") }) };
  try {
    assert.equal(supportsNativeRecordingHls({ userAgent: userAgents.desktopChrome }), false, "Chromium answering canPlayType still uses Shaka");
    assert.equal(supportsNativeRecordingHls({ userAgent: userAgents.androidChrome }), false);
    assert.equal(supportsNativeRecordingHls({ userAgent: userAgents.macSafari }), true, "Safari keeps native HLS");
    assert.equal(supportsNativeRecordingHls({ userAgent: userAgents.iphoneChrome }), true, "iOS Chrome is WebKit and keeps native HLS");
    globalThis.document = { createElement: () => ({ canPlayType: () => "" }) };
    assert.equal(supportsNativeRecordingHls({ userAgent: "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0" }), false, "no native HLS without canPlayType");
  } finally {
    if (previousDocument === undefined) delete globalThis.document; else globalThis.document = previousDocument;
  }
}

// A forced transport (?transport=hls|original) wins over the automatic policy,
// is remembered per browser, and `auto` clears it. A playback failure still
// falls back to original files, and codec failure still transcodes.
{
  const storage = new Map();
  const win = (search) => ({ location: { search }, localStorage: { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: (k) => storage.delete(k) } });
  assert.equal(recordingTransportOverride(win("")), null);
  assert.equal(recordingTransportOverride(win("?camera=gate&transport=hls")), "hls");
  assert.equal(storage.get(RECORDING_TRANSPORT_STORAGE_KEY), "hls");
  assert.equal(recordingTransportOverride(win("?camera=gate")), "hls", "the choice persists without the URL parameter");
  assert.equal(recordingTransportOverride(win("?transport=bogus")), "hls", "unknown values do not change it");
  assert.equal(recordingTransportOverride(win("?transport=auto")), null);
  assert.equal(storage.has(RECORDING_TRANSPORT_STORAGE_KEY), false, "auto clears the stored choice");
  const blocked = { location: { search: "?transport=original" }, get localStorage() { throw new Error("blocked"); } };
  assert.equal(recordingTransportOverride(blocked), "original", "the URL still applies without storage");
  assert.equal(recordingTransportOverride(null), null);
  assert.equal(recordingPlaybackTransport({ nativeHls: true, rate: 4, override: "hls" }), "hls");
  assert.equal(recordingPlaybackTransport({ nativeHls: true, rate: 1, override: "original" }), "original");
  assert.equal(recordingPlaybackTransport({ nativeHls: true, rate: 1, override: "hls", preferOriginal: true }), "original", "a failure still falls back");
  assert.equal(recordingPlaybackTransport({ nativeHls: true, rate: 1, override: "hls", incompatible: true }), "transcode");
}

// HLS is the default; fast native playback copies original MP4, and only a
// format/decode failure opts into original files first. Network errors never encode.
for (const nativeHls of [true, false]) {
  for (const rate of [.5, 1, 2, 4]) {
    assert.equal(recordingPlaybackTransport({ nativeHls, rate }), nativeHls && rate > 2 ? "original" : "hls");
    assert.equal(recordingPlaybackTransport({ nativeHls, rate, preferOriginal: true }), "original");
    assert.equal(recordingPlaybackTransport({ nativeHls, rate, incompatible: true, preferOriginal: true }), "transcode");
  }
}

// Changing speed changes transport at the retained wall-clock position without
// changing play/pause intent. This also covers an in-flight seek and cold index.
const switchHandler = source.slice(source.indexOf("  function switchRecordingTransport("), source.indexOf("  useEffect(switchRecordingTransport,"));
for (const [transport, requestedTransport] of [["hls", "original"], ["original", "hls"], ["original", "transcode"], ["hls", "transcode"]]) {
  for (const playing of [false, true]) {
    for (const pending of [null, 107.25]) {
      for (const rows of [[], [{ start_epoch: 100, end_epoch: 110 }]]) {
        const calls = [];
        const context = vm.createContext({
          Number, transport, requestedTransport, nativeScope: "gate", playbackTransport: { scope: "gate", mode: transport },
          autoplayRef: { current: playing }, desiredEpochRef: { current: 105 }, pendingSeekEpochRef: { current: pending },
          pendingSeekModeRef: {}, playbackTimeline: rows, recordingSegmentAt, clearSeekWatchdog() {},
          playbackRetryRef: { current: { attempts: 2, timer: 5 } },
          window: { clearTimeout() {} }, setHeroSeeking() {}, setNativeSegment() {},
          setPlaybackTransport: (value) => calls.push(["transport", value]),
          requestPlaybackWindow: (value) => calls.push(["window", value]), windowAround: (epoch) => ({ start: epoch - 10 }),
        });
        vm.runInContext(switchHandler, context);
        context.switchRecordingTransport();
        assert.equal(context.pendingSeekEpochRef.current, pending ?? 105);
        assert.equal(context.autoplayRef.current, playing);
        assert.equal(calls[0][1].mode, requestedTransport);
        assert.equal(context.playbackRetryRef.current.attempts, 0);
        assert.equal(context.pendingSeekModeRef.current, !rows.length ? "window" : requestedTransport === "hls" ? "window-ready" : "native-ready");
        assert.equal(calls.some(([name]) => name === "window"), !rows.length);
      }
    }
  }
}
// A newly mounted HLS element for the old window cannot consume an in-flight
// seek to another window when returning from fast original playback.
const readyHandler = source.slice(source.indexOf("  function handleRecordingReady("), source.indexOf("  function handleRecordingTimeUpdate("));
for (const outcome of ["zero", "landed", "corrected", "user-paused", "unmute-paused", "muted", "missed", "replaced"]) {
  const target = outcome === "zero" ? 0 : 5;
  const manifestUrl = "day.m3u8";
  let muted = true;
  const video = {
    currentTime: 0, readyState: 1, paused: true, seeking: true,
    src: manifestUrl, getAttribute() { return this.src; },
    get muted() { return muted; },
    set muted(value) {
      muted = value;
      if (!value && outcome === "unmute-paused") this.paused = true;
    },
  };
  const writes = [];
  const notices = [];
  const plays = [];
  const visible = [];
  const context = vm.createContext({
    nativeHls: true, videoRef: { current: video }, useSegmentPlayback: false, manifestUrl, nativePlaylistStartRef: {}, nativePlaylistStart, nativePlaylistStartStep,
    transport: "hls", requestedTransport: "hls", originalFallbackRef: {}, transcodeFallbackRef: {},
    nativeScope: "gate", playbackRetryRef: { current: { attempts: 0 } },
    playbackRate: 1, normalizedTimelinePlaybackRate: (rate) => rate,
    pendingSeekEpochRef: { current: 1000 + target }, pendingSeekModeRef: { current: "window" }, desiredEpochRef: { current: 1000 + target },
    loadedPlaybackWindow: { start: 1000, end: 1900 }, snapToRecording: (epoch) => epoch,
    epochToPlaybackMediaTime: () => target, mediaTimeToEpoch: (time) => 1000 + time,
    videoReachedSeekTarget, recordingSeekToleranceSeconds,
    seekVideoToTime(_video, time, options) { writes.push([time, options.allowFastSeek]); },
    scheduleSeekWatchdog() { throw new Error("playlist start must not schedule a startup seek retry"); },
    setPlayhead() {}, setPlaybackNotice: (notice) => notices.push(notice), setHeroSeeking() {}, setPlaybackError() {}, setPlaybackErrorStage() {},
    setVisibleNativePlaylist: (src) => visible.push(src), heroMuted: outcome === "muted",
    autoplayRef: { current: true }, requestRecordingPlay: (video) => plays.push(video),
  });
  vm.runInContext(readyHandler, context);
  context.handleRecordingReady(null, video);
  assert.equal(context.pendingSeekEpochRef.current, 1000 + target, "metadata alone cannot confirm a native playlist start");
  assert.equal(context.pendingSeekModeRef.current, "playlist-start");
  assert.deepEqual(writes, [], "startup must not set currentTime");
  assert.deepEqual(visible, [], "metadata alone must not reveal the playing element");
  assert.equal(video.muted, true, "metadata alone must not restore audio");
  assert.deepEqual(plays, [video], "start playback so the native player can present frames");
  const sample = (type = "timeupdate") => context.checkNativePlaylistStart({ type, currentTarget: video });
  video.readyState = 3;
  video.seeking = false;
  sample();
  assert.deepEqual(writes, [], "a paused position must not trigger a correction");
  if (target !== 0) assert.match(notices.at(-1), /Play to finish positioning/);
  if (outcome === "replaced") video.src = "another.m3u8";
  if (outcome === "landed" || outcome === "zero" || outcome === "muted") {
    video.currentTime = target;
    sample();
    assert.deepEqual(writes, []);
  } else {
    video.paused = false;
    sample();
    video.currentTime = 0.2;
    sample("seeked");
    assert.deepEqual(writes, [], "an off-target seeked event is not proof of playback progress");
    sample();
    video.currentTime = 0.4;
    sample();
    if (outcome === "replaced") {
      assert.deepEqual(writes, [], "outgoing media cannot correct the replacement source");
      continue;
    }
    assert.deepEqual(writes, [[5, false]], "wrong-position playback can issue exactly one correction");
    assert.deepEqual(visible, [], "keep the lead-in covered while the correction settles");
    assert.equal(video.muted, true, "keep the lead-in muted while the correction settles");
    if (outcome === "corrected" || outcome === "user-paused" || outcome === "unmute-paused") {
      video.currentTime = 5;
      video.paused = outcome !== "unmute-paused";
      context.autoplayRef.current = outcome !== "user-paused";
      sample();
      assert.equal(plays.length, outcome === "user-paused" ? 1 : 2, "resume a paused startup only when the user still intends to play");
    } else {
      video.currentTime = 0.6;
      sample();
      video.currentTime = 0.8;
      sample();
      assert.deepEqual(writes, [[5, false]]);
      assert.match(notices.at(-1), /different recording time/);
    }
  }
  assert.equal(context.pendingSeekEpochRef.current, null);
  assert.equal(context.pendingSeekModeRef.current, null);
  assert.equal(context.desiredEpochRef.current, 1000 + video.currentTime);
  assert.deepEqual(visible, [manifestUrl]);
  assert.equal(video.muted, outcome === "muted", "restore the user's mute setting when startup settles");
}
{
  const video = { playbackRate: 1 };
  const context = vm.createContext({
    Number, videoRef: { current: video }, useSegmentPlayback: false, transport: "hls", requestedTransport: "hls",
    originalFallbackRef: {}, transcodeFallbackRef: {}, nativeScope: "gate", playbackRate: 2, normalizedTimelinePlaybackRate: (rate) => rate,
    playbackRetryRef: { current: { attempts: 0 } }, pendingSeekEpochRef: { current: 2005 },
    desiredEpochRef: { current: 2005 }, snapToRecording: (value) => value,
    loadedPlaybackWindow: { start: 1000, end: 1900 },
    playbackTimeline: [{ start_epoch: 1000, end_epoch: 1010 }], playbackRowsCoverEpoch: () => false,
    epochToPlaybackMediaTime: () => { throw new Error("Old window must not clamp pending seek"); },
  });
  vm.runInContext(readyHandler, context);
  context.handleRecordingReady(null, video);
  assert.equal(context.pendingSeekEpochRef.current, 2005);
  assert.equal(context.desiredEpochRef.current, 2005);
}

// Availability merges small gaps between files. A seek inside such a gap in
// the loaded window must snap to media and release subsequent playhead updates.
{
  const video = { playbackRate: 1, currentTime: 0, paused: true };
  const playheads = [];
  const plays = [];
  const context = vm.createContext({
    Number, Math, performance, videoReachedSeekTarget, recordingSeekToleranceSeconds, nativeHls: false, videoRef: { current: video }, useSegmentPlayback: false,
    clipPreviewReachedEnd, clipPreviewEndRef: { current: null },
    transport: "hls", requestedTransport: "hls", originalFallbackRef: {}, transcodeFallbackRef: {}, nativeScope: "gate",
    playbackRate: 1, normalizedTimelinePlaybackRate: (rate) => rate,
    playbackRetryRef: { current: { attempts: 0 } }, pendingSeekEpochRef: { current: 1005.1 },
    pendingSeekModeRef: { current: "window" }, desiredEpochRef: { current: 1005.1 },
    loadedPlaybackWindow: { start: 1000, end: 1900 },
    playbackTimeline: [
      { start_epoch: 1000, end_epoch: 1005, media_start: 0, media_end: 5 },
      { start_epoch: 1005.2, end_epoch: 1010, media_start: 5, media_end: 9.8 },
    ],
    playbackRowsCoverEpoch, snapToRecording: (value) => value,
    autoplayRef: { current: true }, ignorePauseUntilRef: {}, ignorePauseAfterSeekMs: () => 900,
    shouldResumePlaybackAfterSeek: ({ autoplay }) => autoplay,
    requestRecordingPlay: (element) => plays.push(element),
    seekVideoToTime,
    setPlayhead: (epoch) => playheads.push(epoch), setPlaybackNotice() {}, setPlaybackError() {},
    setPlaybackErrorStage() {}, setHeroSeeking() {}, clearSeekWatchdog() {}, scheduleSeekWatchdog() {},
  });
  const mappings = source.slice(source.indexOf("  function mediaTimeToEpoch("), source.indexOf("  function windowAround("));
  const completion = source.slice(source.indexOf("  function completePendingRecordingSeek("), source.indexOf("  function completePendingNativeSeek("));
  const timeUpdate = source.slice(source.indexOf("  function handleRecordingTimeUpdate("), source.indexOf("  function handleRecordingSeeked("));
  vm.runInContext(mappings + readyHandler + completion + timeUpdate, context);
  context.handleRecordingReady(null, video);
  assert.equal(context.pendingSeekModeRef.current, "window-ready", "a gap in the loaded window must not leave readiness waiting forever");
  assert.equal(video.currentTime, 5, "seek to the next playable segment boundary");
  video.seeking = true;
  context.completePendingRecordingSeek(video);
  assert.equal(context.pendingSeekModeRef.current, "window-ready", "watchdog must not declare a still-seeking native video ready");
  video.seeking = false;
  video.currentTime = 0;
  context.completePendingRecordingSeek(video);
  assert.equal(context.pendingSeekModeRef.current, "window-ready", "a late seeked event at the old position must not acknowledge the new seek");
  assert.equal(plays.length, 0, "do not resume the wrong footage");
  video.currentTime = 5;
  context.completePendingRecordingSeek(video);
  assert.equal(context.pendingSeekEpochRef.current, null);
  assert.equal(context.pendingSeekModeRef.current, null);
  assert.equal(context.desiredEpochRef.current, 1005.2);
  assert.equal(plays.length, 1, "preserve the scrub's playback intent");
  video.currentTime = 6;
  context.handleRecordingTimeUpdate({ currentTarget: video });
  assert.equal(playheads.at(-1), 1006.2, "playhead updates must resume after the gap seek");
}

// Growing playlist: the player appends recordings itself, so the page extends
// its rows in place (same revision, so the same src) as playback nears the end.
{
  const loaded = [
    { start_epoch: 1000, duration_seconds: 10 },
    { start_epoch: 1010, duration_seconds: 10 },
  ];
  const clock = (rows) => rows.map((row, index) => ({
    ...row, end_epoch: row.start_epoch + 10, media_start: index * 10, media_end: index * 10 + 10,
  }));
  const run = async ({ served, detail = {}, mediaTime }) => {
    const video = { currentTime: mediaTime };
    const requests = [];
    const reloads = [];
    let current = { scope: "gate", revision: 4, start: 900, end: 1800, rows: loaded, growing: true, ...detail };
    const context = vm.createContext({
      Number, Math, performance: { now: () => 10_000 }, videoRef: { current: video }, useSegmentPlayback: false,
      transport: "hls", requestedTransport: "hls", originalFallbackRef: {}, transcodeFallbackRef: {}, nativeScope: "gate",
      pendingSeekEpochRef: { current: null }, pendingSeekModeRef: { current: null }, desiredEpochRef: { current: null },
      clipPreviewReachedEnd, clipPreviewEndRef: { current: null },
      loadedPlaybackWindow: current, playbackTimeline: clock(current.rows),
      playbackDetailRef: { get current() { return current; } }, growingRowsRef: { current: { at: 0, inFlight: false } },
      activeCameraId: "gate", source: "main", extendedPlaybackRows,
      recordingWindowUrl: (...args) => args.join("/"),
      fetch: (url) => { requests.push(url); return Promise.resolve({ ok: true, json: async () => ({ recordings: served }) }); },
      setPlaybackDetail: (update) => { current = update(current); },
      requestPlaybackWindow: (window) => reloads.push(window),
      setPlayhead() {},
    });
    const mappings = source.slice(source.indexOf("  function mediaTimeToEpoch("), source.indexOf("  function windowAround("));
    const timeUpdate = source.slice(source.indexOf("  function handleRecordingTimeUpdate("), source.indexOf("  function handleRecordingSeeked("));
    vm.runInContext(mappings + timeUpdate, context);
    context.handleRecordingTimeUpdate({ currentTarget: video });
    await new Promise((resolve) => setTimeout(resolve, 0));
    return { requests, reloads, current };
  };
  const longer = [...loaded, { start_epoch: 1020, duration_seconds: 10 }];
  const early = await run({ served: longer, mediaTime: 5 });
  assert.equal(early.requests.length, 0, "no re-read while known rows are still ahead");
  const finished = await run({ served: longer, mediaTime: 19, detail: { growing: false } });
  assert.equal(finished.requests.length, 0, "a finished playlist is never re-read");
  const extended = await run({ served: longer, mediaTime: 18 });
  assert.deepEqual(extended.requests, ["gate/900/1800/main"]);
  assert.equal(extended.current.rows.length, 3, "new rows extend the loaded window");
  assert.equal(extended.current.revision, 4, "same load: the playlist URL must not change");
  assert.equal(extended.reloads.length, 0);
  const changed = await run({ served: [loaded[0], { start_epoch: 1010, duration_seconds: 9 }, longer[2]], mediaTime: 18 });
  assert.equal(changed.current.rows.length, 2);
  assert.equal(JSON.stringify(changed.reloads), JSON.stringify([{ start: 900, end: 1800 }]), "changed earlier rows reload the window once");
}

// Subsequent scrubs within the current native HLS playlist must also bypass
// Safari fastSeek, not just the initial metadata/ready seek.
{
  const video = { currentTime: 0, readyState: 4, paused: false, pause() {}, fastSeek() { throw new Error("Repeated native HLS scrub used fastSeek"); } };
  const context = vm.createContext({
    frameStepSeekRef: { current: false }, frameStep: { leave() {} },
    Number, nativeHls: true, useSegmentPlayback: false, isAllCameras: false, activeCameraId: "gate",
    timelineView: { startEpoch: 1000, endEpoch: 1900 }, loadedPlaybackWindow: { start: 1000, end: 1900 },
    playbackTimeline: [{ start_epoch: 1000, end_epoch: 1010 }], playbackRowsCoverEpoch,
    snapToRecording: (time) => time, windowAround: () => ({ start: 1000, end: 1900 }),
    videoRef: { current: video }, autoplayRef: {}, pendingSeekEpochRef: {}, pendingSeekModeRef: {}, desiredEpochRef: {},
    playbackRequestRef: { current: 0 }, epochToPlaybackMediaTime: (epoch) => epoch - 1000, seekVideoToTime,
    requestRecordingPlay() {},
    setHeroSeeking() {}, setFollowTarget() {}, setPlaybackError() {}, setPlaybackErrorStage() {}, setPlayhead() {},
    setPlaybackWindow() {}, setPlaybackNotice() {}, scheduleSeekWatchdog() {}, clearSeekWatchdog() {},
  });
  const playAt = source.slice(source.indexOf("  function playAt("), source.indexOf("  function selectPlaybackCamera("));
  vm.runInContext(playAt, context);
  for (const target of [1002, 1008, 1004]) {
    context.playAt(target, true);
    assert.equal(video.currentTime, target - 1000);
    assert.equal(context.pendingSeekModeRef.current, "local");
    assert.equal(context.pendingSeekEpochRef.current, target);
  }
  const windows = [];
  context.requestPlaybackWindow = (window) => windows.push(window);
  context.pendingSeekModeRef.current = "playlist-start";
  context.playAt(1007, true);
  assert.equal(video.currentTime, 4, "a scrub during startup must not write to the loading playlist");
  assert.equal(context.pendingSeekEpochRef.current, 1007);
  assert.equal(windows.length, 1, "load a playlist at the new timestamp instead");
}

// iOS only applies a scrub after pause(), and only the play() in that same
// gesture is allowed to resume. A write during an in-flight seek stays queued.
{
  const order = [];
  let currentTime = 4;
  const video = {
    paused: false,
    seeking: false,
    ended: false,
    readyState: 4,
    pause() { order.push("pause"); this.paused = true; },
    get currentTime() { return currentTime; },
    set currentTime(value) { order.push(["seek", value]); currentTime = value; },
    fastSeek() { throw new Error("Native HLS scrub used fastSeek"); },
  };
  const context = vm.createContext({
    frameStepSeekRef: { current: false }, frameStep: { leave() {} },
    Number, nativeHls: true, useSegmentPlayback: false, isAllCameras: false, activeCameraId: "gate",
    timelineView: { startEpoch: 1000, endEpoch: 1900 }, loadedPlaybackWindow: { start: 1000, end: 1900 },
    playbackTimeline: [{ start_epoch: 1000, end_epoch: 1010 }], playbackRowsCoverEpoch,
    snapToRecording: (time) => time, windowAround: () => ({ start: 1000, end: 1900 }),
    videoRef: { current: video }, autoplayRef: {}, pendingSeekEpochRef: {}, pendingSeekModeRef: {}, desiredEpochRef: {},
    playbackRequestRef: { current: 0 }, epochToPlaybackMediaTime: (epoch) => epoch - 1000, seekVideoToTime,
    requestRecordingPlay: () => order.push("play"),
    setHeroSeeking() {}, setFollowTarget() {}, setPlaybackError() {}, setPlaybackErrorStage() {}, setPlayhead() {},
    setPlaybackWindow() {}, setPlaybackNotice() {}, scheduleSeekWatchdog() {}, clearSeekWatchdog() {},
  });
  const playAt = source.slice(source.indexOf("  function playAt("), source.indexOf("  function selectPlaybackCamera("));
  vm.runInContext(playAt, context);
  context.playAt(1006, true);
  assert.deepEqual(order, ["pause", ["seek", 6], "play"], "a scrub pauses, seeks, then plays in the gesture");
  order.length = 0;
  video.seeking = true;
  video.paused = false;
  currentTime = 6;
  context.playAt(1008, true);
  assert.deepEqual(order, ["pause", "play"], "a currentTime write during an in-flight seek must be queued");
  assert.equal(currentTime, 6);
  assert.equal(context.pendingSeekEpochRef.current, 1008);
}

// iPhone Timeline playback uses original MP4 segments. A scrub inside the
// current file must pause, seek, and play on that element.
{
  const order = [];
  let currentTime = 1;
  const video = {
    paused: false, seeking: false, readyState: 4,
    pause() { order.push("pause"); this.paused = true; },
    get currentTime() { return currentTime; },
    set currentTime(value) { order.push(["seek", value]); currentTime = value; },
  };
  const segment = { start_epoch: 100, end_epoch: 110 };
  const context = vm.createContext({
    frameStepSeekRef: { current: false }, frameStep: { leave() {} },
    Number, useSegmentPlayback: true, isAllCameras: false, activeCameraId: "gate",
    timelineView: { startEpoch: 0, endEpoch: 1000 },
    loadedPlaybackWindow: { start: 0, end: 900 },
    playbackTimeline: [segment], nativeSegment: segment, prefetchedNativeWindow: null,
    snapToRecording: (value) => value, windowAround: () => ({ start: 0, end: 900 }),
    recordingSegmentAt, recordingSegmentLocalTime, playbackRowsCoverEpoch, seekVideoToTime,
    videoRef: { current: video }, autoplayRef: { current: false },
    pendingSeekEpochRef: {}, pendingSeekModeRef: {}, desiredEpochRef: {}, playbackRequestRef: { current: 1 },
    requestRecordingPlay: () => order.push("play"), scheduleNativeSeekWatchdog() {}, clearSeekWatchdog() {},
    setHeroSeeking() {}, setHeroPlaying() {}, setFollowTarget() {}, setPlaybackError() {}, setPlaybackErrorStage() {},
    setPlayhead() {}, setPlaybackWindow() {}, setPlaybackNotice() {}, setPlaybackDetail() {}, setNativeSegment() {},
  });
  vm.runInContext(source.slice(source.indexOf("  function playAt("), source.indexOf("  function selectPlaybackCamera(")), context);
  context.playAt(104, true);
  assert.deepEqual(order, ["pause", ["seek", 4], "play"]);
  assert.equal(context.pendingSeekModeRef.current, "native-local");
}

{
  const writes = [];
  const plays = [];
  const video = {
    playbackRate: 1, readyState: 1, seeking: true, paused: true, getAttribute: () => "day.m3u8",
    get currentTime() { return 0; },
    set currentTime(value) { writes.push(value); },
    fastSeek() { throw new Error("in-flight native seek must not be replaced"); },
  };
  const context = vm.createContext({
    Number, Math, videoRef: { current: video }, useSegmentPlayback: false, transport: "hls", requestedTransport: "hls",
    nativePlaylistStartRef: {}, nativePlaylistStart, nativePlaylistStartStep, manifestUrl: "day.m3u8",
    originalFallbackRef: {}, transcodeFallbackRef: {}, nativeScope: "gate", nativeHls: true, playbackRate: 1,
    normalizedTimelinePlaybackRate: (rate) => rate, playbackRetryRef: { current: { attempts: 0 } },
    pendingSeekEpochRef: { current: 1005 }, pendingSeekModeRef: { current: "window" }, desiredEpochRef: { current: 1005 },
    snapToRecording: (value) => value, loadedPlaybackWindow: { start: 1000, end: 1900 },
    epochToPlaybackMediaTime: () => 5, seekVideoToTime, scheduleSeekWatchdog() {},
    setPlayhead() {}, setPlaybackNotice() {}, setPlaybackError() {}, setPlaybackErrorStage() {},
    setHeroSeeking() {}, autoplayRef: { current: true }, requestRecordingPlay: () => plays.push("play"),
  });
  vm.runInContext(readyHandler, context);
  context.handleRecordingReady(null, video);
  assert.deepEqual(writes, [], "ready during EXT-X-START must not stack another currentTime seek");
  assert.deepEqual(plays, ["play"]);
  assert.equal(context.pendingSeekModeRef.current, "playlist-start");
}

{
  const writes = [];
  const plays = [];
  let currentTime = 1;
  const video = {
    paused: true, seeking: false,
    get currentTime() { return currentTime; },
    set currentTime(value) { writes.push(value); currentTime = value; },
  };
  const context = vm.createContext({
    Number, Math, performance, videoRef: { current: video }, nativeHls: true,
    pendingSeekEpochRef: { current: 1008 }, pendingSeekModeRef: { current: "local" }, desiredEpochRef: { current: 1008 },
    autoplayRef: { current: true }, ignorePauseUntilRef: { current: 0 },
    epochToPlaybackMediaTime: () => 8, mediaTimeToEpoch: (value) => 1000 + value,
    recordingSeekToleranceSeconds: () => 0.35, videoReachedSeekTarget, seekVideoToTime,
    shouldResumePlaybackAfterSeek: ({ autoplay }) => autoplay,
    requestRecordingPlay: () => plays.push("play"),
    scheduleSeekWatchdog: () => writes.push("watch"),
    clearSeekWatchdog() {}, setPlayhead() {}, setPlaybackNotice() {}, setHeroSeeking() {}, ignorePauseAfterSeekMs: () => 0,
  });
  const completion = source.slice(source.indexOf("  function completePendingRecordingSeek("), source.indexOf("  function completePendingNativeSeek("));
  const seeked = source.slice(source.indexOf("  function handleRecordingSeeked("), source.indexOf("  function handleNativeSegmentSeeked("));
  vm.runInContext(completion + seeked, context);
  context.handleRecordingSeeked({ currentTarget: video });
  assert.deepEqual(writes, [8, "watch"], "a seeked event at the old time applies the queued scrub");
  assert.equal(plays.length, 0);
  assert.equal(context.pendingSeekEpochRef.current, 1008);
  currentTime = 8;
  video.seeking = true;
  context.handleRecordingSeeked({ currentTarget: video });
  assert.equal(context.pendingSeekEpochRef.current, null, "seeked at the target resumes even if seeking is still true");
  assert.deepEqual(plays, ["play"]);
}

// A fresh camera/day starts with its requested default rather than carrying a
// previous camera's codec fallback or transport, including initial ?speed=4.
for (const requestedTransport of ["hls", "original"]) {
  const calls = [];
  const context = vm.createContext({
    transport: requestedTransport, requestedTransport, nativeScope: "new-camera",
    playbackTransport: { scope: "old-camera", mode: "transcode" },
    setPlaybackTransport: (value) => calls.push(value),
  });
  vm.runInContext(switchHandler, context);
  context.switchRecordingTransport();
  assert.equal(calls[0].mode, requestedTransport);
  assert.equal(calls[0].scope, "new-camera");
}

// Original fast-play URLs cannot accidentally invoke the mobile encoder.
const urls = readFileSync(new URL("../src/shared/mediaUrls.js", import.meta.url), "utf8");
const segmentUrlFunction = urls.slice(urls.indexOf("export function recordingSegmentUrl("), urls.indexOf("export function recordingGridDayUrl(")) .replaceAll("export ", "");
const urlContext = vm.createContext({ URLSearchParams, appUrl: (value) => `/survng${value}` });
vm.runInContext(segmentUrlFunction, urlContext);
const clipName = "20261227-204512.485000+0000-approximate-" + "a".repeat(32) + "-000000000.mp4";
const clipUrl = new URL(urlContext.recordingSegmentUrl("gate", 107.0004, "live", false, clipName), "http://nvr.test");
assert.equal(clipUrl.searchParams.get("approximate"), clipName);
assert.equal(clipUrl.searchParams.get("source"), "live");
for (const transcode of [false, true]) {
  const url = new URL(urlContext.recordingSegmentUrl("gate", 107.25, "main", transcode), "http://nvr.test");
  assert.equal(url.searchParams.has("approximate"), false);
  assert.equal(url.pathname, "/survng/api/cameras/gate/recordings/segment.mp4");
  assert.equal(url.searchParams.get("mobile"), String(transcode));
  assert.equal(Number(url.searchParams.get("epoch")), 107.25);
  // Millisecond rounding can move a measured cut into the previous file.
  for (const epoch of [107.0004, 1735689600.8004003]) {
    const precise = new URL(urlContext.recordingSegmentUrl("gate", epoch, "main", transcode), "http://nvr.test");
    assert.equal(Number(precise.searchParams.get("epoch")), epoch);
  }
}

// Timers from an outgoing HLS source cannot seek a replacement video or finish
// its pending MP4 seek, including a second watchdog tick already queued.
const watchdog = source.slice(source.indexOf("  function scheduleSeekWatchdog("), source.indexOf("  function completePendingRecordingSeek("));
for (const secondTick of [false, true]) {
  for (const recycle of [false, true]) {
    const timers = [];
    let src = "day.m3u8?reload=0";
    const video = { currentTime: 0, getAttribute: () => src };
    const context = vm.createContext({
      Number, videoRef: { current: video }, seekWatchdogRef: {}, clearSeekWatchdog() {},
      recordingSeekToleranceSeconds: () => .35, seekWatchdogDelayMs: () => 3000,
      pendingSeekEpochRef: { current: 125 }, pendingSeekModeRef: { current: "window-ready" },
      videoReachedSeekTarget: () => false, prefersJpegScrubPreview: () => true,
      completePendingRecordingSeek: () => { throw new Error("Stale HLS timer completed seek"); },
      window: { setTimeout: (fn) => { timers.push(fn); return timers.length; } },
    });
    vm.runInContext(watchdog, context);
    context.scheduleSeekWatchdog(video, 25);
    if (secondTick) timers.shift()();
    const timeBefore = video.currentTime;
    if (recycle) src = "day.m3u8?reload=1";
    else context.videoRef.current = { currentTime: 0 };
    timers.shift()();
    assert.equal(video.currentTime, timeBefore);
    assert.equal(timers.length, 0);
  }
}

console.log("HLS default, codec fallback, retained playback intent, and network retry tests passed");
