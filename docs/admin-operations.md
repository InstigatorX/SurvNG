# Admin operations

This page covers the operational parts of Admin: Health, Motion Audit, System review, Diagnostics, Storage Maintenance, database cleanup, updates, and the host-side runtime status. It supports the [Admin](guide/admin.md) guide page.

## Health

**Health → Telemetry** lists findings (only checks that are not within their normal range), each camera's reliability over 2 hours or 7 days, and **Detailed telemetry** with raw counters. **Refresh** reloads it; the camera picker narrows it to one camera.

**Health → Detection at a glance** combines the last seven days of incidents with live detector health, per site and per camera. Its cards include:

| Card | What it reports |
| --- | --- |
| **What starts an incident** | Whether incidents started from camera notices or visual backup. A high backup share alone does not mean ONVIF has failed; the card also checks that notices still arrive and correlate. |
| **Detection engine** | Configured and running detector workers, queue pressure and failures, and whether tracking keeps a detector lane |
| **Tracking** | Sessions that waited or were skipped because detector capacity was busy |
| **Visual analysis** and **Visual analysis capacity** | Whether **Simultaneous EMA cameras** is delaying EMA analysis |
| **Visual backup results**, **Extra check on filtered motion**, **Extra detector checks** | What backup and double-check passes found |
| **What can become an incident** | The effective incident eligibility |

Each card links to the setting that owns it. Change one setting, then watch the summary again before changing another.

## Motion Audit

Motion Audit lists motion that was analyzed without creating an incident, with its saved picture. **Category** filters by **Visual backup** (EMA backup attempts), **Active-event follow-up**, or **Filtered motion** (EMA rejections, saved at the **Save rejected motion images** rate, latest 100 per camera). **Outcome** filters by **Object found**, **No object** or **Detection skipped**. Audit rows not linked to an incident are removed by [database cleanup](#database-cleanup).

## System review

System review is configured by `system_review` in `config.json`.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Cadence** | `cadence` | `off` | `daily`, `weekly` or `off` |
| **Let SurvNG make small motion adjustments on its own** and **Advanced** | `automatic_classes` | empty | Kinds of change the weekly pass may apply without asking |

- The daily pass reads stored evidence and adds site notes; it does not propose setting changes. It needs no AI provider.
- The weekly pass samples every detection-enabled camera and ranks a few suggestions against site load and zone policy. It uses the configured AI provider and can upload retained images to it; without a provider, only the daily pass runs. **Review now** starts a pass at once.
- Nothing changes until you **Apply** a suggestion, unless its kind is allowed to run automatically. **Roll back** puts an applied change back. A dismissed (**Not now**) suggestion cannot be applied.
- Automatic changes are watched; if results get worse, the old values are restored and that kind of change is turned off.

Kinds of change that can be automatic:

| Kind | Settings |
| --- | --- |
| How easily motion counts | Sensitivity, Stationary object policy |
| Picture size for motion checks | Analysis size |
| Backup alerts from the video | Visual backup grace, confidence, strong samples, cooldown and limit |
| A second look at close calls | Borderline rescue and margin |
| Follow the site setting | Return a camera to the site value when that does not change what it does today |

Suggestions for tracking detail stay suggestions, because applying them reloads all cameras.

## Diagnostics

**Diagnostics** shows **Models & Hardware** (model evaluation and accelerator readiness), **Support bundle**, and **Temporary diagnostics**.

- **Download support bundle** (also on Overview) returns one JSON report from `GET /api/support-bundle`: software and runtime status, safe configuration, recent health events, diagnostics and logs, with secrets redacted and no video, images or credentials. Review it before sharing.
- **Temporary diagnostics** captures detailed data for 15 minutes, 1 hour, 6 hours or 24 hours, scoped to the entire system, the object detector, storage or one camera. Sessions stop on their own and never include images, video or credentials.

## Storage Maintenance

Storage Maintenance compares media on disk with SurvNG's databases.

- **Quick Check** covers recent media and the newest index rows, so it does not saturate network storage.
- **Full Scan** checks the whole library, shows progress and can be cancelled.
- **Repair Recent Findings** or **Repair Full Findings** clears index rows and media links that are confirmed missing, and checks a small batch of older recording metadata. Flaky or offline storage never causes valid records to be removed, and repair never deletes media or incident history.

A configuration change that reloads all cameras is refused while storage work is running. See [Storage retention](storage-retention.md) and [Multi-disk media storage](storage.md).

## Database cleanup

Recording and snapshot retention expire media files. The working data behind scene discovery and motion qualification is stored as database rows, which `database_retention` ages out once nothing depends on them.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Run the daily job |
| `dry_run` | `true` | Only count what would be removed |
| `run_at` | `03:00` | Daily start, host local time |
| `interval_hours` | `24` | Catch-up threshold after downtime |
| `empty_discovery_hours` | `24` | Empty live-discovery frames and their pending decisions |
| `activity_days` | `30` | Unadmitted unsupported or incomplete decisions, their samples and observations, finished candidate jobs |
| `motion_audit_days` | `30` | Motion audits not linked to an incident |

- Rows linked to an incident (its decision, samples, scene observations and motion audits) are never removed here; they follow the incident.
- Acquisition images follow snapshot retention. A motion audit's image is deleted with its audit row when no other row names the file.
- While cleanup is active, the motion effectiveness range is capped at `motion_audit_days`.
- The job runs in small batches and briefly delays event writes, so choose a quiet hour. A daylight-saving change still runs it once that day.
- A restart does not start a run. If the last completed run began more than `interval_hours` ago, a catch-up run starts 10 minutes after startup. Changing the policy also runs it 10 minutes later.
- With `dry_run: true`, `./survngctl status` shows the counts under `database_retention.last_run`. Set `dry_run` to `false` to start pruning.
- SQLite reuses freed space, so the file stops growing but does not shrink until it is compacted.

## Updates

**Server → Update branch** chooses the Git branch used by **Check for Updates** and **Update**. It is available only on a Git checkout that has the branch; Docker installations update by pulling a new image.

## Host runtime status

On the SurvNG host, after the service starts:

```bash
./survngctl status
```

This reads a read-only snapshot from an owner-only Unix socket, `/run/survng/observability.sock` by default (start SurvNG with `--observability-socket /absolute/path.sock` to change it). Only the service owner or root can read it. It is not an HTTP endpoint and never includes passwords, API tokens, private keys, stream URLs or raw errors.

The snapshot includes effective tracking limits and capacity, camera health, detector activity, storage status, database cleanup, and a recent log tail (timestamp, level, logger and message only; size-limited, credential-redacted, URLs removed, no tracebacks).

`resources` lists each SurvNG process (main, object, ReID, face, depth and semantic-search workers) with memory, threads and GPU use: DRM clients, resident GPU memory, and busy seconds per engine since the process started. A process with a GPU client but no busy time holds the GPU without using it. `resources.semantic_search.searches_since_start` counts completed text and image searches; `search_timing_ms` splits the last search, and the average since start, into waiting for the encoder, encoding the query, loading the vector cache, scoring, validating candidates and ranking.
