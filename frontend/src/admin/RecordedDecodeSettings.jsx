import React, { useEffect, useRef, useState } from "react";
import { fetch } from "../shared/api.js";
import { RECORDED_DECODE_CODECS, RECORDED_DECODE_MODES, decodeTestRows, decodeTestSuggestions, recordedDecodeLabel } from "../recordedDecode.mjs";

// How recorded tracking decodes recordings, per codec, with a test that
// measures the choices on this machine and suggests settings.
export function RecordedDecodeSettings({ config, updateConfig, cameraName = (id) => id }) {
  const tracking = config.detector?.tracking || {};
  const [test, setTest] = useState(null);
  const latest = useRef(null);
  latest.current = test;
  const [error, setError] = useState("");
  const timer = useRef(null);
  const alive = useRef(true);

  async function read() {
    try {
      const response = await fetch("/api/system/decode-test");
      if (!response.ok) throw new Error("The decode test status is unavailable.");
      const body = await response.json();
      if (!alive.current) return;
      setTest(body);
      setError("");
      if (body.state === "running") timer.current = window.setTimeout(read, 2000);
    } catch (failure) {
      if (!alive.current) return;
      setError(failure.message);
      // A run in progress keeps being followed after a failed read.
      if (latest.current?.state === "running") {
        window.clearTimeout(timer.current);
        timer.current = window.setTimeout(read, 5000);
      }
    }
  }

  useEffect(() => {
    alive.current = true;
    void read();
    return () => { alive.current = false; window.clearTimeout(timer.current); };
  }, []);

  async function start() {
    setError("");
    try {
      const response = await fetch("/api/system/decode-test", { method: "POST" });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.detail || "The decode test could not start.");
      }
      setTest(await response.json());
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(read, 2000);
    } catch (failure) {
      setError(failure.message);
    }
  }

  const running = test?.state === "running";
  const complete = test?.state === "complete";
  const rows = complete ? decodeTestRows(test, cameraName) : [];
  const suggestions = complete ? decodeTestSuggestions(test, tracking) : [];
  const anyChange = suggestions.some((item) => item.changed);

  return <div className="wide-field recorded-decode-settings">
    <div className="detection-field-grid">
      {RECORDED_DECODE_CODECS.map(({ field, label }) => <label key={field}>
        Decode recordings: {label}
        <select value={tracking[field] || "software"} onChange={(event) => updateConfig(["detector", "tracking", field], event.target.value)}>
          {RECORDED_DECODE_MODES.map((mode) => <option key={mode.value} value={mode.value}>{mode.label}</option>)}
        </select>
        <small>{RECORDED_DECODE_MODES.find((mode) => mode.value === (tracking[field] || "software"))?.note} Falls back to software when the GPU cannot decode.</small>
      </label>)}
    </div>
    <div className="recorded-decode-test">
      <button type="button" onClick={() => void start()} disabled={running} aria-busy={running || undefined}>
        {running ? "Testing…" : complete ? "Test again" : "Test my system"}
      </button>
      <small role="status">{running
        ? "Decoding a recent recording from each format with each option. This takes up to a few minutes."
        : test?.state === "failed" ? `The test failed: ${test.error}`
          : complete ? `Tested ${new Date(test.finished_at * 1000).toLocaleString()} at ${test.sample_fps} frames/sec, ${test.frame_width} px wide${test.render_device ? "" : "; no GPU render device was found"}.`
            : "Measures each option on recent recordings and suggests settings."}</small>
      {error ? <small className="analysis-error" role="alert">{error}</small> : null}
    </div>
    {complete ? <>
      <ul className="recorded-decode-suggestions">
        {suggestions.map((item) => <li key={item.codec}>
          <strong>{item.label}: {recordedDecodeLabel(item.suggested)}</strong>
          {!item.tested ? " (not tested; kept as set)" : item.changed ? ` (now ${recordedDecodeLabel(item.current)})` : " (already set)"}
          {item.tested ? <> · supported here: {item.supported.map(recordedDecodeLabel).join(", ") || "none"}</> : null}
          {item.notes.map((note) => <small key={note}>{note}</small>)}
        </li>)}
      </ul>
      {anyChange ? <div className="recorded-decode-test">
        <button type="button" onClick={() => suggestions.forEach((item) => {
          if (item.changed) updateConfig(["detector", "tracking", item.field], item.suggested);
        })}>Use suggested settings</button>
        <small>Fills in the choices above; save the settings to apply them.</small>
      </div> : null}
      {rows.length ? <div className="recorded-decode-results-scroll"><table className="recorded-decode-results">
        <caption className="sr-only">Decode test results</caption>
        <thead><tr><th scope="col">Format</th><th scope="col">Recording</th><th scope="col">Option</th><th scope="col">Time</th><th scope="col">CPU</th><th scope="col">Against software</th><th scope="col">Frames</th></tr></thead>
        <tbody>{rows.map((row) => <tr key={row.key} className={row.supported ? "" : "unsupported"}>
          <td>{row.format}</td><td>{row.camera}</td><td>{row.mode}</td><td>{row.time}</td><td>{row.cpu}</td><td>{row.relative}</td><td>{row.frames}</td>
        </tr>)}</tbody>
      </table></div> : null}
    </> : null}
  </div>;
}
