import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Camera, Crop, Radio } from "lucide-react";
import { liveFramingStyle, normalizedLiveFraming } from "../liveFraming.mjs";
import { appUrl } from "../shared/api.js";
import { clearMaskedUrlPassword, clearMaskedSecret, secretInputValue, secretInputHint, secretUrlDisplayValue, secretUrlEdit, secretUrlHint } from "../shared/secrets.js";
import { uniqueCameraId } from "../shared/cameras.js";

export function defaultCamera(cameras, seed = {}) {
  const id = uniqueCameraId(cameras, seed.id || seed.name || "camera");
  const host = seed.onvif?.host || "";
  return {
    id,
    name: seed.name ? `${seed.name} Copy` : "New Camera",
    stream_url: clearMaskedUrlPassword(seed.stream_url),
    live_stream_url: clearMaskedUrlPassword(seed.live_stream_url),
    live_view: structuredClone(seed.live_view || {
      main: { fit: "cover", focal_x: 50, focal_y: 50, zoom: 1 },
      live: { fit: "cover", focal_x: 50, focal_y: 50, zoom: 1 },
      lens: { projection: "standard", fov_degrees: 180, center_x: 50, center_y: 50, radius: 50, vertical_fov_degrees: null },
    }),
    record: seed.record ?? true,
    record_sub: seed.record_sub ?? false,
    recording_fragmented: seed.recording_fragmented ?? false,
    retention: {
      main_days: seed.retention?.main_days ?? null,
      live_days: seed.retention?.live_days ?? null,
    },
    require_incident_zone: seed.require_incident_zone ?? null,
    object_activity_attribution: seed.object_activity_attribution || "inherit",
    stationary_subject_presence: seed.stationary_subject_presence || "inherit",
    stationary_person_suppression: seed.stationary_person_suppression || "inherit",
    parked_double_check_seconds: seed.parked_double_check_seconds ?? "inherit",
    motion_qualification: {
      ...defaultCameraMotionQualification(),
      mode: seed.motion_qualification?.mode || "inherit",
      sensitivity: seed.motion_qualification?.sensitivity || "inherit",
      stationary_object_tolerance: seed.motion_qualification?.stationary_object_tolerance || "inherit",
      illumination_filter_enabled: seed.motion_qualification?.illumination_filter_enabled ?? null,
      frame_width: seed.motion_qualification?.frame_width ?? null,
      visual_backup_grace_seconds: seed.motion_qualification?.visual_backup_grace_seconds ?? null,
      visual_backup_min_score: seed.motion_qualification?.visual_backup_min_score ?? null,
      visual_backup_min_consecutive: seed.motion_qualification?.visual_backup_min_consecutive ?? null,
      visual_backup_cooldown_seconds: seed.motion_qualification?.visual_backup_cooldown_seconds ?? null,
      visual_backup_max_triggers_5m: seed.motion_qualification?.visual_backup_max_triggers_5m ?? null,
      borderline_rescue_enabled: seed.motion_qualification?.borderline_rescue_enabled ?? null,
      borderline_margin: seed.motion_qualification?.borderline_margin ?? null,
      suppression_verification_rate: seed.motion_qualification?.suppression_verification_rate ?? null,
      spatial_alignment: structuredClone(seed.motion_qualification?.spatial_alignment || {}),
      pipeline: structuredClone(seed.motion_qualification?.pipeline || {}),
    },
    zones: structuredClone(seed.zones || []),
    onvif: {
      enabled: seed.onvif?.enabled || false,
      transport: seed.onvif?.transport ?? "pullpoint",
      host,
      port: seed.onvif?.port || 8000,
      username: seed.onvif?.username || "",
      password: clearMaskedSecret(seed.onvif?.password),
    },
  };
}

// A stream URL whose saved password (sent as SECRET_PLACEHOLDER) shows as
// bullets. The stored value keeps the placeholder so the server restores the
// saved password; typing into the bullets replaces it, and only bullets that
// came from the shown value's masks (not ones the person types) can stand for
// a saved secret. When that mapping changes the text under the caret, the
// caret is put back where the person was typing instead of jumping to the end
// of the controlled input.
function SecretUrlInput({ id, value, onChange }) {
  const input = useRef(null);
  const caret = useRef(null);
  const display = secretUrlDisplayValue(value);
  const hint = secretUrlHint(value);
  useLayoutEffect(() => {
    const element = input.current;
    const position = caret.current;
    caret.current = null;
    if (position === null || !element || element.ownerDocument.activeElement !== element) return;
    element.setSelectionRange(position, position);
  });
  const change = (event) => {
    const element = event.target;
    const edit = secretUrlEdit(element.value, element.selectionStart, value);
    if (edit.display !== element.value) {
      // Write the mapped text now so React's controlled-value check finds the
      // DOM already in step (even when the stored value did not change).
      element.value = edit.display;
      element.setSelectionRange(edit.caret, edit.caret);
      caret.current = edit.caret;
    }
    onChange(edit.value);
  };
  return <>
    <input ref={input} id={id} value={display} spellCheck={false} autoComplete="off" aria-describedby={hint ? `${id}-hint` : undefined} onChange={change} />
    {hint ? <small id={`${id}-hint`} className="settings-help">{hint}</small> : null}
  </>;
}

export function CameraStreamsEditor({ camera, onChange }) {
  return <section className="sub-panel camera-stream-panel" aria-labelledby={`camera-stream-title-${camera.id}`}>
    <h3 id={`camera-stream-title-${camera.id}`} className="section-heading-with-icon"><Camera size={16} />Streams</h3>
    <div className="field-row stream-field-row camera-stream-url-fields">
      <div className="stream-field">
        <div className="stream-field-head">
          <label htmlFor={`main-stream-${camera.id}`}>Main Stream URL</label>
          <label className="stream-record-toggle"><input type="checkbox" checked={camera.record} onChange={(event) => onChange(["record"], event.target.checked)} /> Record</label>
        </div>
        <SecretUrlInput id={`main-stream-${camera.id}`} value={camera.stream_url} onChange={(value) => onChange(["stream_url"], value)} />
      </div>
      <div className="stream-field">
        <div className="stream-field-head">
          <label htmlFor={`sub-stream-${camera.id}`}>Live/Sub Stream URL</label>
          <label className="stream-record-toggle"><input type="checkbox" checked={camera.record_sub || false} onChange={(event) => onChange(["record_sub"], event.target.checked)} /> Record</label>
        </div>
        <SecretUrlInput id={`sub-stream-${camera.id}`} value={camera.live_stream_url} onChange={(value) => onChange(["live_stream_url"], value)} />
      </div>
      <div className="stream-field">
        <label className="stream-record-toggle" title="Same files and segment length; each segment stays readable while it is being written and after an unclean stop. Applies to new segments. Saving this reloads all cameras, like changing Record."><input type="checkbox" checked={camera.recording_fragmented || false} onChange={(event) => onChange(["recording_fragmented"], event.target.checked)} /> Fragmented recording segments</label>
      </div>
    </div>
  </section>;
}

export function CameraOnvifEditor({ camera, onChange }) {
  const update = (field, value) => onChange(["onvif", field], value);

  return <section className="sub-panel camera-onvif-panel" aria-labelledby={`camera-onvif-title-${camera.id}`}>
    <div className="camera-onvif-heading">
      <h3 id={`camera-onvif-title-${camera.id}`} className="section-heading-with-icon"><Radio size={16} />ONVIF</h3>
      <label className="check-field"><input type="checkbox" checked={camera.onvif?.enabled || false} onChange={(event) => update("enabled", event.target.checked)} /> Enabled</label>
    </div>
    <div className="onvif-field-grid">
      <label>Host<input value={camera.onvif?.host || ""} onChange={(event) => update("host", event.target.value)} /></label>
      <label>Port<input type="number" value={camera.onvif?.port || 8000} onChange={(event) => update("port", Number(event.target.value))} /></label>
      <label>Username<input value={camera.onvif?.username || ""} onChange={(event) => update("username", event.target.value)} /></label>
      <label>Password<input type="password" value={secretInputValue(camera.onvif?.password)} placeholder={secretInputHint(camera.onvif?.password)} onChange={(event) => update("password", event.target.value)} /></label>
    </div>
    <label>Event transport
      <select value={camera.onvif?.transport ?? "pullpoint"} onChange={(event) => update("transport", event.target.value)}>
        <option value="pullpoint">PullPoint (default)</option>
        <option value="push">Push</option>
      </select>
    </label>
    {camera.onvif?.transport === "push" && <>
      <div className="onvif-field-grid">
        <label>Renewal strategy
          <select value={camera.onvif.push_renewal_profile ?? "auto"} onChange={(event) => update("push_renewal_profile", event.target.value)}>
            <option value="auto">Auto (default)</option>
            <option value="standard">Standard</option>
            <optgroup label="Manual · isolated testing only">
              <option value="subscription_idx">Subscription index</option>
              <option value="notification_idx">Notification index</option>
              <option value="tapo_path">Tapo path</option>
            </optgroup>
          </select>
        </label>
        <label>Lease duration
          <select value={camera.onvif.push_lease_seconds ?? "auto"} onChange={(event) => update("push_lease_seconds", event.target.value === "auto" ? "auto" : Number(event.target.value))}>
            <option value="auto">Auto (default)</option>
            {[105, 300, 600].map(seconds => <option key={seconds} value={seconds}>{seconds} seconds</option>)}
          </select>
        </label>
      </div>
      <p className="settings-help">
        Auto renews only recognized subscriptions. After failed renewals it lets one lease expire before trying again.
        Automatic duration starts at 105 seconds and requires delivery and renewal evidence before requesting longer leases.
      </p>
      {["subscription_idx", "notification_idx", "tapo_path"].includes(camera.onvif.push_renewal_profile) &&
        <p role="alert">Experimental profile. Verify subscription isolation on a spare camera before use. Renewing a shared identifier could affect another subscriber.</p>}
      <p className="settings-help">
      Push needs an HTTP callback from the camera to this server on the shared Push port (dynamic by default).
      The link stays unverified until the first valid notification arrives.
      </p>
    </>}
    <label className="check-field">
      <input type="checkbox" checked={camera.doorbell?.enabled || false} disabled={!camera.onvif?.enabled} onChange={(event) => onChange(["doorbell", "enabled"], event.target.checked)} />
      This camera is a doorbell
    </label>
    {camera.doorbell?.enabled ? <label className="camera-doorbell-notify">Doorbell notifications
      <select value={camera.doorbell?.notify || "always"} onChange={(event) => onChange(["doorbell", "notify"], event.target.value)}>
        <option value="always">Always notify</option>
        <option value="motion">Follow motion-only rules</option>
        <option value="never">Only when an object qualifies</option>
      </select>
    </label> : null}
    <p className="settings-help">A button press ({(camera.doorbell?.topics || ["RuleEngine/MyRuleDetector/Visitor"]).join(", ")}) opens an incident, even when nobody is detected. Many cameras send doorbell events without having a button, so enable this only on a real doorbell.</p>
  </section>;
}

export function LiveViewFramingEditor({ camera, onChange }) {
  const [source, setSource] = useState(camera.live_stream_url ? "live" : "main");
  const [previewRevision, setPreviewRevision] = useState(() => Date.now());
  const framing = normalizedLiveFraming(camera, source);
  const sourceName = source === "main" ? "Main" : "Sub";
  const update = (field, value) => onChange(["live_view", source, field], value);
  const lens = camera.live_view?.lens || {};
  const fisheye = lens.projection === "fisheye";
  const panorama = lens.projection === "panorama";
  const updateLens = (field, value) => onChange(["live_view", "lens", field], value);

  useEffect(() => {
    setSource(camera.live_stream_url ? "live" : "main");
    setPreviewRevision(Date.now());
  }, [camera.id]);

  return <section className="live-framing-editor" aria-labelledby={`live-framing-title-${camera.id}`}>
    <div className="live-framing-heading">
      <div>
        <h3 id={`live-framing-title-${camera.id}`} className="section-heading-with-icon"><Crop size={16} />Live view framing</h3>
      </div>
    </div>
    <div className="live-framing-workspace">
      <div className="live-framing-preview" style={liveFramingStyle(camera, source)}>
        <img
          key={`${camera.id}:${source}:${previewRevision}`}
          src={appUrl(`/api/cameras/${encodeURIComponent(camera.id)}/snapshot.jpg?source=${source}&t=${previewRevision}`)}
          alt={`${camera.name} ${sourceName} stream framing preview`}
        />
        <span>{sourceName} preview</span>
      </div>
      <div className="live-framing-controls">
        <div className="segmented live-framing-source" role="group" aria-label="Stream to frame">
          <button type="button" className={source === "main" ? "active" : ""} aria-pressed={source === "main"} onClick={() => setSource("main")}>Main</button>
          <button type="button" className={source === "live" ? "active" : ""} aria-pressed={source === "live"} onClick={() => setSource("live")} disabled={!camera.live_stream_url}>Sub</button>
        </div>
        <h4>Framing controls</h4>
        <label className="live-framing-field live-framing-fill"><span>Tile fill</span>
          <select value={framing.fit} onChange={(event) => update("fit", event.target.value)}>
            <option value="cover">Fill frame (crop edges)</option>
            <option value="contain">Fit entire image</option>
          </select>
        </label>
        <section className="live-framing-focus" aria-labelledby={`live-framing-focus-${camera.id}`}>
          <h5 id={`live-framing-focus-${camera.id}`}>Focus</h5>
          <div>
            <label><span>Horizontal (%)</span><input type="number" size="5" min="0" max="100" step="1" value={Math.round(framing.focalX)} onChange={(event) => update("focal_x", Number(event.target.value))} /></label>
            <label><span>Vertical (%)</span><input type="number" size="5" min="0" max="100" step="1" value={Math.round(framing.focalY)} onChange={(event) => update("focal_y", Number(event.target.value))} /></label>
          </div>
        </section>
        <label className="live-framing-field"><span>Display zoom (×)</span><input type="number" size="5" min="1" max="3" step="0.05" value={framing.zoom.toFixed(2)} onChange={(event) => update("zoom", Number(event.target.value))} /></label>
        <h4>Lens</h4>
        <label className="live-framing-field live-framing-fill"><span>Picture shape</span>
          <select value={fisheye ? "fisheye" : panorama ? "panorama" : "standard"} onChange={(event) => updateLens("projection", event.target.value)}>
            <option value="standard">Standard</option>
            <option value="fisheye">Round fisheye (flatten when viewing)</option>
            <option value="panorama">Wide panorama strip (flatten when viewing)</option>
          </select>
        </label>
        {fisheye || panorama ? <>
          <label className="live-framing-field"><span>Field of view (°)</span><input type="number" size="5" min="90" max="220" step="1" value={lens.fov_degrees ?? 180} onChange={(event) => updateLens("fov_degrees", Number(event.target.value))} /></label>
          {fisheye ? <label className="live-framing-field"><span>Circle radius (% of width)</span><input type="number" size="5" min="10" max="100" step="0.5" value={lens.radius ?? 50} onChange={(event) => updateLens("radius", Number(event.target.value))} /></label> : <label className="live-framing-field"><span>Vertical field of view (°, blank = automatic)</span><input type="number" size="5" min="20" max="180" step="1" value={lens.vertical_fov_degrees ?? ""} onChange={(event) => updateLens("vertical_fov_degrees", event.target.value === "" ? null : Number(event.target.value))} /></label>}
          <p className="settings-help">Live view and Timeline playback show a flattened picture you can drag to look around. Recordings, snapshots and detection keep the picture as the camera sends it. The framing controls above apply only to that picture.</p>
        </> : null}
      </div>
    </div>
  </section>;
}

export function defaultCameraMotionQualification() {
  return {
    mode: "inherit",
    sensitivity: "inherit",
    stationary_object_tolerance: "inherit",
    illumination_filter_enabled: null,
    frame_width: null,
    visual_backup_grace_seconds: null,
    visual_backup_min_score: null,
    visual_backup_min_consecutive: null,
    visual_backup_cooldown_seconds: null,
    visual_backup_max_triggers_5m: null,
    borderline_rescue_enabled: null,
    borderline_margin: null,
    suppression_verification_rate: null,
    spatial_alignment: {},
    pipeline: {
      qualification: null,
      observation: null,
      fusion: null,
    },
  };
}

export function cameraMotionQualificationInherited(qualification) {
  const value = qualification || {};
  const alignment = value.spatial_alignment || {};
  const pipeline = value.pipeline || {};
  return (
    (value.mode == null || value.mode === "inherit")
    && (value.sensitivity == null || value.sensitivity === "inherit")
    && (value.stationary_object_tolerance == null || value.stationary_object_tolerance === "inherit")
    && value.illumination_filter_enabled == null
    && value.frame_width == null
    && value.visual_backup_grace_seconds == null
    && value.visual_backup_min_score == null
    && value.visual_backup_min_consecutive == null
    && value.visual_backup_cooldown_seconds == null
    && value.visual_backup_max_triggers_5m == null
    && value.borderline_rescue_enabled == null
    && value.borderline_margin == null
    && value.suppression_verification_rate == null
    && (alignment.mode == null || alignment.mode === "auto")
    && Number(alignment.confidence ?? 0) === 0
    && Number(alignment.scale_x ?? 1) === 1
    && Number(alignment.scale_y ?? 1) === 1
    && Number(alignment.offset_x ?? 0) === 0
    && Number(alignment.offset_y ?? 0) === 0
    && pipeline.qualification == null
    && pipeline.observation == null
    && pipeline.fusion == null
  );
}
