import React, { useEffect, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { fetch } from "../shared/api.js";
import { formatDateTime } from "../shared/format.js";
import "./incident-ai-review.css";

function reviewText(text, timeZone) {
  return text.replace(/\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b/g,
    (timestamp) => formatDateTime(timestamp, timeZone));
}

export function IncidentAiReview({ incidentId, revision, timeZone, onReady }) {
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
          if (response.status === 404) { setReview(null); return; }
          throw new Error("Request failed");
        }
        const result = await response.json();
        if (controller.signal.aborted) return;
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
    setReview(null);
    void load(manual ? "POST" : "GET");
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [incidentId, revision, request, onReady]);

  if (!review?.status || review.status === "disabled") return null;
  const ready = review.status === "ready" && (revision == null || review.revision === revision);
  const pending = review.status === "pending";
  return <section className="story-ai-review" aria-label="AI incident review" aria-busy={pending}>
    <h3><Sparkles size={15} aria-hidden="true" />AI incident review</h3>
    {ready ? <>
      <p>{reviewText(review.summary, timeZone)}</p>
      {review.key_events?.length > 0 && <><h4>Sequence of events</h4><ol>{review.key_events.map((event, index) => <li key={index}>{reviewText(event, timeZone)}</li>)}</ol></>}
      {review.cross_camera && <><h4>Across cameras</h4><p>{reviewText(review.cross_camera, timeZone)}</p></>}
    </> : <>
      {pending ? <p role="status">Reviewing incident evidence…</p> : review.status === "waiting" ? <p role="status">Waiting to review updated evidence…</p> : review.message && <p role="status">{review.message}</p>}
      {!pending && review.status !== "skipped" && <button type="button" onClick={() => setRequest((previous) => previous + 1)}>
        {["failed", "busy"].includes(review.status) ? "Retry review" : "Generate review"}
      </button>}
    </>}
  </section>;
}
