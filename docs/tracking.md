# Object tracking

This page covers object tracking and appearance matching (ReID) under **Admin → Detection → Tracking & ReID**. It supports the [Motion & detection](guide/motion-detection.md) guide page. Keys are under `detector.tracking` unless shown otherwise.

## Incident continuity

Each qualifying detection restarts the camera’s 45-second inactivity window. A confirmed sequence that began within that window can connect incidents even if confirmation arrived later. The earlier link remains valid and the newer link redirects to it. Recording padding, background observations and appearance matches alone cannot extend the window. Manual splits stay in place.

## What tracking does

Tracking follows each object through an incident after recorded confirmation. It improves cover selection, review overlays and track paths, and fills up to four extra evidence images with distinct views. It does not decide whether an incident is kept. It starts only after recorded refinement has finished (or could not run), and it uses a reserved share of detector capacity so live incident checks are not queued behind it.

Tracking works on bounded samples of the main recording, not on every source frame. Track IDs are local to one camera; identities across cameras are suggested for investigation only.

## Subjects in an incident

An incident lists each object once, as a subject, even though several sources report it: the trigger's own evidence, recorded tracking, detections too faint to track, and a new track after the tracker lost the object. New evidence continues a subject already in the incident, on the same camera and with the same label, when the subject was in that place at that time:

- **Seen there.** A sighting of the subject within 2 seconds overlaps the new box by 65%. When the subject was sighted within 2 seconds both before and after, only the place between those two sightings counts.
- **On its path.** The subject was hidden for at most 5 seconds and the new box is where the subject would be had it kept the speed of its last sightings. The box overlaps that place by 65%, or it is at least a third of the expected area and no further away than half the distance covered plus a quarter of the box's shorter side. Speed is read from two sightings at least a second apart. A path that has left the frame continues nothing.
- **At rest.** The subject was at rest there, and was not sighted anywhere else within 2 seconds. A subject is at rest when its own boxes over the last 1 to 10 seconds overlap by 70%. New evidence continues it this way within 5 seconds. Up to 45 seconds earlier or later, the new evidence must be at rest there too: a new subject that begins where another rested is joined to it once it has stayed there for at least a second (every box overlapping where it began by half or more), provided no one else stood in that place meanwhile and the subject at rest was not seen elsewhere. Someone who walks off from where another stood, at a door for example, stays a separate subject.

A glimpse is an untracked detection that became a subject by itself because nothing was known to be there yet. It is judged again as a tracked subject gains sightings: when the glimpse falls between two consecutive sightings of that subject and within 2 seconds of one of them, and, during the first 5 seconds of a subject that now has a path, when the glimpse lies in the 5 seconds before the subject was first seen. Nothing with a track or a second sighting is taken over this way.

What stays separate:

- A subject sighted elsewhere in the same frame is never joined. One analysis pass reports an object once a frame, so two new detections of one frame are never one subject.
- Being seen there outranks the other two rules. When two subjects fit equally, or two new tracks of one frame fit one subject, the evidence stays a separate subject. A new track outranks an untracked detection of its frame.
- Once tracking of an incident finishes, any other subject whose every sighting lies on one track is joined to it: each sighting has tracked sightings close on both sides (0.6 s for vehicles, 1 s otherwise; 0.3 s at the track's ends), its box is where the track was, and in the tracking frames around it no other detection of that label is near the track. Only its sightings from the main recording are judged; its live-stream sightings, timed by another clock, go along with it. A subject with a track of its own, one an operator corrected, and one that fits two tracks are left as they are.
- The live stream drives alerts; the main recording is the incident's record of what was where. A subject only the live stream saw is left out of the subject list when the main recording shows an object of that label on the same camera, near it in the frame (overlapping, or within a box's width across and height up or down), within 1 second of each of its sightings. Its sightings stay stored and alert decisions name the subject that covers them. A live-only subject the main recording does not cover stays listed, so nothing an alert saw disappears.
- Tracking reads only the main stream: while an incident is live it follows main-stream frames (starting the main stream if needed), and live frames are no longer kept to bridge a main segment that is still being written.
- Two subjects are never joined when they disagree about where the object was. Either a sighting of each in one frame overlaps the other by less than half, or a main-recording sighting of one lies between two tracked sightings of the other (each within 0.6 s for vehicles, 1 s otherwise) and overlaps the track's place there by less than 30%. A live-stream sighting and a main-recording sighting are not compared as one frame, because their clocks differ by up to a second.
- A new sighting is not added to a subject on those same two grounds, whether it would join by its analysis key, by a shared frame or by being seen there. A refinement sighting its key's subject cannot hold is judged as if it had no key; a tracked sighting always follows its track.
- Some cameras' live stream is not known to show the same view as the main recording (untrusted live geometry). Against a subject the main recording saw, a live sighting from such a camera joins only within 2 seconds of one of that subject's main-recording sightings, never by path or by rest, and a main-recording sighting in its frame still shows where that subject was. Being near that subject's other live sightings is not enough, so a chain of live boxes stored after that subject's main-recording sightings never lengthens it: the later boxes make a live-only subject of their own, which stays listed, because a live-only subject with untrusted geometry is never hidden. When the live boxes come first, as they usually do, a main-recording sighting within 2 seconds of any of them still takes the whole chain. Such a live sighting is never the place a main-recording sighting joins a subject the main recording saw, and never shows such a subject elsewhere for it; it is a main-recording sighting's place only for a subject seen so far by the live stream alone, within 2 seconds. Live sightings are compared with each other as usual, in the live stream's own frame: for a new live sighting a stored one within 2 seconds is a place (or one end of a place between two sightings), even beside main-recording sightings of that subject, and one in the same frame elsewhere shows that its subject was elsewhere. Between live sightings of a subject the main recording has not seen, path and rest apply as for any sighting.
- A subject hidden for more than 5 seconds while moving comes back as a new subject. A subject seen once, or only within one second, has neither speed nor rest to continue from.
- Subjects are not joined across a known gap in the recording, and corrected subjects are left as the administrator set them.
- Evidence recorded as context rather than activity keeps its earlier rule for being seen there: an overlapping sighting within 45 seconds.

An administrator can still say two sightings are the same object on the incident page.

- **Associate** makes the selected objects one. The object keeps each classifier's **Ignore** answer from any of them, except for a classifier it now has a tag for, and their appearance vectors go with it.
- **Separate** moves the selected sightings to a new object. **Ignore** answers stay with the object they came from.
- After any correction, the incident page and its notification show alert decisions for the corrected objects at once.
- When subjects are joined automatically, the alert decisions of the incident's other events catch up within about a second, without a new notification.

Once tracking of a camera's part of the incident has finished, its untracked main-recording sightings are regrouped by the tracks, one sighting at a time, so a refinement key that jumped between two objects no longer holds both:

- A sighting that lies on the tracks of exactly one subject moves to that subject, using the same "on the track" test as the join above.
- A sighting on no track follows the other sightings of its analysis key, when they all lie on one subject's tracks and the sighting is off none of them.
- A sighting that its own subject's track shows was elsewhere leaves that subject: it goes to the one subject of its key's other detached sightings with no track of its own, or to a new subject.
- A known recording gap breaks a track or analysis sequence for regrouping. A later chunk keeps the gaps already recorded.
- Live-stream sightings follow when all of their subject's main-recording sightings move to one subject and a moving sighting on the same camera and side of every known recording gap supports the label. Related vehicle labels such as car and truck can follow each other.
- Tracked sightings, subjects an administrator corrected and subjects that fit two tracks are left as they are.
- With demand or eager analysis, the regrouping waits until that analysis has nothing left to run (at most 20 minutes), runs again when a late untracked sighting arrives (at most once every 10 seconds) and retries with backoff when the incident changed while it was being worked out.
- **Regroup incident objects by their tracks** (`detector.tracking.scene_repair_enabled`, on by default) turns the regrouping off and on without a restart. While it is off, finished incidents wait. Enabling regrouping or restarting the service restarts the 20-minute wait for pending analysis. Jobs with no pending analysis can run immediately.
- A camera's part of an incident with more than `detector.tracking.scene_repair_max_sightings` stored sightings (5,000 by default) is not regrouped, because working it out would slow tracking elsewhere. The setting applies without a restart.
- `./survngctl status` reports both settings (`repair_enabled`, `repair_max_sightings`) under `databases.scene_association`, with `repair_too_large` counting the parts skipped for size.
- Regrouping never makes an incident notify. An event that would newly allow a notification because of it keeps its old grouping, and an eligible decision that the regrouping alone brings forward is treated like the result of analysis requested after the fact: it is shown, but never notified, also if the same sighting is decided again later under another label.

If only analysis requested after the fact supplied explicit decisions, the original live decisions still determine notification eligibility. For each object and policy outcome in the event, the newest live sighting counts. If two share that exact time, a visible sighting takes precedence. A later hidden sighting still supersedes an earlier visible one.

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
  Nothing else reads that `entity_id` unless **Show relinked objects as one on the incident** is on: then tracking records the link, and the incident page lists the new tracklet as the earlier object when no position evidence placed the tracklet, both come from the same tracking run with the same label, no operator correction covers either, and the earlier object was seen nowhere after its track ended. This is decided each time the incident is shown, so a sighting that arrives later and shows the earlier object elsewhere separates them again. The stored objects stay separate. The object shows "Linked by appearance" with the gap. Turning the setting off stops recording new links; links in incidents already tracked stay.

## Settings

Under **Detection → Tracking & ReID**, the **Tracking** card groups the settings by what they decide: whether and when tracking runs, quality and cost, keeping one ID per object (position and appearance memory side by side, then person and vehicle appearance matching), and, collapsed, **Running at the same time** (mostly for automatic tracking) and **Advanced matching** (thresholds, models and devices). **Across cameras** holds the nearby-camera window and expected routes. Best cover selection is under **Object Detection**, and appearance fingerprints for untracked incidents under **Smart Search**.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Enable tracking** | `enabled` | `true` | Run tracking after recorded confirmation |
| **Tracker implementation** | `implementation` | `survng_sparse_identity` | See above |
| **Retention profile** | `tracking_profile` | `default` | `person_retention` raises the floors of lost-object grace (5 s), lost appearance memory (30 s) and appearance similarity (0.72), and turns on entity relink |
| **Entity relink after long gaps** | `entity_relink_enabled` | `false` | See above |
| **Show relinked objects as one on the incident** (Tracking, **Keeping one ID per object**) | `entity_relink_joins_objects` | `false` | Off by default because a wrong appearance link can hide a second person. Needs Sparse Identity, ReID and entity relink. Applies to tracking runs started after it is turned on; links already made stay. |
| **When to track** | `analysis_mode` | `eager` | **When Track is pressed on an incident** (`on_demand`) runs detailed recorded tracking only when someone presses **Tracks** on the incident; alert verification and recording are unchanged |
| **Pick the best cover after activity ends** (Object Detection, **Incident cover**) | `detector.best_cover_pass_enabled` | `false` | After the activity window closes, sample it at a low rate and replace the cover only with a clearly better main-recording view. No new alert is sent. |
| **Best cover frames** | `detector.best_cover_max_frames` | `12` | Most frames checked per incident window |
| **Tracking detail** | `sample_fps` | `2` | 1, 2, 3 or 5 frames per second, each run through the detector |
| **Decode recordings: H.264 cameras** | `recorded_decode_h264` | `software` | How recorded tracking decodes H.264 recordings: `software`, `gpu_decode` or `gpu_decode_and_scale` (see below) |
| **Decode recordings: H.265 (HEVC) cameras** | `recorded_decode_hevc` | `software` | The same for H.265 recordings. Other formats always decode in software |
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

## Decoding recordings on the GPU

Recorded tracking decodes the camera's main recording and resizes each analyzed frame to at most 1280 pixels wide. Each format, H.264 and H.265, has its own choice:

- **Software (CPU).** The default.
- **GPU decode, CPU resize** (`gpu_decode`). The GPU decodes through VAAPI and the CPU resizes. The frames are byte-identical to software, so tracking, covers and evidence images are unchanged. It saves CPU; on high-resolution H.264 it can take longer than software, because full-size frames are copied off the GPU. 10-bit and other formats it cannot reproduce exactly decode in software under this choice.
- **GPU decode and resize** (`gpu_decode_and_scale`). Least CPU and usually fastest, but the pictures differ slightly from software, and resizing runs on the same GPU engine as object detection, which slows detection while it runs.

A GPU option falls back to software for a recording the GPU cannot decode. **Test my system**, under the two choices, decodes a recent recording of each format with each option (up to two cameras per format, largest first), checks the frames against software, and suggests settings. It suggests GPU decode only when the frames are identical and it is not slower, or much cheaper in CPU and only a little slower; it reports GPU resizing but never suggests it. The test runs in a separate process, takes up to a few minutes, and does not measure the effect on object detection.

## Memory use of Tracking detail

Each camera keeps 12 seconds of catch-up frames, at 640 pixels wide, for its main and live streams, so an unfinished recording segment can still be walked. The frame count scales with **Tracking detail**: at 2 frames per second this is roughly 35 MB per camera, and at 5 roughly 85 MB. It multiplies by the number of cameras. Changing it reloads the cameras.

## Appearance matching (ReID)

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Person ReID enabled** | `reid_enabled` | `false` | Use whole-person appearance to reconnect a person |
| **Person ReID model** | `reid_model_path` | | OpenVINO whole-person embedding model. Face-recognition models are not compatible. |
| **ReID device** | `reid_device` | `AUTO` | Runs in a separate inference worker |
| **Appearance similarity** | `reid_match_threshold` | `0.70` | Higher reduces accidental joins but recovers fewer lost identities |
| **Remember lost appearance** | `reid_max_age_seconds` | `30` | Seconds ReID remembers how a lost person or vehicle looked. A match in that time gives back the old ID, or, with **Entity relink after long gaps**, a new ID linked to it |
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
