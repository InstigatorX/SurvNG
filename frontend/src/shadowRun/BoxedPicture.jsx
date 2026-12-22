import React, { createContext, useCallback, useContext, useState } from "react";

import { readShowBoxes, writeShowBoxes } from "./boxes.mjs";
import "./boxedPicture.css";

function storage() {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

/** Whether boxes are shown, for every BoxedPicture below the page's switch. */
export const ShowBoxesContext = createContext(true);

/** The "Show boxes" switch, remembered in this browser; on by default. */
export function useShowBoxes() {
  const [show, setShow] = useState(() => readShowBoxes(storage()));
  const change = useCallback((on) => {
    setShow(on);
    writeShowBoxes(storage(), on);
  }, []);
  return [show, change];
}

export function ShowBoxesSwitch({ show, onChange }) {
  return (
    <label className="boxes-switch"><input type="checkbox" checked={show} onChange={(event) => onChange(event.target.checked)} /> Show boxes</label>
  );
}

/**
 * A picture at its own aspect ratio (whole frame, width 100%, height auto)
 * with the detector's boxes drawn over it as SVG, never burned into the file.
 * ``shapes`` come from boxes.mjs (0..1 of the picture). Placeholders get no boxes.
 */
export function BoxedPicture({ src, alt = "", shapes = [], show, labels = true, loading, className = "", onLoad }) {
  const fromPage = useContext(ShowBoxesContext);
  show = show ?? fromPage;
  return (
    <span className={`boxed-picture ${className}`}>
      <img src={src} alt={alt} loading={loading} onLoad={onLoad} />
      {show && shapes.length ? (
        <span className="boxed-picture-overlay" aria-hidden="true">
          <svg viewBox="0 0 100 100" preserveAspectRatio="none">
            {shapes.map((shape, index) => (
              <rect key={index} className={`box ${shape.counted ? "counted" : "ignored"}`} data-kind={shape.kind}
                x={shape.x * 100} y={shape.y * 100} width={shape.width * 100} height={shape.height * 100}
                fill="none" stroke={shape.colour} strokeOpacity={shape.opacity} strokeWidth="2"
                strokeDasharray={shape.dashed ? "6 4" : undefined} vectorEffect="non-scaling-stroke" />
            ))}
          </svg>
          {labels ? shapes.map((shape, index) => (
            <span key={index} className={`box-label ${shape.counted ? "counted" : "ignored"}`}
              style={{ left: `${shape.x * 100}%`, top: `${shape.y * 100}%`, borderColor: shape.colour, opacity: shape.opacity }}>
              {shape.label}
            </span>
          )) : null}
        </span>
      ) : null}
    </span>
  );
}
