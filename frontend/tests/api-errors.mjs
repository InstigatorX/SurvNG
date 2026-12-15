import assert from "node:assert/strict";
import { apiErrorDetail } from "../src/shared/apiErrors.mjs";

const fallback = "Configuration could not be saved (422).";

assert.equal(apiErrorDetail({ detail: "Storage path is not writable" }, fallback), "Storage path is not writable");

// A whole-config validator failure reports only the reason.
assert.equal(
  apiErrorDetail({ detail: [{ loc: ["body"], msg: "Value error, camera transition route references unknown camera(s): foyer" }] }, fallback),
  "camera transition route references unknown camera(s): foyer",
);

// A field failure names the field.
assert.equal(
  apiErrorDetail({ detail: [
    { loc: ["body", "semantic_search", "backfill_batch_size"], msg: "Input should be greater than or equal to 1" },
    { loc: ["body", "cameras", 2, "name"], msg: "Field required" },
  ] }, fallback),
  "semantic_search › backfill_batch_size: Input should be greater than or equal to 1; cameras › 2 › name: Field required",
);

// Handler-raised details that are not plain strings.
assert.equal(apiErrorDetail({ detail: ["Review is already running"] }, fallback), "Review is already running");
assert.equal(apiErrorDetail({ detail: { message: "events belong to multiple incidents", incident_ids: [3, 4] } }, fallback), "events belong to multiple incidents");

assert.equal(apiErrorDetail({}, fallback), fallback);
assert.equal(apiErrorDetail(null, fallback), fallback);
assert.equal(apiErrorDetail({ detail: [{}] }, fallback), fallback);
assert.equal(apiErrorDetail({ detail: "  " }, fallback), fallback);

console.log("API error detail tests passed");
