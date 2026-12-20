import React, { useEffect, useRef, useState } from "react";
import { Check } from "lucide-react";
import { fetch } from "../shared/api.js";
import { useAppEvents } from "../shared/events.js";
import { analysisLabel, createAnalysisRequester, createIncidentAnalysisViewer } from "../incidentAnalysis.mjs";
import "./incident-analysis.css";

const request = createAnalysisRequester(fetch);

// Only mount in an opened incident, never in feed cards or prefetch paths.
export function IncidentAnalysisStatus({ incidentId, autoStart = true, onDetail, embedded = false, hideComplete = false, errorsOnly = false, onState = null, controlRef = null, startButton = true }) {
  const [state, setState] = useState(null);
  const [refreshingDetail, setRefreshingDetail] = useState(false);
  const viewer = useRef(null);
  const detailHandler = useRef(onDetail);
  detailHandler.current = onDetail;
  const stateHandler = useRef(onState);
  stateHandler.current = onState;
  useEffect(() => {
    stateHandler.current?.(state && refreshingDetail ? { ...state, refreshingDetail } : state);
  }, [state, refreshingDetail]);
  // Requested analysis announces each step it stores: read the status then,
  // not at the next timed poll, so the page follows the work as it finishes.
  const working = !state?.error && (state?.status === "queued" || state?.status === "running");
  useAppEvents(({ type, data }) => {
    if (type !== "incident" || data?.reason !== "on_demand_analysis") return;
    // Another incident's work on a camera this one has no view of is not ours.
    const cameras = (state?.episodes || []).map((episode) => episode.camera_id);
    if (data.camera_id && cameras.length && !cameras.includes(data.camera_id)) return;
    void viewer.current?.poll({ force: true });
  }, Boolean(incidentId) && working, ["incident"]);
  useEffect(() => {
    if (!controlRef) return undefined;
    controlRef.current = { startUnanalyzed: () => viewer.current?.startUnanalyzed() ?? null };
    return () => { controlRef.current = null; };
  }, [controlRef]);
  useEffect(() => {
    setState(null);
    if (!incidentId) return undefined;
    setRefreshingDetail(false);
    let alive = true, detailBusy = false, refreshAgain = false;
    const controller = new AbortController();
    async function refreshDetail(data) {
      if (!detailHandler.current || !["running", "complete", "partial"].includes(data.status)) return;
      // A final status can arrive during the previous detail read. Polling
      // stops at completion, so follow that read with one for the new revision.
      if (detailBusy) { refreshAgain = true; return; }
      detailBusy = true;
      setRefreshingDetail(true);
      do {
        refreshAgain = false;
        try {
          const response = await fetch(`/api/incidents/${encodeURIComponent(incidentId)}`, { signal: controller.signal });
          if (!response.ok) throw new Error("Could not refresh the added details. Reopen this incident to try again.");
          const detail = await response.json();
          if (alive && !document.hidden) detailHandler.current?.(detail);
        } catch (error) {
          if (alive && !refreshAgain && error.name !== "AbortError") setState((previous) => ({ ...previous, error: "Could not refresh the added details. Recording playback remains available." }));
        }
      } while (alive && refreshAgain && !document.hidden);
      detailBusy = false;
      if (alive) setRefreshingDetail(false);
    }
    const current = createIncidentAnalysisViewer({ incidentId, fetch, request, autoStart, onChange: setState,
      onProgress: refreshDetail, visible: () => !document.hidden });
    viewer.current = current;
    const refresh = () => { void current.poll({ force: true }); };
    void current.poll();
    const timer = window.setInterval(() => { void current.poll(); }, 5000);
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("online", refresh);
    return () => {
      current.dispose();
      alive = false;
      controller.abort();
      viewer.current = null;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener("online", refresh);
    };
  }, [incidentId, autoStart]);
  if (!state || (!state.error && state.mode !== "on_demand" && !state.enabled)) return null;
  if (hideComplete && state.status === "complete" && !state.error) return null;
  const episodes = Array.isArray(state.episodes) ? state.episodes : [];
  // Where per-view chips already name the status, only an error has more to say.
  if (errorsOnly && !state.error && episodes.length) return null;
  const completedEpisodes = episodes.filter((episode) => ["complete", "partial", "unavailable"].includes(episode.status)).length;
  // An error keeps the last known status beside it; that status is not current.
  const active = !state.error && (state.status === "queued" || state.status === "running");
  // Finished work has no progress to show, with or without an error beside it.
  const terminal = ["complete", "partial", "unavailable"].includes(state.status);
  const progressMaximum = Math.max(1, episodes.length);
  const progressValue = state.status === "deferred" || state.error ? 0 : completedEpisodes;
  const progressLabel = state.error
    ? "Paused"
    : state.status === "deferred"
      ? "Not started"
      : state.status === "queued"
        ? "Waiting to start"
        : state.status === "running"
          ? (episodes.length > 1 ? `${completedEpisodes} of ${episodes.length} camera views complete` : "Analyzing recording")
          : "Preparing";
  const message = state.error
    || state.message
    || (state.status === "running" || state.status === "queued"
      ? "You can play the recording while details are prepared."
      : state.status === "partial"
        ? "Some footage could not be analyzed. This does not mean nothing happened."
        : state.status === "unavailable"
          ? "Saved evidence and any retained recording remain available."
          : "");
  return <aside className={`incident-analysis-status${embedded ? " embedded" : ""}`} aria-label="Extra incident details">
    {embedded ? <div className="incident-analysis-heading">
      <h3>Analyze</h3>
      {state.status === "complete" && !state.error ? <span className="incident-analysis-complete" aria-label="Analysis finished"><Check size={11} strokeWidth={3} /></span> : null}
    </div> : null}
    <span role="status"><strong>{state.error ? "Extra details paused" : analysisLabel(state.status)}</strong>{message ? <> {message}</> : null}</span>
    {embedded && !terminal ? <div className="incident-analysis-progress">
      <progress aria-label="Extra analysis progress" max={progressMaximum} {...(active && completedEpisodes === 0 ? {} : { value: progressValue })} />
      <small>{progressLabel}</small>
    </div> : null}
    {state.error ? <button type="button" onClick={() => { void viewer.current?.retry(); }}>Retry extra details</button> : null}
    {startButton && !state.error && !autoStart && state.enabled && state.status === "deferred" ? <button type="button" onClick={() => { void viewer.current?.start(); }}>Analyze extra details</button> : null}
  </aside>;
}
