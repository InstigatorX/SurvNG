const ACTIVE = new Set(["queued", "running"]);
const TERMINAL = new Set(["complete", "partial", "unavailable"]);
const START_TIMEOUT_MS = 20000;

// Share admission/renewal across open surfaces and React's development remounts.
// This is only a short browser-side debounce; the durable job owns deduplication.
export function createAnalysisRequester(fetch, now = Date.now) {
  const requests = new Map();
  return function request(incidentId) {
    const previous = requests.get(incidentId);
    if (previous && now() - previous.at < 30000) return previous.promise;
    const entry = { at: now() };
    entry.promise = (async () => {
      const response = await fetch(`/api/incidents/${encodeURIComponent(incidentId)}/analysis`, { method: "POST" });
      if (!response.ok) throw new Error("Could not request extra incident details.");
      return response.json();
    })().catch((error) => {
      if (requests.get(incidentId) === entry) requests.delete(incidentId);
      throw error;
    });
    requests.set(incidentId, entry);
    if (requests.size > 64) requests.delete(requests.keys().next().value);
    return entry.promise;
  };
}

export function analysisLabel(status) {
  return ({ deferred: "Extra details waiting", queued: "Extra details queued", running: "Analyzing extra details", complete: "Extra details ready", partial: "Extra details partly available", unavailable: "Extra details unavailable" })[status] || "Extra incident details";
}

// Kept independent of React so visibility, expiry, retries and teardown can be
// tested with a clock, without waiting for real 30-second renewals.
export function createIncidentAnalysisViewer({ incidentId, fetch, request, onChange, onProgress, visible, autoStart = true, now = Date.now }) {
  let disposed = false, busy = false, terminal = false, admissionFailed = false;
  let activated = autoStart;
  let nextPollAt = 0, lastAdmissionAt = -Infinity;
  // Counts explicit starts. An answer read before one is older than what the
  // start returned and must not replace it.
  let wasWorking = false;
  let generation = 0;
  // While a start is in flight no status is read: the server may answer such
  // a read from before the start, and it would arrive looking current.
  let startingNow = false;
  let known = null;
  const report = (data) => { known = data; onChange({ ...data, error: "" }); };
  // An error keeps what was last known beside it, so the page does not lose its place.
  const fail = (message) => onChange({ ...(known || {}), error: `${message} Video and saved evidence are still available.` });
  const controller = new AbortController();
  async function poll({ force = false } = {}) {
    if (disposed || busy || startingNow || !visible() || (!force && (terminal || now() < nextPollAt))) return;
    busy = true;
    const started = generation;
    try {
      const response = await fetch(`/api/incidents/${encodeURIComponent(incidentId)}/analysis`, { signal: controller.signal });
      if (disposed || !visible() || started !== generation) return;
      // Older servers and deleted incidents do not support this optional panel.
      if (response.status === 404) { terminal = true; known = null; onChange(null); return; }
      if (!response.ok) throw new Error("Extra details status is temporarily unavailable.");
      let data = await response.json();
      if (disposed || !visible() || started !== generation) return;
      if (activated && data.enabled && !admissionFailed && (data.status === "deferred" || ACTIVE.has(data.status)) && now() - lastAdmissionAt >= 30000) {
        lastAdmissionAt = now();
        try { data = await request(incidentId); }
        catch (error) { admissionFailed = true; throw error; }
      }
      if (disposed || !visible() || started !== generation) return;
      // Work that is queued or running is followed to its end even where
      // nothing can be asked for here (automatic analysis): otherwise the page
      // would say "queued" until reloaded and never load the new details.
      const working = ACTIVE.has(data.status);
      terminal = TERMINAL.has(data.status) || (!working && (!data.enabled || (!activated && data.status === "deferred")));
      report(data);
      if (data.status !== "deferred" && (data.enabled || working || wasWorking)) onProgress?.(data);
      wasWorking = working;
      nextPollAt = now() + 5000;
    } catch (error) {
      if (disposed || error.name === "AbortError" || started !== generation) return;
      fail(error.message);
      nextPollAt = now() + 30000;
    } finally { busy = false; }
  }
  return {
    poll,
    start() { activated = true; return poll({ force: true }); },
    // A person asking outright: also gives views that never had analysis their first job.
    // Resolves to the answer, or null when the request failed.
    async startUnanalyzed() {
      if (disposed) return null;
      activated = true;
      admissionFailed = false;
      generation += 1;
      const mine = generation;
      startingNow = true;
      // A start that never answers must not hold up status reads and renewals for good.
      const attempt = new AbortController();
      const stop = () => attempt.abort();
      controller.signal.addEventListener("abort", stop, { once: true });
      const timer = setTimeout(stop, START_TIMEOUT_MS);
      try {
        const response = await fetch(`/api/incidents/${encodeURIComponent(incidentId)}/analysis?start=true`, { method: "POST", signal: attempt.signal });
        if (!response.ok) throw new Error("Could not start the analysis.");
        const data = await response.json();
        if (disposed || mine !== generation) return null;
        lastAdmissionAt = now();
        wasWorking = ACTIVE.has(data.status);
        terminal = (!wasWorking && !data.enabled) || TERMINAL.has(data.status);
        report(data);
        // Another viewer may have finished the job between our read and start.
        if (data.status === "complete" || data.status === "partial") onProgress?.(data);
        nextPollAt = now() + 5000;
        return data;
      } catch (error) {
        if (disposed || mine !== generation) return null;
        fail(error.name === "AbortError" ? "Could not start the analysis." : error.message);
        // The server may have started the work all the same; read the status again soon.
        terminal = false;
        nextPollAt = now() + 5000;
        return null;
      } finally {
        clearTimeout(timer);
        controller.signal.removeEventListener("abort", stop);
        if (mine === generation) startingNow = false;
      }
    },
    retry() { admissionFailed = false; lastAdmissionAt = -Infinity; return poll({ force: true }); },
    dispose() { disposed = true; controller.abort(); },
  };
}
