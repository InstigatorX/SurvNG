import assert from "node:assert/strict";
import {
  IGNORED, addProgressSample, classifierSections, countdownText, liveStatus, trainingBar, visitCrops, defaultSelection, hitObservationIds, nextStatusPoll, notLabel, progressChips, remainingSeconds,
  mergeVisitPages, retainedSelection, selectedObjectIds, tickedText, timeLeftText, trainingStatusLine, visitErrors, visitObjectIds, visitState, withoutAnswered, withoutTagged,
} from "../src/classifierPage.mjs";

const CLASSES = [{ key: "ups", label: "UPS" }, { key: "fedex", label: "FedEx" }];
const DELIVERY = { name: "Delivery vehicle" };

// Search hits: object crops on the classifier's labels, in rank order, once each.
assert.deepEqual(hitObservationIds([
  { evidence: { observation_id: "o2", object_label: "car" } },
  { evidence: { observation_id: "o1", object_label: "Car" } },
  { evidence: { observation_id: "o2", object_label: "car" } },
  { evidence: { observation_id: "o3", object_label: "person" } },
  { evidence: { observation_id: null, object_label: "car" } },
], ["car"]), ["o2", "o1"]);

// "Not any of these" in the classifier's words.
assert.equal(notLabel(DELIVERY), "Not a delivery vehicle");
assert.equal(notLabel({ name: "Animal" }), "Not an animal");
assert.equal(notLabel({}), "None of these");

// One line per visit: tag, then class, then hint; the guess is the one-click answer.
const object = (extra) => ({ object_id: "a", tag: null, class: null, status: null, crops: [{ observation_id: `${extra.object_id || "a"}-1` }], ...extra });
assert.deepEqual(visitState({ objects: [object({ tag: "ups" })] }, CLASSES, DELIVERY), { kind: "tagged", key: "ups", guess: null, text: "Tagged UPS" });
assert.equal(visitState({ objects: [object({ tag: "" })] }, CLASSES, DELIVERY).text, "Tagged: not a delivery vehicle");
assert.deepEqual(visitState({ objects: [object({ class: "fedex", status: "automatic" })] }, CLASSES).text, "Probably FedEx");
assert.equal(visitState({ objects: [object({ class: "fedex", status: "confirmed" })] }, CLASSES).text, "Named FedEx");
assert.deepEqual(visitState({ hint: "ups", objects: [object({})] }, CLASSES), { kind: "hint", key: "ups", guess: "ups", text: "Looks like UPS" });
assert.equal(visitState({ hint: "dhl", objects: [object({})] }, CLASSES).kind, "none"); // archived class: no guess
assert.equal(visitState({ objects: [object({})] }, CLASSES).kind, "none");
assert.deepEqual(visitState({ hint: "ups", objects: [object({ ignored: true, class: "ups" })] }, CLASSES), { kind: "ignored", key: null, guess: null, text: "Ignored" });
assert.equal(visitState({ objects: [object({ ignored: true, tag: "ups" })] }, CLASSES).kind, "tagged"); // a tag wins
assert.deepEqual([...defaultSelection([{ incident_id: "x", objects: [object({ ignored: true })] }])], []);

// Selection: tagged visits start unticked; objects are listed once.
const visits = [
  { incident_id: "i1", objects: [object({ object_id: "a" }), object({ object_id: "b" })] },
  { incident_id: "i2", objects: [object({ object_id: "c", tag: "ups" })] },
];
assert.deepEqual([...defaultSelection(visits)], ["i1"]);
const alternate = { ...visits[0], alternate_match: true };
assert.deepEqual([...defaultSelection([alternate])], []);
assert.match(tickedText([alternate]), /Alternate matches start unticked/);
const selected = new Set(["i1"]);
assert.deepEqual([...retainedSelection(visits, [alternate], selected)], []);
assert.deepEqual([...retainedSelection([alternate], [alternate], selected)], ["i1"]);
assert.deepEqual([...retainedSelection(visits, visits, selected)], ["i1"]);
assert.deepEqual([...retainedSelection(visits, [{ ...visits[0], objects: [object({ object_id: "different" })] }], selected)], []);
assert.deepEqual([...retainedSelection(visits, [{ ...visits[0], objects: visits[0].objects.slice(1) }], selected)], []);
assert.deepEqual(selectedObjectIds(visits, new Set(["i1", "i2"])), ["a", "b", "c"]);
assert.deepEqual(withoutTagged(visits, ["a", "b"]).map((visit) => visit.incident_id), ["i2"]);
assert.deepEqual(withoutTagged(visits, ["a"]).map((visit) => visit.incident_id), ["i1", "i2"]);

// Progress strip: one chip per class, then "not any of these".
const chips = progressChips({
  name: "Delivery vehicle", min_visits: 2, other_tags: { visits: 1 }, ignored: { visits: 3 },
  classes: [
    { key: "ups", label: "UPS", visits: 5, in_probe: true, prompts: ["a UPS delivery truck"], example: "obs-ups", logo: "v1" },
    { key: "usps", label: "USPS", visits: 0, in_probe: false, prompts: [] },
    { key: "dhl", label: "DHL", visits: 2, in_probe: false, prompts: [] },
    { key: "old", label: "Old", archived: true },
  ],
});
assert.deepEqual(chips.map((chip) => [chip.key, chip.text, chip.learned, chip.prompt]), [
  ["ups", "5 visits", true, "a UPS delivery truck"],
  ["usps", "0 of 2 visits", false, "USPS"],
  ["dhl", "2 visits · learning", false, "DHL"],
  ["", "1 visit", false, ""],
  [IGNORED, "3 visits", false, ""],
]);
assert.equal(chips.at(-2).label, "Not a delivery vehicle");
assert.equal(chips.at(-1).label, "Ignored");
assert.deepEqual(chips.map((chip) => chip.example), ["obs-ups", null, null, null, null]);
assert.deepEqual(chips.map((chip) => chip.logo || null), ["v1", null, null, null, null]);
assert.deepEqual(chips.map((chip) => chip.named), ["", "", "", "", ""]); // no status yet
const counted = progressChips({ name: "Delivery vehicle", classes: [{ key: "ups", label: "UPS" }, { key: "usps", label: "USPS" }] }, { ups: 605, usps: 1 });
assert.deepEqual(counted.map((chip) => chip.named), ["605 named", "1 named", "", ""]);

// Status line: countdown, then training, then the re-walk with its estimate, then done.
const line = (status, options) => trainingStatusLine({ state: "idle", training_in: null, scoring: null, trained_at: null, ...status }, options);
assert.equal(trainingStatusLine(null), null);
assert.deepEqual(line({ training_in: 19.2 }), { kind: "busy", text: "New tags · training in 20 s" });
assert.equal(line({ training_in: 104.5 }).text, "New tags · training in 1:45");
assert.equal(line({ training_in: 0 }).text, "Training on the new tags…");
assert.equal(line({ state: "preparing" }).text, "Training on the new tags…");
assert.equal(line({ state: "scoring", scoring: { done: false, fraction: 0.6249 } }).text, "Updating past visits · 62%");
assert.equal(line({ state: "scoring", scoring: { done: false, fraction: 0.62 } }, { secondsLeft: 480 }).text, "Updating past visits · 62% · about 8 min left");
assert.deepEqual(line({ scoring: { done: true, fraction: 1 }, trained_at: "T" }, { timeText: (value) => `at ${value}` }),
  { kind: "done", text: "Up to date · trained at T" });
assert.equal(line({ state: "disabled" }).kind, "warn");
assert.equal(line({ state: "waiting_for_smart_search" }).text, "Waiting for Smart Search to load");

// Estimate from the recent pace; a drop starts again; no estimate until it moves.
let samples = addProgressSample([], 0.5, 0);
assert.equal(remainingSeconds(samples), null);
samples = addProgressSample(samples, 0.5, 15000);
assert.equal(remainingSeconds(samples), null);
samples = addProgressSample(samples, 0.6, 30000);
assert.equal(Math.round(remainingSeconds(samples)), 120); // 0.1 per 30 s, 0.4 left
assert.deepEqual(addProgressSample(samples, 0.05, 45000), [{ fraction: 0.05, at: 45000 }]);
assert.equal(addProgressSample(Array.from({ length: 30 }, (_, n) => ({ fraction: n / 100, at: n })), 0.5, 99).length, 20);
assert.equal(timeLeftText(30), "about a minute left");
assert.equal(timeLeftText(480), "about 8 min left");
assert.equal(timeLeftText(3 * 3600), "about 3 h left");
assert.equal(timeLeftText(null), "");

// Polls sooner while a retrain is about to start.
assert.equal(nextStatusPoll({ training_in: null }), 15000);
assert.equal(nextStatusPoll({ training_in: 4 }), 5000);
assert.equal(nextStatusPoll({ training_in: 0 }), 2000);
assert.equal(nextStatusPoll({ training_in: 30 }), 15000);

// Sub-sections by object label.
assert.deepEqual(classifierSections([{ key: "d", labels: ["car"] }, { key: "c", labels: ["cat"] }, { key: "e", labels: ["car"] }])
  .map((section) => [section.title, section.classifiers.map((item) => item.key)]), [["Car", ["d", "e"]], ["Cat", ["c"]]]);

// A failed tag shows on its own card; a later success clears it; untouched cards keep theirs.
const errors = visitErrors(new Map([["i9", "old"], ["i2", "old"]]), visits, [{ object_id: "b", detail: "this object has no Smart Search crops yet" }]);
assert.deepEqual([...errors], [["i9", "old"], ["i1", "Could not tag: this object has no Smart Search crops yet"]]);
assert.deepEqual([...visitErrors(errors, [visits[0]], [])], [["i9", "old"]]);

// Search shows only what is still to answer: tagged and ignored objects go, and so do emptied visits.
// The server marks a visit answered when any of its objects has an answer, as it does for "mixed".
const answered = withoutAnswered([
  { incident_id: "fresh", objects: [object({ object_id: "a" })] },
  { incident_id: "mixed", answered: true, objects: [object({ object_id: "b", tag: "ups" }), object({ object_id: "c" })] },
  { incident_id: "tagged", answered: true, objects: [object({ object_id: "d", tag: "" })] },
  { incident_id: "ignored", answered: true, objects: [object({ object_id: "e", ignored: true })] },
  // Another object of the incident (perhaps a different vehicle) was tagged: this one stays taggable.
  { incident_id: "sibling", answered: true, objects: [object({ object_id: "f" })] },
]);
assert.deepEqual(answered.visits.map((visit) => [visit.incident_id, visit.objects.map((item) => item.object_id)]),
  [["fresh", ["a"]], ["mixed", ["c"]], ["sibling", ["f"]]]);
assert.equal(answered.hidden, 2);
// ...but only a visit with no answer anywhere starts ticked for a bulk tag.
assert.deepEqual([...defaultSelection(answered.visits)], ["fresh"]);
assert.equal(visitState(answered.visits[2], CLASSES).text, "Another object here is answered");
assert.equal(visitState({ ...answered.visits[2], hint: "ups" }, CLASSES).text, "Looks like UPS · another object here is answered");

// The bar: countdown fills toward the retrain, then training, re-walk progress, done.
assert.deepEqual(trainingBar({ state: "idle", training_in: 90, training_delay: 120 }), { kind: "wait", fraction: 0.25 });
assert.deepEqual(trainingBar({ state: "idle", training_in: 0 }), { kind: "train", fraction: 1 });
assert.deepEqual(trainingBar({ state: "scoring", training_in: null, scoring: { done: false, fraction: 0.4 } }), { kind: "score", fraction: 0.4 });
assert.deepEqual(trainingBar({ state: "idle", training_in: null, scoring: { done: true, fraction: 1 } }), { kind: "done", fraction: 1 });
assert.equal(trainingBar({ state: "error" }).kind, "warn");
assert.equal(trainingBar(null).kind, "idle");
// The countdown keeps going between polls.
assert.equal(liveStatus({ training_in: 100 }, 30).training_in, 70);
assert.equal(liveStatus({ training_in: 10 }, 30).training_in, 0);
assert.equal(liveStatus({ training_in: null }, 30).training_in, null);
assert.equal(countdownText(59.2), "1:00");
assert.equal(countdownText(7), "7 s");
// Card pictures: one from each object in turn, at most four.
const crop = (id) => ({ observation_id: id });
assert.deepEqual(visitCrops({ objects: [{ crops: [crop("a1"), crop("a2"), crop("a3")] }, { crops: [crop("b1")] }] }).map((item) => item.observation_id),
  ["a1", "b1", "a2", "a3"]);
assert.equal(visitCrops({ objects: [{ crops: Array.from({ length: 9 }, (_, n) => crop(n)) }] }).length, 4);
// A card's answer applies only to the objects it pictures: a fifth object waits to be shown.
const crowded = { incident_id: "busy", objects: ["p", "q", "r", "s", "t"].map((id) => ({ object_id: id, crops: [crop(`${id}1`), crop(`${id}2`)] })) };
assert.deepEqual(visitObjectIds(crowded), ["p", "q", "r", "s"]);
assert.deepEqual(selectedObjectIds([crowded], new Set(["busy"])), ["p", "q", "r", "s"]);
assert.deepEqual(visitObjectIds({ objects: [{ object_id: "u", crops: [crop("u1"), crop("u2")] }, { object_id: "v", crops: [crop("v1")] }] }), ["u", "v"]);
// Removing tags or ignores reaches every object, pictured or not.
assert.deepEqual(selectedObjectIds([crowded], new Set(["busy"]), { pictured: false }), ["p", "q", "r", "s", "t"]);
// The card's guess comes only from what it pictures (and so tags).
const hiddenHint = { hint: "ups", objects: ["p", "q", "r", "s"].map((id) => object({ object_id: id, hint: null }))
  .concat([object({ object_id: "t", hint: "ups", hint_score: 0.9, class: "fedex" })]) };
assert.equal(visitState(hiddenHint, CLASSES).kind, "none");
hiddenHint.objects[1] = object({ object_id: "q", hint: "fedex", hint_score: 0.4 });
assert.deepEqual(visitState(hiddenHint, CLASSES), { kind: "hint", key: "fedex", guess: "fedex", text: "Looks like FedEx" });
// The search summary says what is ticked.
const fresh = { incident_id: "n", objects: [object({ object_id: "n" })] };
const sibling = { incident_id: "s", answered: true, objects: [object({ object_id: "s" })] };
assert.equal(tickedText([fresh], CLASSES[0]), " · ticked: untick any that are not UPS");
assert.equal(tickedText([sibling]), " · none ticked: each has another object already answered");
assert.equal(tickedText([fresh, sibling]), " · 1 ticked (the rest have another object already answered): untick any that are wrong");
assert.equal(tickedText([]), "");

// Paged listings: visits in order, each incident once, the last page's total.
assert.deepEqual(mergeVisitPages([
  { total: 3, has_more: true, visits: [{ incident_id: "a" }, { incident_id: "b" }] },
  { total: 3, has_more: false, visits: [{ incident_id: "b" }, { incident_id: "c" }] },
]), { total: 3, has_more: false, visits: [{ incident_id: "a" }, { incident_id: "b" }, { incident_id: "c" }] });
assert.deepEqual(mergeVisitPages([]), { total: 0, has_more: false, visits: [] });

console.log("classifier page tests passed");
