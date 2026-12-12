import React, { useEffect, useState } from "react";
import { Database, RefreshCcw } from "lucide-react";
import { formatBytes, formatDateTime, formatMilliseconds } from "../shared/format.js";
import { SettingsCard } from "./SettingsCard.jsx";
import "./database-health.css";

const endpoint = "/api/maintenance/databases";
const names = {
  main: "Events & incidents", jobs: "Detection jobs",
  recordings: "Recording index", exports: "Exports", face: "Face captures", speech: "Speech",
  telemetry: "Telemetry", ema: "Motion cache", volume_identity: "Volume identity",
};
const timings = { transaction_ms: "Transaction", statements_ms: "Statements", commit_ms: "Commit", write_lock_wait_ms: "Writer wait" };
const delta = (value) => Number.isFinite(value)
  ? (value > 0 ? "+" : value < 0 ? "−" : "") + formatBytes(Math.abs(value))
  : "Pending";
const number = (value) => Number.isFinite(value) ? value.toLocaleString() : "Unavailable";

function StoreDetails({ domain, file, checking, loading, onCheck }) {
  const checked = file.last_check;
  return <details className="db-store">
    <summary>
      <span><strong>{names[domain] || domain}</strong><small>{file.status}{file.version ? " · v" + file.version : ""}</small></span>
      <span><small>File size</small>{formatBytes(file.bytes)}</span>
      <span><small>24h change</small>{delta(file.growth_24h)}</span>
      <span><small>7d change</small>{delta(file.growth_168h)}</span>
      <span><small>WAL</small>{formatBytes(file.wal_bytes)}</span>
      <span><small>Transaction p99</small>{formatMilliseconds(file.timing?.transaction_ms?.p99_ms)}</span>
    </summary>
    <div className="db-detail">
      <div><h4>Storage</h4>
        <p>Journal mode · {file.journal || "Unavailable"}</p>
        <p>Frames awaiting checkpoint · {number(file.pending_frames)}</p>
        {domain === "exports" && <p>Pending deletions · {number(file.pending_exports)} ({formatBytes(file.pending_bytes)})</p>}
        {Object.entries(file.rows || {}).map(([key, row]) => <p key={key}>{key} · {number(row.count)}{row.more ? "+" : ""}</p>)}
      </div>
      <div><h4>Recent p95 / p99</h4>
        {Object.entries(timings).map(([key, title]) => {
          const metric = file.timing?.[key];
          return <p key={key}>{title} · {formatMilliseconds(metric?.p95_ms)} / {formatMilliseconds(metric?.p99_ms)}</p>;
        })}
        <p>Busy errors · {number(file.busy_errors)}</p>
        <p>Failed transactions · {number(file.transactions_failed)}</p>
      </div>
      <div><h4>Migration history</h4>
        {file.history?.length ? file.history.map((item) => <p key={item.version}>v{item.version} · {item.name}<small>{formatDateTime(item.applied_at)}</small></p>) : <p>No verified history</p>}
        <h4>Last quick check</h4>
        <p>{checked ? checked.status + " · " + formatDateTime(checked.at) : "No check this session"}</p>
        {Number.isFinite(file.bytes) && <button type="button" disabled={loading || Boolean(checking)} onClick={() => onCheck(domain)}>
          {checking === domain ? "Checking…" : "Run quick check"}
        </button>}
      </div>
    </div>
  </details>;
}

export function DatabaseHealth() {
  const [report, setReport] = useState(null);
  const [refresh, setRefresh] = useState(0);
  const [checking, setChecking] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    fetch(endpoint, { signal: controller.signal }).then((response) => {
      if (!response.ok) throw new Error();
      return response.json();
    }).then((data) => {
      if (!controller.signal.aborted) setReport(data);
    }).catch(() => {
      if (!controller.signal.aborted) setError("Could not refresh database health. Check your connection and admin access.");
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [refresh]);

  async function check(domain) {
    setChecking(domain);
    setError("");
    try {
      const res = await fetch(endpoint + "/" + domain + "/check", { method: "POST" });
      if (res.status === 429) return setError("Wait 10 seconds between database checks.");
      if (!res.ok) throw new Error();
      const last_check = await res.json();
      setReport((old) => ({ ...old, files: { ...old.files, [domain]: { ...old.files[domain], last_check } } }));
    } catch {
      setError("Could not complete the database check.");
    } finally {
      setChecking("");
    }
  }

  const retention = report?.retention;
  const run = retention?.last_run;
  const files = Object.entries(report?.files || {});
  return <SettingsCard title="Database health" icon={Database} className="db-health" aside={
    <button type="button" disabled={loading || Boolean(checking)} onClick={() => setRefresh((n) => n + 1)}><RefreshCcw size={15} /> Refresh</button>
  }>
    {loading && <p role="status">Reading database health…</p>}
    {error && <p className="error-banner" role="alert">{error}</p>}
    {report && <>
      <p className="db-caption">Sampled {formatDateTime(report.sampled_at)} · Cached for one minute. Expand a database for row counts, timings and migration history.</p>
      {files.length ? files.map(([domain, file]) => <StoreDetails key={domain} {...{ domain, file, checking, loading }} onCheck={check} />) : <p>No database information available.</p>}
      <p className="db-caption">Growth uses hourly file sizes excluding WAL. Pending means the comparison sample is unavailable. Row counts stop at 100,000. Quick checks read one file and may add disk activity.</p>
      {retention && <div className="db-retention">
        <h4>Database cleanup · {retention.running ? "Running" : retention.error ? "Last run failed" : retention.enabled ? "Scheduled" : "Disabled"}</h4>
        {run ? <>
          <p>{formatDateTime(run.started_at)} · {run.dry_run ? "Dry run" : "Apply"} · {run.duration_seconds}s{run.interrupted ? " · Interrupted" : ""}</p>
          {Object.entries(run.steps || {}).map(([key, step]) => <p key={key}>{key.replaceAll("_", " ")} · {number(step.eligible)} eligible · {number(step.deleted)} deleted{step.skipped_batches ? " · " + step.skipped_batches + " skipped batches" : ""}</p>)}
        </> : <p>No run recorded this session</p>}
      </div>}
    </>}
  </SettingsCard>;
}
