# Accelerated retention checks

From a clean checkout with the project dependencies, select the Python environment and run one or both scenarios.

```bash
PYTHONPATH=. python -B scripts/replay-retention.py --case all --rows 256 --seed 42601
PYTHONPATH=. python -B scripts/replay-retention.py --case wal --rows 4096
PYTHONPATH=. python -B scripts/replay-retention.py --case recording --rows 128
```

The command writes a JSON result on standard output and fails on a violated invariant. It takes no database or recording path. Run each revision in its own process with the same script, row count, seed and environment. Use an isolated, local temporary filesystem with working SQLite locks. Compare outcome counts first. Include the revision, Python and SQLite versions, machine and cache conditions with timing comparisons.

The recording case uses synthetic bytes with UTC segment names. It calls the real row ingester and index upsert twice to exercise an interrupted backlog. It probes quota before expiry, advances the retention clock in process, moves a recording reference and acquires and releases a playback lease. Dry planning must leave index and media untouched. The runner exercises selection separately because dry planning does not call the candidate query. An injected offline verdict produces an expected warning. A real deletion in the temporary directory then interrupts cleanup, a simulated retry deadline expires and cleanup resumes. The final recording must still have its incident reference. This covers storage behavior on local fixtures, excluding video decoding, camera capture and network storage.

The WAL case uses independent connections to a fresh temporary event store. One holds a consistent read snapshot. Two application writers contend on the shared lock with a deliberate 30 ms hold. Further transactions write fixed-size batches. Passive checkpoint observations are confined to the verified temporary database. Compare committed and checkpointed frames before and after reader release. File allocation can remain unchanged. Injected contention is a correctness check and does not estimate live latency.

Use the existing recording, lifecycle and media tests for generation recovery, timestamp cuts, leases and unavailable storage. Subsystem results do not authorize deployment.
