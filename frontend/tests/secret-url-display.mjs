// Stream URL editor: saved URL secrets (sent by the API as SECRET_PLACEHOLDER)
// show as bullets, round-trip unchanged, and are replaced — never left as a
// partial placeholder — once the person edits them.
import assert from "node:assert/strict";
import { SECRET_PLACEHOLDER as T } from "../src/shared/constants.js";
import {
  SECRET_URL_DISPLAY as B,
  clearMaskedUrlPassword,
  secretUrlDisplayValue,
  secretUrlEdit,
  secretUrlFromDisplay,
  secretUrlHint,
} from "../src/shared/secrets.js";

const roundTrip = (value) => secretUrlFromDisplay(secretUrlDisplayValue(value), value);

// Userinfo password and the five query secrets of
// tests/test_config_routes.py::test_url_query_secrets_redact_and_restore_without_reencoding.
const userinfo = `rtsp://admin:${T}@10.0.0.4:554/Streaming/Channels/101`;
const query = `http://admin:${T}@gate/live?channel=0&password=${T}&token=${T}&token=${T}&API%5FKEY=${T}&empty=&flag#view`;
assert.equal(secretUrlDisplayValue(userinfo), `rtsp://admin:${B}@10.0.0.4:554/Streaming/Channels/101`);
assert.equal(secretUrlDisplayValue(query).split(B).length - 1, 5);
for (const value of [userinfo, query, "rtsp://cam/main", "", `rtsp://a:b@h/${T}`, "rtsp://h/cam•1"]) {
  assert.equal(roundTrip(value), value, value);
  assert.ok(!secretUrlDisplayValue(value).includes(T) || value.includes(`/${T}`), value);
}

// Edits elsewhere keep the saved password.
const shown = secretUrlDisplayValue(userinfo);
assert.equal(secretUrlFromDisplay(shown.replace("10.0.0.4", "10.0.0.9"), userinfo), userinfo.replace("10.0.0.4", "10.0.0.9"));
assert.equal(secretUrlFromDisplay(shown.replace("admin", "viewer"), userinfo), userinfo.replace("admin", "viewer"));
assert.equal(secretUrlFromDisplay(secretUrlDisplayValue(query).replace("channel=0", "channel=1"), query), query.replace("channel=0", "channel=1"));

// Typing into the mask replaces the password; the caret stays after the typed character.
const afterMask = shown.indexOf("@");
const typed = `${shown.slice(0, afterMask)}x${shown.slice(afterMask)}`;
assert.deepEqual(secretUrlEdit(typed, afterMask + 1, userinfo), {
  value: "rtsp://admin:x@10.0.0.4:554/Streaming/Channels/101",
  display: "rtsp://admin:x@10.0.0.4:554/Streaming/Channels/101",
  caret: "rtsp://admin:x".length,
});
const beforeMask = shown.indexOf(B);
const typedBefore = `${shown.slice(0, beforeMask)}y${shown.slice(beforeMask)}`;
assert.equal(secretUrlEdit(typedBefore, beforeMask + 1, userinfo).caret, "rtsp://admin:y".length);
// Partial backspace clears the secret instead of leaving part of a token.
const backspaced = shown.replace(B, B.slice(1));
assert.deepEqual(secretUrlEdit(backspaced, afterMask - 1, userinfo), {
  value: "rtsp://admin:@10.0.0.4:554/Streaming/Channels/101",
  display: "rtsp://admin:@10.0.0.4:554/Streaming/Channels/101",
  caret: "rtsp://admin:".length,
});
// Replacing one query secret keeps the others.
const queryShown = secretUrlDisplayValue(query);
const tokenAt = queryShown.indexOf(`token=${B}`) + "token=".length;
const queryEdited = `${queryShown.slice(0, tokenAt + B.length)}n${queryShown.slice(tokenAt + B.length)}`;
const queryEdit = secretUrlEdit(queryEdited, tokenAt + B.length + 1, query);
assert.equal(queryEdit.value, query.replace(`token=${T}`, "token=n"));
assert.equal(queryEdit.caret, tokenAt + 1);
// Typed characters never join the placeholder.
for (const [text, previous] of [[typed, userinfo], [typedBefore, userinfo], [backspaced, userinfo], [queryEdited, query]]) assert.ok(!secretUrlFromDisplay(text, previous).match(/__SURVNG_SECRET_SET__[^@&#]|[^:=]__SURVNG_SECRET_SET__/));
// A bullet the person typed is kept as typed, in a password too: only bullets
// that came from a saved secret's mask stand for it.
assert.equal(secretUrlFromDisplay("rtsp://h/cam•1"), "rtsp://h/cam•1");
assert.equal(secretUrlFromDisplay("rtsp://admin:pa•ss@h/p"), "rtsp://admin:pa•ss@h/p");
assert.equal(secretUrlFromDisplay(`rtsp://admin:${B}@h/p`), `rtsp://admin:${B}@h/p`);
assert.equal(secretUrlHint(`rtsp://admin:${B}@h/p`), "");
// Replacing a saved password with one that has bullets keeps those bullets,
// and so does typing on after them.
assert.equal(secretUrlFromDisplay(shown.replace(B, "x•y"), userinfo), "rtsp://admin:x•y@10.0.0.4:554/Streaming/Channels/101");
const ownBullets = `rtsp://admin:${B}@10.0.0.4:554/Streaming/Channels/101`;
assert.equal(secretUrlEdit(ownBullets.replace("@", "x@"), ownBullets.indexOf("@") + 1, ownBullets).value, ownBullets.replace("@", "x@"));

// Moving a delimiter next to an untouched mask keeps the saved secret, still
// shown as bullets, and retyping the delimiter puts it back in place.
function edit(previous, change) {
  const before = secretUrlDisplayValue(previous);
  const [text, caret] = change(before);
  return secretUrlEdit(text, caret, previous);
}
const deleteAt = (index) => (text) => [text.slice(0, index) + text.slice(index + 1), index];
const insertAt = (index, char) => (text) => [text.slice(0, index) + char + text.slice(index), index + 1];
const twoQuery = `http://h/p?password=${T}&token=${T}`;
const amp = secretUrlDisplayValue(twoQuery).indexOf("&");
const noAmp = edit(twoQuery, deleteAt(amp));
assert.deepEqual(noAmp, { value: `http://h/p?password=${T}token=${T}`, display: `http://h/p?password=${B}token=${B}`, caret: amp });
assert.equal(edit(noAmp.value, insertAt(amp, "&")).value, twoQuery);
const mixed = `http://h/p?token=abc&password=${T}`;
const mixedAmp = edit(mixed, deleteAt(mixed.indexOf("&")));
assert.equal(mixedAmp.value, `http://h/p?token=abcpassword=${T}`);
assert.equal(edit(mixedAmp.value, insertAt(mixed.indexOf("&"), "&")).value, mixed);
const userColon = `rtsp://admin:${T}@h/p`;
const typedColon = edit(userColon, insertAt("rtsp://ad".length, ":"));
assert.deepEqual(typedColon, { value: `rtsp://ad:min:${T}@h/p`, display: `rtsp://ad:min:${B}@h/p`, caret: "rtsp://ad:".length });
assert.equal(edit(typedColon.value, deleteAt("rtsp://ad".length)).value, userColon);
const noColon = edit(userColon, deleteAt("rtsp://admin".length));
assert.equal(noColon.value, `rtsp://admin${T}@h/p`);
assert.equal(edit(noColon.value, insertAt("rtsp://admin".length, ":")).value, userColon);
// Typing into the merged value replaces it like any other secret value, and
// deleting into one mask drops only that mask.
const intoMerged = edit(noAmp.value, insertAt(amp + B.length, "z"));
assert.deepEqual(intoMerged, { value: "http://h/p?password=token=z", display: "http://h/p?password=token=z", caret: amp + "z".length });
const backspaceMerged = edit(noAmp.value, deleteAt(amp - 1));
assert.deepEqual(backspaceMerged, { value: `http://h/p?password=token=${T}`, display: `http://h/p?password=token=${B}`, caret: amp - B.length });
// Plain URLs pass through, and so does a new password.
assert.equal(secretUrlEdit("rtsp://admin:new@h/main", 5).value, "rtsp://admin:new@h/main");
assert.equal(secretUrlEdit("rtsp://admin:new@h/main", 5).caret, 5);

// Hint only when a saved password is present.
assert.equal(secretUrlHint(userinfo), `Saved — type over ${B} to replace`);
assert.equal(secretUrlHint("rtsp://admin:new@h/main"), "");
assert.equal(secretUrlHint(null), "");

// Copying a camera drops every saved URL secret.
assert.equal(clearMaskedUrlPassword(userinfo), "rtsp://admin@10.0.0.4:554/Streaming/Channels/101");
assert.equal(clearMaskedUrlPassword(query), "http://admin@gate/live?channel=0&password=&token=&token=&API%5FKEY=&empty=&flag#view");
assert.equal(clearMaskedUrlPassword("rtsp://cam/main"), "rtsp://cam/main");
assert.equal(clearMaskedUrlPassword(undefined), "");

console.log("secret URL display tests passed");
