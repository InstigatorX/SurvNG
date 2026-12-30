// Property (/property) on a desktop: a north-up aerial photo of the house (a
// synthetic example, 60 m square, street along the south edge), all six cameras
// placed with their view wedges, three zones outlined on the ground, and Side
// Yard's "Side path" lit up by the person who walked it a few seconds ago (the
// 10:29 Side Yard incident in shell.mjs).
import { CONFIG } from "../shell.mjs";

const SIZE = 1200; // aerial picture pixels; 60 m across, so 20 px per meter
const GROUND_M = 60;
const u = (px) => Math.round((px / SIZE) * 10000) / 10000;

// ---------------------------------------------------------------------------
// Configuration: the photo and what is placed on it
// ---------------------------------------------------------------------------

const IMAGE = {
  latitude: 40.65132,
  longitude: -74.34871,
  address: "Example property",
  width_m: GROUND_M,
  height_m: GROUND_M,
  image_path: "property/aerial.jpg",
  source: "demo",
  attribution: "Synthetic example",
  captured_at: "2025-07-18T00:00:00+00:00",
  resolution_m: 0.15,
  fetched_at: "2026-10-03T19:42:11.381204+00:00",
};

// Where each camera is mounted (picture pixels), where it points and how far it sees.
const PLACEMENTS = [
  { camera_id: "front-door", make: "Reolink", model: "Video Doorbell PoE", hfov: 150, at: [580, 640], heading: 180, range: 9 },
  { camera_id: "front-driveway", make: "Reolink", model: "RLC-811A", hfov: 87, at: [822, 642], heading: 150, range: 19.5 },
  { camera_id: "side-yard", make: "Amcrest", model: "IP8M-2496E", hfov: 70, at: [332, 338], heading: 220, range: 15 },
  { camera_id: "garage", make: "Reolink", model: "RLC-510A", hfov: 90, at: [941, 642], heading: 180, range: 9 },
  { camera_id: "back-patio", make: "Reolink", model: "RLC-520A", hfov: 80, at: [580, 330], heading: 0, range: 14 },
  { camera_id: "street", make: "Amcrest", model: "IP8M-2496E", hfov: 65, at: [338, 642], heading: 195, range: 23 },
].map(({ camera_id, make, model, hfov, at: [x, y], heading, range }) => ({
  camera_id, make, model, hfov_deg: hfov, x: u(x), y: u(y), heading_deg: heading, range_m: range,
}));

const rect = (x1, y1, x2, y2) => [[x1, y1], [x2, y1], [x2, y2], [x1, y2]].map(([x, y]) => ({ x: u(x), y: u(y) }));

// Zones outlined on the ground (the zones themselves are drawn on each camera's picture).
const OVERLAYS = [
  { camera_id: "front-driveway", zone_name: "Driveway", points: rect(856, 802, 1026, 958) },
  { camera_id: "garage", zone_name: "Garage apron", points: rect(881, 712, 1001, 790) },
  { camera_id: "side-yard", zone_name: "Side path", points: rect(206, 388, 272, 600) },
];

// The camera zones this install has configured. Fewer than the shared fixture so
// the whole Zones list (three placed, Lawn still to place) fits above the
// assistant button at 1440 px wide.
const CONFIGURED_ZONES = {
  "front-driveway": ["Driveway"],
  "side-yard": ["Side path", "Lawn"],
  garage: ["Garage apron"],
};

function configWithProperty() {
  const config = structuredClone(CONFIG);
  for (const camera of config.cameras) {
    const keep = CONFIGURED_ZONES[camera.id] || [];
    camera.zones = (camera.zones || []).filter((zone) => keep.includes(zone.name));
  }
  config.property = {
    image: { ...IMAGE },
    address: IMAGE.address,
    latitude: IMAGE.latitude,
    longitude: IMAGE.longitude,
    width_m: GROUND_M,
    cameras: structuredClone(PLACEMENTS),
    zones: structuredClone(OVERLAYS),
  };
  return config;
}

export default async function ({ browser, origin, outdir, h }) {
  const config = configWithProperty();
  const handler = (ctx) => {
    const { path } = ctx;
    if (path === "/api/config") return ctx.json(structuredClone(config)), true;
    if (path === "/api/property/imagery" && ctx.method === "GET") return ctx.svg(`<svg xmlns="http://www.w3.org/2000/svg" width="${SIZE}" height="${SIZE}"><image href="${h.photo("property")}" width="${SIZE}" height="${SIZE}"/></svg>`), true;
    if (path === "/api/property/activity") {
      // GET /api/property/activity: the last 90 seconds of zoned detections.
      return ctx.json({
        seconds: 90,
        events: [{ camera_id: "side-yard", timestamp: h.isoAt(-6), zones: ["Lawn", "Side path"], classes: ["person"] }],
      }), true;
    }
    return false;
  };
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    // 1440 px wide, and just tall enough that the photo stage is square (the UI
    // stretches the picture to fill it): 1068 x 1068 CSS px.
    viewport: { width: 1440, height: 1189 },
    handler,
  });
  await page.goto(`${origin}/survng/property`);
  await page.locator(".property-stage img").waitFor();
  await page.waitForFunction(() => {
    const image = document.querySelector(".property-stage img");
    return image?.complete && image.naturalWidth > 0;
  });
  await page.locator(".property-icon-group").first().waitFor();
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  const file = `${outdir}/property.png`;
  await h.shoot(page, file, { settleMs: 1000 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
