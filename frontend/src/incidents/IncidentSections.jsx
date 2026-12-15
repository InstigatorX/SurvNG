import React, { useId, useLayoutEffect, useRef, useState } from "react";
import { ChevronRight, ImageOff } from "lucide-react";
import { appUrl } from "../shared/api.js";
import { CrossCameraTracePanel } from "./CrossCameraTrace.jsx";
import { RelatedAppearanceIncidents } from "./RelatedIncidents.jsx";

function EvidenceImage({ frame, selected, onSelect }) {
  const [attempt, setAttempt] = useState(0);
  const candidate = [frame, frame.fallback][attempt];
  const label = candidate?.label || frame.label;
  function select() {
    if (candidate && candidate !== frame) {
      onSelect({ ...candidate, cameraId: frame.cameraId, event: frame.event, selectionSrc: frame.src });
    } else {
      onSelect(frame);
    }
  }
  return <button type="button" className="incident-detail-frame" aria-label={label} aria-pressed={selected} onClick={select}>
    {candidate?.src ? <img key={candidate.src} loading="lazy" src={appUrl(candidate.src)} alt="" onError={() => setAttempt(attempt + 1)} />
      : <span className="incident-detail-image-empty"><ImageOff size={28} />Image unavailable</span>}
    <span>{label}</span>
  </button>;
}

function EvidenceImages({ frames, selectedSrc, onSelect }) {
  if (!frames.length) return <p className="story-muted small">No evidence images are available.</p>;
  return <>
    <div className="incident-detail-frames">
      {frames.map((frame) => <EvidenceImage key={frame.src} frame={frame} selected={selectedSrc === frame.src} onSelect={onSelect} />)}
    </div>
    <p className="incident-detail-hint">Frames from expired recordings may be unavailable.</p>
  </>;
}

export function SectionToggle({ panelId, open, onClick, buttonRef, children }) {
  return <button type="button" className="story-section-toggle" ref={buttonRef}
    aria-expanded={open} aria-controls={panelId} onClick={onClick}>
    <ChevronRight size={14} aria-hidden="true" />{children}
  </button>;
}

export function SlidingPanel({ id, open, children, className = "" }) {
  const panel = useRef(null);
  const [present, setPresent] = useState(false);

  useLayoutEffect(() => {
    if (open) {
      setPresent(true);
      return;
    }
    if (!present) return;
    const transitions = panel.current.getAnimations();
    if (!transitions.length) {
      setPresent(false);
      return;
    }
    let cancelled = false;
    Promise.allSettled(transitions.map((animation) => animation.finished)).then(() => {
      if (!cancelled) setPresent(false);
    });
    return () => { cancelled = true; };
  }, [open, present]);

  return <div ref={panel} id={id} className={`story-section-panel ${className}`} aria-hidden={!open} inert={!open}>
    <div className="story-section-clip">
      {(open || present) && <div className="story-section-content">{children}</div>}
    </div>
  </div>;
}

export function IncidentSections({ speech, expanded, onExpand, count, sightingsHeadingRef, onClear, anchorEventId, cameraNameById, timeZone, selectedEventId, onSelect, evidenceFrames, selectedEvidenceSrc, onSelectEvidence, children }) {
  const id = useId();
  const matchProps = { anchorEventId, cameraNameById, timeZone, selectedEventId, onSelect };
  const noEvent = <p className="story-muted small">No event is available for matching.</p>;
  const sections = [
    ...(speech ? [{ key: "speech", label: "Speech", content: speech }] : []),
    { key: "sightings", label: `Sightings (${count})`, content: children },
    { key: "cross-camera", label: "Cross camera", content: anchorEventId ? <CrossCameraTracePanel {...matchProps} /> : noEvent },
    { key: "matches", label: "Matches", content: anchorEventId ? <RelatedAppearanceIncidents {...matchProps} headingHidden /> : noEvent },
    { key: "evidence", label: `Evidence images (${evidenceFrames.length})`, content: <EvidenceImages frames={evidenceFrames} selectedSrc={selectedEvidenceSrc} onSelect={onSelectEvidence} /> },
  ];

  return <div className="story-sections">
    {sections.map(({ key, label, content }) => {
      const open = expanded === key;
      const panelId = `${id}-${key}`;
      return <section className="story-section" key={key}>
        <div className="story-section-header">
          <h2><SectionToggle panelId={panelId} open={open} buttonRef={key === "sightings" ? sightingsHeadingRef : undefined}
            onClick={() => onExpand(open ? null : key)}>{label}</SectionToggle></h2>
          {key === "sightings" && onClear ? <button type="button" className="story-link-button" onClick={onClear}>Clear selection</button> : null}
        </div>
        <SlidingPanel id={panelId} open={open}>{content}</SlidingPanel>
      </section>;
    })}
  </div>;
}
