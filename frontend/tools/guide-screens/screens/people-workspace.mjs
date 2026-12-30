// People (/people) on a desktop, "To name" tab: groups of faces nobody has
// named yet, one of them with a "This is Sam?" suggestion, and a name being
// typed under another. Each sample is a crop of a synthetic portrait.
import { CAMERAS, photo } from "../harness.mjs";

// The faces sheet has three rows of three portraits. The suggested match
// for Sam uses the visitor on the front steps.
function portrait(faceId) {
  const person = Math.floor(faceId / 100);
  const sample = faceId % 100;
  const index = person - 11;
  const frame = person === 2
    ? { name: "visitor", w: 820, h: 454, x: 404, y: 136, size: 90 }
    : { name: "faces", w: 720, h: 720, x: 120 + index % 3 * 240, y: 120 + Math.floor(index / 3) * 240, size: 232 };
  const height = frame.size * [1, .84, .95, .78, .9, .98][sample];
  const width = height * .8;
  const x = frame.x - width / 2;
  const y = frame.y - height / 2;
  const filter = sample === 4 ? "grayscale(1)" : `brightness(${1 - sample * .04})`;
  return `<svg xmlns="http://www.w3.org/2000/svg" width="160" height="200" viewBox="${x} ${y} ${width} ${height}">
    <image href="${photo(frame.name)}" width="${frame.w}" height="${frame.h}" style="filter:${filter}"/>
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
      return ctx.svg(portrait(id)), true;
    }
    return false;
  };

  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    viewport: { width: 1440, height: 762 },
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
