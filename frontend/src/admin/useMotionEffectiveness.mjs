import { useState } from "react";
import { fetch } from "../shared/api.js";
import { useVisiblePolling } from "../visibilityPolling.mjs";

export function useMotionEffectiveness({ cameraId, days, mode, interval, unavailable }) {
  const params = new URLSearchParams({ days: String(days) });
  if (cameraId) params.set("camera_id", cameraId);
  const url = `/api/motion-effectiveness?${params}`;
  const scope = `${url}\u0000${mode || ""}`;
  const [result, setResult] = useState(null);

  useVisiblePolling(async (signal) => {
    setResult((previous) => previous?.scope === scope ? previous : null);
    try {
      const response = await fetch(url, { signal });
      if (!response.ok) throw new Error(unavailable);
      const payload = await response.json();
      if (!signal.aborted) setResult({ scope, payload, error: "" });
    } catch (error) {
      if (signal.aborted) return;
      setResult((previous) => ({
        scope,
        payload: previous?.scope === scope ? previous.payload : null,
        error: error.message || unavailable,
      }));
    }
  }, interval, true, { restartKey: scope });

  return result?.scope === scope ? result : { loading: true };
}
