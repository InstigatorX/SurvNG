import { UNIFORM_LIVE_TILE_ASPECT } from "./liveWorkspace.mjs";

export function focusedLiveCameraId(cameras, storedCameraId) {
  const ids = (cameras || []).map((camera) => String(camera?.id || "")).filter(Boolean);
  const stored = String(storedCameraId || "");
  return ids.includes(stored) ? stored : ids[0] || "";
}

function fitAspect(width, height, aspect) {
  const fittedWidth = Math.min(width, height * aspect);
  const fittedHeight = fittedWidth / aspect;
  return {
    x: Math.max(0, (width - fittedWidth) / 2),
    y: Math.max(0, (height - fittedHeight) / 2),
    width: fittedWidth,
    height: fittedHeight,
  };
}

export function focusLiveMosaicLayout(cameras, width, height, storedCameraId, gap = 4, preferredAspect = UNIFORM_LIVE_TILE_ASPECT) {
  const items = [...(cameras || [])];
  const availableWidth = Number(width);
  const availableHeight = Number(height);
  const requestedGap = Number(gap);
  const requestedAspect = Number(preferredAspect);
  const gutter = Number.isFinite(requestedGap) ? Math.max(0, requestedGap) : 0;
  const primaryAspect = Number.isFinite(requestedAspect) && requestedAspect > 0 ? requestedAspect : UNIFORM_LIVE_TILE_ASPECT;
  if (!items.length || !Number.isFinite(availableWidth) || !Number.isFinite(availableHeight) || !(availableWidth > 0) || !(availableHeight > 0)) return [];

  const primaryId = focusedLiveCameraId(items, storedCameraId);
  if (items.length === 1) {
    return [{ camera: items[0], primary: true, ...fitAspect(availableWidth, availableHeight, primaryAspect) }];
  }

  const primary = items.find((camera) => String(camera.id) === primaryId);
  const supports = items.filter((camera) => String(camera.id) !== primaryId);
  const count = supports.length;
  const childAspect = UNIFORM_LIVE_TILE_ASPECT;
  let best = null;
  // Match the primary's height to a stack of child rows. Its width follows
  // its own aspect; remaining children can fill rows beneath the top band.
  // Bound the search for large installations while allowing long single rows.
  const maxRows = Math.min(count + 1, 16);
  const maxColumns = Math.min(count, 16);
  for (let primaryRows = 1; primaryRows <= maxRows; primaryRows += 1) {
    for (let sideColumns = 0; sideColumns <= maxColumns; sideColumns += 1) {
      const sideCount = Math.min(count, primaryRows * sideColumns);
      const belowCount = count - sideCount;
      for (let belowColumns = belowCount ? 1 : 0; belowColumns <= (belowCount ? Math.min(belowCount, maxColumns) : 0); belowColumns += 1) {
        const belowRows = belowCount ? Math.ceil(belowCount / belowColumns) : 0;
        const rows = primaryRows + belowRows;
        const topGapWidth = primaryAspect * (primaryRows - 1) * gutter + sideColumns * gutter;
        const topHeightLimit = (availableWidth - topGapWidth) / (primaryAspect * primaryRows + sideColumns * childAspect);
        const belowHeightLimit = belowCount ? (availableWidth - (belowColumns - 1) * gutter) / (belowColumns * childAspect) : Infinity;
        const cellHeight = Math.min(topHeightLimit, belowHeightLimit, (availableHeight - (rows - 1) * gutter) / rows);
        if (!(cellHeight > 0)) continue;
        const cellWidth = cellHeight * childAspect;
        const primaryHeight = primaryRows * cellHeight + (primaryRows - 1) * gutter;
        const primaryWidth = primaryHeight * primaryAspect;
        const primaryArea = primaryWidth * primaryHeight;
        const childArea = cellWidth * cellHeight;
        // A primary is worth roughly four child panes. Maximize the usable
        // size of both, so neither a tiny primary nor tiny children can win.
        const usableArea = Math.min(childArea, primaryArea / 4);
        const filledArea = primaryArea + count * childArea;
        if (!best || usableArea > best.usableArea + 0.001 || (Math.abs(usableArea - best.usableArea) <= 0.001 && filledArea > best.filledArea)) {
          best = { sideColumns, sideCount, belowColumns, belowCount, cellWidth, cellHeight, primaryWidth, primaryHeight, usableArea, filledArea,
            width: Math.max(primaryWidth + (sideColumns ? sideColumns * (cellWidth + gutter) : 0), belowColumns * (cellWidth + gutter) - (belowCount ? gutter : 0)),
            height: rows * cellHeight + (rows - 1) * gutter };
        }
      }
    }
  }
  if (!best) return [];
  const offsetX = Math.max(0, (availableWidth - best.width) / 2);
  const offsetY = Math.max(0, (availableHeight - best.height) / 2);
  return [
    { camera: primary, primary: true, x: offsetX, y: offsetY, width: best.primaryWidth, height: best.primaryHeight },
    ...supports.map((camera, index) => {
      const beside = index < best.sideCount;
      const localIndex = beside ? index : index - best.sideCount;
      const columns = beside ? best.sideColumns : best.belowColumns;
      return {
        camera, primary: false,
        x: offsetX + (beside ? best.primaryWidth + gutter : 0) + (localIndex % columns) * (best.cellWidth + gutter),
        y: offsetY + (beside ? 0 : best.primaryHeight + gutter) + Math.floor(localIndex / columns) * (best.cellHeight + gutter),
        width: best.cellWidth, height: best.cellHeight,
      };
    }),
  ];
}

// Supporting panes in the filled Focus layout may crop their video a little
// (they already use object-fit: cover around the camera's focal point) so
// that rows can stretch edge to edge. The bounds keep the crop of a 16:9
// stream within about 10% on either axis.
export const FOCUS_FILL_CHILD_ASPECT_MIN = 1.6;
export const FOCUS_FILL_CHILD_ASPECT_MAX = 2;
const FOCUS_FILL_MAX_BAND_ROWS = 16;
const FOCUS_FILL_MAX_SIDE_COLUMNS = 16;
const FOCUS_FILL_HEIGHT_STEPS = 40;
const EMPTY_BAND = { smallest: Infinity, total: 0 };

function clampPaneAspect(width, height) {
  const aspect = width / height;
  if (aspect > FOCUS_FILL_CHILD_ASPECT_MAX) return { width: height * FOCUS_FILL_CHILD_ASPECT_MAX, height };
  if (aspect < FOCUS_FILL_CHILD_ASPECT_MIN) return { width, height: width / FOCUS_FILL_CHILD_ASPECT_MIN };
  return { width, height };
}

// Split `count` panes over `rows` rows as evenly as possible (longer rows
// first) and size each row's panes to span `regionWidth`.
function justifiedBand(count, rows, regionWidth, regionHeight, gutter) {
  const rowHeight = (regionHeight - (rows - 1) * gutter) / rows;
  if (!(rowHeight > 0) || !(regionWidth > 0)) return null;
  const longRows = count % rows;
  const shortLength = Math.floor(count / rows);
  const bandRows = [];
  for (let row = 0; row < rows; row += 1) {
    const length = row < longRows ? shortLength + 1 : shortLength;
    const slotWidth = (regionWidth - (length - 1) * gutter) / length;
    if (!(slotWidth > 0)) return null;
    bandRows.push({ length, ...clampPaneAspect(slotWidth, rowHeight) });
  }
  return bandRows;
}

// Smallest and total pane area of a justified band, without building it.
// A band has at most two row lengths, so this stays constant-time.
function justifiedBandAreas(count, rows, regionWidth, regionHeight, gutter) {
  const rowHeight = (regionHeight - (rows - 1) * gutter) / rows;
  if (!(rowHeight > 0) || !(regionWidth > 0)) return null;
  const longRows = count % rows;
  const shortLength = Math.floor(count / rows);
  let smallest = Infinity;
  let total = 0;
  for (const [length, rowCount] of [[shortLength + 1, longRows], [shortLength, rows - longRows]]) {
    if (!rowCount || !length) continue;
    const slotWidth = (regionWidth - (length - 1) * gutter) / length;
    if (!(slotWidth > 0)) return null;
    const pane = clampPaneAspect(slotWidth, rowHeight);
    const area = pane.width * pane.height;
    smallest = Math.min(smallest, area);
    total += area * length * rowCount;
  }
  return { smallest, total };
}

function bandRowWidth(row, gutter) {
  return row.length * row.width + (row.length - 1) * gutter;
}

// Focus layout that fills the viewport: the primary keeps its own aspect
// and the full height of the top band; supporting panes fill the space
// beside it and full-width rows beneath it, each row justified edge to edge
// within the crop bounds above.
export function focusLiveFillLayout(cameras, width, height, storedCameraId, gap = 4, preferredAspect = UNIFORM_LIVE_TILE_ASPECT) {
  const items = [...(cameras || [])];
  const availableWidth = Number(width);
  const availableHeight = Number(height);
  const requestedGap = Number(gap);
  const requestedAspect = Number(preferredAspect);
  const gutter = Number.isFinite(requestedGap) ? Math.max(0, requestedGap) : 0;
  const primaryAspect = Number.isFinite(requestedAspect) && requestedAspect > 0 ? requestedAspect : UNIFORM_LIVE_TILE_ASPECT;
  if (!items.length || !Number.isFinite(availableWidth) || !Number.isFinite(availableHeight) || !(availableWidth > 0) || !(availableHeight > 0)) return [];

  const primaryId = focusedLiveCameraId(items, storedCameraId);
  if (items.length === 1) {
    return [{ camera: items[0], primary: true, ...fitAspect(availableWidth, availableHeight, primaryAspect) }];
  }
  const primary = items.find((camera) => String(camera.id) === primaryId);
  const supports = items.filter((camera) => String(camera.id) !== primaryId);
  const count = supports.length;

  const evaluate = (sideRows, sideCount, belowRows, bandHeight) => {
    const belowCount = count - sideCount;
    if (!(bandHeight > 0) || bandHeight > availableHeight) return null;
    const primaryWidth = bandHeight * primaryAspect;
    if (primaryWidth > availableWidth) return null;
    const sideAreas = sideCount ? justifiedBandAreas(sideCount, sideRows, availableWidth - primaryWidth - gutter, bandHeight, gutter) : EMPTY_BAND;
    const belowAreas = belowCount ? justifiedBandAreas(belowCount, belowRows, availableWidth, availableHeight - bandHeight - gutter, gutter) : EMPTY_BAND;
    if (!sideAreas || !belowAreas) return null;
    const primaryArea = primaryWidth * bandHeight;
    // As in the lattice layout, a primary is worth roughly four supporting
    // panes: maximize the smallest usable pane, then the area filled.
    const usable = Math.min(sideAreas.smallest, belowAreas.smallest, primaryArea / 4);
    return { bandHeight, primaryWidth, usable, filled: primaryArea + sideAreas.total + belowAreas.total };
  };
  const better = (candidate, best) => !best
    || candidate.usable > best.usable * (1 + 1e-3)
    || (candidate.usable >= best.usable * (1 - 1e-3) && candidate.filled > best.filled);

  const structures = [];
  for (let belowRows = 1; belowRows <= Math.min(count, FOCUS_FILL_MAX_BAND_ROWS); belowRows += 1) structures.push([0, 0, belowRows]);
  for (let sideRows = 1; sideRows <= Math.min(count, FOCUS_FILL_MAX_BAND_ROWS); sideRows += 1) {
    for (let sideColumns = 1; sideColumns <= FOCUS_FILL_MAX_SIDE_COLUMNS; sideColumns += 1) {
      const sideCount = Math.min(count, sideRows * sideColumns);
      const belowCount = count - sideCount;
      if (!belowCount) structures.push([sideRows, sideCount, 0]);
      for (let belowRows = 1; belowRows <= Math.min(belowCount, FOCUS_FILL_MAX_BAND_ROWS); belowRows += 1) structures.push([sideRows, sideCount, belowRows]);
      if (!belowCount) break;
    }
  }

  let best = null;
  let bestStructure = null;
  const step = availableHeight / FOCUS_FILL_HEIGHT_STEPS;
  for (const structure of structures) {
    for (let index = 1; index <= FOCUS_FILL_HEIGHT_STEPS; index += 1) {
      const candidate = evaluate(...structure, index * step);
      if (candidate && better(candidate, best)) {
        best = candidate;
        bestStructure = structure;
      }
    }
  }
  if (!best) return focusLiveMosaicLayout(items, availableWidth, availableHeight, storedCameraId, gap, preferredAspect);
  // Refine the winning band height between its neighbouring samples.
  const coarseHeight = best.bandHeight;
  for (let index = -FOCUS_FILL_HEIGHT_STEPS; index <= FOCUS_FILL_HEIGHT_STEPS; index += 1) {
    const candidate = evaluate(...bestStructure, coarseHeight + (index / FOCUS_FILL_HEIGHT_STEPS) * step);
    if (candidate && better(candidate, best)) best = candidate;
  }

  const [sideRows, sideCount, belowRows] = bestStructure;
  const { bandHeight, primaryWidth } = best;
  const side = sideCount ? justifiedBand(sideCount, sideRows, availableWidth - primaryWidth - gutter, bandHeight, gutter) : [];
  const below = count > sideCount ? justifiedBand(count - sideCount, belowRows, availableWidth, availableHeight - bandHeight - gutter, gutter) : [];
  const sideWidth = side.reduce((widest, row) => Math.max(widest, bandRowWidth(row, gutter)), 0);
  const groupWidth = primaryWidth + (side.length ? gutter + sideWidth : 0);
  const offsetX = Math.max(0, (availableWidth - groupWidth) / 2);
  // Rows whose panes reached the crop bound are packed together and the
  // whole mosaic is centred, so leftover space sits at the edges rather
  // than between rows.
  const packedHeight = (rows) => rows.reduce((total, row) => total + row.height, 0) + Math.max(0, rows.length - 1) * gutter;
  const contentHeight = bandHeight + (below.length ? gutter + packedHeight(below) : 0);
  const offsetY = Math.max(0, (availableHeight - contentHeight) / 2);
  const placements = [{ camera: primary, primary: true, x: offsetX, y: offsetY, width: primaryWidth, height: bandHeight }];
  let next = 0;
  const placeRows = (rows, left, regionWidth, top) => {
    let rowTop = top;
    for (const row of rows) {
      const rowLeft = left + (regionWidth - bandRowWidth(row, gutter)) / 2;
      for (let column = 0; column < row.length; column += 1) {
        placements.push({ camera: supports[next], primary: false, x: rowLeft + column * (row.width + gutter), y: rowTop, width: row.width, height: row.height });
        next += 1;
      }
      rowTop += row.height + gutter;
    }
  };
  placeRows(side, offsetX + primaryWidth + gutter, sideWidth, offsetY + (bandHeight - packedHeight(side)) / 2);
  placeRows(below, 0, availableWidth, offsetY + bandHeight + gutter);
  return placements;
}
