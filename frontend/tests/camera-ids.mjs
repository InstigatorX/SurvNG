import assert from "node:assert/strict";
import { camerasWithGeneratedIds } from "../src/shared/cameras.js";

const ids = (cameras) => camerasWithGeneratedIds(cameras).map((camera) => camera.id);

// A renamed camera keeps its ID, so transition routes, recordings and
// incidents that refer to it stay valid when the configuration is saved.
assert.deepEqual(ids([{ id: "foyer", name: "Upstairs" }, { id: "downstairs", name: "Downstairs" }]), ["foyer", "downstairs"]);

// A camera without an ID gets one from its name, avoiding IDs already in use.
assert.deepEqual(ids([{ id: "garage", name: "Garage" }, { id: "", name: "Garage" }]), ["garage", "garage-2"]);

// A duplicated ID is replaced on the later camera only.
assert.deepEqual(ids([{ id: "porch", name: "Porch" }, { id: "porch", name: "Back Porch" }]), ["porch", "back-porch"]);

console.log("camera ID tests passed");
