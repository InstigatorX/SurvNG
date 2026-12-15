// Property (/property) on a desktop: a north-up aerial photo of the house (a
// drawn stand-in, 60 m square, street along the south edge), all six cameras
// placed with their view wedges, three zones outlined on the ground, and Side
// Yard's "Side path" lit up by the person who walked it a few seconds ago (the
// 10:29 Side Yard incident in shell.mjs).
import { CONFIG } from "../shell.mjs";

const SIZE = 1200; // aerial picture pixels; 60 m across, so 20 px per meter
const GROUND_M = 60;
const u = (px) => Math.round((px / SIZE) * 10000) / 10000;

// ---------------------------------------------------------------------------
// The aerial stand-in photo
// ---------------------------------------------------------------------------

function tree(x, y, r, tone = "#355f2f") {
  // Canopy seen from above with its shadow falling north-west.
  const lobes = [[0, 0, 1], [-0.42, -0.25, 0.62], [0.4, -0.3, 0.6], [0.35, 0.38, 0.62], [-0.38, 0.36, 0.58]];
  return `<g>
    <g fill="#14240f" opacity=".45">${lobes.map(([dx, dy, s]) => `<circle cx="${x + dx * r - r * 0.32}" cy="${y + dy * r - r * 0.42}" r="${r * s}"/>`).join("")}</g>
    <g fill="${tone}">${lobes.map(([dx, dy, s]) => `<circle cx="${x + dx * r}" cy="${y + dy * r}" r="${r * s}"/>`).join("")}</g>
    <g fill="#5d8f4a" opacity=".55">${lobes.map(([dx, dy, s]) => `<circle cx="${x + dx * r + r * 0.12 * s}" cy="${y + dy * r + r * 0.1 * s}" r="${r * s * 0.55}"/>`).join("")}</g>
    <circle cx="${x}" cy="${y}" r="${r}" fill="url(#leaf)" opacity=".5"/>
  </g>`;
}

function shrub(x, y, r) {
  return `<circle cx="${x - r * 0.3}" cy="${y - r * 0.4}" r="${r}" fill="#14240f" opacity=".4"/><circle cx="${x}" cy="${y}" r="${r}" fill="#2f5a2a"/><circle cx="${x + r * 0.2}" cy="${y + r * 0.2}" r="${r * 0.55}" fill="#4f8040" opacity=".7"/>`;
}

function carTop(x, y, { length = 92, width = 38, paint = "#3d4f66", heading = "ns" } = {}) {
  // A parked car from above, centred on (x, y); "ns" points north-south.
  const body = heading === "ns"
    ? { w: width, h: length }
    : { w: length, h: width };
  const left = x - body.w / 2;
  const top = y - body.h / 2;
  const glass = heading === "ns"
    ? `<rect x="${left + 5}" y="${top + body.h * 0.22}" width="${body.w - 10}" height="${body.h * 0.16}" rx="4" fill="#1c2630"/>
       <rect x="${left + 6}" y="${top + body.h * 0.7}" width="${body.w - 12}" height="${body.h * 0.11}" rx="4" fill="#1c2630"/>
       <rect x="${left + 6}" y="${top + body.h * 0.38}" width="${body.w - 12}" height="${body.h * 0.32}" rx="3" fill="${paint}" opacity=".85"/>`
    : `<rect x="${left + body.w * 0.62}" y="${top + 5}" width="${body.w * 0.16}" height="${body.h - 10}" rx="4" fill="#1c2630"/>
       <rect x="${left + body.w * 0.19}" y="${top + 6}" width="${body.w * 0.11}" height="${body.h - 12}" rx="4" fill="#1c2630"/>
       <rect x="${left + body.w * 0.3}" y="${top + 6}" width="${body.w * 0.32}" height="${body.h - 12}" rx="3" fill="${paint}" opacity=".85"/>`;
  return `<g>
    <rect x="${left - 6}" y="${top - 8}" width="${body.w + 6}" height="${body.h + 6}" rx="12" fill="#000" opacity=".3"/>
    <rect x="${left}" y="${top}" width="${body.w}" height="${body.h}" rx="11" fill="${paint}"/>
    <rect x="${left + 2}" y="${top + 2}" width="${body.w - 4}" height="${body.h - 4}" rx="10" fill="#fff" opacity=".08"/>
    ${glass}
  </g>`;
}

export function aerialSvg() {
  const stones = Array.from({ length: 14 }, (_, i) => {
    const y = 330 + i * 46;
    const x = 238 + Math.sin(i * 0.7) * 9;
    return `<ellipse cx="${x}" cy="${y}" rx="${21 + (i % 3) * 2}" ry="${15 + (i % 2) * 2}" fill="#c9c3b6" stroke="#9d978b" stroke-width="2"/>`;
  }).join("");
  const pavers = [
    ...Array.from({ length: 9 }, (_, i) => `<line x1="400" y1="${196 + i * 16}" x2="720" y2="${196 + i * 16}"/>`),
    ...Array.from({ length: 21 }, (_, i) => `<line x1="${400 + i * 16}" y1="190" x2="${400 + i * 16}" y2="330"/>`),
  ].join("");
  const lawnStripes = Array.from({ length: 12 }, (_, i) => `<rect x="${i * 70}" y="700" width="35" height="260" fill="#fff" opacity=".035"/>`).join("");
  const backStripes = Array.from({ length: 16 }, (_, i) => `<rect x="40" y="${30 + i * 36}" width="1120" height="18" fill="#fff" opacity=".03"/>`).join("");
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${SIZE}" height="${SIZE}" viewBox="0 0 ${SIZE} ${SIZE}" preserveAspectRatio="none">
  <defs>
    <filter id="grain" x="0" y="0" width="100%" height="100%">
      <feTurbulence type="fractalNoise" baseFrequency=".9" numOctaves="2" seed="7"/>
      <feColorMatrix values="0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 .55 0"/>
    </filter>
    <filter id="patchy" x="0" y="0" width="100%" height="100%">
      <feTurbulence type="fractalNoise" baseFrequency=".012" numOctaves="3" seed="3"/>
      <feColorMatrix values="0 0 0 0 .25  0 0 0 0 .32  0 0 0 0 .12  0 0 0 .5 -.12"/>
    </filter>
    <pattern id="leaf" width="14" height="14" patternUnits="userSpaceOnUse">
      <circle cx="4" cy="4" r="3" fill="#1f3a1b"/><circle cx="11" cy="10" r="2.5" fill="#6fa055"/>
    </pattern>
    <pattern id="shingle" width="18" height="10" patternUnits="userSpaceOnUse">
      <rect width="18" height="10" fill="none"/><path d="M0 9.5 H18 M9 0 V5 M0 5 V10" stroke="#000" stroke-opacity=".12" stroke-width="1"/>
    </pattern>
    <pattern id="asphalt" width="6" height="6" patternUnits="userSpaceOnUse">
      <rect width="6" height="6" fill="#4b4d50"/><circle cx="2" cy="2" r="1" fill="#55575a"/><circle cx="5" cy="4.5" r=".8" fill="#424447"/>
    </pattern>
    <pattern id="concrete" width="8" height="8" patternUnits="userSpaceOnUse">
      <rect width="8" height="8" fill="#bdb7ab"/><circle cx="3" cy="5" r=".9" fill="#aaa498"/>
    </pattern>
  </defs>

  <!-- Ground: neighbours' lawns and this lot -->
  <rect width="${SIZE}" height="${SIZE}" fill="#5f8a45"/>
  <rect width="${SIZE}" height="${SIZE}" filter="url(#patchy)"/>
  ${backStripes}${lawnStripes}

  <!-- Neighbours at the edges -->
  <rect x="-80" y="350" width="105" height="300" fill="#6e5d52"/><path d="M-80 350 L25 350 L-20 500 Z" fill="#7d6a5e"/><path d="M25 350 L25 650 L-20 500 Z" fill="#5f5047"/>
  <rect x="1178" y="380" width="120" height="270" fill="#7b7f84"/><path d="M1178 380 L1300 380 L1240 515 Z" fill="#8a8e93"/><path d="M1178 380 L1178 650 L1240 515 Z" fill="#6a6e73"/>
  <rect x="1178" y="660" width="40" height="370" fill="#b3ada1"/>

  <!-- Fences: back yard and sides -->
  <path d="M36 650 V22 H1164 V650" fill="none" stroke="#3b2c20" stroke-width="9" opacity=".35" transform="translate(-3 -4)"/>
  <path d="M36 650 V22 H1164 V650" fill="none" stroke="#9a7b58" stroke-width="6"/>

  <!-- Street, verge and sidewalk -->
  <rect y="1030" width="${SIZE}" height="170" fill="url(#asphalt)"/>
  <rect y="1030" width="${SIZE}" height="170" filter="url(#grain)" opacity=".25"/>
  ${Array.from({ length: 9 }, (_, i) => `<rect x="${i * 150 + 20}" y="1146" width="80" height="5" fill="#e3c86a" opacity=".85"/>`).join("")}
  <rect y="1026" width="${SIZE}" height="6" fill="#c9c4b9"/>
  <rect y="960" width="${SIZE}" height="48" fill="url(#concrete)"/>
  ${Array.from({ length: 25 }, (_, i) => `<line x1="${i * 50}" y1="960" x2="${i * 50}" y2="1008" stroke="#9f998e" stroke-width="1.5"/>`).join("")}
  <rect y="1008" width="${SIZE}" height="18" fill="#668f49"/>

  <!-- Driveway and front walk -->
  <path d="M852 640 H1030 V1008 Q1030 1026 1048 1026 H834 Q852 1026 852 1008 Z" fill="url(#concrete)"/>
  <path d="M852 640 H1030" stroke="#9f998e" stroke-width="2"/>
  ${[760, 880].map((y) => `<line x1="852" y1="${y}" x2="1030" y2="${y}" stroke="#a39d91" stroke-width="2"/>`).join("")}
  <line x1="941" y1="640" x2="941" y2="1008" stroke="#a39d91" stroke-width="2"/>
  <path d="M556 700 H604 V900 Q604 940 640 940 H852 V896 H660 Q648 896 648 884 V700 Z" fill="url(#concrete)" opacity=".95" transform="translate(-26 0)"/>

  <!-- Back patio, pergola and table -->
  <rect x="400" y="190" width="320" height="140" fill="#b39a7c"/>
  <g stroke="#8f7a5f" stroke-width="1.4">${pavers}</g>
  <rect x="400" y="190" width="320" height="140" fill="none" stroke="#7f6b52" stroke-width="3"/>
  <g fill="#000" opacity=".28" transform="translate(-10 -14)">${Array.from({ length: 9 }, (_, i) => `<rect x="${428 + i * 22}" y="205" width="6" height="110"/>`).join("")}</g>
  <g fill="#7a5a40">${Array.from({ length: 9 }, (_, i) => `<rect x="${428 + i * 22}" y="205" width="6" height="110"/>`).join("")}
    <rect x="420" y="212" width="196" height="8"/><rect x="420" y="300" width="196" height="8"/></g>
  <circle cx="660" cy="244" r="34" fill="#000" opacity=".25" transform="translate(-8 -12)"/>
  <circle cx="660" cy="244" r="34" fill="#d9cdb4"/><path d="M660 210 V278 M626 244 H694 M636 220 L684 268 M684 220 L636 268" stroke="#bfb196" stroke-width="2"/>
  ${[[612, 244], [708, 244], [660, 196], [660, 292]].map(([x, y]) => `<rect x="${x - 9}" y="${y - 9}" width="18" height="18" rx="4" fill="#4b5058"/>`).join("")}

  <!-- Side path (stepping stones) and beds -->
  ${stones}
  <rect x="330" y="640" width="500" height="26" fill="#5b4332"/>
  ${[352, 392, 432, 472, 690, 730, 770, 806].map((x) => shrub(x, 654, 15)).join("")}
  <rect x="300" y="430" width="24" height="28" fill="#8c9197" stroke="#6d7177" stroke-width="2"/>

  <!-- House: shadow, hip roof, chimney -->
  <rect x="318" y="316" width="512" height="318" fill="#000" opacity=".35"/>
  <path d="M330 330 H830 L680 485 H480 Z" fill="#5c5955"/>
  <path d="M330 640 H830 L680 485 H480 Z" fill="#7d7973"/>
  <path d="M330 330 L480 485 L330 640 Z" fill="#504d4a"/>
  <path d="M830 330 L680 485 L830 640 Z" fill="#8a857f"/>
  <path d="M330 330 H830 V640 H330 Z" fill="url(#shingle)"/>
  <path d="M330 330 L480 485 H680 L830 330 M330 640 L480 485 M680 485 L830 640" stroke="#3f3d3a" stroke-width="3" fill="none"/>
  <rect x="356" y="350" width="30" height="34" fill="#000" opacity=".3" transform="translate(-8 -12)"/>
  <rect x="356" y="350" width="30" height="34" fill="#8a5a46" stroke="#6b4434" stroke-width="2"/>
  <!-- Porch roof over the front door -->
  <path d="M520 640 H640 V704 H520 Z" fill="#000" opacity=".3" transform="translate(-6 -10)"/>
  <path d="M520 640 H640 L640 704 H520 Z" fill="#8f8a83"/><path d="M520 704 L580 660 L640 704" stroke="#5f5b56" stroke-width="3" fill="none"/>

  <!-- Garage: gable roof, ridge north-south -->
  <rect x="822" y="386" width="228" height="248" fill="#000" opacity=".35"/>
  <path d="M830 400 H940 V640 H830 Z" fill="#5f5b57"/>
  <path d="M940 400 H1050 V640 H940 Z" fill="#86817b"/>
  <path d="M830 400 H1050 V640 H830 Z" fill="url(#shingle)"/>
  <path d="M940 400 V640" stroke="#3f3d3a" stroke-width="3"/>

  <!-- Cars: one home on the driveway, the red one parked on the street -->
  ${carTop(941, 840, { paint: "#3d4f66" })}
  ${carTop(300, 1072, { paint: "#8c2f2f", heading: "ew" })}

  <!-- Trees and garden -->
  ${tree(1040, 150, 105, "#335b2d")}
  ${tree(140, 130, 88, "#3a6432")}
  ${tree(170, 830, 92, "#355f2f")}
  ${tree(720, 1016, 56, "#3d6b35")}
  ${tree(90, 1016, 50, "#3d6b35")}
  ${[[88, 300], [84, 360], [1120, 330], [1118, 395], [1124, 460]].map(([x, y]) => shrub(x, y, 22)).join("")}
  <rect x="64" y="228" width="68" height="54" fill="#000" opacity=".3" transform="translate(-6 -10)"/>
  <rect x="64" y="228" width="68" height="54" fill="#8b6e55"/><path d="M64 255 H132" stroke="#6f5642" stroke-width="3"/>

  <!-- Photo grain -->
  <rect width="${SIZE}" height="${SIZE}" filter="url(#grain)" opacity=".18"/>
</svg>`;
}

// ---------------------------------------------------------------------------
// Configuration: the photo and what is placed on it
// ---------------------------------------------------------------------------

const IMAGE = {
  latitude: 40.65132,
  longitude: -74.34871,
  address: "48 Orchard Lane, Westfield, NJ",
  width_m: GROUND_M,
  height_m: GROUND_M,
  image_path: "property/aerial.jpg",
  source: "esri",
  attribution: "Esri, Maxar, Earthstar Geographics, and the GIS User Community",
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
    if (path === "/api/property/imagery" && ctx.method === "GET") return ctx.svg(aerialSvg()), true;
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
