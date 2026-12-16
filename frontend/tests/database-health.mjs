import assert from "node:assert/strict";
import { growthForecast, signedBytes } from "../src/admin/databaseHealth.mjs";

assert.equal(signedBytes(null), "—");
assert.equal(signedBytes("0"), "—");
assert.equal(signedBytes(0), "0B");
assert.equal(signedBytes(1024), "+1.0KB");
assert.equal(signedBytes(-2048), "−2.0KB");
assert.match(growthForecast({ trend: "insufficient", history_hours: 15 }), /15 of 168/);
assert.match(growthForecast({ trend: "no_consistent_growth" }), /No consistent/);
assert.match(growthForecast({ days_to_full: null }), /unavailable/);
assert.match(growthForecast({ days_to_full: 0 }), /under a day/);
assert.match(growthForecast({ days_to_full: 1 }), /about 1 day\./);
assert.match(growthForecast({ days_to_full: 6.5 }), /6\.5 days.+other disk use/);
assert.match(growthForecast({ days_to_full: 400 }), /over a year/);
