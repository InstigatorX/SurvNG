// Shared harness for the user guide's screenshots (docs/guide/images).
//
// Serves the built frontend (survng/static) under /survng, mocks every /api
// request with fixture data, and uses synthetic camera stills, so the
// screenshots show the real interface without real cameras or a server.
// Build the frontend first: npm --prefix frontend run build.
// Run: node frontend/tools/guide-screens/run.mjs <outdir> [screen ...]
import { createServer } from "node:http";
import { existsSync, readFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

export const TIME_ZONE = "America/New_York";
// Wednesday 25 November 2026, 10:30 AM in New York. Every screen uses this
// instant as "now" so dates and times agree across the images.
export const NOW_ISO = "2026-11-25T15:30:00Z";
export const NOW = Date.parse(NOW_ISO);
export const DAY = "2026-11-25";

/** Seconds since the epoch, `offsetSeconds` from NOW, as an ISO string. */
export const isoAt = (offsetSeconds = 0) => new Date(NOW + offsetSeconds * 1000).toISOString().replace(".000Z", "+00:00");
export const epochAt = (offsetSeconds = 0) => Math.round(NOW / 1000 + offsetSeconds);

export const CAMERAS = [
  { id: "front-door", name: "Front Door" },
  { id: "front-driveway", name: "Front Driveway" },
  { id: "side-yard", name: "Side Yard" },
  { id: "garage", name: "Garage" },
  { id: "back-patio", name: "Back Patio" },
  { id: "street", name: "Street" },
];
export const cameraName = (id) => CAMERAS.find((camera) => camera.id === id)?.name || id;

// ---------------------------------------------------------------------------
// Stand-in camera pictures
// ---------------------------------------------------------------------------

// Only generated examples belong in fixtures. Embed them in SVG so the same
// source can be served as a snapshot, cropped by viewBox or encoded as video.
const photos = new Map();
export function photo(name) {
  if (!photos.has(name)) {
    const file = new URL(`./fixtures/${name}.webp`, import.meta.url);
    photos.set(name, `data:image/webp;base64,${readFileSync(file).toString("base64")}`);
  }
  return photos.get(name);
}

function sceneName(camera, subjects) {
  const has = (kind) => subjects.some((item) => item.kind === kind);
  const person = subjects.find((item) => item.kind === "person");
  if (person?.scene) return person.scene;
  switch (camera) {
    case "front-door":
      if (!person) return "porch";
      return has("package") ? "courier" : "visitor";
    case "side-yard":
      if (has("dog")) return "dog";
      return "path";
    case "garage": return person ? "workbench" : "garage";
    case "back-patio": return person ? "gardeners" : "patio";
    case "street":
      if (has("van")) return "ups";
      return person ? "walk" : "street";
    default:
      if (has("van")) return "delivery";
      if (has("dog") || (person && !has("car"))) return "walkway";
      return person ? "arrival" : "driveway";
  }
}

export function sceneSvg(cameraId, { subjects = [], scene = sceneName(cameraId, subjects) } = {}) {
  return `<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720" viewBox="0 0 1280 720">
    <image href="${photo(scene)}" width="1280" height="720" preserveAspectRatio="xMidYMid slice"/>
  </svg>`;
}

/** The usual "nothing happening" subjects for a camera, so live tiles are not empty. */
export const RESTING_SUBJECTS = {
  "front-door": [{ kind: "package", x: 610, y: 560, s: 1 }],
  "front-driveway": [{ kind: "car", x: 360, y: 560, s: 1.15, color: "#3d4f66" }],
  "side-yard": [],
  garage: [],
  "back-patio": [{ kind: "dog", x: 380, y: 640, s: 1.1 }],
  street: [{ kind: "car", x: 980, y: 560, s: 0.75, color: "#8c2f2f" }],
};

// ---------------------------------------------------------------------------
// Server and browser
// ---------------------------------------------------------------------------

const STATIC_ROOT = process.env.SURVNG_FRONTEND_BUILD
  ? new URL(`file://${process.env.SURVNG_FRONTEND_BUILD.replace(/\/$/, "")}/`)
  : new URL("../../../survng/static/", import.meta.url);

const CONTENT_TYPES = { ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json", ".webmanifest": "application/manifest+json" };

export async function startServer() {
  const server = createServer(async (req, res) => {
    try {
      const path = new URL(req.url, "http://localhost").pathname;
      const isStatic = path.startsWith("/survng/static/");
      // App routes have no extension and get index.html; any other file
      // (for example the service worker) is not part of the build: 404.
      if (!isStatic && /\.[a-z0-9]+$/i.test(path)) throw new Error("not found");
      const file = isStatic ? path.slice("/survng/static/".length) : "index.html";
      let body = await readFile(new URL(file, STATIC_ROOT));
      if (file === "index.html") {
        body = Buffer.from(body.toString()
          .replaceAll('="/static/', '="/survng/static/')
          .replace("<head>", '<head><script>window.__SURVNG_BASE_PATH__="/survng"</script>'));
      }
      const ext = file.slice(file.lastIndexOf("."));
      res.setHeader("Content-Type", CONTENT_TYPES[ext] || "text/html");
      res.end(body);
    } catch {
      res.writeHead(404);
      res.end();
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { server, origin: `http://127.0.0.1:${server.address().port}` };
}

export async function launchBrowser() {
  const bundled = "/opt/pw-browsers/chromium";
  const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || (existsSync(bundled) ? bundled : undefined);
  return chromium.launch({ executablePath });
}

const json = (route, body, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
const svg = (route, body) => route.fulfill({ contentType: "image/svg+xml", body });

/**
 * A page with the app's base path, dark theme, fixed clock and time zone, and
 * every /api request routed: first to `handler(ctx)` (return true when it
 * answered), then to the shared defaults; anything left is answered with {}
 * and listed by `unhandled()` so a screen can see what it still has to mock.
 *
 * ctx = { route, url, path, method, body(), json(obj, status), svg(text) }
 */
export async function openPage(browser, origin, { viewport = { width: 1440, height: 900 }, deviceScaleFactor = 1.25, isMobile = false, hasTouch = false, storage = {}, handler = () => false } = {}) {
  const context = await browser.newContext({
    viewport, deviceScaleFactor, isMobile, hasTouch, serviceWorkers: "block",
    colorScheme: "dark", timezoneId: TIME_ZONE, locale: "en-US",
  });
  const page = await context.newPage();
  await page.clock.setFixedTime(new Date(NOW));
  const seeded = { "survng.theme": "dark", ...storage };
  await page.addInitScript((entries) => {
    for (const [key, value] of Object.entries(entries)) {
      if (localStorage.getItem(key) === null) localStorage.setItem(key, typeof value === "string" ? value : JSON.stringify(value));
    }
  }, seeded);
  const unhandled = new Set();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => { if (message.type() === "error") errors.push(`console: ${message.text()}`); });
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/survng/, "");
    const ctx = {
      route, url, path, method: route.request().method(),
      body: () => route.request().postDataJSON?.(),
      json: (body, status) => json(route, body, status),
      svg: (body) => svg(route, body),
    };
    try {
      if (await handler(ctx)) return;
      if (await defaults(ctx)) return;
    } catch (error) {
      errors.push(`handler ${path}: ${error.message}`);
    }
    unhandled.add(`${ctx.method} ${path}`);
    return json(route, {});
  });
  return { page, context, errors, unhandled: () => [...unhandled].sort() };
}

// Shell-wide fixtures (top bar status, configuration, live feed) shared by
// every screen. Loaded on first use: shell.mjs imports this module.
let shellHandler;
async function loadShell() {
  if (shellHandler === undefined) shellHandler = (await import("./shell.mjs")).shellHandler || null;
  return shellHandler;
}

async function defaults(ctx) {
  const { path } = ctx;
  const shell = await loadShell();
  if (shell && await shell(ctx)) return true;
  if (path.endsWith("/events/stream")) return ctx.route.fulfill({ contentType: "text/event-stream", body: ": guide\n\n" }), true;
  if (path.endsWith("/auth/session")) return ctx.json({ enabled: true, authenticated: true, user: { id: 1, username: "alex", display_name: "Alex", role: "admin" }, role: "admin", csrf_token: "guide" }), true;
  if (path === "/api/cameras") return ctx.json(CAMERAS), true;
  // Fall back to the named camera or the driveway.
  if (/\.(jpe?g|webp|png)$|\/(snapshot|thumbnail|preview|frame|image)(\/|$)/.test(path)) {
    const camera = CAMERAS.find((item) => path.includes(item.id))?.id || "front-driveway";
    return ctx.svg(sceneSvg(camera, { subjects: RESTING_SUBJECTS[camera] })), true;
  }
  return false;
}

/** Wait for fonts, images and a quiet network, then save a PNG. */
export async function shoot(page, file, { fullPage = false, clip, settleMs = 600 } = {}) {
  await page.evaluate(() => document.fonts?.ready);
  await page.waitForLoadState("networkidle").catch(() => {});
  await page.waitForTimeout(settleMs);
  await page.screenshot({ path: file, fullPage, clip, animations: "disabled", caret: "hide" });
}
