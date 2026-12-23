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
 * Class and hint come from the pictured objects only: those are what an answer tags.
 */
export function visitState(visit, classes, classifier = null) {
  const labels = new Map((classes || []).map((item) => [item.key, item.label]));
  const name = (key) => labels.get(key) || key;
  const objects = visit?.objects || [];
  const shown = new Set(visitObjectIds(visit));
  const pictured = objects.filter((item) => shown.has(item.object_id));
  const tagged = objects.find((item) => item.tag !== null && item.tag !== undefined);
  if (tagged) {
    return { kind: "tagged", key: tagged.tag, guess: null, text: tagged.tag ? `Tagged ${name(tagged.tag)}` : `Tagged: ${notLabel(classifier).toLowerCase()}` };
  }
  if (objects.some((item) => item.ignored)) return { kind: "ignored", key: null, guess: null, text: "Ignored" };
  // Another object of the visit has an answer: maybe this same vehicle, maybe not.
  const other = visit?.answered ? "another object here is answered" : "";
  const withOther = (state) => (other ? { ...state, text: state.text ? `${state.text} · ${other}` : other.charAt(0).toUpperCase() + other.slice(1) } : state);
  const named = pictured.find((item) => item.class && labels.has(item.class));
  if (named) {
    return withOther({ kind: "named", key: named.class, guess: named.class, text: named.status === "confirmed" ? `Named ${name(named.class)}` : `Probably ${name(named.class)}` });
  }
  // Objects carry their own hint; the visit's is a fallback for data without one.
  const hinted = pictured.filter((item) => item.hint && labels.has(item.hint))
    .sort((a, b) => (Number(b.hint_score) || 0) - (Number(a.hint_score) || 0))[0];
  const hint = hinted ? hinted.hint : pictured.some((item) => item.hint !== undefined) ? null : visit?.hint;
  if (hint && labels.has(hint)) return withOther({ kind: "hint", key: hint, guess: hint, text: `Looks like ${name(hint)}` });
  return withOther({ kind: "none", key: null, guess: null, text: "" });
}

const hasAnswer = (item) => (item.tag !== null && item.tag !== undefined) || Boolean(item.ignored);

/**
 * Visits a search starts with ticked: none of their objects answered yet, so an
 * answer is never replaced by accident. A visit where another object has an
 * answer (``answered``: perhaps the same vehicle) is left for a deliberate tick.
 */
export function defaultSelection(visits) {
  return new Set((visits || []).filter((visit) => !visit.alternate_match && !visit.answered && !(visit.objects || []).some(hasAnswer))
    .map((visit) => visit.incident_id));
}

/** A refreshed search may now show a different matching object from the same
 * incident. A tick belongs only to the objects the operator actually saw. */
export function retainedSelection(previous, visits, selected) {
  const shown = new Map(previous.map((visit) => [visit.incident_id, visit]));
  return new Set(visits.filter((visit) => {
    const before = shown.get(visit.incident_id);
    if (!selected.has(visit.incident_id) || !before) return false;
    if ((visit.alternate_match && !before.alternate_match) || (visit.answered && !before.answered)) return false;
    const earlier = new Set(visitObjectIds(before));
    const current = visitObjectIds(visit);
    return current.length === earlier.size && current.every((id) => earlier.has(id));
  }).map((visit) => visit.incident_id));
}

/** Up to ``count`` pictures of a visit, across its objects, largest first per object. */
export function visitCrops(visit, count = 4) {
  return pictured(visit, count).crops;
}

/**
 * Object ids a card's answer applies to: those with a picture on the card. A
 * visit with more objects than pictures leaves the rest for after the tag,
 * when they are listed again; nothing is tagged unseen.
 */
export function visitObjectIds(visit, count = 4) {
  return pictured(visit, count).objectIds;
}

function pictured(visit, count) {
  const crops = [];
  const objectIds = [];
  const objects = visit?.objects || [];
  const lists = objects.map((item) => [...(item.crops || [])]);
  // One from each object in turn, so a second vehicle is not pushed out by the first.
  while (crops.length < count && lists.some((list) => list.length)) {
    lists.forEach((list, position) => {
      if (!list.length || crops.length >= count) return;
      crops.push(list.shift());
      const id = objects[position].object_id;
      if (!objectIds.includes(id)) objectIds.push(id);
    });
  }
  return { crops, objectIds };
}

/**
 * Object ids of the selected visits, once each. ``pictured`` (a new answer):
 * only those their pictures show; otherwise (removing a tag, stopping an
 * ignore) every object, so nothing is left behind.
 */
export function selectedObjectIds(visits, selected, { pictured = true } = {}) {
  const ids = [];
  for (const visit of visits || []) {
    if (!selected?.has(visit.incident_id)) continue;
    const objects = pictured ? visitObjectIds(visit) : (visit.objects || []).map((item) => item.object_id);
    for (const id of objects) if (!ids.includes(id)) ids.push(id);
  }
  return ids;
}

/** The search summary's selection clause: how many visits start ticked, and why not the rest. */
export function tickedText(visits, target = null) {
  const total = (visits || []).length;
  if (!total) return "";
  const ticked = defaultSelection(visits).size;
  if (visits.some((visit) => visit.alternate_match)) {
    return " · Alternate matches start unticked. Check the pictured object before tagging.";
  }
  const untick = `untick any that ${target ? `are not ${target.label}` : "are wrong"}`;
  if (ticked === total) return ` · ticked: ${untick}`;
  if (!ticked) return " · none ticked: each has another object already answered";
  return ` · ${ticked} ticked (the rest have another object already answered): ${untick}`;
}

/** One chip of the progress strip per class, then the "not any of these" chip.
 * ``named``: objects the classifier names per class, from the status line. */
export function progressChips(classifier, named = null) {
  const minVisits = Number(classifier?.min_visits) || 2;
  const chips = (classifier?.classes || []).filter((item) => !item.archived).map((item) => {
    const visits = Number(item.visits) || 0;
    const learned = Boolean(item.in_probe);
    const text = learned ? `${visits} ${visits === 1 ? "visit" : "visits"}`
      : visits >= minVisits ? `${visits} visits · learning`
        : `${visits} of ${minVisits} visits`;
    const count = named ? Number(named[item.key]) || 0 : null;
    return {
      key: item.key, label: item.label, learned, text, prompt: item.prompts?.[0] || item.label,
      named: count === null ? "" : `${count} named`,
      example: item.example || null,
      logo: item.logo || null,
    };
  });
  const other = Number(classifier?.other_tags?.visits) || 0;
  chips.push({ key: "", label: notLabel(classifier), learned: false, text: `${other} ${other === 1 ? "visit" : "visits"}`, prompt: "", named: "", example: classifier?.other_example || null });
  const ignored = Number(classifier?.ignored?.visits) || 0;
  chips.push({ key: IGNORED, label: "Ignored", learned: false, text: `${ignored} ${ignored === 1 ? "visit" : "visits"}`, prompt: "", named: "", example: null });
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
    return { kind: "busy", text: wait >= 1 ? `New tags · training in ${countdownText(wait)}` : "Training on the new tags…" };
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

/**
 * Search results without what is already answered: objects tagged or ignored are
 * dropped, and a visit with nothing left goes. A visit whose other objects are
 * answered (``answered``) keeps its unanswered ones: they may be a different
 * vehicle, so they stay taggable (defaultSelection leaves them unticked).
 * ``hidden`` counts the visits that went.
 */
export function withoutAnswered(visits) {
  const kept = [];
  let hidden = 0;
  for (const visit of visits || []) {
    const objects = (visit.objects || []).filter((item) => !hasAnswer(item));
    if (objects.length) kept.push(objects.length === (visit.objects || []).length ? visit : { ...visit, objects });
    else hidden += 1;
  }
  return { visits: kept, hidden };
}

/**
 * One listing from pages fetched by offset: visits in order, each incident once
 * (a page boundary can shift between requests), with the last page's total.
 */
export function mergeVisitPages(pages) {
  const seen = new Set();
  const visits = [];
  for (const page of pages || []) {
    for (const visit of page?.visits || []) {
      if (seen.has(visit.incident_id)) continue;
      seen.add(visit.incident_id);
      visits.push(visit);
    }
  }
  const last = (pages || []).at(-1) || {};
  return { total: Number(last.total) || visits.length, has_more: Boolean(last.has_more), visits };
}

/** "45 s" or "1:45". */
export function countdownText(seconds) {
  const whole = Math.ceil(Math.max(0, Number(seconds) || 0));
  return whole < 60 ? `${whole} s` : `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/** The status as of ``elapsedSeconds`` after it was read: the retrain countdown keeps going between polls. */
export function liveStatus(status, elapsedSeconds) {
  if (!status || status.training_in === null || status.training_in === undefined) return status;
  return { ...status, training_in: Math.max(0, status.training_in - Math.max(0, elapsedSeconds || 0)) };
}

/**
 * The colour-coded bar under the tabs: ``kind`` wait (countdown to the retrain),
 * train, score (re-walking past crops), done, or warn; ``fraction`` fills it.
 */
export function trainingBar(status) {
  if (!status) return { kind: "idle", fraction: 0 };
  if (["disabled", "stopped", "error"].includes(status.state)) return { kind: "warn", fraction: 1 };
  if (status.state === "waiting_for_smart_search") return { kind: "train", fraction: 1 };
  const wait = status.training_in;
  if (wait !== null && wait !== undefined) {
    const delay = Number(status.training_delay) || 120;
    return wait >= 1 ? { kind: "wait", fraction: Math.min(1, Math.max(0, 1 - wait / delay)) } : { kind: "train", fraction: 1 };
  }
  if (status.state === "preparing") return { kind: "train", fraction: 1 };
  if (status.scoring && !status.scoring.done) return { kind: "score", fraction: Math.min(1, Math.max(0, Number(status.scoring.fraction) || 0)) };
  return { kind: "done", fraction: 1 };
}

