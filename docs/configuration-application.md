# Configuration application

This page explains what happens when Admin settings are saved: which changes apply in place, which restart one subsystem or camera, and which reload all cameras. It supports the [Admin](guide/admin.md) guide page.

SurvNG applies each saved change at the narrowest part of the running service that owns it. The `PUT /api/config` response says what happened:

| Field | Meaning |
| --- | --- |
| `apply_mode` | `unchanged`, `hot` (applied in place), `targeted` (some subsystems or cameras restarted), `manager_reload` (all cameras reloaded), `restart_pending` or `restart_required` (saved; the process must restart to apply it) |
| `hot_updated` | Settings applied in place |
| `subsystems_restarted` | For example `recorders`, `mqtt`, `semantic_search`, `speech`, `tracking_sessions`, `object_inference`, `face_inference`, `reid_inference`, `depth_inference`, or `camera:<id>` |
| `camera_workers_restarted`, `camera_ids_restarted` | Whether, and which, camera workers restarted |

## Applied in place

These do not restart cameras, ONVIF subscriptions, capture or recording:

- recording retention, per-camera retention and database retention;
- incident confidence, confirmation, refinement and the site's incident eligibility;
- stationary-object settings, site-wide and per camera;
- motion threshold values such as sensitivity, visual backup safeguards, double-check and borderline rescue, and **Simultaneous EMA cameras**;
- live view framing and lens, per-camera incident notifications, HomeKit, weather, the property view;
- event-clip windows, incident thumbnail display, playback cache, image storage format;
- sign-in, API tokens, trusted proxies, the AI provider, system review and integration notifications.

HTTPS settings are saved without restarting cameras, but take effect only when SurvNG restarts (**Restart with HTTPS** under **Admin → Users & Access → HTTPS certificates**).

Zone edits are saved through `PUT /api/config/cameras/{id}/zones` and applied to the running camera without a restart. Saving the camera order does not restart anything either.

## Targeted restarts

| Change | What restarts |
| --- | --- |
| Hardware acceleration or recording segment length | FFmpeg recorder processes only; refused while a media export is running |
| MQTT | The MQTT client and its workers |
| Smart Search | The semantic search generation |
| Speech, site-wide or per camera | Speech listeners |
| Object model, backend, output format, input layout or labels | Object detector workers and tracking sessions |
| Object device or worker count | Object detector workers |
| Face engine settings | The face inference worker |
| ReID models, devices or vehicle labels | The ReID worker |
| Depth distance range, incident distance limit or heatmap | The depth worker |
| Compiled model cache | All inference workers |
| Tracking settings except **Tracking detail** | Tracking sessions |
| Motion behavior, analysis pipeline, **Analysis size**, **Sample FPS**, **ONVIF background upkeep**, window values | Only the affected cameras' motion workers |

## Full reload

Everything else that is built into the camera workers reloads all cameras: stream URLs, **Record** and **Fragmented recording segments**, ONVIF and doorbell settings, camera name, adding or removing a camera, a camera's own **Incident eligibility**, **Tracking detail**, turning depth estimation on or off, or changing its model, device or input size, the FFmpeg path, and storage and database locations. Admin batches camera saves so a reload happens once per save.

The service keeps serving pages during a reload. A replacement camera fleet is admitted progressively, so an unreachable camera does not block the save. If an old camera does not stop within its deadline, SurvNG will not start a replacement beside it: the change is saved and the process restarts (`restart_pending`) under a supervisor such as systemd or Docker, or waits for a manual restart (`restart_required`).

## Failure and rollback

The configuration file is written atomically before a targeted change is applied. If any step fails, SurvNG undoes the steps already applied, in reverse order, and restores the previous file. A recorder change that fails restores the previous FFmpeg settings and per-camera recorder state. A full reload that cannot finish in the running process is handled as described above. A full reload is refused, with nothing saved and the cameras left running, while storage work or AI work (including a weekly System review) is active, or while other requests are still finishing; retry once it is done.

## Runtime camera controls

Start and stop of a camera, its recording and its detection (from Live, the API or Home Assistant) are not configuration. They are kept in `runtime_state.json` in the database directory, restored at startup and carried across reloads. See [Cameras and ONVIF reference](cameras-and-onvif.md#runtime-camera-controls).

## Code owners

| Component | Owns |
| --- | --- |
| `config_routes.py` | HTTP validation, secret masking, camera probes, response formatting |
| `TargetedConfigApplication` (`config_application.py`) | Classifying changes, applying subsystems in order, compensating on failure |
| `ManagerGenerationLifecycle` (`manager_reload.py`) | Full reload admission, persistence, publication and recovery |
| `CameraFleetLifecycle` | Camera admission, power changes and two-phase fleet stop |
| `RecordingLifecycle` | Recorder processes, indexer and watchdog, recorder cutover |
| `MqttLifecycle` | MQTT client generations |
| `InferenceLifecycle` | Detector, face, ReID and depth workers, tracking cutover, semantic search generations |
| `CameraControlService` | Runtime camera, recording and detection state |
