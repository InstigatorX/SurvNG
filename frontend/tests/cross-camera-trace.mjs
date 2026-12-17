import assert from "node:assert/strict";
import { crossCameraTracePath } from "../src/crossCameraTrace.mjs";

assert.equal(
  crossCameraTracePath(42),
  "/api/incidents/by-event/42/cross-camera-trace",
);
assert.equal(
  crossCameraTracePath(42, { time_zone: "America/Los_Angeles", limit: 8 }),
  "/api/incidents/by-event/42/cross-camera-trace?time_zone=America%2FLos_Angeles&limit=8",
);
assert.equal(
  crossCameraTracePath(42, { object_label: "car", scene_object_id: "object-car", track_id: 0 }),
  "/api/incidents/by-event/42/cross-camera-trace?object_label=car&scene_object_id=object-car&track_id=0",
);

console.log("cross-camera-trace tests passed");
