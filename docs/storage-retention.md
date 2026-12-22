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

- The continuous segment that an incident links as its own recording.
- An active recording, or any segment from the newest five minutes.
- Event clips, People-page face pictures, motion-audit images and databases.
- Files outside the configured recording and snapshot directories.

Footage in which tracking saw objects has no protection of its own. It follows
the same age and space limits as any other recording. The incident keeps its
sightings, tracks and images after that footage is deleted. An incident without
a recording of its own, for example one seen only in the live stream, keeps no
footage past those limits.

Before removing a segment, cleanup reserves it and checks the latest incident
references and recording index entry again. A reader or writer that already
holds the segment makes cleanup skip it. Playlists omit busy segments. Retry
an export if it cannot reserve every source segment.

If cleanup wins first, the incident is still saved. An unavailable recording
is recorded as a failed attachment and any earlier verified link stays in
place. A repeat offer of the same uniquely named segment can resolve a
temporary refusal. SurvNG cannot verify an external replacement that reuses
the same filename.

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

Candidate selection reads each stream in start-time order using the `recordings_range` index. Both the segment start and end must be strictly before the cutoff. The worker merges the oldest available segments across streams and stops reading when the batch is full or its capacity target is met. It can still examine additional rows to skip protected files, retry delays, and files on other volumes.

When investigating a slow cleanup, distinguish the full projection (`plan`) from the per-batch selection (`_candidates`) in the recording index slow-call report. Compare equivalent age, quota and free-space workloads. The deletion time budget begins after selection. To check the amount of SQLite work on a disposable fixture, run `scripts/run-tests.sh -q tests/test_recording_retention.py -k candidates_stop_after_global_batch`.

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

Database cleanup deletes in small batches so live incidents can use the writer between transactions. Each stage halves its next batch if it held the writer for more than 250 ms, down to a minimum of 10 rows. Holds under 125 ms let the batch grow again. The activity-decision stage deletes at most 100 decisions per transaction because deleting a decision also removes its sample links. By default, cleanup pauses between batches for the duration of the previous hold, with a minimum of 50 ms and a maximum of 500 ms.

## Database health

Open **Admin → Storage → Databases** to see each database file, its
write-ahead log (WAL) and free space on its filesystem. Several stores can
share the same free space. A WAL may contain reusable pages. Its length
alone cannot tell you how much checkpoint work remains.

**Refresh** uses a snapshot cached for one minute. The page reads existing
files and verifies their migration receipts. It never initializes a missing
store, invokes cleanup, checks the whole database or requests a checkpoint.
SQLite may create its normal shared-memory and WAL sidecars for a reader.
A dash means unavailable. Optional stores can be absent. A busy file or
expired read budget can leave an observation incomplete. A ready status
confirms the schema check only.

**Pending cleanup** shows current snapshot claims, queued motion sample
removals, face crop retries when supported and export recovery work across
all worker pages. Held face entries are crops from before the cleanup journal.
The worker adopts the ones it can verify, see
[crop recovery](people-rebuild.md#crop-recovery). The rest require manual
review because it cannot establish the file's identity. Counts include work in
progress. A motion,
snapshot or crop queue over 10,000 rows shows an unavailable count.
The export total includes interrupted rollbacks with no saved path and
excludes protected failures. Bytes come from job records. The worker
may already have removed the file. A malformed size leaves the total
bytes unknown. The separate database cleanup summary describes the
last run, including dry runs.

Expand a store to see migration history and recent timing measurements.
Percentiles use five-minute histogram windows. Writer waits are measured
only on contention. Busy and failed transaction counters cover the current
process lifetime.

The telemetry worker keeps the first measured file length in each UTC
hour for eight days. Changes compare the current file with the matching
hour on previous days and exclude WAL. A forecast requires all 168 prior
hours, growth on at least four days, no daily decline and no single day
accounting for more than half the growth. It divides free space by this
file's daily growth over the week and assumes all other disk use stays
level. Warnings flag under 5% free space and projected exhaustion within
seven days. These indicators do not change recording or cleanup policies.

The first upgrade adds a partial index for pending export jobs and
updates the telemetry database from migration version 1 to 2. The older
telemetry metadata counter stays at 4. Older binaries reject version 2.
Before upgrading, follow the [coordinated backup and restore procedure](engineering/development.md#sqlite-schema-changes).
If an older telemetry store still needs the version 3 bucket conversion,
SurvNG discards an empty `system_metric_buckets_v3` or
`camera_metric_buckets_v3` table that has the conversion's own key and no
index or trigger. An interrupted earlier conversion leaves exactly that.
SurvNG stops before changing a database in which anything else has either
name in any letter case, or refers to it. Preserve these objects until their
contents and ownership have been verified.

## Repair

**Admin → Storage Maintenance** reconciles the index with the files on disk. **Quick Check** covers recent media and the newest index rows; **Full Scan** walks every configured root and can be cancelled. Repair clears only index rows and media links confirmed missing, plus a small batch of older recording metadata; it never deletes media or incident history, and offline storage never causes valid records to be removed. API: `GET`, `POST` (`{"apply": bool, "full": bool}`) and `DELETE /api/maintenance/storage`.
