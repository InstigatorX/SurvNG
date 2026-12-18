import assert from "node:assert/strict";
import { decodeTestRows, decodeTestSuggestions, recordedDecodeLabel } from "../src/recordedDecode.mjs";

const result = {
  codecs: {
    h264: { suggested: "software", supported: ["software", "gpu_decode", "gpu_decode_and_scale"], notes: ["slower"],
      tested: [{ camera_id: "gate", width: 2560, height: 1440, modes: {
        software: { supported: true, wall_seconds: 1.0, cpu_seconds: 2.0, frames: 20 },
        gpu_decode: { supported: true, wall_seconds: 1.5, cpu_seconds: 1.0, identical: true, same_timestamps: true },
        gpu_decode_and_scale: { supported: true, wall_seconds: 0.5, cpu_seconds: 0.5, identical: false, same_timestamps: true, lowest_psnr_db: 27.5 },
      } }] },
    hevc: { suggested: "gpu_decode", supported: ["software"], notes: [], tested: [{ camera_id: "drive", width: 3840, height: 2160, modes: {
      software: { supported: true, wall_seconds: 3.0, cpu_seconds: 6.0 },
      gpu_decode: { supported: false, error: "No GPU render device was found." },
    } }] },
  },
};

const rows = decodeTestRows(result, (id) => ({ gate: "Gate", drive: "Driveway" })[id]);
assert.deepEqual(rows.map((row) => [row.camera, row.mode, row.frames]), [
  ["Gate · 2560×1440", "Software (CPU)", "reference"],
  ["Gate · 2560×1440", "GPU decode, CPU resize", "identical"],
  ["Gate · 2560×1440", "GPU decode and resize", "differ (lowest 27.5 dB)"],
  ["Driveway · 3840×2160", "Software (CPU)", "reference"],
  ["Driveway · 3840×2160", "GPU decode, CPU resize", "No GPU render device was found."],
]);
assert.equal(rows[1].relative, "150% time · 50% CPU");
assert.equal(rows[4].supported, false);

const suggestions = decodeTestSuggestions(result, { recorded_decode_h264: "gpu_decode" });
assert.deepEqual(suggestions.map((item) => [item.field, item.suggested, item.current, item.changed]), [
  ["recorded_decode_h264", "software", "gpu_decode", true],
  ["recorded_decode_hevc", "gpu_decode", "software", true],
]);
assert.equal(decodeTestSuggestions(null)[0].tested, 0);
// A format with no recent recording keeps what is set; the button must not reset it.
const untested = decodeTestSuggestions({ codecs: { hevc: { suggested: "software", tested: [] } } }, { recorded_decode_hevc: "gpu_decode" });
assert.deepEqual([untested[1].suggested, untested[1].changed], ["gpu_decode", false]);
assert.equal(recordedDecodeLabel("unknown"), "Software (CPU)");
console.log("recorded decode settings tests passed");
