import React, { useEffect, useId, useRef, useState } from "react";
import { appUrl, fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { formatDateTime } from "../shared/format.js";
import { priorityNames } from "../incidentPriority.mjs";
import "./incident-priority.css";

const rulesPath = "/api/incident-priority-rules";
const emptyRule = () => ({ label: "", priority: "normal", targets: [] });
const sameTarget = (a, b) => a.camera_id === b.camera_id && a.zone === b.zone;
const targetKey = ({ camera_id, zone }) => JSON.stringify([camera_id, zone]);
const targetLabel = (target) => `${target.zone} · ${target.camera_name || target.camera_id}`;

function PriorityDialog({ title, children, onClose, busy = false }) {
  const ref = useRef(null);
  const heading = useId();
  useEffect(() => {
    const dialog = ref.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog ref={ref} aria-labelledby={heading} className="incident-priority-dialog"
    onKeyDown={(event) => event.stopPropagation()} onCancel={(event) => { event.preventDefault(); if (!busy) onClose(); }}>
    <header><h2 id={heading}>{title}</h2><button type="button" disabled={busy} onClick={onClose}>Close</button></header>
    {children}
  </dialog>;
}

export function PriorityExplanation({ incident, onClose }) {
  return <PriorityDialog title={`${priorityNames[incident.priority] || priorityNames.normal} priority`} onClose={onClose}>
    <p>{incident.priority_reason || "This incident has the default priority."}</p>
  </PriorityDialog>;
}

async function requestRules(path = "", method = "GET", body, signal) {
  const response = await fetch(rulesPath + path, { method, signal, ...(body && {
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }) });
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) throw new Error(apiErrorDetail(data, `Priority request failed (${response.status}).`));
  return data;
}

export function PriorityRulesDialog({ seed = null, labels = [], timeZone, onClose, onChanged }) {
  const [catalog, setCatalog] = useState(null);
  const [draft, setDraft] = useState(seed);
  const [reload, setReload] = useState(0);
  const [error, setError] = useState("");
  const [zoneQuery, setZoneQuery] = useState("");
  const [busy, setBusy] = useState("");
  const [preview, setPreview] = useState(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [notice, setNotice] = useState("");
  const listId = useId();
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    requestRules("", "GET", undefined, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      if (!Array.isArray(result?.rules) || !Array.isArray(result?.targets)) throw new Error("Could not read the priority rules.");
      setCatalog(result);
    }).catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, [reload]);

  function edit(value) {
    setDraft(value);
    setConfirmDelete(false);
    setPreview(null);
    setError("");
    setNotice("");
  }

  const options = catalog?.targets || [];
  const label = draft?.label.trim().toLowerCase() || "";
  const compatible = options.filter((item) => !label || !item.object_classes?.length || item.object_classes.includes(label));
  const selected = draft?.targets || [];
  const stale = selected.filter((item) => !compatible.some((option) => sameTarget(option, item)));
  const editable = Boolean(label && selected.length && !stale.length && catalog);
  const query = zoneQuery.trim().toLowerCase();
  const visibleTargets = compatible.filter((option) => !query || targetLabel(option).toLowerCase().includes(query));
  const labelOptions = [...new Set([...labels, ...(catalog?.rules || []).map((r) => r.label),
    ...options.flatMap((option) => option.object_classes || []), ...(seed ? [seed.label] : [])])].sort();

  async function act(action) {
    const body = { label, priority: draft.priority, targets: selected.map(({ camera_id, zone }) => ({ camera_id, zone })) };
    setBusy(action); setError("");
    try {
      if (action === "preview") {
        setPreview(await requestRules("/preview", "POST", body));
        return;
      }
      if (action === "delete") await requestRules(`/${draft.id}`, "DELETE");
      else await requestRules(draft.id ? `/${draft.id}` : "", draft.id ? "PUT" : "POST", body);
      edit(null);
      setNotice(action === "delete" ? "Rule removed." : "Rule saved.");
      setCatalog(null);
      setReload((value) => value + 1);
      onChanged?.();
    } catch (failure) { setError(failure.message || "Could not update priority rules."); }
    finally { setBusy(""); }
  }

  return <PriorityDialog title={draft ? (draft.id ? "Edit priority rule" : "Set priority for similar activity") : "Priority rules"}
    onClose={onClose} busy={Boolean(busy)}>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!catalog ? error ? <button type="button" onClick={() => setReload((value) => value + 1)}>Retry</button>
      : <p role="status">Loading priority rules…</p> : draft ? <form onSubmit={(event) => {
        event.preventDefault(); if (editable && !busy) void act("save");
      }}>
        <fieldset disabled={Boolean(busy)}>
          <div className="priority-rule-fields">
            <label>Object<input required list={listId} value={draft.label} onChange={(event) => edit({ ...draft, label: event.target.value })} /></label>
            <datalist id={listId}>{labelOptions.map((name) => <option key={name} value={name} />)}</datalist>
            <label>Priority<select aria-label="Priority" value={draft.priority} onChange={(event) => edit({ ...draft, priority: event.target.value })}>
              {Object.entries(priorityNames).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
            </select></label>
          </div>
          <label className="priority-zone-search">Find camera or zone<input type="search" value={zoneQuery}
            onChange={(event) => setZoneQuery(event.target.value)} placeholder="Camera or zone name" /></label>
          <fieldset className="priority-targets"><legend>Camera zones ({selected.length} selected)</legend>
            {!compatible.length && !stale.length && <p>No eligible camera zones for this object.</p>}
            {compatible.length > 0 && !visibleTargets.length && <p>No camera zones match this search.</p>}
            {[...stale, ...visibleTargets].map((target) => {
              const checked = selected.some((item) => sameTarget(item, target));
              return <label key={targetKey(target)}><input type="checkbox" checked={checked} onChange={() => edit({
                ...draft, targets: checked ? selected.filter((item) => !sameTarget(item, target)) : [...selected, target],
              })} />{targetLabel(target)}{stale.includes(target) ? " (unavailable, clear to save)" : ""}</label>;
            })}
          </fieldset>
          <div className="priority-rule-actions">
            <button type="submit" className="primary" disabled={!editable}>Save rule</button>
            <button type="button" disabled={!editable} onClick={() => void act("preview")}>Preview matches</button>
            <button type="button" onClick={() => edit(null)}>All rules</button>
            {draft.id && <button type="button" onClick={() => setConfirmDelete(true)}>Remove rule</button>}
          </div>
          {confirmDelete && <div className="priority-rule-actions">Remove this rule?
            <button type="button" onClick={() => void act("delete")}>Confirm removal</button>
            <button type="button" onClick={() => setConfirmDelete(false)}>Cancel</button>
          </div>}
        </fieldset>
        {busy && <p role="status">{busy === "preview" ? "Checking recent incidents…" : "Saving changes…"}</p>}
        {preview && <section aria-label="Preview matches"><p role="status">
          {preview.matches.length ? `Showing ${preview.matches.length} matching ${preview.matches.length === 1 ? "incident" : "incidents"}` : "No matches"} from {preview.scanned} recent incidents.
        </p>{preview.matches.length > 0 && <ul>{preview.matches.map((match) =>
          <li key={match.incident_id}><a href={appUrl(`/incidents/${encodeURIComponent(match.incident_id)}`)} target="_blank" rel="noreferrer">
            {formatDateTime(match.start_at, timeZone)} · {targetLabel(options.find((option) => sameTarget(option, match)) || match)}
          </a></li>)}</ul>}</section>}
      </form> : <>
        {catalog.rules?.length ? <ul className="priority-rule-list">{catalog.rules.map((rule) =>
          <li key={rule.id}><div><strong>{rule.label} · {priorityNames[rule.priority]}</strong>
            <small>{rule.targets.map((target) => targetLabel(options.find((option) => sameTarget(option, target)) || target)).join(", ")}</small></div>
            <button type="button" onClick={() => { setZoneQuery(""); edit(rule); }}>Edit</button></li>)}</ul> : <p>No priority rules yet.</p>}
        <button type="button" onClick={() => { setZoneQuery(""); edit(emptyRule()); }}>Add rule</button>
      </>}
  </PriorityDialog>;
}
