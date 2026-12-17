import React, { useId, useLayoutEffect, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";
import { IncidentTrail } from "./IncidentTrail.jsx";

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

export function IncidentSections({ speech, expanded, onExpand, count, sightingsHeadingRef, onClear, anchorEventId, incidentEventIds, startEpoch, endEpoch, cameraNameById, timeZone, selectedEventId, onSelect, trailSubjects, trailSubjectId, evidenceFrames, selectedEvidenceSrc, onSelectEvidence, children }) {
  const id = useId();
  const sections = [
    ...(speech ? [{ key: "speech", label: "Speech", content: speech }] : []),
    { key: "sightings", label: `Sightings (${count})`, content: children },
    // What the incident's cameras saved, with what may be the same subject elsewhere.
    { key: "trail", label: "Trail", content: <IncidentTrail anchorEventId={anchorEventId} incidentEventIds={incidentEventIds}
      startEpoch={startEpoch} endEpoch={endEpoch} cameraNameById={cameraNameById} timeZone={timeZone}
      selectedEventId={selectedEventId} onSelect={onSelect} subjects={trailSubjects} initialSubjectId={trailSubjectId}
      frames={evidenceFrames} selectedFrameSrc={selectedEvidenceSrc} onSelectFrame={onSelectEvidence} /> },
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
