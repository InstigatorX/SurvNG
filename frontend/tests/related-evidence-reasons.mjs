import assert from "node:assert/strict";
import { relatedEvidenceReasons } from "../src/relatedIncidents.mjs";

assert.deepEqual(relatedEvidenceReasons({
  relation_type: "sequence_candidate", sequence_delta_seconds: 4.2,
}), [{ kind: "time", label: "Nearby in time · 4s apart" }]);
assert.deepEqual(relatedEvidenceReasons({
  relation_type: "expected_route", route_name: "Gate to porch", sequence_delta_seconds: 12,
}).map(({ label }) => label), ["Expected camera route · Gate to porch", "Nearby in time · 12s apart"]);
assert.deepEqual(relatedEvidenceReasons({}), [{ kind: "related", label: "Related incident" }]);
console.log("Related evidence reason tests passed");
