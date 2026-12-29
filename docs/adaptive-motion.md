# Motion triggers and validation

This page explains what starts object detection, how SurvNG's Enhanced Motion Analysis (EMA) validates or backs up camera notices, and the settings under **Admin → Detection → Motion Validation** and each camera's **Motion/Object** tab. It supports the [Motion & detection](guide/motion-detection.md) guide page. Motion processing only decides when the object detector runs; it never classifies objects.

## Motion behaviors

**What starts object detection?** sets `motion_qualification.mode` and the evidence-fusion stage in `motion_qualification.pipeline.fusion`. A camera's own value overrides the global one; `inherit` (**Use global setting**) follows it.

| Interface label | `mode` | What can start detection | Extra CPU |
| --- | --- | --- | --- |
| **Camera only** | `camera` (fusion bypassed) | Every ordinary ONVIF notice, and manual tests | None |
| **Camera + EMA validation** | `camera` (EMA validator) | ONVIF notices that EMA confirms, and manual tests | Continuous EMA plus a short wait |
| **Camera + EMA backup** | `camera_rescue` (default) | ONVIF notices, and persistent EMA motion when the camera stays silent | Continuous EMA |
| **EMA only** | `adaptive` | EMA motion, and manual tests | Continuous EMA |

A fusion stage created outside the guided editor shows as **Advanced custom configuration**; choosing a standard behavior replaces its decision stages. **Defaults** on a camera restores all of its motion settings to inheritance.

## Camera-triggered modes

```text
ONVIF camera notice
  → optional EMA validation
  → fresh live-frame object check
  → high-resolution recorded-frame refinement
  → incident when an eligible object is found
```

Only ONVIF notices and manual tests can start detection; EMA never triggers on its own. Affirmative person, vehicle, animal or face notices skip validation (see [Camera reports](cameras-and-onvif.md#camera-reports)). When a validator is unavailable, warming up, or has no temporal signal for the window, SurvNG fails open and runs detection.

## Camera + EMA backup

```text
ONVIF camera notice ──────────────────────────────┐
strong persistent EMA motion (visual backup)      ├→ object detection
lower-score persistent EMA (verification lane)    ┘
```

ONVIF stays the primary trigger. Affirmative semantic notices, manual tests and speech skip validation; generic camera notices are checked against EMA, and an incident they start needs temporal object confirmation.

When the camera stays silent:

- After **Scene learning time** and a quiet baseline, strong motion that passes the score and persistence safeguards (below) requests detection as a visual backup.
- Accepted motion below that score is not discarded: a slower lane requests one verification pass if it persists longer.
- Motion rejected as illumination, insects, persistent scene motion or stationary foreground is never eligible.
- A confirmed object can open a short window on the next camera of a configured camera route (see [Camera routes](detection-settings.md#camera-routes)). In that window one accepted EMA sample is enough to request analysis. After ONVIF has repeatedly failed to match qualified EMA evidence, the slower lane uses the normal persistence duration.

A route window stays open until it expires or the next camera confirms an incident. Each motion gets its own record. When several motions are waiting, the camera gives other notices a turn. After an empty live check, it samples unchanged motion on the same track once per second while behind and checks the last motion in the burst. Each skipped live check still goes to recorded review.

A parked car can end a check without closing the route window. A later motion can still find a person. Only footage actually sampled under the same rules can answer another request. During a recording outage, requests share the wait for video, and each checks whether footage has appeared for its own time range. Missing footage stays unknown.

These signals only authorize detection. A backup never creates an empty incident: recorded-frame refinement must find an eligible object that either moves across detector samples or explains the EMA motion region. Every completed backup attempt is listed in **Motion Audit** under the **Visual backup** category, including attempts that found nothing.

## EMA only

```text
live/sub stream → EMA trigger → event state and cooldown
  → fresh live-frame object check → recorded-frame refinement
```

EMA is the only automatic trigger. Ordinary ONVIF notices are kept as diagnostic evidence. If the live analysis feed fails, automatic triggering stops until it recovers.

## Analyzed video

EMA reads the camera's `live_stream_url`, or `stream_url` when there is no sub stream. Frames are scaled so the longer edge is at most **Analysis size** (`frame_width`, default 320) and converted to grayscale, at **Sample FPS** (default 5). When camera notices are the trigger, the visual background is maintained at the lower **ONVIF background upkeep** rate (`camera_mode_background_fps`, default 2), and validation still analyzes the full buffered window. Recording is stream copy and is unaffected. See [Incident evidence data path](incident-evidence-data-path.md) for frame provenance and refinement.

## Settings

Global keys are under `motion_qualification`; per-camera overrides are under `cameras[].motion_qualification` (empty means inherit). Per-camera fields are in **Advanced camera tuning** on the camera's **Motion/Object** tab.

| Global label | Camera label | Key | Default | Meaning |
| --- | --- | --- | --- | --- |
| **Sensitivity** | **Sensitivity** | `sensitivity` | `balanced` | `high`, `balanced` or `low` |
| **Stationary object policy** | **Stationary object policy** | `stationary_object_tolerance` | `balanced` | Light, Standard or Strong rejection of confined shimmer and slow persistent motion; see [Detection settings](detection-settings.md#stationary-objects-and-scene-context) |
| **Light and shadow filtering** | **Light and shadow filtering** | `illumination_filter_enabled` | `false` | Ignore clear moving illumination; when off, evidence is still recorded |
| **Analysis size** | **Analysis size** | `frame_width` | `320` | Longest analyzed edge in pixels |
| **Sample FPS** | | `sample_fps` | `5` | EMA samples per second (2–10) |
| **Simultaneous EMA cameras** | | `max_concurrent_analysis` | `2` | Cameras analyzed at the same instant |
| **ONVIF background upkeep** | | `camera_mode_background_fps` | `2` | Background refresh rate in camera-triggered modes |
| **Scene learning time** | | `visual_backup_warmup_seconds` | `10` | Startup period before visual backup |
| **Wait for camera notice** | **Visual grace** | `visual_backup_grace_seconds` | `1.5` | Seconds strong motion must persist while waiting for ONVIF |
| **Minimum visual confidence** | **Visual confidence** | `visual_backup_min_score` | `0.70` | Absolute adaptive score required |
| **Confidence above normal** | | `visual_backup_score_margin` | `0.15` | Margin above the camera's adaptive threshold |
| **Consecutive strong samples** | **Strong samples** | `visual_backup_min_consecutive` | `3` | Samples in a row required |
| **Backup cooldown** | **Rescue cooldown** | `visual_backup_cooldown_seconds` | `20` | Minimum seconds between backups and after a camera notice |
| **Maximum backups per 5 minutes** | **Rescues per 5 minutes** | `visual_backup_max_triggers_5m` | `3` | Per-camera limit |
| **Window Seconds** | | `window_seconds` | `1.6` | Analysis window |
| **Post-trigger Seconds** | | `post_trigger_seconds` | `2.5` | Frames kept after a trigger |
| **Burst Quiet Seconds** | | `burst_quiet_seconds` | `0.5` | Quiet time that ends a burst |
| **Save rejected motion images** | | `rejected_sample_rate` | `1.0` | Share of rejections saved for Motion Audit and the AI Advisor; the latest 100 per camera are kept |
| **Double-check filtered motion** | **Double-check filtered motion** | `suppression_verification_rate` | `0.05` | Share of visual rejections that still run detection; a configured object found restores the incident |
| **Borderline object rescue** | **Borderline Rescue** | `borderline_rescue_enabled` | `true` | Run detection on motion rejected only for a score just below the motion threshold |
| **Rescue Margin** | **Rescue Margin** | `borderline_margin` | `0.03` | How far below the motion threshold counts as borderline |

The visual backup safeguards appear in Admin only when the global behavior is **Camera + EMA backup**.

Changing the behavior, the analysis pipeline, **Analysis size**, **Sample FPS**, **ONVIF background upkeep** or the window values restarts only the affected cameras' motion workers. The other values, including **Simultaneous EMA cameras**, apply live. See [Configuration application](configuration-application.md).

**Motion analysis method** (`pipeline.qualification`) appears only when more than one qualification preset is available; the built-in preset is Enhanced Motion Analysis (EMA). In a custom graph, explicit `stationary_displacement_ratio` and `stationary_path_ratio` stage options override the named stationary policy.

## EMA exclusion zones

A zone with **Motion** set to **Ignore** (`exclude_from_ema`) removes its polygon from motion analysis after scene learning and adaptive thresholding, but before morphology, blob extraction, tracking and scoring. Background learning still covers the whole frame, so changing or removing the exclusion does not expose a stale scene model. Motion crossing out of an excluded polygon becomes eligible at its edge. The mask is cached per camera and resolution and rebuilt when the geometry changes.

Exclusion is independent of the zone's **Objects** switch: a zone can ignore nuisance motion and still count objects, and a zone that ignores objects does not exclude EMA unless its **Motion** is set to **Ignore** too. For a motion-only exclusion, set **Motion** to **Ignore** and **Objects** to **No Effect**. **Detect** (`motion_incidents: false`) does not exclude anything here: motion analysis sees the zone as usual, and only the incident decision stops its motion opening a motion incident by itself.

## CPU and queues

Only enabled visual processors use analysis time; Camera + EMA validation, Camera + EMA backup and EMA only run EMA continuously. A shared fair limiter lets **Simultaneous EMA cameras** run visual analysis at once. Raise it on a larger recorder if backup coverage falls behind. Waiting cameras keep recent frames, and each camera's latest-frame mailbox replaces a stale pending request with the newest one. Every sample that is due reaches the scene-aware pipeline, so quiet frames keep the background current. Capture, recording and live view are not limited by this setting.

## Episode admission

EMA produces one qualified edge per burst rather than detector work for every sample. A per-camera episode controller merges that edge with camera notices and owns detector reservation, admission, follow-up limits, completion and incident linkage. An ONVIF notice suppresses duplicate EMA work only after detection for that episode was actually admitted.

- Each controller generation has its own durable namespace, so a restart or a replaced camera runtime cannot reuse an old episode, refinement job or event key. Exact retries coalesce; a conflicting reuse is an error.
- Queue pressure defers admitted work durably instead of dropping it. Cooldowns and request budgets still protect against nuisance motion; only a confirmed route watch bypasses them during its active window.
- Accepted EMA route candidates are kept for ten minutes in a separate bounded cache database, so a restart during delayed upstream confirmation keeps downstream evidence.
- Detector retry exhaustion is recorded separately from nuisance rejection.

Runtime camera status reports analyzed frames, accepted candidates, dropped scheduling requests, delivered triggers, pipeline failures and per-stage timing.
