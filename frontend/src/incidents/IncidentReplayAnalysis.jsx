import React from "react";
import { Activity, Layers, Play, Scan } from "lucide-react";
import { formatDepthMeters } from "../shared/evidence.jsx";

const MODES = [
  { mode: "clean", label: "Clean", Icon: Play, title: "Replay without an analysis overlay" },
  { mode: "saved", label: "Saved boxes", Icon: Scan, title: "Show saved detections on matching recorded frames" },
  { mode: "ai", label: "AI", Icon: Activity, title: "Run OpenVINO detection while replaying" },
  { mode: "depth", label: "Depth", Icon: Layers, title: "Run detection with monocular depth while replaying" },
];

export function depthReplayConfigured(config) {
  return Boolean(config?.detector?.depth?.enabled && String(config?.detector?.depth?.model_path || "").trim());
}

// Saved boxes reuse recorded observations. AI and Depth run the detector
// only while the recording plays.
export function ReplayAnalysisControls({ analysisMode = "clean", depthLayer = "both", depthConfigured = false, savedAvailable = false, savedOnOtherStream = "", onAnalysisModeChange, onDepthLayerChange }) {
  return <>
    <div className="incident-analysis-modes" role="group" aria-label="Replay analysis mode">
      {MODES.map(({ mode, label, Icon, title }) => {
        if (mode === "saved" && !savedAvailable && !savedOnOtherStream) return null;
        const otherStream = mode === "saved" && savedOnOtherStream;
        const hint = otherStream ? `Select ${otherStream} to see saved boxes`
          : mode === "depth" && !depthConfigured ? "Enable depth estimation in Intelligence settings" : "";
        return <button key={mode} type="button" className={analysisMode === mode ? "active" : ""} aria-pressed={analysisMode === mode}
          aria-label={label} onClick={() => onAnalysisModeChange?.(mode)} disabled={Boolean(hint)} title={hint || title}>
          <Icon size={14} aria-hidden="true" /><span>{label}{otherStream ? ` · ${otherStream} only` : ""}</span></button>;
      })}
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

export function ReplayAnalysisStats({ analysisMode, analysisStats }) {
  return <>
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
