// The incident page's pictures: one large picture and every part's thumbnails.
// Pure, so selection and keyboard movement are tested without a browser.

/** Every picture of an incident, in page order (camera, part, then time). */
export function incidentPictures(body) {
  const out = [];
  for (const camera of body?.cameras || []) {
    for (const part of camera.parts || []) {
      for (const picture of part.pictures || []) out.push({ ...picture, camera: camera.camera, cameraName: camera.name });
    }
  }
  return out;
}

/** The picture shown large at first: the card's cover, else the first that is still kept, else the first. */
export function firstLargePicture(pictures, coverId) {
  return pictures.find((p) => p.id === coverId && p.available)
    || pictures.find((p) => p.available)
    || pictures[0]
    || null;
}

/** The picture ``step`` places from ``id`` (arrow keys), staying at the ends. */
export function stepPicture(pictures, id, step) {
  if (!pictures.length) return null;
  const index = Math.max(0, pictures.findIndex((p) => p.id === id));
  return pictures[Math.min(pictures.length - 1, Math.max(0, index + step))];
}

/** The picture's own aspect ratio as CSS (width / height); 4 / 3 when unknown. Never cropped. */
export function aspectRatio(picture) {
  const width = Number(picture?.width);
  const height = Number(picture?.height);
  return width > 0 && height > 0 ? `${width} / ${height}` : "4 / 3";
}
