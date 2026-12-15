// People (/people) on a desktop, "To name" tab: groups of faces nobody has
// named yet, one of them with a "This is Sam?" suggestion, and a name being
// typed under another. The face crops are drawn here as cartoon head-and-
// shoulders portraits; every face of one group is the same drawn person, seen
// a little differently each time (angle, light, an infrared night shot).
import { CAMERAS } from "../harness.mjs";

// ---------------------------------------------------------------------------
// Drawn faces
// ---------------------------------------------------------------------------

// Who each face group shows. Faces of person `p` have ids p * 100 + n.
const PEOPLE = {
  1: { skin: "#e2b08e", hair: "#3a2a1e", style: "short", shirt: "#2f5d8a" }, // Alex (named)
  2: { skin: "#8d5a3b", hair: "#1c1612", style: "curly", shirt: "#7b3f61" }, // Sam (named)
  3: { skin: "#f0c7a6", hair: "#b8823c", style: "long", shirt: "#3f7a55" }, // Jordan (named)
  4: { skin: "#c48a62", hair: "#262019", style: "bun", shirt: "#c9a227" }, // Riley (named)
  11: { skin: "#a8724e", hair: "#2a2018", style: "cap", cap: "#4a3222", shirt: "#5b3a1e" }, // delivery driver
  12: { skin: "#f3d0b4", hair: "#8a8a86", style: "bald", beard: "#9a9a95", shirt: "#4f5d6b", glasses: true }, // neighbour
  13: { skin: "#6e4630", hair: "#15110e", style: "buzz", shirt: "#c0532f" }, // gardener
  14: { skin: "#e8b996", hair: "#6b3d22", style: "long", shirt: "#344a7a", glasses: true },
  15: { skin: "#b98260", hair: "#2b2622", style: "short", beard: "#2b2622", shirt: "#2f6f6c" },
  16: { skin: "#f1c9a8", hair: "#d9b46a", style: "bun", shirt: "#8a2f3b" },
  17: { skin: "#7b4b31", hair: "#1a1411", style: "cap", cap: "#24324a", shirt: "#3b3f46" },
  18: { skin: "#d9a27c", hair: "#4a2c1a", style: "curly", shirt: "#556b2f", glasses: true },
  19: { skin: "#efc3a0", hair: "#2e2a28", style: "short", shirt: "#6a4c8c" },
};

// Backdrops by camera: what is behind the face in each camera's picture.
const BACKDROP = {
  "front-door": ["#9a876d", "#c9b79c"],
  "front-driveway": ["#8fa0ae", "#c4ccd2"],
  "side-yard": ["#8e6d4d", "#b8916a"],
  garage: ["#bdbdb8", "#e4e4e0"],
  "back-patio": ["#5f7f4d", "#9bb58a"],
  street: ["#7d8f6a", "#b9c3ae"],
};

function hairBack(style, hair) {
  if (style === "long") return `<path d="M34 92 Q30 40 80 34 Q130 40 126 92 L132 178 L28 178 Z" fill="${hair}"/>`;
  if (style === "curly") return `<circle cx="80" cy="54" r="46" fill="${hair}"/>`;
  return "";
}

function hairFront(style, hair, cap) {
  switch (style) {
    case "short": return `<path d="M40 84 Q36 36 80 34 Q124 36 120 84 Q112 58 80 56 Q56 56 40 84 Z" fill="${hair}"/>`;
    case "long": return `<path d="M40 92 Q38 38 80 36 Q122 38 120 92 Q108 60 84 54 Q62 66 40 92 Z" fill="${hair}"/>`;
    case "curly": return [[46, 56], [62, 42], [80, 38], [98, 42], [114, 56], [40, 74], [120, 74]].map(([x, y]) => `<circle cx="${x}" cy="${y}" r="16" fill="${hair}"/>`).join("");
    case "bun": return `<circle cx="80" cy="30" r="16" fill="${hair}"/><path d="M40 84 Q38 40 80 38 Q122 40 120 84 Q104 56 80 54 Q56 56 40 84 Z" fill="${hair}"/>`;
    case "buzz": return `<path d="M41 78 Q42 40 80 38 Q118 40 119 78 Q104 54 80 54 Q56 54 41 78 Z" fill="${hair}" opacity=".9"/>`;
    case "bald": return `<path d="M40 92 Q40 74 46 70 L46 92 Z M120 92 Q120 74 114 70 L114 92 Z" fill="${hair}"/>`;
    case "cap": return `<path d="M38 74 Q38 34 80 32 Q122 34 122 74 Z" fill="${cap}"/><path d="M36 72 Q80 64 140 78 Q118 86 80 80 Q52 78 36 72 Z" fill="${cap}" opacity=".85"/>`;
    default: return "";
  }
}

/** A 160×200 head-and-shoulders face crop. */
function portrait(faceId, cameraId) {
  const who = PEOPLE[Math.floor(faceId / 100)] || PEOPLE[15];
  const n = faceId % 100;
  // Each sighting: a slightly different pose, distance and light.
  const dx = [0, -7, 6, -3, 8, -5, 3][n % 7];
  const tilt = [0, -5, 4, 2, -3, 6, -2][n % 7];
  const scale = [1, 0.94, 1.06, 0.98, 1.03, 0.92, 1.08][n % 7];
  const light = [0, 0.08, -0.06, 0.14, 0.04, -0.1, 0.18][n % 7];
  const infrared = n % 5 === 4; // a night picture from the camera's infrared light
  const [far, near] = BACKDROP[cameraId] || BACKDROP["front-door"];
  const eyes = `<ellipse cx="65" cy="96" rx="5" ry="${n % 6 === 3 ? 1.6 : 4}" fill="#1d1a18"/><ellipse cx="95" cy="96" rx="5" ry="${n % 6 === 3 ? 1.6 : 4}" fill="#1d1a18"/>`;
  const brows = `<path d="M56 86 Q65 81 73 85" stroke="${who.hair}" stroke-width="3.5" fill="none" stroke-linecap="round"/><path d="M87 85 Q95 81 104 86" stroke="${who.hair}" stroke-width="3.5" fill="none" stroke-linecap="round"/>`;
  const glasses = who.glasses ? `<g fill="none" stroke="#2a2a2a" stroke-width="3"><circle cx="65" cy="96" r="11"/><circle cx="95" cy="96" r="11"/><path d="M76 95 L84 95"/></g>` : "";
  const beard = who.beard ? `<path d="M44 104 Q46 150 80 152 Q114 150 116 104 Q112 132 80 134 Q48 132 44 104 Z" fill="${who.beard}"/>` : "";
  const mouth = n % 4 === 1 ? `<path d="M70 126 Q80 134 90 126" stroke="#6b2f2a" stroke-width="3" fill="none" stroke-linecap="round"/>` : `<path d="M71 127 Q80 130 89 127" stroke="#6b2f2a" stroke-width="3" fill="none" stroke-linecap="round"/>`;
  const filter = infrared
    ? `<filter id="ir"><feColorMatrix type="matrix" values=".33 .5 .17 0 .06 .33 .5 .17 0 .06 .33 .5 .17 0 .06 0 0 0 1 0"/></filter>`
    : "";
  return `<svg xmlns="http://www.w3.org/2000/svg" width="160" height="200" viewBox="0 0 160 200">
  <defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${far}"/><stop offset="1" stop-color="${near}"/></linearGradient>${filter}</defs>
  <g${infrared ? ' filter="url(#ir)"' : ""}>
    <rect width="160" height="200" fill="url(#bg)"/>
    <g transform="translate(${80 + dx} 112) rotate(${tilt}) scale(${scale}) translate(-80 -112)">
      ${hairBack(who.style, who.hair)}
      <path d="M-14 240 L-6 200 Q2 160 48 152 L112 152 Q158 160 166 200 L174 240 Z" fill="${who.shirt}"/>
      <path d="M62 150 L80 170 L98 150 Z" fill="${who.skin}" opacity=".85"/>
      <rect x="66" y="124" width="28" height="34" rx="10" fill="${who.skin}"/>
      <rect x="66" y="132" width="28" height="12" fill="#000" opacity=".12"/>
      <ellipse cx="40" cy="100" rx="7" ry="11" fill="${who.skin}"/><ellipse cx="120" cy="100" rx="7" ry="11" fill="${who.skin}"/>
      <ellipse cx="80" cy="94" rx="40" ry="48" fill="${who.skin}"/>
      ${beard}
      ${hairFront(who.style, who.hair, who.cap)}
      ${brows}${eyes}${glasses}
      <path d="M80 100 Q76 112 80 115 Q84 116 86 113" stroke="#000" stroke-opacity=".25" stroke-width="2.5" fill="none" stroke-linecap="round"/>
      ${mouth}
    </g>
    <rect width="160" height="200" fill="${light >= 0 ? "#fff" : "#000"}" opacity="${Math.abs(light)}"/>
    ${infrared ? `<rect width="160" height="200" fill="#000" opacity=".18"/>` : ""}
  </g>
</svg>`;
}

// ---------------------------------------------------------------------------
// Face groups and people, shaped like /api/face-groups and /api/face-people
// ---------------------------------------------------------------------------

const HOUR = 3600;
const DAY = 24 * HOUR;
const faceIds = (person, count) => Array.from({ length: count }, (_, i) => person * 100 + i);

function group({ id, person, faces, events, cameras, lastAgo, firstAgo, suggestion = null, personId = null, personName = null }) {
  const row = {
    id, person_id: personId, ignored: false, faces,
    first_epoch: 0, last_epoch: 0, person_name: personName,
    samples: faceIds(person, Math.min(6, faces)), cameras, events,
    _person: person,
  };
  row._ago = [lastAgo, firstAgo];
  if (suggestion) row.suggestion = suggestion;
  return row;
}

const UNNAMED = [
  group({ id: 31, person: 11, faces: 14, events: 7, cameras: ["front-door", "front-driveway"], lastAgo: 1.6 * HOUR, firstAgo: 12 * DAY }),
  group({ id: 34, person: 2, faces: 11, events: 4, cameras: ["front-driveway", "garage"], lastAgo: 19 * HOUR, firstAgo: 9 * DAY, suggestion: { person_id: 2, name: "Sam", similarity: 0.612 } }),
  group({ id: 29, person: 12, faces: 9, events: 5, cameras: ["street", "front-driveway"], lastAgo: 26 * HOUR, firstAgo: 15 * DAY }),
  group({ id: 37, person: 13, faces: 7, events: 3, cameras: ["back-patio", "side-yard"], lastAgo: 2.1 * DAY, firstAgo: 13 * DAY }),
  group({ id: 40, person: 14, faces: 5, events: 2, cameras: ["front-door"], lastAgo: 3.3 * DAY, firstAgo: 6 * DAY }),
  group({ id: 42, person: 15, faces: 4, events: 2, cameras: ["street"], lastAgo: 4.2 * DAY, firstAgo: 8 * DAY }),
  group({ id: 44, person: 16, faces: 3, events: 1, cameras: ["side-yard"], lastAgo: 5.1 * DAY, firstAgo: 5.1 * DAY }),
  group({ id: 45, person: 17, faces: 2, events: 1, cameras: ["front-door"], lastAgo: 6.4 * DAY, firstAgo: 6.4 * DAY }),
  group({ id: 46, person: 18, faces: 2, events: 1, cameras: ["front-driveway"], lastAgo: 7.2 * DAY, firstAgo: 7.2 * DAY }),
  group({ id: 47, person: 19, faces: 1, events: 1, cameras: ["front-door"], lastAgo: 9.1 * DAY, firstAgo: 9.1 * DAY }),
];

const NAMED = [
  { id: 1, name: "Alex", person: 1, groups: 2, faces: 86, auto_named: 61, lastAgo: 0.9 * HOUR },
  { id: 2, name: "Sam", person: 2, groups: 1, faces: 54, auto_named: 38, lastAgo: 3.2 * HOUR },
  { id: 3, name: "Jordan", person: 3, groups: 2, faces: 41, auto_named: 27, lastAgo: 22 * HOUR },
  { id: 4, name: "Riley", person: 4, groups: 1, faces: 23, auto_named: 12, lastAgo: 2.4 * DAY },
];

const SUMMARY = { unnamed_groups: UNNAMED.length, named_groups: 6, ignored_groups: 2, people: NAMED.length, ungrouped_faces: 0 };

const publicGroup = (row, nowEpoch) => {
  const { _person, _ago, ...rest } = row;
  return { ...structuredClone(rest), last_epoch: Math.round(nowEpoch - _ago[0]), first_epoch: Math.round(nowEpoch - _ago[1]) };
};

// ---------------------------------------------------------------------------
// The screen
// ---------------------------------------------------------------------------

export default async function ({ browser, origin, outdir, h }) {
  const nowEpoch = h.NOW / 1000;
  // Which camera each face was captured on, for its backdrop.
  const faceCamera = new Map();
  for (const row of UNNAMED) row.samples.forEach((id, i) => faceCamera.set(id, row.cameras[i % row.cameras.length]));
  const cameras = CAMERAS.map(({ id, name }) => ({ id, name }));

  const handler = (ctx) => {
    const { path, url } = ctx;
    if (path === "/api/face-groups") {
      const status = url.searchParams.get("status") || "unnamed";
      const rows = status === "unnamed" ? UNNAMED : [];
      const offset = Number(url.searchParams.get("offset") || 0);
      const limit = Number(url.searchParams.get("limit") || 60);
      return ctx.json({
        total: status === "ignored" ? SUMMARY.ignored_groups : rows.length,
        groups: rows.slice(offset, offset + limit).map((row) => publicGroup(row, nowEpoch)),
        summary: SUMMARY, cameras,
      }), true;
    }
    if (path === "/api/face-people") {
      return ctx.json({
        people: NAMED.map(({ person, lastAgo, ...rest }) => ({ ...rest, cover: person * 100, last_epoch: Math.round(nowEpoch - lastAgo) })),
        summary: SUMMARY,
      }), true;
    }
    // GET /api/face-capture/status (face_capture/routes.py, FaceCaptureService.status
    // plus the store summary): capture on and running, no run over previous
    // incidents in progress, so the bar shows "Capturing new person events".
    if (path === "/api/face-capture/status") {
      const faces = [...UNNAMED, ...NAMED].reduce((total, row) => total + (Number(row.faces) || 0), 0);
      return ctx.json({
        enabled: true, running: true, processed: 412, failed: 0, last_event_id: 98231, last_error: "",
        seeds: [], events: { done: 412 }, faces, cameras,
      }), true;
    }
    const face = path.match(/^\/api\/face-captures\/(\d+)\/image$/);
    if (face) {
      const id = Number(face[1]);
      return ctx.svg(portrait(id, faceCamera.get(id) || "front-door")), true;
    }
    return false;
  };

  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    viewport: { width: 1440, height: 900 },
    handler,
  });
  await page.goto(`${origin}/survng/people`);
  await page.locator(".people-group-card").nth(UNNAMED.length - 1).waitFor();
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  // Name the neighbour's group the way a user would: type under the faces.
  const neighbour = page.locator(".people-group-card").nth(2);
  await neighbour.getByLabel("Name").fill("Morgan");
  await page.mouse.move(0, 0);
  await page.waitForFunction(() => [...document.querySelectorAll(".people-faces img")].every((image) => image.complete && image.naturalWidth > 0));
  const file = `${outdir}/people-workspace.png`;
  await h.shoot(page, file, { settleMs: 1000 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
