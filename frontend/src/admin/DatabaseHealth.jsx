import React, { useEffect, useState } from "react";
import { ChevronRight, Database, RefreshCcw } from "lucide-react";
import { fetch } from "../shared/api.js";
import { formatBytes, formatDateTime, formatMilliseconds } from "../shared/format.js";
import { SettingsCard } from "./SettingsCard.jsx";
import { growthForecast, signedBytes } from "./databaseHealth.mjs";
import "./database-health.css";

const names = {
  main: "Events & incidents", jobs: "Detection jobs", recordings: "Recording index",
  exports: "Exports", face: "Face captures", speech: "Speech", telemetry: "Telemetry",
  ema: "Motion cache", volume_identity: "Volume identity", shadow: "Shadow run", records: "Incident records",
};
const timings = {
  transaction_ms: "Transaction", statements_ms: "Statements", commit_ms: "Commit",
  write_lock_wait_ms: "Writer wait", write_lock_hold_ms: "Writer hold",
};
const number = (value) => Number.isFinite(value) ? value.toLocaleString() : "—";
const bytes = (value) => Number.isFinite(value) ? formatBytes(value) : "—";
const ms = (value) => Number.isFinite(value) ? formatMilliseconds(value) : "—";
const utcDay = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

function Growth({ file, sampledAt }) {
  const changes = file.daily_changes || [];
  const scale = Math.max(1, ...changes.filter(Number.isFinite).map(Math.abs));
  return <div>
    <h4>Daily change · UTC</h4>
    {changes.length > 0 && <ol className="db-changes">
      {changes.map((value, i) => <li key={i}>
        <span>{utcDay.format((sampledAt - (6 - i) * 86400) * 1000)}</span>
        <span aria-hidden="true" className="db-bar">
          {Number.isFinite(value) && <i style={{ width: `${100 * Math.abs(value) / scale}%`,
            background: value < 0 ? "var(--good)" : "var(--accent)" }} />}
        </span>
        <span>{signedBytes(value)}</span>
      </li>)}
    </ol>}
    <p className={file.rapid_growth ? "db-warning" : ""}>{growthForecast(file)}</p>
  </div>;
}

function Store({ domain, file, sampledAt }) {
  return <details className="db-store">
    <summary>
      <span className="db-name"><ChevronRight size={16} aria-hidden="true" /><span>
        <strong>{names[domain]}</strong>
        <small>{file.status.replaceAll("_", " ")}{file.version ? " · v" + file.version : ""}</small>
        {file.low_space && <small className="db-warning">Under 5% free</small>}
        {file.rapid_growth && <small className="db-warning">A week or less of space</small>}
      </span></span>
      <span><small>File size</small>{bytes(file.bytes)}</span>
      <span><small>WAL</small>{bytes(file.wal_bytes)}</span>
      <span><small>Free space</small>{bytes(file.free_bytes)}</span>
      <span><small>24h change</small>{signedBytes(file.growth_24h)}</span>
      <span><small>7d change</small>{signedBytes(file.growth_168h)}</span>
      <span><small>Txn p99</small>{ms(file.timing?.transaction_ms?.p99_ms)}</span>
    </summary>
    <div className="db-details">
      <Growth file={file} sampledAt={sampledAt} />
      <div>
        <h4>Last five minutes</h4>
        <div className="db-metrics">
          <span>Timing</span><span>Count</span><span>p95</span><span>p99</span><span>Max</span>
          {Object.entries(timings).map(([key, title]) => {
            const metric = file.timing?.[key];
            if (domain !== "main" && key.startsWith("write_lock")) return null;
            return <React.Fragment key={key}>
              <span>{title}</span><span>{number(metric?.count)}</span>
              <span>{ms(metric?.p95_ms)}</span><span>{ms(metric?.p99_ms)}</span><span>{ms(metric?.max_ms)}</span>
            </React.Fragment>;
          })}
        </div>
        <p>Since startup · {number(file.busy_errors)} busy errors · {number(file.transactions_failed)} failed transactions</p>
      </div>
      <div>
        <h4>Schema · target v{number(file.target_version)}</h4>
        {file.history?.length ? file.history.map((item) => <p key={item.version}>
          v{item.version} · {item.name}<small>{item.applied_at && formatDateTime(item.applied_at)}</small>
        </p>) : <p>No verified migration history</p>}
      </div>
    </div>
  </details>;
}

function Cleanup({ files, retention }) {
  const run = retention?.last_run;
  return <div className="db-cleanup">
    <h4>Pending cleanup</h4>
    <div className="db-queue">
      <span><small>Snapshot claims</small>{number(files.main?.snapshot_claims)}</span>
      <span><small>Motion samples</small>{number(files.main?.motion_deletions)}</span>
      <span><small>Face crops</small>{number(files.face?.crop_deletions)} to retry · {number(files.face?.crop_held)} held</span>
      <span><small>Export jobs</small>{number(files.exports?.pending_exports)} · {bytes(files.exports?.pending_bytes)}</span>
    </div>
    <p className="db-caption">Counts include work in progress. Held face crops need manual review. Export bytes are recorded claims. The artifacts may already be gone.</p>
    {retention && <details>
      <summary>Database cleanup · {retention.running ? "Running" : retention.error ? "Last run failed" : retention.enabled ? "Scheduled" : "Disabled"}</summary>
      {run ? <>
        <p>{formatDateTime(run.started_at)} · {run.dry_run ? "Dry run" : "Apply"} · {number(run.duration_seconds)}s{run.interrupted ? " · Interrupted" : ""}</p>
        {Object.entries(run.steps || {}).map(([key, step]) => <p key={key}>
          {key.replaceAll("_", " ")} · {number(step.eligible)} eligible · {number(step.deleted)} deleted
          {step.skipped_batches ? " · " + number(step.skipped_batches) + " skipped batches" : ""}
        </p>)}
      </> : <p>No run recorded since startup</p>}
    </details>}
  </div>;
}

export function DatabaseHealth() {
  const [report, setReport] = useState(null);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    const retry = () => setRefresh((n) => n + 1);
    window.addEventListener("online", retry);
    setLoading(true);
    setError("");
    fetch("/api/maintenance/databases", { signal: controller.signal }).then(async (response) => {
      if (controller.signal.aborted) return;
      if (response.status === 401 || response.status === 403) {
        setReport(null);
        setError("Admin access is required.");
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!controller.signal.aborted) setReport(data);
    }).catch(() => {
      if (!controller.signal.aborted) setError("Could not refresh database health.");
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => {
      controller.abort();
      window.removeEventListener("online", retry);
    };
  }, [refresh]);
  const files = Object.entries(report?.files || {});
  return <SettingsCard title="Database health" icon={Database} className="db-health" aside={
    <button type="button" disabled={loading} onClick={() => setRefresh((n) => n + 1)}>
      <RefreshCcw size={15} aria-hidden="true" /> Refresh
    </button>
  }>
    {loading && <p role="status">Reading database health…</p>}
    {error && <p className="error-banner" role="alert">{error}{report && " Showing the last result."}</p>}
    {report && (files.length ? <>
      <p className="db-caption">Sampled {formatDateTime(report.sampled_at)} · Cached for one minute. A dash means unavailable.</p>
      <Cleanup files={report.files} retention={report.retention} />
      <div>
        {files.map(([domain, file]) => <Store key={domain} domain={domain} file={file} sampledAt={report.sampled_at} />)}
      </div>
      <p className="db-caption">Free space can be shared by several files. Changes exclude the write-ahead log (WAL), which can contain reusable space. Expand a database for growth, timings and migration history.</p>
    </> : <p>No database information available.</p>)}
  </SettingsCard>;
}
