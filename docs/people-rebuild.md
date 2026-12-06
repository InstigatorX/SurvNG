# People and face capture

This page covers how SurvNG captures, groups and names faces, the settings
behind the [People](guide/people.md) guide page, and command-line tools for
checking face capture on your cameras. The design record is
`docs/engineering/face-capture-design.md`.

Everything on this page is admin-only: the `/api/face-capture`,
`/api/face-captures`, `/api/face-groups` and `/api/face-people` routes require
the admin scope, because faces are personal data.

## Face capture

Face capture is a background job, separate from incident decisions. When it is
on, each recorded person event within the catch-up window is
processed once, at enrichment priority, one event at a time:

1. **Find the moments.** The camera's sub-stream is decoded over the event
   window plus a margin, thinned to 5 frames a second. The person detector's
   boxes are linked into short tracks, and each track's best moments are
   chosen by the face size the person would give on the main stream.
2. **Search the main stream.** Around each moment, main-stream frames are
   decoded and the upper-body window of the person box is searched with the
   YuNet face detector. Faces are aligned from YuNet's landmarks and embedded
   with AdaFace, which also gives a quality score (the embedding norm).
3. **Keep the best.** Faces that pass the minimum quality and size are kept,
   up to the per-person limit per track, with a padded crop.

Cameras without a sub-stream fall back to the event's stored person boxes,
then to fixed offsets. Faces are stored in `face-captures.sqlite3` and the
`face-captures/` folder beside the event database. Capture is idempotent per
event; a recording removed by retention completes the event with nothing
stored.

### Settings

Under **Admin → Detection → Faces → Face capture**. All keys are under
`detector`.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Face capture enabled** | `face_capture_enabled` | `false` | Turns the background job on. |
| **Minimum face quality** | `face_capture_min_norm` | `13` | AdaFace norm. Real faces measured 13–19; backs of heads and leaves 9–12. |
| **Minimum face size (px)** | `face_capture_min_size` | `48` | Shorter side of the face on the main stream. |
| **Faces kept per person** | `face_capture_faces_per_track` | `3` | Best faces kept per person track. |
| **Catch up on the last (hours)** | `face_capture_backfill_hours` | `24` | New events in this window are captured automatically. |
| (config only) | `face_capture_moments_per_track` | `4` | Moments searched per track. |
| (config only) | `face_capture_margin_seconds` | `3` | Seconds searched either side of the event. |
| (config only) | `face_capture_moment_radius_seconds` | `0.5` | Main-stream seconds searched around each moment. |
| (config only) | `face_capture_detector_model_path` | `models/face_detector/yunet/face_detection_yunet_2023mar.onnx` | YuNet model. |
| (config only) | `face_capture_embedding_model_path` | `models/face_model/adaface-ir50-webface4m/adaface-ir50-webface4m-norm.xml` | AdaFace export with embedding and norm outputs. |
| (config only) | `face_capture_detection_threshold` | `0.60` | YuNet score threshold. |
| (config only) | `face_group_threshold` | `0.40` | See grouping below. |

Turning face capture on or off, the two model paths and the detection
threshold restart the face worker; the other settings apply live.

No installer provides the YuNet and AdaFace models: the model installer
(`scripts/install-docker-models.sh`) and `scripts/install-face-model.sh` do not
download them. Place both files at the two default paths, or set the paths to
where you keep them, before turning face capture on. The AdaFace file must be
an OpenVINO export with both the embedding and the norm outputs.

**Process previous incidents** (`POST /api/face-capture/seeds`) captures older
events for a chosen date range and cameras, one past event at a time behind
new events and incident work. A run can be paused, resumed or cancelled
(`POST /api/face-capture/seeds/{id}/{action}`). `GET /api/face-capture/status`
reports the job's state, faces stored, events captured and unreadable, and
past runs.

## Grouping and naming

Each event's faces are grouped per person track. The track's mean embedding
joins the most similar group when the cosine similarity reaches
`face_group_threshold` (0.40), otherwise it starts a new group. The threshold
errs towards splitting one person into several groups; naming joins them.

- **Naming** a group links it to a person. Naming another group with the same
  name puts it under the same person.
- **Suggestions.** An unnamed group suggests the named person it most
  resembles from a similarity of 0.25 ("This is ... ?"). A suggestion never
  names anyone by itself.
- **Automatic naming.** A track that would start or join an unnamed group joins
  a named person instead when it resembles that person's faces as a whole at
  0.45 or more, at least 0.10 ahead of the next person and of the closest
  unnamed or ignored group.
- **Ignored** groups keep attracting similar detections, which keeps junk out
  of **To name**.
- Removing a face from a group moves it to a group of its own.

After a naming change, the names on the affected incidents are refreshed. The
incident list's **People** filter and the incident page's **People** section
read these names.

| Route | Purpose |
| --- | --- |
| `GET /api/face-groups?status=` | Groups: `unnamed`, `named` or `ignored`, with counts and cameras |
| `GET /api/face-groups/{id}` | One group with its faces and visits |
| `POST /api/face-groups/{id}/name`, `/unname`, `/ignore`, `/merge` | Name, unname, ignore or merge a group |
| `POST /api/face-captures/{id}/remove` | Move one face to a group of its own |
| `GET /api/face-captures/by-incident/{incident_id}` | Faces and groups of one incident |
| `GET /api/face-captures/{id}/image` | A face crop |
| `GET /api/face-people`, `GET /api/face-people/{id}` | Named people |
| `POST /api/face-people/{id}/rename`, `DELETE /api/face-people/{id}` | Rename (to an existing name joins them), or remove a name |

## Previous face pipeline

**Admin → Detection → Faces → Previous face detection** holds the earlier
pipeline, off by default (the model installer turns it on; see below) and
replaced by face capture. The card shows **Face detection enabled**
(`detector.face_recognition_enabled`), **Face Detector Model**
(`face_detection_model_path`), **Face detector device**
(`face_recognition_device`) and **Face Detection Confidence**
(`face_detection_threshold`). Configuration only: `face_embedding_model_path`
and `face_landmark_model_path` (its ArcFace embedding and five-point landmark
models, both empty by default), `face_min_size` (48), `face_match_threshold`
(0.30), `face_max_observations` (1000), `face_evidence_enabled`,
`face_evidence_max_extra_frames` (4), `face_evidence_timeout_seconds` (4) and
`face_embedding_profile`. Its model contract is in
[Face detector model](face-detection-training.md).

`scripts/install-docker-models.sh` installs
`face_model/face-recognition-resnet100-arcface-onnx.xml`,
`face_model/landmarks-regression-retail-0009.xml` and
`face_detector/face-detection-retail-0004.xml` for this pipeline. It writes
their paths and sets `face_recognition_enabled` on unless `--no-enable` is
given. `--skip-face` leaves these models out. Turn the setting off if you use
face capture only. In a Git checkout,
`scripts/install-face-model.sh [face_model_dir] [face_detector_dir]` installs
the same three models but writes no configuration.

`face_embedding_profile` is `openvino_raw` (unnormalized OpenVINO input,
default), `adaface` (aligned 112×112 BGR, `(pixel - 127.5) / 127.5`) or
`arcface` (the same normalization, RGB). No weights are bundled or downloaded.

## Checking face capture on your cameras

Run these on the SurvNG host as the service user, from the repository. They
open the database and recordings read-only and do not touch the running
service. Keep the heavy ones niced.

**Offline capture run.** Runs the same two-pass pipeline on recent person
events with its own copies of the models and writes contact sheets:

```bash
nice -n 19 .venv/bin/python -m survng.app.face_capture runtime/database \
    --cameras gate,foyer --events-per-camera 5 --sheets /tmp/face-capture
```

Options include `--hours` (default 72), `--device`, `--hw-decode`,
`--threads`, `--json FILE` and `--store-dir DIR` (write the faces to a
separate store).

**Face funnel.** Counts, per camera, the recorded person events that reached
each stage (a person large enough for a face, a face found, kept, embedded,
suggested and named), with person and face sizes:

```bash
.venv/bin/python -m survng.app.face_funnel /path/to/database-dir --days 14
```

`--json` prints JSON; `--face-min-size` sets the size used for the estimate.
"Large enough" assumes a face about 9% as wide as a standing person is tall.

**Every-frame comparison.** Decodes every frame of recent person events from
the main recording and reports the best face found by the frame choice versus
every frame. It is CPU-heavy:

```bash
nice -n 19 ionice -c3 .venv/bin/python -m survng.app.face_frame_search \
    runtime/database --cameras gate --events-per-camera 10 --margin 3
```

A face counts as recognisable from `--min-norm` (default 13). `--yunet` also
runs YuNet for comparison, `--device` and `--hw-decode` choose the hardware,
`--sheets DIR` writes contact sheets, `--json FILE` the full report, and
`--embeddings FILE.npz` the AdaFace embeddings keyed by face id.
