// Shared harness for the user guide's screenshots (docs/guide/images).
//
// Serves the built frontend (survng/static) under /survng, mocks every /api
// request with fixture data, and draws stand-in camera pictures as SVG, so the
// screenshots show the real interface without real cameras or a server.
// Build the frontend first: npm --prefix frontend run build.
// Run: node frontend/tools/guide-screens/run.mjs <outdir> [screen ...]
import { createServer } from "node:http";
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

const W = 1280;
const H = 720;

function person(x, y, s = 1, shirt = "#2f4f7f") {
  // x, y: feet centre on the ground; s: scale (1 ≈ 300 px tall).
  const h = 300 * s;
  const top = y - h;
  return `<g>
    <ellipse cx="${x}" cy="${y + 4 * s}" rx="${46 * s}" ry="${9 * s}" fill="#000" opacity=".22"/>
    <rect x="${x - 22 * s}" y="${top + 150 * s}" width="${18 * s}" height="${150 * s}" rx="${7 * s}" fill="#262a33"/>
    <rect x="${x + 4 * s}" y="${top + 150 * s}" width="${18 * s}" height="${150 * s}" rx="${7 * s}" fill="#2b3039"/>
    <rect x="${x - 34 * s}" y="${top + 52 * s}" width="${68 * s}" height="${112 * s}" rx="${22 * s}" fill="${shirt}"/>
    <rect x="${x - 46 * s}" y="${top + 60 * s}" width="${16 * s}" height="${92 * s}" rx="${8 * s}" fill="${shirt}"/>
    <rect x="${x + 30 * s}" y="${top + 60 * s}" width="${16 * s}" height="${92 * s}" rx="${8 * s}" fill="${shirt}"/>
    <circle cx="${x}" cy="${top + 28 * s}" r="${26 * s}" fill="#c99a78"/>
    <path d="M${x - 26 * s} ${top + 24 * s} a${26 * s} ${26 * s} 0 0 1 ${52 * s} 0 z" fill="#3b2a20"/>
  </g>`;
}

function car(x, y, s = 1, paint = "#3d4f66") {
  // x, y: centre of the car's ground line; s: scale (1 ≈ 360 px wide).
  const w = 360 * s;
  const left = x - w / 2;
  return `<g>
    <ellipse cx="${x}" cy="${y + 6 * s}" rx="${w / 2 + 10 * s}" ry="${14 * s}" fill="#000" opacity=".25"/>
    <path d="M${left + 70 * s} ${y - 110 * s} L${left + 110 * s} ${y - 165 * s} L${left + 250 * s} ${y - 165 * s} L${left + 300 * s} ${y - 110 * s} Z" fill="${paint}"/>
    <path d="M${left + 92 * s} ${y - 112 * s} L${left + 120 * s} ${y - 152 * s} L${left + 176 * s} ${y - 152 * s} L${left + 176 * s} ${y - 112 * s} Z" fill="#9fb7cc" opacity=".85"/>
    <path d="M${left + 188 * s} ${y - 112 * s} L${left + 188 * s} ${y - 152 * s} L${left + 244 * s} ${y - 152 * s} L${left + 280 * s} ${y - 112 * s} Z" fill="#9fb7cc" opacity=".85"/>
    <rect x="${left}" y="${y - 115 * s}" width="${w}" height="${80 * s}" rx="${24 * s}" fill="${paint}"/>
    <rect x="${left + 8 * s}" y="${y - 90 * s}" width="${30 * s}" height="${14 * s}" rx="${5 * s}" fill="#f4d58d"/>
    <rect x="${left + w - 38 * s}" y="${y - 90 * s}" width="${30 * s}" height="${14 * s}" rx="${5 * s}" fill="#c0392b"/>
    <circle cx="${left + 80 * s}" cy="${y - 30 * s}" r="${32 * s}" fill="#1b1d21"/><circle cx="${left + 80 * s}" cy="${y - 30 * s}" r="${13 * s}" fill="#8a9099"/>
    <circle cx="${left + w - 80 * s}" cy="${y - 30 * s}" r="${32 * s}" fill="#1b1d21"/><circle cx="${left + w - 80 * s}" cy="${y - 30 * s}" r="${13 * s}" fill="#8a9099"/>
  </g>`;
}

function van(x, y, s = 1, paint = "#5b3a1e", stripe = "#f2b705") {
  const w = 400 * s;
  const left = x - w / 2;
  return `<g>
    <ellipse cx="${x}" cy="${y + 6 * s}" rx="${w / 2 + 10 * s}" ry="${14 * s}" fill="#000" opacity=".25"/>
    <rect x="${left}" y="${y - 230 * s}" width="${w - 90 * s}" height="${200 * s}" rx="${12 * s}" fill="${paint}"/>
    <path d="M${left + w - 95 * s} ${y - 200 * s} L${left + w - 40 * s} ${y - 200 * s} L${left + w} ${y - 120 * s} L${left + w} ${y - 30 * s} L${left + w - 95 * s} ${y - 30 * s} Z" fill="${paint}"/>
    <path d="M${left + w - 85 * s} ${y - 190 * s} L${left + w - 45 * s} ${y - 190 * s} L${left + w - 12 * s} ${y - 125 * s} L${left + w - 85 * s} ${y - 125 * s} Z" fill="#9fb7cc" opacity=".85"/>
    <rect x="${left + 20 * s}" y="${y - 150 * s}" width="${w - 130 * s}" height="${18 * s}" fill="${stripe}"/>
    <circle cx="${left + 80 * s}" cy="${y - 30 * s}" r="${32 * s}" fill="#1b1d21"/><circle cx="${left + 80 * s}" cy="${y - 30 * s}" r="${13 * s}" fill="#8a9099"/>
    <circle cx="${left + w - 80 * s}" cy="${y - 30 * s}" r="${32 * s}" fill="#1b1d21"/><circle cx="${left + w - 80 * s}" cy="${y - 30 * s}" r="${13 * s}" fill="#8a9099"/>
  </g>`;
}

function dog(x, y, s = 1, coat = "#8a5a32") {
  return `<g>
    <ellipse cx="${x}" cy="${y + 3 * s}" rx="${60 * s}" ry="${7 * s}" fill="#000" opacity=".2"/>
    <rect x="${x - 55 * s}" y="${y - 70 * s}" width="${100 * s}" height="${40 * s}" rx="${18 * s}" fill="${coat}"/>
    <rect x="${x - 48 * s}" y="${y - 38 * s}" width="${12 * s}" height="${38 * s}" rx="${5 * s}" fill="${coat}"/>
    <rect x="${x + 26 * s}" y="${y - 38 * s}" width="${12 * s}" height="${38 * s}" rx="${5 * s}" fill="${coat}"/>
    <circle cx="${x + 52 * s}" cy="${y - 80 * s}" r="${22 * s}" fill="${coat}"/>
    <path d="M${x + 40 * s} ${y - 100 * s} l${-8 * s} ${-22 * s} l${18 * s} ${12 * s} z" fill="#5e3b1f"/>
    <path d="M${x - 55 * s} ${y - 62 * s} q${-30 * s} ${-20 * s} ${-26 * s} ${-44 * s}" stroke="${coat}" stroke-width="${9 * s}" fill="none" stroke-linecap="round"/>
  </g>`;
}

function packageBox(x, y, s = 1) {
  return `<g>
    <rect x="${x - 40 * s}" y="${y - 52 * s}" width="${80 * s}" height="${52 * s}" fill="#b8865a"/>
    <rect x="${x - 40 * s}" y="${y - 52 * s}" width="${80 * s}" height="${10 * s}" fill="#a0714a"/>
    <rect x="${x - 6 * s}" y="${y - 52 * s}" width="${12 * s}" height="${52 * s}" fill="#d8c3a0"/>
  </g>`;
}

const SUBJECTS = { person, car, van, dog, package: packageBox };

function sky(night) {
  return night
    ? `<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#1a2233"/><stop offset="1" stop-color="#3a4558"/></linearGradient>`
    : `<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#8db6de"/><stop offset="1" stop-color="#d6e6f2"/></linearGradient>`;
}

function tree(x, y, s = 1) {
  return `<rect x="${x - 10 * s}" y="${y - 120 * s}" width="${20 * s}" height="${120 * s}" fill="#5a4030"/>
    <circle cx="${x}" cy="${y - 170 * s}" r="${80 * s}" fill="#3f6b3a"/><circle cx="${x - 50 * s}" cy="${y - 130 * s}" r="${55 * s}" fill="#4a7a43"/><circle cx="${x + 55 * s}" cy="${y - 135 * s}" r="${58 * s}" fill="#447340"/>`;
}

function shrub(x, y, s = 1) {
  return `<ellipse cx="${x}" cy="${y - 25 * s}" rx="${60 * s}" ry="${34 * s}" fill="#3e6a3a"/><ellipse cx="${x + 30 * s}" cy="${y - 36 * s}" rx="${36 * s}" ry="${26 * s}" fill="#4b7c45"/>`;
}

const BACKDROPS = {
  "front-door": () => `
    <rect width="${W}" height="${H}" fill="url(#sky)"/>
    <rect y="80" width="${W}" height="440" fill="#c9b79c"/>
    <rect y="80" width="${W}" height="18" fill="#8d7a63"/>
    <rect x="520" y="170" width="200" height="350" fill="#6b3f2a"/><rect x="535" y="185" width="170" height="320" fill="#7a4a32"/>
    <circle cx="685" cy="350" r="9" fill="#d4b062"/>
    <rect x="180" y="200" width="220" height="160" fill="#e8eef3" stroke="#f5f0e6" stroke-width="12"/><line x1="290" y1="200" x2="290" y2="360" stroke="#f5f0e6" stroke-width="8"/>
    <rect x="840" y="200" width="220" height="160" fill="#e8eef3" stroke="#f5f0e6" stroke-width="12"/><line x1="950" y1="200" x2="950" y2="360" stroke="#f5f0e6" stroke-width="8"/>
    <rect x="740" y="210" width="22" height="34" rx="4" fill="#2b2b2b"/><circle cx="751" cy="230" r="5" fill="#f4d58d"/>
    <rect y="520" width="${W}" height="200" fill="#9c9890"/>
    <path d="M440 520 L800 520 L900 720 L340 720 Z" fill="#b4aea3"/>
    <rect x="460" y="505" width="320" height="22" fill="#7d776d"/>
    ${shrub(110, 540, 1.2)}${shrub(1170, 540, 1.2)}`,
  "front-driveway": () => `
    <rect width="${W}" height="${H}" fill="url(#sky)"/>
    ${tree(1120, 330, 1.1)}
    <path d="M0 140 L520 60 L520 330 L0 330 Z" fill="#c4ae8e"/><path d="M0 140 L520 60 L560 75 L0 170 Z" fill="#7b5b44"/>
    <rect x="80" y="190" width="320" height="140" fill="#d9d9d6"/><line x1="80" y1="235" x2="400" y2="235" stroke="#bcbcb8" stroke-width="4"/><line x1="80" y1="280" x2="400" y2="280" stroke="#bcbcb8" stroke-width="4"/>
    <rect y="320" width="${W}" height="400" fill="#6f9a52"/>
    <path d="M40 330 L700 330 L1280 720 L-200 720 Z" fill="#a8a59e"/>
    <path d="M40 330 L700 330 L720 345 L60 345 Z" fill="#8f8c86"/>
    ${shrub(820, 340, 0.8)}${shrub(960, 350, 0.9)}`,
  "side-yard": () => `
    <rect width="${W}" height="${H}" fill="url(#sky)"/>
    <rect y="260" width="${W}" height="140" fill="#a7835f"/>
    ${Array.from({ length: 33 }, (_, i) => `<rect x="${i * 40}" y="245" width="30" height="160" fill="${i % 2 ? "#b8916a" : "#ad8762"}"/>`).join("")}
    <rect y="300" width="${W}" height="10" fill="#8e6d4d"/><rect y="370" width="${W}" height="10" fill="#8e6d4d"/>
    ${tree(980, 420, 1.2)}
    <rect y="400" width="${W}" height="320" fill="#6e9b50"/>
    <path d="M500 400 L640 400 L760 720 L380 720 Z" fill="#b9b2a4"/>
    ${[0, 1, 2, 3, 4].map((i) => `<ellipse cx="${570 + i * 12}" cy="${440 + i * 62}" rx="${36 + i * 10}" ry="${10 + i * 3}" fill="#cfc8ba"/>`).join("")}
    ${shrub(160, 430, 1)}${shrub(300, 440, 0.8)}`,
  garage: () => `
    <rect width="${W}" height="${H}" fill="url(#sky)"/>
    <path d="M140 160 L640 40 L1140 160 Z" fill="#7b5b44"/>
    <rect x="140" y="160" width="1000" height="330" fill="#c9b79c"/>
    <rect x="260" y="200" width="760" height="290" fill="#e4e4e0"/>
    ${[0, 1, 2, 3].map((i) => `<line x1="260" y1="${272 + i * 72}" x2="1020" y2="${272 + i * 72}" stroke="#c6c6c1" stroke-width="5"/>`).join("")}
    ${[0, 1, 2, 3, 4].map((i) => `<rect x="${300 + i * 140}" y="215" width="100" height="40" fill="#a9c1d6"/>`).join("")}
    <rect x="600" y="140" width="80" height="16" rx="4" fill="#2b2b2b"/>
    <rect y="490" width="${W}" height="230" fill="#a8a59e"/>
    <path d="M260 490 L1020 490 L1180 720 L100 720 Z" fill="#b4b0a8"/>`,
  "back-patio": () => `
    <rect width="${W}" height="${H}" fill="url(#sky)"/>
    <rect y="120" width="560" height="330" fill="#c9b79c"/><rect x="190" y="200" width="200" height="250" fill="#e8eef3" stroke="#f5f0e6" stroke-width="10"/><line x1="290" y1="200" x2="290" y2="450" stroke="#f5f0e6" stroke-width="6"/>
    ${tree(1100, 400, 1)}
    <rect y="400" width="${W}" height="320" fill="#6e9b50"/>
    <path d="M0 450 L760 450 L900 720 L0 720 Z" fill="#b59d80"/>
    ${Array.from({ length: 7 }, (_, i) => `<line x1="${i * 120}" y1="450" x2="${i * 150 - 40}" y2="720" stroke="#9f8869" stroke-width="3"/>`).join("")}
    <rect x="640" y="250" width="16" height="250" fill="#6b4c35"/><rect x="1000" y="250" width="16" height="250" fill="#6b4c35"/>
    <rect x="610" y="236" width="440" height="20" fill="#7a5a40"/>
    ${Array.from({ length: 9 }, (_, i) => `<rect x="${625 + i * 50}" y="225" width="10" height="42" fill="#7a5a40"/>`).join("")}
    <ellipse cx="830" cy="520" rx="120" ry="22" fill="#4a4f57"/><rect x="822" y="520" width="16" height="70" fill="#3b3f46"/>
    <rect x="690" y="500" width="50" height="80" rx="6" fill="#5a5f68"/><rect x="920" y="500" width="50" height="80" rx="6" fill="#5a5f68"/>`,
  street: () => `
    <rect width="${W}" height="${H}" fill="url(#sky)"/>
    <path d="M60 220 L260 150 L460 220 L460 330 L60 330 Z" fill="#c4ae8e"/><path d="M40 225 L260 140 L480 225" stroke="#6e5240" stroke-width="18" fill="none"/>
    <rect x="200" y="250" width="70" height="80" fill="#6b3f2a"/><rect x="320" y="245" width="90" height="55" fill="#e8eef3"/>
    <path d="M820 230 L1010 170 L1200 230 L1200 330 L820 330 Z" fill="#b7c0c6"/><path d="M800 235 L1010 160 L1220 235" stroke="#56606a" stroke-width="18" fill="none"/>
    <rect x="980" y="255" width="70" height="75" fill="#3f5160"/>
    ${tree(640, 330, 0.9)}
    <rect y="330" width="${W}" height="80" fill="#6f9a52"/>
    <rect y="410" width="${W}" height="40" fill="#c3c0b8"/>
    <rect y="450" width="${W}" height="200" fill="#5d5f62"/>
    ${Array.from({ length: 8 }, (_, i) => `<rect x="${i * 180 + 20}" y="545" width="100" height="10" fill="#e8e2c8"/>`).join("")}
    <rect y="650" width="${W}" height="70" fill="#c3c0b8"/>`,
};

/**
 * A stand-in camera picture, 1280×720 SVG.
 * subjects: [{ kind: "person"|"car"|"van"|"dog"|"package", x, y, s, color }]
 * x, y are where the subject touches the ground; s scales it.
 */
export function sceneSvg(cameraId, { subjects = [], night = false, stamp = NOW, width = W, height = H } = {}) {
  const backdrop = (BACKDROPS[cameraId] || BACKDROPS["front-driveway"])();
  const drawn = subjects.map((item) => SUBJECTS[item.kind]?.(item.x, item.y, item.s ?? 1, item.color) || "").join("");
  const when = new Date(stamp).toLocaleString("en-CA", { timeZone: TIME_ZONE, hour12: false }).replace(",", "");
  const shade = night ? `<rect width="${W}" height="${H}" fill="#0b1830" opacity=".45"/>` : "";
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid slice">
  <defs>${sky(night)}</defs>${backdrop}${drawn}${shade}
  <text x="26" y="${H - 24}" fill="#fff" font-family="DejaVu Sans Mono, monospace" font-size="24" opacity=".9" stroke="#000" stroke-width="3" paint-order="stroke">${when}</text>
  <text x="${W - 26}" y="${H - 24}" text-anchor="end" fill="#fff" font-family="DejaVu Sans, sans-serif" font-size="24" opacity=".85" stroke="#000" stroke-width="3" paint-order="stroke">${cameraName(cameraId)}</text>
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
  return chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || "/opt/pw-browsers/chromium" });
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
export async function openPage(browser, origin, { viewport = { width: 1440, height: 900 }, deviceScaleFactor = 2, isMobile = false, hasTouch = false, storage = {}, handler = () => false } = {}) {
  const context = await browser.newContext({
    viewport, deviceScaleFactor, isMobile, hasTouch,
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
  // Any picture: draw the camera it names, or the driveway.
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
