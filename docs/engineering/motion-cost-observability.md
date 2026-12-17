# Measuring motion processing cost

`./survngctl status --compact` includes `cameras[].motion`, a bounded projection
of measurements already collected by the motion runtime. This supports the
CPU investigation in PRs #167 and #168. Loading this change requires deployment
and a service restart; creating or merging the PR does not change a running
process. It changes reporting only, not detection or learning policy.

The socket remains owner-only. This addition reads the camera status already
built for the request. It adds no frame acquisition, image encoding, inference,
per-frame timer, database scan, or diagnostic lease. It excludes result payloads,
stage options, debug images and errors. Stage identifiers and implementation IDs
are bounded to 128 identifier characters. Each of the qualification, observation
and fusion pipelines exports at most 64 stage rows, with an explicit `truncated`
flag. Missing or nonfinite numbers and unavailable booleans are `null`, not zero;
an unavailable motion or pipeline snapshot is also `null`.

## Fields and interpretation

| Path under `cameras[].motion` | Meaning |
|---|---|
| `analysis.preprocess_count/total_ms` | Successful preparation calls and elapsed time for resize/gray/optional blur, before ring updates. |
| `analysis.qualification_count/total_ms` | Continuous-analysis invocations and elapsed time after acquiring an analysis slot, including result/policy bookkeeping. Early returns and failures count too. |
| `analysis.capture_to_analysis_*` | Capture-to-worker handoff delay before preparation. |
| `analysis.analysis_cycle_*` | Worker cycle including preparation and inline qualification; excludes qualification later executed on a deferred wakeup. |
| `continuous_frames` / `continuous_candidates` | Completed continuous results / accepted continuous results, not physical frames or distinct incidents. |
| `pipelines.<name>.stages[]` | Stage ID/implementation, calls, failures, raw cumulative `total_ms`, rounded last/max elapsed time. Includes all invocations of that live pipeline, not only continuous qualification. |
| `limiter.analysis_wait_ms_total/max/p95/p99` | Successful analysis-admission waits, including zero waits. No lifetime wait count exists, so no exact interval mean is implied. |
| `analysis.analysis_slot_deferrals` | Deferred request episodes, not every acquisition attempt. |
| `demand` | Current policy requirements for adaptive analysis, continuous qualification, frame observers, and combined frame analysis. Independent of `detection_enabled`, worker activity and pending-work ownership. |
| `debug.enabled/expires_in_seconds` | Actual debug-lease state at snapshot time, not a request to start diagnostics. |
| `mode`, `illumination_filter_enabled`, sampling settings | Effective reported policy/settings. No assertion of loaded model identity or scene-learning convergence. |
| `refinement` | Existing queue/pending gauges and oldest job age, reused from incident status. Age starts at original job creation; it is not pure queue wait or inference time. |

All durations are **wall time, not CPU time**. Qualification overlaps its stage
durations; analysis cycles overlap inline qualification; parallel stages overlap
each other. Do not sum these as independent CPU costs. Rolling p95/p99 values
cover the most recent 600 samples: do not difference or average camera percentiles.
Preparation/qualification totals retain the existing three-decimal precision;
stage totals expose the accumulator directly, avoiding reconstruction from a
rounded lifetime average.

## Counter lifetimes and collection

Use the root `process.instance_id` and camera ID for every series, plus:

- `motion.metrics_instance_id` for motion-state counters and limiter waits;
- `motion.analysis.metrics_started_monotonic` for preparation/qualification
  telemetry, scoped to the analysis-service object;
- `motion.pipelines.<name>.metrics_instance_id` for each pipeline's stage totals.

These identifiers change on replacement of the corresponding owner.
`camera.lifecycle_generation` and each pipeline's `runtime_generation` identify
behavioral state transitions, but are not counter epochs. Scene resets leave
these cumulative metrics intact. Treat changed generations/settings as comparison
boundaries even when counters continue. Snapshots use existing component locks;
the fleet is not captured atomically. Reject missing values, counter decreases,
or owner changes when calculating interval deltas.

For one unchanged owner, interval average stage latency is
`delta(total_ms) / delta(calls)` when `delta(calls) > 0`. Retain the count,
elapsed capture duration, failures and concurrent process CPU alongside it.
Summaries should rank stages by cumulative elapsed time and call rate, while
keeping CPU attribution explicitly separate.

After deployment, adapt the existing collector to retain these fields rather
than start a second collector. Record actual request start/end, sample gaps,
settings and counter epochs. Start with the existing 15-second application
sampling policy and retain its >250 ms adaptive backoff. The prior capture
scheduled up to 120 seconds and ended with an 84.5-second state-observation gap;
never assume uniform application coverage. Continue independent process CPU
sampling and mark actual camera activity separately from detection results.

Measure payload size and request cost on the live host before interpreting a
new capture. Additional serialization cost and full service-side snapshot cost
are unmeasured; collector self CPU alone does not establish overhead. Do not
change motion policy during the attribution capture. These measurements can
identify expensive operations but do not establish recall, recording continuity,
or the CPU savings of a future optimization.

## Incident analysis cost per stage

`cameras[].analysis_cost` reports what each stage of incident analysis has
spent on that camera since the process started. It is reporting only: each
stage adds the counts and times its pass already measured.

`incident_views` counts new camera views of incidents (one per camera per
incident), the unit to divide by. `stages` has one row per stage, in the order
an incident meets them:

| Stage | Pass |
|---|---|
| `live` | The fresh live-frame check on a camera, motion, doorbell or speech notice. |
| `discovery` | One scene discovery sample. |
| `refinement` | Recorded refinement of a notice. A refinement resumed at a later stage is another pass. |
| `confirmation` | Recorded confirmation of a discovery. |
| `cover` | A recorded cover retry. |
| `tracking` | One claim of recorded tracking (one processing budget), not one incident. |

| Field | Meaning |
|---|---|
| `passes` | Completed passes. A pass that raised is not counted. |
| `detector_calls` | Object detector requests, including ones shed or preempted and retried. |
| `detector_ms` | Wall time inside those requests, including waiting for inference capacity. |
| `frames_decoded` | Recorded frames decoded. Live frames are not decoded here and count zero. For `tracking`, only frames from recordings that the session used. |
| `memory_frames` | `tracking` only: frames taken from the in-memory frame history (640 px, about 13 s at 2 fps) instead of a recording. They cost no decoder; a camera whose tracking keeps up with the live edge is served mostly from memory. |
| `decode_processes` | Decoder launches: batch reads plus single-frame fallback reads. For `tracking`, recording files opened by its frame reads; each runs one probe and one decoder. |
| `frame_reads` | `tracking` only: frame reads asked of the provider, including empty ones. At the live edge the session asks again every 0.25 s until the next frame exists, so reads well above `frames_decoded + memory_frames` divided by `max_catchup_frames_per_tick` (default 8) mean polling. |
| `decode_ms` | Wall time reading recorded frames. |
| `elapsed_ms` | Wall time of the whole pass, including waits for recordings and retries. |

Not included: depth, appearance and face models, the cover check and evidence
image reads at the end of tracking, the whole-episode cover pass and face
capture. Times are wall time and overlap across cameras; do not read them as
CPU time. Counters reset when the process restarts, so use the root
`process.instance_id` as the series key and compare two snapshots from the same
instance. Divide a stage's delta by the `incident_views` delta for a cost per
view. On-demand analysis hides tracking cost until someone asks for it, so
measure with **When to analyze extra details** set to **Automatically**.

To share the numbers, run this with the service's Python environment. It keeps
only the cost counters and numbers the cameras in id order, leaving their names
and ids out:

```bash
./survngctl status --compact | scripts/analysis-cost-report.py > analysis-cost.json
```

### Live check against recorded refinement

`cameras[].analysis_cost.live_vs_refinement` measures whether a live check that
found nothing could have spared the recorded refinement. It changes nothing:
every notice is still refined as before.

Each refinement job is counted once, when it is durably complete. The job
carries its notice's live outcome and the qualification the live decision
annotated, so the two results belong to the same notice by construction, also
across a restart. Rows are the live check, columns the refinement:

| Live row | Meaning |
|---|---|
| `unavailable` | The live check reached no verdict: no fresh live frame (unavailable, stale or of invalid provenance) or the detector request failed. |
| `nothing` | The live frame was checked and the decision kept no labeled detection. |
| `something` | The decision kept at least one labeled detection. The detector is asked at the candidate floor (`event_candidate_confidence_threshold`), so every one is at or above it. Zone, alert confidence and activity eligibility are not required; a car in an ignore zone counts. |

| Refinement column | Meaning |
|---|---|
| `nothing` | The refinement kept no scene evidence for the notice. |
| `candidates` | It kept scene evidence, but its event belongs to no incident when the job completes. |
| `incident` | It kept scene evidence and its event belongs to an incident that the parked double-check has not withdrawn. |

The number that decides whether a live miss can skip refinement is
`nothing.incident`: incidents that only the recording found. When the live
check finds something it may establish the incident itself, so `something.incident`
includes incidents the refinement only joined. `unclassified` counts completed
jobs whose outcome could not be read (a job from before this change, or the
incident lookup failed); they are not guessed. Refinements that fail, and
replays coalesced into an existing job, are not counted. Reading the outcome
costs one indexed read of the refined event per completed job, in the
refinement worker after completion; the status snapshot reads only memory.

The shareable report carries the same table per camera and in total.
