# Storage retention

This page describes how SurvNG decides which recordings and incident snapshots to delete, and the database cleanup job. It supports the [Recordings & storage](guide/storage.md) guide page. Disk placement is in [Multi-disk media storage](storage.md).

## Settings

Admin → Storage & Retention → Retention & Cleanup. Retention changes apply on save and wake the planner; they do not restart cameras or recorders.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Monitor storage retention** | `retention.enabled` | `true` | Run the planner and report status |
| **Automatically remove expired recordings and snapshots** | `retention.automatic_cleanup` | `false` | Apply the plan in the background |
| **SurvNG storage limit** | `retention.storage_limit_tb` | `13.0` TiB | Quota for indexed continuous recordings across all locations |
| **Main stream history** | `retention.main_days` | `7` | Days of main-stream recordings |
| **Substream history** | `retention.live_days` | `21` | Days of substream recordings |
| **Incident snapshot history** | `retention.snapshot_days` | `1095` | Days of clean incident images |
| **Start cleanup below** | `retention.minimum_free_percent` | `15` | Free-space percentage that starts capacity cleanup |
| **Clean back to** | `retention.target_free_percent` | `20` | Free-space percentage capacity cleanup aims for; must exceed the minimum |
| **Emergency threshold** | `retention.emergency_free_percent` | `5` | Free-space percentage reported as critical; must be below the minimum |
| (none) | `retention.cleanup_batch_files` | `2000` | Files deleted per batch |
| **Camera recording retention** (camera Settings tab) | `cameras[].retention.main_days`, `.live_days` | inherit | Per-camera override of either stream's age limit |

Snapshot age is one global policy.

## What is eligible

A main-stream or substream segment becomes eligible when it is older than its age limit. Capacity cleanup also starts, oldest eligible segments first, when:

- indexed continuous recordings exceed **SurvNG storage limit**; or
- a recording filesystem's free space falls to its effective minimum.

Each recording filesystem is evaluated on its own. Its effective minimum is the larger of **Start cleanup below** and the location's cleanup trigger (`reserve_percent`); its effective target is the larger of **Clean back to** and that trigger plus one point. Cleanup continues to the target so it does not start and stop around one threshold.

Incident snapshots are deleted only by age, never for space.

## What is never deleted

- A continuous segment referenced by an incident, an incident observation or an acquired observation.
- An active recording, or any segment from the newest five minutes.
- Event clips, People-page face pictures, motion-audit images and databases.
- Files outside the configured recording and snapshot directories.

Exports are expired by the export subsystem. Motion-audit images are removed with their audit rows by database cleanup.

## Planning and cleanup

The planner reads the local SQLite recording and event indexes; it does not walk media directories in normal operation.

| Activity | When |
| --- | --- |
| Full projection (growth rate, headroom, eligible bytes, per-camera usage) | Daily, when retention settings change, on **Recalculate**, and when a free-space threshold is crossed |
| Index-driven expiry between projections | Every 15 minutes |
| Capacity checks while idle | Every 10 seconds, so pressure from a recorder that keeps writing to one location is noticed |
| Retry when pressure exists but nothing is eligible | Backs off from 1 to 15 minutes |

A media location going below its cleanup trigger also wakes the worker, but never turns on automatic deletion. Signals from many cameras coalesce into one run.

Cleanup deletes a batch (at most `cleanup_batch_files` files, or 10 seconds of work), removes deleted or already-missing paths from the index, removes empty date directories, and waits 10 seconds before the next batch while a backlog remains. A restart is not blocked: shutdown stops between files and commits index updates for files already handled. Storage or database errors stop the cycle and are reported in Admin instead of retrying without bound.

**Clean Up Now** asks for confirmation, then runs the same bounded, oldest-first plan once. Admin and `GET /api/retention/status` report the state as `starting`, `queued`, `planning`, `cleaning`, `waiting`, `idle`, `error` (with the message in `error`) or `stopped`.

## Database cleanup

The same tab has **Database cleanup**, which removes working rows that no incident depends on. Incident-linked rows always stay.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| (none) | `database_retention.enabled` | `true` | Run the daily job |
| **Remove unused database rows** | `database_retention.dry_run` (inverted) | dry run on | Off: count only (shown in `./survngctl status`). On: delete |
| (none) | `database_retention.run_at` | `03:00` | Daily run time, host local time |
| (none) | `database_retention.interval_hours` | `24` | If the last completed run began longer ago, startup runs a catch-up after about 10 minutes |
| (none) | `database_retention.empty_discovery_hours` | `24` | Age of empty scene-discovery frames |
| (none) | `database_retention.activity_days` | `30` | Age of unadmitted activity decisions, their samples and finished candidate jobs |
| (none) | `database_retention.motion_audit_days` | `30` | Age of motion audits not linked to an incident, with their images |

Changing the policy schedules a run about 10 minutes later; changing only `run_at` moves the next run.

## Database health

Open **Admin → Storage → Databases**. Refresh reads a snapshot cached for up to
one minute. Expand a database to inspect selected table counts, the latest
20 verified migration entries, latency percentiles and the most recent manual
check for that domain in this manager session. A missing optional store may
simply be disabled. A partial result means the query budget ran out.
A ready status means the version history was readable. It does not certify
that the file or media is intact.

The telemetry worker records database file lengths once per UTC hour and
keeps eight days of history. Changes compare the file with the corresponding
hour one or seven days earlier. Missing hours show as pending. WAL sizes
are separate and can include reusable space. SQLite 3.53 and later can
also show outstanding frames using a read-only checkpoint query. No
checkpoint is forced. A dash means a metric is unavailable. Timing
percentiles use recent samples from this process. Busy and failure counts
are cumulative. The cleanup panel reports the most recent run in this
session. Dry runs identify eligible rows without deleting them.

Select **Run quick check** to inspect one file on demand, preferably during
quiet periods. SQLite checks for structural errors and stops at the first
problem. A progress handler requests cancellation after five seconds,
but individual disk operations can take longer. A timeout or unavailable
result is inconclusive. Checks never repair files. A successful check
does not validate foreign keys, relationships between databases or media
files. Use a consistent offline backup for deeper investigation.

## Repair

**Admin → Storage Maintenance** reconciles the index with the files on disk. **Quick Check** covers recent media and the newest index rows; **Full Scan** walks every configured root and can be cancelled. Repair clears only index rows and media links confirmed missing, plus a small batch of older recording metadata; it never deletes media or incident history, and offline storage never causes valid records to be removed. API: `GET`, `POST` (`{"apply": bool, "full": bool}`) and `DELETE /api/maintenance/storage`.
