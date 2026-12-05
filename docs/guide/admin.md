# Admin

**Admin** answers: how is SurvNG configured and performing?

![Camera settings in Admin](images/admin-cameras.png)

Admin is grouped into practical jobs.

## Configure

| Area | What you do there |
| --- | --- |
| **Cameras** | Add, edit, clone, and order cameras; motion behavior; zones |
| **Detection** | Object detection, face detection, Smart Search, AI analysis models |
| **Storage** | Retention days, free-space watermarks, evidence image format |
| **Integrations** | MQTT and Home Assistant discovery |
| **Access** | Browser users, admin/viewer roles, HTTPS, and trusted reverse proxies |
| **Server** | General service options, appearance, updates |

Server Preferences also includes the optional [Live weather and radar tile](weather.md).

## Observe

| Area | What you do there |
| --- | --- |
| **Health** | System status, camera availability, detector load |
| **Audit** | Motion samples that did not become incidents |
| **Logs** | Recent application messages |

## Act

| Area | What you do there |
| --- | --- |
| **System review** | The scheduled site briefing: suggestions, apply, and automatic classes |
| **Diagnostics** | Deeper telemetry captures |
| **Maintenance** | Storage cleanup and repair tools |

## Suggested first Admin pass

1. **Cameras** — add devices and confirm streams
2. **Storage** — set retention you can afford on disk
3. **Detection** — enable only what you need (objects, faces, Smart Search)
4. **Health** — confirm cameras are online and recording
5. **Audit** — after a day, skim rejected motion to see if zones or sensitivity need a nudge

## Configuration saves

Some settings apply immediately. Others restart camera workers or heavier services. SurvNG tells you when a change needs a broader reload. Technical detail: [Configuration application boundaries](../configuration-application.md).

## Host-local runtime status

For host-side troubleshooting, SurvNG exposes a read-only runtime snapshot over
an owner-only Unix socket. It is not an HTTP endpoint and does not expose
passwords, API tokens, private keys, stream URLs, or raw errors.

After the service starts, run this on the SurvNG host:

```bash
./survngctl status
```

The snapshot includes effective tracking limits and current capacity, camera
health, detector activity, storage status, and a recent in-memory log tail.
`resources` lists each SurvNG process (main, object, ReID, face, depth, and
semantic-search workers) with its memory, threads, and GPU use: DRM clients,
resident GPU memory, and busy seconds per engine since the process started. A
process with a GPU client but zero busy time holds the GPU without using it.
`resources.semantic_search.searches_since_start` counts completed text and
image searches, showing whether always-on semantic indexing is being used.
`resources.semantic_search.search_timing_ms` splits the last search, and the
average since start, into phases: waiting for the encoder behind background
indexing, encoding the query prompts, loading the vector cache, scoring,
validating candidates in the database, and ranking.
The log tail contains only timestamp, level, logger, and message fields; it is
size-limited, credential-redacted, and has URLs removed. Tracebacks and
structured logging extras are not exposed. The default socket is
`/run/survng/observability.sock`; it is accessible only to the SurvNG service
owner (or root). Use `--observability-socket /absolute/path.sock` when starting
SurvNG if your service needs a different runtime directory.

Smart Search scores the last `semantic_search.search_cache_days` (default 30)
of vectors from memory. A search reaching further back also reads the older
vectors from the database and takes longer; `search_cache` in
`/api/semantic-search/status` shows the window's start, how many vectors are
older, and an estimate of the time to read them. `0` keeps every vector in
memory, within the cache's fixed memory limit. Smart Search, the Classifier's
search and the Incidents page choose how far back to search, defaulting to the
window. "Similar" on an incident and the timeline's frame search first search
the window and offer **Search further back**, which reads the older vectors
and merges what it finds into the list by score. When the incident or frame
they start from is itself older than the window, they search all history
straight away.

## Database retention

Recording and snapshot retention expire media files, but the working data
behind scene discovery and motion qualification is stored as database rows.
`database_retention` in `config.json` ages those rows out once nothing
depends on them:

| Data | Kept for |
|---|---|
| Empty live-discovery frames and their pending decisions | `empty_discovery_hours` (24) |
| Unadmitted unsupported/incomplete decisions, their samples and observations, finished candidate jobs | `activity_days` (30) |
| Motion audits not linked to an incident | `motion_audit_days` (30) |

Rows linked to an incident (its establishing decision, samples, scene
observations, motion audits) are never removed here; they follow the
incident. Acquisition images keep following snapshot retention. A motion
audit's image, whether in the motion-sample or the snapshot directory, is
deleted with its audit row when no other row names the file.
While pruning is active, the motion effectiveness range is capped at
`motion_audit_days`.

The job runs once a day at `run_at` ("03:00", host local time), in small
batches; it briefly delays event writes while it runs, so pick a quiet hour.
Times skipped or repeated by a daylight-saving change still run once that day.
Restarting the service does not start a run. If the last completed run began
more than `interval_hours` (24) ago, because the service was down at
`run_at`, the job catches up 10 minutes after startup. Changing the policy
also runs it 10 minutes later. It starts with `dry_run: true`, which only counts what it
would remove; `./survngctl status` shows the counts under
`database_retention.last_run`. Set `dry_run` to `false` to start pruning.
SQLite reuses freed space, so the database file stops growing but does not
shrink until it is compacted.

## Depth estimation

**Detection → Depth Estimation** configures optional monocular depth enrichment
for representative incident frames. Enable it only after installing a compatible
OpenVINO depth model and setting its container or host path. The default model
installer supplies `yolo26n-depth_openvino_model/yolo26n-depth.xml`.

- **Minimum/Maximum Distance** calibrate the range represented by the model.
- **Ignore Incidents Beyond** optionally makes objects past that estimated
  distance ineligible.
- **Store representative depth heatmap** retains a small heatmap with incident
  evidence for later inspection.

Monocular distance is an estimate, not a physical measurement. Validate it
against known distances before using a distance limit for incident decisions.
Under **Health → Telemetry → Object activity**, **Depth-shadow health** is
informational: it shows how depth would have affected motion attribution and
does not itself change admission.

## Face detection

**Detection → Face detection** configures the live face detector. It runs on the upper-body crop of a detected person.

- **Face detection enabled** starts that detector.
- **Face Detector Model** is the OpenVINO XML. Score a candidate on **People** before replacing a model that is already running.
- **Face Detection Confidence** is the live threshold. The default is 0.60.
- **Face detector device** selects the OpenVINO device for that model.

Labeling, export, and scoring stay on **People**.

## Detection at a glance

Open **Health → Detection at a glance** for a seven-day site summary and
per-camera findings. The cards combine incident history with live detector
health:

- **Admission** explains whether incidents started from camera notices or visual
  backup. A high visual-backup share does not by itself mean ONVIF is dead; the
  card also checks whether camera notices are still arriving and correlating.
- **Detection engine** reports configured and running detector workers, queue
  pressure, failures, and whether tracking retains a detector lane.
- **Tracking** reports sessions that waited or were skipped when detector
  capacity was busy.
- **Visual analysis** reports whether the
  `motion_qualification.max_concurrent_analysis` limit is delaying EMA analysis.

Use each card's settings link to adjust the owning control, then watch the
summary again before making another change. For deeper raw counters, switch to
**Health → Telemetry**.

## Updates and support

Under **Server Preferences**, choose the release branch used by **Check for
updates** and product updates. A branch can be selected only when the
installation is a Git checkout with that branch available; Docker installations
update by pulling a new image instead.

For remote troubleshooting, open **Diagnostics** and choose **Download support
bundle**. The JSON bundle includes bounded configuration, runtime, telemetry,
and recent-log context with secrets redacted. Review it before sharing it.

## Related

- [Cameras](cameras.md)
- [Motion & detection](motion-detection.md)
- [Recordings & storage](storage.md)
- [Integrations](integrations.md)
- [Access](access.md)
- [Reverse proxy](reverse-proxy.md)
