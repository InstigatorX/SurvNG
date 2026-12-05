// Pure helpers for the Classifier page (frontend/src/classifier/ClassifierPage.jsx).

/** Strip key of the "Ignored" chip; never a class key (those match [a-z0-9]). */
export const IGNORED = "__ignored";

/** Observation ids of Smart Search hits on the classifier's labels, in rank order, once each. */
export function hitObservationIds(results, labels) {
  const wanted = new Set((labels || []).map((label) => String(label).toLowerCase()));
  const ids = [];
  for (const result of results || []) {
    const evidence = result?.evidence || {};
    const id = evidence.observation_id;
    if (!id || ids.includes(id)) continue;
    if (wanted.size && !wanted.has(String(evidence.object_label || "").toLowerCase())) continue;
    ids.push(id);
  }
  return ids;
}

/** "Not a delivery vehicle": the "Not any of these" answer in the classifier's words. */
export function notLabel(classifier) {
  const name = String(classifier?.name || "").trim().toLowerCase();
  if (!name) return "None of these";
  return `Not ${/^[aeiou]/.test(name) ? "an" : "a"} ${name}`;
}

/**
 * The visit's state for one line of text: its tag, else its class, else its hint.
 * ``guess`` is the class the card offers as its one-click answer (null when tagged or unknown).
 */
export function visitState(visit, classes, classifier = null) {
  const labels = new Map((classes || []).map((item) => [item.key, item.label]));
  const name = (key) => labels.get(key) || key;
  const objects = visit?.objects || [];
  const tagged = objects.find((item) => item.tag !== null && item.tag !== undefined);
  if (tagged) {
    return { kind: "tagged", key: tagged.tag, guess: null, text: tagged.tag ? `Tagged ${name(tagged.tag)}` : `Tagged: ${notLabel(classifier).toLowerCase()}` };
  }
  if (objects.some((item) => item.ignored)) return { kind: "ignored", key: null, guess: null, text: "Ignored" };
  const named = objects.find((item) => item.class && labels.has(item.class));
  if (named) {
    return { kind: "named", key: named.class, guess: named.class, text: named.status === "confirmed" ? `Named ${name(named.class)}` : `Probably ${name(named.class)}` };
  }
  if (visit?.hint && labels.has(visit.hint)) return { kind: "hint", key: visit.hint, guess: visit.hint, text: `Looks like ${name(visit.hint)}` };
  return { kind: "none", key: null, guess: null, text: "" };
}

/** Visits a search starts with ticked: those not tagged or ignored yet, so an answer is never replaced by accident. */
export function defaultSelection(visits) {
  return new Set((visits || []).filter((visit) => !(visit.objects || []).some((item) => (item.tag !== null && item.tag !== undefined) || item.ignored))
    .map((visit) => visit.incident_id));
}

/** Object ids of the selected visits, once each. */
export function selectedObjectIds(visits, selected) {
  const ids = [];
  for (const visit of visits || []) {
    if (!selected?.has(visit.incident_id)) continue;
    for (const item of visit.objects || []) if (!ids.includes(item.object_id)) ids.push(item.object_id);
  }
  return ids;
}

/** One chip of the progress strip per class, then the "not any of these" chip.
 * ``named``: objects the classifier names per class, from the status line. */
export function progressChips(classifier, named = null) {
  const minVisits = Number(classifier?.min_visits) || 2;
  const chips = (classifier?.classes || []).filter((item) => !item.archived).map((item) => {
    const visits = Number(item.visits) || 0;
    const learned = Boolean(item.in_probe);
    const text = learned ? `Learning from ${visits} ${visits === 1 ? "visit" : "visits"}`
      : visits >= minVisits ? `${visits} visits · updating`
        : `${visits} of ${minVisits} visits`;
    const count = named ? Number(named[item.key]) || 0 : null;
    return {
      key: item.key, label: item.label, learned, text, prompt: item.prompts?.[0] || item.label,
      named: count === null ? "" : `${count} ${noun(classifier, count)} named`,
    };
  });
  const other = Number(classifier?.other_tags?.visits) || 0;
  chips.push({ key: "", label: notLabel(classifier), learned: false, text: `${other} ${other === 1 ? "visit" : "visits"}`, prompt: "", named: "" });
  const ignored = Number(classifier?.ignored?.visits) || 0;
  chips.push({ key: IGNORED, label: "Ignored", learned: false, text: `${ignored} ${ignored === 1 ? "visit" : "visits"}`, prompt: "", named: "" });
  return chips;
}

/** Classifiers grouped by their first detector label, for the page's sub-sections. */
export function classifierSections(classifiers) {
  const sections = new Map();
  for (const classifier of classifiers || []) {
    const label = String(classifier.labels?.[0] || "other");
    if (!sections.has(label)) sections.set(label, []);
    sections.get(label).push(classifier);
  }
  return [...sections.entries()].map(([label, items]) => ({ label, title: label.charAt(0).toUpperCase() + label.slice(1), classifiers: items }));
}

/** Remove the visits whose objects were all tagged, after a tag. */
export function withoutTagged(visits, taggedObjectIds) {
  const done = new Set(taggedObjectIds || []);
  return (visits || []).filter((visit) => !(visit.objects || []).every((item) => done.has(item.object_id)));
}

/** "vehicle"/"vehicles": the last word of the classifier's name, for counts. */
function noun(classifier, count) {
  const word = String(classifier?.name || "").trim().split(/\s+/).at(-1)?.toLowerCase() || "object";
  return count === 1 ? word : `${word}s`;
}

const PROGRESS_SAMPLES = 20; // 5 minutes of 15-second polls

/** Re-walk progress samples for an estimate: a drop means a new re-walk started. */
export function addProgressSample(samples, fraction, at) {
  const last = samples?.at(-1);
  if (!Number.isFinite(fraction)) return samples || [];
  if (last && fraction < last.fraction) return [{ fraction, at }];
  return [...(samples || []), { fraction, at }].slice(-PROGRESS_SAMPLES);
}

/** Seconds the re-walk still needs at its recent pace; null until it has moved. */
export function remainingSeconds(samples) {
  if (!samples || samples.length < 2) return null;
  const first = samples[0];
  const last = samples.at(-1);
  const seconds = (last.at - first.at) / 1000;
  const rate = seconds > 0 ? (last.fraction - first.fraction) / seconds : 0;
  return rate > 0 ? (1 - last.fraction) / rate : null;
}

/** "about 8 min left", in whole minutes or hours. */
export function timeLeftText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 90) return "about a minute left";
  if (seconds < 90 * 60) return `about ${Math.round(seconds / 60)} min left`;
  const hours = Math.round(seconds / 360) / 10;
  return `about ${hours} h left`;
}

/**
 * The status line: what training is doing now, in one line.
 * ``kind`` is busy (something is under way), done, or warn.
 */
export function trainingStatusLine(status, { secondsLeft = null, timeText = (value) => value } = {}) {
  if (!status) return null;
  switch (status.state) {
    case "disabled": return { kind: "warn", text: "Object classifiers are turned off, so nothing trains." };
    case "waiting_for_smart_search": return { kind: "busy", text: "Waiting for Smart Search to load" };
    case "stopped": return { kind: "warn", text: "Training is not running" };
    case "error": return { kind: "warn", text: "Training ran into a problem; it tries again by itself" };
    default: break;
  }
  const wait = status.training_in;
  if (wait !== null && wait !== undefined) {
    return { kind: "busy", text: wait >= 1 ? `New tags · training in ${Math.ceil(wait)} s` : "Training on the new tags…" };
  }
  if (status.state === "preparing") return { kind: "busy", text: "Training on the new tags…" };
  const scoring = status.scoring;
  if (scoring && !scoring.done) {
    const left = timeLeftText(secondsLeft);
    return { kind: "busy", text: `Updating past visits · ${Math.floor((Number(scoring.fraction) || 0) * 100)}%${left ? ` · ${left}` : ""}` };
  }
  return { kind: "done", text: status.trained_at ? `Up to date · trained ${timeText(status.trained_at)}` : "Up to date" };
}

/** Milliseconds to the next status poll: sooner when training is about to start. */
export function nextStatusPoll(status) {
  const wait = status?.training_in;
  if (wait === null || wait === undefined) return 15000;
  return Math.min(15000, Math.max(2000, (wait + 1) * 1000));
}

/**
 * Card errors after a tag: each touched visit loses its old error, and one
 * with a failed object shows why ("Could not tag: …").
 */
export function visitErrors(current, touchedVisits, failed) {
  const next = new Map(current || []);
  const reasons = new Map((failed || []).map((item) => [item.object_id, item.detail]));
  for (const visit of touchedVisits || []) {
    const reason = (visit.objects || []).map((item) => reasons.get(item.object_id)).find(Boolean);
    if (reason) next.set(visit.incident_id, `Could not tag: ${reason}`);
    else next.delete(visit.incident_id);
  }
  return next;
}
