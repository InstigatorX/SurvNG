// Classifier (/classifier) on a desktop: the classifier list on the left with
// "Delivery vehicle" chosen (car and truck objects; UPS, FedEx, USPS and Amazon
// classes with an example picture, tagged visits and named counts), up to date,
// and its To review tab: delivery vans SurvNG thinks are almost one of the
// classes, the newest being this morning's 10:11 van on the Street camera
// (incident-street-1011 in shell.mjs). Shapes follow
// survng/app/object_classes/routes.py and event_store/object_classes.py.
import { isoAt, epochAt, sceneSvg } from "../harness.mjs";
import { subjectBox } from "../shell.mjs";

// Van paint (body, stripe). Colours only: no logos or names on the pictures.
const PAINT = {
  ups: ["#5b3a1e", "#c9a227"],
  fedex: ["#eceef0", "#4d2a8a"],
  usps: ["#e9ecef", "#2c4f8f"],
  amazon: ["#26313d", "#3aa0d8"],
  plain: ["#e7e7e4", "#9a2f2f"],
};

/** A van subject in a paint scheme (sceneSvg draws the stripe gold; it is recoloured below). */
const van = (scheme, x, y, s) => ({ kind: "van", x, y, s, color: PAINT[scheme][0], scheme });

/** Every crop the page shows: observation id -> { camera, subject, at }. */
const CROPS = new Map();

/**
 * One object's crops: the same van a few seconds apart, moving along `dx`, or
 * placed by `frames` (per-crop overrides such as { x } or { front: [driver] }).
 */
function crops(prefix, camera, at, subject, count, dx = 0, frames = null) {
  return Array.from({ length: frames ? frames.length : count }, (_, index) => {
    const id = `obs-${prefix}-${index + 1}`;
    const moved = frames ? { ...subject, ...frames[index] } : { ...subject, x: subject.x + dx * index };
    CROPS.set(id, { camera, subject: moved, at: at + index * 2 });
    return { observation_id: id, camera_id: camera, epoch: epochAt(at + index * 2) };
  });
}

function cropPicture({ camera, subject, at }) {
  const [, stripe] = PAINT[subject.scheme] || PAINT.ups;
  const extra = subject.others || [];
  const front = subject.front || [];
  let svg = sceneSvg(camera, { subjects: [...extra, subject, ...front], stamp: Date.parse(isoAt(at)) });
  svg = svg.replaceAll('fill="#f2b705"', `fill="${stripe}"`);
  const box = subjectBox(subject);
  const pad = 14;
  const x1 = Math.max(0, box.x1 - pad);
  const y1 = Math.max(0, box.y1 - pad);
  const x2 = Math.min(1280, box.x2 + pad);
  const y2 = Math.min(720, box.y2 + pad);
  const width = x2 - x1;
  const height = y2 - y1;
  return svg.replace(/width="\d+" height="\d+" viewBox="[^"]*"/, `width="${width}" height="${height}" viewBox="${x1} ${y1} ${width} ${height}"`);
}

// Seconds before NOW (Wed 25 Nov 10:30 AM).
const HOUR = 3600;
const DAY = 24 * HOUR;

/** One review visit: one van object with a hint. */
function visit({ id, camera, at, seconds = 30, scheme, subject, count = 3, dx = 0, frames = null, hint, score }) {
  const object = {
    object_id: `object-${id}`,
    crops: crops(id, camera, at + 4, { ...subject, scheme }, count, dx, frames),
    tag: null, class: null, status: null, hint, hint_score: score, ignored: false,
  };
  return {
    incident_id: `incident-${id}`,
    start_epoch: epochAt(at), end_epoch: epochAt(at + seconds),
    camera_ids: [camera], hint, hint_score: score, answered: false, objects: [object],
  };
}

const REVIEW = [
  // This morning's van on the Street camera (shell.mjs: incident-street-1011).
  visit({ id: "street-1011", camera: "street", at: -1110, seconds: 48, scheme: "ups", subject: van("ups", 560, 610, 1.0),
    // Drives in from the left edge, stops, and the driver steps out with a parcel.
    frames: [{ x: 110 }, { x: 350 }, { x: 560 }, { x: 560, front: [{ kind: "person", x: 675, y: 650, s: 0.82, color: "#6b4a2b" }] }], hint: "ups", score: 0.82 }),
  visit({ id: "street-1124-1347", camera: "street", at: -DAY + 3 * HOUR + 17 * 60, scheme: "fedex", subject: van("fedex", 720, 605, 1.0), count: 1, hint: "fedex", score: 0.79 }),
  visit({ id: "street-1124-1102", camera: "street", at: -DAY + 32 * 60, scheme: "usps", subject: van("usps", 700, 600, 0.95), count: 1, hint: "usps", score: 0.76 }),
  visit({ id: "street-1123-1612", camera: "street", at: -2 * DAY + 5 * HOUR + 42 * 60, scheme: "amazon", subject: van("amazon", 600, 615, 1.0), count: 1, hint: "amazon", score: 0.74 }),
  visit({ id: "street-1122-1418", camera: "street", at: -3 * DAY + 3 * HOUR + 48 * 60, scheme: "fedex", subject: van("fedex", 760, 605, 1.0),
    // Comes in from the right edge and passes by.
    frames: [{ x: 1150 }, { x: 960 }, { x: 760 }, { x: 560 }], hint: "fedex", score: 0.68 }),
  // A plain white work van: close to FedEx, but not one.
  visit({ id: "street-1120-0841", camera: "street", at: -5 * DAY - HOUR - 49 * 60, scheme: "plain", subject: van("plain", 760, 605, 1.0), count: 1, hint: "fedex", score: 0.58 }),
];

// Each class's example picture (a tagged crop), and the "not any of these" one.
const EXAMPLES = {
  ups: crops("example-ups", "street", -6 * DAY + 2 * HOUR, van("ups", 620, 610, 1.0), 1)[0].observation_id,
  fedex: crops("example-fedex", "front-driveway", -7 * DAY + 4 * HOUR, van("fedex", 700, 560, 1.0), 1)[0].observation_id,
  usps: crops("example-usps", "street", -6 * DAY + 30 * 60, van("usps", 640, 605, 1.0), 1)[0].observation_id,
  amazon: crops("example-amazon", "street", -8 * DAY + 6 * HOUR, van("amazon", 600, 612, 1.0), 1)[0].observation_id,
};
const OTHER_EXAMPLE = (() => {
  const id = "obs-example-other-1";
  CROPS.set(id, { camera: "street", subject: { kind: "car", x: 520, y: 600, s: 0.9, color: "#c9ced4" }, at: -1890 });
  return id;
})();

const klass = (key, label, prompts, visits, samples) => ({
  key, label, archived: false, prompts, measured: true, samples, visits, in_probe: true, example: EXAMPLES[key] || null, logo: null,
});

const DELIVERY = {
  key: "delivery_vehicle", name: "Delivery vehicle", enabled: true, labels: ["car", "truck"], noun: "vehicle", background: "auto",
  other_prompts: ["a car", "a pickup truck", "a parked car on a residential street"], min_side: 64, revision: 7, state: "active",
  other_tags: { samples: 31, visits: 12 }, ignored: { visits: 2 }, other_example: OTHER_EXAMPLE,
  classes: [
    klass("fedex", "FedEx", ["a FedEx delivery truck", "a white FedEx van with purple and orange logo", "a FedEx truck"], 7, 19),
    klass("ups", "UPS", ["a UPS delivery truck", "a brown UPS package car", "a brown delivery truck"], 9, 26),
    klass("usps", "USPS", ["a USPS mail truck", "a white postal service mail truck", "a United States Postal Service delivery vehicle"], 8, 22),
    klass("amazon", "Amazon", ["an Amazon delivery van", "a blue Amazon Prime delivery van", "an Amazon Rivian electric delivery van"], 5, 14),
  ],
  min_visits: 2,
};

const UNIFORM = {
  key: "uniform", name: "Uniform", enabled: true, labels: ["person"], noun: "person", background: "tagged",
  other_prompts: [], min_side: 64, revision: 3, state: "active",
  other_tags: { samples: 9, visits: 4 }, ignored: { visits: 0 }, other_example: null,
  classes: [
    { key: "mail_carrier", label: "Mail carrier", archived: false, prompts: ["a mail carrier in a blue uniform"], measured: true, samples: 8, visits: 4, in_probe: true, example: null, logo: null },
    { key: "courier", label: "Courier", archived: false, prompts: ["a delivery driver in a brown uniform"], measured: true, samples: 6, visits: 3, in_probe: true, example: null, logo: null },
  ],
  min_visits: 2,
};

const CLASSIFIERS = [DELIVERY, UNIFORM];

const STATUS = {
  state: "idle", training_in: null, scoring: { done: true, fraction: 1.0 }, training_delay: 120,
  trained_at: isoAt(-2568), // 9:47:12 AM (the status line shows seconds)
  named: { fedex: 41, ups: 57, usps: 63, amazon: 38 },
};

async function handler(ctx) {
  const { path, url } = ctx;
  if (path === "/api/object-classifiers") return ctx.json({ job: { state: "idle" }, classifiers: structuredClone(CLASSIFIERS) }), true;
  let match = path.match(/^\/api\/object-classifiers\/crops\/([^/]+)$/);
  if (match) {
    const crop = CROPS.get(decodeURIComponent(match[1]));
    if (crop) return ctx.svg(cropPicture(crop)), true;
    return false;
  }
  match = path.match(/^\/api\/object-classifiers\/([^/]+)\/(status|review|tagged|ignored)$/);
  if (match) {
    const key = decodeURIComponent(match[1]);
    if (match[2] === "status") {
      return ctx.json(key === DELIVERY.key ? STATUS : { ...STATUS, named: { mail_carrier: 22, courier: 15 } }), true;
    }
    const all = match[2] === "review" && key === DELIVERY.key ? REVIEW : [];
    const limit = Number(url.searchParams.get("limit")) || 24;
    const offset = Number(url.searchParams.get("offset")) || 0;
    const visits = all.slice(offset, offset + limit);
    return ctx.json({ total: all.length, has_more: offset + visits.length < all.length, visits: structuredClone(visits) }), true;
  }
  return false;
}

export default async function ({ browser, origin, outdir, h }) {
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    // 1316 px gives three review columns, wide enough that every card's
    // "Street · Nov 25, 10:11am" line fits (at 1320+ the grid goes to four and
    // .classifier-when truncates); 1080 px tall leaves room for the assistant
    // button below the two rows of cards.
    viewport: { width: 1316, height: 1080 },
    handler,
  });
  await page.goto(`${origin}/survng/classifier`);
  await page.locator(".classifier-rail-item").first().waitFor();
  await page.locator(".classifier-visit").first().waitFor();
  await page.locator(".classifier-status.done").waitFor();
  // Dismiss the assistant's first-run tip the way a user would.
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  await page.waitForFunction(() => [...document.querySelectorAll(".classifier-page img")]
    .filter((image) => image.getBoundingClientRect().top < window.innerHeight)
    .every((image) => image.complete && image.naturalWidth > 0));
  const file = `${outdir}/classifier.png`;
  await h.shoot(page, file, { settleMs: 1000 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
