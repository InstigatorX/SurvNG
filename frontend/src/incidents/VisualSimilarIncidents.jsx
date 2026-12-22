import React, { useEffect, useRef, useState } from "react";
import { Play } from "lucide-react";
import { relatedIncidentThumbnailPath } from "../relatedIncidents.mjs";
import { findSimilarResults, isValidObjectIndex, mergeVisualSearchPeriods, visualMatchLabel, visualSearchRequest } from "../visualSearch.mjs";
import { writeVisualSearchTrail } from "../visualSearchTrail.mjs";
import { semanticHorizonDate, semanticOlderReadText, semanticReadEstimate, visualSearchWindow } from "../semanticSearchState.mjs";
import { appUrl, fetch, incidentRecordingContext, recordingsHref } from "../shared/api.js";
import { formatDateTime } from "../shared/format.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";

// Smart Search's status, for how far back "Similar" searches first. Shared
// by the panels on a page for a minute; null when it cannot be read in time
// (not kept, so the next panel asks again).
let semanticStatusRequest = null;
function semanticSearchStatus() {
  if (!semanticStatusRequest) {
    let timer;
    const request = fetch(appUrl("/api/semantic-search/status"))
      .then((response) => (response.ok ? response.json() : null))
      .catch(() => null);
    const pending = Promise.race([request, new Promise((resolve) => { timer = setTimeout(() => resolve(null), 3000); })])
      .then((status) => {
        clearTimeout(timer);
        if (!status && semanticStatusRequest === pending) semanticStatusRequest = null;
        return status;
      });
    semanticStatusRequest = pending;
    setTimeout(() => { if (semanticStatusRequest === pending) semanticStatusRequest = null; }, 60_000);
  }
  return semanticStatusRequest;
}

export function VisualSimilarIncidents({
  anchorEventId,
  objectIndex,
  objectLabel,
  anchorAt = null,
  cameraNameById,
  timeZone,
  onSelect,
  onClear,
}) {
  const [results, setResults] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  // The period searched first ({ startAt, windowDays, older }), and the
  // search of the time before it: null when not offered, then
  // { loading, error }, then { done: true }.
  const [searchWindow, setSearchWindow] = useState(null);
  const [further, setFurther] = useState(null);
  const foundRef = useRef(null);
  const furtherRequestRef = useRef(null);
  const anchorMs = anchorAt == null || anchorAt === "" ? null : Date.parse(String(anchorAt));
  const searchActive = Number.isInteger(Number(anchorEventId)) && Number(anchorEventId) > 0
    && isValidObjectIndex(objectIndex);

  useEffect(() => {
    if (!searchActive) {
      setResults([]);
      setError("");
      setLoading(false);
      setSearchWindow(null);
      setFurther(null);
      foundRef.current = null;
      return undefined;
    }
    const controller = new AbortController();
    let cancelled = false;
    setLoading(true);
    setError("");
    setSearchWindow(null);
    setFurther(null);
    foundRef.current = null;

    async function load() {
      const plan = visualSearchWindow(await semanticSearchStatus(), anchorMs);
      if (cancelled) return;
      setSearchWindow(plan);
      const response = await fetch(appUrl("/api/semantic-search/visual"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify(visualSearchRequest({
          eventId: anchorEventId,
          objectIndex,
          startAt: plan.startAt,
          limit: 16,
        })),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Visual search unavailable"));
      if (cancelled) return;
      const found = Array.isArray(payload.results) ? payload.results : [];
      foundRef.current = found;
      setFurther(plan.windowDays > 0 ? { loading: false, error: "" } : null);
      setResults(findSimilarResults(found, 16));
    }

    load().catch((requestError) => {
      if (!cancelled && requestError?.name !== "AbortError") {
        setResults([]);
        setError(requestError.message || "Find similar unavailable");
      }
    }).finally(() => {
      if (!cancelled) setLoading(false);
    });

    return () => {
      cancelled = true;
      controller.abort();
      furtherRequestRef.current?.abort();
      furtherRequestRef.current = null;
    };
  }, [searchActive, anchorEventId, objectIndex, anchorMs]);

  // The time before the window, merged into the list by score.
  async function searchFurtherBack() {
    const found = foundRef.current;
    if (!found || !searchWindow?.startAt || !further || further.loading || further.done) return;
    furtherRequestRef.current?.abort();
    const controller = new AbortController();
    furtherRequestRef.current = controller;
    setFurther({ loading: true, error: "" });
    try {
      const response = await fetch(appUrl("/api/semantic-search/visual"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify(visualSearchRequest({
          eventId: anchorEventId,
          objectIndex,
          endAt: searchWindow.startAt,
          limit: 16,
        })),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Visual search unavailable"));
      if (furtherRequestRef.current !== controller) return;
      foundRef.current = mergeVisualSearchPeriods(found, Array.isArray(payload.results) ? payload.results : [], 16);
      setResults(findSimilarResults(foundRef.current, 16));
      setFurther({ done: true });
    } catch (requestError) {
      if (requestError?.name === "AbortError" || furtherRequestRef.current !== controller) return;
      setFurther({ loading: false, error: requestError.message || "Visual search unavailable" });
    } finally {
      if (furtherRequestRef.current === controller) furtherRequestRef.current = null;
    }
  }

  if (!searchActive) return null;
  const windowDays = searchWindow?.windowDays || 0;
  const offerFurther = !loading && windowDays > 0 && Boolean(further) && !further.done;
  const furtherEstimate = semanticReadEstimate(searchWindow?.older?.seconds);
  const slowNote = loading && searchWindow && !searchWindow.startAt
    ? semanticOlderReadText(searchWindow.older, (ms) => semanticHorizonDate(ms, timeZone))
    : "";

  return (
    <section className="incident-related incident-visual-similar">
      <div className="incident-related-head">
        <div>
          <h3>Find similar</h3>
          <small>Visually similar to {String(objectLabel || "object").trim() || "object"}</small>
        </div>
        {onClear ? <button type="button" onClick={onClear}>Clear</button> : null}
      </div>
      {loading ? <p>Searching for similar objects…</p> : null}
      {slowNote ? <small className="incident-visual-similar-note">{slowNote}</small> : null}
      {error ? <p className="incident-visual-similar-error">{error}</p> : null}
      {!loading && !error && !results.length
        ? <p>{offerFurther ? `No similar incidents in the last ${windowDays} days.` : "No similar incidents found."}</p>
        : null}
      {results.length ? (
        <div className="incident-related-grid">
          {results.map((result) => {
            const eventRow = result.event || {};
            const eventId = Number(eventRow.id);
            const context = incidentRecordingContext(eventRow);
            const matchLabel = visualMatchLabel(result.match_strength);
            return (
              <div className="incident-visual-similar-card" key={eventId}>
                <button
                  type="button"
                  onClick={() => onSelect?.(eventRow)}
                  title={`${matchLabel} · ${cameraNameById.get(eventRow.camera_id) || eventRow.camera_id}`}
                >
                  <img
                    src={appUrl(relatedIncidentThumbnailPath(eventId))}
                    alt={`${cameraNameById.get(eventRow.camera_id) || eventRow.camera_id} similar incident`}
                    loading="lazy"
                  />
                  <strong>{cameraNameById.get(eventRow.camera_id) || eventRow.camera_id}</strong>
                  <small>{`${matchLabel} · ${formatDateTime(eventRow.created_at, timeZone)}`}</small>
                </button>
                {context ? (
                  <a
                    className="incident-visual-similar-timeline"
                    href={recordingsHref(context, {
                      trailEventIds: results.map((item) => Number(item?.event?.id)).filter((id) => Number.isInteger(id) && id > 0),
                    })}
                    onClick={() => {
                      writeVisualSearchTrail(window.sessionStorage, {
                        eventIds: results.map((item) => Number(item?.event?.id)),
                        hits: results,
                      });
                    }}
                  >
                    <Play size={13} /> Timeline
                  </a>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
      <p className="sr-only" aria-live="polite">{further?.done ? `${results.length} similar incidents, including older ones.` : ""}</p>
      {offerFurther ? (
        <div className="incident-visual-similar-further">
          <small>Showing the last {windowDays} days.</small>
          <button type="button" onClick={searchFurtherBack} disabled={Boolean(further?.loading)}>
            {further?.loading ? "Searching further back…" : `Search further back${furtherEstimate ? ` (${furtherEstimate})` : ""}`}
          </button>
          {further?.error ? <p className="incident-visual-similar-error" role="alert">{further.error}</p> : null}
        </div>
      ) : null}
    </section>
  );
}
