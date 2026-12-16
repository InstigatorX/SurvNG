import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { MotionEffectiveness, TelemetryViewer } from "../src/admin/ConfigPage.jsx";
import { DetectionOccupancyCard } from "../src/admin/DetectionOccupancyCard.jsx";

const cameras = [{ id: "first", name: "First" }, { id: "gate & side+%/", name: "Second" }];

function Preview() {
  const [camera, setCamera] = useState(cameras[0].id);
  const [current, setCurrent] = useState(false);
  const telemetry = {
    cameras: current ? cameras : cameras.slice(0, 1),
    activity: { last_24h: { labels: { siteOnlyLabel: 12 } } },
  };
  return <>
    <button onClick={() => setCamera(cameras[1].id)}>Switch</button>
    <button onClick={() => setCurrent(true)}>Telemetry arrived</button>
    <button onClick={() => setCamera("")}>Site</button>
    {camera && <MotionEffectiveness cameraId={camera} mode="camera" />}
    <TelemetryViewer cameraId={camera} data={telemetry} timeZone="UTC" />
    <DetectionOccupancyCard telemetry={telemetry} config={{ cameras }} cameraId={camera} />
  </>;
}

createRoot(document.getElementById("root")).render(<Preview />);
