# Telemetry architecture

SurvNG separates always-on operational telemetry from temporary diagnostics.
Operational telemetry answers whether the service, cameras, detector, motion
analysis, database, and storage are healthy. It must remain compact,
bounded, and inexpensive enough to leave enabled in production.

Operational samples are summarized into one-minute intervals, retained at
one-minute resolution for 48 hours, at fifteen-minute resolution for 30 days,
and hourly for one year. Operational state transitions are retained for 90
days. Counters are stored as interval deltas; cumulative runtime dictionaries
are not persisted repeatedly.

Detailed stage timings, queue internals, copy reasons, worker details, and
episode transitions are diagnostic data. Diagnostics are scoped to a subsystem
or camera, automatically expire after a selected duration, and have a separate
storage budget. Raw images, video, credentials, tokens, and secret-bearing URLs
are never telemetry.

The operational and diagnostic stores are independent of the incident/event
database. Telemetry failure must not delay recording, incident creation, or
object detection.

## Operational metric catalog

System metrics cover CPU, application and worker memory, inference latency,
and detector demand and failures. Current GPU health remains available in the
live telemetry response without being duplicated into history. Camera metrics cover availability, live/main FPS, capture
interruptions, EMA coverage and credible episodes, and object-check outcomes.

An operational event records important transitions such as a controlled
restart, unexpected interruption, camera outage/recovery, detector failure,
sustained detector backlog, or retention failure. Repeated
equivalent events are coalesced.

## Host-local process metrics

These live only in process memory and are exposed in the owner-only
observability snapshot (`./survngctl status`); they are not persisted in the
telemetry store. Each uses a fixed-bucket latency histogram
(`survng/app/runtime_metrics.py`): memory is fixed at start-up, and a record
costs one bisect plus a few integer updates under a small lock.

Every histogram has the same shape, all durations in milliseconds:
`count`, `total_ms`, `max_ms`, `mean_ms` (since process start);
`bucket_upper_bounds_ms` (1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500,
5000, 10000) with `bucket_counts` holding one more entry for values above the
last bound; and `recent` covering the last 270–300 seconds (`window_seconds`,
`count`, `max_ms`, `max_at_epoch_seconds` — Unix time of the worst value —
and approximate `p50_ms`/`p95_ms`/`p99_ms`, each the upper bound of the
bucket holding that rank, capped at the window maximum).

- `event_loop.lag`: how late a 100 ms asyncio sleep woke, measured
  continuously by one task owned by the observability server (started and
  cancelled by the app lifespan). Adds `running` and `interval_ms`. Stalls
  longer than the interval are always observed, as lag of at least the
  stall minus the interval. A stall of 1 s or more is logged at most once per
  five minutes. `event_loop.probe_lag_ms` (one 10 ms probe per request) and
  `event_loop.tasks` are unchanged.
- `databases.domains.<name>` groups SQLite work by store. The labels are
  `main`, `jobs`, `recording_index`, `telemetry`, `exports`, `volume_identity`,
  `face`, `speech`, `ema`, `face_dataset` and `other` for an unlabelled
  `ClosingDatabaseConnection`. The metrics cover `with connection:` blocks.
  The EMA writer keeps its connection across batches and closes it at
  shutdown. Its reader owns a separate, short-lived connection.
  - `transaction_ms` covers the whole block through commit or rollback and
    any close. `statements_ms` totals time spent executing SQL, including
    SQLite busy handling, excluding subsequent row fetching. `commit_ms`
    measures pending commits at context exit and calls to `commit()`.
    On `main` it is normally one sync of the write-ahead log. The
    `survng-database-checkpoint` thread copies the log into the database file
    every 30 seconds without the writer lock. A commit does so itself only
    if the log passes 8,192 pages or that thread is not running.
  - `write_lock_wait_ms` measures only contended main writer acquisitions.
    `write_lock_hold_ms` totals the time the context owned the main writer.
    Holds overlap SQL execution, commit and work between statements.
    These phases cannot be summed to recover transaction duration.
    A window with no observed waits has no wait maximum.
  - `transactions_failed` counts exceptions escaping the context.
    `busy_errors` counts those that are locked or busy SQLite operational
    errors. This includes a rejected attempt to promote a live reader.
- `databases.main_write_lock`: the process-wide main-database writer lock.
  `acquisitions` and `contended` are counters; `wait_ms` records contended
  acquisitions only (uncontended ones wait ~0); `hold_ms` records every
  acquisition until release at commit, rollback or close. Nested reentrant
  acquisitions are recorded separately. `available` is false when the lock is
  not instrumented.
- `databases.metric_failures` and `main_write_lock.metric_failures` count
  metric recording errors; these never affect the transaction or lock.

For main read-modify-write work, start with `BEGIN IMMEDIATE` to reserve
the writer before reading. A deferred snapshot or an unfinished cursor
can hold SQLite resources needed by another writer. An attempt to write
from that state fails immediately if the process writer is already taken.
A cursor stops counting once its rows are known to be exhausted: iteration
to the end, `fetchall`, a short `fetchmany` or a `fetchone` that returns
`None`. Close a retained cursor that stopped earlier, including one whose
last row came from `fetchone`. Connection close also finalizes
unfinished readers so a retained exception cannot pin the WAL. Use SQL
for BLOB access. The main connection rejects incremental BLOB handles
because they bypass ownership tracking. Roll back and retry the whole
operation on a fresh snapshot if retrying is safe. A failed commit can
leave the transaction open, so the owner retains the writer until the
transaction ends or the connection closes.

The production soak collector (`scripts/production-soak.py`) records these
fields in each sample and flags threshold breaches in `--summarize`.

## Legacy removal requirement

The migration may temporarily compare old and new results, but the final
runtime has one writer, one reader, and no compatibility fallback. The old
`runtime_telemetry_samples` table, compressed JSON codec, legacy readers, and
shadow plumbing are removed after the one-time versioned migration succeeds.
