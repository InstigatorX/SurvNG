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

### Crop recovery

Face database version 2 adds an ownership record to each new capture, a
cleanup journal and lookup indexes. Stop the service and offline seeds before
upgrading. Back up the database, sidecars and matching crop directory together
with the rest of the installation. Older writers reject version 2. A downgrade
requires a coordinated restore while all writers are stopped. Preserve newer
data first.

The store reserves an exclusive filename and commits a cleanup claim before
writing any image bytes. An abrupt stop between opening that filename and
committing the claim can leave an empty file for review. It contains no image
data and the worker has no authority to delete it. One transaction publishes
the new references and queues the old ones. Removing an event queues its crops
in the same transaction as the group and event changes. A failed unlink leaves
the capture result and identity notifications intact.

The store tries up to 32 pending files on open, after retirement and once
per minute during enabled capture passes. It checks current references and
the original directories, pins the file, then atomically moves it to the
day's private `.retiring/` folder. It verifies the moved inode and payload
before unlinking there. Both names are checked on restart. An unexpected
replacement can remain in quarantine with a pending claim. Preserve these
folders in coordinated backups. Repeating an ownership or mode change leaves
a crop removable while the service still owns the file and no group or other
write permission was added: the same inode, size and modification time are
accepted together with the recorded payload. A partial write or an inode
change after restore can require manual review.

Crops written before version 2 have no ownership record. Retiring one holds
its claim. On open and once per minute the store examines up to 32 held
claims. It records the evidence for a file that has the earlier name form
(`event-time-index.jpg` with a nanosecond time), starts as a JPEG, is at most
8 MiB, is a direct single-link file owned by the service with no group or
other write permission, has no current reference and sits in crop folders
that only the service can write. That claim commits first and then follows
the removal steps above. A claim with that name form is cleared when its day
folder passes the same checks and no longer contains the file. Any other held
claim stays held for manual review, including one whose day folder is gone.

Keep the database directory and crop folders on one filesystem under the
service owner, with no group or other write permission. Only the service
and its cooperating seed writers may change this tree. Quarantine must be
owner-only. Image requests accept direct single-link files and reject symbolic
links, including links in parent folders. A row from an earlier release can
name the data folder by its configured spelling, such as a relative path or a
symlink. That prefix is matched to the current data folder. The camera, day
and file names are still opened without following links. Every supported
reference retains
the indexed filename suffix. The worker additionally defers cleanup on
observing a symlink among the first 16,384 entries of an affected day. This
bounded check cannot discover all externally created aliases across folders.
An independent process running as the service owner can bypass the locks.

For a read-only sample on an isolated recovery copy, call
`survng.app.face_capture.inventory.crop_inventory(connection, limit=256)`
inside an existing read transaction on `face-captures.sqlite3`. The caller
owns the connection and read snapshot. This counts up to
4,096 entries including directories. It reports counts of referenced,
pending, apparently unreferenced and unknown files. It never opens the store
for migration or retries cleanup. On version 1 or a restored copy missing the
lookup index, the metadata lookup also has a row limit. Treat every result
as uncertain. An incomplete inventory or a database snapshot taken at a
different time from the files cannot establish permission to delete anything.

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
(`scripts/install-docker-models.sh`) does not download them. Place both files at the two default paths, or set the paths to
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

The earlier face pipeline (the retail-0004 face detector, ArcFace recognition
and the old People page) has been removed. A configuration file that still has
its `detector` settings (`face_recognition_enabled`, `face_detection_model_path`,
`face_match_threshold` and the rest) loads as before; those settings are
ignored and dropped the next time the configuration is saved. Its tables are
dropped from `survng.sqlite3` at startup.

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
