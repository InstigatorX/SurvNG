// The incident page (/incidents/incident-story-1) on a desktop: a car arrives
// on Front Driveway, a person walks to Front Door and a possible dog shows up
// in Side Yard. The player rests on its best frame with the object boxes, the
// Storyline is open below it and the sightings cards sit beside it. The incident is the
// storyboard fixture with boxes moved onto the stand-in pictures' subjects.
import { storyIncident, queueFor } from "../../../tests/fixtures/incident-story.mjs";
import { subjectBox } from "../shell.mjs";

// What each observation's picture shows, in scene pixels. The observation's
// box is the subject named by `box` (its index in `subjects`).
const DRIVEWAY_CAR = { kind: "car", x: 360, y: 560, s: 1.15, color: "#3d4f66" };
const PERSON_SHIRT = "#7a3b3b";
const FRAMES = {
  "obs-car-0": { subjects: [{ kind: "car", x: 120, y: 520, s: 1.0, color: "#3d4f66" }] },
  "obs-car-10": { subjects: [{ kind: "car", x: 250, y: 545, s: 1.08, color: "#3d4f66" }] },
  "obs-car-20": { subjects: [DRIVEWAY_CAR] },
  "obs-person-21": { subjects: [DRIVEWAY_CAR, { kind: "person", x: 560, y: 590, s: 1.0, color: PERSON_SHIRT }], box: 1 },
  "obs-car-30": { subjects: [DRIVEWAY_CAR, { kind: "person", x: 690, y: 605, s: 1.08, color: PERSON_SHIRT }] },
  "obs-cover-car": { subjects: [DRIVEWAY_CAR, { kind: "person", x: 700, y: 610, s: 1.1, color: PERSON_SHIRT }] },
  "obs-cover-person": { subjects: [DRIVEWAY_CAR, { kind: "person", x: 700, y: 610, s: 1.1, color: PERSON_SHIRT }], box: 1 },
  "obs-person-49": { subjects: [DRIVEWAY_CAR, { kind: "person", x: 980, y: 520, s: 0.9, color: PERSON_SHIRT }], box: 1 },
  "obs-car-102": { subjects: [DRIVEWAY_CAR] },
  "obs-person-door-47": { subjects: [{ kind: "package", x: 610, y: 560, s: 1 }, { kind: "person", x: 360, y: 690, s: 1.35, color: PERSON_SHIRT }], box: 1 },
  "obs-person-door-62": { subjects: [{ kind: "package", x: 610, y: 560, s: 1 }, { kind: "person", x: 480, y: 640, s: 1.3, color: PERSON_SHIRT }], box: 1 },
  "obs-person-door-102": { subjects: [{ kind: "person", x: 640, y: 600, s: 1.25, color: PERSON_SHIRT }] },
  "obs-dog-74": { subjects: [{ kind: "dog", x: 840, y: 580, s: 1.05, color: "#8a5a32" }] },
};

function incidentFixture() {
  const incident = storyIncident();
  for (const object of incident.scene_objects) {
    for (const item of object.observations) {
      const frame = FRAMES[item.id];
      if (!frame) continue;
      item.box = subjectBox(frame.subjects[frame.box ?? 0]);
    }
  }
  // A settled incident: its saved snapshot exists and every view was analyzed.
  incident.snapshot_path = "available";
  incident.coverage = { state: "sampled", gaps: [] };
  for (const episode of incident.episodes) episode.coverage = { state: "sampled" };
  return incident;
}

/** GET /api/incidents/{id}/analysis: recorded analysis finished for every view. */
function analysisFor(incident) {
  const episodes = incident.episodes.map((episode) => ({
    episode_id: episode.id, camera_id: episode.camera_id, admission: "automatic", status: "complete", startable: false, can_start: false,
  }));
  return { status: "complete", episodes, camera_id: episodes[0].camera_id, remaining: 0, mode: "eager", enabled: false };
}

export default async function ({ browser, origin, outdir, h }) {
  const incident = incidentFixture();
  const observations = new Map(incident.scene_objects.flatMap((object) => object.observations.map((item) => [item.id, item])));
  const picture = (id) => {
    const item = observations.get(id);
    // These cameras have their on-screen clock and name turned off, so the
    // picture does not compete with the player's own labels.
    return h.sceneSvg(item.camera_id, { subjects: FRAMES[id]?.subjects || [], stamp: Date.parse(item.captured_at) }).replace(/<text[^>]*>[^<]*<\/text>/g, "");
  };
  const handler = (ctx) => {
    const { path } = ctx;
    if (path === `/api/incidents/notification/${incident.incident_id}`) {
      return ctx.json({ incident: structuredClone(incident), notification: { state: "complete", revision: incident.revision }, camera_name: "Front Driveway" }), true;
    }
    if (path === "/api/incidents/review-queue") return ctx.json(queueFor(incident.incident_id)), true;
    if (path === `/api/incidents/${incident.incident_id}/analysis`) return ctx.json(analysisFor(incident)), true;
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
  // Open the Storyline the way a user does.
  const toggle = page.locator(".story-storyline-toggle");
  if ((await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click();
  await page.locator(".story-storyline .story-bar").first().waitFor();
  const file = `${outdir}/incident-page.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
