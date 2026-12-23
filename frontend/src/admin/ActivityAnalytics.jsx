import React, { useEffect, useMemo, useRef, useState } from "react";
import { Car, Eye, Moon, RefreshCcw, User, Video } from "lucide-react";
import { useVisiblePolling } from "../visibilityPolling.mjs";
import { fetch } from "../shared/api.js";
import { useStoredState } from "../shared/hooks.js";
import { useRuntimeState } from "../shared/runtimeState.jsx";
import { ACTIVITY_RANGES, UNREVIEWED_TARGET, activityCovers, activityDelta, activityModel, decodeActivity, PRIORITY_STACK, stackHeights, zonedFormat } from "../activityAnalytics.mjs";
import { priorityNames } from "../incidentPriority.mjs";
import "./activity.css";

// Activity: what the cameras saw, by period, camera, object, zone and hour.
// Layout follows the "classic strip": range toolbar, metric tiles that drive one
// chart, then ranked breakdowns. Colour stays blue and grey until a metric
// crosses its rule (warn amber); deltas on volumes stay grey, and only the
// lower-is-better metrics colour their change.

const METRIC_ICONS = { all: Video, person: User, vehicle: Car, unreviewed: Eye, night: Moon };
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function Delta({ value, previous, lowerIsBetter = false, base }) {
  const delta = activityDelta(value, previous, { lowerIsBetter });
  if (!delta.text) return null;
  if (delta.text === "same") return <span className="activity-delta">same as {base}</span>;
  if (delta.text.startsWith("was")) return <span className="activity-delta">{delta.text}</span>;
  return <span className="activity-delta"><b className={delta.tone}>{delta.text}</b><span className="activity-base"> vs {base}</span></span>;
}

function bucketLabel(start, range, timeZone, narrow) {
  const date = new Date(start * 1000);
  if (range === "24h") return zonedFormat(timeZone, { hour: "numeric" }).format(date);
  if (range === "7d") return zonedFormat(timeZone, { weekday: narrow ? "narrow" : "short" }).format(date);
  return zonedFormat(timeZone, { day: "numeric" }).format(date);
}

function bucketTitle(start, range, timeZone) {
  const options = range === "24h"
    ? { weekday: "short", hour: "numeric", minute: "2-digit" }
    : { weekday: "short", month: "short", day: "numeric" };
  return zonedFormat(timeZone, options).format(new Date(start * 1000));
}

function niceTicks(maximum) {
  const raw = Math.max(4, maximum) / 4;
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map((factor) => factor * magnitude).find((value) => value >= raw) || magnitude;
  const ticks = [];
  for (let value = 0; value < maximum + step; value += step) ticks.push(value);
  return ticks.length > 1 ? ticks : [0, step];
}

function ActivityChart({ model, rangeKey, timeZone }) {
  const frame = useRef(null);
  const [width, setWidth] = useState(0);
  const [hover, setHover] = useState(-1);
  useEffect(() => {
    if (!frame.current) return undefined;
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    observer.observe(frame.current);
    return () => observer.disconnect();
  }, []);
  const { current, previous, starts, priority } = model.chart;
  const height = 240;
  const left = 36;
  const bottom = 22;
  const top = 8;
  const plotWidth = Math.max(0, width - left - 6);
  const plotHeight = height - top - bottom;
  const count = current.length;
  const ticks = niceTicks(Math.max(...current, ...(previous || [])));
  const highest = ticks[ticks.length - 1];
  const x = (index) => left + (index * plotWidth) / count;
  const y = (value) => top + plotHeight - (value / highest) * plotHeight;
  const slot = plotWidth / count;
  const barWidth = Math.max(2, slot * 0.68);
  const narrow = width < 520;
  const every = count <= 7 ? 1 : narrow ? Math.ceil(count / 5) : count > 14 ? Math.ceil(count / 10) : 1;
  const previousPath = (previous || []).map((value, index) => `${index ? "L" : "M"}${x(index)},${y(value)}H${x(index + 1)}`).join("");
  const description = `${model.metric.name}: ${current.map((value, index) => `${bucketTitle(starts[index], rangeKey, timeZone)} ${value}${value ? ` (${PRIORITY_STACK.filter((level) => priority[level][index]).map((level) => `${priority[level][index]} ${level}`).join(", ")} priority)` : ""}`).join("; ")}`;
  return (
    <div className="activity-chart" ref={frame} onPointerLeave={() => setHover(-1)}>
      {width ? <svg width={width} height={height} role="img" aria-label={description}>
        {ticks.map((tick) => <g key={tick}><line x1={left} x2={width - 6} y1={y(tick)} y2={y(tick)} className="grid" /><text x={left - 6} y={y(tick) + 4} textAnchor="end">{tick >= 1000 ? `${tick / 1000}k` : tick}</text></g>)}
        {current.map((value, index) => {
          const partial = index === count - 1;
          const barX = x(index) + (slot - barWidth) / 2;
          const barHeight = plotHeight - (y(value) - top);
          const heights = stackHeights(PRIORITY_STACK.map((level) => priority[level][index]), barHeight);
          let base = top + plotHeight;
          const segments = PRIORITY_STACK.map((level, position) => {
            const full = heights[position];
            base -= full;
            // Two pixels of background separate a segment from the one below it.
            const gap = position && base + full < top + plotHeight - 0.01 && full > 3 ? 2 : 0;
            return { level, y: base, height: full - gap };
          }).filter((segment) => segment.height > 0);
          return <g key={starts[index]} onPointerEnter={() => setHover(index)}>
            <rect className={hover === index ? "slot hover" : "slot"} x={x(index)} y={top} width={slot} height={plotHeight} fill="transparent" />
            <g className="bar">
              {segments.map((segment) => <rect key={segment.level} className={`priority-${segment.level}`} x={barX} y={segment.y} width={barWidth} height={segment.height} rx={Math.min(2, segment.height / 2)} />)}
            </g>
            {value && partial ? <rect className="partial" x={barX - 2.5} y={y(value) - 2.5} width={barWidth + 5} height={barHeight + 2.5} rx="3" /> : null}
            {index % every === 0 ? <text x={x(index) + slot / 2} y={height - 6} textAnchor="middle">{bucketLabel(starts[index], rangeKey, timeZone, narrow)}</text> : null}
          </g>;
        })}
        {previous ? <path d={previousPath} className="previous" /> : null}
      </svg> : null}
      {hover >= 0 && width ? <div className="activity-tip" style={hover < count / 2 ? { left: x(hover + 1) + 4 } : { right: width - x(hover) + 4 }} role="status">
        <span>{bucketTitle(starts[hover], rangeKey, timeZone)}{hover === count - 1 ? " · so far" : ""}</span>
        <b>{current[hover].toLocaleString()}</b>
        {PRIORITY_STACK.map((level) => <span key={level}><i className={`priority-${level}`} aria-hidden="true" />{priorityNames[level]} {priority[level][hover].toLocaleString()}</span>)}
        {previous ? <span>{model.metric.name} · {model.range.previous.toLowerCase()}: {previous[hover].toLocaleString()}</span> : null}
      </div> : null}
    </div>
  );
}

function RankedList({ rows, total, metric, base, nameOf = (key) => key, selected = "", onSelect = null, onOpen = null, empty }) {
  const [all, setAll] = useState(false);
  // A silent camera has few or no incidents, so it ranks last: always show it.
  const listed = rows.filter((row, index) => index < 8 || row.silentHours || row.key === selected);
  const shown = all ? rows : listed;
  const largest = Math.max(1, ...shown.map((row) => row.count));
  if (!shown.length) return <p className="activity-empty">{empty}</p>;
  return (<>
    <ul className="activity-rows">
      {shown.map((row) => {
        const share = total ? (row.count / total) * 100 : 0;
        const shareText = share > 0 && share < 0.1 ? "<0.1" : share.toFixed(1);
        const content = <>
          <span className="name">{nameOf(row.key)}</span>
          {row.silentHours ? <span className="activity-chip" title={`No incidents for ${row.silentHours} hours on a camera that usually records several a day`}>Silent {row.silentHours} h</span> : null}
          <span className="value">{row.count.toLocaleString()}</span>
          <Delta value={row.count} previous={row.previous} lowerIsBetter={metric.lowerIsBetter} base={base} />
          <span className="share" aria-hidden="true"><i style={{ width: `${(row.count / largest) * 100}%` }} /></span>
        </>;
        const title = `${nameOf(row.key)}: ${row.count.toLocaleString()} of ${total.toLocaleString()} ${metric.name.toLowerCase()} (${shareText}%)`;
        return <li key={row.key} className={`${row.silentHours ? "bad" : ""}${selected === row.key ? " selected" : ""}`}>
          {onSelect ? <button type="button" className="activity-row" aria-pressed={selected === row.key} title={title} onClick={() => onSelect(selected === row.key ? "" : row.key)}>{content}</button>
            : <div className="activity-row" title={title}>{content}</div>}
          {row.silentHours && onOpen ? <button type="button" className="activity-action" onClick={() => onOpen(row.key)}>Health</button> : null}
        </li>;
      })}
    </ul>
    {listed.length < rows.length ? <button type="button" className="activity-more" aria-expanded={all} onClick={() => setAll(!all)}>{all ? "Show fewer" : `Show all ${rows.length}`}</button> : null}
  </>
  );
}

function HourGrid({ heat, metric }) {
  const values = heat.counts.flat().filter(Boolean).sort((a, b) => a - b);
  const quantile = (fraction) => values[Math.floor(fraction * (values.length - 1))] || 1;
  const low = quantile(0.33);
  const high = quantile(0.75);
  return (
    <div className="activity-hours" role="grid" aria-label={`${metric.name} by weekday and hour`}>
      <span />
      {Array.from({ length: 24 }, (_, hour) => <span key={hour} className="hour">{hour % 6 === 0 ? hour : ""}</span>)}
      {DAYS.map((day, row) => <React.Fragment key={day}>
        <span className="day">{day}</span>
        {heat.counts[row].map((value, hour) => {
          const night = heat.nightPeople[row][hour];
          const tone = heat.nightProblem && night >= 2 ? "warn" : !value ? "" : value <= low ? "t1" : value <= high ? "t2" : "t3";
          return <span key={hour} role="gridcell" className={`cell ${tone}`} title={`${day} ${String(hour).padStart(2, "0")}:00 · ${value}${night >= 2 ? ` · ${night} with people after hours` : ""}`} />;
        })}
      </React.Fragment>)}
    </div>
  );
}

export function ActivityAnalytics({ cameras = [], ...props }) {
  const runtime = useRuntimeState();
  const enabled = new Set(runtime?.camerasError ? [] : runtime?.cameras
    ?.filter((item) => item.expected_enabled === true).map((item) => item.id));
  // Camera events arrive frequently. Recompute the dashboard only when the
  // list of configured and enabled camera IDs actually changes.
  const cameraKey = JSON.stringify(cameras.filter((camera) => enabled.has(camera.id)).map((camera) => camera.id));
  return <ActivityDashboard {...props} cameras={cameras} cameraKey={cameraKey} />;
}

const ActivityDashboard = React.memo(function ActivityDashboard({ cameras, cameraKey, timeZone = "", cameraId = "", onCameraChange, onOpenCameraHealth }) {
  const [rangeKey, setRangeKey] = useStoredState("survng.activityRange.v1", "7d");
  const [metricKey, setMetricKey] = useStoredState("survng.activityMetric.v1", "all");
  const [label, setLabel] = useState("");
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const range = ACTIVITY_RANGES[rangeKey] ? rangeKey : "7d";
  const latest = useRef(0);

  async function load(signal) {
    const request = ++latest.current;
    setLoading(true);
    try {
      const response = await fetch(`/api/incidents/activity?days=${ACTIVITY_RANGES[range].fetchDays}`, { signal });
      if (!response.ok) throw new Error(`Activity failed to load (${response.status})`);
      const payload = decodeActivity(await response.json());
      if (request === latest.current) { setData(payload); setError(""); }
    } catch (caught) {
      if (caught?.name !== "AbortError" && request === latest.current) setError(caught.message || "Unable to load activity.");
    } finally {
      if (request === latest.current) setLoading(false);
    }
  }
  useVisiblePolling(load, 60000, true, { restartKey: range });

  const names = useMemo(() => new Map(cameras.map((camera) => [camera.id, camera.name || camera.id])), [cameras]);
  const nameOf = (id) => names.get(id) || id;
  const cameraIds = useMemo(() => JSON.parse(cameraKey), [cameraKey]);
  // Rows loaded for a shorter range would undercount a longer one: wait.
  const covered = activityCovers(data, range);
  const model = useMemo(() => (covered ? activityModel({ ...data, timeZone, range, metric: metricKey, camera: cameraId, label, configured: cameraIds }) : null), [covered, data, timeZone, range, metricKey, cameraId, label, cameraIds]);
  const base = ACTIVITY_RANGES[range].base;
  const updated = data ? zonedFormat(timeZone, { hour: "numeric", minute: "2-digit" }).format(new Date(data.now * 1000)) : "";

  return (
    <div className={`activity-dashboard${loading && data ? " stale" : ""}`}>
      <div className="activity-toolbar">
        <div className="activity-filters">
          {cameraId ? <button type="button" className="activity-filter" onClick={() => onCameraChange?.("")} aria-label={`Remove camera filter ${nameOf(cameraId)}`}>{nameOf(cameraId)} <span aria-hidden="true">×</span></button> : null}
          {label ? <button type="button" className="activity-filter" onClick={() => setLabel("")} aria-label={`Remove object filter ${label}`}>{label} <span aria-hidden="true">×</span></button> : null}
        </div>
        <div className="activity-range" role="group" aria-label="Range">
          {Object.entries(ACTIVITY_RANGES).map(([key, spec]) => <button key={key} type="button" aria-pressed={range === key} onClick={() => setRangeKey(key)}>{spec.label}</button>)}
        </div>
        <span className="activity-updated">{loading ? <RefreshCcw size={13} className="spin" aria-hidden="true" /> : <i aria-hidden="true" />}{data ? `Updated ${updated}` : "Loading"}</span>
      </div>
      {error ? <div className="error-banner">{error}{model ? " Showing the last loaded activity." : ""}</div> : null}
      {data?.truncated ? <div className="activity-note">Only the newest {data.incidents.length.toLocaleString()} incidents, with motion included, could be read for this range{model && !model.comparable ? ", so there is no comparison with the previous period" : ""}.</div> : null}
      {!model ? (error ? null : <div className="activity-loading" aria-busy="true">Loading activity…</div>) : <>
        <section className="activity-kpis" aria-label="Metrics">
          {model.kpis.map((item) => {
            const Icon = METRIC_ICONS[item.key] || Video;
            return <button key={item.key} type="button" className={`activity-kpi${item.problem ? " warn" : ""}`} aria-pressed={model.metric.key === item.key} title={item.help} onClick={() => setMetricKey(item.key)}>
              <span className="label"><Icon size={16} strokeWidth={1.5} aria-hidden="true" />{item.name}</span>
              <span className="number">{item.value.toLocaleString()}</span>
              {item.key === "unreviewed"
                ? <span className="activity-delta">{item.value > UNREVIEWED_TARGET ? <><b className="down">{(item.value - UNREVIEWED_TARGET).toLocaleString()} over</b> target {UNREVIEWED_TARGET}</> : `target ${UNREVIEWED_TARGET}`}</span>
                : <Delta value={item.value} previous={item.previous} lowerIsBetter={item.lowerIsBetter} base={base} />}
            </button>;
          })}
        </section>
        <section className="activity-card activity-main">
          <header>
            <h3>{model.metric.name} {model.range.hourly ? "by hour" : "by day"}</h3>
            <span className="activity-delta">{model.total.toLocaleString()} total</span>
            <span className="activity-legend" aria-label="Priority">{PRIORITY_STACK.map((level) => <span key={level}><i className={`priority-${level}`} />{priorityNames[level]} {model.chart.priority[level].reduce((sum, value) => sum + value, 0).toLocaleString()}</span>)}{model.comparable ? <span><i className="previous" />{model.range.previous}</span> : null}</span>
          </header>
          {data.incidents.length ? <ActivityChart key={range} model={model} rangeKey={range} timeZone={timeZone} /> : <p className="activity-empty">No incidents recorded yet. Activity appears here as cameras record.</p>}
        </section>
        <section className="activity-grid">
          <article className="activity-card"><header><h3>Cameras</h3><span>{model.metric.name}</span></header>
            <RankedList rows={model.cameras} total={model.total} metric={model.metric} base={base} nameOf={nameOf} selected={cameraId} onSelect={onCameraChange} onOpen={onOpenCameraHealth} empty={`No ${model.metric.name.toLowerCase()} in this range`} /></article>
          <article className="activity-card"><header><h3>Objects</h3><span>{model.metric.name}</span></header>
            <RankedList rows={model.labels} total={model.total} metric={model.metric} base={base} selected={label} onSelect={setLabel} empty="No detected objects in this range" /></article>
          <article className="activity-card"><header><h3>Hour of day</h3><span>{model.metric.name}</span></header>
            <HourGrid heat={model.heat} metric={model.metric} /></article>
          <article className="activity-card"><header><h3>Zones</h3><span>{model.metric.name}</span></header>
            <RankedList rows={model.zones} total={model.total} metric={model.metric} base={base} empty="No zone activity in this range" /></article>
        </section>
      </>}
    </div>
  );
});
