import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { PriorityBadge } from "../incidents/PriorityBadge.jsx";
import { IncidentSpeechBadge, IncidentSpeechPanel } from "../incidents/IncidentSpeech.jsx";
import { IncidentScenePanel } from "../incidents/IncidentScenePanel.jsx";
import { IncidentAnalysisStatus } from "../incidents/IncidentAnalysisStatus.jsx";
import { useIncidentPlayback } from "../incidents/useIncidentPlayback.js";
import { incidentEpisodeMediaUrl } from "../incidentScene.mjs";
import { epochOf, formatSpan, isUncertainObject } from "../incidentStory.mjs";
import { IncidentRecordingPlayer, incidentRecordingBounds } from "../incidents/IncidentRecordingPlayer.jsx";
import { createPortal } from "react-dom";
import {
  Activity,
  Bike,
  Bot,
  BusFront,
  Camera,
  CarFront,
  Cat,
  CircleDot,
  Crop,
  Download,
  Dog,
  Gauge,
  Search,
  ListTree,
  Play,
  Radar,
  ScanFace,
  Siren,
  Truck,
  UserRound,
  X,
} from "lucide-react";
import { recordedIncidentWindow, trackingCoverageAt, containedFrameTransform, incidentTrackFramesAt, incidentReplayTracking, incidentTrackingSource, playbackEpochAt, tracksControlState, snapshotTrackOverview, storedObjectTracks, trackFrameAt, trackPathD } from "../objectTrackReplay.mjs";
import { liveActivityEventId, liveActivityIncidentHref } from "../liveWorkspace.mjs";
import { adjacentIncident, eventCoverEpoch, incidentArrowNavigationAllowed, incidentDetectionFrameSize, incidentImageRenderRect, incidentObjectFocusAspect, incidentObjectFocusCropRect, incidentObjectFocusMaxScale, incidentObjectFocusStyle, incidentObjectIconName, incidentProgressiveImageWidth, incidentTrackingFrameSize, incidentZoomLayout, incidentTriggerLabel, normalizeIncidentThumbnailObjectFocus, normalizeIncidentThumbnailObjectFocusZoom } from "../incidentNavigation.mjs";
import { appUrl, fetch } from "./api.js";
import { formatDateTime, formatHudDateTime, formatTimeOnly } from "./format.js";
import { useStoredState, useModalFocus } from "./hooks.js";
import { eventSnapshotUrl, eventThumbnailUrl, eventClipUrl } from "./mediaUrls.js";
import { RetryingImage } from "./RetryingImage.jsx";
import { FisheyeView } from "./FisheyeView.jsx";
import { useRuntimeState } from "./runtimeState.jsx";
import { AI_DETECTION_SAMPLE_MS, advanceDebugDetectionTracks, debugDetectionIou, updateDebugDetectionTracks } from "../debugDetectionTracks.mjs";
import { apiErrorDetail } from "./apiErrors.mjs";
import { incidentActivityText, isObjectIncident, kindHeadline, motionIncidentWithObjects } from "../incidentKind.mjs";

export function eventObjects(event) {
  return event.objects || [];
}

export function eventEpoch(event) {
  const explicit = Number(event?.created_epoch);
  if (Number.isFinite(explicit)) return explicit;
  const parsed = new Date(event?.created_at || 0).getTime() / 1000;
  return Number.isFinite(parsed) ? parsed : null;
}

export function incidentClipWindow(event, before, after) {
  const anchor = eventEpoch(event);
  if (event?.scene_clip_window && Number.isFinite(anchor)) {
    if (event.scene_clip_window.episode_id) return { before: 0, after: event.scene_clip_window.end - event.scene_clip_window.start };
    return { before: Math.max(0, anchor - event.scene_clip_window.start), after: Math.max(0, event.scene_clip_window.end - anchor) };
  }
  const recorded = recordedIncidentWindow(event, before, after);
  if (recorded && Number.isFinite(anchor)) return { before: Math.max(0, anchor - recorded.start), after: Math.max(0, recorded.end - anchor) };
  const children = event?.events || [];
  const childEpochs = children.map(eventEpoch).filter(Number.isFinite);
  const explicitStart = Number(event?.start_epoch);
  const explicitEnd = Number(event?.last_epoch);
  const start = Number.isFinite(explicitStart) ? explicitStart : childEpochs.length ? Math.min(...childEpochs) : anchor;
  const end = Number.isFinite(explicitEnd) ? explicitEnd : childEpochs.length ? Math.max(...childEpochs) : anchor;
  return {
    before: Math.max(0, before + (Number.isFinite(anchor) && Number.isFinite(start) ? anchor - start : 0)),
    after: Math.max(0, after + (Number.isFinite(anchor) && Number.isFinite(end) ? end - anchor : 0)),
  };
}

export function incidentLabels(incident) {
  const labels = Array.isArray(incident.scene_objects)
    ? incident.scene_objects.map((object) => object.label)
    : Array.isArray(incident.labels)
    ? incident.labels
    : eventObjects(incident).map((object) => object.label).filter(Boolean);
  return Array.from(new Set(labels.filter(Boolean)));
}

export function IncidentObjectIcon({ label, size = 14 }) {
  const icons = {
    person: UserRound,
    face: ScanFace,
    car: CarFront,
    truck: Truck,
    bus: BusFront,
    bike: Bike,
    cat: Cat,
    dog: Dog,
    mower: Bot,
    object: CircleDot,
  };
  const Icon = icons[incidentObjectIconName(label)] || CircleDot;
  return <Icon size={size} strokeWidth={2.2} aria-hidden="true" />;
}

// `incident` is given for an incident's own badges: a motion incident that saw
// objects leads with a Motion badge, then the objects it saw.
export function IncidentObjectBadges({ labels, incident = null }) {
  if (!labels.length) {
    return <span className="pill quiet object-icon-pill" aria-label="Motion only" title="Motion only"><Radar size={14} strokeWidth={2.2} aria-hidden="true" /></span>;
  }
  const motion = motionIncidentWithObjects(incident, labels);
  return <>
    {motion ? <span className="pill quiet object-icon-pill" aria-label="Motion incident" title="Motion incident"><Radar size={14} strokeWidth={2.2} aria-hidden="true" /></span> : null}
    {labels.slice(0, motion ? 2 : 3).map((label) => (
      <span className="pill object-icon-pill" key={label} aria-label={label} title={label}>
        <IncidentObjectIcon label={label} />
      </span>
    ))}
  </>;
}

export function IncidentSourceDot({ trigger, className = "", onClick = null, ariaLabel = "", title = "" }) {
  const normalized = String(trigger || "Camera").toUpperCase();
  const source = normalized === "EMA" ? "EMA" : normalized === "SPEECH" ? "Speech" : normalized === "DOORBELL" ? "Doorbell" : "Camera";
  const classes = `incident-source-dot source-${source.toLowerCase()} ${className}`.trim();
  const label = ariaLabel || `${source} trigger`;
  if (onClick) {
    return <button type="button" className={classes} onClick={onClick} aria-label={label} title={title || label}><span className="sr-only">{source}</span></button>;
  }
  return <span className={classes} role="img" aria-label={label} title={title || label} />;
}

export function hasDetectedObjects(event) {
  if (typeof event.has_objects === "boolean") return event.has_objects;
  return eventObjects(event).some((object) => object.label) || incidentLabels(event).length > 0;
}

export function incidentZones(incident) {
  const zones = Array.isArray(incident.zones)
    ? incident.zones
    : eventObjects(incident).flatMap((object) => object.zones || []);
  return Array.from(new Set(zones.filter(Boolean)));
}


export function visualSearchObjects(event) {
  return eventObjects(event).filter((object) => (
    object?.label
    && String(object.label).trim()
    && object.snapshot_visible !== false
  ));
}

export function objectBoxes(event) {
  return visualSearchObjects(event)
    .map((object, objectIndex) => ({ object, objectIndex, box: object?.box }))
    .filter(({ box }) => box && [box.x1, box.y1, box.x2, box.y2].every((value) => Number.isFinite(Number(value))))
    .map(({ object, objectIndex, box }) => ({
      objectIndex,
      uncertain: object.certainty === "uncertain" || object.certainty === "possible",
      trackId: Number.isInteger(Number(object.track_id)) ? Number(object.track_id) : null,
      label: object.label,
      confidence: object.confidence,
      depthMeters: Number(object?.depth_stats?.median_m),
      maskPolygon: Array.isArray(object.mask_polygon)
        ? object.mask_polygon.filter((point) => Array.isArray(point) && point.length >= 2).map((point) => [Number(point[0]), Number(point[1])])
        : [],
      x1: Number(box.x1),
      y1: Number(box.y1),
      x2: Number(box.x2),
      y2: Number(box.y2),
    }))
    .filter((box) => box.x2 > box.x1 && box.y2 > box.y1);
}

// Enabled zones with enough points to draw.
export function drawableZones(zones) {
  return (Array.isArray(zones) ? zones : []).filter((zone) => zone?.enabled !== false && (zone.points || []).length >= 3);
}

// A camera's zones over a picture. Zone points are fractions of the image,
// which is drawn at ``image`` (x, y, width, height) inside a frame of
// ``frameWidth`` by ``frameHeight``.
export function ZoneLayer({ zones, frameWidth, frameHeight, image = { x: 0, y: 0, width: frameWidth, height: frameHeight } }) {
  return <svg className="snapshot-zone-layer" viewBox={`0 0 ${frameWidth} ${frameHeight}`} preserveAspectRatio="none" aria-hidden="true">
    {drawableZones(zones).map((zone) => {
      const points = zone.points.map((point) => `${image.x + Number(point.x) * image.width},${image.y + Number(point.y) * image.height}`).join(" ");
      const color = zone.color || (zone.behavior === "ignore" ? "#f59e0b" : "#22c55e");
      const anchor = zone.points[0];
      return <g key={zone.name}>
        <polygon points={points} fill={`${color}33`} stroke={color} strokeWidth="2" vectorEffect="non-scaling-stroke" />
        <text x={image.x + Number(anchor.x) * image.width} y={image.y + Number(anchor.y) * image.height} fill="#fff" fontSize="12" fontWeight="700">{zone.name}</text>
      </g>;
    })}
  </svg>;
}

export function SnapshotImage({ event, alt, iconSize = 24, className = "", layerStyle = null, zoom = null, allowObjectFocus = true, objectFocusMode = null, objectFocusZoom = 1, objectFocusAspect = { width: 16, height: 9 }, objectFocusControls = true, showAnnotations = true, showTracking = false, thumbnail = false, thumbnailWidth = null, progressive = false, fullResolution = false, highQualityZoom = false, zones = null, zonesVisible = false, selectedObjectIndex = null, onSelectObject = null, onRequestFullResolution, onImageSize, children }) {
  const boxes = objectBoxes(event);
  const tracks = showTracking ? snapshotTrackOverview(event, eventCoverEpoch(event)) : [];
  const boxCoordinateSize = incidentDetectionFrameSize(event);
  const trackCoordinateSize = incidentTrackingFrameSize(event);
  const coordinateSize = showTracking ? trackCoordinateSize : boxCoordinateSize;
  const progressiveImageKey = `${event?.representative_event_id || event?.id || "none"}:${event?.snapshot_path || "none"}:${event?.snapshot_url || "stored"}`;
  const focusMode = normalizeIncidentThumbnailObjectFocus(
    objectFocusMode ?? (allowObjectFocus ? "button" : "off"),
  );
  const focusZoom = normalizeIncidentThumbnailObjectFocusZoom(objectFocusZoom);
  const frameRef = useRef(null);
  const [imageSize, setImageSize] = useState(() => coordinateSize);
  const [loadedImageKey, setLoadedImageKey] = useState("");
  const [frameSize, setFrameSize] = useState(null);
  const [objectFocused, setObjectFocused] = useState(focusMode === "auto");
  const zoneShapes = drawableZones(zones);
  const [progressiveState, setProgressiveState] = useState({ key: "", base: false, intermediate: false, full: false });
  const progressiveReady = progressiveState.key === progressiveImageKey ? progressiveState : { base: false, intermediate: false, full: false };
  const devicePixelRatio = Math.max(1, Math.min(4, Number(window.devicePixelRatio) || 1));
  const displayPixelWidth = (frameSize?.width || 0) * devicePixelRatio;
  const progressiveWidth = incidentProgressiveImageWidth(frameSize?.width, devicePixelRatio);
  const progressiveQuality = progressiveWidth > 1280 ? 90 : 86;
  const shouldLoadFullResolution = fullResolution || highQualityZoom || displayPixelWidth > 2560;
  const zoomLayout = useMemo(() => incidentZoomLayout(frameSize, zoom), [frameSize, zoom?.scale, zoom?.x, zoom?.y]);
  const renderingFrameSize = zoomLayout
    ? { width: zoomLayout.width, height: zoomLayout.height }
    : frameSize;
  const hasFocusableObjects = focusMode !== "off" && boxes.length > 0;
  const preferFocused = focusMode === "auto" || (focusMode === "button" && !objectFocusControls);
  const useServerObjectCrop = Boolean(thumbnail && hasFocusableObjects && (objectFocused || preferFocused));
  const renderedImage = useMemo(() => {
    // The server has already framed focused snapshots. Keep the whole crop
    // visible (especially in tall Mosaic cells) and map overlays to it.
    return incidentImageRenderRect(
      renderingFrameSize,
      imageSize,
      "contain",
    );
  }, [imageSize, renderingFrameSize?.height, renderingFrameSize?.width]);
  const canFocus = hasFocusableObjects && (useServerObjectCrop || renderedImage);
  const showFocusButton = canFocus && objectFocusControls;
  // Crop from the full snapshot on the server, then encode near display size.
  // Phones cap density at 2x and use the card thumbnail quality: a 3x, q90
  // crop is several times larger than the plain card image for little gain.
  const phoneThumbnail = typeof window !== "undefined" && window.matchMedia?.("(max-width: 760px)").matches;
  // A caller that knows the tile's size names a listed width: it is known before
  // the tile is measured, so the crop is requested once, and nearby sizes share it.
  const focusThumbnailWidth = thumbnailWidth
    || Math.max(320, Math.min(1280, Math.ceil((frameSize?.width || 160) * (phoneThumbnail ? Math.min(2, devicePixelRatio) : devicePixelRatio))));
  const focusThumbnailQuality = phoneThumbnail ? 82 : 90;
  const focusAspect = incidentObjectFocusAspect(objectFocusAspect, useServerObjectCrop);
  const thumbnailSrc = useServerObjectCrop
    ? eventThumbnailUrl(event, focusThumbnailWidth, focusThumbnailQuality, {
      objectFocus: true,
      zoom: focusZoom,
      aspectWidth: focusAspect?.width,
      aspectHeight: focusAspect?.height,
      // Saved scene images have no event-side crop; name the boxes' extent.
      focusBox: boxes.length ? {
        x1: Math.min(...boxes.map((box) => box.x1)),
        y1: Math.min(...boxes.map((box) => box.y1)),
        x2: Math.max(...boxes.map((box) => box.x2)),
        y2: Math.max(...boxes.map((box) => box.y2)),
      } : null,
    })
    : eventThumbnailUrl(event, thumbnailWidth || undefined);
  const focusImageKey = `${progressiveImageKey}:object-focus:${focusThumbnailWidth}:${focusZoom}:${focusAspect?.width || 0}x${focusAspect?.height || 0}`;
  const imageReady = loadedImageKey === progressiveImageKey
    || (useServerObjectCrop && loadedImageKey === focusImageKey);
  const focusCrop = useMemo(() => {
    if (!useServerObjectCrop) return null;
    const sourceWidth = boxCoordinateSize?.width || imageSize?.width;
    const sourceHeight = boxCoordinateSize?.height || imageSize?.height;
    return incidentObjectFocusCropRect(
      sourceWidth,
      sourceHeight,
      boxes,
      focusZoom,
      focusAspect?.width,
      focusAspect?.height,
    );
  }, [boxCoordinateSize?.height, boxCoordinateSize?.width, boxes, focusAspect?.height, focusAspect?.width, focusZoom, imageSize?.height, imageSize?.width, useServerObjectCrop]);

  useLayoutEffect(() => {
    setObjectFocused(preferFocused && boxes.length > 0);
    setImageSize(coordinateSize);
  }, [progressiveImageKey, preferFocused, boxes.length]);

  useLayoutEffect(() => {
    const frame = frameRef.current;
    if (!frame) return undefined;
    function updateFrameSize() {
      const rect = frame.getBoundingClientRect();
      if (rect.width && rect.height) setFrameSize({ width: rect.width, height: rect.height });
    }
    updateFrameSize();
    const observer = new ResizeObserver(updateFrameSize);
    observer.observe(frame);
    return () => observer.disconnect();
  }, []);

  useLayoutEffect(() => {
    if (!coordinateSize || imageReady) return;
    setImageSize(coordinateSize);
  }, [coordinateSize?.height, coordinateSize?.width, imageReady]);

  function recordImageLoad(image, imageKey = progressiveImageKey) {
    if (image.naturalWidth && image.naturalHeight) {
      const size = { width: image.naturalWidth, height: image.naturalHeight };
      setImageSize(size);
      setLoadedImageKey(imageKey);
      onImageSize?.(size);
    }
  }

  function onImageLoad(loadEvent, imageKey = progressiveImageKey) {
    recordImageLoad(loadEvent.currentTarget, imageKey);
  }

  function markProgressiveReady(stage, loadEvent) {
    const image = loadEvent.currentTarget;
    if (!image.isConnected) return;
    recordImageLoad(image, progressiveImageKey);
    setProgressiveState((current) => ({
      ...(current.key === progressiveImageKey ? current : { key: progressiveImageKey, base: false, intermediate: false, full: false }),
      key: progressiveImageKey,
      [stage]: true,
    }));
  }

  const renderedBoxes = useMemo(() => {
    if (!renderedImage || !frameSize) return [];
    if (useServerObjectCrop && focusCrop) {
      const scaleX = renderedImage.width / focusCrop.width;
      const scaleY = renderedImage.height / focusCrop.height;
      return boxes.map((box) => ({
        ...box,
        left: renderedImage.x + (box.x1 - focusCrop.x1) * scaleX,
        top: renderedImage.y + (box.y1 - focusCrop.y1) * scaleY,
        width: (box.x2 - box.x1) * scaleX,
        height: (box.y2 - box.y1) * scaleY,
        maskPoints: box.maskPolygon
          .map(([x, y]) => `${renderedImage.x + (x - focusCrop.x1) * scaleX},${renderedImage.y + (y - focusCrop.y1) * scaleY}`)
          .join(" "),
      })).filter((box) => box.width > 0 && box.height > 0);
    }
    const sourceWidth = boxCoordinateSize?.width || imageSize?.width;
    const sourceHeight = boxCoordinateSize?.height || imageSize?.height;
    if (!sourceWidth || !sourceHeight) return [];
    const scaleX = renderedImage.width / sourceWidth;
    const scaleY = renderedImage.height / sourceHeight;
    return boxes.map((box) => ({
      ...box,
      left: renderedImage.x + box.x1 * scaleX,
      top: renderedImage.y + box.y1 * scaleY,
      width: (box.x2 - box.x1) * scaleX,
      height: (box.y2 - box.y1) * scaleY,
      maskPoints: box.maskPolygon.map(([x, y]) => `${renderedImage.x + x * scaleX},${renderedImage.y + y * scaleY}`).join(" "),
    })).filter((box) => box.width > 0 && box.height > 0);
  }, [boxes, boxCoordinateSize?.height, boxCoordinateSize?.width, focusCrop, frameSize, imageSize, renderedImage, useServerObjectCrop]);

  const renderedTracks = useMemo(() => {
    if (!renderedImage || !frameSize) return [];
    const sourceWidth = trackCoordinateSize?.width || imageSize?.width;
    const sourceHeight = trackCoordinateSize?.height || imageSize?.height;
    if (!sourceWidth || !sourceHeight) return [];
    const scaleX = renderedImage.width / sourceWidth;
    const scaleY = renderedImage.height / sourceHeight;
    return tracks.map((track) => ({
      ...track,
      left: track.snapshotBox ? renderedImage.x + track.snapshotBox[0] * scaleX : null,
      top: track.snapshotBox ? renderedImage.y + track.snapshotBox[1] * scaleY : null,
      width: track.snapshotBox ? (track.snapshotBox[2] - track.snapshotBox[0]) * scaleX : null,
      height: track.snapshotBox ? (track.snapshotBox[3] - track.snapshotBox[1]) * scaleY : null,
      paths: track.paths.map((path) => path.map(([x, y]) => [renderedImage.x + x * scaleX, renderedImage.y + y * scaleY])),
    }));
  }, [frameSize, imageSize, renderedImage, trackCoordinateSize?.height, trackCoordinateSize?.width, tracks]);

  const focusMaxScale = useMemo(
    () => incidentObjectFocusMaxScale(imageSize?.width, renderedImage?.width, devicePixelRatio),
    [devicePixelRatio, imageSize?.width, renderedImage?.width],
  );
  // Compact thumbs use server crop; expanded/manual viewers still CSS-zoom a full-frame raster.
  const focusStyle = useMemo(
    () => (!useServerObjectCrop && canFocus ? incidentObjectFocusStyle(frameSize, renderedBoxes, focusZoom, focusMaxScale) : null),
    [canFocus, focusMaxScale, focusZoom, frameSize, renderedBoxes, useServerObjectCrop],
  );

  const zoomLayerStyle = zoomLayout ? {
    inset: "auto",
    left: `${zoomLayout.left}px`,
    top: `${zoomLayout.top}px`,
    width: `${zoomLayout.width}px`,
    height: `${zoomLayout.height}px`,
  } : null;
  const activeLayerStyle = objectFocused && focusStyle ? focusStyle : zoomLayerStyle || layerStyle;
  const aspect = !useServerObjectCrop && imageSize ? `${imageSize.width} / ${imageSize.height}` : undefined;
  const prefersHighQualityRaster = highQualityZoom || (objectFocused && !useServerObjectCrop);
  const isTransforming = Boolean(activeLayerStyle?.transform);

  return (
    <div ref={frameRef} className={`snapshot-frame ${objectFocused ? "object-focused" : ""} ${useServerObjectCrop ? "object-focus-crop" : ""} ${prefersHighQualityRaster ? "high-quality-zoom" : ""} ${isTransforming ? "is-transforming" : ""} ${className}`} style={aspect ? { "--snapshot-aspect": aspect } : undefined}>
      <div className="snapshot-layer" style={activeLayerStyle || undefined}>
        {event?.snapshot_path && eventSnapshotUrl(event) ? (
          progressive && !useServerObjectCrop ? (
            <div className={`snapshot-progressive-stack ${progressiveReady.full ? "full-resolution-ready" : ""}`}>
              <RetryingImage
                key={`${progressiveImageKey}-base`}
                className="snapshot-progressive-base"
                src={eventThumbnailUrl(event)}
                alt={alt}
                decoding="async"
                onLoad={(loadEvent) => markProgressiveReady("base", loadEvent)}
              />
              {progressiveReady.base ? (
                <img
                  key={`${progressiveImageKey}-intermediate`}
                  className={`snapshot-progressive-image snapshot-intermediate-image ${progressiveReady.intermediate ? "ready" : ""}`}
                  src={eventThumbnailUrl(event, progressiveWidth, progressiveQuality)}
                  alt=""
                  aria-hidden="true"
                  decoding="async"
                  onLoad={(loadEvent) => markProgressiveReady("intermediate", loadEvent)}
                />
              ) : null}
              {shouldLoadFullResolution ? (
                <img
                  key={`${progressiveImageKey}-full`}
                  className={`snapshot-progressive-image snapshot-full-resolution-image ${progressiveReady.full ? "ready" : ""}`}
                  src={eventSnapshotUrl(event)}
                  alt=""
                  aria-hidden="true"
                  decoding="sync"
                  fetchPriority="high"
                  onLoad={(loadEvent) => markProgressiveReady("full", loadEvent)}
                />
              ) : null}
            </div>
          ) : <RetryingImage key={thumbnail && useServerObjectCrop ? focusImageKey : progressiveImageKey} className={thumbnail ? "snapshot-thumbnail-image" : "snapshot-original-image"} src={thumbnail ? thumbnailSrc : eventSnapshotUrl(event)} alt={alt} loading={thumbnail ? "lazy" : undefined} decoding="async" onLoad={(loadEvent) => onImageLoad(loadEvent, thumbnail && useServerObjectCrop ? focusImageKey : progressiveImageKey)} />
        ) : <div className="empty-thumb"><Camera size={iconSize} /></div>}
        {imageReady && showAnnotations && (!showTracking || !renderedTracks.length) && renderedBoxes.length ? (
          <div className={`object-box-layer${onSelectObject ? " interactive" : ""}`} aria-hidden={onSelectObject ? undefined : "true"}>
            <svg className="object-mask-layer" viewBox={`0 0 ${frameSize.width} ${frameSize.height}`} preserveAspectRatio="none">
              {renderedBoxes.filter((box) => box.maskPoints).map((box, index) => (
                <polygon key={`mask-${box.label}-${index}`} points={box.maskPoints} />
              ))}
            </svg>
            {renderedBoxes.map((box, index) => {
              const selected = selectedObjectIndex != null && selectedObjectIndex !== ""
                && Number(selectedObjectIndex) === Number(box.objectIndex);
              const distanceLabel = Number.isFinite(box.depthMeters) ? ` ~${box.depthMeters.toFixed(1)}m` : "";
              const label = `${box.label}${box.confidence ? ` ${(box.confidence * 100).toFixed(0)}%` : ""}${distanceLabel}`;
              if (onSelectObject) {
                return (
                  <button
                    type="button"
                    className={`object-box selectable${selected ? " selected" : ""}${box.uncertain ? " uncertain" : ""}`}
                    key={`${box.label}-${box.objectIndex}-${box.x1}-${box.y1}`}
                    style={{ left: `${box.left}px`, top: `${box.top}px`, width: `${box.width}px`, height: `${box.height}px` }}
                    onClick={(clickEvent) => {
                      clickEvent.stopPropagation();
                      onSelectObject({
                        objectIndex: box.objectIndex,
                        trackId: box.trackId,
                        label: box.label,
                      });
                    }}
                    aria-pressed={selected}
                    title={`Find similar: ${box.label}`}
                    aria-label={`Find similar incidents for ${box.label}`}
                  >
                    <strong>{label}</strong>
                  </button>
                );
              }
              return (
                <span
                  className={`object-box${box.uncertain ? " uncertain" : ""}`}
                  key={`${box.label}-${index}-${box.x1}-${box.y1}`}
                  style={{ left: `${box.left}px`, top: `${box.top}px`, width: `${box.width}px`, height: `${box.height}px` }}
                >
                  <strong>{label}</strong>
                </span>
              );
            })}
          </div>
        ) : null}
        {imageReady && showTracking && renderedTracks.length ? (
          <div className="object-track-layer" aria-hidden="true">
            <small className="object-track-overview-note">Full incident paths · boxes at snapshot time</small>
            <svg viewBox={`0 0 ${frameSize.width} ${frameSize.height}`} preserveAspectRatio="none" aria-hidden="true">
              {renderedTracks.map((track) => (
                <g className={`object-track-color-${Math.abs(track.trackId) % 6}`} key={`trail-${track.trackId}`}>
                  {track.paths.map((path, index) => (
                    <React.Fragment key={index}>
                      {path.length > 1 ? <path className="object-track-trail" d={trackPathD(path)} vectorEffect="non-scaling-stroke" /> : null}
                      {path.length ? <circle className="object-track-end" cx={path.at(-1)[0]} cy={path.at(-1)[1]} r="3" vectorEffect="non-scaling-stroke" /> : null}
                    </React.Fragment>
                  ))}
                </g>
              ))}
            </svg>
            {renderedTracks.filter((track) => track.snapshotBox).map((track) => (
              <span
                className={`object-track-box object-track-color-${Math.abs(track.trackId) % 6}`}
                key={`track-${track.trackId}`}
                style={{ left: `${track.left}px`, top: `${track.top}px`, width: `${track.width}px`, height: `${track.height}px` }}
              >
                <strong>#{track.display_id ?? track.trackId} {track.label}</strong>
              </span>
            ))}
          </div>
        ) : null}
        {imageReady && zonesVisible && renderedImage && renderingFrameSize && zoneShapes.length ? (
          <ZoneLayer zones={zoneShapes} frameWidth={renderingFrameSize.width} frameHeight={renderingFrameSize.height} image={renderedImage} />
        ) : null}
      </div>
      {showFocusButton ? (
        <button
          type="button"
          className={`snapshot-focus-button ${objectFocused ? "active" : ""}`}
          onClick={(event) => {
            event.stopPropagation();
            if (!objectFocused) onRequestFullResolution?.();
            setObjectFocused((focused) => !focused);
          }}
          title={objectFocused ? "Show full snapshot" : "Focus detected objects"}
          aria-label={objectFocused ? "Show full snapshot" : "Focus detected objects"}
        >
          <Crop size={14} />
        </button>
      ) : null}
      {children}
    </div>
  );
}

export function StoredTrackVideoOverlay({ videoRef, tracks, coordinateSize, windowStartEpoch, mediaStartTime, mediaKey, sampleFps, lostTimeoutSeconds, tracking = null }) {
  const layerRef = useRef(null);
  const [playbackEpoch, setPlaybackEpoch] = useState(null);
  const [layerSize, setLayerSize] = useState(null);

  useEffect(() => {
    const layer = layerRef.current;
    if (!layer) return undefined;
    function updateLayerSize() {
      const rect = layer.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) setLayerSize({ width: rect.width, height: rect.height });
    }
    updateLayerSize();
    const observer = new ResizeObserver(updateLayerSize);
    observer.observe(layer);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !Number.isFinite(windowStartEpoch) || !Number.isFinite(mediaStartTime)) return undefined;
    let timer = null;
    let stopped = false;

    function update() {
      const epoch = playbackEpochAt(windowStartEpoch, video.currentTime, mediaStartTime);
      if (epoch !== null) setPlaybackEpoch(epoch);
    }

    function schedule() {
      if (stopped) return;
      update();
      if (!video.paused && !video.ended) timer = window.setTimeout(schedule, 100);
    }

    function onPlaying() {
      if (timer !== null) window.clearTimeout(timer);
      schedule();
    }

    function onSeeked() {
      update();
    }

    video.addEventListener("playing", onPlaying);
    video.addEventListener("seeked", onSeeked);
    video.addEventListener("timeupdate", update);
    if (!video.paused) onPlaying();
    return () => {
      stopped = true;
      if (timer !== null) window.clearTimeout(timer);
      video.removeEventListener("playing", onPlaying);
      video.removeEventListener("seeked", onSeeked);
      video.removeEventListener("timeupdate", update);
    };
  }, [videoRef, windowStartEpoch, mediaStartTime, mediaKey]);

  const visibleTracks = useMemo(() => {
    if (!Number.isFinite(playbackEpoch)) return [];
    const holdSeconds = Math.max(0.5, Number(lostTimeoutSeconds) || 3);
    return incidentTrackFramesAt(tracks, playbackEpoch, { holdSeconds, sampleFps, observationsOnly: true })
      .map((track) => trackingCoverageAt(tracking, playbackEpoch) ? { ...track, box: null } : track);
  }, [lostTimeoutSeconds, playbackEpoch, sampleFps, tracks, tracking]);

  const secondsUntilTracking = useMemo(() => {
    if (!Number.isFinite(playbackEpoch) || visibleTracks.some((track) => track.box)) return null;
    const nextEpoch = tracks
      .flatMap((track) => track.boxHistory.length ? [track.boxHistory[0][0]] : [])
      .filter((epoch) => epoch > playbackEpoch)
      .sort((left, right) => left - right)[0];
    return Number.isFinite(nextEpoch) ? Math.max(1, Math.ceil(nextEpoch - playbackEpoch)) : null;
  }, [playbackEpoch, tracks, visibleTracks]);

  const coordinateTransform = useMemo(
    () => containedFrameTransform(layerSize, coordinateSize),
    [coordinateSize?.height, coordinateSize?.width, layerSize],
  );
  const renderedTracks = useMemo(() => {
    if (!coordinateTransform) return [];
    const { x, y, scale } = coordinateTransform;
    return visibleTracks.map((track) => ({
      ...track,
      renderedBox: track.box ? [
        x + track.box[0] * scale,
        y + track.box[1] * scale,
        x + track.box[2] * scale,
        y + track.box[3] * scale,
      ] : null,
      renderedPaths: track.paths.map((path) => path.map(([pathX, pathY]) => [x + pathX * scale, y + pathY * scale])),
    }));
  }, [coordinateTransform, visibleTracks]);

  const coverageNotice = trackingCoverageAt(tracking, playbackEpoch);
  if (!coordinateSize?.width || !coordinateSize?.height) return null;
  return (
    <div ref={layerRef} className="object-track-video-layer" aria-hidden="true">
      {layerSize ? <svg viewBox={`0 0 ${layerSize.width} ${layerSize.height}`} preserveAspectRatio="none" aria-hidden="true">
        {renderedTracks.map((track) => (
          <g className={`object-track-color-${Math.abs(track.trackId) % 6} ${track.recovery ? "reid-recovered" : ""} ${track.estimated ? "track-estimated" : ""}`} key={`video-path-${track.trackId}`}>
            {track.renderedPaths.map((path, index) => path.length > 1
              ? <path key={index} className="object-track-trail" d={trackPathD(path)} vectorEffect="non-scaling-stroke" />
              : path.length ? <circle key={index} className="object-track-end" cx={path[0][0]} cy={path[0][1]} r="3" /> : null)}
            {track.renderedBox ? <rect className="object-track-video-box" x={track.renderedBox[0]} y={track.renderedBox[1]} width={track.renderedBox[2] - track.renderedBox[0]} height={track.renderedBox[3] - track.renderedBox[1]} vectorEffect="non-scaling-stroke" /> : null}
          </g>
        ))}
      </svg> : null}
      {renderedTracks.filter((track) => track.renderedBox).map((track) => (
        <span
          className={`object-track-video-label object-track-color-${Math.abs(track.trackId) % 6} ${track.recovery ? "reid-recovered" : ""} ${track.estimated ? "track-estimated" : ""}`}
          key={`video-label-${track.trackId}`}
          style={{ left: `${track.renderedBox[0]}px`, top: `${track.renderedBox[1]}px` }}
        >
          #{track.display_id ?? track.trackId} {track.label}{track.estimated ? " · estimated" : ""}{track.recovery ? ` · ReID ${Math.round(track.recovery.similarity * 100)}%` : ""}
        </span>
      ))}
      {coverageNotice ? <span className="object-track-video-waiting">{coverageNotice}</span>
        : secondsUntilTracking ? <span className="object-track-video-waiting">First tracked object in {secondsUntilTracking}s</span> : null}
    </div>
  );
}


function liveActivityLabel(incident) {
  if (incident.ai_title) return incident.ai_title;
  const labels = incidentLabels(incident).filter((label) => label !== "face");
  if (!labels.length) return incident.speech ? "Speech" : isObjectIncident(incident, incident.has_objects) ? "Activity" : "Motion only";
  const names = labels.slice(0, 2).map((label) => {
    const sightings = incident.scene_objects?.filter((object) => object.label === label);
    const possible = sightings?.length && sightings.every(isUncertainObject);
    return `${possible ? "possible " : ""}${label.replaceAll("_", " ")}`;
  });
  return kindHeadline(incident, names.join(" and ") + (labels.length > names.length ? ` +${labels.length - names.length}` : ""));
}

export function IncidentListItem({ incident, cameraName, timeZone, selected, thumbnailAnnotations, thumbnailObjectFocus = "off", thumbnailObjectFocusZoom = 1, onSelect, onOpenOverlay, livePreview = false, hud = false, thumbnailWidth = null, reviewed = null, reviewDisabled = false, onReviewChange = null, onExplainPriority = null, hudBadges = null, hudBadgesLabel = "" }) {
  const labels = incidentLabels(incident);
  const trigger = incidentTriggerLabel(incident);
  const eventId = liveActivityEventId(incident);
  const time = incident.start_at || incident.created_at;
  const fullTime = formatDateTime(time, timeZone);
  const activityLabel = incidentActivityText(incident, labels);
  return (
    <article className={`live-activity-item${livePreview ? " live-preview-row" : ""}${hud ? " with-hud" : ""}${hud && reviewed ? " is-reviewed" : ""}${selected ? " selected" : ""}`} aria-current={selected ? "true" : undefined}>
      <button type="button" className="live-activity-select" onClick={() => onSelect(incident)} aria-label={livePreview
        ? `Preview ${liveActivityLabel(incident)} in ${cameraName} at ${fullTime}` : `Open ${cameraName} activity at ${fullTime}${hudBadgesLabel ? `, ${hudBadgesLabel}` : ""}`}>
        <span className="live-activity-thumb"><SnapshotImage event={incident} alt="" className="live-activity-snapshot" thumbnail thumbnailWidth={thumbnailWidth} objectFocusMode={thumbnailObjectFocus} objectFocusZoom={thumbnailObjectFocusZoom} objectFocusControls={false} showAnnotations={thumbnailAnnotations} showTracking={false} />
        </span>
        {hud ? <span className="sr-only">{activityLabel}</span> : <span className="live-activity-copy">
          {livePreview ? <strong className="live-preview-row-label">{liveActivityLabel(incident)}</strong>
            : <span className="live-activity-kind"><IncidentObjectBadges labels={labels} incident={incident} /><IncidentSpeechBadge speech={incident.speech} /><span className="sr-only">{activityLabel}</span></span>}
          <b>{cameraName}</b>
          <time dateTime={time} title={livePreview ? fullTime : undefined}>{livePreview ? formatTimeOnly(time, timeZone) : fullTime}</time>
        </span>}
      </button>
      {hud && <span className="incident-hud incident-hud-objects">
        {onExplainPriority && <PriorityBadge incident={incident} onExplain={onExplainPriority} />}
        <IncidentObjectBadges labels={labels} incident={incident} /><IncidentSpeechBadge speech={incident.speech} />{hudBadges}
      </span>}
      {hud && <a className="incident-hud incident-hud-where" href={appUrl(`/incidents/${encodeURIComponent(incident.incident_id || incident.id)}`)}
        aria-label={`Open incident at ${cameraName}, ${fullTime}`} title="Open incident">
        <b>{cameraName}</b><time dateTime={time}>{formatHudDateTime(time, timeZone)}</time>
      </a>}
      {hud && reviewed != null ? <label className="incident-hud-review" title={reviewed ? "Reviewed" : "Mark as reviewed"}>
        <input type="checkbox" checked={reviewed} disabled={reviewDisabled} onChange={(changeEvent) => onReviewChange?.(incident, changeEvent.target.checked)} aria-label={`Reviewed: ${cameraName} at ${fullTime}`} />
      </label> : null}
      {!livePreview ? <IncidentSourceDot trigger={trigger} className="live-activity-trigger" onClick={() => onOpenOverlay(incident)} ariaLabel={`Preview exact ${trigger} event`} title={`${trigger} trigger`} /> : null}
      {!livePreview && !eventId ? <span className="sr-only">No exact event link is available.</span> : null}
    </article>
  );
}

export function detectionIou(left, right) {
  return debugDetectionIou(left, right);
}

export function formatDepthMeters(value) {
  const meters = Number(value);
  if (!Number.isFinite(meters) || meters <= 0) return "";
  return meters >= 10 ? `${Math.round(meters)}m` : `${meters.toFixed(1)}m`;
}

function depthOverlayColor(meters, minM = 0.5, maxM = 30) {
  const span = Math.max(0.1, maxM - minM);
  const ratio = Math.max(0, Math.min(1, (meters - minM) / span));
  const hue = 190 - ratio * 150;
  return `hsl(${hue}, 82%, 52%)`;
}

export function DebugDetectionOverlay({
  videoRef,
  active,
  confidence = 0.35,
  depth = false,
  depthLayer = "both",
  onStats,
  // (tracks, frame): the tracks after each detector answer, in pixels of
  // `frame`, for a caller that acts on what is in the picture.
  onTracks,
}) {
  const onTracksRef = useRef(onTracks);
  onTracksRef.current = onTracks;
  const canvasRef = useRef(null);
  const captureRef = useRef(document.createElement("canvas"));
  const tracksRef = useRef([]);
  const nextTrackIdRef = useRef(1);
  const heatmapImageRef = useRef(null);
  const pendingHeatmapRef = useRef("");
  const frameRef = useRef(null);

  useEffect(() => {
    if (!active) {
      tracksRef.current = [];
      heatmapImageRef.current = null;
      pendingHeatmapRef.current = "";
      frameRef.current = null;
      const canvas = canvasRef.current;
      canvas?.getContext("2d")?.clearRect(0, 0, canvas.width, canvas.height);
      return undefined;
    }
    let disposed = false;
    let timer = null;
    let controller = null;
    let animationFrame = null;

    function updateTracks(detections, observedAt = performance.now()) {
      const now = depth ? performance.now() : observedAt;
      if (depth) {
        const available = [...tracksRef.current];
        const next = detections.map((object) => {
          let bestIndex = -1;
          let bestScore = 0.25;
          available.forEach((track, index) => {
            if (!track || track.label !== object.label) return;
            const score = detectionIou(track.box, object.box);
            if (score > bestScore) {
              bestScore = score;
              bestIndex = index;
            }
          });
          const previous = bestIndex >= 0 ? available.splice(bestIndex, 1)[0] : null;
          const depthMeters = Number(object?.depth_stats?.median_m);
          return {
            id: previous?.id || nextTrackIdRef.current++,
            label: object.label,
            confidence: Number(object.confidence) || 0,
            box: object.box,
            depthMeters: Number.isFinite(depthMeters) && depthMeters > 0 ? depthMeters : null,
            seenAt: now,
          };
        });
        tracksRef.current = [...next, ...available.filter((track) => now - track.seenAt < 1200)].slice(0, 40);
        return tracksRef.current;
      }
      tracksRef.current = updateDebugDetectionTracks(
        tracksRef.current,
        detections,
        now,
        () => nextTrackIdRef.current++,
      );
      return tracksRef.current;
    }

    function drawHeatmap(context, frameWidth, frameHeight, width, height, scale, offsetX, offsetY) {
      const image = heatmapImageRef.current;
      if (!image || !image.complete || !image.naturalWidth) return;
      context.save();
      context.globalAlpha = 0.32;
      context.drawImage(
        image,
        offsetX,
        offsetY,
        frameWidth * scale,
        frameHeight * scale,
      );
      context.restore();
    }

    function draw(tracks, frameWidth, frameHeight, heatmapRange) {
      const video = videoRef.current;
      const canvas = canvasRef.current;
      if (!video || !canvas) return;
      const width = Math.max(1, video.clientWidth);
      const height = Math.max(1, video.clientHeight);
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      const context = canvas.getContext("2d");
      context.setTransform(dpr, 0, 0, dpr, 0, 0);
      context.clearRect(0, 0, width, height);
      const scale = Math.min(width / frameWidth, height / frameHeight);
      const offsetX = (width - frameWidth * scale) / 2;
      const offsetY = (height - frameHeight * scale) / 2;
      const showHeatmap = depth && ["both", "heatmap"].includes(depthLayer);
      const showBoxes = !depth || ["both", "boxes"].includes(depthLayer);
      if (showHeatmap) drawHeatmap(context, frameWidth, frameHeight, width, height, scale, offsetX, offsetY);
      if (!showBoxes) return;
      const minM = Number(heatmapRange?.min_m) || 0.5;
      const maxM = Number(heatmapRange?.max_m) || 30;
      context.font = "700 12px system-ui, sans-serif";
      context.lineWidth = 2;
      tracks.forEach((track) => {
        const box = track.renderBox || track.box;
        const x = offsetX + box.x1 * scale;
        const y = offsetY + box.y1 * scale;
        const boxWidth = (box.x2 - box.x1) * scale;
        const boxHeight = (box.y2 - box.y1) * scale;
        const distanceText = depth && track.depthMeters ? ` · ${formatDepthMeters(track.depthMeters)}` : "";
        const isFace = typeof track.label === "string" && track.label.toLowerCase() === "face";
        const label = `${isFace ? "" : `#${track.id} `}${track.label} ${Math.round(track.confidence * 100)}%${distanceText}`;
        const labelWidth = context.measureText(label).width + 10;
        const strokeColor = depth && track.depthMeters
          ? depthOverlayColor(track.depthMeters, minM, maxM)
          : "#6ba6e8";
        context.strokeStyle = strokeColor;
        context.globalAlpha = track.opacity ?? 1;
        context.fillStyle = depth && track.depthMeters
          ? "rgba(15, 23, 42, 0.84)"
          : "rgba(31, 95, 191, 0.88)";
        context.strokeRect(x, y, boxWidth, boxHeight);
        context.fillRect(x, Math.max(0, y - 20), labelWidth, 20);
        context.fillStyle = "#ffffff";
        context.fillText(label, x + 5, Math.max(14, y - 6));
        context.globalAlpha = 1;
      });
    }

    function animate() {
      if (disposed) return;
      const frame = frameRef.current;
      if (frame) {
        tracksRef.current = advanceDebugDetectionTracks(tracksRef.current, performance.now());
        draw(tracksRef.current, frame.width, frame.height, frame.heatmapRange);
      }
      animationFrame = window.requestAnimationFrame(animate);
    }

    function queueHeatmap(base64Value, tracks, frameWidth, frameHeight, heatmapRange) {
      if (!base64Value) {
        heatmapImageRef.current = null;
        draw(tracks, frameWidth, frameHeight, heatmapRange);
        return;
      }
      if (pendingHeatmapRef.current === base64Value && heatmapImageRef.current?.complete) {
        draw(tracks, frameWidth, frameHeight, heatmapRange);
        return;
      }
      pendingHeatmapRef.current = base64Value;
      const image = new Image();
      image.onload = () => {
        if (disposed || pendingHeatmapRef.current !== base64Value) return;
        heatmapImageRef.current = image;
        draw(tracks, frameWidth, frameHeight, heatmapRange);
      };
      image.onerror = () => {
        if (disposed) return;
        heatmapImageRef.current = null;
        draw(tracks, frameWidth, frameHeight, heatmapRange);
      };
      image.src = `data:image/png;base64,${base64Value}`;
    }

    async function sample() {
      const video = videoRef.current;
      if (disposed) return;
      if (!video || video.readyState < 2 || video.paused || document.hidden) {
        timer = window.setTimeout(sample, depth ? 450 : 350);
        return;
      }
      const sampleStartedAt = performance.now();
      const capture = captureRef.current;
      const width = Math.min(960, video.videoWidth || 960);
      const height = Math.max(1, Math.round(width * (video.videoHeight || 540) / (video.videoWidth || 960)));
      capture.width = width;
      capture.height = height;
      capture.getContext("2d").drawImage(video, 0, 0, width, height);
      try {
        const blob = await new Promise((resolve) => capture.toBlob(resolve, "image/jpeg", 0.78));
        if (!blob || disposed) return;
        controller = new AbortController();
        const params = new URLSearchParams({
          confidence: Number(confidence).toFixed(2),
        });
        if (depth) {
          params.set("depth", "1");
          if (["both", "heatmap"].includes(depthLayer)) params.set("heatmap", "1");
        }
        const response = await fetch(`/api/detector/frame?${params.toString()}`, {
          method: "POST",
          headers: { "Content-Type": "image/jpeg" },
          body: blob,
          signal: controller.signal,
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        if (disposed) return;
        const tracks = updateTracks(payload.objects || [], sampleStartedAt);
        const frameWidth = payload.width || width;
        const frameHeight = payload.height || height;
        frameRef.current = { width: frameWidth, height: frameHeight, heatmapRange: payload.heatmap_range_m };
        onTracksRef.current?.(tracks, frameRef.current);
        if (depth && payload.heatmap_png_b64 && ["both", "heatmap"].includes(depthLayer)) {
          queueHeatmap(payload.heatmap_png_b64, tracks, frameWidth, frameHeight, payload.heatmap_range_m);
        } else {
          if (depth) draw(tracks, frameWidth, frameHeight, payload.heatmap_range_m);
        }
        onStats?.({
          inferenceMs: payload.elapsed_ms,
          detectMs: payload.detect_ms,
          depthMs: payload.depth_ms,
          objects: tracks.length,
          tracks: tracks.map((track) => track.id),
          depthError: payload.depth_error || "",
          heatmapRange: payload.heatmap_range_m || null,
        });
      } catch (error) {
        if (!disposed && error.name !== "AbortError") onStats?.({ error: error.message || "Detection failed" });
      }
      if (!disposed) {
        const delay = depth
          ? 900
          : Math.max(0, AI_DETECTION_SAMPLE_MS - (performance.now() - sampleStartedAt));
        timer = window.setTimeout(sample, delay);
      }
    }

    if (!depth) animationFrame = window.requestAnimationFrame(animate);
    sample();
    return () => {
      disposed = true;
      controller?.abort();
      window.clearTimeout(timer);
      window.cancelAnimationFrame(animationFrame);
    };
  }, [active, confidence, depth, depthLayer, videoRef, onStats]);

  return <canvas ref={canvasRef} className="event-detection-canvas" aria-hidden="true" />;
}

export function EventOverlay({ event: sourceEvent, events, timeZone, canCorrectIncident = false, livePreview = false, loading = false, cameraNameById, onClose, onSelect, onRefresh }) {
  const [correctedScene, setCorrectedScene] = useState(null);
  const event = correctedScene?.id === sourceEvent.id && Number(correctedScene.revision) >= Number(sourceEvent.revision || 0) ? correctedScene : sourceEvent;
  const scenePlayback = useIncidentPlayback(event);
  const configuredCameras = useRuntimeState()?.appConfig?.cameras;
  const cameraSettings = (cameraId) => (configuredCameras || []).find((camera) => camera?.id === cameraId) || null;
  const modalRef = useModalFocus(onClose);
  const mediaRef = useRef(null);
  const gestureRef = useRef({ mode: null, pointerId: null, startX: 0, startY: 0, panX: 0, panY: 0, moved: false, pinchDistance: 0, scale: 1 });
  const [playbackBounds, setPlaybackBounds] = useState(null);
  const [videoActive, setVideoActive] = useState(false);
  const [detectionDebug, setDetectionDebug] = useState(false);
  const [detectionDebugStats, setDetectionDebugStats] = useState(null);
  const [trackingVisible, setTrackingVisible] = useState(false);
  // The incident's analysis status; Tracks asks it to start where nothing has run.
  const [trackAnalysis, setTrackAnalysis] = useState(null);
  const trackAnalysisControl = useRef(null);
  // The preview reads no analysis status until Tracks is pressed there.
  const [previewTrackingAsked, setPreviewTrackingAsked] = useState(false);
  // A view with saved tracks may still have deferred work. Check its status
  // on the first press before asking the server to resume it.
  const [checkResume, setCheckResume] = useState(false);
  // From the press until the first answer, which may be an error.
  const [previewAnswerPending, setPreviewAnswerPending] = useState(false);
  useEffect(() => {
    setPreviewTrackingAsked(false);
    setCheckResume(false);
    setPreviewAnswerPending(false);
    setTrackAnalysis(null);
  }, [sourceEvent?.id]);
  useEffect(() => {
    if (previewAnswerPending) void trackAnalysisControl.current?.startUnanalyzed();
  }, [previewAnswerPending]);
  const receiveTrackAnalysis = (next) => {
    setTrackAnalysis(next);
    if (next) setPreviewAnswerPending(false);
  };
  const [analysisToolsOpen, setAnalysisToolsOpen] = useState(false);
  const [previewToolsOpen, setPreviewToolsOpen] = useState(false);
  const [previewAnnotations, setPreviewAnnotations] = useState(false);
  const [previewAvailability, setPreviewAvailability] = useState(null);
  const previewFootage = useRef({ played: false, missed: false });
  const previewPlayRef = useRef(null);
  const [zoom, setZoom] = useState({ scale: 1, x: 0, y: 0 });
  const [mediaSize, setMediaSize] = useState(() => incidentTrackingFrameSize(event));
  const [fullSnapshotRequested, setFullSnapshotRequested] = useState(false);
  const zoomRef = useRef(zoom);
  const [manualConfidence, setManualConfidence] = useStoredState("survng.manualDetectionConfidence.v1", "0.35");
  const [manualDetection, setManualDetection] = useState(null);
  const [manualLoading, setManualLoading] = useState(false);
  const [manualError, setManualError] = useState("");
  useEffect(() => {
    if (scenePlayback.selection) {
      setManualDetection(null);
      // Tracks stays as chosen: the tracks are for the recording about to play.
      setPlaybackBounds(null);
      setVideoActive(true);
    }
  }, [scenePlayback.selection]);
  const trackingSource = incidentTrackingSource(event);
  const incidentTrackingEvent = trackingSource && trackingSource !== event ? trackingSource : null;
  const viewerEvent = scenePlayback.clip || (event.episodes?.length ? scenePlayback.episodes[0]?.clip : null) || (incidentTrackingEvent ? {
    ...incidentTrackingEvent,
    start_epoch: event.start_epoch,
    last_epoch: event.last_epoch,
    start_at: event.start_at,
    end_at: event.end_at,
    event_count: event.event_count,
    events: event.events || [],
  } : event);
  const displayedEvent = manualDetection ? { ...viewerEvent, objects: manualDetection.objects || [] } : viewerEvent;
  // Episode clips and representative events carry only the final tracking
  // fragment. The parent scene retains observations from the earlier runs.
  const replayTracking = incidentReplayTracking(displayedEvent, event);
  const trackingEvent = replayTracking?.object_tracking ? {
    ...displayedEvent,
    object_tracking: replayTracking.object_tracking,
  } : displayedEvent;
  const storedTracks = storedObjectTracks(trackingEvent);
  const reidDiagnostics = trackingEvent.object_tracking?.reid_diagnostics || {};
  const reidAttemptReasons = reidDiagnostics.inference_attempts_by_reason || {};
  const replayTrackCount = storedTracks.filter((track) => track.boxHistory.length).length;
  const manualConfidenceNumber = Number(manualConfidence);
  const safeManualConfidence = Number.isFinite(manualConfidenceNumber) ? Math.max(0.01, Math.min(0.99, manualConfidenceNumber)) : 0.35;
  const manualEventId = Number(viewerEvent.representative_event_id || viewerEvent.id);
  const downloadName = `survng-${String(viewerEvent.camera_id || "camera")}-${String(viewerEvent.created_at || viewerEvent.id || "event").replace(/[^0-9A-Za-z_-]+/g, "-")}.mp4`;

  useEffect(() => {
    setTrackingVisible(false);
  }, [event.id]);

  const sceneBounds = incidentRecordingBounds(scenePlayback.clip || viewerEvent);
  const activeBounds = livePreview && loading ? null : playbackBounds
    || (scenePlayback.clip ? sceneBounds : null)
    || (videoActive && !event.episodes?.length ? sceneBounds : null);
  const recordingActive = Boolean(activeBounds);
  const previewCanPlay = !loading && previewAvailability !== "unavailable" && (
    event.episodes?.length ? scenePlayback.episodes.some((episode) => episode.clip) : Boolean(sceneBounds)
  );
  const previewHasNext = livePreview && scenePlayback.episodes.slice(scenePlayback.index + 1).some((episode) => episode.clip);
  const poster = livePreview && !manualDetection && !trackingVisible ? event : trackingEvent;
  const previewCameraId = recordingActive ? viewerEvent.camera_id : poster.camera_id;
  const previewCamera = cameraNameById?.get(previewCameraId) || previewCameraId;
  const previewTime = event.start_at || event.created_at;
  const duration = event.duration_seconds ?? (epochOf(event.end_at) - epochOf(previewTime));
  const downloadWindow = incidentClipWindow(viewerEvent, 5, 5);
  const downloadUrl = Number.isFinite(manualEventId)
    ? incidentEpisodeMediaUrl(eventClipUrl(manualEventId, downloadWindow.before, downloadWindow.after), viewerEvent)
    : "";

  function playEventClip() {
    if (livePreview && !previewCanPlay) return;
    if (livePreview && !recordingActive) {
      previewFootage.current = { played: false, missed: false };
      setPreviewAvailability(null);
    }
    if (event.episodes?.length && !scenePlayback.selection) { scenePlayback.playAll(); return; }
    if (!sceneBounds) return;
    setPlaybackBounds(null);
    setVideoActive(true);
  }

  function stopEventPlayback() {
    scenePlayback.stop();
    setVideoActive(false);
    setPlaybackBounds(null);
  }

  function previewRecordingUnavailable() {
    previewFootage.current.missed = true;
    if (scenePlayback.clip && previewHasNext) {
      scenePlayback.ended();
      return;
    }
    stopEventPlayback();
    const { played } = previewFootage.current;
    setPreviewAvailability(played ? "partial" : "unavailable");
    if (!played && document.activeElement === previewPlayRef.current) {
      modalRef.current?.querySelector("[data-modal-initial]")?.focus();
    }
  }

  function finishEventPlayback() {
    if (livePreview) previewFootage.current.played = true;
    if (scenePlayback.clip && (!livePreview || previewHasNext)) scenePlayback.ended();
    else {
      stopEventPlayback();
      if (livePreview && previewFootage.current.missed) setPreviewAvailability("partial");
    }
  }

  function clampZoom(nextZoom) {
    const scale = Math.max(1, Math.min(6, nextZoom.scale));
    if (scale === 1) return { scale: 1, x: 0, y: 0 };
    const box = mediaRef.current?.getBoundingClientRect();
    const limitX = box ? box.width * (scale - 1) / 2 : 0;
    const limitY = box ? box.height * (scale - 1) / 2 : 0;
    return {
      scale,
      x: Math.max(-limitX, Math.min(limitX, nextZoom.x || 0)),
      y: Math.max(-limitY, Math.min(limitY, nextZoom.y || 0)),
    };
  }

  function updateZoom(updater) {
    setZoom((current) => {
      const candidate = typeof updater === "function" ? updater(current) : updater;
      const next = clampZoom(candidate);
      zoomRef.current = next;
      return next;
    });
  }

  function zoomAround(clientX, clientY, factor) {
    const box = mediaRef.current?.getBoundingClientRect();
    if (!box) return;
    setVideoActive(false);
    setFullSnapshotRequested(true);
    updateZoom((current) => {
      const nextScale = Math.max(1, Math.min(6, current.scale * factor));
      if (nextScale === 1) return { scale: 1, x: 0, y: 0 };
      const anchorX = clientX - box.left - box.width / 2;
      const anchorY = clientY - box.top - box.height / 2;
      const scaleRatio = nextScale / current.scale;
      return {
        scale: nextScale,
        x: anchorX - (anchorX - current.x) * scaleRatio,
        y: anchorY - (anchorY - current.y) * scaleRatio,
      };
    });
  }

  function onMediaWheel(wheelEvent) {
    if (videoActive) return;
    wheelEvent.preventDefault();
    const delta = Math.max(-120, Math.min(120, wheelEvent.deltaY));
    zoomAround(wheelEvent.clientX, wheelEvent.clientY, Math.exp(-delta * 0.0017));
  }

  function touchDistance(touches) {
    if (touches.length < 2) return 0;
    const dx = touches[0].clientX - touches[1].clientX;
    const dy = touches[0].clientY - touches[1].clientY;
    return Math.hypot(dx, dy);
  }

  function touchCenter(touches) {
    return {
      x: (touches[0].clientX + touches[1].clientX) / 2,
      y: (touches[0].clientY + touches[1].clientY) / 2,
    };
  }

  function onMediaTouchStart(touchEvent) {
    if (videoActive) return;
    if (touchEvent.touches.length === 2) {
      touchEvent.preventDefault();
      setFullSnapshotRequested(true);
      const center = touchCenter(touchEvent.touches);
      const current = zoomRef.current;
      gestureRef.current = { mode: "pinch", pointerId: null, pinchDistance: touchDistance(touchEvent.touches), scale: current.scale, startX: center.x, startY: center.y, panX: current.x, panY: current.y, moved: true };
    } else if (touchEvent.touches.length === 1 && zoomRef.current.scale > 1) {
      touchEvent.preventDefault();
      const touch = touchEvent.touches[0];
      const current = zoomRef.current;
      gestureRef.current = { mode: "touch-pan", pointerId: null, pinchDistance: 0, scale: current.scale, startX: touch.clientX, startY: touch.clientY, panX: current.x, panY: current.y, moved: false };
    }
  }

  function onMediaTouchMove(touchEvent) {
    if (videoActive) return;
    const gesture = gestureRef.current;
    if (touchEvent.touches.length === 2 && gesture.mode === "pinch" && gesture.pinchDistance) {
      touchEvent.preventDefault();
      const box = mediaRef.current?.getBoundingClientRect();
      if (!box) return;
      const distance = touchDistance(touchEvent.touches);
      const center = touchCenter(touchEvent.touches);
      const nextScale = Math.max(1, Math.min(6, gesture.scale * (distance / gesture.pinchDistance)));
      const scaleRatio = nextScale / gesture.scale;
      const anchorX = gesture.startX - box.left - box.width / 2;
      const anchorY = gesture.startY - box.top - box.height / 2;
      updateZoom({
        scale: nextScale,
        x: anchorX - (anchorX - gesture.panX) * scaleRatio + center.x - gesture.startX,
        y: anchorY - (anchorY - gesture.panY) * scaleRatio + center.y - gesture.startY,
      });
      return;
    }
    if (touchEvent.touches.length === 1 && gesture.mode === "touch-pan" && zoomRef.current.scale > 1) {
      touchEvent.preventDefault();
      const touch = touchEvent.touches[0];
      const dx = touch.clientX - gesture.startX;
      const dy = touch.clientY - gesture.startY;
      if (Math.abs(dx) + Math.abs(dy) > 4) gesture.moved = true;
      updateZoom({ scale: zoomRef.current.scale, x: gesture.panX + dx, y: gesture.panY + dy });
    }
  }

  function onMediaTouchEnd(touchEvent) {
    if (touchEvent.touches.length === 1 && zoomRef.current.scale > 1) {
      const touch = touchEvent.touches[0];
      const current = zoomRef.current;
      gestureRef.current = { mode: "touch-pan", pointerId: null, pinchDistance: 0, scale: current.scale, startX: touch.clientX, startY: touch.clientY, panX: current.x, panY: current.y, moved: true };
      return;
    }
    gestureRef.current.mode = null;
    gestureRef.current.pinchDistance = 0;
  }

  function onMediaPointerDown(pointerEvent) {
    if (videoActive || pointerEvent.pointerType === "touch" || zoomRef.current.scale <= 1) return;
    pointerEvent.preventDefault();
    pointerEvent.currentTarget.setPointerCapture(pointerEvent.pointerId);
    const current = zoomRef.current;
    gestureRef.current = { mode: "pointer-pan", pointerId: pointerEvent.pointerId, startX: pointerEvent.clientX, startY: pointerEvent.clientY, panX: current.x, panY: current.y, moved: false, pinchDistance: 0, scale: current.scale };
  }

  function onMediaPointerMove(pointerEvent) {
    const gesture = gestureRef.current;
    if (gesture.pointerId !== pointerEvent.pointerId || zoomRef.current.scale <= 1) return;
    pointerEvent.preventDefault();
    const dx = pointerEvent.clientX - gesture.startX;
    const dy = pointerEvent.clientY - gesture.startY;
    if (Math.abs(dx) + Math.abs(dy) > 4) gesture.moved = true;
    updateZoom({ scale: zoomRef.current.scale, x: gesture.panX + dx, y: gesture.panY + dy });
  }

  function onMediaPointerUp(pointerEvent) {
    if (gestureRef.current.pointerId === pointerEvent.pointerId) {
      gestureRef.current.pointerId = null;
      gestureRef.current.mode = null;
    }
  }

  function onMediaClick() {
    if (gestureRef.current.moved) {
      gestureRef.current.moved = false;
      return;
    }
    if (zoom.scale > 1 || recordingActive) return;
    if (sceneBounds || livePreview) playEventClip();
  }

  function resetZoom() {
    const reset = { scale: 1, x: 0, y: 0 };
    zoomRef.current = reset;
    setZoom(reset);
  }

  useLayoutEffect(() => {
    resetZoom();
    setMediaSize(incidentTrackingFrameSize(trackingEvent));
    setFullSnapshotRequested(false);
    setDetectionDebug(false);
    setDetectionDebugStats(null);
    setTrackingVisible(false);
    setAnalysisToolsOpen(false);
    setPreviewToolsOpen(false);
    setPreviewAnnotations(false);
    setPreviewAvailability(null);
    previewFootage.current = { played: false, missed: false };
    if (livePreview) {
      setVideoActive(false);
      setPlaybackBounds(null);
    }
    setManualDetection(null);
    setManualError("");
    setManualLoading(false);
  }, [event.id]);

  const mediaStyle = useMemo(() => {
    if (!mediaSize?.width || !mediaSize?.height) return undefined;
    const ratio = mediaSize.width / mediaSize.height;
    return {
      "--snapshot-aspect": `${mediaSize.width} / ${mediaSize.height}`,
      "--event-media-fit-width": `${ratio * 72}vh`,
      "--event-media-mobile-fit-width": `${ratio * 70}dvh`,
      "--event-panel-fit-width": `calc(${ratio * 72}vh + 24px)`,
    };
  }, [mediaSize]);

  async function runManualDetection() {
    if (!Number.isFinite(manualEventId)) {
      setManualError("No event id available");
      return;
    }
    setManualLoading(true);
    setManualError("");
    try {
      const response = await fetch(`/api/events/${manualEventId}/detect?confidence=${safeManualConfidence.toFixed(2)}`, { method: "POST" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorDetail(payload, "Manual detection failed"));
      setManualDetection(payload);
      if (onRefresh) onRefresh();
      setVideoActive(false);
      resetZoom();
    } catch (error) {
      setManualError(error.message || "Manual detection failed");
    } finally {
      setManualLoading(false);
    }
  }

  useEffect(() => {
    function onKey(keyEvent) {
      if (keyEvent.key !== "ArrowLeft" && keyEvent.key !== "ArrowRight") return;
      if (!incidentArrowNavigationAllowed(keyEvent.target)) return;
      const direction = keyEvent.key === "ArrowRight" ? 1 : -1;
      const nextIncident = adjacentIncident(events, event, direction);
      if (!nextIncident) return;
      keyEvent.preventDefault();
      onSelect(nextIncident);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [event.id, events, onClose, onSelect]);

  const diagnostics = (
    <details
      className="event-analysis-details"
      open={analysisToolsOpen}
      onToggle={(toggleEvent) => setAnalysisToolsOpen(toggleEvent.currentTarget.open)}
    >
      <summary>{livePreview ? "Diagnostics" : "Analysis tools & diagnostics"}</summary>
      <div className="event-analysis-details-body">
        {storedTracks.length ? (
          <div className="event-track-summary">
            <span className="muted">Stored tracking</span>
            <strong>{storedTracks.length} track{storedTracks.length === 1 ? "" : "s"} · {String(trackingEvent.object_tracking?.implementation || "tracker").replaceAll("_", " ")} · {Number(trackingEvent.object_tracking?.sample_fps || 0) || "?"} FPS</strong>
            <small>{replayTrackCount ? `${replayTrackCount} track${replayTrackCount === 1 ? "" : "s"} can replay over video. Dashed, faded boxes are estimated positions during the configured lost-object grace period. Snapshot boxes mark each track's last stored position.` : "Paths show sampled object centers over time. The box marks each track's last stored position."}</small>
            {Number(reidDiagnostics.inference_attempts || 0) || Number(reidDiagnostics.reid_avoided_geometry_matches || 0) ? (
              <div className="tracking-diagnostics">
                <span>Appearance checks <strong>{Number(reidDiagnostics.inference_attempts || 0)}</strong></span>
                <span>Checks avoided <strong>{Number(reidDiagnostics.reid_avoided_geometry_matches || 0)}</strong></span>
                {Object.entries(reidAttemptReasons).map(([reason, count]) => <span key={reason}>{String(reason).replaceAll("_", " ")} <strong>{count}</strong></span>)}
              </div>
            ) : null}
          </div>
        ) : null}
        <div className="manual-detect-panel" onClick={(event) => event.stopPropagation()}>
          <div className="manual-detect-head">
            <div>
              <span className="muted">Manual OpenVINO</span>
              <strong>{Math.round(safeManualConfidence * 100)}% confidence</strong>
            </div>
            <button type="button" className="tile-control-button" onClick={runManualDetection} disabled={manualLoading || (livePreview && loading) || !Number.isFinite(manualEventId)}>
              <Search size={15} /> {manualLoading ? "Running" : "Run"}
            </button>
          </div>
          <input
            type="range"
            min="0.05"
            max="0.95"
            step="0.01"
            value={safeManualConfidence}
            onChange={(event) => setManualConfidence(event.target.value)}
            aria-label="Manual detection confidence"
          />
          {manualError ? <span className="manual-debug error">{manualError}</span> : null}
          {manualDetection ? (
            <div className="manual-debug">
              <span>{manualDetection.object_count} objects</span>
              <span>{manualDetection.elapsed_ms} ms</span>
              <span>{manualDetection.detector?.loaded_backend || "detector"}</span>
              <span>{manualDetection.detector?.loaded_device || manualDetection.detector?.configured_device || "device"}</span>
              <span>{manualDetection.snapshot_width}x{manualDetection.snapshot_height}</span>
              {manualDetection.labels?.length ? <code>{manualDetection.labels.join(", ")}</code> : <code>no labels</code>}
            </div>
          ) : null}
        </div>
      </div>
    </details>
  );
  const knownTracksControl = tracksControlState(trackingEvent?.object_tracking, trackAnalysis, trackingEvent?.camera_id || null);
  // Before the preview has asked, whether tracking can start is not known: pressing finds out.
  const previewCanAsk = livePreview && !previewTrackingAsked && !storedTracks.length && Boolean(event.incident_id) && !loading;
  const tracksControl = previewCanAsk ? { ...knownTracksControl, startable: true } : knownTracksControl;
  useEffect(() => {
    if (!checkResume || (trackingVisible && !trackAnalysis)) return;
    setCheckResume(false);
    if (trackingVisible && tracksControl.startable) void trackAnalysisControl.current?.startUnanalyzed();
  }, [checkResume, trackingVisible, trackAnalysis, tracksControl.startable]);
  const tracksBusy = tracksControl.running || trackingEvent?.object_tracking?.state === "active"
    || (!storedTracks.length && (previewAnswerPending || (trackingVisible && trackAnalysis?.refreshingDetail)));
  const tracksOffered = storedTracks.length > 0 || tracksBusy || tracksControl.startable;
  // Nothing to show and nothing under way: Tracks does not stay chosen.
  useEffect(() => {
    if (trackingVisible && !tracksOffered) setTrackingVisible(false);
  }, [trackingVisible, tracksOffered]);
  const mediaTools = <>
    {(!livePreview || storedTracks.length > 0 || tracksControl.running || tracksControl.startable || previewTrackingAsked) ? <button
      type="button"
      className={`tile-control-button tracking-trail-toggle ${trackingVisible ? "active" : ""}`}
      onClick={() => {
        if (livePreview && !trackingVisible) setDetectionDebug(false);
        if (!trackingVisible && storedTracks.length && !trackAnalysis && event.incident_id && !loading) {
          setCheckResume(true);
          if (livePreview) setPreviewTrackingAsked(true);
        } else if (!trackingVisible && tracksControl.startable) {
          // Stays chosen so the tracks show as soon as they are stored.
          if (previewCanAsk) { setPreviewTrackingAsked(true); setPreviewAnswerPending(true); }
          else void trackAnalysisControl.current?.startUnanalyzed();
          setTrackingVisible(true);
          return;
        }
        setTrackingVisible((visible) => !visible);
      }}
      disabled={!tracksOffered}
      aria-busy={tracksBusy ? true : undefined}
      title={storedTracks.length && !trackingVisible && tracksControl.startable ? "Show stored tracks and resume tracking"
        : storedTracks.length ? `${trackingVisible ? "Hide" : "Show"} stored object tracking${replayTrackCount ? " on the snapshot and video" : " on the event snapshot"}`
        : tracksBusy ? "Tracking this recording; tracks appear when ready" : trackAnalysis?.error ? `${trackAnalysis.error}${tracksControl.startable ? " Press to try again." : ""}`
          : tracksControl.startable ? "Track the objects in this recording" : "No stored tracks for this event"}
      aria-label={storedTracks.length ? `${trackingVisible ? "Hide" : "Show"} stored object tracks${tracksBusy ? ", tracking in progress" : ""}`
        : tracksBusy ? "Tracking in progress" : tracksControl.startable ? "Track the objects in this recording" : "Stored object tracks unavailable"}
      aria-pressed={trackingVisible}
    >
      <ListTree size={16} /> {tracksBusy ? "Tracking…" : "Tracks"}
    </button> : null}
    {(!livePreview || previewCanPlay) ? <button
      type="button"
      className={`tile-control-button debug-detection-toggle ${detectionDebug ? "active" : ""}`}
      onClick={() => {
        if (!(livePreview ? recordingActive : videoActive)) playEventClip();
        setDetectionDebug((enabled) => {
          if (!enabled) setTrackingVisible(false);
          return !enabled;
        });
      }}
      disabled={!sceneBounds}
      title="Toggle real-time OpenVINO detection and tracking"
      aria-label={livePreview ? "AI overlay" : undefined}
      aria-pressed={detectionDebug}
    >
      <Activity size={16} /> {livePreview ? "AI overlay" : "AI"}
    </button> : null}
    {downloadUrl ? (
      <a className={`tile-control-button${livePreview ? "" : " icon-only"}`} href={downloadUrl} download={downloadName} title="Download event video" aria-label={livePreview ? "Download video" : "Download event video"}>
        <Download size={18} />{livePreview ? "Download video" : null}
      </a>
    ) : !livePreview ? (
      <span className="tile-control-button icon-only disabled" title="Event video not ready" aria-label="Event video not ready">
        <Download size={18} />
      </span>
    ) : null}
  </>;

  return createPortal((
    <div ref={modalRef} className={`event-overlay${livePreview ? " live-incident-preview" : ""}`} role="dialog" aria-modal="true" aria-label={livePreview ? "Incident preview" : "Event image"}>
      {livePreview ? <div className="live-overlay-backdrop" onClick={onClose} aria-hidden="true" />
        : <button className="live-overlay-backdrop" type="button" onClick={onClose} aria-label="Close event image" />}
      <section className="event-overlay-panel" style={mediaStyle}>
        <div className="event-detail-head">
          <div>
            <h2>{livePreview ? `${liveActivityLabel(event)} · ${previewCamera}` : viewerEvent.camera_id}</h2>
            {livePreview ? <p className="live-incident-time">
              <time dateTime={previewTime} title={formatDateTime(previewTime, timeZone)}>{formatTimeOnly(previewTime, timeZone)}</time>
              {duration > 0 ? ` · ${formatSpan(duration)}` : null}
            </p> : <time>{formatDateTime(viewerEvent.created_at, timeZone)}</time>}
          </div>
          <div className="overlay-actions">
            {livePreview ? <>
              {previewAvailability === "partial" ? <span className="live-incident-status" role="status">Some footage unavailable</span> : null}
              {recordingActive || previewCanPlay
                ? <button type="button" ref={previewPlayRef} className="tile-control-button live-incident-play" onClick={recordingActive ? stopEventPlayback : playEventClip}>
                  {recordingActive ? "Back to image" : <><Play size={16} /> Play</>}
                </button>
                : <span className="live-incident-status" role="status">{loading ? "Loading incident…" : "Recording unavailable"}</span>}
              <a className="tile-control-button" href={appUrl(liveActivityIncidentHref(event, { preferPage: true }))}>Open incident</a>
              <details className="live-incident-tools" open={previewToolsOpen}
                onToggle={(event) => setPreviewToolsOpen(event.currentTarget.open)}
                onKeyDown={(event) => {
                  if (event.key !== "Escape" || !previewToolsOpen) return;
                  event.stopPropagation();
                  setPreviewToolsOpen(false);
                  event.currentTarget.querySelector("summary")?.focus();
                }}>
                <summary className="tile-control-button">Tools</summary>
                {previewToolsOpen ? <div className="live-incident-tool-panel">
                  <div className="live-incident-tool-buttons">
                    <button type="button" className="tile-control-button" aria-pressed={previewAnnotations} onClick={() => setPreviewAnnotations((value) => !value)}>Detection boxes</button>
                    {mediaTools}
                  </div>
                  {diagnostics}
                </div> : null}
              </details>
            </> : <>
              <a
                className="nav-button tile-control-button"
                href={appUrl(liveActivityIncidentHref(viewerEvent))}
                aria-label="Open this event in Incidents"
                title="Open this event in Incidents"
              >
                <Siren size={16} /> Incident
              </a>
              {mediaTools}
            </>}
            <button type="button" className="tile-control-button icon-only" data-modal-initial onClick={onClose} aria-label={livePreview ? "Close incident preview" : "Close event image"}>
              <X size={18} />
            </button>
          </div>
        </div>
        <div
          ref={mediaRef}
          className={`event-detail-media event-detail-play-target ${zoom.scale > 1 ? "zoomed" : ""}`}
          role={livePreview ? undefined : "button"}
          tabIndex={livePreview ? undefined : 0}
          onClick={onMediaClick}
          onDoubleClick={resetZoom}
          onWheel={onMediaWheel}
          onTouchStart={onMediaTouchStart}
          onTouchMove={onMediaTouchMove}
          onTouchEnd={onMediaTouchEnd}
          onTouchCancel={onMediaTouchEnd}
          onPointerDown={onMediaPointerDown}
          onPointerMove={onMediaPointerMove}
          onPointerUp={onMediaPointerUp}
          onPointerCancel={onMediaPointerUp}
          onKeyDown={(keyEvent) => {
            if (keyEvent.target !== keyEvent.currentTarget) return;
            if (keyEvent.key === "0") resetZoom();
            if ((keyEvent.key === "Enter" || keyEvent.key === " ") && sceneBounds && zoom.scale === 1) {
              keyEvent.preventDefault();
              playEventClip();
            }
          }}
          title={zoom.scale > 1 ? "Drag to pan. Double-click to reset zoom." : livePreview && !previewCanPlay ? "Scroll or pinch to zoom." : "Scroll or pinch to zoom. Click to play the recording."}
        >
          <SnapshotImage
            event={poster}
            alt="selected event snapshot"
            iconSize={42}
            className="event-snapshot-frame"
            zoom={zoom}
            allowObjectFocus={zoom.scale === 1 && !recordingActive && (!livePreview || previewAnnotations)}
            progressive
            fullResolution={fullSnapshotRequested}
            highQualityZoom={zoom.scale > 1}
            onRequestFullResolution={() => setFullSnapshotRequested(true)}
            showAnnotations={!livePreview || previewAnnotations || Boolean(manualDetection)}
            showTracking={trackingVisible && !manualDetection}
            onImageSize={setMediaSize}
          />
          {/* Boxes and tracks are drawn on the round picture; flattening would hide them. */}
          <FisheyeView
            camera={cameraSettings(poster?.camera_id || event.camera_id)}
            interactive
            sources="img"
            disabled={recordingActive || trackingVisible || !livePreview || previewAnnotations || Boolean(manualDetection)}
          />
          {recordingActive ? (
            <IncidentRecordingPlayer
              key={`${activeBounds.cameraId}:${activeBounds.startEpoch}:${activeBounds.endEpoch}`}
              cameraId={activeBounds.cameraId}
              startEpoch={activeBounds.startEpoch}
              endEpoch={activeBounds.endEpoch}
              timeZone={timeZone}
              autoPlay
              analysisMode={detectionDebug ? "ai" : trackingVisible ? "tracks" : "clean"}
              trackingEvent={{
                ...trackingEvent,
                object_tracking: trackingEvent.object_tracking ? {
                  ...trackingEvent.object_tracking,
                  frame_width: Number(trackingEvent.object_tracking.frame_width) || mediaSize?.width,
                  frame_height: Number(trackingEvent.object_tracking.frame_height) || mediaSize?.height,
                } : trackingEvent.object_tracking,
              }}
              confidence={safeManualConfidence}
              onAnalysisStats={setDetectionDebugStats}
              onUnavailable={livePreview ? previewRecordingUnavailable : undefined}
              onEnded={finishEventPlayback}
              onClose={stopEventPlayback}
              camera={cameraSettings(activeBounds.cameraId)}
            />
          ) : null}
          {recordingActive && detectionDebug && detectionDebugStats ? (
            <div className={`event-detection-stats ${detectionDebugStats.error ? "error" : ""}`}>
              {detectionDebugStats.error
                ? detectionDebugStats.error
                : `${detectionDebugStats.inferenceMs ?? "--"} ms · ${detectionDebugStats.objects ?? 0} objects`}
            </div>
          ) : null}
        </div>
        {/* Opening an incident starts nothing: Tracks is the way to ask for tracking.
            The preview reads no analysis status until Tracks is pressed there. */}
        {livePreview && previewTrackingAsked && event.incident_id ? <div hidden><IncidentAnalysisStatus key={event.incident_id || event.id} incidentId={event.incident_id} autoStart={false} startButton={false} onState={receiveTrackAnalysis} controlRef={trackAnalysisControl} onDetail={(detail) => setCorrectedScene((current) => current?.id === detail.id && Number(current.revision) > Number(detail.revision) ? current : detail)} /></div> : null}
        {!livePreview ? <div className="event-detail-body">
          <IncidentAnalysisStatus key={event.incident_id || event.id} incidentId={event.incident_id} autoStart={false} startButton={false} onState={receiveTrackAnalysis} controlRef={trackAnalysisControl} onDetail={(detail) => setCorrectedScene((current) => current?.id === detail.id && Number(current.revision) > Number(detail.revision) ? current : detail)} />
          <IncidentScenePanel key={event.incident_id || event.id} incident={event} timeZone={timeZone} canCorrectIncident={canCorrectIncident} onChanged={(detail) => { setCorrectedScene(detail); onRefresh?.(); }} onSelectEpisode={scenePlayback.select} onPlayScene={scenePlayback.playAll} activeEpisodeId={scenePlayback.episode?.episode_id} onNextEpisode={scenePlayback.hasNext ? scenePlayback.nextEpisode : null} onStopPlayback={scenePlayback.stop} />
          <IncidentSpeechPanel incident={event} timeZone={timeZone} />
          {diagnostics}
        </div> : null}
      </section>
    </div>
  ), document.body);
}
