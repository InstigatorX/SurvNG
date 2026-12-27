import assert from "node:assert/strict";

import { aspectRatio, firstLargePicture, incidentPictures, stepPicture } from "../src/incidentRecords/pictures.mjs";

const body = { cameras: [
  { camera: "drive", name: "Driveway", parts: [{ pictures: [
    { id: 1, role: "before", available: false, width: 896, height: 672 },
    { id: 2, role: "first", available: true, width: 896, height: 672 },
  ] }] },
  { camera: "door", name: "Front door", parts: [{ pictures: [{ id: 7, role: "first", available: true, width: 1280, height: 720 }] }] },
] };
const pictures = incidentPictures(body);
assert.deepEqual(pictures.map((p) => [p.id, p.cameraName]), [[1, "Driveway"], [2, "Driveway"], [7, "Front door"]]);
assert.equal(firstLargePicture(pictures, 7).id, 7);  // the card's cover
assert.equal(firstLargePicture(pictures, 1).id, 2);  // the cover is no longer kept: the first kept one
assert.equal(firstLargePicture(pictures, null).id, 2);
assert.equal(firstLargePicture([], 7), null);
assert.equal(stepPicture(pictures, 2, 1).id, 7);
assert.equal(stepPicture(pictures, 7, 1).id, 7);  // stays at the end
assert.equal(stepPicture(pictures, 1, -1).id, 1);
assert.equal(stepPicture([], 1, 1), null);
assert.equal(aspectRatio({ width: 896, height: 672 }), "896 / 672");  // the owner's 4:3 cameras, not 16:9
assert.equal(aspectRatio({}), "4 / 3");
console.log("review picture tests passed");
