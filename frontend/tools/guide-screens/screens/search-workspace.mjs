// Search (/search) on a desktop after a Smart Search for "person in a blue
// jacket": the camera list, person attribute filters and recent searches on
// the left, and the matches (pictures, match strength, camera and time,
// attribute chips) on the right. The two matches from this morning are the
// shell's 09:20 Side Yard and 08:52 Garage incidents (blue jacket); the rest
// are from earlier days in the 30-day window. The viewport is tall enough for
// the whole left column (cameras, every attribute group and Recent searches,
// which search.md mentions) to show without scrolling or a cut-off row.
import { CONFIG, incidentById, incidentPicture, subjectBox } from "../shell.mjs";

const QUERY = "person in a blue jacket";
// Header (110 px) plus the left column's full height with two earlier
// searches and this one in Recent searches.
const VIEWPORT_HEIGHT = 1264;
const BLUE = "#2f4f7f";

// Every attribute the server offers (semantic_attributes.DEFAULT_PERSON_ATTRIBUTES,
// all calibrated), as attribute_catalog() lists them.
const ATTRIBUTE_GROUPS = [
  { key: "gender", label: "Gender", attributes: [{ key: "male", label: "Male" }, { key: "female", label: "Female" }] },
  { key: "bag", label: "Bag", attributes: [{ key: "backpack", label: "Backpack" }, { key: "handbag", label: "Handbag" }] },
  { key: "glasses", label: "Glasses", attributes: [{ key: "glasses", label: "Glasses" }] },
  { key: "headwear", label: "Headwear", attributes: [{ key: "hat", label: "Hat" }, { key: "helmet", label: "Helmet" }, { key: "hood", label: "Hood" }] },
  { key: "face_covering", label: "Face covering", attributes: [{ key: "mask", label: "Mask" }] },
  { key: "upper_clothing", label: "Upper clothing", attributes: [{ key: "short_sleeves", label: "Short sleeves" }, { key: "long_sleeves", label: "Long sleeves" }, { key: "jacket", label: "Jacket" }, { key: "vest", label: "Safety vest" }] },
  { key: "lower_clothing", label: "Lower clothing", attributes: [{ key: "trousers", label: "Trousers" }, { key: "shorts", label: "Shorts" }, { key: "skirt_dress", label: "Skirt or dress" }] },
];

/** GET /api/semantic-search/status (SemanticSearchService.status()): ready, 30-day window in memory. */
function searchStatus(h) {
  const generation = "mobileclip2-s2-ov-3f9c1e";
  return {
    enabled: true, state: "ready", backfill_active: false,
    implementation: "mobileclip2_openvino", model: "", device: "GPU", configured_device: "GPU", fallback_active: false,
    generation, error: "", initialization_attempts: 1, retry_in_seconds: 0,
    queue_depth: 0, indexed_since_start: 412, skipped_missing_since_start: 0, worker_pid: 2214,
    search_cache: {
      mode: "exact_recent_window", state: "ready", generation, rows: 18_406, delta_rows: 3, bytes: 37_695_488,
      error: "", candidate_cap: null, window_days: 30, horizon: h.isoAt(-30 * 86400 - 3 * 3600),
      older_rows: 21_870, older_read_seconds: 2.2,
    },
    attributes: { state: "ready", detail: "", calibration_path: "/srv/survng/storage/semantic/attribute-calibration.json", groups: ATTRIBUTE_GROUPS, stale: false },
    evidence_count: 40_276, event_count: 4_812,
  };
}

// The matches, best first. `at` is seconds from NOW; `subjects` is what the
// picture shows; the matched person is `subjects[match]`.
function matches(h) {
  const today = (id) => {
    const card = incidentById(id);
    return { card, subjects: card._subjects };
  };
  const side = today("incident-side-yard-0920");
  const garage = today("incident-garage-0852");
  const days = (d, hh, mm) => Date.parse(`2026-11-${String(d).padStart(2, "0")}T${String(hh + 5).padStart(2, "0")}:${String(mm).padStart(2, "0")}:00Z`) / 1000 - h.NOW / 1000;
  return [
    { event: 905, incident: "incident-side-yard-0920", camera: "side-yard", at: Date.parse(side.card.created_at) / 1000 - h.NOW / 1000, subjects: side.subjects, match: 0,
      score: 0.3312, strength: "strong_match", attributes: { male: 0.93, jacket: 0.87, trousers: 0.82 } },
    { event: 851, incident: "incident-front-door-1124-1742", camera: "front-door", at: days(24, 17, 42), match: 0,
      subjects: [{ kind: "person", x: 640, y: 610, s: 1.25, color: BLUE }],
      score: 0.3271, strength: "strong_match", attributes: { male: 0.91, jacket: 0.84, trousers: 0.8 } },
    { event: 896, incident: "incident-garage-0852", camera: "garage", at: Date.parse(garage.card.created_at) / 1000 - h.NOW / 1000, subjects: garage.subjects, match: 1,
      score: 0.3205, strength: "strong_match", attributes: { male: 0.9, jacket: 0.79, trousers: 0.77 } },
    { event: 812, incident: "incident-front-driveway-1123-0814", camera: "front-driveway", at: days(23, 8, 14), match: 1,
      subjects: [{ kind: "car", x: 360, y: 560, s: 1.15, color: "#3d4f66" }, { kind: "person", x: 820, y: 600, s: 1.05, color: BLUE }],
      score: 0.3094, strength: "possible_match", attributes: { male: 0.88, jacket: 0.72, trousers: 0.81 } },
    { event: 774, incident: "incident-back-patio-1121-1606", camera: "back-patio", at: days(21, 16, 6), match: 0,
      subjects: [{ kind: "person", x: 420, y: 610, s: 1.1, color: "#2d5fa8" }],
      score: 0.3018, strength: "possible_match", attributes: { female: 0.86, jacket: 0.7, trousers: 0.76 } },
    { event: 731, incident: "incident-street-1119-1233", camera: "street", at: days(19, 12, 33), match: 0,
      subjects: [{ kind: "person", x: 700, y: 448, s: 0.8, color: BLUE }, { kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" }],
      score: 0.2962, strength: "possible_match", attributes: { male: 0.84, jacket: 0.68 } },
    { event: 688, incident: "incident-side-yard-1117-0948", camera: "side-yard", at: days(17, 9, 48), match: 0,
      subjects: [{ kind: "person", x: 560, y: 600, s: 1.0, color: "#2d5fa8" }],
      score: 0.2911, strength: "possible_match", attributes: { male: 0.87, long_sleeves: 0.66, trousers: 0.79 } },
    { event: 642, incident: "incident-front-door-1114-1508", camera: "front-door", at: days(14, 15, 8), match: 0,
      subjects: [{ kind: "person", x: 520, y: 600, s: 1.2, color: "#35507a" }, { kind: "package", x: 650, y: 585, s: 1 }],
      score: 0.2874, strength: "possible_match", attributes: { male: 0.89, jacket: 0.71, trousers: 0.83 } },
    { event: 603, incident: "incident-garage-1112-0741", camera: "garage", at: days(12, 7, 41), match: 0,
      subjects: [{ kind: "person", x: 900, y: 620, s: 1.15, color: BLUE }],
      score: 0.2841, strength: "possible_match", attributes: { male: 0.9, jacket: 0.69, trousers: 0.8 } },
    { event: 561, incident: "incident-back-patio-1109-1322", camera: "back-patio", at: days(9, 13, 22), match: 0,
      subjects: [{ kind: "person", x: 300, y: 615, s: 1.05, color: "#2b4a78" }],
      score: 0.2809, strength: "possible_match", attributes: { male: 0.85, long_sleeves: 0.71, trousers: 0.78 } },
    { event: 517, incident: "incident-front-driveway-1106-1805", camera: "front-driveway", at: days(6, 18, 5), match: 0,
      subjects: [{ kind: "person", x: 560, y: 600, s: 1.0, color: BLUE }],
      score: 0.2783, strength: "possible_match", attributes: { female: 0.83, jacket: 0.66, trousers: 0.74 } },
    { event: 470, incident: "incident-street-1103-1117", camera: "street", at: days(3, 11, 17), match: 0,
      subjects: [{ kind: "person", x: 420, y: 450, s: 0.8, color: "#2d5fa8" }],
      score: 0.2752, strength: "possible_match", attributes: { male: 0.82, jacket: 0.64 } },
  ];
}

/** One POST /api/semantic-search result, as semantic_routes.hydrate_results builds it. */
function result(h, spec) {
  const box = subjectBox(spec.subjects[spec.match]);
  const bbox = [box.x1, box.y1, box.x2, box.y2];
  return {
    incident_id: spec.incident,
    establishment: null,
    score: spec.score,
    rank_score: spec.score,
    match_strength: spec.strength,
    component_scores: { full: Math.round((spec.score - 0.035) * 1e6) / 1e6, object: spec.score },
    attributes: spec.attributes,
    evidence: { source_kind: "object_crop", source_key: `${spec.event}:person:${spec.match + 1}`, object_label: "person", bbox, observation_id: null },
    event: { id: spec.event, camera_id: spec.camera, kind: "object", created_at: h.isoAt(spec.at) },
    snapshot_url: `/survng/api/events/${spec.event}/snapshot.jpg`,
    thumbnail_url: `/survng/api/events/${spec.event}/thumbnail.jpg?width=320&quality=82&focus_bbox=${bbox.join(",")}&aspect_w=16&aspect_h=11`,
  };
}

export default async function ({ browser, origin, outdir, h }) {
  const specs = matches(h);
  const searches = [];
  const handler = async (ctx) => {
    const { path, method } = ctx;
    if (path === "/api/config") {
      const config = structuredClone(CONFIG);
      config.semantic_search.enabled = true;
      return ctx.json(config), true;
    }
    if (path === "/api/semantic-search/status") return ctx.json(searchStatus(h)), true;
    if (path === "/api/speech/status") return ctx.json({ enabled: false, state: "disabled", reason: "", cameras: {}, transcriber: null, models: null }), true;
    if (path === "/api/semantic-search" && method === "POST") {
      const body = ctx.body() || {};
      searches.push(body);
      const camera = (body.camera_ids || [])[0];
      const rows = specs.filter((spec) => !camera || spec.camera === camera).map((spec) => result(h, spec));
      return ctx.json({ query: String(body.query || "").trim(), attributes: body.attributes || [], count: rows.length, results: rows }), true;
    }
    const match = path.match(/^\/api\/events\/(\d+)\/(snapshot|thumbnail)\.jpg$/);
    const spec = match && specs.find((item) => item.event === Number(match[1]));
    if (spec) {
      if (spec.incident.startsWith("incident-") && incidentById(spec.incident)) return ctx.svg(incidentPicture(incidentById(spec.incident))), true;
      return ctx.svg(h.sceneSvg(spec.camera, { subjects: spec.subjects, stamp: h.NOW + spec.at * 1000 })), true;
    }
    return false;
  };
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    viewport: { width: 1440, height: VIEWPORT_HEIGHT },
    handler,
    storage: {
      "survng.semanticSearchHistory.v1": [
        { query: "white delivery van", cameraId: "street", attributes: [], searchedAt: "2026-11-23T19:12:40.000Z" },
        { query: "", cameraId: "", attributes: ["backpack"], searchedAt: "2026-11-18T22:41:02.000Z" },
      ],
    },
  });
  await page.goto(`${origin}/survng/search`);
  await page.locator(".search-camera-list button").nth(6).waitFor();
  await page.getByText("4,812 incidents indexed").waitFor();
  // Dismiss the assistant's first-run tip the way a user would.
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  const input = page.getByLabel("Describe what to find");
  await input.click();
  await input.pressSequentially(QUERY, { delay: 15 });
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await page.getByText(`${specs.length} visual matches`).waitFor();
  await page.waitForFunction(() => [...document.querySelectorAll(".semantic-result-image img")].every((image) => image.complete && image.naturalWidth > 0));
  // Move the pointer off the results so no card shows a hover state.
  await page.mouse.move(1430, 890);
  const file = `${outdir}/search-workspace.png`;
  await h.shoot(page, file, { settleMs: 900 });
  await context.close();
  if (searches.length !== 1) errors.push(`expected one search, saw ${searches.length}`);
  return { files: [file], unhandled: unhandled(), errors };
}
