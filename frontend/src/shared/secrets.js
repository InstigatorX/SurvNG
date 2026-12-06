import { SECRET_PLACEHOLDER } from "./constants.js";

// What a saved stream-URL password looks like in the editor. The wire value
// keeps SECRET_PLACEHOLDER so the server can restore the stored password; the
// person only ever sees these bullets in its place.
export const SECRET_URL_DISPLAY = "••••••";

// Query keys whose values the server masks (config_secrets._URL_SECRET_KEYS).
const URL_SECRET_KEYS = new Set([
  "password", "passwd", "pass", "pwd", "token", "accesstoken", "refreshtoken",
  "idtoken", "apikey", "key", "secret", "clientsecret", "authorization", "auth",
]);

function urlSecretKey(key) {
  let decoded = key.replaceAll("+", " ");
  try { decoded = decodeURIComponent(decoded); } catch { /* keep the raw key */ }
  return URL_SECRET_KEYS.has(decoded.toLowerCase().replaceAll("_", "").replaceAll("-", ""));
}

/**
 * [start, end, kind] of each value the server treats as a URL secret: the
 * userinfo password and secret query values, split the way Python's urlsplit
 * does. Ranges are in ascending order.
 */
function urlSecretRanges(text) {
  const ranges = [];
  const scheme = /^[a-z][a-z0-9+.-]*:\/\//i.exec(text);
  let pathStart = 0;
  if (scheme) {
    const start = scheme[0].length;
    const end = text.slice(start).search(/[/?#]/);
    pathStart = end < 0 ? text.length : start + end;
    const authority = text.slice(start, pathStart);
    const at = authority.lastIndexOf("@");
    const colon = at < 0 ? -1 : authority.slice(0, at).indexOf(":");
    if (colon >= 0) ranges.push([start + colon + 1, start + at, "password"]);
  }
  const hash = text.indexOf("#", pathStart);
  const fragment = hash < 0 ? text.length : hash;
  const question = text.indexOf("?", pathStart);
  if (question >= 0 && question < fragment) {
    let offset = question + 1;
    for (const part of text.slice(offset, fragment).split("&")) {
      const equals = part.indexOf("=");
      if (equals >= 0 && urlSecretKey(part.slice(0, equals))) ranges.push([offset + equals + 1, offset + part.length, "query"]);
      offset += part.length + 1;
    }
  }
  return ranges;
}

/** A copied camera must not inherit another camera's saved URL secrets. */
export function clearMaskedUrlPassword(value) {
  let text = value || "";
  if (!text.includes(SECRET_PLACEHOLDER)) return text;
  for (const [start, end, kind] of urlSecretRanges(text).reverse()) {
    if (text.slice(start, end) !== SECRET_PLACEHOLDER) continue;
    // "user:SECRET@host" becomes "user@host"; "?password=SECRET" becomes "?password=".
    text = text.slice(0, kind === "password" ? start - 1 : start) + text.slice(end);
  }
  return text;
}

/**
 * Stream URL as shown in the editor: each saved secret becomes bullets. A
 * placeholder normally sits in a secret position; one that an edit moved out of
 * it (say, the "&" before it was deleted) still shows as bullets, so retyping
 * the delimiter brings the saved secret back.
 */
export function secretUrlDisplayValue(value) {
  return String(value || "").replaceAll(SECRET_PLACEHOLDER, SECRET_URL_DISPLAY);
}

/** Display offsets of the bullet runs that stand for a saved secret in ``value``. */
function maskStarts(value) {
  const starts = [];
  const shrink = SECRET_PLACEHOLDER.length - SECRET_URL_DISPLAY.length;
  for (let at = value.indexOf(SECRET_PLACEHOLDER); at >= 0; at = value.indexOf(SECRET_PLACEHOLDER, at + SECRET_PLACEHOLDER.length)) {
    starts.push(at - starts.length * shrink);
  }
  return starts;
}

/**
 * Map what the person typed back to the wire value. ``previous`` is the wire
 * value the input showed before this edit; only bullets that came from its
 * masks can stand for a saved secret, so a "•" the person types is always kept
 * as typed. A mask stays the saved secret while all its bullets are left and
 * nothing was typed into the same secret value. Deleting into a mask, or
 * typing into its secret value, replaces that secret: its bullets are dropped
 * so only the typed characters stay, never a partial placeholder. Moving a
 * delimiter next to an untouched mask keeps it (and the server refuses to save
 * a placeholder left outside a secret position). ``caret`` (display
 * coordinates, after the edit) locates the change and is moved left by the
 * bullets dropped before it.
 */
export function secretUrlEdit(text, caret = null, previous = "") {
  const input = String(text ?? "");
  const before = secretUrlDisplayValue(previous);
  const masks = maskStarts(String(previous || ""));
  let removedBeforeCaret = 0;
  if (!masks.length) return { value: input, display: secretUrlDisplayValue(input), caret };

  // The edit replaced before[prefix, before.length - suffix) with
  // input[prefix, input.length - suffix); the caret ends the typed text.
  const limit = Math.min(before.length, input.length, caret ?? Infinity);
  let prefix = 0;
  while (prefix < limit && before[prefix] === input[prefix]) prefix += 1;
  const suffixLimit = Math.min(before.length - prefix, input.length - Math.max(prefix, caret ?? 0));
  let suffix = 0;
  while (suffix < suffixLimit && before[before.length - 1 - suffix] === input[input.length - 1 - suffix]) suffix += 1;
  const typedStart = prefix;
  const typedEnd = input.length - suffix;
  const shift = input.length - before.length;
  const ranges = urlSecretRanges(input);

  const width = SECRET_URL_DISPLAY.length;
  const replace = new Map(); // input offset -> [length, replacement]
  const deletedEnd = before.length - suffix;
  for (const start of masks) {
    const end = start + width;
    const deletedInto = prefix < deletedEnd && start < deletedEnd && end > prefix;
    const typedInside = typedStart < typedEnd && start < prefix && prefix < end;
    if (!deletedInto && !typedInside) {
      const at = start >= deletedEnd ? start + shift : start;
      const range = ranges.find(([from, to]) => from <= at && at + width <= to);
      const typedInto = range && typedStart < typedEnd && typedStart < range[1] && typedEnd > range[0];
      replace.set(at, [width, typedInto ? "" : SECRET_PLACEHOLDER]);
      continue;
    }
    // Part of this mask was deleted or typed over: drop the bullets left of it.
    for (let index = start; index < end; index += 1) {
      if (index < prefix) replace.set(index, [1, ""]);
      else if (index >= deletedEnd) replace.set(index + shift, [1, ""]);
    }
  }
  let value = "";
  for (let index = 0; index < input.length;) {
    const change = replace.get(index);
    if (!change) {
      value += input[index];
      index += 1;
      continue;
    }
    const [length, replacement] = change;
    if (caret !== null && !replacement) removedBeforeCaret += Math.max(0, Math.min(length, caret - index));
    value += replacement;
    index += length;
  }
  return {
    value,
    display: secretUrlDisplayValue(value),
    caret: caret === null ? null : caret - removedBeforeCaret,
  };
}

export function secretUrlFromDisplay(text, previous = "") {
  return secretUrlEdit(text, null, previous).value;
}

/** Short help under a stream URL that carries a saved password. */
export function secretUrlHint(value) {
  return String(value || "").includes(SECRET_PLACEHOLDER)
    ? `Saved — type over ${SECRET_URL_DISPLAY} to replace`
    : "";
}

export function clearMaskedSecret(value) {
  return value === SECRET_PLACEHOLDER ? "" : value || "";
}

export function secretInputValue(value) {
  return value === SECRET_PLACEHOLDER ? "" : value || "";
}

export function secretInputHint(value, fallback = "") {
  return value === SECRET_PLACEHOLDER ? "Saved — type to replace" : fallback;
}
