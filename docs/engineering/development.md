# Testing and CI

Developer notes for running SurvNG's tests and looking after the CI runner.
The end-to-end pipeline is described in [VIDEO_PIPELINE.md](../../VIDEO_PIPELINE.md).

## Python tests

Run tests through the bounded wrapper, so an interrupted or wedged native
worker cannot stay resident after the run:

```bash
scripts/run-tests.sh -q
scripts/run-tests.sh -q tests/test_docker_packaging.py
```

A run is limited to 180 seconds; set `SURVNG_TEST_TIMEOUT_SECONDS` for a
deliberately long campaign. Runs are serialized with a lock file
(`SURVNG_TEST_LOCK_FILE`, default `/tmp/survng-pytest.lock`).

`scripts/verify-architecture.sh` checks one boundary at a time:

| Suite | Checks |
| --- | --- |
| `static` (default) | Codex guidance, CI test assignment and the dependency lock |
| `lifecycle` | Manager reload, worker startup and motion admission (build the frontend first) |
| `recording` | Recorder lifecycle, retention and recording route leases |
| `media` | Fragmented MP4 remuxing with local FFmpeg and ffprobe |

## SQLite schema changes

Each first-party database adopts the v2.1 baseline independently when its
store initializes. Existing data stays in place. The store checks the file
before writing, runs its existing v2.1 schema setup, then validates the
required columns and records version 1. A fresh file follows the same path.
The main store also completes both classifier hint columns at version 2.
Version 5 adds `recording_attachment_issues` to the main store. Each incident or
observation retains at most one refused recording link. Deleting the owner
removes that entry. The migration leaves existing evidence unchanged.

Main version 6 adds revision markers for blocks of semantic embeddings.
The optional semantic index installs the change triggers when it opens.
Recording index version 2 records changes to the days in which segments
end. Both steps start with empty marker tables. No historical scan runs
inside the migration. A planner can reuse a day's file count and byte sum
only after validating its marker on the snapshot used for expiry. Reference
checks and media ownership stay independent of those counts.

Standalone semantic stores install the same transactional change markers
without issuing main-store receipts. A versioned main projection predating
version 6 reads vectors directly until the event store upgrades it. Use the
index API or ordinary SQL statements for changes. SQLite incremental BLOB
writes bypass update triggers, so external tools must never stream changes
directly into an embedding or edit its revision markers. If a tool has done
so, close all index readers and reopen them against the verified store before
using cached results.

Stop all older writers before upgrading. All local managers must use the same
persistent `.recording-ownership.lock` alongside volume identity metadata
(or the storage root for standalone stores). Keep that file in place. Linux
uses nonblocking open-file-description locks on supported 64-bit hosts.
Other POSIX builds use a coarser file lock. Never mix the two implementations
or share media with a writer outside this protocol.

Older binaries reject newer versions, including main version 6 and recording
index version 2. Before rollout, drain recording journals and
verify a recoverable, consistent backup of the databases, sidecars, identities
and matching media. A downgrade requires restoring that set while stopped.
The legacy speech and telemetry metadata counters stay at 4.

Concurrent local openers serialize schema setup using an advisory lock
on a persistent, empty `.<database filename>.schema.lock` file alongside
the database. Keep that file in place while SurvNG runs. Closing the
handle releases the lock, including on process exit.

For a new change, append a `Migration` to the owning tuple in
[`schema_migrations.py`](../../survng/app/schema_migrations.py). The tuple
position gives its version. Keep released steps immutable. Use `additions`
for missing columns and `sql` for individual statements. Leave transaction
control to the runner. Keep restart recovery and large resumable backfills
separate. Update the consumer and add a populated previous-version fixture,
a failure-and-retry test and a clean-install test in
[`test_schema_migrations.py`](../../tests/test_schema_migrations.py).

Each step holds a SQLite writer reservation, rechecks the history and commits
its changes, SHA-256 receipt and `PRAGMA user_version` together. Inspect
`SELECT * FROM schema_migrations ORDER BY version` for receipt details.
An incompatible or damaged history stops that store's initialization.
The receipts cover the migration definitions. They do not verify user data.

Before upgrading, stop writers and take a consistent backup of both database
directories and related media. Avoid mixed-version writers. For a downgrade,
restore the matching backup with the application stopped. Never decrement
a version marker or delete the history to force a downgrade. Older binaries
that predate the framework cannot enforce this check.

### Validating a restored database set

Store owners check the SQLite keys, column affinities and index definitions
before issuing or trusting receipts. Only the main owner may recreate missing
classifier and scene review indexes on a stamped store. This can take a
writer reservation and scan the indexed table. A conflicting object, ambiguous
volume root or damaged change trigger stops initialization. Preserve that file
for investigation. Restore from a known consistent set or rehearse a specific
repair on a private copy. Do not drop constraints to bypass a failed check.

Retention uses event, episode, candidate and decision links to decide which
samples it may remove. A missing link table in a restored store must never
be bootstrapped as an empty one. The schema check verifies the keys, column
order for positional writes and required foreign keys. It cannot detect rows
already lost from an otherwise valid table. Restore all linked tables from
the same recovery point and verify retained samples before enabling writers.

For an actual recovery, stop all writers, drain final recording work and
identify the exact running revision and configuration. Capture both database
trees with their sidecars, identities, volume witnesses and matching snapshots
of all media roots at that stopped point. Verify the set on isolated storage.
Check each schema history, SQLite integrity, foreign keys, representative media
hashes, index links, ownership and two full reopens before trusting it. Keep
the new state separately if the application has accepted writes since capture.
Rolling the databases back without the corresponding footage can resurrect
stale deletion claims and lose evidence. If a matching set is unavailable,
keep the newer state and plan forward recovery with the owner.

## Recorder rollback

Before switching to a build that predates recorder clock calibration,
stop recording cleanly with the current build and let final indexing drain.
Check every recording volume for pending `.survng-*` generation directories
and the recording index for pending `final-index:*` metadata keys. If any
remain, keep the matching build and storage available to complete recovery.
Never delete the lease, CSV or pending timing markers to bypass recovery.
Older builds cannot reconstruct calibrated names from a generation's initial
timestamp alone.

For an interrupted process, `tail-queued` marks a checkpointed tail.
The index worker drains `timing-batch` and moves failures back to
`timing-inbox` alongside new work. Markers survive a process restart.
Power loss and storage failure still require a recoverable backup.

Startup, the watchdog and publisher exit defer timing corrections to
index maintenance. Each pass attempts up to 16 corrections per generation
and starts no further work in that batch after 250 ms. An individual
storage or database operation can take longer. Recovery rotates through
one pending camera stream per pass. Several abandoned generations for
that stream each get a batch, so total pass time can grow with their count.

A standalone `Recorder` without index maintenance checkpoints its tail on
`stop()` but can leave corrections pending. Run the matching indexer with
the affected cameras configured, even if recording is disabled, and verify
the pending directories and metadata keys have cleared before rollback.

Retention checks generated files in pages of 128 after selection. It
protects the live writer’s last two cuts and any cuts from the earliest
pending correction onward. A retired generation remains protected until
its staging directory is gone on a verified volume. Final probes and
changes to indexed times can also defer removal. These checks assume
the original recorder layout and one owner of each generation. An alias
that resolves to a different generated path is protected.

If a journal cannot drain, retention defers that generation. A pending
final probe or a change to one indexed time range only defers that file.
Retention remembers up to 10,000 paths and generation IDs in total and
retries them after a pass with no new timing conflicts. A manual pass
can finish without deleting anything. Other eligible files get a turn
on subsequent passes. A stale directory, even an empty one missing its
lease, may require operator investigation. Verify the original volume
and recovery evidence before any repair. Do not delete a directory to
force cleanup.

Back up the recording index with the matching media. Published filenames
stay stable for open readers. A closed cut's corrected start is persisted
in the index and cannot be reconstructed from a filename alone after
the generation journal has been released.

## Recording playback soak test

Install the Playwright browser once, then scrub a day that has enough
recordings:

```bash
npx --prefix frontend playwright install chromium
DATE=2026-07-11 CAMERA=front-door SOURCE=main SOAK_SECONDS=90 SCRUBS=12 \
  npm --prefix frontend run test:recordings-soak
```

It fails on media errors, stalled playback, failed segment requests, unstable
fragment URLs, scrubber and video drift, or a timeline that does not advance.
Requests cancelled by moving between scrub positions are ignored.
`SURVNG_URL` selects the server.

To check that today's timeline picks up newly finished segments while the
page stays open:

```bash
CHECK_GROWTH=1 CAMERA=front-door SOURCE=main SOAK_SECONDS=30 SCRUBS=8 \
  npm --prefix frontend run test:recordings-soak
```

## HLS fixture test

A self-contained check of HLS segment boundaries and seeking, using the
production remux output:

```bash
python frontend/tests/fixtures/generate-recording-hls.py --output /tmp/survng-hls
HLS_RECORDING_FIXTURES=/tmp/survng-hls node frontend/tests/hls-recording-video.mjs
```

`HLS_RECORDING_SERVE=1` serves the fixture for manual testing in Safari or
another browser. `HLS_RECORDING_BROWSER=webkit` uses an installed Playwright
WebKit; `HLS_RECORDING_HEVC=1` also tests HEVC and codec changes on a browser
that supports them.

## Playback switches

On **Timeline**, `?transport=hls` or `?transport=original` forces a playback
method and is remembered in that browser; `?transport=auto` clears it.
`?playbackdebug=1` shows an on-screen readout of transport, waits, stalls,
seek times and media errors; `?playbackdebug=0` hides it. Safari and iOS
browsers play HLS natively; Chromium browsers use Shaka.

Linux Chromium has no Safari HEVC pipeline, so test Safari on a Mac and on a
physical iPhone or iPad: play across several segment boundaries, scrub to
distant times, and confirm playback resumes without a black frame. Use an
H.265 camera to exercise `hvc1` playback.

## CI runner maintenance

`.github/workflows/runner-maintenance.yml` runs `scripts/github-runner-cleanup.sh`
on the self-hosted runner daily at 05:00 UTC and on demand (**Actions →
Runner maintenance → Run workflow**). CI, nightly and Docker publish jobs run
it with `--publish` before they start.

```bash
scripts/github-runner-cleanup.sh --light        # build cache and dangling images older than 7 days
scripts/github-runner-cleanup.sh --publish      # stopped containers only; keeps build cache
scripts/github-runner-cleanup.sh --standard     # default: build cache and images older than 24 h
scripts/github-runner-cleanup.sh --aggressive   # all unused images, stale temp dirs, tool caches
```

Below 15% free space on the root filesystem (`RUNNER_MIN_FREE_PCT`), a run
escalates to the next stronger mode, except `--publish`.

Do not prune Docker volumes from CI on a host that also runs SurvNG.
