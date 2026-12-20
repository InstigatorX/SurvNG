import assert from "node:assert/strict";
import { analysisLabel, createAnalysisRequester, createIncidentAnalysisViewer } from "../src/incidentAnalysis.mjs";

function harness(initial = "deferred") {
  let time = 100000, shown = true, status = initial, posts = 0, gets = 0, failure = false;
  const changes = [], progress = [];
  const data = () => ({ mode: "on_demand", enabled: true, status, episodes: [], remaining: 1 });
  const fetch = async (_url, options) => {
    if (options?.method === "POST") { posts++; if (failure) throw new Error("offline"); status = "queued"; }
    else gets++;
    return { ok: true, json: async () => data() };
  };
  const request = createAnalysisRequester(fetch, () => time);
  const makeViewer = (extra = {}) => createIncidentAnalysisViewer({ incidentId: "scene/one", fetch, request, visible: () => shown, now: () => time, onChange: (value) => changes.push(value), onProgress: (value) => progress.push(value), ...extra });
  return { makeViewer, changes, progress, get posts() { return posts; }, get gets() { return gets; }, advance(ms) { time += ms; }, hide() { shown = false; }, show() { shown = true; }, status(value) { status = value; }, fail(value) { failure = value; } };
}

{
  const h = harness(), viewer = h.makeViewer();
  await viewer.poll();
  assert.equal(h.posts, 1);
  assert.equal(h.changes.at(-1).status, "queued");
  h.advance(5000); await viewer.poll();
  assert.equal(h.posts, 1, "status polling does not continually renew");
  h.advance(25000); await viewer.poll();
  assert.equal(h.posts, 2, "visible pending work renews at 30 seconds");
  h.hide(); h.advance(60000); await viewer.poll({ force: true });
  assert.equal(h.posts, 2, "hidden tabs do not extend demand");
  h.show(); await viewer.poll({ force: true });
  assert.equal(h.posts, 3);
  viewer.dispose(); h.advance(60000); await viewer.poll({ force: true });
  assert.equal(h.posts, 3, "closed viewers stop work");
}
for (const status of ["complete", "partial", "unavailable"]) {
  const h = harness(status), viewer = h.makeViewer();
  await viewer.poll(); h.advance(60000); await viewer.poll();
  assert.equal(h.posts, 0, `${status} never automatically reruns`);
  assert.equal(h.gets, 1, `${status} stops polling`);
}
{
  const h = harness(), first = h.makeViewer(), second = h.makeViewer();
  await Promise.all([first.poll(), second.poll()]);
  assert.equal(h.posts, 1, "concurrent views share admission");
  first.dispose(); second.dispose();
  const remount = h.makeViewer(); await remount.poll();
  assert.equal(h.posts, 1, "quick remount reuses admission");
}
{
  const h = harness(); h.fail(true);
  const viewer = h.makeViewer(); await viewer.poll();
  assert.match(h.changes.at(-1).error, /Video and saved evidence/);
  h.advance(30000); await viewer.poll();
  assert.equal(h.posts, 1, "failed admission is not repeatedly retried");
  h.fail(false); await viewer.retry();
  assert.equal(h.posts, 2, "explicit retry can admit work");
}
{
  const h = harness();
  let resolve;
  const fetch = () => new Promise((done) => { resolve = done; });
  const viewer = h.makeViewer({ fetch });
  const pending = viewer.poll();
  viewer.dispose();
  resolve({ ok: true, json: async () => ({ enabled: true, status: "deferred" }) });
  await pending;
  assert.equal(h.posts, 0, "unmounted status requests cannot admit work");
  assert.equal(h.changes.length, 0);
}
{
  const h = harness();
  let resolve;
  const viewer = h.makeViewer({ fetch: () => new Promise((done) => { resolve = done; }) });
  const pending = viewer.poll();
  h.hide();
  resolve({ ok: true, json: async () => ({ enabled: true, status: "deferred" }) });
  await pending;
  assert.equal(h.posts, 0, "tab hidden during status request cannot admit work");
}
{
  const h = harness();
  const viewer = h.makeViewer({ fetch: async () => ({ ok: true, json: async () => ({ mode: "eager", enabled: false, status: "complete" }) }) });
  await viewer.poll();
  assert.equal(h.posts, 0, "default eager mode never requests demand");
}
assert.equal(analysisLabel("partial"), "Extra details partly available");
{
  const h = harness(), viewer = h.makeViewer({ autoStart: false });
  await viewer.poll(); h.advance(30000); await viewer.poll();
  assert.equal(h.posts, 0, "desktop feed preview is read-only");
  await viewer.start();
  assert.equal(h.posts, 1, "explicit analysis control admits work");
  h.advance(30000); await viewer.poll();
  assert.equal(h.posts, 2, "explicitly started viewer renews while visible");
}
console.log("Incident analysis admission, deduplication, visibility, renewal, terminal state, error and teardown tests passed");

// Asking outright posts a start, shows the answer and keeps watching it.
{
  const calls = [], changes = [];
  let status = "unavailable", enabled = false, failStart = false, holdGet = null;
  const body = () => ({ mode: "eager", enabled, status, episodes: [{ camera_id: "gate", status, can_start: status === "unavailable" }] });
  const fetch = async (url, options) => {
    calls.push(`${options?.method || "GET"} ${url}`);
    if (options?.method === "POST" && url.endsWith("?start=true")) {
      if (failStart) return { ok: false, status: 500, json: async () => ({}) };
      status = "queued"; enabled = true;
      return { ok: true, json: async () => body() };
    }
    const snapshot = body();
    if (holdGet) await holdGet;
    return { ok: true, json: async () => snapshot };
  };
  let time = 5000;
  const viewer = createIncidentAnalysisViewer({ incidentId: "scene/one", fetch, request: createAnalysisRequester(fetch, () => time), visible: () => true, now: () => time, onChange: (value) => changes.push(value) });
  await viewer.poll();
  assert.equal(changes.at(-1).status, "unavailable");
  assert.deepEqual(calls, ["GET /api/incidents/scene%2Fone/analysis"], "reading never starts work");
  // A failed start says so and keeps what was known, so the page can still offer the button.
  failStart = true;
  assert.equal(await viewer.startUnanalyzed(), null);
  assert.match(changes.at(-1).error, /Could not start the analysis/);
  assert.equal(changes.at(-1).episodes[0].can_start, true);
  // The work may have started all the same, so the status is read again shortly.
  time += 6000;
  await viewer.poll();
  assert.equal(calls.at(-1), "GET /api/incidents/scene%2Fone/analysis");
  assert.equal(changes.at(-1).error, "");
  failStart = false;
  // A status read that began before the start must not put the old answer back.
  let release;
  holdGet = new Promise((resolve) => { release = resolve; });
  const stale = viewer.poll({ force: true });
  const answer = await viewer.startUnanalyzed();
  assert.equal(calls.at(-1), "POST /api/incidents/scene%2Fone/analysis?start=true");
  assert.equal(answer.status, "queued");
  holdGet = null;
  release();
  await stale;
  assert.equal(changes.at(-1).status, "queued", "the older read is dropped");
  // No longer terminal: the next poll reads progress again.
  time += 6000;
  await viewer.poll();
  assert.equal(calls.at(-1), "GET /api/incidents/scene%2Fone/analysis");
  assert.equal(changes.at(-1).status, "queued");
  viewer.dispose();
  // Nor is a status read begun while a start is still in flight: none is made until it answers.
  status = "unavailable"; enabled = false;
  const second = createIncidentAnalysisViewer({ incidentId: "scene/one", fetch, request: createAnalysisRequester(fetch, () => time), visible: () => true, now: () => time, onChange: (value) => changes.push(value) });
  await second.poll();
  const before = calls.length;
  const pending = second.startUnanalyzed();
  await second.poll({ force: true });
  assert.equal(calls.length, before + 1, "only the start itself was sent");
  await pending;
  assert.equal(changes.at(-1).status, "queued");
  time += 6000;
  await second.poll();
  assert.equal(calls.at(-1), "GET /api/incidents/scene%2Fone/analysis", "and reading resumes afterwards");
  second.dispose();
}

// Automatic analysis (nothing to ask for here) is still followed while it works, and its result is fetched.
{
  let status = "queued", time = 9000;
  const calls = [], changes = [], progress = [];
  const fetch = async (url, options) => { calls.push(options?.method || "GET"); return { ok: true, json: async () => ({ mode: "eager", enabled: false, status, episodes: [] }) }; };
  const viewer = createIncidentAnalysisViewer({ incidentId: "scene/one", fetch, request: createAnalysisRequester(fetch, () => time), visible: () => true, now: () => time,
    autoStart: false, onChange: (value) => changes.push(value), onProgress: (value) => progress.push(value.status) });
  await viewer.poll();
  time += 6000; status = "running";
  await viewer.poll();
  time += 6000; status = "complete";
  await viewer.poll();
  assert.deepEqual(changes.map((change) => change.status), ["queued", "running", "complete"]);
  assert.deepEqual(progress, ["queued", "running", "complete"], "the finished details are fetched once it completes");
  time += 6000;
  await viewer.poll();
  assert.deepEqual(calls, ["GET", "GET", "GET"], "nothing is requested, and reading stops once it is finished");
  viewer.dispose();
}

// A start can race with another viewer finishing the work. There may be
// no subsequent status read to trigger the final refresh.
for (const status of ["complete", "partial"]) {
  const h = harness();
  const viewer = h.makeViewer({ autoStart: false, fetch: async () => ({
    ok: true, json: async () => ({ status, enabled: false }),
  }) });
  await viewer.startUnanalyzed();
  assert.deepEqual(h.progress.map((item) => item.status), [status]);
  viewer.dispose();
}
