# Detection settings

This page lists the settings under **Admin → Detection** and the zone rules that decide which detections become incidents. It supports the [Motion & detection](guide/motion-detection.md) and [Zones](guide/zones.md) guide pages. Keys are under `detector` in `config.json` unless shown otherwise.

| Detection tab | Reference |
| --- | --- |
| **Object Detection** | This page; model loading in [Automatic detector model settings](detector-model-settings.md) |
| **Camera Routes** | [Camera routes](#camera-routes) below |
| **Depth Estimation** | [Depth estimation](#depth-estimation) below |
| **Smart Search** | [Smart Search](semantic-search.md), including [Fast search days](semantic-search.md#search-speed-and-memory) |
| **Motion Validation** | [Motion triggers and validation](adaptive-motion.md) |
| **Faces** | [People and face capture](people-rebuild.md#face-capture) |
| **Speech** | [Speech detection and transcription](speech-detection.md) |

## Object Detection

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Detector enabled** | `enabled` | `false` | Run object detection |
| **Backend** | `backend` | `openvino` | `openvino` (OpenVINO / ONNX) or `coreml` (Mac) |
| **OpenVINO Device** | `device` | `CPU` | OpenVINO device for the object model |
| **Parallel detectors** | `object_worker_count` | `2` | Independent object-detector workers (1–4) |
| **Recorded decode processes** | `recorded_decode_max_processes` | `2` | Decoders for recorded-frame refinement |
| **Incident confidence** | `confidence_threshold` | `0.45` | Confidence a single detection must reach |
| **Candidate confidence** | `event_candidate_confidence_threshold` | `0.25` | Weaker detections kept only as temporal evidence; they need at least three consistent frames |
| **Object confirmation** | `event_confirmation_frames` | `2` | Recorded samples that must agree on the label (1–5). Refinement stops once confirmation is met. |
| **Refinement window** | `event_refinement_stages` | Full | Recorded-frame sampling stages: Full, Compact, Tight or custom |
| **Refinement retry budget** | `event_refinement_retry_seconds` | `24` | Seconds spent waiting for finalized recordings |
| **Incident eligibility** | `require_incident_zone` | `true` | Site default; see [Zone rules](#zone-rules) |
| **Per-object confirmation and confidence** | `event_class_confirmation_frames`, `event_class_confidence_thresholds` | empty | Per-label overrides of the two values above |
| **Pick the best cover after activity ends** | `best_cover_pass_enabled` | `false` | After the activity window closes, sample it at a low rate and replace the cover only with a clearly better main-recording view. No new alert is sent. |
| **Best cover frames** | `best_cover_max_frames` | `12` | Most frames checked per incident window |
| | `scene_confirmation_confidence_threshold` | `0.45` | Confidence a stored observation needs to count as a confirmed object rather than an uncertain one |

Changes to confidence, confirmation, refinement and the site's incident eligibility apply without restarting cameras or detectors. Model, backend, device and worker changes rebuild the detector workers. A camera's own **Incident eligibility** is part of the camera definition, so changing it reloads the cameras. See [Configuration application](configuration-application.md).

## Zone rules

Zones are `cameras[].zones[]`. Points are normalized to 0–1 of the frame. An object's position is the bottom centre of its box.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Name**, **Color** | `name`, `color` | | Display only |
| **Motion** | `exclude_from_ema`, `motion_incidents` | Report | **Report** (both default); **Detect** (`motion_incidents: false`): motion still feeds visual motion analysis and helps find objects, but never opens a motion incident by itself; **Ignore** (`exclude_from_ema: true`): motion is removed from visual motion analysis and never makes a motion incident |
| **Objects** | `behavior` | `incident` | **Report** (`incident`), **Ignore** (`ignore`) or **No Effect** (`none`) |
| **Object Classes** | `object_classes` | empty (all) | Labels the zone applies to |
| **Confidence** | `confidence_threshold` | none | Threshold for matching objects inside the zone, in place of the label's threshold |
| **HA/MQTT Notifications** | `notifications_enabled` | `true` | Allow Home Assistant and MQTT incident notifications for this zone |
| **Enabled** | `enabled` | `true` | Disabled zones are ignored |
| (config only) | `min_depth_m`, `max_depth_m` | none | Optional depth band; an object in the zone outside the band is not admitted by it |

Eligibility for each detected object:

- A camera with no enabled zones uses the whole frame at the label's confidence.
- An object in an **Ignore** zone whose classes match is never eligible.
- With **Zones** (`require_incident_zone: true`) and at least one **Incident** zone on the camera, only objects inside a matching Incident zone are eligible, at the zone's confidence if set.
- With **Zones + Full Frame** (`false`), objects anywhere are eligible at the label's confidence, and an Incident zone can also admit objects at its own lower confidence.
- An Incident zone that lists classes decides what counts inside it in both modes: a car in a person-only zone is not eligible there. This holds wherever eligibility is used, so in **Zones + Full Frame** mode such a car no longer alerts, triggers HomeKit or counts for temporal rescue, and a box with unknown alignment is not admitted blind.
- A camera's **Incident eligibility** (`cameras[].require_incident_zone`) overrides the site value; `null` inherits.

Zone changes are saved through `PUT /api/config/cameras/{id}/zones` and apply without restarting the camera.

### Object and motion incidents

Each zone has two switches: whether **objects** count (**Objects**, `behavior`: `incident` counts them, `ignore` does not, for its listed classes or all) and whether **motion** counts (**Motion**, `exclude_from_ema`). Below, an Incident zone counts objects and an Ignore zone ignores them. An incident's `kind` is:

- `object` when a qualifying object is present: eligible by the rules above, at or above its threshold, and moving rather than parked or standing still;
- `motion` when SurvNG validated motion where motion counts, and no qualifying object explains it;
- `doorbell` or `speech` for a doorbell press or speech with no qualifying object.

Motion counts in Incident zones (whatever classes they list) and, in **Zones + Full Frame** mode or on a camera with no zones, everywhere else, including Ignore zones that ignore only objects. It never counts in a zone whose **Motion** is **Ignore** or **Detect**, and not outside the Incident zones when an Incident zone is required. A motion area is placed by its bottom centre, like an object.

| Where | What | Result |
| --- | --- | --- |
| Ignore objects zone | motion, or an ignored object moving | motion incident |
| Ignore objects zone | an object it does not ignore | object incident, if eligible where it is |
| Incident zone | motion alone, or an object it does not list | motion incident |
| Incident zone | an object it lists | object incident |
| Ignore motion zone (Motion Ignore, Objects Report) | motion alone | nothing |
| Ignore motion zone | an object, found by motion elsewhere | object incident |
| Detect zone | motion alone, or an object it does not count | nothing |
| Detect zone | an object it counts, found by motion there or elsewhere | object incident |
| Ignore motion & objects zone | anything it ignores | nothing |
| Outside zones, Zones + Full Frame or no zones | motion / an object | motion incident / object incident |
| Outside zones, Zones required | anything | nothing |

Where zones overlap, ignoring wins for what it ignores, and for motion Detect wins over Report. Use **Detect** where motion should help find objects but is too noisy to stand alone (a lawn in wind or snow); use **Ignore** for a spot that should never trigger at all (a pulsing light). A zone whose **Objects** is **Ignore** still counts its motion; set its **Motion** to **Ignore** as well to ignore both. A camera's own motion report that SurvNG did not validate makes nothing on its own. **Exclude motion-only incidents** (`integration_notifications.exclude_motion`) keeps motion incidents out of Home Assistant and MQTT notifications.

## Stationary objects and scene context

Under **Object Detection → Stationary objects & scene context** and on each camera's **Motion/Object** tab under **Things that don't move**. Camera values are `inherit` by default; the inherit option reads, for example, **Use global setting: Enforce**. All five apply without a restart.

| Interface label | Key | Default | Values |
| --- | --- | --- | --- |
| **Stationary object policy** | `motion_qualification.stationary_object_tolerance` | `balanced` | `low` (Light), `balanced` (Standard), `high` (Strong) |
| **Parked and fixed objects** | `object_activity_attribution` | `enforce` | `enforce`, `shadow`, `off` |
| **When a learned object is just sitting there** | `stationary_subject_presence` | `ignore` | `ignore` (Ignore it until it moves), `activity` (Count it anyway) |
| **People standing or sitting still** | `stationary_person_suppression` | `exempt` | `exempt` (Always count them), `suppress` (Ignore them like a parked car) |
| **Double-check a parked car before alerting** | `parked_double_check_seconds` | `5` | `0` (Off), `3`, `5`, `10`, `30` |

While the effective **Parked and fixed objects** value is `off`, the other three are disabled in Admin and their stored values are kept.

**Stationary object policy** controls EMA's rejection of confined shimmer and slow persistent motion before detection (Strong can also reject unusually slow or distant travel), and sets how long a subject must be known before it is scene context.

**Parked and fixed objects** runs after recorded object detection and again on confirmation frames. It separates an object that moved, appeared or entered a zone from one repeatedly seen at the same place across incidents.

- A subject becomes scene context only after it has been seen still at the same place in earlier incidents and has been known there for 3 minutes (Strong), 5 minutes (Standard) or 10 minutes (Light), measured at each event's own time. Until then it is admitted like any new subject, so a newly parked vehicle raises on every trigger for that long.
- The memory is durable per camera and survives restarts. A subject not seen for two hours is forgotten.
- A subject seen still at the same place in at least six earlier incidents is scene context whenever it shows no credible movement, zone entry or new appearance, even if it is not still enough to be learned again. Such a sighting keeps the subject remembered but does not move or extend what is remembered.
- A vehicle box that lies inside a remembered vehicle's box, shares three of its edges, still shows at least half of it, has the hidden part covered by another detection in the same frame, and whose vehicle was seen whole and still within the last 3 minutes, is judged as that remembered vehicle partly hidden. It keeps every movement, zone-entry and new-appearance check but never adds a sighting or moves the remembered box.
- With `enforce`, proven scene context is stored as evidence but does not label, establish or alert an incident. `shadow` records what would have happened without changing decisions. Uncertain evidence fails open.

**When a learned object is just sitting there** decides whether proven scene context may establish incidents and alerts (`activity`) or not (`ignore`). **People standing or sitting still** applies only to the `person` label; an exempt person is still recorded as scene context.

**Double-check a parked car before alerting** applies only while Parked and fixed objects is `enforce` and When a learned object is just sitting there is `ignore`. When the only support for an incident is a remembered parked vehicle at its own place, publication waits up to this many seconds for a clearer frame. A frame showing the vehicle still in place drops the incident (marked unconfirmed, unpublished zone alerts removed), and motion seen with it does not reopen it as a motion incident; a frame showing it leaving publishes at once; with no clearer frame it publishes when the time runs out. People, new arrivals, anything seen moving and incidents with any other support are never held. HomeKit motion still triggers at once. Each decision records the value it used.

Stored evidence records `scene_context_memory_known_seconds`, `scene_context_min_known_seconds` and `scene_context_occlusion_match`.

Fixed zones remain independent: a zone with **Objects** set to **Ignore** affects only its matching classes, while **Motion** set to **Ignore** removes all visual motion in the polygon, because EMA has no class information.

## Camera routes

**Camera Routes** (`camera_transition_routes`) describe physically plausible movement between cameras: `from_camera`, `to_camera`, `min_seconds` (0) and `max_seconds` (30), `bidirectional`, `enabled` and `name`. Direction follows event time. Routes strengthen the ordering of related-incident and investigation candidates but never establish identity by themselves. A confirmed object on a route also opens a short visual-backup window on the next camera; see [Motion triggers and validation](adaptive-motion.md#camera-ema-backup).

**Nearby-camera window** (`related_sequence_window_seconds`, default `30`) is how many seconds either side of an incident are searched for activity on other cameras.

## Depth estimation

**Detection → Depth Estimation** adds a monocular distance estimate to representative incident frames. Keys are under `detector.depth`.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Depth enrichment enabled** | `enabled` | `false` | Turn depth estimation on |
| **Depth Model** | `model_path` | | OpenVINO model path (container or host path). The model installer supplies `yolo26n-depth_openvino_model/yolo26n-depth.xml`. |
| **Depth Device** | `device` | `AUTO` | OpenVINO device |
| **Input Size** | `input_size` | `768` | Model input size (320–1280) |
| **Minimum Distance (m)** / **Maximum Distance (m)** | `min_distance_m` / `max_distance_m` | `0.05` / `150` | Range the model output represents |
| **Ignore Incidents Beyond (m)** | `max_incident_distance_m` | none | Objects estimated farther away are not eligible |
| **Store representative depth heatmap** | `store_heatmap` | `false` | Keep a small heatmap with incident evidence |

Monocular distance is an estimate, not a measurement. Check it against known distances before using a distance limit. **Depth-shadow health** in Health's detailed telemetry shows how depth would have affected motion attribution; it does not change admission. Changing the distance range, **Ignore Incidents Beyond (m)** or the heatmap setting replaces only the depth worker. Turning depth on or off, or changing its model, device or input size, reloads all cameras.
