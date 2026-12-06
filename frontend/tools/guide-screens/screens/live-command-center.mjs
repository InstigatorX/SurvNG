// Live (/) on a desktop: all six cameras, Side Yard with motion right now, and
// this morning's incidents in Recent Activity. Everything else comes from shell.mjs.
import { INCIDENTS, feedPayload } from "../shell.mjs";
import { storyIncident } from "../../../tests/fixtures/incident-story.mjs";

// Canonical incidents carry scene_objects (event_store/scenes.py, kept by
// incident_payload.canonical_incident_payload), and the row title is built from
// them in their order. With the story's objects the 10:24 arrival reads
// "Person and car +1" (the possible dog was in Side Yard), matching its
// Front Driveway cover picture, which shows the car and the person.
const STORY_OBJECTS = storyIncident().scene_objects;
const FEED_ITEMS = INCIDENTS.map((card) => card.id === "incident-story-1" ? { ...card, scene_objects: structuredClone(STORY_OBJECTS) } : card);

export default async function ({ browser, origin, outdir, h }) {
  const { page, context, errors, unhandled } = await h.openPage(browser, origin, {
    viewport: { width: 1440, height: 900 },
    handler: (ctx) => {
      if (ctx.path === "/api/incidents/feed") return ctx.json(feedPayload(ctx.url, FEED_ITEMS)), true;
      return false;
    },
  });
  await page.goto(`${origin}/survng/`);
  await page.locator(".camera-tile").nth(5).waitFor();
  await page.locator(".events-zone .live-activity-item").first().waitFor();
  // Dismiss the assistant's first-run tip the way a user would.
  const tip = page.getByRole("button", { name: "Dismiss tip" });
  if (await tip.isVisible().catch(() => false)) await tip.click();
  await page.waitForFunction(() => [...document.querySelectorAll(".camera-tile-poster")].every((image) => image.complete && image.naturalWidth > 0));
  const file = `${outdir}/live-command-center.png`;
  await h.shoot(page, file, { settleMs: 1200 });
  await context.close();
  return { files: [file], unhandled: unhandled(), errors };
}
