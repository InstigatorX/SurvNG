# Object tracking

This page covers object tracking and appearance matching (ReID) under **Admin → Detection → Tracking & ReID**. It supports the [Motion & detection](guide/motion-detection.md) guide page. Keys are under `detector.tracking` unless shown otherwise.

## Incident continuity

Each qualifying detection restarts the camera’s 45-second inactivity window. A confirmed sequence that began within that window can connect incidents even if confirmation arrived later. The earlier link remains valid and the newer link redirects to it. Recording padding, background observations and appearance matches alone cannot extend the window. Manual splits stay in place.

## What tracking does

Tracking follows each object through an incident after recorded confirmation. It improves cover selection, review overlays and track paths, and fills up to four extra evidence images with distinct views. It does not decide whether an incident is kept. It starts only after recorded refinement has finished (or could not run), and it uses a reserved share of detector capacity so live incident checks are not queued behind it.

Tracking works on bounded samples of the main recording, not on every source frame. Track IDs are local to one camera; identities across cameras are suggested for investigation only.

## Trackers

**Tracker implementation** (`implementation`) applies to new tracking sessions after a configuration reload.

- **Sparse Identity** (`survng_sparse_identity`, default) extends Hybrid for identity retention.
- **Hybrid** (`survng_hybrid`) associates sparse samples with elapsed time, predicted movement, box overlap, centre distance, class and lost-track grace, and requests an appearance embedding only when a track is created, refreshed, or cannot be recovered from geometry.

Both use the NumPy/OpenCV stack already in SurvNG; neither needs PyTorch, Ultralytics or a second model runtime. Their decisions are recorded in track histories, recovery evidence, per-camera telemetry and incident replay.

Sparse Identity association runs in this order: confirmed high-confidence matches, a contested-appearance veto, buffered IoU, low-confidence geometry (without updating the appearance gallery), appearance matching before a track is lost, and optional entity relink for long gaps. It also:

- resets velocity from observations after a gap;
- keeps a quality-gated gallery of several appearance prototypes per track, with a top-two margin;
- freezes gallery updates while boxes heavily overlap;
- prunes completed tracks older than `reid_max_age_seconds`;
- with **Entity relink after long gaps** (or the **Person retention** profile), gives a new tracklet the same `entity_id` after long-gap ReID recovery, without claiming the trajectory was continuous.

## Settings

Under **Detection → Tracking & ReID**, the **Tracking** card groups the settings by what they decide: whether and when tracking runs, quality and cost, keeping one ID per object (position and appearance memory side by side, then person and vehicle appearance matching), and, collapsed, **Running at the same time** (mostly for automatic tracking) and **Advanced matching** (thresholds, models and devices). **Across cameras** holds the nearby-camera window and expected routes. Best cover selection is under **Object Detection**, and appearance fingerprints for untracked incidents under **Smart Search**.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Enable tracking** | `enabled` | `true` | Run tracking after recorded confirmation |
| **Tracker implementation** | `implementation` | `survng_sparse_identity` | See above |
| **Retention profile** | `tracking_profile` | `default` | `person_retention` raises the floors of lost-object grace (5 s), lost appearance memory (30 s) and appearance similarity (0.72), and turns on entity relink |
| **Entity relink after long gaps** | `entity_relink_enabled` | `false` | See above |
| **When to track** | `analysis_mode` | `eager` | **When Track is pressed on an incident** (`on_demand`) runs detailed recorded tracking only when someone presses **Tracks** on the incident; alert verification and recording are unchanged |
| **Pick the best cover after activity ends** (Object Detection, **Incident cover**) | `detector.best_cover_pass_enabled` | `false` | After the activity window closes, sample it at a low rate and replace the cover only with a clearly better main-recording view. No new alert is sent. |
| **Best cover frames** | `detector.best_cover_max_frames` | `12` | Most frames checked per incident window |
| **Tracking detail** | `sample_fps` | `2` | 1, 2, 3 or 5 frames per second, each run through the detector |
| **Do not track** | `excluded_labels` | `face` | Labels that get no track IDs |
| **Maximum duration** | `max_session_seconds` | `15` | Seconds after the initial detection |
| **Lost-object grace** | `lost_timeout_seconds` | `3` | Seconds an obstructed object is kept |
| **Baseline camera limit** | `max_active_cameras` | `2` | Simultaneous tracking sessions |
| **Allow an extra tracker when healthy** | `adaptive_burst_enabled` | `true` | Use the burst limit only while inference has no backlog and memory is healthy |
| **Burst camera limit** | `burst_max_active_cameras` | `3` | Sessions during a healthy burst |
| **Wait for tracking capacity** | `capacity_wait_seconds` | `5` | Wait for a busy slot, then recover the gap from recordings; `0` skips at once |
| **Confirm after detections** | `min_confirmations` | `2` | Observations a new object needs during a session |
| **Tracking confidence floor** | `low_confidence_threshold` | `0.25` | Lets an existing track survive weaker detections |
| **Box match overlap** | `match_iou_threshold` | `0.20` | Overlap needed to keep an ID |
| **Movement match distance** | `match_center_distance_ratio` | `0.65` | Reconnects nearby boxes when overlap changes quickly |
| **Maximum tracks per incident** | `max_tracks_per_session` | `100` | Safety limit for noisy detector output |

## Memory use of Tracking detail

Each camera keeps 12 seconds of catch-up frames, at 640 pixels wide, for its main and live streams, so an unfinished recording segment can still be walked. The frame count scales with **Tracking detail**: at 2 frames per second this is roughly 35 MB per camera, and at 5 roughly 85 MB. It multiplies by the number of cameras. Changing it reloads the cameras.

## Appearance matching (ReID)

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Person ReID enabled** | `reid_enabled` | `false` | Use whole-person appearance to reconnect a person |
| **Person ReID model** | `reid_model_path` | | OpenVINO whole-person embedding model. Face-recognition models are not compatible. |
| **ReID device** | `reid_device` | `AUTO` | Runs in a separate inference worker |
| **Appearance similarity** | `reid_match_threshold` | `0.70` | Higher reduces accidental joins but recovers fewer lost identities |
| **Remember lost appearance** | `reid_max_age_seconds` | `30` | Seconds a lost person can recover the same ID |
| **Vehicle ReID enabled** | `vehicle_reid_enabled` | `false` | Use vehicle appearance |
| **Vehicle ReID model** | `vehicle_reid_model_path` | | Separate OpenVINO whole-vehicle model |
| **Vehicle labels** | `vehicle_reid_labels` | `car`, `truck`, `bus`, `motorcycle` | Labels that use vehicle appearance |
| **Vehicle ReID device** | `vehicle_reid_device` | `AUTO` | |
| **Vehicle appearance similarity** | `vehicle_reid_match_threshold` | `0.80` | |
| **Maximum appearance checks** | `reid_max_embeddings_per_frame` | `8` | Combined person and vehicle ReID work per frame |
| **Refresh appearance every** | `reid_refresh_interval_frames` | `8` | Matched samples between refreshes |
| **Fingerprint untracked incidents from their saved image** (Smart Search, **Appearance search for untracked incidents**) | `deferred_reid_enabled` | `true` | Use the saved incident image when full tracking finished or was skipped |
| **Recovery delay** | `deferred_reid_delay_seconds` | `20` | Wait for stronger tracking evidence first |
| **Nearby-camera window** (**Across cameras**) | `related_sequence_window_seconds` | `30` | Seconds either side used for sequence candidates |

Appearance signatures also feed the durable appearance index, related-incident suggestions and cross-camera investigation.

To change the person ReID model, keep the association settings fixed, export an OSNet-class (or stronger) person ReID model to OpenVINO IR (about 256×128 input suits CPU recorders; Intel's 0286 retail model is the accuracy-focused option), point `reid_model_path` at it, recalibrate `reid_match_threshold` on labelled same-camera pairs, and accept it only if false merges do not rise in held-out identity regressions.

## Camera routes

**Expected camera routes** (`camera_transition_routes`) describe physically plausible movement between cameras: `from_camera`, `to_camera`, `min_seconds` (0) and `max_seconds` (30), `bidirectional`, `enabled` and `name`. Direction follows event time. Routes strengthen the ordering of related-incident and investigation candidates but never establish identity by themselves, and live track IDs are never merged across cameras. A confirmed object on a route also opens a short visual-backup window on the next camera; see [Motion triggers and validation](adaptive-motion.md#camera-ema-backup).

Detection zones on tracks are used as soft compatibility during entity relink. Name camera zones for entrances, exits or occluders where that helps.
