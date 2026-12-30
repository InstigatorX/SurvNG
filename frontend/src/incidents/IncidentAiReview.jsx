import React, { useEffect, useId, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { fetch } from "../shared/api.js";
import { formatDateTime } from "../shared/format.js";
import { SectionToggle, SlidingPanel } from "./IncidentSections.jsx";
import "./incident-ai-review.css";

function reviewText(text, timeZone) {
  return text.replace(/\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b/g,
    (timestamp) => formatDateTime(timestamp, timeZone));
}

export function IncidentAiReview({ incidentId, revision, timeZone, onReady, open, onToggle }) {
  const panelId = useId();
  const [saved, setSaved] = useState(null);
  const [review, setReview] = useState(null);
  const [request, setRequest] = useState(0);
  const handledRequest = useRef(0);
  const nextAutoAt = useRef(0);
  useEffect(() => {
    if (!incidentId) return;
    const path = `/api/incidents/${encodeURIComponent(incidentId)}/ai-review`;
    const controller = new AbortController();
    let timer;
    const manual = request !== handledRequest.current;
    handledRequest.current = request;
    async function load(method) {
      if (method === "POST") {
        nextAutoAt.current = Date.now() + 60000;
        setReview({ status: "pending", revision });
      }
      try {
        const response = await fetch(path, { method, signal: controller.signal });
        if (!response.ok) {
          if (response.status === 404) { setReview(null); setSaved(null); return; }
          throw new Error("Request failed");
        }
        const result = await response.json();
        if (controller.signal.aborted) return;
        const completed = result.status === "ready" ? result : result.previous_review;
        if (completed?.incident_id === incidentId && completed.summary) {
          setSaved((previous) => previous && previous.revision > completed.revision ? previous : completed);
        }
        if (result.status === "available" && result.auto_generate) {
          const remaining = nextAutoAt.current - Date.now();
          if (remaining <= 0) return load("POST");
          setReview({ status: "waiting", revision });
          timer = window.setTimeout(() => load("GET"), remaining);
          return;
        }
        setReview(result);
        if (result.status === "ready") onReady?.(result);
        if (result.status === "pending") timer = window.setTimeout(() => load("GET"), 2500);
      } catch {
        if (!controller.signal.aborted) setReview({ status: "failed", revision, message: "Could not load the incident review." });
      }
    }
    void load(manual ? "POST" : "GET");
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [incidentId, revision, request, onReady]);

  if (!saved && (!review?.status || review.status === "disabled")) return null;
  const needsUpdate = saved && saved.revision !== revision;
  const pending = review?.status === "pending";
  const message = pending ? "Reviewing incident evidence…" : review?.status === "waiting" ? "Waiting to review updated evidence…" : review?.message;
  const canGenerate = review && review.status !== "ready" && !["disabled", "skipped", "pending"].includes(review.status);
  return <section className="story-ai-review story-context-section" aria-label="AI incident review" aria-busy={pending}>
    <h2 className="story-context-heading"><SectionToggle panelId={panelId} open={open} onClick={onToggle}>
      AI incident review<Sparkles size={15} aria-hidden="true" />
    </SectionToggle></h2>
    <SlidingPanel id={panelId} open={open}>
      {saved && <>
        {needsUpdate && <p className="story-muted small">Evidence has changed since this review.</p>}
        <p>{reviewText(saved.summary, timeZone)}</p>
        {saved.key_events?.length > 0 && <><h3>Sequence of events</h3><ol>{saved.key_events.map((event, index) => <li key={index}>{reviewText(event, timeZone)}</li>)}</ol></>}
        {saved.cross_camera && <><h3>Across cameras</h3><p>{reviewText(saved.cross_camera, timeZone)}</p></>}
      </>}
      {message && <p role="status">{message}</p>}
      {canGenerate && <button type="button" onClick={() => setRequest((previous) => previous + 1)}>
        {["failed", "busy"].includes(review.status) ? "Retry review" : saved ? "Update review" : "Generate review"}
      </button>}
    </SlidingPanel>
  </section>;
}
