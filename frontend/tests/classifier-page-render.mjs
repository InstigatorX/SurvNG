// Renders the Classifier page as it first appears: before /api/object-classifiers
// answers there is no classifier, and the page (and every hook it calls) must
// still render. The other classifier tests cover the pure helpers only.
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import React from "react";
import { renderToString } from "react-dom/server";
import { createServer } from "vite";

// The page's modules read a few browser globals when loaded; a render needs no more.
const win = { location: { pathname: "/classifier", origin: "http://localhost", search: "", hash: "" }, addEventListener() {}, removeEventListener() {} };
win.self = win;
win.top = win;
globalThis.window = win;
globalThis.document = { documentElement: { dataset: {} }, hidden: false, addEventListener() {}, removeEventListener() {} };

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const server = await createServer({
  root, logLevel: "error", appType: "custom", server: { middlewareMode: true, hmr: false }, optimizeDeps: { noDiscovery: true, include: [] },
});
try {
  const { ClassifierPage } = await server.ssrLoadModule("/src/classifier/ClassifierPage.jsx");
  const page = renderToString(React.createElement(ClassifierPage, { timeZone: "UTC" }));
  assert.match(page, /<h1>Classifier<\/h1>/);
  assert.match(page, /Loading classifiers…/); // no classifier yet: the page waits for the list
  assert.match(page, /class="classifier-rail"/);
  assert.doesNotMatch(page, /A classifier names detected objects/, "the empty state waits until the list has loaded");
  const viewer = renderToString(React.createElement(ClassifierPage, { timeZone: "UTC", canEdit: false }));
  assert.match(viewer, /Only administrators can train classifiers\./);
} finally {
  await server.close();
}
console.log("classifier page render tests passed");
