import assert from "node:assert/strict";

const documentListeners = new Map();
const pendingTimers = new Map();
let nextTimer = 1;

Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: { userAgent: "node", platform: "Linux", maxTouchPoints: 0 },
});
globalThis.document = {
  visibilityState: "visible",
  documentElement: { dataset: {} },
  addEventListener(type, listener) {
    documentListeners.set(type, listener);
  },
  removeEventListener(type, listener) {
    if (documentListeners.get(type) === listener) documentListeners.delete(type);
  },
};
globalThis.window = {
  __SURVNG_BASE_PATH__: "/survng",
  location: { origin: "http://survng.test", pathname: "/survng/" },
  setTimeout(callback) {
    const id = nextTimer;
    nextTimer += 1;
    pendingTimers.set(id, callback);
    return id;
  },
  clearTimeout(id) {
    pendingTimers.delete(id);
  },
};
window.self = window;
window.top = window;

class FakeEventSource {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.closed = false;
    this.listeners = new Map();
    FakeEventSource.instances.push(this);
  }

  addEventListener(type, listener) {
    this.listeners.set(type, listener);
  }

  close() {
    this.closed = true;
  }

  emit(type, data, lastEventId = "") {
    this.listeners.get(type)?.({ data: JSON.stringify(data), lastEventId });
  }
}

globalThis.EventSource = FakeEventSource;

const { subscribeAppEvents } = await import("../src/shared/events.js");
const received = [];
const unsubscribe = subscribeAppEvents((event) => received.push(event));

assert.equal(FakeEventSource.instances.length, 1);
assert.equal(FakeEventSource.instances[0].url, "/survng/api/events/stream");
assert.ok(documentListeners.has("visibilitychange"));

const firstSource = FakeEventSource.instances[0];
firstSource.emit("connected", { instance: "abc" }, "abc:7");
assert.deepEqual(received.pop(), { type: "resync", data: {}, id: "abc:7" });
document.visibilityState = "hidden";
documentListeners.get("visibilitychange")();
assert.equal(firstSource.closed, true);

document.visibilityState = "visible";
documentListeners.get("visibilitychange")();
assert.equal(FakeEventSource.instances.length, 2);
assert.equal(
  FakeEventSource.instances[1].url,
  "/survng/api/events/stream?last_event_id=abc%3A7",
);

const resumedSource = FakeEventSource.instances[1];
resumedSource.emit("connected", { instance: "abc" }, "abc:7");
assert.deepEqual(received.pop(), { type: "resync", data: {}, id: "abc:7" });
// Native EventSource reconnects reuse the source object. A new server instance
// or a replay-history gap must still make incident readers refetch their view.
resumedSource.emit("connected", { instance: "def" }, "def:2");
assert.deepEqual(received.pop(), { type: "resync", data: {}, id: "def:2" });
resumedSource.emit("camera_state", { id: "gate", running: true }, "abc:8");
assert.deepEqual(received, [{
  type: "camera_state",
  data: { id: "gate", running: true },
  id: "abc:8",
}]);
resumedSource.emit("object_class_update", { incident_id: "incident-42" }, "abc:9");
assert.deepEqual(received.pop(), {
  type: "object_class_update", data: { incident_id: "incident-42" }, id: "abc:9",
});
resumedSource.emit("identity_update", { event_id: 42, person_id: 7 }, "abc:9");
assert.deepEqual(received.at(-1), {
  type: "identity_update",
  data: { event_id: 42, person_id: 7 },
  id: "abc:9",
});

unsubscribe();
assert.equal(documentListeners.has("visibilitychange"), false);
assert.equal(pendingTimers.size, 1);

document.visibilityState = "hidden";
const hiddenUnsubscribe = subscribeAppEvents(() => {});
assert.equal(pendingTimers.size, 0);
assert.equal(resumedSource.closed, true);
assert.equal(FakeEventSource.instances.length, 2);
document.visibilityState = "visible";
documentListeners.get("visibilitychange")();
assert.equal(FakeEventSource.instances.length, 3);
assert.equal(
  FakeEventSource.instances[2].url,
  "/survng/api/events/stream?last_event_id=abc%3A9",
);
hiddenUnsubscribe();
assert.equal(pendingTimers.size, 1);
pendingTimers.values().next().value();
assert.equal(FakeEventSource.instances[2].closed, true);

// Listeners may name the event types they read; the stream asks the server
// for their union, and any listener that reads everything widens it to all.
const runTimers = () => {
  const callbacks = [...pendingTimers.values()];
  pendingTimers.clear();
  callbacks.forEach((callback) => callback());
};
const sourceCount = () => FakeEventSource.instances.length;
const latest = () => FakeEventSource.instances.at(-1);
const incidentsOnly = subscribeAppEvents(() => {}, ["incident"]);
assert.match(latest().url, /types=incident$/);
const runtime = subscribeAppEvents(() => {}, ["camera_state", "cameras_state"]);
assert.match(latest().url, /types=camera_state%2Ccameras_state%2Cincident$/);
assert.equal(FakeEventSource.instances.at(-2).closed, true, "the narrower stream is replaced");
const filteredCount = sourceCount();
const everything = subscribeAppEvents(() => {});
assert.equal(sourceCount(), filteredCount + 1);
assert.doesNotMatch(latest().url, /types=/);
everything();
assert.equal(sourceCount(), filteredCount + 1, "narrowing waits for the page change to settle");
runTimers();
assert.match(latest().url, /types=camera_state%2Ccameras_state%2Cincident$/);
const settledCount = sourceCount();
// Same types after settling: no reconnect.
runtime();
const runtimeAgain = subscribeAppEvents(() => {}, ["cameras_state", "camera_state"]);
runTimers();
assert.equal(sourceCount(), settledCount);
runtimeAgain();
incidentsOnly();
runTimers();

console.log("application event stream tests passed");
