import assert from "node:assert/strict";
import {
  LIMITS, classErrors, classifierSummary, classifierTone, cloneDraft, createRequest, draftErrors, emptyDraft, keyFor, lines, parseLabels,
  settingsChanges, settingsErrors, settingsForm,
} from "../src/classifierManage.mjs";

// Keys follow the API's rule ([a-z0-9][a-z0-9_-]{0,47}), are unique and never "crops".
assert.equal(keyFor("Delivery vehicle"), "delivery_vehicle");
assert.equal(keyFor("Delivery vehicle", ["delivery_vehicle"]), "delivery_vehicle_2");
assert.equal(keyFor("Delivery vehicle", ["delivery_vehicle", "delivery_vehicle_2"]), "delivery_vehicle_3");
assert.equal(keyFor("Crops"), "crops_2");
assert.equal(keyFor("Café crème"), "cafe_creme");
assert.equal(keyFor("  ***  "), "classifier");
assert.equal(keyFor("_x"), "x");
assert.match(keyFor("a".repeat(200)), /^[a-z0-9][a-z0-9_-]{0,47}$/);
assert.match(keyFor("a".repeat(200), [keyFor("a".repeat(200))]), /^[a-z0-9][a-z0-9_-]{0,47}$/);

assert.deepEqual(lines(" a \n\n b\n"), ["a", "b"]);
assert.deepEqual(parseLabels("Car, truck\ncar"), ["car", "truck"]);
assert.deepEqual(parseLabels(["Dog", " dog "]), ["dog"]);

// Each step checks only its own fields; step 4 checks all of them.
{
  const draft = emptyDraft();
  assert.deepEqual(Object.keys(draftErrors(draft, 1)).sort(), ["labels", "name"]);
  assert.deepEqual(Object.keys(draftErrors(draft, 2)), ["classes"]);
  assert.deepEqual(draftErrors(draft, 3), {}, "tagged needs no other prompts");
  assert.ok(draftErrors({ ...draft, background: "auto" }, 3).otherPrompts);
  const ready = { ...draft, name: "Delivery vehicle", labels: ["car"], classes: [
    { label: "FedEx", prompts: "a FedEx truck" }, { label: "", prompts: "" },
  ] };
  assert.deepEqual(draftErrors(ready, 4), {}, "an empty class row is left out");
  const dupes = { ...ready, classes: [{ label: "UPS", prompts: "a" }, { label: "ups", prompts: "b" }] };
  assert.equal(draftErrors(dupes, 2)["class.1.label"], "Another class has this name.");
  assert.equal(draftErrors({ ...ready, classes: [{ label: "UPS", prompts: "" }] }, 2)["class.0.prompts"], "Add at least one text prompt.");
  assert.equal(draftErrors({ ...ready, classes: [{ label: "", prompts: "a van" }] }, 2)["class.0.label"], "Name this class.");
  assert.ok(draftErrors({ ...ready, classes: [{ label: "UPS", prompts: "x".repeat(121) }] }, 2)["class.0.prompts"]);
  assert.ok(draftErrors({ ...ready, classes: [{ label: "UPS", prompts: Array(13).fill("p").join("\n") }] }, 2)["class.0.prompts"]);
  assert.ok(draftErrors({ ...ready, minSide: 8 }, 1).minSide);
  assert.ok(draftErrors({ ...ready, minSide: 64.5 }, 1).minSide);
  assert.ok(draftErrors({ ...ready, labels: Array.from({ length: 9 }, (_, i) => `l${i}`) }, 1).labels);
  assert.ok(draftErrors({ ...ready, name: "n".repeat(LIMITS.name + 1) }, 1).name);
  assert.ok(draftErrors({ ...ready, noun: "n".repeat(LIMITS.noun + 1) }, 1).noun);
}

// The create request: trimmed, keyed, empty rows left out.
{
  const body = createRequest({
    name: " Delivery vehicle ", labels: "Car", noun: " vehicle ", background: "tagged", otherPrompts: "",
    minSide: "64", enabled: true,
    classes: [{ label: " FedEx ", prompts: "a FedEx truck\n a white van " }, { label: "", prompts: "" }, { label: "Fed-Ex", prompts: "x" }],
  }, ["delivery_vehicle"]);
  assert.deepEqual(body, {
    key: "delivery_vehicle_2", name: "Delivery vehicle", labels: ["car"], noun: "vehicle", background: "tagged",
    other_prompts: [], min_side: 64, enabled: true,
    classes: [{ key: "fedex", label: "FedEx", prompts: ["a FedEx truck", "a white van"] }, { key: "fed_ex", label: "Fed-Ex", prompts: ["x"] }],
  });
}

// A copy keeps names and prompts, not archived classes, and starts on.
{
  const source = {
    name: "Delivery vehicle", labels: ["car"], noun: "vehicle", background: "auto", other_prompts: ["a car"], min_side: 80, enabled: false,
    classes: [{ key: "fedex", label: "FedEx", prompts: ["a FedEx truck"] }, { key: "dhl", label: "DHL", prompts: ["a"], archived: true }],
  };
  const draft = cloneDraft(source);
  assert.equal(draft.name, "Copy of Delivery vehicle");
  assert.deepEqual(draft.classes, [{ label: "FedEx", prompts: "a FedEx truck" }]);
  assert.equal(draft.background, "auto");
  assert.equal(draft.otherPrompts, "a car");
  assert.equal(draft.minSide, 80);
  assert.equal(draft.enabled, true);
}

// Settings: only changed fields are sent.
{
  const classifier = { name: "Delivery vehicle", labels: ["car"], noun: "vehicle", other_prompts: ["a car"], min_side: 64 };
  const form = settingsForm(classifier);
  assert.equal(settingsChanges(classifier, form), null);
  assert.equal(settingsChanges(classifier, { ...form, name: " Delivery vehicle ", otherPrompts: "a car\n" }), null);
  assert.deepEqual(settingsChanges(classifier, { ...form, labels: "car, truck", minSide: "96" }), { labels: ["car", "truck"], min_side: 96 });
  assert.deepEqual(settingsChanges(classifier, { ...form, otherPrompts: "" }), { other_prompts: [] });
  assert.deepEqual(settingsChanges(classifier, { ...form, noun: "" }), { noun: "car" }, "an empty noun is the first label");
  assert.equal(settingsChanges({ ...classifier, noun: "car" }, { ...form, noun: "" }), null);
  assert.deepEqual(settingsChanges({ ...classifier, noun: "car" }, { ...form, noun: "", labels: ["truck"] }), { labels: ["truck"], noun: "truck" });
  assert.deepEqual(settingsErrors(form), {});
  assert.ok(settingsErrors({ ...form, otherPrompts: "" }, "auto").otherPrompts, "auto keeps at least one other prompt");
  assert.ok(settingsErrors({ ...form, labels: [] }).labels);
}

assert.equal(classifierSummary({ state: "active", classes: [{}, {}, { archived: true }] }), "2 classes");
assert.equal(classifierSummary({ state: "disabled", enabled: false, classes: [{}] }), "Off · 1 class");
assert.equal(classifierSummary({ state: "smart_search_off", classes: [] }), "Paused · 0 classes");
assert.equal(classifierTone({ state: "active" }), "active");
assert.equal(classifierTone({ state: "disabled", enabled: false }), "off");
assert.equal(classifierTone({ state: "smart_search_off" }), "paused");

assert.deepEqual(classErrors({ label: "DHL", prompts: "a yellow van" }, ["FedEx"]), {});
assert.deepEqual(Object.keys(classErrors({ label: "fedex", prompts: "" }, ["FedEx"])).sort(), ["label", "prompts"]);
assert.equal(classErrors({ label: "", prompts: "a" }).label, "Name this class.");

console.log("classifier manage helper tests passed");
