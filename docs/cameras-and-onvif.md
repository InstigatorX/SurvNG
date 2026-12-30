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
| **Main stream history** / **Substream history** | `retention.main_days` / `retention.live_days` | global | Per-camera override of recording retention |
| ONVIF **Enabled** | `onvif.enabled` | `false` | Subscribe to camera events |
| **Event transport** | `onvif.transport` | `pullpoint` | Choose `pullpoint` or `push` for this camera |
| **Host**, **Port**, **Username**, **Password** | `onvif.host`, `onvif.port`, `onvif.username`, `onvif.password` | port `8000` | Empty host, user name and password are filled from the main stream URL |
| **This camera is a doorbell** | `doorbell.enabled` | `false` | Treat configured topics as button presses (requires ONVIF) |
| **Doorbell notifications** | `doorbell.notify` | `always` | `always`, `motion` (follow motion-only rules) or `never` (only when an object qualifies) |
| **Send incident notifications** | `incident_notifications_enabled` | `true` | Publish this camera's incidents to Home Assistant and MQTT |
| **Incident eligibility** | `require_incident_zone` | `null` (inherit) | `true` = Zones, `false` = Zones + Full Frame |

Per-camera motion keys (`motion_qualification`) are in [Motion triggers and validation](adaptive-motion.md). Stationary-object keys and zone keys are in [Detection settings](detection-settings.md).

**Auto-detect** posts the ONVIF host, port and credentials to `POST /api/config/probe`, reports whether ONVIF is reachable and which capabilities it advertises, and ticks ONVIF **Enabled** when it is reachable.

## Stream roles

- The main stream (`stream_url`) is recorded by stream copy and supplies the high-resolution frames used to confirm and refine detections.
- The live stream (`live_stream_url`, or `stream_url` when none is set) feeds live view, the fresh-frame check after a trigger, and EMA motion analysis.
- After a trigger, a fresh live frame gives a fast provisional check; the main recording supplies temporal confirmation and normally the incident cover. See [Incident evidence data path](incident-evidence-data-path.md).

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

SurvNG defaults to **PullPoint** for new and existing cameras. It renews the 10-minute subscription (`PT10M`) ahead of expiry. Each pull waits up to 5 seconds. Failed subscriptions are retried with a backoff from 2 to 60 seconds.

To try **Push** on one camera, enable ONVIF in its camera settings, select **Push** under **Event transport** and save. In JSON, set `"transport": "push"` inside that camera's `onvif` object. Saving a transport change reloads all camera workers.

Push uses WS-BaseNotification. The camera must be able to POST directly to the SurvNG host's LAN address on a shared TCP port. Cameras using the same local LAN address share one receiver. Each subscription has its own callback path, source check and 32-batch queue. A full queue returns HTTP 503. Set `SURVNG_ONVIF_PUSH_PORT` in the service environment to a free TCP port for a fixed firewall rule. The default, `0`, assigns a port when the first route opens. The last route releases it. A successful subscription can stay disconnected in status until the first valid notification arrives. Check the ONVIF Inspector for delivery. SurvNG keeps the selected transport on retries. Select **PullPoint** and save to switch back.

The receiver admits up to 12 simultaneous requests from a single-route camera to accommodate initialization bursts. Multiple routes sharing a source keep a four-request limit per route. Within the 256-connection receiver cap, shared sources can use up to 32 extra request-line slots across the receiver. Overflow clients have 250 ms to identify their route. This lets a sibling get through a burst even when the first route is full. A larger burst can still exhaust these slots or the global cap. Per-route limits scale down on large fleets while shared sources retain pre-routing headroom. Per-route processing stays ordered and the queue still holds at most 32 batches. In shared Inspector metrics, `rejected_no_route`, `rejected_source_limit` and `rejected_global_limit` split `rejected_connections` by cause. After admission, `rejected_route_lookup` and `rejected_route_limit` track unknown paths or mismatched peers and overloaded routes. A refused connection alone does not establish event loss.

By default Push requests a 105-second lease (`PT105S`) and follows the lifetime the camera grants. If a subscription or renewal request loses its reply, the camera may still hold a slot. While waiting for a possible lease to expire, the worker continues accepting callbacks at the existing URL. A pending renewal extends the callback window without extending the confirmed lease.

The Inspector shows **subscribed** before the first callback, **verified** after delivery and **quiet** after 105 seconds without another callback. A successful renewal alone cannot refresh that evidence. Quiet periods do not trigger reconnection. **Uncertain** means the listener is retaining a callback route during lease recovery. **Down** means there is no active confirmed lease or recovery window.

The Push listener accepts callbacks at a random URL and checks the source against the IP used for the camera's ONVIF connection. A quiet camera stays connected after its first callback while the lease is valid. When the camera returns a subscription-specific manager, the worker keeps processing callbacks during renewal and requests release on shutdown. If the manager address is ambiguous, the worker lets the lease expire before subscribing again. A settings reload can leave that camera slot occupied until expiry.

When a manager reload replaces camera workers, SurvNG keeps compatible Push listeners and their callback URLs alive. The camera ID, ONVIF settings, button recognition, rate limits and cache directory must match. A display name or alert preference change can still replace the worker. The listener remains eligible for transfer because neither change alters how the camera reports motion. The same protection applies to individual motion worker replacements after fleet startup. Disabling a camera or detection stops its listener.

SurvNG keeps camera time and receipt time separate. Consecutive topics with the same camera timestamp and receipt share one timing decision. A repeated camera timestamp in a later callback uses receipt time. When the camera clock moves backwards or jumps to a different time base, SurvNG uses receipt time while the estimate settles. Compatible transfers preserve this clock history. ONVIF reports enter the existing motion pipeline, where the configured EMA backup continues to operate.

Before acknowledging a POST, SurvNG reserves space for every notice in that request. The listener allows 128 outstanding notices across queued batches, active callbacks and parked transitions, including work carried across lease changes. The receiver also limits queued batches to 32. If a whole batch cannot fit, it returns HTTP 503 without consuming any of it. Some cameras may never retry. A successful HTTP 202 means admission into memory. It cannot guarantee a recording or survival of a process failure.

During handoff, SurvNG replays motion transitions and doorbell presses in order with their original receipt times once the replacement can accept motion. Replay may precede recorder startup and the first frame. The three-second deadline covers manager preflight. It does not limit the duration of replay or the entire restart. Discards from the parked queue count toward `push_handoff_dropped`. Check `push_handoffs`, `push_handoff_pending` and `push_handoff_queued` in Inspector diagnostics. Before shutting down the active manager, SurvNG blocks new dispatch and gives in-flight callbacks a shared three-second deadline. If that deadline expires, the reload is refused, the original routes reopen for dispatch and `push_handoff_timeouts` increments. Retry the save once callbacks catch up. The receiver remains bounded and can return HTTP 503 when full.

A failed capture start leaves the adopted listener and its bounded queue on the failed worker. Check `push_handoff_retry_pending` and retry camera start after correcting the capture problem. A successful retry or compatible rollback drains the queue once. Turning off detection or stopping the camera intentionally discards pending events and resets Push history. Compatible transfers retain camera clock samples and doorbell cooldown and rate limits. The server timestamps each validated Push batch at admission. Dispatch delays do not change the receipt time supplied to motion detection or the spacing between presses.

For planned changes to credentials, endpoint or button recognition, SurvNG closes admission to the old identity and waits for its accepted work to finish before shutting it down. A drain timeout refuses the edit and reopens the incumbent route. The drain and compatible callback waits share the manager preflight deadline. To revoke immediately, disable the camera or Push before changing credentials. Explicit shutdown and detection disable stop delivery and account for discarded notices. Events never transfer between identities.

Inspector exposes `push_flow` per Push listener. At each snapshot, `accepted` equals `delivered` plus `filtered`, `discarded` and `pending`. Delivered means the callback returned without error or explicit refusal. Filtered includes duplicates, non-transitions and explicit callback refusals. The discard counters distinguish receiver cleanup, parked work, interrupted dispatch and errors. The most recent `last_retired_push_flow` records the reason and counts at stop time, with a process limit of 256 camera IDs. An abandoned callback may finish after that snapshot. The process counters continue to track completion.

Use `high_water`, `oldest_ms`, `last_resume_ms` (first refusal to next admission), `worker_waits`, `drained` and `drain_timeouts` to distinguish bottlenecks. Worker waits count ready turns that encountered contention. Route-limit, full batch queue, exhausted notice budget, retiring and closed-lease refusals have separate counters. A pre-HTTP source-limit close has no known route and appears only in the shared counters.

When a listener really must be replaced, the new Push listener waits for its predecessor to finish and for any unreleased lease to expire. A successful subscription-specific Unsubscribe removes the delay. This protection applies within one process for the same camera ID and normalized ONVIF host, including port changes. A port edit shares the delay without granting authority to manage the prior subscription. It does not survive a service restart or a change to that key. Other camera IDs on the same NVR can proceed independently.

Push callbacks are unavailable between closing the old route and opening the new one. With 590 seconds left on an unreleased lease, that can mean 590 seconds without Push events. Inspector diagnostics show `push_waiting_for_owner` while the previous worker finishes, `push_holdoff_seconds` for remaining lease time once ownership passes, and `push_callback_wait_seconds` for elapsed startup waiting time. A worker that never returns can block its replacement indefinitely.

For a live Push lease, the Inspector state field `push_manager_decision` explains how SurvNG interpreted the parsed subscription reference. It is null outside a live lease. HTTP port 80 and HTTPS port 443 may be explicit or omitted. SurvNG preserves the returned address when sending Renew or Unsubscribe.

* `scoped_header`, `scoped_query` or `scoped_path` identifies how SurvNG selected a subscription-specific manager. Check `renewal_attempts`, `renewals`, `renewal_errors` and `renewal_not_started` separately to confirm what actually happened.
* `missing_address`, `untrusted_endpoint`, `scheme_mismatch`, `port_mismatch`, `unsupported_parameters`, `pullpoint_path` or `invalid_reference` means the listener could not safely use the manager.
* `unscoped_query`, `unscoped_parameters` or `unscoped_path` means no recognized identifier distinguished this lease. SurvNG keeps accepting callbacks until expiry and skips both management operations. These decisions alone cannot establish whether the camera supports renewal.

SurvNG uses the same subscription rules for every camera. If a configuration from an experimental build contains `onvif.push_renewal_profile`, the standard value is accepted and omitted on save. Other values require review before upgrading. Remove that setting only after confirming you want standard scoped management. An unscoped reference will expire and be replaced.

Set `onvif.push_lease_seconds` per camera to 105 (default), 300 or 600. Subscribe and Renew request this duration. Check `push_requested_seconds` alongside `granted_seconds` in the Inspector. A shorter paired camera grant controls the next deadline. After an ambiguous reply SurvNG reserves the potentially occupied slot for at least the requested interval. Longer requests can delay recovery and keep a camera slot occupied after shutdown. The quiet threshold stays at 105 seconds. A longer request does not enable vendor renewal.

A new Push subscription with a termination time alone keeps the original reservation. Only paired camera times establish the granted duration. SurvNG counts a Push renewal only when the camera response extends the current grant. If the camera omits its current time, the change in the termination time must establish the extension. A listener finishing its shutdown applies the same rule to the exclusion deadline without claiming another active renewal.

Push subscriptions share a deadline scheduler. Separate pairs of workers handle discovery and subscription, renewal, cleanup and event dispatch. The receiver places each ready camera at the back of the queue after one batch. Only one batch per camera can be in delivery at a time. When both dispatch workers are occupied and a route has waited 10 ms, the scheduler can add temporary dispatch workers up to a total of four. They retire after one second idle. Four simultaneous stalls can still block other routes. Lease processing continues independently. A renewal that has not started by lease expiry is skipped. A renewal in flight still finishes before release.

PullPoint keeps its existing worker per camera. Both transports use the same notification decoder. Selecting Push does not enable automatic fallback.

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
