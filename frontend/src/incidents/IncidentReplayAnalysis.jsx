import React, { useEffect, useRef } from "react";
import { Activity, Layers, ListTree, Play } from "lucide-react";
import { replayModeAvailability, trackingCoverageLabel, tracksControlState } from "../objectTrackReplay.mjs";
import { formatTimeOnly } from "../shared/format.js";
import { formatDepthMeters } from "../shared/evidence.jsx";

const MODES = [
  { mode: "clean", label: "Clean", Icon: Play, title: "Replay without an analysis overlay" },
  { mode: "tracks", label: "Tracks", Icon: ListTree, title: "Replay stored object tracks" },
  { mode: "ai", label: "AI", Icon: Activity, title: "Run OpenVINO detection while replaying" },
  { mode: "depth", label: "Depth", Icon: Layers, title: "Run detection with monocular depth while replaying" },
];

// How a recording replay is drawn: plain, with stored tracks, or with
// detection (and depth) run on the frames as they play. AI and Depth run
// only while the recording plays. Tracks starts or resumes tracking when
// the incident's analysis status offers it.
export function ReplayAnalysisControls({ tracking, analysisMode = "clean", depthLayer = "both", depthConfigured = false, analysis = null, cameraId = null, onStartTracking = null, onAnalysisModeChange, onDepthLayerChange }) {
  const availability = replayModeAvailability(tracking, depthConfigured, onStartTracking ? analysis : null, cameraId);
  const tracks = tracksControlState(tracking, onStartTracking ? analysis : null, cameraId);
  const trackingBusy = tracks.running || tracking?.state === "active";
  // Saved tracks can be shown before the status arrives. Remember an
  // explicit press for this replay only, never a mode inherited from another.
  const resumeWhenReady = useRef(false);
  useEffect(() => {
    if (!resumeWhenReady.current || (analysisMode === "tracks" && !analysis)) return;
    resumeWhenReady.current = false;
    if (analysisMode === "tracks" && !analysis?.error && tracks.startable) onStartTracking?.();
  }, [analysisMode, analysis, tracks.startable, onStartTracking]);
  function choose(mode) {
    resumeWhenReady.current = mode === "tracks" && tracks.stored && !analysis;
    if (mode === "tracks" && tracks.startable) onStartTracking?.();
    onAnalysisModeChange?.(mode);
  }
  return <>
    <div className="incident-analysis-modes" role="group" aria-label="Replay analysis mode">
      {MODES.map(({ mode, label, Icon, title }) => <button key={mode} type="button" className={analysisMode === mode ? "active" : ""} aria-pressed={analysisMode === mode}
        aria-label={mode === "tracks" && trackingBusy ? "Tracks, tracking in progress" : label} aria-busy={mode === "tracks" && trackingBusy ? true : undefined}
        onClick={() => choose(mode)} disabled={!availability[mode].enabled} title={availability[mode].reason || title}><Icon size={14} aria-hidden="true" /><span>{mode === "tracks" && trackingBusy ? "Tracking…" : label}</span></button>)}
    </div>
    {analysisMode === "depth" ? (
      <div className="incident-depth-layers" role="group" aria-label="Depth overlay layers">
        <button type="button" className={depthLayer === "both" ? "active" : ""} aria-pressed={depthLayer === "both"} onClick={() => onDepthLayerChange?.("both")} title="Show heatmap and distance boxes">Both</button>
        <button type="button" className={depthLayer === "boxes" ? "active" : ""} aria-pressed={depthLayer === "boxes"} onClick={() => onDepthLayerChange?.("boxes")} title="Show distance boxes only">Boxes</button>
        <button type="button" className={depthLayer === "heatmap" ? "active" : ""} aria-pressed={depthLayer === "heatmap"} onClick={() => onDepthLayerChange?.("heatmap")} title="Show depth heatmap only">Heatmap</button>
      </div>
    ) : null}
  </>;
}

export function ReplayAnalysisStats({ tracking, analysisMode, analysisStats, timeZone, analysis = null, cameraId = null }) {
  const waiting = analysisMode === "tracks" && !tracking && tracksControlState(tracking, analysis, cameraId).running;
  const objectTracks = tracking?.tracks || [];
  const trackingWindowSeconds = Number(tracking?.window_end_epoch) - Number(tracking?.window_start_epoch);
  const analyzedSeconds = tracking?.analyzed_through
    ? Date.parse(tracking.analyzed_through) / 1000 - Number(tracking.window_start_epoch) : 0;
  return <>
    {waiting ? <><progress className="incident-tracking-progress" aria-label="Tracking in progress" />
      <small role="status">{analysis.status === "queued" ? "Tracking is waiting to start" : "Tracking this recording"} · tracks appear here when ready</small></> : null}
    {analysisMode === "tracks" && trackingWindowSeconds > 0 ? <progress
      className="incident-tracking-progress" aria-label="Tracking analysis coverage"
      max={trackingWindowSeconds} value={Math.max(0, Math.min(trackingWindowSeconds, analyzedSeconds))}
    /> : null}
    {analysisMode === "tracks" && !waiting ? <small>{trackingCoverageLabel(tracking)}{tracking?.analyzed_through ? ` · analyzed through ${formatTimeOnly(tracking.analyzed_through, timeZone)}` : ""} · {objectTracks.length} stored track{objectTracks.length === 1 ? "" : "s"} · {Number(tracking?.sample_fps || 0) || "?"} FPS</small> : null}
    {analysisMode === "ai" && analysisStats ? <small className={analysisStats.error ? "analysis-error" : ""}>{analysisStats.error || `${analysisStats.inferenceMs ?? "--"} ms · ${analysisStats.objects ?? 0} current objects`}</small> : null}
    {analysisMode === "depth" && analysisStats ? (
      <small className={analysisStats.error || analysisStats.depthError ? "analysis-error" : ""}>
        {analysisStats.error
          || analysisStats.depthError
          || `${analysisStats.inferenceMs ?? "--"} ms (${analysisStats.detectMs ?? "--"} detect · ${analysisStats.depthMs ?? "--"} depth) · ${analysisStats.objects ?? 0} objects`}
        {analysisStats.heatmapRange ? ` · ${formatDepthMeters(analysisStats.heatmapRange.min_m)}–${formatDepthMeters(analysisStats.heatmapRange.max_m)}` : ""}
      </small>
    ) : null}
  </>;
}
