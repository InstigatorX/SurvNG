// Creating and editing classifiers on the Classifier page: keys, drafts,
// checks that match the API's limits (object_classes/routes.py), and the
// request bodies.

export const LIMITS = {
  name: 64, classLabel: 48, noun: 32, labels: 8, classes: 64,
  prompts: 12, otherPrompts: 32, promptLength: 120, minSide: [16, 1024],
};
const KEY = /^[a-z0-9][a-z0-9_-]{0,47}$/;
const RESERVED = new Set(["crops"]);

/** A key for ``text`` in the API's form, not in ``taken``: "Delivery vehicle" -> "delivery_vehicle". */
export function keyFor(text, taken = []) {
  const used = new Set([...taken].map((value) => String(value)));
  let base = String(text || "").toLowerCase().normalize("NFKD").replace(/[̀-ͯ]/g, "")
    .replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "classifier";
  if (!/^[a-z0-9]/.test(base)) base = `c${base}`;
  let key = base;
  for (let number = 2; used.has(key) || RESERVED.has(key) || !KEY.test(key); number += 1) key = `${base}_${number}`;
  return key;
}

/** Non-empty trimmed lines. */
export function lines(text) {
  return String(text || "").split("\n").map((line) => line.trim()).filter(Boolean);
}

/** Detector labels from "car, Truck" or a list: lowercase, each once. */
export function parseLabels(value) {
  const items = Array.isArray(value) ? value : String(value || "").split(/[,\n]/);
  return [...new Set(items.map((item) => String(item).trim().toLowerCase()).filter(Boolean))];
}

export function emptyDraft() {
  return {
    name: "", labels: [], noun: "", classes: [{ label: "", prompts: "" }, { label: "", prompts: "" }],
    background: "tagged", otherPrompts: "", minSide: 64, enabled: true,
  };
}

/** A draft to create a copy of ``classifier``: names and prompts, not its tags or logos. */
export function cloneDraft(classifier) {
  return {
    name: `Copy of ${classifier?.name || "classifier"}`.slice(0, LIMITS.name),
    labels: [...(classifier?.labels || [])],
    noun: classifier?.noun || "",
    classes: (classifier?.classes || []).filter((item) => !item.archived)
      .map((item) => ({ label: item.label, prompts: (item.prompts || []).join("\n") })),
    background: classifier?.background === "auto" ? "auto" : "tagged",
    otherPrompts: (classifier?.other_prompts || []).join("\n"),
    minSide: Number(classifier?.min_side) || 64,
    enabled: true,
  };
}

function promptErrors(text, limit, required) {
  const items = lines(text);
  if (required && !items.length) return "Add at least one text prompt.";
  if (items.length > limit) return `At most ${limit} text prompts.`;
  if (items.some((item) => item.length > LIMITS.promptLength)) return `Each text prompt is at most ${LIMITS.promptLength} characters.`;
  return "";
}

/**
 * What stops a step (1 what to name, 2 classes, 3 "Not any of these"; 4 checks all):
 * { field: message }, empty when it can go on. Class errors are keyed "class.<i>.label"
 * and "class.<i>.prompts".
 */
export function draftErrors(draft, step = 4) {
  const errors = {};
  const all = step >= 4;
  if (step === 1 || all) {
    const name = String(draft.name || "").trim();
    if (!name) errors.name = "Give it a name.";
    else if (name.length > LIMITS.name) errors.name = `At most ${LIMITS.name} characters.`;
    const labels = parseLabels(draft.labels);
    if (!labels.length) errors.labels = "Add the detector label it names, such as car.";
    else if (labels.length > LIMITS.labels) errors.labels = `At most ${LIMITS.labels} labels.`;
    if (String(draft.noun || "").trim().length > LIMITS.noun) errors.noun = `At most ${LIMITS.noun} characters.`;
    const side = Number(draft.minSide);
    if (!Number.isInteger(side) || side < LIMITS.minSide[0] || side > LIMITS.minSide[1]) {
      errors.minSide = `A whole number from ${LIMITS.minSide[0]} to ${LIMITS.minSide[1]}.`;
    }
  }
  if (step === 2 || all) {
    const classes = draft.classes || [];
    const named = classes.filter((item) => String(item.label || "").trim() || lines(item.prompts).length);
    if (!named.length) errors.classes = "Add at least one class.";
    else if (named.length > LIMITS.classes) errors.classes = `At most ${LIMITS.classes} classes.`;
    const seen = new Set();
    classes.forEach((item, index) => {
      const label = String(item.label || "").trim();
      const prompts = lines(item.prompts);
      if (!label && !prompts.length) return; // an empty row is left out
      if (!label) errors[`class.${index}.label`] = "Name this class.";
      else if (label.length > LIMITS.classLabel) errors[`class.${index}.label`] = `At most ${LIMITS.classLabel} characters.`;
      else if (seen.has(label.toLowerCase())) errors[`class.${index}.label`] = "Another class has this name.";
      seen.add(label.toLowerCase());
      const problem = promptErrors(item.prompts, LIMITS.prompts, true);
      if (problem) errors[`class.${index}.prompts`] = problem;
    });
  }
  if (step === 3 || all) {
    const problem = promptErrors(draft.otherPrompts, LIMITS.otherPrompts, draft.background === "auto");
    if (problem) errors.otherPrompts = draft.background === "auto" && !lines(draft.otherPrompts).length
      ? "Describe what else shows up under these labels, one per line." : problem;
  }
  return errors;
}

/** One class's errors ({ label, prompts }), its name unique among ``otherLabels``. */
export function classErrors(item, otherLabels = []) {
  const errors = {};
  const label = String(item?.label || "").trim();
  const others = new Set([...otherLabels].map((value) => String(value).trim().toLowerCase()));
  if (!label) errors.label = "Name this class.";
  else if (label.length > LIMITS.classLabel) errors.label = `At most ${LIMITS.classLabel} characters.`;
  else if (others.has(label.toLowerCase())) errors.label = "Another class has this name.";
  const problem = promptErrors(item?.prompts, LIMITS.prompts, true);
  if (problem) errors.prompts = problem;
  return errors;
}

/** The POST /api/object-classifiers body for a draft; ``takenKeys`` are the classifiers' keys. */
export function createRequest(draft, takenKeys = []) {
  const classKeys = [];
  const classes = (draft.classes || [])
    .filter((item) => String(item.label || "").trim())
    .map((item) => {
      const label = String(item.label).trim();
      const key = keyFor(label, classKeys);
      classKeys.push(key);
      return { key, label, prompts: lines(item.prompts) };
    });
  return {
    key: keyFor(draft.name, takenKeys),
    name: String(draft.name).trim(),
    labels: parseLabels(draft.labels),
    noun: String(draft.noun || "").trim(),
    background: draft.background === "auto" ? "auto" : "tagged",
    other_prompts: lines(draft.otherPrompts),
    classes,
    min_side: Number(draft.minSide),
    enabled: Boolean(draft.enabled),
  };
}

/** The Settings form for a classifier. */
export function settingsForm(classifier) {
  return {
    name: classifier?.name || "",
    labels: [...(classifier?.labels || [])],
    noun: classifier?.noun || "",
    otherPrompts: (classifier?.other_prompts || []).join("\n"),
    minSide: Number(classifier?.min_side) || 64,
  };
}

/** Settings errors, with the same rules as a new classifier's. */
export function settingsErrors(form, background = "tagged") {
  const errors = draftErrors({ ...form, classes: [], background }, 1);
  Object.assign(errors, draftErrors({ ...form, background }, 3));
  return errors;
}

/** The PATCH body: only what changed, or null when nothing did. */
export function settingsChanges(classifier, form) {
  const before = settingsForm(classifier);
  const changes = {};
  if (String(form.name).trim() !== before.name) changes.name = String(form.name).trim();
  const labels = parseLabels(form.labels);
  if (labels.join("\n") !== parseLabels(before.labels).join("\n")) changes.labels = labels;
  // An empty noun reads as the first label, as a new classifier's does (PATCH stores what it is sent).
  const noun = String(form.noun || "").trim() || labels[0] || "";
  if (noun !== before.noun) changes.noun = noun;
  const other = lines(form.otherPrompts);
  if (other.join("\n") !== lines(before.otherPrompts).join("\n")) changes.other_prompts = other;
  if (Number(form.minSide) !== before.minSide) changes.min_side = Number(form.minSide);
  return Object.keys(changes).length ? changes : null;
}

/** The line under a classifier's name in the list. */
export function classifierSummary(classifier) {
  const count = (classifier?.classes || []).filter((item) => !item.archived).length;
  const classes = `${count} class${count === 1 ? "" : "es"}`;
  if (classifier?.state === "disabled" || classifier?.enabled === false) return `Off · ${classes}`;
  if (classifier?.state === "smart_search_off") return `Paused · ${classes}`;
  return classes;
}

/** "active", "off" or "paused": the dot beside a classifier's name. */
export function classifierTone(classifier) {
  if (classifier?.state === "disabled" || classifier?.enabled === false) return "off";
  return classifier?.state === "smart_search_off" ? "paused" : "active";
}
