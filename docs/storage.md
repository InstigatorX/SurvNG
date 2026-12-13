# Multi-disk media storage

This page describes where SurvNG writes media, how it chooses between several disks, and what happens when a disk fills or fails. It supports the [Recordings & storage](guide/storage.md) guide page. Deletion rules are in [Storage retention](storage-retention.md).

SurvNG places each media file on one ordinary filesystem and records its location in its indexes. It is not RAID or a union filesystem: it does not stripe, mirror, or move existing media to balance disks, and it is not a backup.

## Directories

| Interface label (Locations tab) | Configuration key | Default | Holds |
| --- | --- | --- | --- |
| **Storage Directory** | `storage_dir` | `survng/storage` | Anchor for relative media paths, setup token, TLS files |
| **Metadata Database Directory** | `database_dir` | storage directory | Event, face, appearance and search databases |
| **Recording Index Directory** | `recording_index_dir` | storage directory | Continuous-recording index |

Databases, the recording index, model packages and caches, export work files, playback caches, configuration and logs stay on local application storage. Keep them off slow or removable media so a missing media mount cannot block the application.

## Media locations

Admin → Storage & Retention → Locations → **Media locations**. At least one location is required (`media_storage.locations`); a fresh install has one, `primary`, at the storage directory.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Placement** | `media_storage.placement` | `balanced` | **Balanced free space** or **Location priority** |
| **ID** | `locations[].id` | (required) | Stable identifier stored with indexed media; letters, digits, `_`, `-`. Do not change it once media exists |
| **Name** | `locations[].name` | empty | Label in Admin and telemetry |
| **Filesystem path** | `locations[].path` | (required) | Absolute root; must exist and be unique |
| **Media roles** | `locations[].roles` | all | Which kinds of media the location accepts; at least one |
| **Cleanup trigger (% free)** | `locations[].reserve_percent` | `15` | Free-space level that starts retention pressure for this filesystem |
| **Priority** | `locations[].priority` | `100` (1–1000) | Placement weight |
| **Accept new media** | `locations[].enabled` | `true` | Off stops new placement; existing media stays readable |
| **Require a real mount** | `locations[].require_mount` | `false` | Refuse writes unless the path is on or below a mountpoint other than `/` |

Saving a change to locations, placement or the directories above rebuilds camera workers, recorders and media services in place (no process restart). The save can be refused while protected storage work is running; wait for it or cancel it in Storage Maintenance.

### Role directories

| Role (interface) | Key | Directory under the location root |
| --- | --- | --- |
| **Recordings** | `recordings` | `recordings/{camera}/{main or live}/{date}/{hour}/` |
| **Snapshots** | `snapshots` | `snapshots/` |
| **Motion audits** | `motion_audits` | `motion_samples/` |
| **Clips** | `clips` | `event_clips/` |
| **Exports** | `exports` | `exports/` |

### Recording segments and storage compatibility

Each recorder start uses its own private `.survng-<generation>` directory under the camera and source. FFmpeg writes numbered MP4 files there. SurvNG publishes each file in its normal date and hour directory as soon as it sees the open file. The name includes local time with an explicit UTC offset, a generation ID and the cut number. Existing timestamp-only names remain readable. No old recordings need to be renamed.

The first observed open anchors the recording clock. Later times use FFmpeg's media offsets so delayed writes can catch up without overwriting a file or compressing the timeline. These are recorder-side estimates of capture time. A camera discontinuity or clock drift can still affect them.

The recording filesystem must support advisory file locks and hard links within the same mount. SurvNG checks both before launching FFmpeg. For NFS, verify that the server and mount support these operations and that the service user can link files between directories. The link publishes the same file without copying the video. An existing destination is never overwritten.

While recording, the private directory holds a lease and a timing journal. A clean stop removes them after publication. After an interrupted stop, startup looks for pending files on each verified recording root for configured cameras, including disabled streams. A generation still leased by an earlier writer waits for that writer to exit. If publication keeps failing, preserve the directory and journal and check storage health and permissions. An interrupted MP4 may itself be incomplete.

## Location health

| State | Meaning | New writes |
| --- | --- | --- |
| `online` | Enabled, present, writable, mounted when required, above its cleanup trigger | Yes |
| `low_space` | Free space at or below the cleanup trigger (Admin shows **Low space · writes continue**) | Yes; retention is woken |
| `full` | The filesystem reports no free space | No |
| `read_only` | Directory not writable | No |
| `not_mounted` | **Require a real mount** is on and no mountpoint other than `/` contains the path | No |
| `unavailable` | Disabled, missing, or its status cannot be read | No |

The cleanup trigger is never a write barrier: recordings, snapshots, clips and exports keep being written below it while retention reclaims eligible recordings (if automatic cleanup is on). Two paths on the same filesystem report the same capacity and are not independent disks.

## Choosing a location

Only writable locations that accept the role are candidates.

- **Balanced free space** picks, per workload, the location with the highest weighted rendezvous score: weight = free bytes × priority ÷ 100, score = weight ÷ −ln(hash(role, workload, location)). The hash spreads cameras across equal disks; the weight favours free space and priority. The result is deterministic for the same configuration.
- **Location priority** picks the highest priority, then the most free space, then the ID.

A choice is sticky: a workload keeps its location while it stays writable and accepts the role, so similar free space never causes flapping. Assignments are held in memory and recomputed after a restart.

| Media | Workload key | When placement is checked |
| --- | --- | --- |
| Continuous recordings | Camera and source (`gate:main`) | When that recorder starts |
| Incident snapshots | Camera | On each write |
| Motion-audit images | Camera | On each write |
| Event clips | Camera and source | When each clip path is created |
| Exports | Shared | When each export job runs |

An already-running recorder keeps its directory until it restarts, even if that filesystem fills. If no location can take a role, the write fails with `no writable media location supports <role>`.

## Reading media

The recording index stores each segment's absolute path and location ID. Playback, timeline, exports, clips, maintenance and retention search every configured recording root. Snapshots outside `storage_dir` keep verified absolute paths, and every reader checks a path against the configured locations before opening it. A location with **Accept new media** off therefore stays readable.

## Disk failure

- A failed location is excluded from new placement, and its sticky assignments move on their next check.
- Index and database rows are kept. Requests for files on the missing disk fail instead of returning other files.
- Media is readable again when the same filesystem returns at the same path.

SurvNG does not rebuild missing media. Use **Require a real mount** for network and removable disks so an absent mount cannot fill the empty mountpoint on the root disk.

## Verifying mounted media

The recorder and cleanup workers share one `volume-identity.sqlite3` in the metadata directory, falling back to the recording index directory if necessary. Keep at least one directory outside all media roots. Every mounted location needs a usable identity for placement, indexed access and cleanup.

**Before starting the upgraded service**, verify the history of each root against an independent inventory or backup, including required mounts. Older recorders could first enroll a disk when recording began. If a disk was swapped after a snapshot or export was created but before that first recording, the legacy index, current database and witness can all agree on the replacement. SurvNG may accept that binding without a warning. A match establishes continuity only back to enrollment. Check earlier files and pending deletions against records from before enrollment. If ownership is uncertain, keep the service stopped and resolve the affected paths offline before upgrading.

At upgrade, keep both original database directories available. SurvNG imports earlier recording volume tokens before enrolling mounted locations, including snapshot-only locations. First enrollment pairs the database token with a `.survng-volume` file on the disk. An unavailable location can enroll on its next writable placement. A missing or mismatched witness for a known identity blocks verification. If the old databases disagree, preserve both and verify the original volume and backup before restoring matching records. Do not discard or regenerate a token to make cleanup run.

An optional local directory stays unbound at startup. With an identity database configured, the first writable placement binds it to the local disk, even if the subsequent media write fails. Mounting another disk over that directory then blocks access until the original disk returns. Use **Require a real mount** before the first placement on removable storage. SurvNG tries another eligible location when it cannot verify a volume.

### Historical media and earlier automatic enrollments

Before automatic enrollment, SurvNG checks for existing media references, deletion claims and export jobs. If records exist without a trusted volume identity, SurvNG defers cleanup and new placement on that root. An empty directory or matching filenames cannot establish ownership. Other verified locations remain eligible. The default local layout with both database directories on the media root does not require a separate identity for the local disk.

If the historical media warning appears, keep the original databases and media together. Independently verify the disk and its contents against trusted inventory and backups before explicitly reconciling the original volume. Reconciliation authorizes pending cleanup, including expired exports. Never reconcile a replacement to silence the warning.

The volume identity database advances to version 2. Back up the databases together before upgrading. Older builds reject this newer schema. A token from an earlier automatic enrollment may belong to a replacement that appeared after a snapshot or export was written. Even a matching witness on that replacement is insufficient. A required mount can retain its existing binding when a separate, matching pre-migration recording index identity confirms it. Newly guarded placements and explicit verification survive future restarts and index rebuilds.

On a historical media warning, leave the root unavailable until you can verify it. Do not toggle the mount requirement or delete a witness. A reference lost on an earlier build can only be recovered from an independent source such as a backup.

1. Stop SurvNG and keep the original metadata and index directories available. Save a consistent pre-reconciliation snapshot of the media and both database directories. Record the filesystem identity and whether each root has a witness.
2. Verify the original filesystem UUID or network export against an inventory from before enrollment. Compare media paths and hashes with trusted backups, including any files created after enrollment. If records refer to more than one physical volume at the same root, resolve them offline before authorizing **any** cleanup.
3. Only after verification, use the service account, working directory and mount namespace. The offline example below requires an explicit config path and the affected location ID. It opens the identity registry without starting the recorder or recovery workers. It can enroll other eligible empty mounts as at startup.
4. Keep `replace_unverified=False` for the verified disk bearing its own matching witness or a root without a binding. Set it to `True` **only** when an earlier automatic enrollment is known to identify the wrong disk and the independently verified original has no witness. This creates a fresh token on that original. It refuses to replace an imported identity or overwrite an existing witness. If verification fails, preserve the files and investigate the conflict before restart.

```bash
.venv/bin/python - /absolute/path/to/config.json LOCATION_ID <<'PYTHON'
import sys
from pathlib import Path
from survng.app.config import load_config
from survng.app.media_storage import MediaStorageRegistry

path = Path(sys.argv[1]).resolve(strict=True)
config = load_config(path)
location, = [item for item in config.media_storage.locations if item.id == sys.argv[2]]
root = Path(location.path).expanduser().resolve(strict=True)
registry = MediaStorageRegistry(Path(config.storage_dir), config.media_storage)
registry.configure_volume_identity(
    database_dir=Path(config.database_dir or config.storage_dir),
    recording_index_dir=Path(config.recording_index_dir or config.storage_dir),
)
gate = registry.volume_gate()
if not gate.store.needs_verification(root):
    raise SystemExit("No historical verification pending for this location")
if not gate.store.reconcile(root, require_mount=location.require_mount, replace_unverified=False):
    raise SystemExit("Reconciliation refused")
if not gate.enroll(root, placement=False):
    raise SystemExit("Recheck failed. Leave service stopped and inspect the mount.")
print("Verified", location.id)
PYTHON
```

Restart only after the recheck succeeds. Confirm the warning has cleared and monitor pending retention and export retries.

### Interrupted historical verification

With `replace_unverified=True`, SurvNG creates a new witness before committing its token to the identity database. An interruption between these writes can leave the old unverified row and a new witness. Verification stays blocked. The normal check refuses a mismatch and a second replacement attempt refuses to overwrite an existing witness.

1. Keep SurvNG stopped. Preserve the interrupted state, both databases including any SQLite sidecars, and the witness. Do not remove the live witness, copy its token into the database or repeatedly attempt reconciliation.
2. Compare read-only copies with the pre-reconciliation snapshot and confirm the original filesystem and media independently. Check whether the database commit actually succeeded. If the verified row and witness already match, recheck the root with `gate.enroll(root, placement=False)` in the offline registry above, skipping the reconciliation call. A failed check still blocks restart.
3. For a mismatch, restore the complete pre-reconciliation snapshot to an isolated recovery environment with the original paths and mount topology. Confirm the restored root was witness-free and the prior row was unverified. Repeat the offline procedure on that restored set only after independent verification. Validate the resulting binding and media records together before returning the recovered set to service. Keep the interrupted originals intact. If a consistent snapshot or independent ownership evidence is missing, leave the service stopped until the conflict can be resolved.

## Adding a location

1. Create and mount the filesystem at a stable host path.
2. With Docker, bind-mount it into the container at a stable path and use the container path in SurvNG.
3. Give the SurvNG service account read, write and search permission on the root.
4. Add the location with a permanent ID and the roles it should hold, and turn on **Require a real mount** for dedicated or network filesystems.
5. Save, and check that the location reports `online`.

No existing files move when a location is added.

## Retiring a location

1. Turn off **Accept new media**, leaving the location configured and mounted.
2. Let its recordings expire, or migrate its media deliberately.
3. Confirm no index or database rows still reference it, and run a **Full Scan** in Storage Maintenance.
4. Remove the location and unmount it.

There is no automatic drain. Moving files by hand without updating their index paths makes them appear missing.

## Evidence image format

Admin → Storage & Retention → Media → **Evidence image storage**. On save this applies without restarting camera workers. It affects only newly written incident snapshots and motion-audit images; existing JPEG, PNG and WebP files stay readable. Live snapshots remain JPEG. If the OpenCV build cannot encode WebP, SurvNG logs one warning and stores JPEG instead.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Format** | `image_storage.format` | `webp` | **WebP (recommended)** (`webp`) or **JPEG** (`jpeg`) |
| **Quality** | `image_storage.quality` | `95` | Encoder quality, 1 to 100 |

## Docker

All paths are inside the container. Mount each filesystem explicitly:

```yaml
services:
  survng:
    volumes:
      - /mnt/survng-a:/media-a
      - /mnt/survng-b:/media-b
```

Then use `/media-a` and `/media-b` as location paths. With **Require a real mount**, each must appear as a mount inside the container.

## Example

```json
{
  "storage_dir": "/var/lib/survng/media",
  "database_dir": "/var/lib/survng/database",
  "media_storage": {
    "placement": "balanced",
    "locations": [
      {"id": "array_a", "name": "Array A", "path": "/mnt/survng-a",
       "roles": ["recordings", "snapshots", "motion_audits", "clips", "exports"],
       "reserve_percent": 15, "priority": 100, "require_mount": true},
      {"id": "array_b", "name": "Array B", "path": "/mnt/survng-b",
       "roles": ["recordings", "snapshots", "motion_audits"],
       "reserve_percent": 15, "priority": 100, "require_mount": true}
    ]
  }
}
```
