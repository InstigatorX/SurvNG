// Incidents (/incidents) on a desktop: today's gallery with the filter pane.
// This morning's incidents from shell.mjs plus the rest of the day's comings
// and goings (deliveries by Amazon, FedEx and USPS, the dog, early starts), a
// few of the oldest already marked reviewed, and both review toggles pressed
// so reviewed and unreviewed incidents show together.
import { INCIDENTS, incidentCard, incidentPicture, publicCard } from "../shell.mjs";

const at = (hour, minute) => ((hour - 10) * 60 + (minute - 30)) * 60;

// The rest of the day, beside the shell's story (event ids clear of its 866–990).
const MORE = [
  incidentCard({ id: "incident-street-1003", camera: "street", at: at(10, 3), seconds: 52, event: 860, zones: ["Sidewalk"],
    subjects: [{ kind: "van", x: 520, y: 610, s: 0.95, color: "#e9ecef" }, { kind: "person", x: 880, y: 448, s: 0.72, color: "#1f3a5a" }, { kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" }] }),
  incidentCard({ id: "incident-front-door-1005", camera: "front-door", at: at(10, 5), seconds: 22, event: 858, zones: ["Porch"],
    subjects: [{ kind: "person", x: 660, y: 610, s: 1.2, color: "#1f3a5a" }, { kind: "package", x: 610, y: 560, s: 1 }] }),
  incidentCard({ id: "incident-side-yard-0952", camera: "side-yard", at: at(9, 52), seconds: 30, event: 854, zones: ["Lawn"],
    subjects: [{ kind: "dog", x: 760, y: 600, s: 1.1 }] }),
  incidentCard({ id: "incident-garage-0938", camera: "garage", at: at(9, 38), seconds: 27, event: 849, zones: ["Garage apron"],
    subjects: [{ kind: "person", x: 520, y: 650, s: 1.15, color: "#6b2f5a" }] }),
  incidentCard({ id: "incident-front-door-0933", camera: "front-door", at: at(9, 33), seconds: 19, event: 846, zones: ["Porch"],
    subjects: [{ kind: "person", x: 740, y: 620, s: 1.2, color: "#4d148c" }, { kind: "package", x: 560, y: 570, s: 1 }] }),
  incidentCard({ id: "incident-street-0931", camera: "street", at: at(9, 31), seconds: 40, event: 843, zones: ["Sidewalk"],
    subjects: [{ kind: "van", x: 620, y: 610, s: 0.95, color: "#f1f1f1" }, { kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" }] }),
  incidentCard({ id: "incident-front-driveway-0904", camera: "front-driveway", at: at(9, 4), seconds: 35, event: 838, zones: ["Driveway"],
    subjects: [{ kind: "person", x: 820, y: 640, s: 1.15, color: "#7a3b3b" }, { kind: "dog", x: 950, y: 645, s: 0.9 }] }),
  incidentCard({ id: "incident-street-0806", camera: "street", at: at(8, 6), seconds: 44, event: 830, zones: ["Sidewalk"],
    subjects: [{ kind: "van", x: 470, y: 610, s: 0.95, color: "#7d93a8" }, { kind: "person", x: 820, y: 448, s: 0.72, color: "#1f3a5a" }, { kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" }] }),
  incidentCard({ id: "incident-garage-0831", camera: "garage", at: at(8, 31), seconds: 33, event: 836, zones: ["Garage apron"],
    subjects: [{ kind: "person", x: 640, y: 650, s: 1.15, color: "#2f4f7f" }] }),
  incidentCard({ id: "incident-front-door-0809", camera: "front-door", at: at(8, 9), seconds: 16, event: 832, zones: ["Porch"],
    subjects: [{ kind: "person", x: 520, y: 610, s: 1.2, color: "#1f3a5a" }, { kind: "package", x: 680, y: 585, s: 1 }] }),
  incidentCard({ id: "incident-side-yard-0750", camera: "side-yard", at: at(7, 50), seconds: 24, event: 827, zones: ["Lawn"],
    subjects: [{ kind: "dog", x: 380, y: 640, s: 1.1 }] }),
  incidentCard({ id: "incident-back-patio-0742", camera: "back-patio", at: at(7, 42), seconds: 58, event: 824, zones: ["Patio"],
    subjects: [{ kind: "person", x: 360, y: 610, s: 1.05, color: "#7a3b3b" }, { kind: "dog", x: 560, y: 650, s: 1.1 }] }),
  incidentCard({ id: "incident-front-door-0712", camera: "front-door", at: at(7, 12), seconds: 25, event: 818, zones: ["Porch"],
    subjects: [{ kind: "person", x: 620, y: 600, s: 1.2, color: "#2f4f7f" }] }),
  incidentCard({ id: "incident-front-driveway-0705", camera: "front-driveway", at: at(7, 5), seconds: 31, event: 815, zones: ["Driveway"],
    subjects: [{ kind: "car", x: 360, y: 560, s: 1.15, color: "#3d4f66" }, { kind: "person", x: 700, y: 600, s: 1.05, color: "#2f4f7f" }] }),
  incidentCard({ id: "incident-street-0640", camera: "street", at: at(6, 40), seconds: 14, event: 809, zones: ["Sidewalk"],
    subjects: [{ kind: "person", x: 300, y: 448, s: 0.75, color: "#b5462f" }, { kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" }] }),
  incidentCard({ id: "incident-front-door-0658", camera: "front-door", at: at(6, 58), seconds: 21, event: 812, zones: ["Porch"],
    subjects: [{ kind: "person", x: 600, y: 610, s: 1.2, color: "#3c5a3c" }] }),
  incidentCard({ id: "incident-back-patio-0618", camera: "back-patio", at: at(6, 18), seconds: 36, event: 803, zones: ["Patio"],
    subjects: [{ kind: "dog", x: 420, y: 640, s: 1.1 }] }),
];

// Checked off already: the early part of the morning and a few since.
const REVIEWED = new Set(["incident-back-patio-0618", "incident-front-door-0658", "incident-street-0640", "incident-front-driveway-0705", "incident-front-door-0712",
  "incident-back-patio-0731", "incident-front-driveway-0758", "incident-street-0958", "incident-back-patio-0947", "incident-garage-0938"]);

// Which delivery a van (or its driver) was, as the Delivery vehicle classifier tagged it.
const CLASSES = {
  "incident-street-1011": "delivery_vehicle:ups",
  "incident-street-0931": "delivery_vehicle:fedex",
  "incident-street-1003": "delivery_vehicle:usps",
  "incident-street-0806": "delivery_vehicle:amazon",
};

// The driveway story's dog was only seen on the other cameras, not on this cover
// picture, so the gallery tile lists just what the picture shows.
const withoutDog = (card) => ({
  ...card, labels: card.labels.filter((label) => label !== "dog"),
  events: card.events.map((event) => ({ ...event, labels: event.labels.filter((label) => label !== "dog") })),
});

// Zones as configured on the cameras (shell.mjs CAMERA_SETUP): the driveway story
// went on to the front door's Porch, and the side-yard walker is listed on the
// Lawn the path crosses, which keeps the Zones list to six names that all show.
const ZONE_FIX = { "incident-story-1": ["Driveway", "Lawn", "Porch"], "incident-side-yard-1029": ["Lawn"] };
const withZones = (card, zones) => ({
  ...card, zones,
  objects: card.objects.map((object) => ({ ...object, zones: object.zones.filter((name) => zones.includes(name)) })),
  events: card.events.map((event) => (event.objects
    ? { ...event, objects: event.objects.map((object) => ({ ...object, zones: object.zones.filter((name) => zones.includes(name)) })) } : event)),
});

const CARDS = [...INCIDENTS, ...MORE]
  .map((card) => (card.id === "incident-story-1" ? withoutDog(card) : card))
  .map((card) => (ZONE_FIX[card.id] ? withZones(card, ZONE_FIX[card.id]) : card))
  .map((card) => ({ ...card, review_verdict: REVIEWED.has(card.id) ? "reviewed" : null }))
  .sort((left, right) => right.start_epoch - left.start_epoch);

// Cover pictures for the gallery. The camera's burned-in time is left off: at tile
// size it is unreadable and sits under the object badges, and the tile already
// shows the time. Delivery vans get their company's stripe colours.
const STRIPES = { "delivery_vehicle:amazon": ["#232f3e", "#ff9900"], "delivery_vehicle:fedex": ["#4d148c", "#ff6200"], "delivery_vehicle:usps": ["#1f4e9c", "#c8102e"] };
function picture(card) {
  let svg = incidentPicture(card).replace(/<text[^>]*DejaVu Sans Mono[^>]*>[^<]*<\/text>/, "");
  const stripe = STRIPES[CLASSES[card.id]];
  if (stripe) {
    svg = svg.replace(/<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)" fill="#f2b705"\/>/, (_, x, y, width, height) => {
      const split = Number(width) * 0.65;
      return `<rect x="${x}" y="${y}" width="${split}" height="${height}" fill="${stripe[0]}"/>`
        + `<rect x="${Number(x) + split}" y="${y}" width="${Number(width) - split}" height="${height}" fill="${stripe[1]}"/>`;
    });
  }
  return svg;
}

const byObservation = new Map(CARDS.map((card) => [card.snapshot_observation_id, card]));
const byEvent = new Map(CARDS.flatMap((card) => card.event_ids.map((id) => [id, card])));

// Named people (face capture) and the ones seen today.
const PEOPLE = [{ id: 1, name: "Alex" }, { id: 2, name: "Sam" }, { id: 3, name: "Jordan" }, { id: 4, name: "Riley" }];
const PEOPLE_TODAY = [1, 2, 4];

const klass = (key, label, prompts, visits) => ({ key, label, archived: false, prompts, measured: false, samples: visits + 2, visits, in_probe: false, example: null, logo: null });
const CLASSIFIERS = [{
  key: "delivery_vehicle", name: "Delivery vehicle", enabled: true, labels: ["truck", "car"], noun: "vehicle", background: "auto",
  other_prompts: ["a car", "a pickup truck"], min_side: 64, revision: 4, state: "smart_search_off",
  other_tags: { samples: 9, visits: 6 }, ignored: { visits: 1 }, other_example: null,
  classes: [klass("amazon", "Amazon", ["a blue Amazon delivery van"], 7), klass("fedex", "FedEx", ["a white FedEx van"], 5),
    klass("ups", "UPS", ["a brown UPS truck"], 9), klass("usps", "USPS", ["a white USPS mail truck"], 11)],
  min_visits: 2,
}];

const values = (text) => String(text || "").split(",").map((item) => item.trim()).filter(Boolean);

function searchPayload(url) {
  const params = url.searchParams;
  const type = params.get("event_type") || "motion";
  const cameras = values(params.get("camera_id"));
  const labels = values(params.get("object_label"));
  const zones = values(params.get("zone"));
  const classes = values(params.get("object_class"));
  const review = params.get("review") || "";
  const floor = Number(params.get("min_confidence") || 0);
  const limit = Math.max(1, Math.min(Number(params.get("limit")) || 18, 100));
  const offset = Math.max(0, Number(params.get("offset")) || 0);
  const day = params.get("day") || params.get("end_day") || "2026-11-25";
  const start = params.get("start_day") || day;
  const today = start <= "2026-11-25" && day >= "2026-11-25";
  const scanned = today ? CARDS.filter((card) => type === "object" ? card.has_objects : type === "motion" ? !card.has_objects : true) : [];
  const matched = scanned.filter((card) => (!cameras.length || card.camera_ids.some((id) => cameras.includes(id)))
    && (!labels.length || card.labels.some((label) => labels.includes(label)))
    && (!zones.length || card.zones.some((name) => zones.includes(name)))
    && (!classes.length || classes.includes(CLASSES[card.id]))
    && (!floor || !card.has_objects || card.objects.some((object) => object.confidence >= floor))
    && (!review || (card.review_verdict === "reviewed") === (review === "reviewed")));
  const compact = params.get("compact") === "true";
  const items = matched.slice(offset, offset + limit).map((card) => {
    const item = publicCard(card);
    if (compact) delete item.events;
    return item;
  });
  const result = {
    items, total: matched.length, limit, offset, day, start_day: start, end_day: day, time_zone: params.get("time_zone") || "America/New_York",
    start_at: "2026-11-25T05:00:00+00:00", end_at: "2026-11-26T05:00:00+00:00",
    facets: {
      camera_ids: [...new Set(scanned.flatMap((card) => card.camera_ids))].sort(),
      labels: [...new Set(scanned.flatMap((card) => card.labels))].sort(),
      zones: [...new Set(scanned.flatMap((card) => card.zones))].sort(),
      object_classes: [...new Set(scanned.map((card) => CLASSES[card.id]).filter(Boolean))].sort(),
    },
  };
  if (params.has("start_day") && offset === 0) result.day_counts = today ? { "2026-11-25": matched.length } : {};
  return result;
}

export default async function ({ browser, origin, outdir, h }) {
  const handler = (ctx) => {
    const { path, url } = ctx;
    if (path === "/api/incidents/search") return ctx.json(searchPayload(url)), true;
    if (path === "/api/incidents/people") {
      const day = url.searchParams.get("day") || url.searchParams.get("end_day") || "";
      return ctx.json({ person_ids: day === "2026-11-25" ? PEOPLE_TODAY : [], complete: true, start_day: url.searchParams.get("start_day") || day, end_day: day, time_zone: "America/New_York" }), true;
    }
    if (path === "/api/face-names") return ctx.json({ people: PEOPLE }), true;
    if (path === "/api/object-classifiers") return ctx.json({ job: { state: "stopped" }, classifiers: structuredClone(CLASSIFIERS) }), true;
    if (path === "/api/semantic-search/status") return ctx.json({ enabled: false, state: "disabled", implementation: "mobileclip2_openvino", evidence_count: 0, event_count: 0 }), true;
    let match = path.match(/^\/api\/incidents\/observations\/([^/]+)\/snapshot$/);
    if (match && byObservation.has(decodeURIComponent(match[1]))) return ctx.svg(picture(byObservation.get(decodeURIComponent(match[1])))), true;
    match = path.match(/^\/api\/events\/(\d+)\/(snapshot|thumbnail)\.jpg$/);
    if (match && byEvent.has(Number(match[1]))) return ctx.svg(picture(byEvent.get(Number(match[1])))), true;
    return false;
  };
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, { viewport: { width: 1440, height: 1348 }, handler });
  await page.goto(`${origin}/survng/incidents`);
  const tiles = page.locator("#incident-results .live-activity-item");
  await tiles.first().waitFor();
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  // Show reviewed incidents too: press the second review toggle.
  await page.getByRole("group", { name: "Review filter" }).getByRole("button", { name: "Reviewed", exact: true }).click();
  await page.waitForFunction(() => document.querySelectorAll("#incident-results .live-activity-item.is-reviewed").length > 0);
  // Fold the camera list (the tiles name the cameras) and open Zones and People,
  // so the pane shows the object, class, zone and people choices.
  const pane = page.getByRole("complementary", { name: "Incident filters" });
  await pane.locator("summary", { hasText: "Cameras" }).click();
  await pane.locator("summary", { hasText: "Zones" }).click();
  await pane.locator("summary", { hasText: "People" }).click();
  await page.mouse.move(5, 1343);
  await page.waitForFunction(() => [...document.querySelectorAll("#incident-results .live-activity-item img")]
    .filter((image) => image.getBoundingClientRect().top < innerHeight).every((image) => image.complete && image.naturalWidth > 0));
  const file = `${outdir}/incidents-gallery.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
