import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { BellRing, CircleAlert, FlaskConical, Play, RefreshCw, Smartphone } from "lucide-react";
import { appUrl, recordingsHref } from "../shared/api.js";
import { useVisiblePolling } from "../visibilityPolling.mjs";
import {
  AGREEMENT,
  PAIR_CLASS_TEXT,
  SLOT_TEXT,
  VERDICT_TEXT,
  at,
  buildLanes,
  clockText,
  closeText,
  dayAxis,
  durationText,
  factLine,
  filterPairs,
  groupingText,
  hourTicks,
  incidentLinks,
  liveIncidents,
  lookTick,
  seenDecidedText,
  notificationPreview,
  ruleText,
  span,
  statusText,
  todayIso,
  detectionText,
  missedWindows,
  triggerText,
} from "../shadowRunView.mjs";
import { pictureUrl, shadowCall, todayCards } from "./shadowRunApi.js";
import { objectBoxes } from "../shared/evidence.jsx";
import { BoxedPicture, ShowBoxesContext, ShowBoxesSwitch, useShowBoxes } from "./BoxedPicture.jsx";
import { boxShapes, coverRequestWidth, todayBoxShapes } from "./boxes.mjs";
import { todayCardPicture, todayCardTitle } from "./todayCards.mjs";
import "./shadowRun.css";

const LANE_HEIGHT = 58;

function dayQuery(day, timeZone) {
  const params = new URLSearchParams({ day });
  if (timeZone) params.set("time_zone", timeZone);
  return params.toString();
}

function Notice({ tone = "info", children }) {
  return <div className={`shadow-run-notice ${tone}`} role={tone === "bad" ? "alert" : "status"}>{children}</div>;
}

function Picture({ picture, timeZone, large = false }) {
  if (!picture) return <div className="shadow-run-picture empty">No picture</div>;
  return (
    <figure className={`shadow-run-picture${large ? " large" : ""}`}>
      {picture.available !== false
        ? <BoxedPicture src={pictureUrl(picture.id)} alt={`${SLOT_TEXT[picture.slot] || picture.slot} picture`} loading="lazy"
          shapes={boxShapes(picture.detections)} />
        : <div className="shadow-run-picture-missing" style={{ aspectRatio: picture.width && picture.height ? `${picture.width} / ${picture.height}` : "4 / 3" }}>file not kept</div>}
      <figcaption>
        <strong>{SLOT_TEXT[picture.slot] || picture.slot}</strong>
        <span>{clockText(picture.t, timeZone)}{picture.reason && picture.slot === "middle" ? ` · ${picture.reason}` : ""}</span>
        <span className="muted">{picture.width}×{picture.height}{picture.source === "ring" ? " · earlier frame" : ""}{picture.light === "infrared" ? " · infrared" : ""}</span>
      </figcaption>
    </figure>
  );
}

function LiveStrip({ live, error, timeZone }) {
  const incidents = liveIncidents(live);
  const preview = notificationPreview(incidents[incidents.length - 1], timeZone);
  return (
    <section className="shadow-run-live" aria-label="Open now">
      <div className="shadow-run-live-list">
        <h3>Open now (shadow)</h3>
        {error ? <Notice tone="warn">Reconnecting… {error}</Notice> : null}
        {!incidents.length ? <p className="muted">No shadow incident is open.</p> : (
          <ul>
            {incidents.map((incident) => (
              <li key={incident.id}>
                <span className="shadow-run-dot only_shadow" />
                {incident.parts.map((part) => `${part.camera_name || part.camera}: ${part.kinds.join(", ") || (part.doorbell ? "doorbell" : "Movement")}`).join(" · ")}
                <span className="muted"> · since {clockText(incident.start, timeZone)} · still going</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      <div className="shadow-run-phone" aria-label="Notification preview">
        <div className="shadow-run-phone-banner"><Smartphone size={14} /> Preview only. Nothing is sent.</div>
        {preview ? (
          <div className="shadow-run-phone-card">
            {preview.pictureId ? <BoxedPicture src={pictureUrl(preview.pictureId)} alt="Confirming frame" /> : <div className="shadow-run-phone-noimage">no picture yet</div>}
            <strong>{preview.title}</strong>
          </div>
        ) : <p className="muted">When a shadow incident opens, the notification the design would send appears here.</p>}
      </div>
    </section>
  );
}

function Totals({ totals }) {
  if (!totals) return null;
  const share = Math.round((totals.movement_share || 0) * 100);
  return (
    <section className="shadow-run-totals" aria-label="Day totals">
      <div><span>Incidents</span><strong>{totals.today_incidents ?? "n/a"} <small>today</small> · {totals.shadow_incidents} <small>shadow</small></strong></div>
      <div><span>Alerts</span><strong>{totals.alerts_sent ?? "not recorded"} <small>sent</small> · {totals.would_be_sounds} <small>would sound</small></strong><em className="muted">{totals.alerts_note}</em></div>
      <div><span>Would-be AI calls</span><strong>{totals.would_be_ai_calls}</strong></div>
      <div><span>Movement share</span><strong>{share}%</strong></div>
      <div><span>Pictures</span><strong>{totals.pictures?.written ?? 0}</strong></div>
    </section>
  );
}

function DayLanes({ day, pairs, zoomHour, timeZone, onSelectIncident }) {
  const axis = dayAxis(day.start, day.end, zoomHour);
  const lanes = buildLanes(day, pairs);
  const laneIndex = new Map(lanes.map((lane, index) => [lane.camera, index]));
  const links = incidentLinks(day.stretches);
  const height = lanes.length * LANE_HEIGHT;
  return (
    <section className="shadow-run-lanes" aria-label="The day, side by side">
      <div className="shadow-run-legend">
        <span><i className="shadow-run-dot both" /> {AGREEMENT.both}</span>
        <span><i className="shadow-run-dot only_today" /> {AGREEMENT.only_today}</span>
        <span><i className="shadow-run-dot only_shadow" /> {AGREEMENT.only_shadow}</span>
        <span><i className="shadow-run-dot different" /> {AGREEMENT.different}</span>
        <span><i className="shadow-run-dot movement" /> Movement</span>
        <span><BellRing size={12} /> would sound</span>
        <span><i className="shadow-run-swatch parked" /> parked</span>
        <span><i className="shadow-run-swatch gap" /> could not look</span>
      </div>
      <div className="shadow-run-axis">
        <div className="shadow-run-lane-label" />
        <div className="shadow-run-axis-track">
          {hourTicks(axis).map((t) => <span key={t} style={{ left: `${at(t, axis) ?? 0}%` }}>{clockText(t, timeZone)}</span>)}
        </div>
      </div>
      <div className="shadow-run-lane-stack" style={{ height }}>
        {lanes.map((lane) => (
          <div className="shadow-run-lane" key={lane.camera} style={{ height: LANE_HEIGHT }}>
            <div className="shadow-run-lane-label" title={lane.camera}>{lane.name}</div>
            <div className="shadow-run-lane-tracks">
              <div className="shadow-run-track today" aria-label={`${lane.name}, today`}>
                {lane.today.map((item, index) => {
                  const geometry = span(item.start, item.end, axis);
                  return geometry ? <button type="button" key={`${item.id}-${index}`} className={`shadow-run-bar ${item.agreement}`} style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }}
                    title={`Today: ${clockText(item.start, timeZone)}, ${durationText(item.end - item.start)}`} onClick={() => onSelectIncident({ today: item.id })} /> : null;
                })}
              </div>
              <div className="shadow-run-track shadow" aria-label={`${lane.name}, shadow`}>
                {lane.parked.map((band, index) => {
                  const geometry = span(band.start, band.end, axis);
                  return geometry ? <span key={`p${index}`} className="shadow-run-band parked" style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }} title="parked" /> : null;
                })}
                {lane.gaps.map((gap, index) => {
                  const geometry = span(gap.start, gap.end, axis);
                  return geometry ? <span key={`g${index}`} className="shadow-run-band gap" style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }} title={`could not look: ${gap.reason}`} /> : null;
                })}
                {lane.shadow.map((item) => {
                  const geometry = span(item.start, item.end, axis);
                  return geometry ? <button type="button" key={item.id} className={`shadow-run-bar ${item.agreement}${item.followOn ? " follow-on" : ""}`} style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }}
                    title={`Shadow: ${clockText(item.start, timeZone)}, ${durationText(item.end - item.start)}${item.status ? `, ${item.status}` : ""}${item.movement ? ", Movement" : ""}`}
                    onClick={() => onSelectIncident({ shadow: item.incidentId, stretch: item.id })} /> : null;
                })}
                {lane.sounds.map((sound, index) => {
                  const left = at(sound.t, axis);
                  return left == null ? null : <span key={`s${index}`} className="shadow-run-sound" style={{ left: `${left}%` }} title={`would sound: ${sound.kind} at ${clockText(sound.t, timeZone)}`}><BellRing size={11} /></span>;
                })}
              </div>
            </div>
          </div>
        ))}
        <svg className="shadow-run-links" viewBox={`0 0 100 ${height}`} preserveAspectRatio="none" aria-hidden="true">
          {links.map((link) => {
            const points = link.points
              .map((point) => [at(point.t, axis), laneIndex.get(point.camera) * LANE_HEIGHT + LANE_HEIGHT * 0.72])
              .filter(([x]) => x != null);
            return points.length > 1 ? <polyline key={link.incidentId} points={points.map(([x, y]) => `${x},${y}`).join(" ")} /> : null;
          })}
        </svg>
      </div>
    </section>
  );
}

function TodayCover({ card, cardsState }) {
  // Asked for at the width it is shown at times the pixel ratio, in fixed steps.
  const ref = useRef(null);
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const node = ref.current;
    if (!node) return undefined;
    const measure = () => setWidth(node.getBoundingClientRect().width);
    measure();
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    observer?.observe(node);
    return () => observer?.disconnect();
  }, []);
  const picture = width ? todayCardPicture(card, coverRequestWidth(width, window.devicePixelRatio || 1)) : "";
  return (
    <div ref={ref} className="shadow-run-today-cover">
      {picture ? <BoxedPicture src={picture} alt="" loading="lazy" shapes={todayBoxShapes(objectBoxes(card), card?.objects || [])} />
        : <div className="shadow-run-noimage">{cardsState === "loading" || (card && !width) ? "loading…" : cardsState === "error" ? "picture not loaded" : "no picture"}</div>}
    </div>
  );
}

function TodayCard({ id, side, card, timeZone, cameraNames = {}, cardsState = "ready" }) {
  return (
    <article className="shadow-run-card today">
      <header><span className="shadow-run-side">Today</span><a href={appUrl(`/incidents/${encodeURIComponent(id)}`)}>Open in Incidents</a></header>
      <TodayCover card={card} cardsState={cardsState} />
      <strong>{todayCardTitle(card)}</strong>
      <span>{(side.cameras || []).map((camera) => cameraNames[camera] || camera).join(", ")} · {clockText(side.start, timeZone)} · {durationText(side.end - side.start)}</span>
    </article>
  );
}

function ShadowCard({ side, timeZone }) {
  const card = side.card;
  return (
    <article className="shadow-run-card shadow">
      <header><span className="shadow-run-side">Shadow</span>{statusText(card) ? <span className="shadow-run-status">{statusText(card)}</span> : null}</header>
      {card?.cover_picture_id ? <BoxedPicture src={pictureUrl(card.cover_picture_id)} alt="" loading="lazy"
        shapes={boxShapes(card.cover?.detections)} /> : <div className="shadow-run-noimage">no picture</div>}
      <strong>{factLine(card, timeZone)}</strong>
      {card?.follow_ons ? <span className="muted">{card.follow_ons} follow-on part{card.follow_ons === 1 ? "" : "s"}</span> : null}
    </article>
  );
}

function VerdictBar({ pair, onVerdict }) {
  const [note, setNote] = useState(pair.verdict?.note || "");
  const current = pair.verdict?.verdict || "";
  return (
    <div className="shadow-run-verdict">
      {Object.entries(VERDICT_TEXT).map(([value, label]) => (
        <button type="button" key={value} className={`nav-button${current === value ? " active" : ""}`} aria-pressed={current === value}
          onClick={() => onVerdict(pair, current === value ? "clear" : value, note)}>{label}</button>
      ))}
      {pair.verdict?.carried ? <span className="muted shadow-run-carried">carried over: this pair changed shape since it was judged{pair.verdict.superseded ? ` (${pair.verdict.superseded} older verdict${pair.verdict.superseded === 1 ? "" : "s"} replaced on the next mark)` : ""}</span> : null}
      <input type="text" value={note} maxLength={500} placeholder="Note (optional)" aria-label="Note"
        onChange={(event) => setNote(event.target.value)} onBlur={() => current && note !== (pair.verdict?.note || "") && onVerdict(pair, current, note)} />
    </div>
  );
}

function PairList({ pairs, cameras, cards, cardsState, timeZone, selectedKey, onSelect, onVerdict }) {
  const [filters, setFilters] = useState({ kind: "all", camera: "", verdict: "any" });
  const shown = filterPairs(pairs, filters);
  return (
    <section className="shadow-run-pairs" aria-label="The differences">
      <div className="shadow-run-filters">
        {[["all", "All"], ["only_today", "Only today"], ["only_shadow", "Only shadow"], ["different", "Different shape"], ["both", "Both"]].map(([value, label]) => (
          <button type="button" key={value} className={`nav-button${filters.kind === value ? " active" : ""}`} aria-pressed={filters.kind === value}
            onClick={() => setFilters({ ...filters, kind: value })}>{label}</button>
        ))}
        <select value={filters.camera} onChange={(event) => setFilters({ ...filters, camera: event.target.value })} aria-label="Camera">
          <option value="">All cameras</option>
          {cameras.map((camera) => <option key={camera.id} value={camera.id}>{camera.name}</option>)}
        </select>
        <select value={filters.verdict} onChange={(event) => setFilters({ ...filters, verdict: event.target.value })} aria-label="Verdict">
          <option value="any">Any verdict</option><option value="none">No verdict</option>
          {Object.entries(VERDICT_TEXT).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </div>
      {!shown.length ? <p className="muted">Nothing matches these filters.</p> : null}
      {shown.map((pair) => (
        <div key={pair.key} className={`shadow-run-pair${selectedKey === pair.key ? " selected" : ""}`}>
          <button type="button" className="shadow-run-pair-head" onClick={() => onSelect(pair.key)} aria-expanded={selectedKey === pair.key}>
            <i className={`shadow-run-dot ${pair.class === "both" ? "both" : pair.class === "only_today" ? "only_today" : pair.class === "only_shadow" ? "only_shadow" : "different"}`} />
            <strong>{PAIR_CLASS_TEXT[pair.class] || pair.class}</strong>
            <span className="muted">{clockText(pair.start, timeZone)} · {pair.cameras.map((id) => cameras.find((c) => c.id === id)?.name || id).join(", ")}</span>
          </button>
          <div className="shadow-run-pair-sides">
            <div>{pair.today.length ? pair.today.map((side) => <TodayCard key={side.id} id={side.id} side={side} card={cards.get(side.id)} timeZone={timeZone} cameraNames={Object.fromEntries(cameras.map((c) => [c.id, c.name]))} cardsState={cardsState} />) : <p className="muted">Today's system made no incident.</p>}</div>
            <div>{pair.shadow.length ? pair.shadow.map((side) => <ShadowCard key={side.id} side={side} timeZone={timeZone} />) : <p className="muted">The shadow run made no incident.</p>}</div>
          </div>
          <VerdictBar pair={pair} onVerdict={onVerdict} />
        </div>
      ))}
    </section>
  );
}

function StretchExplained({ stretchId, timeZone, cameraNames = {} }) {
  const [state, setState] = useState({ loading: true });
  useEffect(() => {
    const controller = new AbortController();
    shadowCall(`/api/shadow-run/stretches/${encodeURIComponent(stretchId)}`, { signal: controller.signal })
      .then((body) => setState({ body }))
      .catch((error) => { if (!controller.signal.aborted) setState({ error: error.message }); });
    return () => controller.abort();
  }, [stretchId]);
  if (state.loading) return <p className="muted">Loading the part…</p>;
  if (state.error) return <Notice tone="bad">{state.error}</Notice>;
  const { stretch, looks, pictures, camera_name: cameraName } = state.body;
  return (
    <div className="shadow-run-stretch">
      <h4>{cameraName} · {clockText(stretch.seen_t ?? stretch.opened_t, timeZone)}{stretch.closed_t ? `–${clockText(stretch.closed_t, timeZone)}` : ""} {stretch.status ? <span className="shadow-run-status">{stretch.status}</span> : null}</h4>
      <p className="shadow-run-factline">{stretch.fact_line || "Movement"}</p>
      {seenDecidedText(stretch, timeZone) ? <p className="muted">{seenDecidedText(stretch, timeZone)}</p> : null}
      <ul className="shadow-run-reasons">
        <li><strong>Opened:</strong> {ruleText(stretch.open_rule)}</li>
        <li><strong>Grouping:</strong> {groupingText(stretch, cameraNames)}</li>
        <li><strong>Close:</strong> {closeText(stretch)}</li>
      </ul>
      <a className="nav-button" href={recordingsHref({ cameraId: stretch.camera, epoch: Math.max(0, (stretch.seen_t ?? stretch.opened_t) - 2), source: "main" })}><Play size={14} /> Play the recording at {clockText(stretch.seen_t ?? stretch.opened_t, timeZone)}</a>
      <div className="shadow-run-pictures">
        {pictures.length ? pictures.map((picture) => <Picture key={picture.id} picture={picture} timeZone={timeZone} />) : <p className="muted">No pictures were kept for this part.</p>}
      </div>
      <div className="shadow-run-lookstrip" role="list" aria-label="Looks">
        {looks.map((look, index) => {
          const tick = lookTick(look);
          return (
            <span role="listitem" key={`${look.t}-${look.seq}-${index}`} className={`shadow-run-tick ${tick.tone}${look.opening ? " opening" : ""}${look.in_stretch ? "" : " outside"}`}
              title={`${clockText(look.t, timeZone)} · ${tick.role || look.outcome} · ${tick.label}${look.opening ? " · used to open" : ""}`} />
          );
        })}
      </div>
      <p className="muted shadow-run-lookstrip-legend">Each tick is one look: green = subject present, outlined = used to open, dark = close, grey = nothing, amber = at a parked place or in view but not moving, striped = shed or repeated.</p>
    </div>
  );
}

function MissedActivity({ range, timeZone, cameraNames = {} }) {
  const [state, setState] = useState({ loading: true });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState({ loading: true });
    const query = new URLSearchParams({ start: String(range.start), end: String(range.end) });
    shadowCall(`/api/shadow-run/cameras/${encodeURIComponent(range.camera)}/activity?${query}`, { signal: controller.signal })
      .then((body) => setState({ body }))
      .catch((error) => { if (!controller.signal.aborted) setState({ error: error.message }); });
    return () => controller.abort();
  }, [range.camera, range.start, range.end, attempt]);
  const name = cameraNames[range.camera] || range.camera;
  const heading = <h4>{name} · {clockText(range.start, timeZone)}–{clockText(range.end, timeZone)}</h4>;
  if (state.loading) return <div className="shadow-run-missed">{heading}<p className="muted">Loading what the shadow run recorded…</p></div>;
  if (state.error) {
    return (
      <div className="shadow-run-missed">{heading}
        <Notice tone="bad">{state.error} <button type="button" className="nav-button" onClick={() => setAttempt((n) => n + 1)}><RefreshCw size={12} /> Try again</button></Notice>
      </div>
    );
  }
  const { triggers, gaps, sweeps, looks, reason, truncated, floor_confidence: floor } = state.body;
  const nothing = !triggers.length && !gaps.length && !sweeps.length && !looks.length;
  return (
    <div className="shadow-run-missed">
      {heading}
      <p className="shadow-run-factline"><strong>Why no part opened:</strong> {reason.text}</p>
      {range.capped || truncated ? <p className="muted">Only part of this window is shown (at most two hours and a bounded number of rows).</p> : null}
      {nothing ? <p className="muted">The shadow run recorded nothing on this camera in this window.</p> : (
        <ul className="shadow-run-reasons">
          <li><strong>Triggers:</strong> {triggers.length ? triggers.map((trigger, index) => <span key={index} className="shadow-run-missed-item">{clockText(trigger.t, timeZone)} {triggerText(trigger)}</span>) : "none"}</li>
          <li><strong>Gaps:</strong> {gaps.length ? gaps.map((gap, index) => <span key={index} className="shadow-run-missed-item">{clockText(gap.start, timeZone)}–{gap.end ? clockText(gap.end, timeZone) : "still open"} {gap.reason}</span>) : "none"}</li>
          <li><strong>Sweeps:</strong> {sweeps.length ? sweeps.map((sweep, index) => <span key={index} className="shadow-run-missed-item">{clockText(sweep.t, timeZone)}</span>) : "none"}</li>
        </ul>
      )}
      {looks.length ? (
        <>
          <div className="shadow-run-lookstrip" role="list" aria-label="Looks">
            {looks.map((look, index) => {
              const tick = lookTick(look);
              return <span role="listitem" key={`${look.t}-${look.seq}-${index}`} className={`shadow-run-tick ${tick.tone}`}
                title={`${clockText(look.t, timeZone)} · ${tick.role || look.outcome} · ${tick.label}`} />;
            })}
          </div>
          <ol className="shadow-run-missed-looks">
            {looks.filter((look) => look.detections.length || look.outcome !== "counted" || look.weak_refused).map((look, index) => (
              <li key={`${look.t}-${look.seq}-${index}`}>
                {clockText(look.t, timeZone)} · {look.role || look.outcome}{look.outcome !== "counted" ? ` (${look.outcome})` : ""}{look.weak_refused ? " · weak opening refused" : ""}{look.still ? " · not moving" : ""}
                {look.detections.length ? `: ${look.detections.map((det) => detectionText(det, floor)).join("; ")}` : ""}
              </li>
            ))}
          </ol>
          <p className="muted">Looks with no detection are only in the strip above.</p>
        </>
      ) : null}
    </div>
  );
}

function PairExplained({ pair, cards, cardsState, timeZone, focusStretch, cameraNames }) {
  const [incidents, setIncidents] = useState({});
  const [errors, setErrors] = useState({});
  useEffect(() => {
    const controller = new AbortController();
    setIncidents({});
    setErrors({});
    for (const side of pair.shadow) {
      shadowCall(`/api/shadow-run/incidents/${encodeURIComponent(side.id)}`, { signal: controller.signal })
        .then((body) => setIncidents((current) => ({ ...current, [side.id]: body })))
        .catch((error) => { if (!controller.signal.aborted) setErrors((current) => ({ ...current, [side.id]: error.message })); });
    }
    return () => controller.abort();
  }, [pair.key]);
  return (
    <section className="shadow-run-explained" aria-label="One pair, explained">
      <h3>{PAIR_CLASS_TEXT[pair.class] || pair.class}</h3>
      <div className="shadow-run-explained-columns">
        <div>
          <h4>Today's system</h4>
          {pair.today.length ? pair.today.map((side) => <TodayCard key={side.id} id={side.id} side={side} card={cards.get(side.id)} timeZone={timeZone} cameraNames={cameraNames} cardsState={cardsState} />) : <p className="muted">No incident.</p>}
        </div>
        <div>
          <h4>Shadow run</h4>
          {pair.shadow.map((side) => {
            const detail = incidents[side.id];
            return (
              <div key={side.id} className="shadow-run-incident">
                <p className="shadow-run-factline">{factLine(side.card, timeZone)}{statusText(side.card) ? ` · ${statusText(side.card)}` : ""}</p>
                {errors[side.id] ? <Notice tone="bad">{errors[side.id]}</Notice> : (!detail ? <p className="muted">Loading…</p> : null)}
                {detail?.sounds?.length ? <p className="muted"><BellRing size={12} /> Would sound at {detail.sounds.map((sound) => clockText(sound.t, timeZone)).join(", ")}</p> : null}
                {(detail?.stretches || []).map((stretch) => <div key={stretch.id} className={stretch.id === focusStretch ? "shadow-run-focus" : ""}><StretchExplained stretchId={stretch.id} timeZone={timeZone} cameraNames={cameraNames} /></div>)}
              </div>
            );
          })}
          {!pair.shadow.length ? (
            <>
              <p className="muted">No incident. What the shadow run recorded on each camera, 30 s either side:</p>
              {missedWindows(pair).map((range) => <MissedActivity key={`${range.camera}-${range.start}`} range={range} timeZone={timeZone} cameraNames={cameraNames} />)}
            </>
          ) : null}
        </div>
      </div>
    </section>
  );
}

export function ShadowRunPage({ timeZone }) {
  const [showBoxes, setShowBoxes] = useShowBoxes();
  const [day, setDay] = useState(() => {
    const linked = new URLSearchParams(window.location.search).get("day") || "";
    return /^\d{4}-\d{2}-\d{2}$/.test(linked) ? linked : todayIso(timeZone);
  });
  const [zoomHour, setZoomHour] = useState(null);
  const [state, setState] = useState({ loading: true });
  const [live, setLive] = useState(null);
  const [liveError, setLiveError] = useState("");
  const [cards, setCards] = useState(new Map());
  const [cardsState, setCardsState] = useState({ status: "loading", error: "" });
  const [selectedKey, setSelectedKey] = useState("");
  const [focusStretch, setFocusStretch] = useState("");

  const loadController = useRef(null);
  const load = useCallback(async (pollSignal) => {
    // One load at a time: a newer load (a refresh, another day) cancels the older one.
    loadController.current?.abort();
    const controller = new AbortController();
    loadController.current = controller;
    pollSignal?.addEventListener?.("abort", () => controller.abort());
    const signal = controller.signal;
    try {
      const [dayBody, pairBody] = await Promise.all([
        shadowCall(`/api/shadow-run/day?${dayQuery(day, timeZone)}`, { signal }),
        shadowCall(`/api/shadow-run/pairs?${dayQuery(day, timeZone)}`, { signal }),
      ]);
      if (signal.aborted) return;
      setState({ day: dayBody, pairs: pairBody.pairs, thresholds: pairBody.thresholds });
      setCardsState({ status: "loading", error: "" });
      todayCards(day, timeZone, signal)
        .then(({ cards: found, error, total, truncated }) => {
          if (signal.aborted) return;
          setCards(found);
          setCardsState({ status: error ? "error" : "ready", error, total, loaded: found.size, truncated });
        })
        .catch(() => {});  // aborted by a newer load
    } catch (error) {
      if (signal.aborted) return;
      setState((current) => (current.day && !error.off && !error.forbidden
        // Keep what is shown (for instance during a restart) and say it is stale.
        ? { ...current, staleError: error.message }
        : { loading: false, error: error.message, off: error.off, forbidden: error.forbidden, notRunning: error.notRunning }));
    }
  }, [day, timeZone]);
  useEffect(() => () => loadController.current?.abort(), []);

  useVisiblePolling(load, 60_000, true, { restartKey: day });
  useVisiblePolling(async (signal) => {
    try {
      setLive(await shadowCall("/api/shadow-run/live", { signal }));
      setLiveError("");
    } catch (error) {
      if (!signal?.aborted && !error.off && !error.forbidden) setLiveError(error.message);
    }
  }, 5_000, !state.off && !state.forbidden);

  const pairs = state.pairs || [];
  const selected = useMemo(() => pairs.find((pair) => pair.key === selectedKey) || null, [pairs, selectedKey]);

  async function setVerdict(pair, verdict, note) {
    try {
      const saved = await shadowCall("/api/shadow-run/verdicts", {
        method: "POST",
        body: { pair_key: pair.key, verdict, note, members: [...pair.today, ...pair.shadow].map((side) => side.id) },
      });
      setState((current) => ({
        ...current,
        pairs: current.pairs.map((item) => (item.key === pair.key ? { ...item, verdict: saved.verdict ? saved : null } : item)),
      }));
    } catch (error) {
      setState((current) => ({ ...current, actionError: error.message }));
    }
  }

  function selectIncident({ today, shadow, stretch }) {
    const pair = pairs.find((item) => (today && item.today.some((side) => side.id === today)) || (shadow && item.shadow.some((side) => side.id === shadow)));
    if (pair) {
      setSelectedKey(pair.key);
      setFocusStretch(stretch || "");
      window.requestAnimationFrame(() => document.getElementById("shadow-run-explained")?.scrollIntoView({ behavior: "smooth", block: "start" }));
    }
  }

  const header = (
    <header className="shadow-run-header">
      <div>
        <h2><FlaskConical size={20} /> Shadow run comparison</h2>
        <p>A tool for judging the new incident design beside today's system. Not the product UI; nothing here sends anything.</p>
      </div>
    </header>
  );

  if (state.forbidden) return <main className="shadow-run-page">{header}<Notice tone="bad"><CircleAlert size={16} /> {state.error}</Notice></main>;
  if (state.off) return <main className="shadow-run-page">{header}<Notice>The shadow run is off. Turn on <code>shadow_run.enabled</code> in the configuration to use this page.</Notice></main>;
  if (state.notRunning) return <main className="shadow-run-page">{header}<Notice tone="warn">{state.error} Check the logs; it retries when SurvNG restarts.</Notice></main>;

  const dayBody = state.day;
  return (
    <ShowBoxesContext.Provider value={showBoxes}>
    <main className="shadow-run-page">
      {header}
      <LiveStrip live={live} error={liveError} timeZone={timeZone} />
      <div className="shadow-run-toolbar">
        <label>Day <input type="date" value={day} max={todayIso(timeZone)} onChange={(event) => { setDay(event.target.value); setSelectedKey(""); setState({ loading: true }); }} /></label>
        <label>Show <select value={zoomHour ?? ""} onChange={(event) => setZoomHour(event.target.value === "" ? null : Number(event.target.value))}>
          <option value="">the whole day</option>
          {Array.from({ length: 24 }, (_, hour) => <option key={hour} value={hour}>{String(hour).padStart(2, "0")}:00 – {String(hour + 1).padStart(2, "0")}:00</option>)}
        </select></label>
        <button type="button" className="nav-button" onClick={() => load()}><RefreshCw size={14} /> Refresh</button>
        <ShowBoxesSwitch show={showBoxes} onChange={setShowBoxes} />
      </div>
      {state.error && !dayBody ? <Notice tone="bad">{state.error}</Notice> : null}
      {state.staleError && dayBody ? <Notice tone="warn">Showing the last data loaded; the latest refresh failed: {state.staleError}</Notice> : null}
      {state.actionError ? <Notice tone="bad">{state.actionError}</Notice> : null}
      {!dayBody ? (state.error ? null : <p className="muted" aria-busy="true">Loading the day…</p>) : (
        <>
          <Totals totals={dayBody.totals} />
          {!dayBody.today_available ? <Notice tone="warn">Today's incidents could not be read for this day; only the shadow side is shown.</Notice> : null}
          {!dayBody.stretches.length && !dayBody.today.length ? <Notice>Nothing on this day yet, on either side.</Notice> : (
            <DayLanes day={dayBody} pairs={pairs} zoomHour={zoomHour} timeZone={timeZone} onSelectIncident={selectIncident} />
          )}
          <h3 className="shadow-run-section-title">The differences</h3>
          {cardsState.error ? <p className="muted shadow-run-cards-error" role="status">{cardsState.error} Times and cameras still come from the comparison.</p> : null}
          {cardsState.truncated ? <p className="muted shadow-run-cards-error" role="status">This day has {cardsState.total} incidents in today's system; pictures and titles were loaded for the first {cardsState.loaded}. A card without a picture may simply be beyond that.</p> : null}
          <PairList pairs={pairs} cameras={dayBody.cameras} cards={cards} cardsState={cardsState.status} timeZone={timeZone} selectedKey={selectedKey}
            onSelect={(key) => { setSelectedKey(key === selectedKey ? "" : key); setFocusStretch(""); }} onVerdict={setVerdict} />
          <div id="shadow-run-explained">
            {selected ? <PairExplained pair={selected} cards={cards} cardsState={cardsState.status} timeZone={timeZone} focusStretch={focusStretch}
              cameraNames={Object.fromEntries(dayBody.cameras.map((camera) => [camera.id, camera.name]))} /> : <p className="muted">Choose a pair (or a bar above) to see it explained.</p>}
          </div>
          {state.thresholds ? <p className="muted shadow-run-footnote">Pairs share a camera and overlapping time (±{state.thresholds.pair_slack_s} s). "Different shape" means split, merged, or one side at least {state.thresholds.pair_duration_ratio}× as long and {state.thresholds.pair_duration_min_diff_s} s longer.</p> : null}
        </>
      )}
    </main>
    </ShowBoxesContext.Provider>
  );
}
