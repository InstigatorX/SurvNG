// Render the user guide's screenshots from the built frontend.
//   npm --prefix frontend run build
//   node frontend/tools/guide-screens/run.mjs <outdir> [screen ...]
// Each screens/<name>.mjs exports `default async function ({ browser, origin, outdir, h })`
// that writes <outdir>/<name>.png (and may write more files) and returns
// { files: [...], unhandled: [...], errors: [...] }.
import { mkdir, readdir } from "node:fs/promises";
import * as h from "./harness.mjs";

const outdir = process.argv[2] || "/tmp/survng-guide-screens";
const only = new Set(process.argv.slice(3));
await mkdir(outdir, { recursive: true });
const screensDir = new URL("./screens/", import.meta.url);
const names = (await readdir(screensDir)).filter((file) => file.endsWith(".mjs")).map((file) => file.slice(0, -4)).sort();
const { server, origin } = await h.startServer();
const browser = await h.launchBrowser();
let failed = 0;
try {
  for (const name of names) {
    if (only.size && !only.has(name)) continue;
    try {
      const screen = await import(new URL(`${name}.mjs`, screensDir));
      const result = (await screen.default({ browser, origin, outdir, h })) || {};
      console.log(`${name}: ${(result.files || []).join(", ") || "(no files)"}`);
      if (result.unhandled?.length) console.log(`  unmocked: ${result.unhandled.join(" | ")}`);
      if (result.errors?.length) console.log(`  page errors: ${result.errors.join(" | ")}`);
    } catch (error) {
      failed += 1;
      console.error(`${name}: FAILED ${error.stack || error}`);
    }
  }
} finally {
  await browser.close();
  server.close();
}
process.exit(failed ? 1 : 0);
