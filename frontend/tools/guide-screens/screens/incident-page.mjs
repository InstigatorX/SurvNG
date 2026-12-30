// The incident page (/incidents/incident-story-1) on a desktop: a car arrives
// on Front Driveway, a person walks to Front Door and a possible dog shows up
// in Side Yard. The player rests on its best frame with the object boxes and the
// Sightings section is expanded beside it.
import { storyIncident, queueFor } from "../../../tests/fixtures/incident-story.mjs";

// Extents in the 1280×720 detection frame for the generated camera stills.
const BOXES = {
  "front-driveway": { car: [114, 203, 510, 550], person: [775, 230, 898, 472] },
  "front-door": { person: [518, 120, 762, 674] },
  "side-yard": { dog: [420, 186, 705, 665] },
};

function incidentFixture() {
  const incident = storyIncident();
  for (const object of incident.scene_objects) {
    for (const item of object.observations) {
      const [x1, y1, x2, y2] = BOXES[item.camera_id][item.label];
      item.box = { x1, y1, x2, y2 };
    }
  }
  // A settled incident: its saved snapshot exists and every view was analyzed.
  incident.priority = "high";
  incident.snapshot_path = "available";
  incident.coverage = { state: "sampled", gaps: [] };
  for (const episode of incident.episodes) episode.coverage = { state: "sampled" };
  return incident;
}

export default async function ({ browser, origin, outdir, h }) {
  const incident = incidentFixture();
  const observations = new Map(incident.scene_objects.flatMap((object) => object.observations.map((item) => [item.id, item])));
  const picture = (id) => {
    const item = observations.get(id);
    const scene = { "front-driveway": "arrival", "front-door": "visitor", "side-yard": "dog" };
    return h.sceneSvg(item.camera_id, { scene: scene[item.camera_id] });
  };
  const handler = (ctx) => {
    const { path } = ctx;
    if (path === `/api/incidents/notification/${incident.incident_id}`) {
      return ctx.json({ incident: structuredClone(incident), notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" }), true;
    }
    if (path === "/api/incidents/review-queue") return ctx.json(queueFor(incident.incident_id)), true;
    if (path === `/api/incidents/${incident.incident_id}/ai-review`) return ctx.json({ status: "disabled" }), true;
    // The AI title is off (Admin → AI Provider), so the built-in title shows.
    if (path === `/api/incidents/${incident.incident_id}/title`) return ctx.json({ incident_id: incident.incident_id, status: "disabled", title: null }), true;
    if (path === `/api/face-captures/by-incident/${incident.incident_id}`) return ctx.json({ events: {}, groups: [], objects: {} }), true;
    const match = path.match(/^\/api\/incidents\/observations\/([^/]+)\/snapshot$/);
    if (match && observations.has(decodeURIComponent(match[1]))) return ctx.svg(picture(decodeURIComponent(match[1]))), true;
    return false;
  };
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, { handler });
  await page.goto(`${origin}/survng/incidents/${incident.incident_id}`);
  await page.getByRole("heading", { level: 1, name: /Car arrives/ }).waitFor();
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  const toggle = page.getByRole("button", { name: /^Sightings/ });
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  await page.mouse.move(0, 0);
  const file = `${outdir}/incident-page.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
