// The People page's status line and bar, from /api/face-capture/status: the same
// kinds as the Classifier page's training bar (idle, wait, score, done, warn).

import { formatCompactDuration } from "../shared/format.js";

// Events are searched some minutes after they happen. Past this the search is
// behind: a face missing from a recent incident may only be waiting its turn.
const BEHIND_SECONDS = 3600;

/** The capture state as a pill: on and capturing, on but stopped, or off. */
export function capturePill(status) {
  if (!status) return null;
  if (!status.enabled) return { state: "off", label: "Off" };
  return status.running ? { state: "active", label: "Capturing" } : { state: "stopped", label: "Stopped" };
}

/** The seed (a run over previous incidents) that is running or paused, if any. */
export function activeSeed(status) {
  return (status?.seeds || []).find((seed) => seed.state === "running" || seed.state === "paused") || null;
}

/**
 * The status line and bar. `error` is the last failed check: with an earlier
 * status it says the line may be out of date, without one there is nothing to show.
 */
export function captureStatusLine(status, { error = "", now = Date.now() } = {}) {
  if (!status) {
    return error ? { kind: "warn", fraction: 0, text: `Could not check face capture: ${error}` }
      : { kind: "idle", fraction: 0, text: "Checking face capture…" };
  }
  const line = currentLine(status, now / 1000);
  return error ? { kind: "warn", fraction: line.fraction, text: `${line.text} · last checked before an error: ${error}` } : line;
}

function currentLine(status, now) {
  if (!status.enabled) return { kind: "idle", fraction: 0, text: "Face capture is off · Settings › Detection › Faces" };
  if (!status.running) return { kind: "warn", fraction: 0, text: "Face capture is on but not running" };
  const seed = activeSeed(status);
  if (seed) {
    const processed = Math.max(0, Number(seed.processed) || 0);
    const total = Math.max(Number(seed.total) || 0, processed);
    const fraction = total ? processed / total : 0;
    const progress = `${processed.toLocaleString()} of ${total.toLocaleString()} (${Math.round(fraction * 100)}%)`;
    return seed.state === "paused"
      ? { kind: "wait", fraction, text: `Previous incidents paused at ${progress}` }
      : { kind: "score", fraction, text: `Processing previous incidents · ${progress}` };
  }
  const count = Math.max(0, Number(status.faces) || 0);
  const faces = `${count.toLocaleString()} ${count === 1 ? "face" : "faces"} so far`;
  const waiting = Math.max(0, Number(status.backlog?.events) || 0);
  const age = waiting ? now - Number(status.backlog.oldest_epoch) : 0;
  if (age >= BEHIND_SECONDS) {
    return { kind: "wait", fraction: 1, text: `Catching up · ${waiting.toLocaleString()} person ${waiting === 1 ? "event" : "events"} waiting, the oldest from ${formatCompactDuration(age)} ago · ${faces}` };
  }
  return { kind: "done", fraction: 1, text: `Capturing new person events · ${faces}${waiting ? ` · ${waiting.toLocaleString()} waiting` : ""}` };
}
