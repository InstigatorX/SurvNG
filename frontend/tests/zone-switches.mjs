import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { applyZoneSwitches, zoneObjectFieldsApply, zoneSummary, zoneSwitchPatch, zoneSwitches } from "../src/zoneSwitches.mjs";
import { incidentActivityText, incidentKind, isObjectIncident, kindHeadline, motionIncidentWithObjects } from "../src/incidentKind.mjs";

// Existing zones keep their meaning: Motion is exclude_from_ema, Objects is behavior.
assert.deepEqual(zoneSwitches({ behavior: "incident", exclude_from_ema: false }), { motion: "count", objects: "count" });
assert.deepEqual(zoneSwitches({ behavior: "ignore", exclude_from_ema: false }), { motion: "count", objects: "ignore" });
assert.deepEqual(zoneSwitches({ behavior: "ignore", exclude_from_ema: true }), { motion: "ignore", objects: "ignore" });
assert.deepEqual(zoneSwitches({ behavior: "none", exclude_from_ema: true }), { motion: "ignore", objects: "none" });
assert.deepEqual(zoneSwitches({ behavior: "incident", exclude_from_ema: true }), { motion: "ignore", objects: "count" });
// A zone saved without either key is an incident zone whose motion counts, as the editor showed before.
assert.deepEqual(zoneSwitches({}), { motion: "count", objects: "count" });
assert.deepEqual(zoneSwitches(null), { motion: "count", objects: "count" });
assert.deepEqual(zoneSwitches({ exclude_from_ema: "true" }).motion, "count", "only true ignores motion");
// Detect only: motion_incidents false; Ignore wins when both are set.
assert.deepEqual(zoneSwitches({ behavior: "incident", motion_incidents: false }), { motion: "detect", objects: "count" });
assert.deepEqual(zoneSwitches({ exclude_from_ema: true, motion_incidents: false }).motion, "ignore");
assert.deepEqual(zoneSwitches({ motion_incidents: "false" }).motion, "count", "only false is Detect only");

// Each switch writes only its own saved key, with the values the backend reads.
assert.deepEqual(zoneSwitchPatch({ motion: "ignore" }), { exclude_from_ema: true, motion_incidents: true });
assert.deepEqual(zoneSwitchPatch({ motion: "detect" }), { exclude_from_ema: false, motion_incidents: false });
assert.deepEqual(zoneSwitchPatch({ motion: "count" }), { exclude_from_ema: false, motion_incidents: true });
assert.deepEqual(zoneSwitchPatch({ objects: "count" }), { behavior: "incident" });
assert.deepEqual(zoneSwitchPatch({ objects: "ignore" }), { behavior: "ignore" });
assert.deepEqual(zoneSwitchPatch({ objects: "none" }), { behavior: "none" });
assert.deepEqual(zoneSwitchPatch({ motion: "bogus", objects: "bogus" }), {});
assert.deepEqual(zoneSwitchPatch(), {});

const pets = { name: "Lawn", behavior: "incident", exclude_from_ema: false, object_classes: ["cat", "dog"], confidence_threshold: 0.5 };
const ignored = applyZoneSwitches(pets, { motion: "ignore", objects: "ignore" });
assert.deepEqual(ignored, { ...pets, behavior: "ignore", exclude_from_ema: true, motion_incidents: true }, "classes and confidence are kept");
assert.notEqual(ignored, pets);
assert.equal(pets.behavior, "incident", "the zone given is not changed");
// Round trip: every combination reads back as set.
for (const motion of ["count", "detect", "ignore"]) {
  for (const objects of ["count", "ignore", "none"]) {
    assert.deepEqual(zoneSwitches(applyZoneSwitches({}, { motion, objects })), { motion, objects });
  }
}

// Classes and confidence apply unless the zone has no effect on objects.
assert.equal(zoneObjectFieldsApply({ behavior: "incident" }), true);
assert.equal(zoneObjectFieldsApply({ behavior: "ignore" }), true);
assert.equal(zoneObjectFieldsApply({ behavior: "none" }), false);

// The zone list says what each switch does.
assert.equal(zoneSummary({ behavior: "ignore", exclude_from_ema: true, object_classes: ["cat", "dog"] }), "Motion ignored · Objects ignored (cat, dog)");
assert.equal(zoneSummary({ behavior: "incident", exclude_from_ema: false, object_classes: [] }), "Motion counted · Objects counted");
assert.equal(zoneSummary({ behavior: "incident", object_classes: ["person"] }), "Motion counted · Objects counted (person)");
assert.equal(zoneSummary({ behavior: "ignore", exclude_from_ema: false }), "Motion counted · Objects ignored");
assert.equal(zoneSummary({ behavior: "none", exclude_from_ema: true, object_classes: ["car"] }), "Motion ignored · Objects unaffected");
assert.equal(zoneSummary({ behavior: "incident", motion_incidents: false, object_classes: ["person", "cat", "dog"] }), "Motion for detection only · Objects counted (person, cat, dog)");

// The editor uses the switches and no longer shows Behavior or Exclude from EMA.
const directory = dirname(fileURLToPath(import.meta.url));
const configPage = readFileSync(join(directory, "../src/admin/ConfigPage.jsx"), "utf8");
assert.match(configPage, /className="zone-field-motion"[^>]*>Motion<select value=\{selectedSwitches\.motion\}/);
assert.match(configPage, /className="zone-field-objects"[^>]*>Objects<select value=\{selectedSwitches\.objects\}/);
assert.match(configPage, /<small>\{zoneSummary\(zone\)\}<\/small>/);
assert.doesNotMatch(configPage, />Behavior<select|Exclude from EMA<\/label>|EMA excluded/);

// Incident kind: from the payload when it has one.
assert.equal(incidentKind({ kind: "motion" }), "motion");
assert.equal(incidentKind({ kind: "doorbell" }), "doorbell");
assert.equal(incidentKind({ kind: "bogus" }), "");
assert.equal(incidentKind({}), "");
assert.equal(incidentKind(null), "");

// A motion incident that saw a cat stays a motion incident and still shows the cat.
const motionWithCat = { kind: "motion", labels: ["cat"], has_objects: true };
assert.equal(motionIncidentWithObjects(motionWithCat, ["cat"]), true);
assert.equal(motionIncidentWithObjects(motionWithCat, []), false);
assert.equal(motionIncidentWithObjects({ kind: "object" }, ["cat"]), false);
assert.equal(motionIncidentWithObjects({}, ["cat"]), false, "without a kind, labels mean an object incident");
assert.equal(isObjectIncident(motionWithCat, true), false);
assert.equal(isObjectIncident({ kind: "object" }, false), true);
assert.equal(isObjectIncident({ kind: "doorbell" }, true), true, "doorbell and speech keep the old answer");
assert.equal(isObjectIncident({ kind: "speech" }, false), false);
assert.equal(isObjectIncident({}, true), true);
assert.equal(isObjectIncident({}, false), false);

assert.equal(incidentActivityText(motionWithCat, ["cat", "dog"]), "Motion · cat, dog");
assert.equal(incidentActivityText({ kind: "object" }, ["person"]), "person");
assert.equal(incidentActivityText({}, ["person"]), "person");
assert.equal(incidentActivityText({ kind: "motion" }, []), "Motion only");
assert.equal(incidentActivityText({ kind: "doorbell" }, ["car"]), "car");

assert.equal(kindHeadline(motionWithCat, "cat"), "Motion · cat");
assert.equal(kindHeadline(motionWithCat, "motion at Lawn", false), "Motion at Lawn");
assert.equal(kindHeadline({ kind: "object" }, "cat and dog +1"), "Cat and dog +1");
assert.equal(kindHeadline({}, "possible dog"), "Possible dog");

// The list, card and Live badges pass the incident so its kind decides.
const evidence = readFileSync(join(directory, "../src/shared/evidence.jsx"), "utf8");
const incidentCard = readFileSync(join(directory, "../src/incidents/IncidentCard.jsx"), "utf8");
assert.equal((evidence.match(/<IncidentObjectBadges labels=\{labels\} incident=\{incident\} \/>/g) || []).length, 2);
assert.match(incidentCard, /<IncidentObjectBadges labels=\{labels\} incident=\{incident\} \/>/);
assert.match(incidentCard, /isObjectIncident\(incident, hasDetectedObjects\(incident\)\) \? "has-objects"/);

console.log("zone switch and incident kind tests passed");
