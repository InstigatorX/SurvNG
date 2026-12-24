# Cameras and ONVIF reference

This page covers camera configuration keys, stream roles, ONVIF event handling, camera object reports and vendor behaviour. It supports the [Cameras](guide/cameras.md) and [Motion & detection](guide/motion-detection.md) guide pages.

## Camera settings

Each camera is an entry in `cameras[]` in `config.json`.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Name** | `name` | | Display name. **Generated Camera ID** on the Info tab shows the `id` derived from it. |
| **Main Stream URL** | `stream_url` | | Recorded stream. Scheme must be `rtsp`, `rtsps`, `http` or `https`. |
| **Record** (main) | `record` | `true` | Continuous recording of the main stream |
| **Live/Sub Stream URL** | `live_stream_url` | none | Lighter stream for live view and visual motion analysis |
| **Record** (sub) | `record_sub` | `false` | Also record the sub stream |
| **Fragmented recording segments** | `recording_fragmented` | `false` | Write fragmented MP4 segments, readable while open and after an unclean stop. Applies to new segments; saving reloads all cameras. |
| **Detect on main stream** | `detect_main_stream` | `false` | Run motion analysis and live checks on the main stream instead of the sub stream. See [Detecting on the main stream](#detecting-on-the-main-stream). Saving reloads all cameras. |
| **Main stream history** / **Substream history** | `retention.main_days` / `retention.live_days` | global | Per-camera override of recording retention |
| ONVIF **Enabled** | `onvif.enabled` | `false` | Subscribe to camera events |
| **Host**, **Port**, **Username**, **Password** | `onvif.host`, `onvif.port`, `onvif.username`, `onvif.password` | port `8000` | Empty host, user name and password are filled from the main stream URL |
| **This camera is a doorbell** | `doorbell.enabled` | `false` | Treat configured topics as button presses (requires ONVIF) |
| **Doorbell notifications** | `doorbell.notify` | `always` | `always`, `motion` (follow motion-only rules) or `never` (only when an object qualifies) |
| **Send incident notifications** | `incident_notifications_enabled` | `true` | Publish this camera's incidents to Home Assistant and MQTT |
| **Incident eligibility** | `require_incident_zone` | `null` (inherit) | `true` = Zones, `false` = Zones + Full Frame |

Per-camera motion keys (`motion_qualification`) are in [Motion triggers and validation](adaptive-motion.md). Stationary-object keys and zone keys are in [Detection settings](detection-settings.md).

**Auto-detect** posts the ONVIF host, port and credentials to `POST /api/config/probe`, reports whether ONVIF is reachable and which capabilities it advertises, and ticks ONVIF **Enabled** when it is reachable.

## Stream roles

- The main stream (`stream_url`) is recorded by stream copy and supplies the high-resolution frames used to confirm and refine detections.
- The live stream (`live_stream_url`, or `stream_url` when none is set) feeds live view, the fresh-frame check after a trigger, and EMA motion analysis. **Detect on main stream** moves the last two to the main stream.
- After a trigger, a fresh live frame gives a fast provisional check; the main recording supplies temporal confirmation and normally the incident cover. See [Incident evidence data path](incident-evidence-data-path.md).

### Detecting on the main stream

A camera's two streams are separate videos with separate clocks, so the time of a live sighting and the time of the same moment in the recording are both estimates. With `detect_main_stream` on, live frames come from the stream that is recorded. SurvNG finds the identical video packet in the recording and gives the live frame its recorded time.

- **It needs hardware decoding.** The main stream is decoded through VAAPI and shrunk to 1280 pixels on its longer side by the graphics chip. There is no CPU path. `hardware_acceleration: off` rules it out.
- **It opens a second reader of the main stream.** Without a relay such as go2rtc, that is one more connection to the camera.
- **It falls back to the sub stream.** That happens at once when the main stream cannot be decoded, and after a second failed try when it does not arrive or keeps dropping. Main is tried again after a minute, then less often, up to once an hour, while detection stays on the sub stream.
- **Moving from one stream to the other restarts motion analysis.** Motion under way at that moment can open a second incident.
- **Without a matching packet**, for example while the main stream is not being recorded, frames carry the time their video arrived.

`./survngctl status` shows the stream in use, the reason when it is not main, and how many frames were timed by the recording (`cameras[].live_frames`).

## Lens projection

`cameras[].live_view.lens` describes a non-flat picture. It affects only Live and Timeline display, which flatten the picture in the browser; recordings, snapshots, exports and detection keep the camera's picture. Saving it does not restart the camera.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Picture shape** | `projection` | `standard` | `standard`, `fisheye` (round image circle) or `panorama` (stitched strip) |
| **Field of view (°)** | `fov_degrees` | `180` | Angle the circle, or the panorama width, covers (90–220) |
| **Circle radius (% of width)** | `radius` | `50` | Fisheye circle radius |
| | `center_x`, `center_y` | `50`, `50` | Fisheye circle centre, as a percentage of frame width and height |
| **Vertical field of view (°, blank = automatic)** | `vertical_fov_degrees` | none | Panorama height angle; derived from the frame shape when empty |

Framing per stream is in `live_view.main` and `live_view.live`: `fit` (`cover` or `contain`), `focal_x`, `focal_y` (percent) and `zoom` (1–3).

## ONVIF events

SurvNG uses an ONVIF PullPoint subscription with a 10-minute lifetime (`PT10M`), renewed ahead of expiry. A short lifetime bounds how long an orphaned subscription can hold one of a camera's limited slots. Each pull waits up to 5 seconds. Failed subscriptions are retried with a backoff from 2 to 60 seconds.

A notice is treated as motion when its topic or payload names a semantic subject (below), its topic is a known unclassified detector topic, or the topic or payload contains `motion`, `cellmotion`, `person`, `vehicle`, `animal` or `alarm`. Explicit state fields (`State`, `IsMotion`, `IsPeople`, `IsVehicle`, `IsPet`, `IsTPSmartEvent`, `IsIntrusion`, `IsLineCross` and similar) decide start and stop; a false value ends the notice. Topic namespace prefixes are ignored when matching.

The **ONVIF Inspector** at `/onvif` shows each camera's subscription state and live events with their raw topic and `SimpleItem` values. Its data comes from `GET /api/onvif-inspector/events` and `GET /api/onvif-inspector/state`.

## Camera reports

Some camera notices name an object. SurvNG records these as camera reports, kept separate from its own detections.

| Topic or field | Category | Compatible model classes |
| --- | --- | --- |
| Topic ending `PeopleDetect`, `PersonDetect`, `HumanDetect`, `SmartMotionHuman` and similar | person | `person` |
| Topic ending `VehicleDetect`, `SmartMotionVehicle` and similar | vehicle | configured vehicle labels such as `car`, `truck`, `bus`, `motorcycle` |
| Topic ending `AnimalDetect`, `PetDetect` | animal | configured animal labels |
| Topic ending `DogCatDetect` (Reolink) | animal | `dog`, `cat` |
| Topic ending `FaceDetect` | face | `person`, `face` |
| Payload field `Class`, `ObjectClass`, `ObjectType` or `Classification` | the named class's category | the exact configured label; for a broad value such as `human`, the category's labels |

Line-crossing, intrusion and tamper describe behaviour, not an object, and stay generic motion.

An affirmative person, vehicle, animal or face report skips EMA validation of camera notices, because the camera has already classified the subject. SurvNG's detector still has to find an eligible object at its normal confidence, confirmation and zone rules. A camera report never adds object badges, filters, training labels or detected classes by itself.

The incident API carries reports in `camera_semantics.reports`. Each report has the original `topic`, the normalized `category`, an optional `reported_class`, and advisory `candidate_model_classes` (configured model labels that would agree with it; an empty list does not invalidate the report). Grouped incident reports add `source_event_id` and `source_created_at`. Use the existing object and class fields for SurvNG's own detections.

## Doorbell presses

With `doorbell.enabled`, a notice on one of `doorbell.topics` (default `RuleEngine/MyRuleDetector/Visitor`, the Reolink doorbell topic) opens an incident check even when nobody is detected. `doorbell.cooldown_seconds` (30) and `doorbell.max_per_5m` (5) bound a stuck or noisy button. Many cameras advertise doorbell topics without having a button, so SurvNG never infers a doorbell from the topic.

## Vendor notes

- Reolink: enable RTSP and ONVIF in the camera's network settings. Animal notices use `DogCatDetect`. Topic names vary by model and firmware; check them in the ONVIF Inspector.
- Tapo: detector topics such as `RuleEngine/TPSmartEventDetector/TPSmartEvent` and the `CellMotionDetector` variants name no class in the topic; `IsPeople`, `IsVehicle` and `IsPet` fields are recorded as reports but do not skip validation. Tapo cameras sometimes close a pull without answering, and sometimes repeat the newest message; SurvNG retries on the same subscription and ignores repeats that carry the same camera time.
- Dahua: Smart Motion Detection uses `SmartMotionHuman` and `SmartMotionVehicle`. IVS intrusion rules report `IsInside`. These cameras have few subscription slots.

Do not assume one vendor's topics apply to another. Unknown topics fall back to generic motion only when they contain a motion keyword.

## Runtime camera controls

**Start/Stop camera**, **Start/Stop recording** and **Start/Stop detection** on Live, the matching API calls and the Home Assistant `power`, `recording` and `detection` switches share one control state per camera. It is saved in `runtime_state.json` in the database directory and restored at startup; a missing or unreadable value means on.
