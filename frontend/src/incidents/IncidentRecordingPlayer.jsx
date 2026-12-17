import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Pause, Play, SkipBack, SkipForward, Volume2, VolumeX, X } from "lucide-react";
import {
  isRecordingCompatibilityError,
  playbackMediaTimeForEpoch,
  recordingPlaybackTransport,
  recordingPlayableEpoch,
  recordingTransportOverride,
  recordingSegmentAt,
  recordingSegmentEpoch,
  recordingSegmentForTransport,
  recordingSegmentLocalTime,
  recordingSegmentVideoEnd,
  recordingEpochAfterSegment,
  seekVideoToTime,
  supportsNativeRecordingHls,
} from "../recordingPlayback.mjs";
import { fetch } from "../shared/api.js";
import { preferredStreamSource } from "../shared/cameras.js";
import { formatTimeOnly } from "../shared/format.js";
import { recordingDayHlsUrl, recordingSegmentUrl, recordingWindowUrl } from "../shared/mediaUrls.js";
import { FisheyeView } from "../shared/FisheyeView.jsx";
import { MediaZoom } from "../shared/MediaZoom.jsx";
import { NativeRecordingVideo } from "../shared/NativeRecordingVideo.jsx";
import { RecordingHlsVideo } from "../shared/RecordingHlsVideo.jsx";
import { DebugDetectionOverlay, StoredTrackVideoOverlay } from "../shared/evidence.jsx";
import { storedObjectTracks } from "../objectTrackReplay.mjs";

const WINDOW_SECONDS = 15 * 60;

export function incidentRecordingBounds(event) {
  if (!event?.camera_id) return null;
  const sceneStart = Number(event.scene_clip_window?.start);
  const sceneEnd = Number(event.scene_clip_window?.end);
  if (Number.isFinite(sceneStart) && Number.isFinite(sceneEnd) && sceneEnd > sceneStart) {
    return { cameraId: event.camera_id, startEpoch: sceneStart, endEpoch: sceneEnd };
  }
  const startAt = Date.parse(event.start_at);
  const startEpoch = Number.isFinite(Number(event.start_epoch))
    ? Number(event.start_epoch)
    : (Number.isFinite(startAt) ? startAt / 1000 : null);
  const endAt = Date.parse(event.end_at);
  const endEpoch = Number.isFinite(Number(event.last_epoch))
    ? Number(event.last_epoch)
    : Number.isFinite(Number(event.end_epoch))
      ? Number(event.end_epoch)
      : (Number.isFinite(endAt) ? endAt / 1000 : null);
  if (Number.isFinite(startEpoch)) {
    const end = Number.isFinite(endEpoch) && endEpoch > startEpoch ? endEpoch : startEpoch + 1;
    return { cameraId: event.camera_id, startEpoch, endEpoch: end };
  }
  const created = Date.parse(event.created_at);
  if (!Number.isFinite(created)) return null;
  return { cameraId: event.camera_id, startEpoch: created / 1000, endEpoch: created / 1000 + 1 };
}

function playbackWindowForEpoch(epoch) {
  const start = Math.floor(Math.max(0, epoch) / WINDOW_SECONDS) * WINDOW_SECONDS;
  return { start, end: start + WINDOW_SECONDS };
}

// Match the timeline playlist clock: media time is concatenated segment duration.
function withMediaTimeline(rows) {
  let mediaOffset = 0;
  return (rows || [])
    .map((item) => ({
      ...item,
      start_epoch: Number(item.start_epoch),
      end_epoch: Number(item.end_epoch),
    }))
    .filter((item) => Number.isFinite(item.start_epoch) && Number.isFinite(item.end_epoch) && item.end_epoch > item.start_epoch)
    .sort((left, right) => left.start_epoch - right.start_epoch)
    .map((item) => {
      const duration = Math.max(0.01, Number(item.duration_seconds) || item.end_epoch - item.start_epoch);
      const result = { ...item, media_start: mediaOffset, media_end: mediaOffset + duration };
      mediaOffset += duration;
      return result;
    });
}

function rowsOverlapping(rows, startEpoch, endEpoch) {
  return rows.filter((row) => row.end_epoch > startEpoch && row.start_epoch < endEpoch);
}

function epochForMediaTime(rows, mediaTime) {
  if (!Number.isFinite(mediaTime)) return null;
  const clip = rows.find((item) => item.media_start <= mediaTime && mediaTime < item.media_end) || rows[rows.length - 1];
  if (!clip) return null;
  const offset = Math.max(0, Math.min(clip.end_epoch - clip.start_epoch, mediaTime - clip.media_start));
  return clip.start_epoch + offset;
}

function overlayClock(rows, mediaTime, segment) {
  if (segment) return { windowStartEpoch: segment.start_epoch, mediaStartTime: segment.video_lead_seconds || 0 };
  const clip = rows.find((item) => item.media_start <= mediaTime && mediaTime < item.media_end) || rows[0];
  if (!clip) return { windowStartEpoch: null, mediaStartTime: null };
  return { windowStartEpoch: clip.start_epoch - clip.media_start, mediaStartTime: 0 };
}

export function IncidentRecordingPlayer({
  cameraId,
  startEpoch,
  endEpoch,
  source,
  autoPlay = true,
  analysisMode = "clean",
  depthLayer = "both",
  trackingEvent = null,
  timeZone,
  confidence = 0.35,
  onAnalysisStats,
  onEnded,
  onClose,
  // Optional: open at this moment inside [startEpoch, endEpoch] instead of
  // its start, and report the playhead so a caller can follow it.
  initialEpoch = null,
  onPlayhead = null,
  onVideoFrame = null,
  // Optional: told once when this window has no recording, so a caller can move on.
  onUnavailable = null,
  // Optional: the camera's settings. A fisheye or panorama camera's video is
  // flattened while it plays without analysis drawn over it.
  camera = null,
  // Optional: an element to render the playback controls in instead of over the video.
  controlsContainer = null,
}) {
  const videoRef = useRef(null);
  const [selectedSource, setSelectedSource] = useState(() => source || preferredStreamSource());
  const [sourceRevision, setSourceRevision] = useState(0);
  const failedSourcesRef = useRef(new Set());
  const endedRef = useRef(false);
  const scrubbingRef = useRef(false);
  const safeInitial = (Number.isFinite(Number(initialEpoch)) && Number(initialEpoch) > startEpoch
    && Number(initialEpoch) < (Number.isFinite(endEpoch) ? endEpoch : startEpoch + 1)) ? Number(initialEpoch) : startEpoch;
  const appliedSeekRef = useRef(safeInitial);
  const onPlayheadRef = useRef(onPlayhead);
  onPlayheadRef.current = onPlayhead;
  const onUnavailableRef = useRef(onUnavailable);
  onUnavailableRef.current = onUnavailable;
  // True while the windows are being checked from the clip's first window
  // and nothing has loaded yet: only then can "no recording" be concluded.
  const probingFromStartRef = useRef(true);
  const readySourceRef = useRef("");
  const ignorePauseRef = useRef(0);
  const [nativeHls] = useState(supportsNativeRecordingHls);
  const [transportOverride] = useState(recordingTransportOverride);
  // Same transport rules as Timeline: HLS on every platform (native on Safari
  // and iOS, Shaka elsewhere), ?transport= override, original files on failure.
  const initialTransport = () => recordingPlaybackTransport({
    nativeHls, rate: 1, override: transportOverride,
  });
  const [transport, setTransport] = useState(initialTransport);
  const [startNeedsPlay, setStartNeedsPlay] = useState(false);
  const [loaded, setLoaded] = useState(null);
  const [targetEpoch, setTargetEpoch] = useState(safeInitial);
  const [playhead, setPlayhead] = useState(safeInitial);
  const [playing, setPlaying] = useState(autoPlay);
  const [muted, setMuted] = useState(true);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [clock, setClock] = useState({ windowStartEpoch: null, mediaStartTime: null });
  const safeEnd = Number.isFinite(endEpoch) && endEpoch > startEpoch ? endEpoch : startEpoch + 1;
  const fetchEpoch = targetEpoch < startEpoch || targetEpoch > safeEnd ? startEpoch : targetEpoch;
  const windowStart = playbackWindowForEpoch(fetchEpoch).start;

  useEffect(() => {
    failedSourcesRef.current.clear();
    setSelectedSource(source || preferredStreamSource());
    endedRef.current = false;
    readySourceRef.current = "";
    ignorePauseRef.current = performance.now() + 1500;
    appliedSeekRef.current = safeInitial;
    probingFromStartRef.current = playbackWindowForEpoch(safeInitial).start === playbackWindowForEpoch(startEpoch).start;
    setTargetEpoch(safeInitial);
    setPlayhead(safeInitial);
    setPlaying(autoPlay);
    setError("");
    setStartNeedsPlay(false);
    setTransport(initialTransport());
  }, [autoPlay, cameraId, endEpoch, nativeHls, source, startEpoch, safeInitial]);

  useEffect(() => {
    if (Number.isFinite(playhead)) onPlayheadRef.current?.(playhead);
  }, [playhead]);

  useEffect(() => {
    if (!cameraId || !Number.isFinite(startEpoch)) return undefined;
    const controller = new AbortController();
    let cancelled = false;
    const requested = playbackWindowForEpoch(fetchEpoch);
    const candidates = (selectedSource === "live" ? ["live", "main"] : ["main", "live"])
      .filter(candidate => !failedSourcesRef.current.has(candidate));
    setLoading(true);
    setError("");
    async function load() {
      // Only every source answering with no recording proves there is none;
      // one failed source (often main, with the sub stream unrecorded) does not.
      let failed = false;
      for (const candidate of candidates) {
        const response = await fetch(
          recordingWindowUrl(cameraId, requested.start, requested.end, candidate),
          { signal: controller.signal },
        );
        if (!response.ok) { failed = true; continue; }
        const payload = await response.json();
        const rows = rowsOverlapping(withMediaTimeline(payload.recordings || []), startEpoch, safeEnd);
        const playable = recordingPlayableEpoch(rows, fetchEpoch);
        if (!rows.length || !Number.isFinite(playable)) continue;
        if (cancelled) return;
        probingFromStartRef.current = false;
        setLoaded({
          cameraId,
          source: payload.source || candidate,
          start: Number(payload.start_epoch),
          end: Number(payload.end_epoch),
          rows,
          seekEpoch: playable,
          revision: Date.now(),
        });
        setPlayhead(playable);
        setLoading(false);
        return;
      }
      if (!cancelled) {
        // An empty window before the clip's end: look in the next window
        // (targetEpoch only moves forward and stops at the clip's end).
        if (!failed && candidates.length && safeEnd > requested.end) {
          setTargetEpoch(requested.end);
          return;
        }
        setLoaded(null);
        setLoading(false);
        setError("No recording window found");
        // Every window from the clip's start to its end answered empty.
        if (!failed && candidates.length && probingFromStartRef.current) onUnavailableRef.current?.();
      }
    }
    load().catch((loadError) => {
      // A failed request is not proof there is no recording; do not skip on it.
      if (!cancelled && loadError.name !== "AbortError") {
        setLoaded(null);
        setLoading(false);
        setError("No recording window found");
      }
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [cameraId, safeEnd, selectedSource, sourceRevision, startEpoch, windowStart]);

  const rows = loaded?.rows || [];
  const playable = recordingPlayableEpoch(rows, loaded?.seekEpoch);
  // HLS owns a whole window; native playback owns the segment at the latest
  // requested epoch, including seeks and automatic segment handoffs.
  const segment = transport === "hls" || Number(loaded?.start) !== windowStart
    ? null : recordingSegmentForTransport(recordingSegmentAt(rows, recordingPlayableEpoch(rows, targetEpoch)), transport);
  const mediaTime = transport === "hls" ? playbackMediaTimeForEpoch(rows, playable) : null;
  const manifestUrl = transport === "hls" && loaded && Number.isFinite(mediaTime)
    ? `${recordingDayHlsUrl(loaded.cameraId, loaded.start, loaded.end, loaded.source, mediaTime)}&reload=${loaded.revision}`
    : "";
  const segmentUrl = segment
    ? `${recordingSegmentUrl(loaded.cameraId, segment.start_epoch, loaded.source, transport === "transcode")}&reload=${loaded.revision}`
    : "";
  const playbackUrl = manifestUrl || segmentUrl;

  const frameListener = useRef(onVideoFrame);
  frameListener.current = onVideoFrame;
  const presented = useRef(null);
  useEffect(() => {
    // A paused video may not deliver another frame when the incident data refreshes.
    if (onVideoFrame && presented.current) onVideoFrame(...presented.current);
  }, [onVideoFrame]);

  const hasFrameListener = Boolean(onVideoFrame);
  const segmentStart = segment?.start_epoch;
  useEffect(() => {
    const video = videoRef.current;
    if (!hasFrameListener || !video || !playbackUrl || loading || error) return;
    let handle;
    function report(time) {
      const epoch = segment ? recordingSegmentEpoch(segment, time) : epochForMediaTime(loaded.rows, time);
      presented.current = [cameraId, loaded.source, epoch];
      frameListener.current?.(cameraId, loaded.source, epoch);
    }
    function nextFrame(_, metadata) {
      report(metadata.mediaTime);
      handle = video.requestVideoFrameCallback(nextFrame);
    }
    function timeUpdate() {
      report(video.currentTime);
    }
    if (video.requestVideoFrameCallback) handle = video.requestVideoFrameCallback(nextFrame);
    else video.addEventListener("timeupdate", timeUpdate);
    return () => {
      if (handle != null) video.cancelVideoFrameCallback(handle);
      video.removeEventListener("timeupdate", timeUpdate);
      presented.current = null;
      frameListener.current?.(cameraId, loaded.source, null);
    };
  }, [cameraId, loaded, segmentStart, playbackUrl, loading, error, hasFrameListener]);

  function mediaEpoch(video) {
    if (!video || !rows.length) return null;
    if (transport !== "hls" && segment) return recordingSegmentEpoch(segment, video.currentTime);
    return epochForMediaTime(rows, video.currentTime);
  }

  function seekVideo(video, epoch) {
    if (!video || !rows.length || !Number.isFinite(epoch)) return;
    // A native playlist start is positioned by EXT-X-START; a currentTime write
    // before it settles can interrupt it. onReady applies any later target.
    if (transport === "hls" && nativeHls && readySourceRef.current !== playbackUrl) return;
    const next = recordingPlayableEpoch(rows, epoch);
    if (!Number.isFinite(next)) return;
    // A cross-segment seek is applied when the new source delivers metadata,
    // never to the outgoing element using the incoming segment's clock.
    if (transport !== "hls" && (!segment || next < segment.start_epoch || next >= segment.end_epoch)) return;
    const local = transport === "hls"
      ? playbackMediaTimeForEpoch(rows, next)
      : recordingSegmentLocalTime(segment, next, video);
    if (!Number.isFinite(local)) return;
    const measured = Number.isFinite(segment?.video_lead_seconds);
    if (Math.abs(Number(video.currentTime || 0) - local) > (measured ? 0 : 0.35)) {
      seekVideoToTime(video, local, { allowFastSeek: !measured });
    }
    setClock(overlayClock(rows, local, segment));
  }

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !loaded || scrubbingRef.current || readySourceRef.current !== playbackUrl) return;
    if (Math.abs(targetEpoch - appliedSeekRef.current) <= 0.35) return;
    if (Math.abs(playbackWindowForEpoch(targetEpoch).start - Number(loaded.start)) > 1) return;
    appliedSeekRef.current = targetEpoch;
    seekVideo(video, targetEpoch);
    if (playing) video.play?.().catch(() => { });
  }, [loaded, targetEpoch, transport, playbackUrl]);

  function finishEpisode() {
    if (endedRef.current) return;
    endedRef.current = true;
    onEnded?.();
  }

  function handleTimeUpdate(event) {
    if (scrubbingRef.current || readySourceRef.current !== playbackUrl) return;
    const video = event.currentTarget;
    const epoch = mediaEpoch(video);
    if (!Number.isFinite(epoch) || epoch < startEpoch - 0.5) return;
    setPlayhead(epoch);
    setClock(overlayClock(rows, video.currentTime, segment));
    if (epoch >= safeEnd - 0.05) {
      video.pause?.();
      finishEpisode();
      return;
    }
    if (loaded && epoch >= loaded.end - 0.25 && safeEnd > loaded.end + 0.05) setTargetEpoch(Math.min(safeEnd, loaded.end + 0.01));
  }

  function handleEnded(event) {
    const video = event?.currentTarget;
    if (!video?.ended && !event?.videoEnded) {
      finishEpisode();
      return;
    }
    const epoch = mediaEpoch(video);
    if (transport !== "hls") {
      const next = recordingEpochAfterSegment(segment, rows);
      if (Number.isFinite(next) && next < safeEnd) {
        setTargetEpoch(next);
        setPlaying(true);
        return;
      }
    }
    if (loaded && Number.isFinite(epoch) && epoch < safeEnd - 0.25 && safeEnd > loaded.end - 0.05) {
      setTargetEpoch(Math.min(safeEnd, loaded.end + 0.01));
      setPlaying(true);
      return;
    }
    finishEpisode();
  }

  function selectSource(nextSource, automatic = false) {
    if (!automatic) failedSourcesRef.current.clear();
    ignorePauseRef.current = performance.now() + 1500;
    readySourceRef.current = "";
    setTargetEpoch(playhead);
    setLoaded(null);
    setError("");
    setStartNeedsPlay(false);
    setTransport(initialTransport());
    setSelectedSource(nextSource);
    setSourceRevision(value => value + 1);
  }

  function handleError(mediaError) {
    if (loaded?.source === "live" && isRecordingCompatibilityError(mediaError)) {
      failedSourcesRef.current.add("live");
      selectSource("main", true);
      return;
    }
    // Like Timeline: an HLS format failure retries the original files, and
    // only a failing original file is transcoded.
    if (transport === "hls" && isRecordingCompatibilityError(mediaError)) {
      readySourceRef.current = "";
      setTargetEpoch(playhead);
      setTransport("original");
      return;
    }
    if (transport !== "transcode" && isRecordingCompatibilityError(mediaError)) {
      setTargetEpoch(playhead);
      setTransport("transcode");
      return;
    }
    setError("No recording window found");
  }

  function scrubTo(epoch) {
    const next = Math.max(startEpoch, Math.min(safeEnd, Number(epoch)));
    if (!Number.isFinite(next)) return;
    probingFromStartRef.current = false;
    endedRef.current = false;
    setTargetEpoch(next);
    setPlayhead(next);
    setPlaying(true);
    if (loaded && next >= loaded.start && next < loaded.end) seekVideo(videoRef.current, next);
  }

  function togglePlayback() {
    const video = videoRef.current;
    if (playing) {
      video?.pause?.();
      setPlaying(false);
      return;
    }
    endedRef.current = false;
    setPlaying(true);
    video?.play?.().catch(() => { });
  }

  const tracks = storedObjectTracks(trackingEvent);
  const showTracks = analysisMode === "tracks" && trackingEvent?.object_tracking;
  const showAnalysis = analysisMode === "ai" || analysisMode === "depth";

  const controls = (
    <div className="incident-recording-controls">
      <button type="button" onClick={() => scrubTo(playhead - 10)} aria-label="Back 10 seconds"><SkipBack size={16} /></button>
      <button type="button" className="primary" onClick={togglePlayback} aria-label={playing ? "Pause recording" : "Play recording"}>
        {playing ? <Pause size={16} /> : <Play size={16} fill="currentColor" />}
      </button>
      <button type="button" onClick={() => scrubTo(playhead + 10)} aria-label="Forward 10 seconds"><SkipForward size={16} /></button>
      <button type="button" onClick={() => setMuted((current) => !current)} aria-label={muted ? "Unmute recording" : "Mute recording"} aria-pressed={muted}>
        {muted ? <VolumeX size={16} /> : <Volume2 size={16} />}
      </button>
      <input
        type="range"
        min={startEpoch}
        max={safeEnd}
        step="0.1"
        value={Math.max(startEpoch, Math.min(safeEnd, playhead))}
        aria-label="Incident recording position"
        onPointerDown={() => { scrubbingRef.current = true; }}
        onPointerUp={() => { scrubbingRef.current = false; }}
        onChange={(event) => scrubTo(event.target.value)}
      />
      <time>{formatTimeOnly(playhead, timeZone)}</time>
      <div className="incident-recording-source" role="group" aria-label="Recording stream">
        {["main", "live"].map(value => (
          <button key={value} type="button" aria-pressed={(loaded?.source || selectedSource) === value}
            onClick={() => { if ((loaded?.source || selectedSource) !== value) selectSource(value); }}>
            {value === "main" ? "Main" : "Sub"}
          </button>
        ))}
      </div>
    </div>
  );

  return (
    <div
      className="incident-recording-player incident-video-layer"
      data-camera-id={cameraId}
      data-start-epoch={startEpoch}
      data-end-epoch={safeEnd}
      data-analysis-mode={analysisMode}
      onClick={(event) => event.stopPropagation()}
    >
      {manifestUrl ? (
        <RecordingHlsVideo
          ref={videoRef}
          src={manifestUrl}
          startTime={mediaTime}
          autoPlay={playing}
          muted={muted}
          playsInline
          preload="auto"
          onReady={(_player, video) => {
            readySourceRef.current = playbackUrl;
            ignorePauseRef.current = performance.now() + 1500;
            setStartNeedsPlay(false);
            const startedAt = loaded?.seekEpoch;
            // The shared player settled the playlist start (corrected at most
            // once). Seek again only for a target chosen during startup.
            if (!nativeHls || !Number.isFinite(startedAt) || Math.abs(targetEpoch - startedAt) > 0.35) seekVideo(video, targetEpoch);
            appliedSeekRef.current = targetEpoch;
          }}
          onStartNeedsPlay={() => {
            // Autoplay was refused or the paused start cannot be positioned:
            // show the play control as paused and say what to do.
            setStartNeedsPlay(true);
            setPlaying(false);
          }}
          onTimeUpdate={handleTimeUpdate}
          onEnded={handleEnded}
          onError={handleError}
          onPlay={() => setPlaying(true)}
          onPause={() => { if (!scrubbingRef.current && performance.now() >= ignorePauseRef.current) setPlaying(false); }}
        />
      ) : null}
      {segmentUrl ? (
        <NativeRecordingVideo
          ref={videoRef}
          src={segmentUrl}
          videoEndTime={recordingSegmentVideoEnd(segment)}
          autoPlay={playing}
          muted={muted}
          onLoadedMetadata={(event) => { readySourceRef.current = playbackUrl; ignorePauseRef.current = performance.now() + 1500; seekVideo(event.currentTarget, targetEpoch); }}
          onTimeUpdate={handleTimeUpdate}
          onEnded={handleEnded}
          onError={(event) => handleError(event.currentTarget.error)}
          onPlay={() => setPlaying(true)}
          onPause={() => { if (!scrubbingRef.current && performance.now() >= ignorePauseRef.current) setPlaying(false); }}
        />
      ) : null}
      <FisheyeView camera={camera} interactive sources=":scope > video" disabled={analysisMode !== "clean"} />
      <MediaZoom camera={camera} disabled={analysisMode !== "clean"} />
      {showTracks ? (
        <StoredTrackVideoOverlay
          videoRef={videoRef}
          tracks={tracks}
          tracking={trackingEvent.object_tracking}
          coordinateSize={{
            width: Number(trackingEvent.object_tracking.frame_width),
            height: Number(trackingEvent.object_tracking.frame_height),
          }}
          windowStartEpoch={clock.windowStartEpoch}
          mediaStartTime={clock.mediaStartTime}
          mediaKey={manifestUrl || segmentUrl}
          sampleFps={trackingEvent.object_tracking.sample_fps}
          lostTimeoutSeconds={trackingEvent.object_tracking.lost_timeout_seconds}
        />
      ) : null}
      <DebugDetectionOverlay
        videoRef={videoRef}
        active={showAnalysis && playing && !loading}
        depth={analysisMode === "depth"}
        depthLayer={depthLayer}
        confidence={confidence}
        onStats={onAnalysisStats}
      />
      {loading ? <div className="incident-video-status preparing">Loading recording…</div> : null}
      {error ? <div className="incident-video-status">{error}</div> : null}
      {startNeedsPlay && !playing && !error ? <div className="incident-video-status needs-play">Press play to start</div> : null}
      {controlsContainer ? createPortal(controls, controlsContainer) : controls}
      {onClose ? <button type="button" className="incident-recording-close" onClick={onClose} aria-label="Close playback"><X size={18} /></button> : null}
    </div>
  );
}
