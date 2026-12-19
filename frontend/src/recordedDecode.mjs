// Recorded-tracking decode choices and the system test's results, kept
// independent of React for unit tests.

export const RECORDED_DECODE_MODES = [
  { value: "software", label: "Software (CPU)", note: "Decodes and resizes on the CPU." },
  { value: "gpu_decode", label: "GPU decode, CPU resize", note: "Same frames as software, less CPU." },
  { value: "gpu_decode_and_scale", label: "GPU decode and resize", note: "Least CPU; pictures differ slightly and the GPU is shared with object detection." },
];

export const RECORDED_DECODE_CODECS = [
  { codec: "h264", field: "recorded_decode_h264", label: "H.264 cameras" },
  { codec: "hevc", field: "recorded_decode_hevc", label: "H.265 (HEVC) cameras" },
];

export function recordedDecodeLabel(mode) {
  return RECORDED_DECODE_MODES.find((item) => item.value === mode)?.label || "Software (CPU)";
}

function seconds(value) {
  return Number.isFinite(Number(value)) ? `${Number(value).toFixed(2)} s` : "–";
}

// One row per tested recording and option, for the results table.
export function decodeTestRows(result, cameraName = (id) => id) {
  const rows = [];
  for (const { codec, label } of RECORDED_DECODE_CODECS) {
    for (const item of result?.codecs?.[codec]?.tested || []) {
      for (const { value } of RECORDED_DECODE_MODES) {
        const entry = item.modes?.[value];
        if (!entry) continue;
        const software = item.modes?.software;
        let frames = "–";
        if (entry.supported && value === "software") frames = "reference";
        else if (entry.supported) frames = entry.identical ? "identical" : entry.same_timestamps
          ? `differ (lowest ${entry.lowest_psnr_db ?? "?"} dB)` : "different frames";
        rows.push({
          key: `${codec}-${item.camera_id}-${value}`,
          format: label,
          camera: `${cameraName(item.camera_id)} · ${item.width}×${item.height}`,
          mode: recordedDecodeLabel(value),
          supported: Boolean(entry.supported),
          time: entry.supported ? seconds(entry.wall_seconds) : "–",
          cpu: entry.supported ? seconds(entry.cpu_seconds) : "–",
          relative: entry.supported && software?.supported && value !== "software" && software.wall_seconds > 0
            ? `${Math.round((entry.wall_seconds / software.wall_seconds) * 100)}% time · ${Math.round((entry.cpu_seconds / Math.max(software.cpu_seconds, 1e-6)) * 100)}% CPU`
            : "",
          frames: entry.supported ? frames : (entry.error || "not supported"),
        });
      }
    }
  }
  return rows;
}

// The suggested setting per codec, and whether it differs from what is set.
export function decodeTestSuggestions(result, tracking = {}) {
  return RECORDED_DECODE_CODECS.map(({ codec, field, label }) => {
    const entry = result?.codecs?.[codec];
    const tested = (entry?.tested || []).length;
    const current = tracking?.[field] || "software";
    // A format the test could not try keeps what is set.
    const suggested = tested ? entry?.suggested || "software" : current;
    return { codec, field, label, suggested, current, changed: suggested !== current,
      supported: entry?.supported || [], notes: entry?.notes || [], tested };
  });
}
