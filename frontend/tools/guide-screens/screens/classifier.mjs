// Classifier (/classifier) on a desktop: the classifier list on the left with
// "Delivery vehicle" chosen (car and truck objects; UPS, FedEx, USPS and Amazon
// classes with an example picture, tagged visits and named counts), up to date,
// and its To review tab: delivery vans SurvNG thinks are almost one of the
// classes, the newest being this morning's 10:11 van on the Street camera
// (incident-street-1011 in shell.mjs). Shapes follow
// survng/app/object_classes/routes.py and event_store/object_classes.py.
import { isoAt, epochAt, sceneSvg } from "../harness.mjs";

const HOUR = 3600;
const DAY = 24 * HOUR;
const CROPS = new Map();

function crop(id, scene, camera, at) {
  CROPS.set(id, scene);
  return {
    observation_id: id, camera_id: camera, epoch: epochAt(at),
    frame_source: "recorded_main", width: 576, height: 324,
  };
}

function visit(id, at, scene, hint, score) {
  const object = {
    object_id: `object-${id}`,
    crops: [crop(`obs-${id}`, scene, "street", at + 4)],
    tag: null, class: null, status: null, hint, hint_score: score, ignored: false,
  };
  return {
    incident_id: `incident-${id}`,
    start_epoch: epochAt(at), end_epoch: epochAt(at + 30),
    camera_ids: ["street"], hint, hint_score: score, answered: false, objects: [object],
  };
}

const REVIEW = [
  visit("street-1011", -1110, "ups", "ups", 0.82),
  visit("street-1124-1347", -DAY + 3 * HOUR + 17 * 60, "fedex", "fedex", 0.79),
  visit("street-1124-1102", -DAY + 32 * 60, "usps", "usps", 0.76),
  visit("street-1123-1612", -2 * DAY + 5 * HOUR + 42 * 60, "amazon", "amazon", 0.74),
  visit("street-1120-0841", -5 * DAY - HOUR - 49 * 60, "delivery", "fedex", 0.58),
];

const EXAMPLES = Object.fromEntries(["ups", "fedex", "usps", "amazon"].map((name) =>
  [name, crop(`example-${name}`, name, "street", -6 * DAY).observation_id]));
const OTHER_EXAMPLE = crop("obs-example-other", "street", "street", -1890).observation_id;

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
    const scene = CROPS.get(decodeURIComponent(match[1]));
    if (scene) return ctx.svg(sceneSvg("street", { scene })), true;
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
