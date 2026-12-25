// The review page's words, built from the incident-records API. Pure, so
// every line the owner reads is tested. Owner-facing words stay few:
// Incident, Movement, Done, Keep, still going, could not look.
import { clockText, durationText } from "./shadowRunView.mjs";

const KIND_WORDS = Object.freeze({ person: "person", vehicle: "vehicle", animal: "animal" });

function kindsText(kinds = []) {
  return kinds.map((kind) => KIND_WORDS[kind] || kind).join(", ");
}

function cameraText(camera) {
  return `${camera.name || camera.camera}: ${kindsText(camera.kinds) || "Movement"}`;
}

/** The card title: "<camera>: <kinds>" for the first camera. */
export function cardTitle(row) {
  if (row.movement) return `${row.cameras?.[0]?.name || row.cameras?.[0]?.camera || "Camera"}: Movement`;
  const first = row.cameras?.[0];
  return first ? cameraText(first) : "Incident";
}

/**
 * The incident's fact line: every camera with its kinds, then the time.
 * Closed: "02:14 · 1 min 30 s". Open: "02:14 · still going", or with
 * follow-ons "13:00-16:30 · still going". Follow-ons with unchanged kinds
 * and zones add "same kinds since 13:10".
 */
export function cardFactLine(row, timeZone, now = Date.now() / 1000) {
  const parts = (row.cameras || []).map(cameraText);
  const start = clockText(row.start_t, timeZone);
  if (row.still_going) {
    parts.push(row.follow_ons ? `${start}-${clockText(Math.max(row.last_t || row.start_t, now), timeZone)}` : start);
    parts.push("still going");
  } else {
    const end = row.end_t ?? row.start_t;
    parts.push(row.follow_ons ? `${start}-${clockText(end, timeZone)}` : start);
    parts.push(durationText(end - row.start_t));
  }
  if (row.follow_ons && row.same_kinds_since) parts.push(`same kinds since ${clockText(row.same_kinds_since, timeZone)}`);
  return parts.join(" · ");
}

/** A thin row: "Could not look, Garage, 03:10-03:14 (camera feed stalled)" or "Someone stayed at Lounge 03:40-04:31". */
export function thinRowText(row, timeZone) {
  const span = `${clockText(row.start_t, timeZone)}-${row.end_t == null ? "still going" : clockText(row.end_t, timeZone)}`;
  if (row.type === "gap") return `Could not look, ${row.name || row.camera}, ${span}${row.reason ? ` (${row.reason})` : ""}`;
  if (row.type === "staying") return `Someone stayed at ${row.name || row.camera} ${span}`;
  return "";
}

/** "Today", "Yesterday", or the date, for a day key (YYYY-MM-DD) against today's key. */
export function dayLabel(day, today) {
  if (day === today) return "Today";
  const a = Date.UTC(...day.split("-").map((v, i) => Number(v) - (i === 1 ? 1 : 0)));
  const b = Date.UTC(...today.split("-").map((v, i) => Number(v) - (i === 1 ? 1 : 0)));
  if (Math.round((b - a) / 86400000) === 1) return "Yesterday";
  return new Intl.DateTimeFormat("en-GB", { weekday: "long", day: "numeric", month: "long", timeZone: "UTC" }).format(new Date(a));
}

/**
 * The list as shown: day dividers between days, and one "Done to here"
 * divider above the first row older than ``doneToT``.
 */
export function listItems(rows = [], { today, doneToT = null } = {}) {
  const items = [];
  let day = null;
  let doneShown = false;
  for (const row of rows) {
    if (row.day !== day) {
      day = row.day;
      items.push({ kind: "day", key: `day-${day}`, label: dayLabel(day, today), day });
    }
    if (!doneShown && doneToT != null && row.t < doneToT) {
      doneShown = true;
      items.push({ kind: "done", key: "done-to-here", t: doneToT });
    }
    items.push({ kind: "row", key: `${row.type}-${row.id || row.camera}-${row.t}`, row });
  }
  return items;
}

/** Flags on a camera's part, in the owner's words. */
export const FLAG_TEXT = Object.freeze({
  interrupted: "interrupted",
  partly_watched: "partly watched",
  still_going: "still going",
  zone_not_checked: "zone not checked",
  camera_waking: "camera waking",
  low_detail: "low detail",
});

export function flagsText(flags = []) {
  return flags.map((flag) => FLAG_TEXT[flag] || flag).join(" · ");
}

export const ROLE_TEXT = Object.freeze({ before: "Before", first: "First", middle: "Middle", last: "Last", after: "After" });

/** "Would sound: 1 at 10:42, 2 at 10:43" (nothing is sent). */
export function soundsText(sounds = [], timeZone) {
  if (!sounds.length) return "";
  return `Would sound: ${sounds.map((s) => `${s.n} at ${clockText(s.t, timeZone)}`).join(", ")}`;
}

/** "Driveway 13:00-13:10 (first 10 minutes)" for each span Keep would hold. */
export function keepSpansText(spans = [], timeZone) {
  return spans.map((s) => `${s.name || s.camera} ${clockText(s.start_t, timeZone)}-${clockText(s.end_t, timeZone)} (${s.why})`);
}

export const MARK_TEXT = Object.freeze({ done: "Done", keep: "Keep" });
