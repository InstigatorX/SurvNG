import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronLeft, CircleAlert, LoaderCircle, Plus, RotateCcw, Upload } from "lucide-react";
import { fetch } from "../shared/api.js";
import { apiErrorDetail } from "../shared/apiErrors.mjs";
import { classifierSections, hitObservationIds, notLabel } from "../classifierPage.mjs";
import {
  LIMITS, classErrors, classifierSummary, classifierTone, createRequest, draftErrors, keyFor, lines, parseLabels,
  settingsChanges, settingsErrors, settingsForm,
} from "../classifierManage.mjs";
import { effectiveSemanticSearchPeriod, semanticSearchPeriodLabel, semanticSearchStartAt } from "../semanticSearchState.mjs";
import { call, classifierPath, cropUrl, logoUrl } from "./classifierApi.js";

function Problem({ text }) {
  return text ? <span className="classifier-field-error" role="alert"><CircleAlert size={13} /> {text}</span> : null;
}

// List ------------------------------------------------------------------------

/** Every classifier, grouped by its detector label, like Admin's camera list. */
export function ClassifierRail({ classifiers, selectedKey, creating, onSelect, onNew }) {
  return <aside className="classifier-rail" aria-label="Classifiers">
    <div className="classifier-rail-head"><h2>Classifiers</h2><span>{classifiers.length}</span></div>
    {classifierSections(classifiers).map((section) => <div key={section.label} className="classifier-rail-section">
      <h3>{section.title}</h3>
      {section.classifiers.map((item) => {
        const selected = !creating && item.key === selectedKey;
        return <button type="button" key={item.key} className={`classifier-rail-item${selected ? " active" : ""}`}
          aria-current={selected ? "page" : undefined} onClick={() => onSelect(item.key)}>
          <span className="classifier-rail-text"><strong>{item.name}</strong><small>{classifierSummary(item)}</small></span>
          <span className={`classifier-dot ${classifierTone(item)}`} aria-hidden="true" />
        </button>;
      })}
    </div>)}
    <button type="button" className={`classifier-rail-new${creating ? " active" : ""}`} aria-pressed={creating} onClick={onNew}><Plus size={15} />New classifier</button>
    <p className="classifier-rail-note">Grouped by the detector label each classifier names.</p>
  </aside>;
}

/** Clone, Turn off or on, and Remove, for the page's header. */
export function ClassifierActions({ classifier, onChanged, onClone, onRemoved }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => { setError(""); }, [classifier.key]);
  async function run(action) {
    setBusy(true);
    try {
      await action();
      setError("");
    } catch (reason) {
      setError(reason.message);
    } finally {
      setBusy(false);
    }
  }
  const toggle = () => run(async () => onChanged(await call(classifierPath(classifier.key), { method: "PATCH", body: { enabled: !classifier.enabled } })));
  const remove = () => {
    if (!window.confirm(`Remove ${classifier.name}? Its tags, its training and the names it gave are deleted for good. Turn it off instead to keep them.`)) return;
    void run(async () => {
      await call(classifierPath(classifier.key), { method: "DELETE" });
      onRemoved(classifier.key);
    });
  };
  return <div className="classifier-actions">
    {error ? <Problem text={error} /> : null}
    <button type="button" disabled={busy} onClick={() => onClone(classifier)}>Clone</button>
    <button type="button" disabled={busy} onClick={() => void toggle()}>{classifier.enabled ? "Turn off" : "Turn on"}</button>
    <button type="button" className="danger" disabled={busy} onClick={remove}>Remove</button>
  </div>;
}

// Classes -------------------------------------------------------------------

/** Upload or remove a class's logo (PNG, JPEG, WebP or SVG up to 256 KB). */
export function LogoControl({ classifier, item, onChanged, compact = false }) {
  const input = useRef(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const path = classifierPath(classifier.key, `/classes/${encodeURIComponent(item.key)}/logo`);
  async function send(method, file = null) {
    setBusy(true);
    try {
      const response = await fetch(path, { method, headers: file ? { "Content-Type": file.type || "application/octet-stream" } : undefined, body: file || undefined });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "The logo could not be saved."));
      setError("");
      onChanged(payload);
    } catch (reason) {
      setError(reason.message);
    } finally {
      setBusy(false);
      if (input.current) input.current.value = "";
    }
  }
  if (compact) {
    return <div className="classifier-logo-cell">
      <button type="button" className="classifier-logo-tile" disabled={busy} onClick={() => input.current?.click()}
        aria-label={`${item.logo ? "Replace" : "Add"} ${item.label} logo`} title={`${item.logo ? "Replace" : "Add"} logo`}>
        {busy ? <LoaderCircle size={14} className="spinning" /> : item.logo ? <img src={logoUrl(classifier.key, item.key, item.logo)} alt="" /> : "logo"}
      </button>
      {item.logo ? <button type="button" className="link-button" disabled={busy} onClick={() => void send("DELETE")} aria-label={`Remove ${item.label} logo`}>Remove</button> : null}
      <input ref={input} type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml" hidden
        onChange={(event) => { const file = event.target.files?.[0]; if (file) void send("PUT", file); }} />
      {error ? <span className="classifier-field-error" role="alert"><CircleAlert size={13} /> {error}</span> : null}
    </div>;
  }
  return <div className="classifier-logo-row">
    {item.logo ? <img className="classifier-chip-picture logo" src={logoUrl(classifier.key, item.key, item.logo)} alt={`${item.label} logo`} /> : null}
    <button type="button" disabled={busy} onClick={() => input.current?.click()} >
      <Upload size={13} />{item.logo ? "Replace logo" : "Add logo"}</button>
    {item.logo ? <button type="button" className="link-button" disabled={busy} onClick={() => void send("DELETE")} aria-label={`Remove ${item.label} logo`}>Remove logo</button> : null}
    <input ref={input} type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml" hidden
      onChange={(event) => { const file = event.target.files?.[0]; if (file) void send("PUT", file); }} />
    {error ? <span className="classifier-card-error" role="alert"><CircleAlert size={13} /> {error}</span> : null}
  </div>;
}

function ClassRow({ classifier, item, otherLabels, named, onChanged }) {
  const [editing, setEditing] = useState(false);
  const [form, setForm] = useState({ label: item.label, prompts: item.prompts.join("\n") });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [tried, setTried] = useState(false);
  const errors = classErrors(form, otherLabels);
  const path = classifierPath(classifier.key, `/classes/${encodeURIComponent(item.key)}`);
  async function send(action) {
    setBusy(true);
    try {
      onChanged(await action());
      setError("");
      return true;
    } catch (reason) {
      setError(reason.message);
      return false;
    } finally {
      setBusy(false);
    }
  }
  async function save() {
    setTried(true);
    if (Object.keys(errors).length) return;
    const body = { label: form.label.trim(), prompts: lines(form.prompts) };
    if (await send(() => call(path, { method: "PATCH", body }))) setEditing(false);
  }
  function archive() {
    if (!window.confirm(`Archive ${item.label}? It stops naming objects. Its tags are kept, and Restore brings it back.`)) return;
    void send(() => call(path, { method: "DELETE" }));
  }
  const count = named ? Number(named[item.key]) || 0 : null;
  return <tr>
    <td><LogoControl classifier={classifier} item={item} onChanged={onChanged} compact /></td>
    {editing ? <>
      <td><label className="classifier-field"><span>Name</span>
        <input value={form.label} maxLength={LIMITS.classLabel} onChange={(event) => setForm({ ...form, label: event.target.value })} />
        {tried ? <Problem text={errors.label} /> : null}</label></td>
      <td><label className="classifier-field"><span>Text prompts, one per line</span>
        <textarea rows={3} value={form.prompts} onChange={(event) => setForm({ ...form, prompts: event.target.value })} />
        {tried ? <Problem text={errors.prompts} /> : null}</label>
        <small className="classifier-field-help">Changing them re-measures the class against your tags.</small></td>
    </> : <>
      <th scope="row">{item.label}</th>
      <td className="classifier-prompts">{item.prompts.join(" · ") || <span className="muted">No text prompts</span>}</td>
    </>}
    <td>{item.visits}</td>
    <td>{count === null ? "—" : count}</td>
    <td className="classifier-row-actions">
      {editing ? <>
        <button type="button" className="primary" disabled={busy} onClick={() => void save()}><Check size={14} />Save</button>
        <button type="button" disabled={busy} onClick={() => { setEditing(false); setTried(false); setForm({ label: item.label, prompts: item.prompts.join("\n") }); }}>Cancel</button>
      </> : <>
        <button type="button" disabled={busy} onClick={() => { setForm({ label: item.label, prompts: item.prompts.join("\n") }); setTried(false); setEditing(true); }} aria-label={`Edit ${item.label}`}>Edit</button>
        <button type="button" disabled={busy} onClick={archive} aria-label={`Archive ${item.label}`}>Archive</button>
      </>}
      <Problem text={error} />
    </td>
  </tr>;
}

function AddClass({ classifier, onChanged }) {
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ label: "", prompts: "" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [tried, setTried] = useState(false);
  const active = classifier.classes.filter((item) => !item.archived);
  const errors = classErrors(form, active.map((item) => item.label));
  const full = active.length >= LIMITS.classes;
  async function add(event) {
    event.preventDefault();
    setTried(true);
    if (Object.keys(errors).length || full) return;
    setBusy(true);
    try {
      // A new key, never an archived class's: adding that key would restore it instead.
      const key = keyFor(form.label, classifier.classes.map((item) => item.key));
      onChanged(await call(classifierPath(classifier.key, "/classes"), { method: "POST", body: { key, label: form.label.trim(), prompts: lines(form.prompts) } }));
      setForm({ label: "", prompts: "" });
      setTried(false);
      setError("");
      setOpen(false);
    } catch (reason) {
      setError(reason.message);
    } finally {
      setBusy(false);
    }
  }
  const hint = full ? `A classifier has at most ${LIMITS.classes} classes.`
    : `A new class names nothing until it has tags from ${classifier.min_visits || 2} visits; its prompts find candidates in Search.`;
  if (!open) {
    return <div className="classifier-form-actions">
      <button type="button" className="primary" disabled={full} onClick={() => setOpen(true)}><Plus size={14} />Add class</button>
      <small className="classifier-field-help">{hint}</small>
    </div>;
  }
  return <form className="classifier-add-class" onSubmit={add}>
    <h3>Add a class</h3>
    <label className="classifier-field"><span>Name</span>
      <input autoFocus value={form.label} maxLength={LIMITS.classLabel} placeholder="e.g. DHL" onChange={(event) => setForm({ ...form, label: event.target.value })} />
      {tried ? <Problem text={errors.label} /> : null}</label>
    <label className="classifier-field"><span>Text prompts, one per line</span>
      <textarea rows={2} value={form.prompts} placeholder="e.g. a yellow DHL delivery van" onChange={(event) => setForm({ ...form, prompts: event.target.value })} />
      {tried ? <Problem text={errors.prompts} /> : null}</label>
    <div className="classifier-form-actions">
      <button type="submit" className="primary" disabled={busy || full}><Plus size={14} />Add class</button>
      <button type="button" disabled={busy} onClick={() => { setOpen(false); setTried(false); setError(""); }}>Cancel</button>
      <small className="classifier-field-help">{hint}</small>
      <Problem text={error} />
    </div>
  </form>;
}

export function ClassesTab({ classifier, named, onChanged }) {
  const active = classifier.classes.filter((item) => !item.archived);
  const archived = classifier.classes.filter((item) => item.archived);
  const [restoring, setRestoring] = useState("");
  const [error, setError] = useState("");
  async function restore(item) {
    if (active.some((entry) => entry.label.trim().toLowerCase() === item.label.trim().toLowerCase())) {
      setError(`Another class is already named ${item.label}. Rename it before restoring this one.`);
      return;
    }
    setRestoring(item.key);
    try {
      onChanged(await call(classifierPath(classifier.key, "/classes"), { method: "POST", body: { key: item.key, label: item.label, prompts: item.prompts } }));
      setError("");
    } catch (reason) {
      setError(reason.message);
    } finally {
      setRestoring("");
    }
  }
  const other = classifier.other_tags?.visits || 0;
  return <section className="classifier-manage">
    <div className="classifier-table-wrap">
      <table className="classifier-classes">
        <thead><tr><th scope="col">Logo</th><th scope="col">Class</th><th scope="col">Text prompts</th><th scope="col">Tagged</th><th scope="col">Named</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
        <tbody>
          {active.map((item) => <ClassRow key={item.key} classifier={classifier} item={item} named={named} onChanged={onChanged}
            otherLabels={active.filter((entry) => entry.key !== item.key).map((entry) => entry.label)} />)}
          <tr className="classifier-not-row">
            <td><span className="classifier-logo-tile" aria-hidden="true">–</span></td>
            <th scope="row">{notLabel(classifier)}<small>Always present</small></th>
            <td className="classifier-prompts">{classifier.background === "auto"
              ? "From the other text prompts in Settings"
              : "Learned from “Not any of these” tags"}</td>
            <td>{other}</td><td>—</td><td />
          </tr>
        </tbody>
      </table>
    </div>
    <AddClass classifier={classifier} onChanged={onChanged} />
    {archived.length ? <div className="classifier-archived">
      <h3>Archived</h3>
      <ul>{archived.map((item) => <li key={item.key}>
        <span><strong>{item.label}</strong> <small>{item.visits} tagged visits kept</small></span>
        <button type="button" disabled={Boolean(restoring)} onClick={() => void restore(item)}>
          {restoring === item.key ? <LoaderCircle size={14} className="spinning" /> : <RotateCcw size={14} />}Restore</button>
      </li>)}</ul>
      <Problem text={error} />
    </div> : null}
  </section>;
}

// Settings --------------------------------------------------------------------

function LabelsField({ labels, onChange, error }) {
  const [text, setText] = useState("");
  const add = () => {
    const next = parseLabels([...labels, ...parseLabels(text)]);
    onChange(next);
    setText("");
  };
  return <div className="classifier-field">
    <span id="classifier-labels-name">Detector labels</span>
    <div className="classifier-labels" role="group" aria-labelledby="classifier-labels-name">
      {labels.map((label) => <span key={label} className="classifier-label-chip">{label}
        <button type="button" aria-label={`Remove ${label}`} onClick={() => onChange(labels.filter((item) => item !== label))}>×</button></span>)}
      <input value={text} placeholder={labels.length ? "Add a label" : "e.g. car"} aria-label="Add a detector label"
        onChange={(event) => setText(event.target.value)}
        onKeyDown={(event) => { if ((event.key === "Enter" || event.key === ",") && text.trim()) { event.preventDefault(); add(); } }}
        onBlur={() => { if (text.trim()) add(); }} />
    </div>
    <small className="classifier-field-help">As the detector names them, up to {LIMITS.labels}. Vehicles are “car”: the detector has no truck or bus.</small>
    <Problem text={error} />
  </div>;
}

export function SettingsTab({ classifier, onChanged }) {
  const [form, setForm] = useState(() => settingsForm(classifier));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  // A change saved elsewhere (Turn off, a class edit) starts the form again from what is
  // stored, unless it has unsaved edits: those stay. The tab is keyed by classifier.
  const storedRef = useRef(classifier);
  useEffect(() => {
    const before = storedRef.current;
    storedRef.current = classifier;
    if (before === classifier) return;
    setForm((current) => (settingsChanges(before, current) ? current : settingsForm(classifier)));
  }, [classifier]);
  const errors = settingsErrors(form, classifier.background);
  const changes = settingsChanges(classifier, form);
  const labelsChanged = Boolean(changes?.labels);
  async function save(event) {
    event.preventDefault();
    if (!changes || Object.keys(errors).length) return;
    setBusy(true);
    try {
      onChanged(await call(classifierPath(classifier.key), { method: "PATCH", body: changes }));
      setError("");
      setSaved(true);
    } catch (reason) {
      setError(reason.message);
    } finally {
      setBusy(false);
    }
  }
  const update = (patch) => { setForm((current) => ({ ...current, ...patch })); setSaved(false); };
  return <form className="classifier-manage classifier-settings" onSubmit={save}>
    <div className="classifier-settings-grid">
      <section className="classifier-card">
        <h3>What it names</h3>
        <label className="classifier-field"><span>Name</span>
          <input value={form.name} maxLength={LIMITS.name} onChange={(event) => update({ name: event.target.value })} /><Problem text={errors.name} /></label>
        <LabelsField labels={parseLabels(form.labels)} onChange={(labels) => update({ labels })} error={errors.labels} />
        <label className="classifier-field"><span>Summary noun</span>
          <input value={form.noun} maxLength={LIMITS.noun} onChange={(event) => update({ noun: event.target.value })} />
          <small className="classifier-field-help">Incident summaries read “FedEx {form.noun || parseLabels(form.labels)[0] || "car"} observed”.</small>
          <Problem text={errors.noun} /></label>
      </section>
      <section className="classifier-card">
        <h3>Matching</h3>
        <label className="classifier-field"><span>Smallest crop side (px)</span>
          <input type="number" min={LIMITS.minSide[0]} max={LIMITS.minSide[1]} step="1" value={form.minSide} onChange={(event) => update({ minSide: event.target.value })} />
          <small className="classifier-field-help">Smaller crops are too blurry to name.</small><Problem text={errors.minSide} /></label>
        <div className="classifier-field"><span>“{notLabel(classifier)}”</span>
          <p className="classifier-field-value">{classifier.background === "auto"
            ? "Text prompts only: the other text prompts below."
            : "Learned from “Not any of these” tags, with the other text prompts below as a start."}</p>
          <small className="classifier-field-help">Chosen when the classifier was created.</small></div>
        <label className="classifier-field"><span>Other text prompts, one per line</span>
          <textarea rows={4} value={form.otherPrompts} onChange={(event) => update({ otherPrompts: event.target.value })} />
          <small className="classifier-field-help">What else shows up under these labels, such as “a parked sedan”.</small>
          <Problem text={errors.otherPrompts} /></label>
      </section>
      <section className="classifier-card">
        <h3>About</h3>
        <dl className="classifier-facts">
          <dt>Key</dt><dd><code>{classifier.key}</code></dd>
          <dt>State</dt><dd>{classifier.state === "active" ? "On" : classifier.state === "smart_search_off" ? "Paused: Smart Search or object classifiers are off" : "Off"}</dd>
          <dt>Learns after</dt><dd>Tags from {classifier.min_visits || 2} visits per class</dd>
        </dl>
      </section>
    </div>
    <div className="classifier-save-bar">
      <span>{changes ? `Unsaved: ${Object.keys(changes).map((key) => ({ name: "name", labels: "labels", noun: "noun", other_prompts: "other text prompts", min_side: "smallest crop" })[key]).join(", ")}`
        : saved ? "Saved." : "No changes."}
        {labelsChanged ? " Changing labels re-checks the crops and drops names on labels you remove." : ""}</span>
      <Problem text={error} />
      <button type="button" disabled={!changes || busy} onClick={() => { setForm(settingsForm(classifier)); setError(""); }}>Discard</button>
      <button type="submit" className="primary" disabled={!changes || busy || Object.keys(errors).length > 0}>{busy ? <LoaderCircle size={14} className="spinning" /> : null}Save</button>
    </div>
  </form>;
}

// New classifier ----------------------------------------------------------------

const STEPS = [
  [1, "What to name", "Name and detector labels"],
  [2, "Classes", "Names and text prompts"],
  [3, "“Not any of these”", "Tags or prompts"],
  [4, "Review and create", "Then tag a few visits"],
];

/** Smart Search for a class's descriptions over the default window: crops of the draft's labels. */
const PREVIEW_DELAY_MS = 450;

function ClassPreview({ item, labels }) {
  const [state, setState] = useState({ busy: false, ids: [], error: "", query: "" });
  const [status, setStatus] = useState(undefined); // undefined until read; null when it could not be
  useEffect(() => {
    let current = true;
    call("/api/semantic-search/status").then((body) => { if (current) setStatus(body); }, () => { if (current) setStatus(null); });
    return () => { current = false; };
  }, []);
  const days = effectiveSemanticSearchPeriod(null, status);
  const prompt = lines(item?.prompts)[0] || "";
  const labelsKey = labels.join(",");
  useEffect(() => {
    if (!prompt || !labels.length) { setState({ busy: false, ids: [], error: "", query: "" }); return undefined; }
    if (status === undefined) return undefined;
    let current = true;
    setState((value) => ({ ...value, busy: true, error: "", query: prompt }));
    // One search when typing pauses, not one per keystroke.
    const timer = setTimeout(async () => {
      try {
        const startAt = semanticSearchStartAt(days, Date.now(), status);
        const found = await call("/api/semantic-search", { method: "POST", body: { query: prompt, object_labels: labels, limit: 30, ...(startAt ? { start_at: startAt } : {}) } });
        if (current) setState({ busy: false, ids: hitObservationIds(found.results, labels).slice(0, 9), error: "", query: prompt });
      } catch (reason) {
        if (current) setState({ busy: false, ids: [], error: reason.message, query: prompt });
      }
    }, PREVIEW_DELAY_MS);
    return () => { current = false; clearTimeout(timer); };
    // Run for a class's first prompt, not for every keystroke elsewhere.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prompt, labelsKey, status]);
  if (!item) return <p className="classifier-field-help">Click a class to see what its text prompts find.</p>;
  return <>
    <h3>{String(item.label || "").trim() ? <>What “{String(item.label).trim()}” finds</> : "What this class finds"}</h3>
    <p className="classifier-field-help">Smart Search on {labels.join(", ") || "the labels'"} crops from {days ? `the ${semanticSearchPeriodLabel(days).toLowerCase()}` : "all time"}, for checking the prompts. Nothing is tagged yet.</p>
    {state.busy ? <p className="classifier-field-help" role="status"><LoaderCircle size={13} className="spinning" /> Searching…</p> : null}
    <Problem text={state.error} />
    {!state.busy && !state.error && prompt ? (state.ids.length
      ? <div className="classifier-preview-grid">{state.ids.map((id) => <img key={id} src={cropUrl(id)} alt="" loading="lazy" />)}</div>
      : <p className="classifier-field-help">Nothing found. Try other words, or check the detector labels.</p>) : null}
    {!prompt ? <p className="classifier-field-help">Type a text prompt to see what it finds.</p> : null}
    <p className="classifier-field-help">Mostly wrong? Make the prompts more specific: colour, logo, shape.</p>
  </>;
}

export function NewClassifierForm({ initial, clonedFrom = "", takenKeys, onCancel, onCreated }) {
  const [draft, setDraft] = useState(initial);
  const [step, setStep] = useState(1);
  const [tried, setTried] = useState(0); // the step whose errors are shown
  const [preview, setPreview] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const errors = useMemo(() => draftErrors(draft, step), [draft, step]);
  const shown = tried === step ? errors : {};
  const labels = parseLabels(draft.labels);
  const update = (patch) => setDraft((current) => ({ ...current, ...patch }));
  const setClass = (index, patch) => update({ classes: draft.classes.map((item, at) => (at === index ? { ...item, ...patch } : item)) });
  function next() {
    setTried(step);
    if (Object.keys(errors).length) return;
    setTried(0);
    setStep(step + 1);
  }
  async function create() {
    const all = draftErrors(draft, 4);
    if (Object.keys(all).length) {
      // Back to the first step with a problem.
      const first = Object.keys(all).some((key) => ["name", "labels", "noun", "minSide"].includes(key)) ? 1
        : Object.keys(all).some((key) => key.startsWith("class")) ? 2 : 3;
      setStep(first);
      setTried(first);
      return;
    }
    setBusy(true);
    try {
      const body = createRequest(draft, takenKeys);
      const created = await call("/api/object-classifiers", { method: "POST", body });
      onCreated(created);
    } catch (reason) {
      setError(reason.message);
    } finally {
      setBusy(false);
    }
  }
  const request = createRequest(draft, takenKeys);
  return <section className="classifier-new" aria-labelledby="classifier-new-title">
    <header className="classifier-new-head">
      <button type="button" onClick={onCancel}><ChevronLeft size={15} />Classifiers</button>
      <h1 id="classifier-new-title">{clonedFrom ? `Clone ${clonedFrom}` : "New classifier"}</h1>
      <span className="classifier-field-help">{clonedFrom ? "Names and text prompts are copied; tags and logos are not." : "Nothing is saved until you create it."}</span>
    </header>
    <div className="classifier-new-body">
      <ol className="classifier-steps" aria-label="Steps">
        {STEPS.map(([number, title, hint]) => <li key={number} aria-current={number === step ? "step" : undefined} className={number < step ? "done" : number === step ? "active" : ""}>
          <button type="button" disabled={number > step} onClick={() => { setTried(0); setStep(number); }}>
            <span className="classifier-step-number">{number < step ? <Check size={13} aria-label="done" /> : number}</span>
            <span><strong>{title}</strong><small>{number === 1 && step > 1 ? `${draft.name.trim()} · ${labels.join(", ")}` : hint}</small></span>
          </button>
        </li>)}
      </ol>

      <div className="classifier-new-main">
        {step === 1 ? <>
          <h2>What to name</h2>
          <p className="classifier-field-help">A classifier names one kind of detected object more exactly: which carrier a car is, which uniform a person wears.</p>
          <label className="classifier-field"><span>Name</span>
            <input value={draft.name} maxLength={LIMITS.name} placeholder="e.g. Delivery vehicle" onChange={(event) => update({ name: event.target.value })} />
            <Problem text={shown.name} /></label>
          <LabelsField labels={labels} onChange={(value) => update({ labels: value })} error={shown.labels} />
          <label className="classifier-field"><span>Summary noun (optional)</span>
            <input value={draft.noun} maxLength={LIMITS.noun} placeholder={labels[0] || "car"} onChange={(event) => update({ noun: event.target.value })} />
            <small className="classifier-field-help">Incident summaries read “FedEx {draft.noun.trim() || labels[0] || "car"} observed”.</small>
            <Problem text={shown.noun} /></label>
          <label className="classifier-field"><span>Smallest crop side (px)</span>
            <input type="number" min={LIMITS.minSide[0]} max={LIMITS.minSide[1]} value={draft.minSide} onChange={(event) => update({ minSide: event.target.value })} />
            <Problem text={shown.minSide} /></label>
        </> : null}

        {step === 2 ? <>
          <h2>Classes</h2>
          <p className="classifier-field-help">Each class is a name plus a few descriptions of how it looks. Up to {LIMITS.classes} classes, {LIMITS.prompts} prompts each.</p>
          <Problem text={shown.classes} />
          {draft.classes.map((item, index) => <div key={index} className={`classifier-draft-class${preview === index ? " previewing" : ""}`}
            onFocus={() => setPreview(index)} onClick={() => setPreview(index)}>
            <label className="classifier-field"><span>Class name</span>
              <input value={item.label} maxLength={LIMITS.classLabel} placeholder={index ? "e.g. UPS" : "e.g. FedEx"} onChange={(event) => setClass(index, { label: event.target.value })} />
              <Problem text={shown[`class.${index}.label`]} /></label>
            <label className="classifier-field"><span>Text prompts, one per line</span>
              <textarea rows={2} value={item.prompts} placeholder={index ? "e.g. a brown UPS delivery truck" : "e.g. a white van with a purple and orange logo"} onChange={(event) => setClass(index, { prompts: event.target.value })} />
              <Problem text={shown[`class.${index}.prompts`]} /></label>
            <div className="classifier-draft-class-actions">
              <button type="button" disabled={draft.classes.length < 2} aria-label={`Remove ${item.label.trim() || `class ${index + 1}`}`}
                onClick={(event) => { event.stopPropagation(); update({ classes: draft.classes.filter((_, at) => at !== index) }); setPreview(0); setTried(0); }}>×</button>
            </div>
          </div>)}
          <button type="button" className="classifier-dashed" disabled={draft.classes.length >= LIMITS.classes}
            onClick={() => update({ classes: [...draft.classes, { label: "", prompts: "" }] })}><Plus size={14} />Add class</button>
        </> : null}

        {step === 3 ? <>
          <h2>“Not any of these”</h2>
          <p className="classifier-field-help">Most detected {labels.length ? `${labels.join(" or ")} objects` : "objects"} will be none of your classes. Choose how the classifier learns what they look like.</p>
          <fieldset className="classifier-choice">
            <legend className="sr-only">How it learns “not any of these”</legend>
            <label><input type="radio" name="background" checked={draft.background === "tagged"} onChange={() => update({ background: "tagged" })} />
              <span><strong>Learned from tags</strong><small>You tag some visits “Not any of these”, from 2 visits or more. Best when the classes look alike.</small></span></label>
            <label><input type="radio" name="background" checked={draft.background === "auto"} onChange={() => update({ background: "auto" })} />
              <span><strong>Text prompts only</strong><small>Uses the prompts below; nothing to tag. Can’t be changed later.</small></span></label>
          </fieldset>
          <label className="classifier-field"><span>Other text prompts, one per line{draft.background === "tagged" ? " (optional)" : ""}</span>
            <textarea rows={4} value={draft.otherPrompts} placeholder={`e.g. a parked ${labels[0] || "car"}`} onChange={(event) => update({ otherPrompts: event.target.value })} />
            <Problem text={shown.otherPrompts} /></label>
        </> : null}

        {step === 4 ? <>
          <h2>Review and create</h2>
          <dl className="classifier-facts">
            <dt>Name</dt><dd>{request.name} <code>{request.key}</code></dd>
            <dt>Names</dt><dd>{request.labels.join(", ")} objects, crops at least {request.min_side} px</dd>
            <dt>Classes</dt><dd>{request.classes.map((item) => item.label).join(", ")}</dd>
            <dt>Not any of these</dt><dd>{request.background === "auto" ? "Text prompts only" : "Learned from tags"}{request.other_prompts.length ? ` · ${request.other_prompts.length} other text prompts` : ""}</dd>
          </dl>
          <label className="classifier-check"><input type="checkbox" checked={draft.enabled} onChange={(event) => update({ enabled: event.target.checked })} />
            Turn it on now: it names live incidents once classes have tags, and works through the archive in the background.</label>
          <Problem text={error} />
        </> : null}

        <div className="classifier-form-actions classifier-new-nav">
          {step > 1 ? <button type="button" onClick={() => { setTried(0); setStep(step - 1); }}>Back</button> : <button type="button" onClick={onCancel}>Cancel</button>}
          <span className="classifier-spacer" />
          {step < 4 ? <button type="button" className="primary" onClick={next}>Next: {STEPS[step][1]}</button>
            : <button type="button" className="primary" disabled={busy} onClick={() => void create()}>{busy ? <LoaderCircle size={14} className="spinning" /> : <Check size={14} />}Create classifier</button>}
        </div>
      </div>

      <aside className="classifier-new-aside" aria-label={step === 2 ? "Preview" : "What happens next"}>
        {step === 2 ? <ClassPreview item={draft.classes[preview]} labels={labels} /> : null}
        <div className="classifier-after">
          <h3>After you create it</h3>
          <p className="classifier-field-help">It names nothing until a class has tags from 2 visits. The Search tab opens with the first class’s prompt, ready to tag.</p>
          <p className="classifier-field-help">{step === 2 ? "The archive is named in the background once it is on."
            : "Classes, prompts, logos and settings can all be changed later on its Classes and Settings tabs."}</p>
        </div>
      </aside>
    </div>
  </section>;
}
