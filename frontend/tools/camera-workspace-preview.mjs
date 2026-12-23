// Isolated UI preview: synthetic cameras/media and in-memory export jobs only.
// Run: node tools/camera-workspace-preview.mjs (requires FFmpeg on PATH).
import { createServer } from "vite";
import react from "@vitejs/plugin-react";
import { execFileSync } from "node:child_process";
import { readFileSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, basename } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const temporary = mkdtempSync(join(tmpdir(), "survng-workspace-preview-"));
const start = Math.floor(Date.now() / 1000) - 300;
const duration = 600;
const baseNames = ["Driveway", "Front door", "Side gate", "Garden", "Garage", "Workshop"];
const cameraCount = Math.max(1, Math.min(64, Math.floor(Number(process.env.PREVIEW_CAMERA_COUNT) || 6)));
const primaryAspect = Math.max(0.25, Math.min(4, Number(process.env.PREVIEW_PRIMARY_ASPECT) || 16 / 9));
const names = Array.from({ length: cameraCount }, (_, index) => baseNames[index] || `Camera ${index + 1}`);
const ids = names.map((name) => name.toLowerCase().replaceAll(" ", "-"));
const cameraWidth = (index) => index === 0 ? Math.round(720 * primaryAspect) : 1280;
const previewIncidents = Array.from({ length: 96 }, (_, index) => {
  const cameraIndex = index % ids.length;
  const created = new Date((start + 280 - index * 30) * 1000).toISOString();
  const label = ["person", "car", "dog"][index % 3];
  const event = { id: 1000 + index, camera_id: ids[cameraIndex], created_at: created,
    snapshot_path: "synthetic-preview", has_objects: true, objects: [{ label, confidence: 0.94 }],
    trigger_source: "camera", zones: ["Entrance"] };
  return { ...event, representative_event_id: event.id, start_at: created, end_at: created,
    kind: "object", event_count: 1, object_event_count: 1, labels: [label], events: [event] };
});
const jobs = new Map();
const clients = new Set();
let scenario = "healthy";
let server;

execFileSync(process.env.FFMPEG_PATH || "ffmpeg", [
  "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
  `testsrc2=s=640x360:r=12:d=${duration}`, "-c:v", "libx264", "-preset", "ultrafast",
  "-crf", "36", "-pix_fmt", "yuv420p", "-g", "120", "-an", "-movflags", "+faststart",
  join(temporary, "sample.mp4"),
]);
execFileSync(process.env.FFMPEG_PATH || "ffmpeg", [
  "-hide_banner", "-loglevel", "error", "-i", join(temporary, "sample.mp4"),
  "-c", "copy", "-hls_time", "10", "-hls_playlist_type", "vod",
  "-hls_segment_filename", join(temporary, "part%03d.ts"), join(temporary, "sample.m3u8"),
]);

function cameras() {
  return ids.map((id, index) => ({
    id, name: names[index], running: true, connected: true, capture_connectivity: "healthy",
    expected_enabled: true, recording_configured: true, recording_enabled: true,
    recording: !(scenario === "recording-failure" && index === 2), sub_recording: true,
    record_sub_enabled: true, detection_enabled: false, last_motion_at: null,
    width: cameraWidth(index), height: 720,
    stream_dimensions: { main: { width: cameraWidth(index) * 2, height: 1440 }, live: { width: cameraWidth(index), height: 720 } },
    capture_stats: { main: { fps: 15 }, live: { fps: 15 } },
    ...(scenario === "recording-failure" && index === 2
      ? { connected: false, capture_connectivity: "offline", last_frame_age_seconds: 840, capture_reconnects: 6 }
      : {}),
  }));
}

function system() {
  const freePercent = scenario === "low-storage" ? 3 : 38;
  const total = 2 * 1024 ** 4;
  return {
    instance_id: "workspace-preview-v1", lifecycle: "running", uptime_seconds: 86400,
    resources: { application_memory_bytes: 420 * 1024 ** 2, cpu_load_percent: 8.2 },
    storage: { available: true, total_bytes: total, free_bytes: total * freePercent / 100,
      used_bytes: total * (100 - freePercent) / 100, used_percent: 100 - freePercent,
      sampled_at: new Date().toISOString() },
    detector: { enabled: true, loaded_backend: "openvino", loaded_device: "GPU.0", runtime: { average_inference_ms: 18.2 } },
    cameras: { total: cameraCount, enabled: cameraCount, online: cameraCount, recording_expected: cameraCount,
      recording: scenario === "recording-failure" && cameraCount > 2 ? cameraCount - 1 : cameraCount },
  };
}

// Synthetic Admin data: hourly activity and per-camera availability.
function hourStarts() {
  const hour = Math.floor(Date.now() / 3_600_000) * 3_600_000;
  return Array.from({ length: 24 }, (_, index) => new Date(hour - (23 - index) * 3_600_000).toISOString());
}

// Activity dashboard rows in the compact /api/incidents/activity shape, from a
// fixed seed: daytime traffic, an after-hours visit two nights ago, and the
// last camera silent for the past day.
function activityRows(days) {
  let seed = 20261208;
  const random = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; };
  const now = Math.floor(Date.now() / 1000);
  const labels = ["person", "car", "dog", "truck", "bicycle", "cat"];
  const zones = ["Entrance", "Driveway", "Street", "Lawn"];
  const rows = [];
  for (let t = Math.floor((now - days * 86400) / 3600) * 3600; t < now; t += 3600) {
    const hour = new Date(t * 1000).getHours();
    const rate = hour < 6 ? 0.1 : hour < 9 ? 0.6 : hour < 18 ? 1.2 : hour < 22 ? 0.7 : 0.2;
    ids.forEach((_, camera) => {
      if (camera === ids.length - 1 && t > now - 26 * 3600) return;
      for (let count = Math.floor(rate * 1.6 * random() + random()); count > 0; count -= 1) {
        const start = t + Math.floor(random() * 3600);
        if (start > now) continue;
        let label = Math.floor(random() * labels.length) % (hour < 6 || hour >= 22 ? 3 : 6);
        if ((hour < 6 || hour >= 22) && label === 0 && random() < 0.8) label = 2;
        rows.push([start, Number(now - start > 2 * 86400 || random() < 0.4), [camera], [label], random() < 0.7 ? [Math.floor(random() * zones.length)] : [],
          label === 0 ? 2 : label === 1 && random() < 0.6 ? 0 : 1, 1]);
        if (random() < 0.4) rows.push([start, 0, [camera], [], [], 1, 0]); // motion only
      }
    });
  }
  const night = new Date((now - 2 * 86400) * 1000); night.setHours(2, 10, 0, 0);
  for (const minutes of [0, 14, 31, 47, 66]) rows.push([Math.floor(night / 1000) + minutes * 60, 0, [Math.min(2, ids.length - 1)], [0], [0], 2, 1]);
  return { generated_at: now, start_epoch: now - days * 86400, end_epoch: now, days, truncated: false,
    cameras: ids, labels, zones, rows: rows.sort((a, b) => b[0] - a[0]) };
}

function availability() {
  return Object.fromEntries(ids.map((id, index) => [id, hourStarts().map((started_at, hour) => ({
    started_at,
    availability_percent: scenario === "recording-failure" && index === 2 && hour === 23 ? 20
      : index === 1 && hour === 12 ? 82 : 100,
    capture_interruptions: index === 1 && hour % 6 === 0 ? 1 : scenario === "recording-failure" && index === 2 && hour === 23 ? 6 : 0,
  }))]));
}

function history(points, minutes) {
  const now = Date.now();
  return Array.from({ length: points }, (_, index) => {
    const wave = Math.sin(index / 5);
    return {
      sampled_at: new Date(now - (points - 1 - index) * minutes * 60_000).toISOString(),
      cpu_load_percent: 30 + wave * 6 + (index === Math.floor(points / 2) ? 18 : 0),
      memory_used_percent: 48 + wave,
      inference_ms: 17 + wave * 2 + (index === Math.floor(points / 2) ? 40 : 0),
      analysis_coverage_percent: 92 + wave * 4,
      camera_availability_percent: 100,
      rss_bytes: (2000 + index * (minutes / 60) * 4) * 1024 ** 2,
      worker_rss_bytes: 600 * 1024 ** 2,
    };
  });
}

function telemetry() {
  const counts = [3, 2, 1, 1, 0, 0, 1, 4, 9, 8, 6, 7, 9, 6, 5, 8, 10, 12, 9, 7, 6, 5, 4, 6];
  const status = system();
  const short = history(120, 1);
  const long = history(7 * 24 * 4, 15);
  return {
    generated_at: new Date().toISOString(),
    system: { storage: status.storage, service_memory: { application_bytes: 2.1 * 1024 ** 3 } },
    detector: { ...status.detector, runtime: { average_inference_ms: 18.2, failed_inferences: 0 } },
    cameras: cameras().map((camera, index) => ({
      id: camera.id, name: camera.name, connected: camera.connected, capture_connectivity: camera.capture_connectivity,
      capture_reconnects: camera.capture_reconnects || (index === 1 ? 2 : 0),
      activity: { last_24h: { events: 20 + index * 7 } },
    })),
    runtime_history: { short, long },
    process_memory_history: { short, long },
    semantic_search: { enabled: true, state: "ready", queue_depth: 0 },
    activity: {
      last_24h: { events: counts.reduce((sum, value) => sum + value, 0) * 3, object_events: counts.reduce((sum, value) => sum + value, 0) * 2, object_incidents: counts.reduce((sum, value) => sum + value, 0) },
      hourly: hourStarts().map((started_at, index) => ({ started_at, events: counts[index] * 3, object_events: counts[index] * 2, object_incidents: counts[index] })),
    },
    interruption_summary: { hours: 24, controlled: 0, unexpected: 0, unknown: 0, total: 0 },
  };
}

// Synthetic day events for the Timeline rail and Catch up: a few earlier in
// the day (quiet stretches between them) and a burst inside the recording.
function dayEvents(cameraId) {
  const offsets = [-4 * 3600, -2.5 * 3600, -45 * 60, 40, 130, 190, 320, 470, 540];
  const labels = [["person"], ["car"], [], ["person"], ["dog"], ["person", "car"], [], ["car"], ["person"]];
  return offsets.map((offset, index) => {
    const epoch = start + offset;
    return {
      id: 5000 + index, camera_id: cameraId === "all" ? ids[index % ids.length] : cameraId,
      start_epoch: epoch, last_epoch: epoch + 12 + index * 3, created_at: new Date(epoch * 1000).toISOString(),
      has_objects: labels[index].length > 0, labels: labels[index], snapshot_path: "synthetic-preview",
    };
  });
}

function emit() {
  if (scenario === "unavailable") return;
  for (const response of clients) {
    response.write(`event: cameras_state\ndata: ${JSON.stringify(cameras())}\n\n`);
    response.write(`event: system_state\ndata: ${JSON.stringify(system())}\n\n`);
  }
}

function snapshot(id) {
  const index = Math.max(0, ids.indexOf(id));
  const skies = ["#789aa9", "#a9b7bc", "#859a91", "#6f9986", "#8f9299", "#7f8b9a"];
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${cameraWidth(index)}" height="720" viewBox="0 0 1280 720" preserveAspectRatio="xMidYMid slice"><rect width="1280" height="720" fill="${skies[index % skies.length]}"/><path d="M0 310 170 160 420 330 800 120 1280 340V720H0Z" fill="#53695d"/><path d="M0 460H1280V720H0Z" fill="#4a5054"/><path d="M500 400H780L1100 720H160Z" fill="#929391"/><path d="M30 350 260 210 480 350V570H30Z" fill="#d9d4c7"/><rect x="80" y="380" width="300" height="170" fill="#777f80"/><path d="M890 360 1080 230 1250 360V540H890Z" fill="#b1b7ab"/><rect x="940" y="390" width="210" height="140" fill="#596663"/><path d="M400 600h420" stroke="#c6cbcc" stroke-width="6"/><text x="32" y="670" fill="white" font-family="sans-serif" font-size="32">${names[index]} · synthetic preview</text></svg>`;
}

function json(res, value, status = 200) {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(value));
}

function media(req, res, name) {
  // Only generated filenames can be served; never accept an arbitrary path.
  if (!/^(sample\.mp4|part\d+\.ts)$/.test(name)) return json(res, {}, 404);
  const bytes = readFileSync(join(temporary, basename(name)));
  res.setHeader("Content-Type", name.endsWith(".ts") ? "video/mp2t" : "video/mp4");
  res.setHeader("Accept-Ranges", "bytes");
  const range = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range || "");
  if (range) {
    const from = Number(range[1]);
    const to = Math.min(bytes.length - 1, range[2] ? Number(range[2]) : bytes.length - 1);
    if (from > to) { res.statusCode = 416; res.end(); return; }
    res.statusCode = 206;
    res.setHeader("Content-Range", `bytes ${from}-${to}/${bytes.length}`);
    res.setHeader("Content-Length", to - from + 1);
    res.end(bytes.subarray(from, to + 1));
  } else { res.setHeader("Content-Length", bytes.length); res.end(bytes); }
}

server = await createServer({
  root, configFile: false, base: "/", cacheDir: join(temporary, "vite-cache"),
  server: { host: "127.0.0.1", port: Number(process.env.PREVIEW_PORT) || 5182, strictPort: true,
    watch: { usePolling: true, interval: 500 } },
  plugins: [react(), { name: "camera-workspace-preview", configureServer(vite) {
    vite.middlewares.use(async (req, res, next) => {
      const url = new URL(req.url, "http://127.0.0.1");
      const path = url.pathname;
      if (path === "/static/favicon.svg") { res.setHeader("Content-Type", "image/svg+xml"); res.end(readFileSync(join(root, "public/favicon.svg"))); return; }
      if (path.startsWith("/__preview-media/")) return media(req, res, path.split("/").at(-1));
      if (path === "/__preview/phone") {
        const target = url.searchParams.get("view") === "incidents" ? "/incidents" : url.searchParams.get("view") === "timeline" ? `/timeline?camera=driveway&at=${start + 300}` : "/";
        res.setHeader("Content-Type", "text/html; charset=utf-8");
        res.end(`<!doctype html><html><head><title>SurvNG phone preview</title></head><body style="margin:20px;background:#172026;color:#eef3f5;font-family:system-ui"><p>Phone layout · 390 × 844 <a style="color:#8de3d5" href="/__preview">Preview controls</a></p><iframe title="Phone workspace" src="${target}" width="390" height="844" style="border:1px solid #71838b;border-radius:12px"></iframe></body></html>`);
        return;
      }
      if (path === "/__preview") {
        res.setHeader("Content-Type", "text/html; charset=utf-8");
        res.end(`<!doctype html><html><head><title>SurvNG workspace experiment</title><style>body{max-width:740px;margin:64px auto;padding:0 24px;background:#10171b;color:#edf3f5;font:16px/1.6 system-ui}a{color:#8de3d5}button{background:#25343d;border:1px solid #657980;border-radius:6px;color:inherit;padding:10px 16px;cursor:pointer}form{display:inline-block;margin:0 8px 8px 0}</style></head><body><h1>Camera workspace preview</h1><p>Synthetic cameras and footage. No connection to a running SurvNG service.</p><p><a href="/">Live</a> · <a href="/timeline?camera=driveway&at=${start + 300}">Timeline</a> · <a href="/incidents">Incidents</a></p><p><a href="/__preview/phone">Phone Live</a> · <a href="/__preview/phone?view=timeline">Phone Timeline</a> · <a href="/__preview/phone?view=incidents">Phone Incidents</a></p><p>Health scenarios (apply to all preview tabs):</p>${["healthy", "recording-failure", "low-storage", "unavailable"].map((name) => `<form method="post" action="/__preview/scenario?name=${name}"><button>${name}</button></form>`).join("")}<p>Active scenario: <strong>${scenario}</strong>. Reload the app after choosing unavailable to check its initial error state.</p></body></html>`);
        return;
      }
      if (path === "/__preview/scenario" && req.method === "POST") {
        const requested = url.searchParams.get("name");
        if (!["healthy", "recording-failure", "low-storage", "unavailable"].includes(requested)) return json(res, {}, 400);
        scenario = requested; emit();
        res.writeHead(303, { Location: "/__preview" }); res.end(); return;
      }
      if (!path.startsWith("/api/")) return next();
      if (path === "/api/events/stream") {
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
        clients.add(res); res.write("event: connected\ndata: {}\n\n"); emit();
        req.on("close", () => clients.delete(res)); return;
      }
      if (path === "/api/auth/session") return json(res, { enabled: false, user: null });
      if (scenario === "unavailable" && ["/api/cameras", "/api/system/status"].includes(path)) return json(res, { detail: "Preview status unavailable" }, 503);
      if (path === "/api/cameras") return json(res, cameras());
      if (path === "/api/config") return json(res, { cameras: ids.map((id, index) => ({ id, name: names[index], record: true, record_sub: true, live_view: { main: { fit: "cover", focal_x: 70, focal_y: 40, zoom: 1.25 }, live: { fit: "cover", focal_x: 30, focal_y: 60, zoom: 1.5 } } })), retention: { minimum_free_percent: 15, emergency_free_percent: 5 }, detector: { camera_transition_routes: ids.slice(1).map((id) => ({ from_camera: ids[0], to_camera: id, bidirectional: true })) } });
      if (path === "/api/system/status") return json(res, system());
      if (path === "/api/incidents/activity") return json(res, activityRows(Math.min(62, Number(url.searchParams.get("days")) || 14)));
      if (path === "/api/telemetry") return json(res, telemetry());
      if (path === "/api/telemetry/availability") return json(res, { hours: 24, cameras: availability() });
      if (path === "/api/system-review") return json(res, { cadence: "weekly", briefing: { status: "complete", result: { recommendations: [{}, {}, {}, {}] } } });
      if (path === "/api/config/changes") return json(res, { changes: [
        { id: "c1", at: new Date(Date.now() - 2 * 3_600_000).toISOString(), actor: "admin", changes: [{ label: "Retention › Minimum free percent", kind: "value", before: "15", after: "18" }] },
        { id: "c2", at: new Date(Date.now() - 26 * 3_600_000).toISOString(), actor: "admin", changes: [{ label: "Driveway › Zones › Street", kind: "added", before: "not set", after: "added" }] },
        { id: "c3", at: new Date(Date.now() - 27 * 3_600_000).toISOString(), actor: "admin", changes: [{ label: "Detector › Confidence threshold", kind: "value", before: "0.45", after: "0.5" }] },
        { id: "c4", at: new Date(Date.now() - 4 * 86_400_000).toISOString(), actor: "API token Home Assistant", changes: [{ label: "MQTT › Host", kind: "value", before: "broker.local", after: "broker.lan" }] },
      ] });
      if (path === "/api/retention/status") return json(res, { state: "idle", error: "" });
      if (/^\/api\/cameras\/[^/]+\/stream-info$/.test(path)) {
        const index = Math.max(0, ids.indexOf(path.split("/")[3]));
        return json(res, {
          main: { width: cameraWidth(index) * 2, height: 1440, fps: 20, codec: "h265", measured: "recording" },
          live: { width: cameraWidth(index), height: 720, fps: 15, measured: "decoder" },
        });
      }
      if (path === "/api/incident-priority-rules") return json(res, {
        rules: [{ id: 1, label: "person", priority: "high", targets: ids.map((id) => ({ camera_id: id, zone: "Entrance" })) }],
        targets: ids.flatMap((id) => ["Entrance", "Driveway", "Street", "Lawn"].map((zone) => ({ camera_id: id, camera_name: id, zone, object_classes: [] }))) });
      if (path === "/api/incidents/feed") return json(res, { items: [], facets: { camera_ids: [], labels: [], zones: [] }, has_more: false });
      if (path === "/api/faces/people") return json(res, []);
      if (path === "/api/incidents/search") {
        if (scenario === "unavailable") return json(res, { detail: "Preview unavailable" }, 503);
        const filtered = previewIncidents.filter((incident) => (
          (!url.searchParams.has("camera_id") || incident.camera_id === url.searchParams.get("camera_id"))
          && (!url.searchParams.has("object_label") || incident.labels.includes(url.searchParams.get("object_label")))
          && (!url.searchParams.has("zone") || incident.zones.includes(url.searchParams.get("zone")))
          && url.searchParams.get("event_type") !== "motion"
          && new Intl.DateTimeFormat("en-CA", { timeZone: url.searchParams.get("time_zone") || "UTC" }).format(new Date(incident.start_at)) === url.searchParams.get("day")
        ));
        const limit = Math.max(1, Math.min(100, Number(url.searchParams.get("limit")) || 12));
        const offset = Math.max(0, Number(url.searchParams.get("offset")) || 0);
        return json(res, { items: filtered.slice(offset, offset + limit), total: filtered.length,
          facets: { camera_ids: ids, labels: ["person", "car", "dog"], zones: ["Entrance"] } });
      }
      if (path === "/api/incidents/detail" || path.startsWith("/api/incidents/by-event/")) {
        const id = Number(url.searchParams.get("event_ids")?.split(",")[0] || path.split("/").at(-1));
        const incident = previewIncidents.find((item) => item.id === id);
        return json(res, incident || { detail: "Incident unavailable" }, incident ? 200 : 404);
      }
      if (/^\/api\/events\/\d+\/(snapshot|thumbnail)\.jpg$/.test(path)) {
        const incident = previewIncidents.find((item) => item.id === Number(path.split("/")[3]));
        if (!incident) return json(res, {}, 404);
        res.setHeader("Content-Type", "image/svg+xml"); res.end(snapshot(incident.camera_id)); return;
      }
      if (path === "/api/semantic-search/status") return json(res, { enabled: false, state: "disabled" });
      if (/\/(zone-snapshot|snapshot|preview)\.jpg$/.test(path)) {
        res.setHeader("Content-Type", "image/svg+xml"); res.end(snapshot(path.split("/")[3])); return;
      }
      if (path.endsWith("/day.m3u8")) {
        res.setHeader("Content-Type", "application/vnd.apple.mpegurl");
        res.end(readFileSync(join(temporary, "sample.m3u8"), "utf8").replace(/^(part\d+\.ts)$/gm, "/__preview-media/$1")); return;
      }
      if (path.endsWith(".mp4")) return media(req, res, "sample.mp4");
      const rows = [{ start_epoch: start, end_epoch: start + duration, duration, source: url.searchParams.get("source") || "main", camera_id: path.split("/")[3] }];
      if (path.endsWith("/recordings/day")) return json(res, { availability: rows, events: dayEvents(path.split("/")[3]), available_sources: ["main", "live"] });
      if (path.endsWith("/recordings/window")) return json(res, { start_epoch: start, end_epoch: start + duration, recordings: rows });
      if (path.endsWith("/recordings/updates")) return json(res, { availability: [], events: [] });
      if (path === "/api/exports" && req.method === "POST") {
        let body = ""; for await (const chunk of req) body += chunk;
        const payload = JSON.parse(body);
        const job = { ...payload, id: `preview-${jobs.size + 1}`, status: "queued", created_at: new Date().toISOString() };
        jobs.set(job.id, job);
        setTimeout(() => jobs.set(job.id, { ...job, status: "completed", download_url: "/__preview-media/sample.mp4" }), 1500);
        return json(res, job);
      }
      if (path === "/api/exports") return json(res, [...jobs.values()]);
      if (path.startsWith("/api/exports/")) return json(res, jobs.get(path.split("/").at(-1)) || {});
      // Test mutations cannot reach real camera controls.
      return json(res, { detail: "This operation is not part of the isolated preview" }, 404);
    });
  } }],
});
await server.listen();
const timer = setInterval(emit, 15_000);
console.log(`Synthetic workspace preview: ${server.resolvedUrls.local[0]}__preview`);
console.log(`Timeline: ${server.resolvedUrls.local[0]}timeline?camera=driveway&at=${start + 300}`);
async function stop() { clearInterval(timer); for (const res of clients) res.end(); await server.close(); rmSync(temporary, { recursive: true, force: true }); process.exit(0); }
process.on("SIGINT", stop); process.on("SIGTERM", stop);
