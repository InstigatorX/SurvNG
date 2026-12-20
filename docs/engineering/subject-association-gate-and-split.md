# Subject association: a shared gate and splitting

Design note, 2026-12-19, revision 4; [Slice 4 design](#slice-4-design) added 2026-12-20 against 72b6c76c. Written against commit c4107176 (v3.0). Line numbers refer to `survng/app/event_store/scenes.py` at that commit unless another file is named. [Problem](#problem) and the list of gaps in J describe build 7a22645 and keep that build's line numbers, marked "at 7a22645".

Status:

- Slice 1a (cleared and held parts) and the span cap are merged into v3.0 (#545, squashed into #539, merged as ca75c6a0). [Held part of slice 1a](#held-part-of-slice-1a-implementation-and-replay) and [Span cap and slice 1b](#span-cap-and-slice-1b) record what was built, the replays and the cost.
- Slice 1b is dropped: after its replay the owner kept demand tracking at 45 s. Its implementation stays on the local branch `claude/subject-association-1b-held` for reference.
- Revision 3 made slices 2 and 3 implementable: [Slice 2 design](#slice-2-design) and [Slice 3 design](#slice-3-design). Its independent design review found slice 2 buildable after minor fixes and slice 3 not ready. Revision 4 answers every finding; [Changes in revision 4](#changes-in-revision-4) lists them. Slice 2 is built (as built: [As built (slice 2)](#as-built-slice-2)). The reviewer's re-check of the slice 3 parts and question 17 are answered in [Changes after the re-review of slice 3](#changes-after-the-re-review-of-slice-3).
- Open questions 1, 2, 5 to 9 and 11 to 16 are decided (owner, 2026-12-19); see [Open questions for the owner](#open-questions-for-the-owner). Nothing open blocks slice 2 or slice 3.
- Revision 1 was reviewed independently (sound with changes; 2 blockers, 6 majors); [Changes since revision 1](#changes-since-revision-1) lists the answers. The cleared part was reviewed in code; [Changes after the code review](#changes-after-the-code-review) lists the fixes. [Changes in revision 3](#changes-in-revision-3) and [Changes in revision 4](#changes-in-revision-4) list what the later revisions changed.
- Code merged since revision 2 that touches this design: the ReID relink commits c2184e42 to a26c2f37 (read-time only, behind `entity_relink_enabled` and `entity_relink_joins_objects`, both off by default) and #542 (read-time anchor choice in `_scene_payload`). [Slice 3 design](#relink-and-find-similar) says where they meet slices 2 and 3.
- Slice 3 is committed (8b50794f, then 72b6c76c with the changes after its code review, the owner's size cap and off switch, question 18), in PR #551 with slice 2 against v3.0, and deployed for its live test. [As built (slice 3)](#as-built-slice-3) records the build. Its tests, cost budgets and replay pass; the interpreter-lock pass condition fails above the size cap, which the cap keeps out.
- Slice 4 is designed in [Slice 4 design](#slice-4-design), against 72b6c76c, for review before any code. Questions 19 to 22 are open and need the owner before it is built; the rest of the design does not depend on their answers.
- This is Tier 4 work under `AGENTS.md`. Slices 3 and 4 need independent code review before they are merged.

A subject is one real object in an incident. This note proposes two changes to how subjects are formed:

1. One gate that every path must pass before it joins two subjects or assigns a sighting to an existing subject.
2. A way to correct earlier grouping when recorded tracking brings better evidence. Today a join is never undone.

Each claim below is marked with its basis:

- `[code]`: read in the source.
- `[probe]`: reproduced with a throwaway script against a temporary store. The scripts are not in the repository.
- `[page data]`: computed from the anonymised incident pages captured during the live test of build 7a22645. The page leaves out sightings below the display threshold, which are still members of their subjects, so every such count is a lower bound. `[review]`
- `[report]`: stated by the live-test report (`build-7a22645-test-20261218T2001Z.md`, sections 1.4, 1.5, 1.7 and Part 3).
- `[review]`: stated by the independent review of revision 1; not re-checked here.
- `[measured]`: measured for this revision on synthetic data, with the method given beside the figure.
- `[inferred]`: reasoned, not checked.

The live database was not read for this note.

## Problem

The live test pressed Tracks on 10 incidents (T01 to T10, 27 real objects). `[report]`

- 2 of 26 merges were wrong.
- 4 subjects held sightings of two real objects after tracking. All four were grouped that way before tracking, and tracking did not correct them.
- Hiding of live-only subjects (`_without_covered_live_subjects`, one function, computed when the page is read) had 0 wrong results out of 10.
- In T08 (290 s, indoor), 12 `update_object_tracking` transactions took 1 s or more (worst 3,152 ms) and waits for the events lock totalled 80.5 s.

### Wrong merge (a): T08, a tracker identity switch

Track 18 boxes both people while they embrace (+177.4 to +182.8 s), is on person A at +183.8 and +184.1 s, and is on person B from +185.4 s to the end. A refinement sighting of person A at +184.04 s lay on the track at that time and joined the track's subject, which is otherwise person B. `[report]` The join followed the evidence it was given. The tracker is out of scope here; [How far a tracker switch spreads](#how-far-a-tracker-switch-spreads) says what the gate and the split limit.

### Wrong merge (b): T09, an untrusted live sighting

A single live-check sighting of person A at a doorway (+104.61 s, `frame_geometry_trusted` false) ended in person B's subject. The report inferred the path was `_scene_claim_glimpses`. The page snapshots taken during tracking refute that:

- The live sighting's own subject kept its id and gained track 2's first two tracked sightings (+65.81 and +66.18 s) while it held 3 sightings in all. `[page data]` A glimpse claim keeps the track's subject and removes the glimpse's, so it cannot produce this.
- Track 2 (person B) begins at +65.81 s in the place where the live sighting is 38.8 s later. The two boxes overlap by 0.71. `[page data]`
- A new sighting with no alias and no shared frame is assigned by `_scene_continued_subject` (line 1768 at 7a22645). `[code]`
- Tracking started from the Tracks button is a demand job. `_finish_evidence_commit` sets `notify = activity = not demand` (`evidence.py` lines 153 to 158), and `_scene_ingest` passes that `activity` on to `_scene_project` (`scene_admission.py` line 566). `[code]`
- With `activity` false, `_scene_continued_subject` treats any overlapping sighting within 45 s as direct evidence (`direct = SUBJECT_REST_SECONDS`, line 1001 at 7a22645). With `activity` true the window is 2 s. `[code]`
- `_scene_continued_subject` never reads `frame_geometry_trusted` or `frame_source`. `[code]`
- A synthetic case reproduces it: a lone live sighting at a place, and a track that starts there 38.5 s earlier and walks off. With `activity=False` they become one subject, whether the live sighting is trusted or not. With `activity=True` they stay two. `[probe]`

So the track's first sighting adopted the live sighting's subject, and the alias then sent the whole track there. A later join moved everything into person B's refinement subject; a shared-frame join at +67.18 s fits the snapshots (the tracked and refinement boxes of that frame overlap by 0.99), but that step is `[inferred]`. The cause that the probe isolates is the 45-second window: the merge happens with a trusted live sighting too. Geometry trust is a second, separate weakness of the same path. `docs/tracking.md` documents the 45-second rule for "evidence recorded as context"; demand tracking of moving people is not such evidence.

### Subjects holding two objects

| Run | Subject | How the second object got in | Basis |
| --- | --- | --- | --- |
| T05 S4 | car B plus 2 sightings of car C | One refinement key holds sightings at +12.55 s (car B) and +16.05, +16.55 s (car C). | `[page data]` |
| T06 S4 | car A plus 2 sightings of car C | One refinement key holds +5.49 s (car C) and +10.45 s (car A). | `[page data]` |
| T08 S1 and S12 | person A and person B, boxes swapped at +148.15 and +157.08 s | Two refinement keys, each with 7 sightings from +130.35 to +157.08 s and gaps of up to 9 s, exchange places in their last two frames. | `[page data]` |
| T09 S2 | person A plus 7 sightings of person B | One refinement key jumps to person B at +103.37 s. That puts person B's place into the subject, and person B's next key (+103.6 to +104.6 s) then continues it. A third key (+74.11 to +82.98 s) joined by continuation. | `[page data]`; the continuation step is `[inferred]` |

A refinement key comes from the refinement pass's own grouping over a few sparse samples of one event (`object_detection.py`, `_recorded_result`). `[code]` It is weak identity evidence, yet the alias path trusts it without any check.

Only two sightings in the test break the "one place at one instant" rule exactly: T08 S1 at +157.08 s and T09 S2 at +104.10 s. Both are a refinement box and a tracked box in one frame. `[page data]` The refinement box was stored first; the tracked box arrived later through its alias, which checks nothing. `[code]` A synthetic case reproduces it. `[probe]`

The other wrong sightings are not at the same instant as anything else in their subject. They are caught by a wider test: where the subject's own track was at that time. Of 312 main-recording sightings that are bracketed by their own subject's tracked samples, 8 overlap the track's box by less than 0.3. They are the 2 swapped boxes in T08 S1, 5 of the 7 person B sightings in T09 S2, and 1 sighting in T09 S4 at +103.37 s that the report did not list (probably the other half of a swap; not checked against frames). The lowest overlap among the remaining 304 is 0.34, and only that one is below 0.5. `[page data]`

## Current association paths

Membership is the `object_id` column of `scene_observations`. Thirteen paths lead to a write of it. Line numbers are at c4107176. `J` in the table is the check inside `_scene_join_subjects` (1025 to 1045): it refuses when either subject is locked or has a label override (V1), and otherwise applies V2 and V3 through `join_verdict` (cleared part of slice 1a). At 7a22645 it refused on a lock or label override, or when any two sightings on one camera within 0.01 s overlapped by less than 0.5.

| # | Path | Trigger | What it checks | What it misses |
| --- | --- | --- | --- | --- |
| 1 | Alias assignment, `_scene_project` 2029 to 2041, 2067 | A new sighting whose key already has an alias | Non-tracking key: `assignment_verdict` (V2, V3) on the alias subject; a refused sighting is judged as if it had no key (held part). Tracking key: nothing | A tracking key follows its alias unchecked until slice 3 |
| 2 | Shared-frame assignment, 2042 to 2058 | A new sighting; one unlocked subject has the same detection in the same exact frame (overlap 0.95) | Same recording, exact timestamps, label, unlocked, `assignment_verdict` (held part) | Nothing material |
| 3 | Shared-frame join, 2055 | As 2, when the sighting's key already points to another subject | J | See J below |
| 4 | Continuation, 2060 to 2064, `_scene_continued_subject` 1169 to 1381 | A new sighting with no alias and no shared frame | Label, unlocked, subject elsewhere in the frame (0.65, clock-aware), same pass, recording gaps, ambiguity, the direct, path and rest rules, `assignment_verdict` per candidate, V4 and the span cap (held part, span cap) | The 45 s rule applied to demand tracking (kept by the owner); the subject's track for a tracking key |
| 5 | Replay join, 2017 to 2022 | A stored sighting is projected again and its key's alias names another subject (join at 2020). The alias is created again on replay when the key has none (2021 to 2022). | J | Re-joins two halves of a key that was separated without a lock `[probe]` |
| 6 | Glimpse claim, `_scene_claim_glimpses` 1623 to 1658 | A keyed sighting stored after an earlier one of its key | Glimpse has no key and one sighting, same label, time window, continuation as judge, J | The judge's gaps as in 4 |
| 7 | Settle, `_scene_settle_subject` 1383 to 1434 | Every subject that received a sighting in the batch | Unlocked, 1 to 45 s old, stayed put, nobody else there, rested subject not elsewhere, J | It refuses when the new subject already spans more than 45 s, so its result depends on how large the batch was. `[review]` |
| 8 | Explained by a track, `_scene_absorb_explained_subjects` 1436 to 1621 | The event's stored objects report tracking `complete`, `completed` or `interrupted`. That is read on every projection of the event (2111 to 2115), so the path runs again on every replay of a tracked event. | Every main sighting on one track (place, reach, rivals), live sightings near the track by `_live_near`, unlocked, fits exactly one track, J | All or nothing per subject: a subject that holds two objects fits no track or two, and stays mixed. Removed in slice 4: the repair makes these joins ([Slice 4 design](#slice-4-design)) |
| 9 | Shared frame across merged incidents, `_scene_merge_shared_objects` 1660 to 1673 | Incidents are merged (operator merge 3486 to 3502; identity connection, `_connect_scene_incidents` 3300 to 3307) | Same source observation, J | Nothing material |
| 10 | Identity connection, `update_scene_identities` 3309, join at 3399 | An accepted identity connects two cameras' incidents | One person subject per event, intervals do not overlap, route windows, J | J's same-instant test is per camera, so it never applies here (acceptable) |
| 11 | Operator associate, `correct_scene_incident` 3549 to 3557 | Operator | Subjects belong to the incident | Writes directly, not through `_scene_join_subjects` (slice 2 routes it) |
| 12 | Operator separate, 3558 to 3576 | Operator | Sightings belong to the incident | Writes directly; the only caller of `_scene_rebuild_corrected_aliases` (1142 to 1155) (slice 2 routes it) |
| 13 | Operator incident split, 3503 to 3533 | Operator | Episode selection | Writes directly; stays so in slice 2 |

Gaps in J itself at 7a22645 `[code]`:

- It compares a live sighting with a main-recording sighting as if their clocks agreed. The live check is stamped up to 1.04 s late `[report]`, so the same moving car can fail the overlap test. T05 S2 and S1 are both car A; a live box of one and a refinement box of the other, stamped within 0.01 s, overlap by 0.13. That pair would block any join of the two. `[page data]`
- It ignores `frame_geometry_trusted`.
- It does not look at where the retained subject's track was between samples.
- Its SQL joins on `abs(b.captured_epoch-a.captured_epoch)<=0.01`, which cannot use the time index: every row of one subject is compared with every row of the other.
- It moves aliases and embeddings but not `object_classifier_ignored`, and it refreshes no alert entries (see [What a move must carry](#what-a-move-must-carry)).

The first, third and fourth gaps are closed by the cleared part of slice 1a.

Corrections to the code leads this work started from:

- `update_scene_identities` is the identity-connection path, not the operator path. Operator corrections are in `correct_scene_incident`.
- At 7a22645 `_live_near` (line 528 at c4107176) was the only place that read `frame_geometry_trusted` in this file, for hiding and path 8. Since the held part of slice 1a the continuation judge reads it too (`untrusted_live`, `EPISODE_UNTRUSTED_LIVE_SQL` 168).
- At 7a22645 the insert path bypassed the join check through paths 1, 2 and 4. Path 1 produced the same-instant conflicts. The held part of slice 1a gates all three, path 1 for non-tracking keys only.

## Clocks and sources

Every rule below that compares two sightings in time first asks which clock stamped each. `[code]` for the source names; the classes are this design's.

| Class | `frame_source` | Why |
| --- | --- | --- |
| Main | `recorded_main`, `tracking` | Timed by the main recording (`EXPLAINED_MAIN_SOURCES`). |
| Live | `live_fast_path`, `live_discovery`, `live_fallback` | Timed by the live stream. `live_fallback` is a live frame used when no recorded frame could be read (`object_detection.py`, `_live_fallback_result`); it is in neither of the two existing constants. |
| Unnamed | missing, or any other value | Rows from before the field existed. |

Rules:

- A main sighting and a live sighting are never compared as one instant. A pair with one of each takes no part in V2, and a live sighting takes no part in V3.
- Two sightings of the same class are compared as today.
- An unnamed sighting is compared with either class, as today. This keeps stored rows from before the field under the check they had.
- `frame_timestamp_exact` false: the timestamp is used as given, in V2 and V3 as J does today. The audit counts a violation that involves an inexact timestamp separately, so the next live test shows whether inexact main timestamps produce false vetoes. How often main timestamps are inexact is not known. `[review]`
- `_live_near` is used only where it is used today: hiding, and live sightings that go along with their subject in path 8 (later in the repair). It is not a gate rule: for people it accepts any overlap above zero, which is too loose for a match, and it fails for a walking person seen 1 s apart, which is too strict for a veto. `[review]`

For path 4 (held part of slice 1a, now implemented; see [Held part of slice 1a](#held-part-of-slice-1a-implementation-and-replay) for what it changed), the rule was proposed as:

- A stored sighting of the other clock class is never same-frame evidence. It cannot show that a subject is "elsewhere in this frame", and it is skipped by the 0.65 same-frame test.
- Across classes, a stored sighting can still be the place a new sighting is matched to, under the existing direct, path and rest rules, with timestamps as given. The clock difference (up to about 1 s) is inside the 2-second direct window.
- As implemented, one exception: a new live sighting with untrusted geometry is still compared with main sightings in its frame. That is the replacement the condition below asks for.
- Cost to check before adopting it: today the same-frame test can also stop a live sighting of one person from continuing a subject of another person who is seen by the main recording at that timestamp. Removing it across clocks removes that protection along with the false refusals. Live-involved duplicates were 68 of 88 in the previous test and 31 of 57 in this one `[review]`, so this rule decides many cases either way. It needs a replay on page data before it is implemented.
- Condition: this same-frame test is what keeps the three T08 pairs of different people apart today (see [Effect of the cleared part](#effect-of-the-cleared-part-on-the-tests-merges)). A path 4 that tells the clocks apart must ship with a replacement for it: V4, or a geometry-trust check in the continuation judge. A store test fixes the result that must survive (`test_untrusted_live_sighting_beside_a_tracked_person_stays_its_own_subject`).

## Invariants

Each invariant has a check that can be run on a stored incident or in a test. "Main sighting" means a sighting of the main class above. "Unlocked" means neither `association_locked` nor `label_override` is set.

| # | Invariant | Observable check | Today |
| --- | --- | --- | --- |
| I1 | One place at one instant. In an unlocked subject, two sightings on one camera within 0.01 s, of comparable clock classes, overlap by at least 0.5, whatever their labels. | `audit_subjects`: pair scan per subject. | 2 violations `[page data]` |
| I2 | On its own track. In an unlocked subject, a main sighting bracketed by the samples of one of the subject's tracks within reach (0.6 s vehicles, 1 s otherwise) overlaps the interpolated track box by at least 0.3. | `audit_subjects`: per sighting against each track of its subject. | 8 violations of 312 `[page data]` |
| I3 | Untrusted live geometry is not positional evidence. (a) A stored untrusted live sighting is never the place that a main subject is extended from beyond the direct window, never links two main subjects, and never vetoes. (b) Strict form: an untrusted live sighting is never itself matched by place. | Gate unit tests; refusal counters. | (a) broken in path 4 at 7a22645 `[code]`; holds in path 4 with the held part of slice 1a, after its review. Its scope is the relation to main subjects (any sighting not on the live clock): a stored untrusted live sighting is no place for a new main sighting of such a subject, and for a new live sighting a place, or one end of an interpolated place, only within the direct window, never extended along a path or by rest; it never vetoes a main sighting. Live against live is one image space and is not restricted: a stored untrusted live sighting in a new live sighting's frame still shows that its subject was elsewhere, V2 compares two live boxes, and a live-only subject is judged for a new live sighting as before. For a new main sighting, a live-only subject's untrusted live sightings within the direct window are its place when it has no other (the live check saw the object first). Span cap (owner, 2026-12-19): a new untrusted live sighting joins a subject that holds a sighting not on the live clock only within 2 s of one of those sightings; its other live sightings do not count. See [Span cap and slice 1b](#span-cap-and-slice-1b) for the one arrival order it does not cover. (b) not adopted (owner: option (a) of question 1). |
| I4 | Live and main clocks are never treated as the same instant ([Clocks and sources](#clocks-and-sources)). | Gate unit tests; regression case from T05. | Broken in J at 7a22645 (closed by the cleared part of slice 1a) and in path 4 (closed by the held part, with the exception for untrusted live sightings) |
| I5 | Operator corrections stand. No automatic join or move takes a stored sighting into or out of a locked subject, or changes a label override. A new sighting may still follow its key's alias into a subject the operator associated, as today; a new sighting is never assigned by place to a locked subject, as today. | The write primitives refuse and count; tests compare a locked subject's sightings before and after every automatic pass. | Holds, by separate checks in each path |
| I6 | One writer. Only the join and move primitives, the insert of a new sighting, and the operator's incident split (path 13; until slice 2 also the associate and separate statements) change `scene_observations.object_id`. | Two static tests scan the SQL text in the package's string literals, one for writes of `object_id` and one for writes of `scene_track_aliases`, and name the functions allowed to hold them. They are a tripwire, not a guarantee: a statement built at run time, or a spelling the pattern does not know, passes unseen. | At c4107176: the join's update, the insert, and three operator statements (associate, separate, split), reached from 13 paths `[code]`. The static tests exist from the cleared part of slice 1a (`tests/test_scene_association_gate.py` 643 to 699). |
| I7 | Side tables follow. After any join or move: each alias names a subject that holds at least one sighting of its key in the episode; no demoted key has an alias; each embedding with an observation id names that observation's subject. Alert entries of every affected event are current after the next drain of the projection worker, not necessarily at commit; after an operator correction or a repair they are current at commit. | Audit: SQL counts that must be zero (slice 2, [Slice 2 design](#i7-audit)). The number of keys whose sightings lie in two subjects is reported, not required to be zero. | Alert entries of other events stay stale until their next projection `[code]` |
| I8 | The repair is idempotent and does not depend on row order. For a fixed stored state (sightings, which subject each track is in, locks), the plan is the same whatever order the rows are read in, and after applying it a second run plans nothing. It does not make the result independent of how the provisional grouping arose: a sighting that no track can place keeps its provisional subject. | Tests: shuffled row order gives the same plan; a second run is empty; path 8, repair, path 8, repair reaches a fixed point within two rounds (from slice 4, which removes path 8: repair, replay, repair, replay). | No repair exists |
| I9 | A regrouping after the fact never raises notification. The repair writes no notification outbox row, in demand and in eager mode, and it never changes an event's alert decisions from not allowing a notification to allowing one. | Tests in the style of `tests/test_demand_tracking_notifications.py`, for both modes, including the next notifying change after a repair. | Not applicable yet |

## What a move must carry

Everything keyed by subject id, and what happens to it today `[code]`:

| State | Keyed by | On a join today | Needed for a split or move |
| --- | --- | --- | --- |
| `scene_observations.object_id` | sighting | Updated | Updated per sighting |
| `scene_track_aliases` | episode and key | Repointed by subject id | Rebuilt for the moved sightings' keys from the resulting membership (`_scene_rebuild_key_aliases`, slice 2). A key whose sightings end in two subjects loses its alias and must not regain it on replay: an automatic move demotes it ([Demoted keys](#demoted-keys)); an operator move locks the subjects, as today. |
| `appearance_embeddings.scene_object_id` | subject, with `observation_id` on newer rows | Updated by subject id | `_scene_remap_appearance` (1132 to 1140) derives it from the observation. Rows without an observation id stay with the source subject. The deferred ReID backfill (`appearance_backfill.py` 503 to 510) reads a sighting's subject, runs inference, and then inserts through `AppearanceIndex.append_event` (`appearance_index.py` 220 to 242) with the subject id it read; a join or move in between leaves that row on the old subject. This race exists for joins today. Slice 2 closes it at the insert: a row with an observation id takes the observation's current subject in the insert statement ([Slice 2 design](#embeddings)). |
| `scene_alert_entries` | event, subject, outcome | The trigger `scene_alert_observation_moved` (846 to 852) drops the event's `scene_alert_state`; entries are rebuilt only when that event is next projected | The same trigger also queues the event in `scene_alert_dirty_events` (slice 2). Inside projecting transactions the rebuild stays lazy; the projection worker's drain rebuilds queued events in its own short transaction. Operator corrections and repairs rebuild their events at commit ([Alert rebuilds in slice 2](#alert-rebuilds-in-slice-2)). |
| `scene_alert_decisions.payload_json` | event; each entry names a subject and its last observation | Rebuilt with the entries | Same. `_scene_payload` rewrites each entry's subject from its observation when the page is read (2458 to 2470, through the relink mapping when that is on), so a reader never sees a missing subject, only stale grouping. |
| Notification payload | incident revision | `_scene_changed` writes one outbox marker; the payload is built from `_scene_payload` | The repair calls `_scene_changed` with `notify` false in both modes, and pins eligibility ([Alerts and notifications](#alerts-and-notifications)). |
| `covered_live_subjects` | computed on read | Nothing stored | Nothing stored. A move can change which subjects are live-only, and the next read reflects it. |
| Retrospective decision marks | decision | Not affected | The repair's pin adds marks ([Eligibility pin](#eligibility-pin)). Operator moves add none (question 12 (a)). |
| `object_classifier_ignored` | classifier and subject | Not moved (gap) | Join: the union (question 9, decided), minus classifiers the joined subject now has a tag for ([Classifier ignore marks](#classifier-ignore-marks-question-9)). Move: marks stay with the source subject. |
| Classifier tags and samples | observation | Follow automatically | Follow automatically |
| Face bindings, incident title facts, priority candidates | computed from the payload | Follow automatically | Follow automatically |
| `scene_objects` row of an emptied subject | subject | Left in place, unreferenced | Same |
| `scene_demoted_track_keys` (slice 2) | episode and key | Removed when a join brings all the key's sightings into one subject | Written by an automatic move that leaves a non-tracking key in two subjects |
| Subject ids held by the page (Find similar, trail, related incidents, correction forms) | browser state | The id of a joined-away subject disappears; corrections are guarded by `expected_revision` | Same class of staleness as today's 26 merges per test run. A repair moves the revision once, so a correction form opened before it gets one `SceneConflict` and must be reloaded (question 6, accepted). |

## Design alternatives: the gate

| | G-A: patch each path | G-B: shared gate module (recommended) | G-C: enforce in the database |
| --- | --- | --- | --- |
| What it is | Add the missing checks to paths 1, 4, 6, 7 and J where they are. | A pure function gives a verdict on "these sightings in that subject". Two write primitives, join and move, are the only writers and always ask it. Paths keep their own reasons to propose an association; the gate holds the reasons to refuse. | A trigger on `scene_observations` calling an application-defined overlap function, or a uniqueness rule per subject and frame. |
| Correctness | Fixes today's holes. The next path or the next invariant is missed again; this is how the current state arose. | One list of invariants, one place to test them, a refusal reason for every decision. | I1 only. Cannot express I2 to I5, and a refusal surfaces as a failed statement. |
| Cost under the events lock | One or two indexed lookups per new sighting. | The same lookups, issued once. J's unindexed pair scan is replaced by range lookups. | A function call per row on every write of the table, including writes that cannot break anything. |
| Migration and stored data | No schema change. | No schema change. Stored violations are left for the repair. | Fails on rows that already violate it. |
| Operator corrections | Each path keeps its own lock test. | The primitives refuse automatic writes that touch a locked subject; the operator passes explicit authority and uses the same primitives. | Triggers cannot tell an operator from a rule. |
| Alerts and notifications | Unchanged. | The primitives own the side tables. | Unchanged. |

G-B is recommended. The review agreed.

### What the gate refuses

Vetoes for an automatic join of two subjects:

- V1 (I5): either side is locked or has a label override.
- V2 (I1): a sighting of one side and a sighting of the other, on one camera within 0.01 s, of comparable clock classes, overlap by less than 0.5.
- V3 (I2): a main sighting of one side is bracketed by the samples of one track of the other side within reach, and overlaps the interpolated box by less than 0.3. A track is the sightings of one tracking key on one camera, with at least 2 samples. Reach is 0.6 s for a vehicle's track and 1 s otherwise, on each side; the track's label decides, read from its first sample as path 8 reads it. A sighting on an unnamed clock is not judged. A sighting within 0.01 s of a sample is V2's case and is not judged again. `SUBJECT_ELSEWHERE_OVERLAP` already has the value 0.3 and this meaning.

V1 to V3 are implemented in `_scene_join_subjects` (cleared part of slice 1a).

For assignments of a new sighting (paths 1, 2 and 4), implemented with the held part of slice 1a as `assignment_verdict`:

- The same V2 and V3 with "one side" being the single new sighting. V1 does not apply to an assignment by alias (I5).
- V4 (I3a): a stored untrusted live sighting is skipped wherever a path looks for the place a subject was, beyond the direct window. Its exact scope, as implemented, is in [Held part of slice 1a](#held-part-of-slice-1a-implementation-and-replay).

A veto returns a reason code. The store keeps cumulative counts by reason ([Observability](#observability)). No per-decision log line.

What a path does after a veto:

- Paths 3, 5 to 10: the join does not happen, as today.
- Path 4 (held): that subject is not a candidate. Vetoed candidates are removed before the ambiguity test, as subjects that are "elsewhere" already are; a case that was ambiguous between two subjects can therefore resolve to the one that is not vetoed. A test fixes this behaviour.
- Path 1 with a non-tracking key (held): the sighting is not sent to the alias subject; it is judged as if it had no key. The alias stays, and it still names a subject that holds sightings of the key (I7). A replay reaches the same verdict from the same stored sightings, so this needs no new stored state.
- Path 1 with a tracking key: no gate until slice 3. The track is kept whole; the conflict is with an older non-tracking sighting, which is the one to move out, and only the repair can do that. A lookup per tracked sighting would add cost in every batch for a count nobody acts on. `[review]`

### The demand-tracking rule (held, slice 1b)

`activity` is false at these call sites `[code]`:

| Call site | What it stores | Rule it should keep |
| --- | --- | --- |
| `evidence.py` 153 to 162, `_finish_evidence_commit` under a demand job (both passes) | Tracked sightings of a demand tracking job: moving objects, dense samples | Changed by this slice (see below) |
| `store.py` 1758, tracking cover commit under a demand job | The cover of a demand-tracked event | Same as the row above; it is the same job |
| `best_cover.py` 403 | Best-cover promotion: re-projects stored sightings, adds none | Unchanged (45 s); it only replays |
| `scene_admission.py` 566, `supported and activity` | Evidence of an event whose activity decision is unsupported | Unchanged (45 s): evidence at rest is what the rule was written for |
| `scene_admission.py` 744, `_project_acquired_context` (`context_only`) | Context recorded around an incident | Unchanged (45 s): this is "evidence recorded as context" in `docs/tracking.md` |
| `record_scene_observations(activity=...)`, line 3232 | Its one caller (`decision_handler.py` 794) passes the default, true | Not affected |

Three rules for demand tracking were probed on synthetic cases. `[probe]` "Narrow" is the review's suggestion: direct evidence within 2 s, and the 45-second rest inference kept, which needs a history of at least 1 s in which the stored subject stayed put.

| Case | Wanted | Today | Narrow | As eager |
| --- | --- | --- | --- | --- |
| Lone untrusted live sighting at a doorway; a walker's track began there 38.5 s earlier | 2 | 1 | 2 | 2 |
| The same with a trusted live sighting | 2 | 1 | 2 | 2 |
| One object at rest for 2 s, then its track resumes 10 s later and stays 60 s, stored as one batch | 1 | 1 | 1 | 2 |
| The same stored in 8-second batches | 1 | 1 | 1 | 1 |
| Another object rested for 2 s; 28 s later a walker's track begins there and walks off | 2 | 1 | 1 | 2 |

- "As eager" splits a stationary subject when one batch spans more than 45 s, because settle then refuses. Batch size follows an adaptive persist interval (`object_track/session.py` 1467 to 1502), so the result would vary run to run. `[review]`
- "Narrow" fixes wrong merge (b) and has no case that is worse than today. It keeps one error that today's rule also has (last row).

Recommended: the narrow rule. Open question 2. The owner first chose it, but the replay of the page data found a case worse than today ([Span cap and slice 1b](#span-cap-and-slice-1b)), and the owner then kept 45 s (owner, 2026-12-19, after the replay).

The first draft also restricted glimpse claims (path 6) to main-recording glimpses. That is withdrawn. Wrong merge (b) did not go through a glimpse claim, and the restriction would have removed one of the two ways a live sighting joins a main subject. `[review]`

## Design alternatives: splitting

| | S-A: repair pass in the finishing transaction | S-B: derive membership when the page is read | S-C: per-sighting repair computed outside the lock (recommended) |
| --- | --- | --- | --- |
| What it is | Next to path 8, when tracking finishes: find sightings that break I1 or I2 and move them out. | Store only sightings, keys and corrections. Compute subjects in `_scene_payload`, as hiding is computed. | Stored membership stays an accumulated record. When tracking of an event finishes, one pure function plans, for each sighting that tracks can place, the subject it belongs to. The plan is computed on a read snapshot and applied as a difference in a short guarded transaction. |
| Correctness | Repairs violations only. Duplicates that break no invariant stay (in the test, the 11 refinement-only and 15 overlapping-in-time subjects). | Always consistent with the evidence. But the alert path needs a subject when a live sighting is stored ("one alert per subject and outcome"), before any read. | Per sighting, so it both splits and merges. Idempotent and independent of row order (I8). Trusts tracks. Sightings that no track can place keep their provisional subject, which still depends on arrival order. |
| Cost under the events lock | Adds work to the run's last transaction, the slowest in T08 (3,152 ms; that it is the finishing one is `[inferred]` from its time). | No write cost. Every payload build recomputes: T08 holds 1,680 sightings after tracking `[page data]`, and cards, facets, classifier queries and search all join on `object_id` in SQL and would each need the same computation or a cache of it. | Computation holds no lock. The apply is one statement per moved sighting plus side tables (77 moves in the T08 replay). Estimated; slice 3 has a cost pass condition. |
| Migration and stored data | None needed; old incidents keep their mix. | Every reader of `object_id` changes at once (at least `object_classes.py`, `semantic_search.py`, the alert entry SQL, card and facet SQL, identity connection). Stored ids must be replaced by a stable derived id. | No reader changes. Existing incidents can be repaired later by the same function. |
| Operator corrections | Lock tests as today. | Corrections must be re-expressed as constraints on sightings, a new model. | Locked subjects are fixed inputs: their sightings are not candidates and not targets. |
| Alerts and notifications | Entries rebuilt for affected events. | Alert entry keys change whenever derivation changes. | Moves keep existing subject ids; no outbox row; eligibility pinned (I9). |

S-C is recommended. It is a repair, not a derivation of the whole partition: the first draft overstated it. Read-time derivation suits hiding because hiding changes no identifier and no stored reader depends on it. Membership is different: alerts need it at write time and many SQL readers join on it. What is copied from hiding is its shape: one pure function, all inputs stored, the same answer whenever it runs on the same state.

### The repair rule

Inputs, read in one read transaction: the incident id and revision; the episode's sightings; the subjects' lock flags; which events' tracking has finished.

Definitions. None of them refers to which subject a non-tracked sighting is in.

- A track is the tracked sightings of one tracking key with at least 2 samples, of an event whose tracking has finished. Tracks of an unfinished event are not inputs; their sightings are neither sources nor anchors.
- The pass of a sighting is as in path 8 (`pass_of`): its key's namespace within the event, a tracking run keeping its run id.
- A sighting `x` has a neighbour when another detection of its own pass, of a kin label, in its frame, overlaps it by at least 0.3 (path 8's `single`).
- A track `T` has a rival in one of its frames when a detection of `T`'s own tracking run with another key, or a main-time detection with no key, of a kin label, overlaps `T`'s sample there by at least 0.3, other than `x` itself. A keyless main-time detection that passes the place test against `T`'s sample is `T`'s own object, not a rival (the event's own box of the tracked object overlaps it by about 1.0). This replaces path 8's `alone`, which skips rivals by subject id (1530 to 1537) and therefore changes its answer when a sighting moves. `[review]` A detection of another tracking run is not a rival: a second run sees the same object again.
- `x` is on `T` when: `T` has samples on both sides of `x` within reach (or one within 0.3 s at an end of `T`, or one in `x`'s frame); `x` passes path 8's place test against `T`'s box there (overlap 0.65, area ratio 0.6, centre within a quarter of the shorter side); `x` has no neighbour; and `T` has no rival in the frames used.
- `x` is off `T` when it shares a frame with a sample of `T` and overlaps it by less than 0.5 (I1), or is bracketed by `T`'s samples within reach and overlaps the interpolated box by less than 0.3 (I2).
- The run of `x` is the sightings of `x`'s key with no gap above 1 s between neighbours in time. A sighting with no key is a run by itself.

For each main sighting `x` that is not tracked and whose subject is unlocked, the first rule that applies decides:

1. Place. The tracks `x` is on all lie in one unlocked subject. `x` belongs to that subject.
2. Follow. `x` is on no track; the tracks that the other sightings of its run are on all lie in one unlocked subject; and `x` is off no track of that subject. `x` belongs to that subject.
3. Detach. `x` is off a track of its own subject. `x` leaves for the detach target defined in [Slice 3 design](#detach-target) (blocker 3): an existing subject without tracks whose main sightings all carry `x`'s key, if exactly one fits; otherwise a new subject per key and source subject. A sighting with no key always gets a new subject.
4. Otherwise `x` stays.

A last check, on the result, after the followers and the detach groups are known: in the membership the plan would produce, a moved sighting that is in a V2 conflict (one camera, within 0.01 s, comparable clocks, overlap below 0.5) with another sighting of its new subject does not move. If both sightings of the pair were moving, neither moves. Dropping a move can leave a sighting beside another that moves in, and can change the followers, so the check and the follow rule repeat until nothing more is dropped. Each round only removes moves, so it ends, and the order of removal is fixed, so it keeps I8 ([Repair plan](#repair-plan)).

Afterwards:

- A non-tracking key whose sightings now lie in two subjects is demoted ([Demoted keys](#demoted-keys)).
- A subject whose main sightings all move to one subject sends all its live sightings along, trusted or not, without a place test (question 8, decided). The sighting was already in that subject, so the move adds no positional claim. When the main sightings go to two subjects, or some stay, the live sightings stay. Path 8 keeps its own `_live_near` rule until slice 4; slice 4 proposes keeping that test for followers whose geometry is not untrusted (question 19).
- Tracks are never divided or moved, and track-to-track links made by the gated paths are not re-judged.

Why I8 holds: rules 1 and 2 depend only on the stored sightings and on which subject each track is in, and the repair never moves a tracked sighting. A sighting moved by rule 1 or 2 is then already where the rule puts it. A sighting moved by rule 3 is in a subject without tracks and can no longer be off its own subject's track. So one application reaches a fixed point of the repair.

Path 8 and the repair together: path 8 never takes a sighting out of a track's subject. Its "track" is every tracked sighting of a subject, across keys and events (1455 to 1468), so its place test alone does not show that a detached sighting stays out: where a subject holds two tracking keys side by side, a sighting off one of them can still fit the subject's combined samples. What keeps it out is the join: path 8 joins through `_scene_join_subjects` (1620), whose V2 and V3 judge each tracking key on its own (`tracks_of` in `scene_association.py`). Rule 3 detaches `x` exactly when it breaks I1 or I2 against one such per-key track, which are V2's and V3's tests, so J refuses to join `x`'s new subject back. Path 8 can still join into a track's subject a subject whose sightings are all on per-key tracks there, and those the repair would place there too. Two rounds at most; a test asserts it, with a subject that holds two tracking keys. In slice 4 path 8 is removed and its joins are made by the repair's own rules, so the question disappears ([Slice 4 design](#slice-4-design)).

### Demoted keys

A demoted key is recorded in `scene_demoted_track_keys(episode_id, track_key)`. Schema, call sites and tests are in [Slice 2 design](#demoted-keys-in-projection).

- Effect: the key has no alias and gets none. A new or replayed sighting of the key is treated as if it had no key in paths 1 and 5 (2017 to 2041) and in the alias insert (2073 to 2074), so replay does not join the halves back. `contested()` (1961 to 1981) treats a key with no alias as a new track; a demoted key is skipped there as an aliased key is.
- Refinement emitting the same key name again: the marker is by episode and key name, so later sightings of that name are also judged without the key. This is safe (they are judged by place) and may cost a duplicate.
- Removal: when a gated join or an operator association brings all sightings of the key into one subject, the marker is removed and the alias is written. The join primitive checks this only when the duplicate holds a sighting of a demoted key.
- Only non-tracking keys are demoted. The repair never moves a tracked sighting, so a tracking key is never split by it.
- Operator separate keeps its own mechanism: locks, and aliases rebuilt from the result without a marker. It goes through the move primitive with `demote=False`.
- Tests run the marker through every replay entry point ([Slice 2 design](#replay-entry-points)).

### Why not reuse the operator's separate as it is

Its mechanics are right and should be shared: move sightings, rebuild aliases from the result, remap embeddings. Its lock is wrong for an automatic split: a locked subject is frozen against every later automatic improvement, is shown as corrected, and is exempt from hiding. But without the lock, replay undoes the separation: projecting the event again re-creates the alias from the first half and path 5 joins the second half back. `[probe]` The demoted-key marker replaces the lock for automatic splits.

`_scene_rebuild_corrected_aliases` (1142 to 1155) reads the episode once per key, and there is no index on `(episode_id, track_key)`. `[review]` Slice 2 replaces it with one grouped statement per episode over the keys concerned, which seeks `scene_observation_episode` `[probe]`; no new index on `scene_observations`.

### Replay on the test's page data

A simplified version of the rule (rule 1 only, without the neighbour and rival tests) was replayed on the after-tracking pages of all 10 runs. `[page data]` It is an estimate, not a test of an implementation.

- 503 main non-tracking sightings judged; 173 would move; none would detach.
- Of the 15 sightings the report names as wrong, 13 move to the right subject: T09 S2's 7 sightings of person B; T08 S1's 2 and S12's 2 swapped boxes; T06 S4's sighting at +5.44 s; T05 S4's sighting at +16.05 s.
- T05 S4 at +16.55 s is on no track (the next tracked sample of car C is 0.95 s away, beyond the 0.6 s reach). Rule 2 moves it: its run is +16.05 and +16.55 s, and +16.05 s is placed on car C's track.
- T06 S4 at +5.49 s is on no track (0.65 s from the next sample) and is alone in its run (the key's next sighting is at +10.45 s). It stays. After the other moves that subject would hold this sighting of car C, one sighting of car A and one live sighting. This is a stated limit, not a failure of the pass condition.
- All other moves but one go between subjects that the report's ground truth gives the same real object. The exception is T09 S4's sighting at +103.37 s, which moves to person A's subject (the unlisted sighting above; not checked against frames).
- 21 subjects would lose every main sighting that is not tracked: 9 would disappear, 1 holds a trusted live sighting, 10 hold only untrusted live sightings besides, and 1 would keep a single tracked sighting. Under question 8 (decided: follow) the live sightings of the 11 go with their main sightings when all of those went to one subject; the replay did not record whether they all did. `[page data]`
- The refinement sighting of wrong merge (a) stays: it is on track 18.

### How far a tracker switch spreads

- A sighting joins or moves to a track only where the track's box was at the sighting's own time. Track 18 was on person A for two samples, so one sighting of person A followed it. Later sightings of person A lie on track 20 and cannot enter. `[page data]`
- V2 stops the track's subject from joining either person's main subject, because tracks 19 and 20 run beside track 18 with separate boxes: 2 same-instant pairs against person B's subject and 37 against person A's, all overlapping by less than 0.5. The switch cannot fuse the two people; it leaves a duplicate subject that is mostly person B. `[page data]`
- Not corrected: the track's own boxes from before the switch stay in that subject. Dividing a track at a discontinuity (a gap, a jump, and another track at the old place) is possible inside this design but is a separate decision (open question 4).
- The bound holds for a short switch. If two tracks swap people for good, rule 1 places each person's later refinement sightings on the other person's track, and a refinement subject that was right is split in two. Path 8's all-or-nothing rule does not do that today. `[review]`

## Alerts and notifications

How eligibility is stored `[code]`:

- Decisions are per sighting (`scene_observation_decisions`, `source` explicit or legacy). `_scene_rebuild_alert_entries` (1795 to 1817) keeps one entry per subject and outcome; within a subject, explicit decisions supersede legacy ones. While an event has a `scene_alert_state` row, the trigger `scene_alert_fold` (806 to 835) folds new decisions into its entries; any trigger that drops the row (836 to 856) makes the next `_scene_refresh_alerts` rebuild them.
- `_scene_refresh_alerts` (1746 to 1792) marks an entry `retrospective` when no decision of that subject, source class and outcome is free of a retrospective mark, and lists `live_superseded_objects` (`LIVE_SUPERSEDED_SQL`, 510 to 526): live legacy outcomes of subjects whose explicit decisions are all retrospective. Marks do not change the entries, only this payload.
- `_scene_payload` keeps only the alert objects and `live_superseded_objects` whose last observation is visible by the display-confidence rule (2524 to 2531; the entry names its last observation, 1761). `manager._scene_alert_enabled` (`manager.py` 1906 to 1938) reads what is left: entries not marked retrospective, plus `live_superseded_objects`. If any of them is eligible in an enabled zone, the event allows a notification. If none is left at all, it falls back to the motion and speech defaults (1933 to 1938; `exclude_motion` defaults to false, `config.py` 170).

What a move can do `[inferred]` from that code:

- The notifying outcomes of an event are the outcomes of its live explicit decisions, plus the live legacy outcomes of subjects that have no live explicit decision. Moving a sighting never empties that set, because every live decision stays in one of the two groups.
- Raise: a live legacy decision that was superseded in its old subject stands alone in its new subject, and its outcome becomes notifying. If it is eligible, the event flips to allowing a notification. Under a demand job no outbox row is written, but the next notifying change of the incident (for example `settle_scene_incidents`, 3463 to 3473) would publish it. `[review]` In the pin probe ([Eligibility pin](#eligibility-pin)), 29 of 3,000 random moves raised an event this way. `[probe]`
- Lower: a live legacy eligible decision becomes superseded when a sighting with a live explicit decision moves into its subject. Joins already do this today.
- A join cannot raise the stored notifying set: joining two subjects never takes a decision out from under an explicit one. `[inferred]`; slice 2 has a test.
- Visibility and the fallback: a join or a move changes which observation is an entry's last, so it can empty the visible list (the fallback then answers) or bring a hidden notifying outcome into view. The review's probe flipped 44 of 3,000 events this way after the pin. `[review]` For joins this is pre-existing and recorded as a separate follow-up, outside slices 2 and 3. For the repair, question 15 decides it.

Decided (question 5): a regrouping after the fact never raises notification. The repair calls `_scene_changed` with `notify` false in both modes, and pins eligibility: every eligible outcome that becomes notifying because of the repair is marked retrospective, permanently. The mark's meaning widens from "reached only by analysis requested after the fact" to "or surfaced only by regrouping after the fact". The mechanism, with the two corrections the code review asked for (a fresh baseline and a fixed point), is in [Eligibility pin](#eligibility-pin). Lowering is accepted, as for joins today, and has a test.

Decided (question 15, owner, 2026-12-19): the repair also evaluates the notifier's rule, visibility and fallback included, before and after; any event that would go from not allowed to allowed keeps its old grouping, and the notifier is not changed ([Notification check](#notification-check-question-15)).

Decided (question 12 (a)): an operator's separate may raise eligibility; it is not pinned. Decided (question 14 (a)): the correction's own outbox marker may carry it.

### Alert rebuilds in slice 2

Finding the events to rebuild:

- A missing `scene_alert_state` row does not identify them. The row is also missing for an event that was never projected and for events stored before the table existed. `[review]`
- The trigger `scene_alert_observation_moved` (846 to 852) already fires for every change of a sighting's subject, whoever writes it. Slice 2 adds one statement to it: the event goes into `scene_alert_dirty_events`. Every writer is covered without a list, including path 13 and path 5's own joins. `_scene_refresh_alerts` deletes the event's queue row, so a projection of the event in the meantime takes it off the queue.
- The projection worker's drain takes the queued events of one incident, refreshes each with `_scene_refresh_alerts`, and moves the incident's revision once with `notify` false if any `scene_alert_decisions` changed, in one short transaction. A rebuild is not a new observation, so the drain never writes an outbox row. The notification cache is keyed on revision and follows.
- Operator corrections and repairs do not wait for the drain. An operator correction refreshes every queued event of its incident (both incidents for a split) before it commits ([Operator corrections](#operator-corrections)). A repair refreshes its affected events, which are the events its moves queue, and so leaves no queued row for them ([Apply](#apply)); other queued events of the incident wait for the drain.

## Observability

- The existing scene profile fields are values of one transaction, reported as last and maximum per site, and only for transactions of 1 s or more (`main_database.py` 86 to 98; allowlist in `local_observability.py` 247 to 272). `[review]` They cannot count refusals.
- Cumulative counters are kept in memory on the store, incremented inside `_scene_join_subjects` under the events lock. They start at zero when the process starts.
- A refused pair is proposed again on every replay of its event, on every later projection of a finished event (path 8) and at every shared frame. So each reason (`locked`, `same_instant`, `off_track`) has two counts:
  - `refused_<reason>_attempts`: every refusal verdict.
  - `refused_<reason>_pairs`: each pair of subjects once per reason, whichever of the two was proposed as retained. The pairs are remembered in a set of at most 4,096 entries. When it is full it is emptied and `refused_pair_resets` goes up by one; pairs seen before a reset can then be counted again, so with resets above zero the pair counts are upper bounds.
- `joined` counts joins made. All counts include the verdicts of a transaction that later rolls back.
- `./survngctl status` shows them as `databases.scene_association`, an allowlisted entry of these eight integer counts only. Implemented with the cleared part of slice 1a.
- The held part adds two counts to that entry: `refused_assignment_same_instant_attempts` and `refused_assignment_off_track_attempts`, the new sightings refused a subject they were sent to by key, shared frame or continuation. The continuation judge also runs for rivals, glimpses and settling, so these count verdicts, not sightings. There is no pair memory for them.
- Slices 2 and 3 add the counts listed in [Counters](#counters).
- There is no memo of refused pairs within a transaction. It would save repeated verdicts, but a subject that is later emptied by a join passes the check today, and a memo would have to be invalidated for that; the saving is not measured.
- The audit: `audit_subjects` is a pure function over plain sighting records. `EventStore.scene_subject_audit(incident_id)` reads one incident on a read connection and returns the violations; it serves tests and an owner-run check. A live test has no database access and no new HTTP route, so it runs `audit_subjects` on the saved incident pages, as this note's page-data figures were made. That is a lower bound, because the page leaves out sightings below the display threshold.

## Cost and where it runs

- The events lock is `EventStore._lock`, held for the whole of each write transaction. Readers use WAL snapshots and do not take it. `[code]`
- Tracking stores its sightings in batches, one `update_object_tracking` call each, flushed on its persist interval or at 512 pending sightings. Each call projects the batch and also walks the event's own stored refinement sightings again. `[code]`
- The report does not attribute the eleven mid-run transactions of 1 s or more. Their statements took 805 to 1,528 ms with the slowest single statement 103 to 252 ms. The T06 transaction's slowest statement (119 ms) was in `_scene_claim_glimpses`. `[report]` Likely contributors, not measured: J's unindexed pair scan, the alert entry rebuild for a large event after any move, and the glimpse query. `[inferred]`
- Slices 1a to 3 add work under the lock; only slice 4 removes any, and only from the finishing transaction. `[review]` So each slice has a cost pass condition, and the mid-run transactions are attributed before the held part of slice 1a is built: profile a synthetic T08-size `update_object_tracking` batch and report the share of each projection step.

Budget and pass conditions. "T08-size batch" means a synthetic episode of about 45 subjects and 22 tracks into which one batch of 512 tracked sightings is stored.

| Step | Where | Budget | Status |
| --- | --- | --- | --- |
| Gate on join (cleared part of 1a) | Inside the projecting transaction | Time inside `_scene_join_subjects`, summed over one transaction of the T08-size batch, at most 10 ms above the 7a22645 baseline. A join of two concurrent 500-sighting subjects not slower than the baseline. | Met. `[measured]`: 1 to 3 ms added per transaction (see below). Two concurrent 500-sighting subjects: 25 to 29 ms before and 3 to 5 ms after when the join is refused; 34 to 37 ms before and 12 to 13 ms after when it is made. |
| Gate on assignment (held part of 1a) | Inside | One range lookup on `(object_id, captured_epoch)` per new non-tracking sighting sent to an existing subject. At most 10 ms added per T08-size batch. None for tracking-key alias assignment. | At the budget. `[measured]`: see [Cost of the held part](#cost-of-the-held-part). Paths 1 and 2: 0.9 to 1.2 ms per refinement transaction (44 lookups), none in tracking batches. Continuation judge after the review fixes, paired by round: 4 to 7 ms added to a T08-size mid-run transaction and 5 to 11 ms to a finishing one with trusted live geometry; 1 to 7 ms with untrusted live geometry. Whole-transaction medians vary by more between rounds. |
| Side tables on join and move (slice 2) | Inside | No alert rebuild for other events inside projecting transactions: the trigger drops their state and queues them, and the drain rebuilds once per event. At most 5 ms added per T08-size batch, all slice 2 statements together. | Met, at the upper end. `[measured]`: about 4 ms per T08-size batch, of which about 3 ms is the trigger's queue insert ([Cost (slice 2)](#cost-slice-2)). |
| Alert drain (slice 2) | Inside, its own transaction per incident | One `_scene_refresh_alerts` per queued event. At most 100 ms per drain transaction for the events a T08-size batch queues. | Met. `[measured]`: 10 queued events, median 10 ms, worst 19 ms ([Cost (slice 2)](#cost-slice-2)). |
| Repair, compute (slice 3) | Outside the lock, one read transaction | One read of the episode's sightings and one pass in Python. Path 8 already does this read inside the lock. At most 150 ms for T08's size, 1 s for an episode of 20,000 sightings. | `[inferred]`: tens of ms for T08's size |
| Repair, apply (slice 3) | Inside, one short transaction | Guard read, fresh alert baseline per affected event, one update per moved sighting, grouped alias rebuild, embedding remap per affected subject, alert rebuild, pin and notification check per affected event. Under 250 ms for T08's size (77 moves) with one application of the plan, under 800 ms in the worst case (three test rounds and the final application); under 1 s and 3 s at 20,000 sightings. Compute must not slow `update_object_tracking` by more than 10 % at the median or 20 % at the 95th percentile, in paired interleaved rounds. | To be measured with the slice ([Slice 3 design](#cost-slice-3)) |
| Path 8 removed (slice 4) | Inside, the finishing transaction | The median finishing `update_object_tracking` transaction of the long indoor synthetic episode (60 events) falls by at least 25 %; the T08-size batch is not slower. | `[measured]` on a scratch tree with path 8 removed: 147 to 98 ms (-33 %); T08 size 412 and 428 ms, inside the spread |
| Repair with path 8's joins (slice 4) | Outside the lock, and one short transaction | Slice 3's compute and apply budgets, now with the absorptions path 8 made before: at T08 size compute at most 150 ms and apply under 250 ms usual. | `[measured]` on the scratch tree: compute 30 ms, apply 48 ms with 160 moves (slice 3: 29 and 41 ms with 78) |

In slice 4, path 8 leaves the finishing transaction. Its share there is measured in [Cost (slice 4)](#cost-slice-4): about 6 ms of a 410 ms T08-size finishing transaction, and about a third of a long indoor incident's finishing transactions (50 of 147 ms) `[measured]`.

Measurement for the cleared part `[measured]`. One store per run, synthetic sightings: two people walk for 75 s, each on one track of 150 samples; 20 short tracks elsewhere; 44 refinement bursts along the two long tracks and one live sighting, which make 45 subjects before tracking. The 500 tracked sightings are stored with `update_object_tracking` as one finishing transaction, after which 23 subjects remain and the largest holds 194 sightings. The time inside `_scene_join_subjects` is summed over the transaction's 42 joins. Three rounds of 7 runs for each of the two source trees, on the development host while the live service was running.

| | 7a22645 | With the cleared part |
| --- | --- | --- |
| Inside `_scene_join_subjects`, per transaction, median of each round | 33.0, 33.1, 33.6 ms | 34.3, 34.5, 36.7 ms |
| Range over all runs | 30.6 to 38.7 ms | 30.0 to 40.3 ms |
| Whole transaction, median of each round | 469, 478, 485 ms | 457, 466, 472 ms |

The difference is inside the spread between runs. Most of the time inside the function is the move of the joined subject's rows, which did not change.

The same run gives a first attribution of such a transaction: joins take about 7% of it. A profile of one run puts most of the rest in the projection loop (continuation about 14%, glimpse claims about 7%, settle about 6%) and in sample acquisition (about a third). This is one synthetic case, not T08; it suggests the join check is not what made T08's mid-run transactions slow.

### Guard and trigger

Settled; the full specification is in [Slice 3 design](#slice-3-design).

- Guard. The compute reads the episode's sightings, their subjects' lock flags, the member events' tracking state and the analysis job's state in one read transaction, and keeps a digest. The apply re-reads them inside its transaction and does nothing unless the digest and the episode's incident are unchanged. Revision 3's incident-revision guard is dropped: in an incident of several episodes it failed whenever another episode was busy. `[review]`
- One apply. The plan is applied in one transaction. A notification check may roll back to a savepoint and re-apply with some events frozen, still inside that transaction. The revision moves once. The first draft's fallback of one transaction per source subject stays dropped. `[review]` If the measured apply is over budget, the design returns for review.
- Trigger (blocker 4). One point: the transaction that stores a finished tracking state for an event (`_finish_evidence_commit` with reason `tracking_updated`, `evidence.py` 153 to 162). Replays never take that path. Path 8's condition (2111 to 2115) is true on every replay and is not used.
- Whole analysis job (questions 16 and 17). The drain does not take an episode whose scene-analysis job has a chunk pending: running with an unexpired lease, or claimable. Each of the job's chunks arms the row, and the repair runs once, after the last. Eager tracking is such a job. After 20 minutes of waiting, the drain takes the episode anyway.
- Late sightings. A non-tracked main sighting stored into an episode that already has a job row re-arms it, no sooner than 10 s after the last attempt.
- Attempts (blocker 5). Waiting for a pending analysis job is not an attempt. A failed guard or an exception counts one and backs off (1 s, doubling to 60 s). After 8 the row is given up and counted, until a new trigger re-arms it.
- Durability. The job row is written in the trigger's transaction and updated in the apply's, or, after an exception, in a separate short transaction. It survives a restart.
- Partial tracks. Only tracks of events whose tracking finished are inputs (see the rule).

## Recommendation

1. Build the shared gate (G-B): one pure module for verdicts, two write primitives as the only writers of membership, counted refusals. The join part is built with this revision.
2. Keep demand tracking at 45 s (owner, 2026-12-19, after the replay). The narrow rule (2 s direct evidence, rest inference kept) fused two people on a track identity switch in the replay; revisit it only after slice 3 repairs track switches.
3. Add the per-sighting repair (S-C): a pure rule anchored on tracks, run from a durable job when tracking finishes, computed outside the events lock, applied as a guarded difference, with eligibility pinned.
4. Share the operator's move mechanics but not its lock; demote contradicted keys instead.
5. Do not derive membership at read time.
6. Leave the tracker alone; accept a bounded effect from short identity switches for now.

## File and API boundaries

- `survng/app/event_store/scene_association.py` (cleared part of 1a). Pure functions, no SQL, no store: the geometry helpers the rules share, `clock_class`, `join_verdict`, `assignment_verdict`, `audit_subjects`; slice 3 adds `repair_plan`. Inputs are plain sighting records (`Sighting`: id, subject, camera, time, key, payload). This is the unit under test.
- `scenes.py` keeps the SQL. `_scene_join_subjects` keeps its name and callers, loads the two sides' sightings where their time spans meet, asks `join_verdict`, and owns the side tables. Slice 2 adds `_scene_move_sightings`, `_scene_rebuild_key_aliases` and `refresh_dirty_scene_alerts`. Both primitives take `authority` (`automatic` or `operator`); only `operator` may touch locked subjects, and it sets the lock as today. Signatures are in [Slice 2 design](#functions).
- `correct_scene_incident` calls the two primitives for associate and separate (slice 2). Its API does not change; its results change only as listed in [Slice 2 design](#operator-corrections).
- `survng/app/event_store/scene_repair.py` (new mixin, slice 3): the repair job's SQL, the snapshot read, the guard, the apply, the pin and the notification check. It is added to `EventStore`'s bases next to the other scene mixins.
- `survng/app/event_store/scene_alert_policy.py` (new, slice 3): the pure notification rule shared by `_scene_payload`, `manager._scene_alert_enabled` and the repair. The manager's behaviour does not change.
- `survng/app/scene_repair_worker.py` (new, slice 3): the thread that drains repair jobs, started and stopped by the manager next to the evidence projection worker.
- Store methods: `scene_subject_audit(incident_id)` and `scene_association_counts()` (cleared part of 1a); `refresh_dirty_scene_alerts()` (slice 2); `repair_pending_scene_subjects()` and `repair_scene_subjects(episode_id)` (slice 3).
- New tables, created in `_init_scene_db`: `scene_demoted_track_keys` and `scene_alert_dirty_events` (slice 2), `scene_subject_repair_jobs` and `scene_regrouping_pins` (slice 3). One new index in the object class schema (slice 2). Exact definitions are in the slice designs.
- `survng/app/evidence_projection.py` `run_once` (108 to 185) drains dirty alerts after `project_pending_scene_context` (112 to 116) (slice 2). Repair jobs are drained by their own thread (slice 3), so a long compute never delays evidence publication.
- `survng/app/appearance_index.py`: `append_event` and `replace_event` take a row's subject from its observation at insert (slice 2).
- `survng/app/local_observability.py`: the allowlisted entry `databases.scene_association` gains the slice 2 and 3 counters, integers only.
- No HTTP API change and no change to the incident payload's shape. The subject list changes only through new revisions.
- Slice 4: `_scene_absorb_explained_subjects` leaves `_scene_project`; whether its code stays for the off switch is question 20. `_live_near` moves to `scene_association.py` as `live_near`, shared by hiding and the repair's follow rule (question 19). `repair_proposals` gains rule 1's target check; `_scene_apply_repair_plan` unites the classifier marks of a subject it empties. `scene_repair.py` reports the events whose identities need recording again (question 21). No new table, column, setting or HTTP API.
- `docs/tracking.md` ("Subjects in an incident") is updated in each slice that changes what a user sees: slice 2 for the classifier union and operator associate (no automatic move exists yet, so demoted keys have no visible effect); slice 3 for the repair and the retrospective mark's wider meaning; slice 4 for duplicates that stay listed until the repair runs.

## Migration order

Each slice is one reviewable change with its own pass condition. Slices 1 and 2 leave the membership of stored incidents as it is.

| Slice | Change | Pass condition |
| --- | --- | --- |
| 1a, cleared now | `scene_association.py` with `join_verdict` and `audit_subjects`; `_scene_join_subjects` (paths 3 and 5 to 10) asks it: V1, V2 with the clock rule, V3; its lookup is indexed; cumulative counters and their status entry; `scene_subject_audit`; static test for I6. | New unit tests pass. Regression cases for the cross-clock false veto and for a join against the other side's track fail at 7a22645 and pass after. Existing scene suites pass unchanged, or each changed assertion is listed. Cost within the budget above. The replay below states how many of the test's merges the new checks would block. |
| 1a, held part (implemented after the owner's decisions; reviewed, review fixes applied) | The gate on assignments: paths 2 and 4, and path 1 for non-tracking keys; V4; the cross-clock rule in path 4. Needs open questions 1 and 7, the attribution of mid-run transactions, and a replay of the path 4 rule. | Regression cases for the alias conflict with a refinement key and for the untrusted live place pass. Subject-count regression: live sighting first, then refinement, on a camera with untrusted geometry, gives the count the owner chose. Cost within budget. Met, with the cost at the budget's edge for finishing transactions; see [Held part of slice 1a](#held-part-of-slice-1a-implementation-and-replay). |
| 1b, dropped: the owner kept 45 s after the replay ([Span cap and slice 1b](#span-cap-and-slice-1b)) | Demand tracking judged by the rule the owner chooses (open question 2). No change to glimpse claims. | The doorway case passes in demand mode for trusted and untrusted live sightings. Subject-count regression: a stationary subject, tracked on demand with one large batch and with small batches, stays one subject. `tests/test_demand_tracking_notifications.py` passes unchanged. |
| 2 | As specified in [Slice 2 design](#slice-2-design): `_scene_move_sightings` and `_scene_rebuild_key_aliases`; demoted keys and their use in paths 1 and 5, the alias insert and `contested()`; operator associate and separate routed through the primitives; the dirty-events queue filled by the moved-sighting trigger and drained by the projection worker; operator corrections refresh alerts at commit; classifier ignore marks united on a join (question 9); embeddings take their subject from the observation at insert. No automatic caller of move yet. Question 14 is decided ((a)). | [Slice 2 pass conditions](#pass-conditions-slice-2). In short: operator tests pass unchanged or each changed assertion is listed; after a drain the queue is empty and no event of the incident has stale alert decisions; the revision moved at most once per incident per drain; the drain wrote no outbox row; the I7 audit is zero after every correction and drain in tests; a separated, unlocked key survives replay through every entry point; cost within budget. |
| 3 | As specified in [Slice 3 design](#slice-3-design): `repair_plan` (proposals and finalisation), the job and pin tables, the trigger, the repair thread waiting for whole analysis jobs, the content guard, the apply with the eligibility pin and the notification check, the live-sighting follow rule, the shared notification rule. Path 8 stays where it is. Blockers 1 to 6 are settled; slice 3 still needs slice 2 merged and the reviewer's re-check of revision 4. | [Slice 3 pass conditions](#pass-conditions-slice-3). In short: every non-tracked main sighting that is on tracks of exactly one unlocked subject is in that subject; the I1 and I2 audits are zero for a non-tracked sighting against its own subject's tracks; sightings left on no track are counted and reported, not required to be zero; I8 and I9 tests pass in both modes, including the notification check; compute, guard and apply within budget, and the interpreter-lock measurement passes. Live test: the mixed subjects of the listed classes are 0 on new incidents apart from the stated limits; wrong hides still 0. |
| 4 | As specified in [Slice 4 design](#slice-4-design): path 8 leaves the finishing transaction, and the repair's rules make its joins, with three changes: rule 1 refuses a target holding a track the sighting is off; followers with trusted geometry keep path 8's live test (question 19); a subject the repair empties hands its classifier marks to its target. Identities of repaired events are recorded again (question 21). Needs questions 19 to 22. | [Slice 4 pass conditions](#pass-conditions-slice-4). In short: every existing path 8 test passes against the new entry point, the repair drained after tracking, with the changed assertions listed; I8 holds with the changes; the page-data replay ends as with path 8; the long indoor synthetic finishing transaction falls by at least 25 %; repair budgets of slice 3 hold with path 8's joins included. Live test: worst `update_object_tracking` transaction for a long indoor incident is lower than before the slice. |
| 5 | After owner decisions: strict I3(b) with its presentation; repair of stored incidents; track division at discontinuities. | Set with each decision. |

Stored incidents are not migrated in slices 1 to 4. An incident is repaired when tracking of one of its events next finishes.

### Effect of the cleared part on the test's merges

The 26 merges of the test are the before-tracking subjects that were gone after tracking. For each, the new check was run between the gone subject's sightings and the other sightings of the subject that holds them after tracking. `[page data]` This is an estimate: it uses the final state, not the state at the time of the merge, and it cannot tell a join from an assignment (paths 1, 2 and 4 are not gated).

- 25 of the 26 pass V1 to V3.
- 1 is refused: T08 before-S2 into S1 (42 sightings, 3 of them live). It is a correct merge by object that carries the 2 swapped boxes of person B. V3 refuses it for the box at +148.15 s, which overlaps track 1 between its samples by 0.15. The box at +157.08 s conflicts with a tracked box of the same frame (0.12); the check at 7a22645 refuses that pair too, so either that tracked box was stored after the merge or the merge was not a join.
- Correct merges refused: 1 of 24, the one that carries wrong sightings. Wrong merges refused: 0 of 2. Wrong merge (a) lies on track 18 at its time. Wrong merge (b) is a single live sighting, which takes no part in V2 or V3, and it was made by continuation, not by a join.

So the cleared part prevents neither wrong merge of the test. What it changes on this data, counted over the 717 pairs of same-label subjects on the after-tracking pages `[page data]`:

- 39 pairs are refused before and after the change.
- 5 pairs are newly refused, all by V3. Each pairs a subject of person A with a subject of person B in T08 (ground truth from `[report]`). These refusals are right, should a path propose the join.
- 6 pairs were refused at 7a22645 only because a live box and a main box at one timestamp were apart, and are no longer refused. 3 are one vehicle (T02, T05, T06): the false veto this change removes. 3 are two different people in T08, each through a live-only single sighting with untrusted geometry. The old comparison was not valid across clocks, but it would have stopped those three joins had a path proposed them. The code review of this slice ran 12 store scenarios and found no path at this commit that joins these three pairs. `[review]` What keeps them apart today is path 4's same-frame test, which is blind to clocks; the old join veto was redundant for them. The held part of slice 1a makes path 4 tell the clocks apart and so removes that protection: it must ship with a replacement (V4, or a geometry-trust check in the continuation judge). Open question 11.

## Held part of slice 1a: implementation and replay

Implemented on branch `claude/subject-association-gate` on top of d10265cc, after the owner's decisions on questions 1 (a), 7 and 11 (a). Independently reviewed ("ready with minor changes"); the fixes are listed in [Changes after the review of the held part](#changes-after-the-review-of-the-held-part).

### What was built

- `scene_association.py`: `assignment_verdict(sighting, subject)` applies V2 and V3 to one sighting against one subject's sightings in the join window, and `untrusted_live()` / `same_frame_evidence()` classify sightings for path 4.
- Path 1 (alias): a refinement or other non-tracking key whose subject fails `assignment_verdict` is not used. The sighting is judged as if it had no key: by path 2, then path 4, and `contested()` gets no key. The alias row stays with its subject and the sighting keeps its key. A tracking key always follows its track.
- Path 2 (shared frame, assignment branch): the same verdict on the retained subject; a refused sighting goes on to path 4.
- Path 4 (`_scene_continued_subject`): every candidate is gated by `assignment_verdict` before the ambiguity test, so a vetoed candidate leaves the continuation to the other. A same-frame row is evidence against a candidate only when the clocks match, or when the new sighting is untrusted live and the stored row is main (the Q11 replacement). V4, against a subject that holds any sighting not on the live clock: a stored untrusted live sighting more than 2 s away is not a place; within 2 s it is a direct place for a live sighting, and no place for a main sighting. It is never used for inference. A new untrusted live sighting is judged against such a subject on direct evidence within 2 s only: no inferred place and no 45 s demand window. A live-only subject (`SUBJECT_NOT_LIVE_SQL` finds no other sighting) is judged as before for a new live sighting; for a new main sighting its untrusted live sightings within 2 s are its place when it has no other.
- Counters `refused_assignment_same_instant_attempts` and `refused_assignment_off_track_attempts` in the status allowlist.

### Interpretations and differences from this note

1. A cross-clock row stamped in the sighting's frame still counts as the nearest place, as before. Taking the sighting's own clock first was tried and dropped: on T09 a single live sighting 1 s away outranked main sightings on both sides and lost two correct attachments. So the clock rule in path 4 removes the same-frame veto across clocks but changes few places for moving objects.
2. The Q11 replacement is the untrusted-live same-frame check. For the T08 pair nearest-place semantics alone already keep the two apart, because the main sighting in the frame is also the nearest place. The guard decides where that sighting is not a place for the live box, such as a tracked car labelled truck in that one frame; a store test covers that case.
3. Live against live with untrusted geometry is still compared, as today: same-frame evidence, V2, places within 2 s, and path and rest for live-only subjects.
4. The trusted variant of the doorway case is not covered; it belongs to slice 1b. The demand activity rule is unchanged apart from the untrusted live item above.
5. A live sighting that arrives first can still take a main subject within 2 s, as question 1 (a) accepts.
6. Two existing exact-dict assertions in `tests/test_scene_association_gate.py` gained the new counters. `test_refined_movement_can_connect_already_known_identity` in `tests/test_scene_history_extent.py` gives each event one sighting: its second sighting put a second box into the frame of the motion helper's own sighting, a real two-places conflict the new path 1 gate refuses.

### Attribution of mid-run transactions

cProfile of a synthetic 512-sighting running batch, held tree, about 450 ms profiled `[measured]`: sample acquisition 32 %; `_scene_project` 60 % (recording-link reasons 63 ms, possibly inflated by missing synthetic files; glimpse claims 59 ms; settle 30 ms; statements 25 ms; joins 24 ms; continuation of new sightings 23 ms; identification 15 ms); acquired context 7 %. The baseline profile has the same shape. Path 4 is a small part of the transaction; the gate is not where mid-run time goes.

### Replay of the page data

Store replay of the ten runs through the real code of each tree, in the reconstructed arrival order `[replay]`. The simulation lacks below-threshold sightings, the real arrival order and the live activity decisions, so its counts differ from the pages; compare the two trees, not tree and page.

| Run | Page, before → after | Baseline | Held, as reviewed | Held, after review fixes |
| --- | --- | --- | --- | --- |
| T01 | 2 → 2 | 8 → 4 | 8 → 4 | 8 → 4 |
| T02 | 3 → 3 | 4 → 3 | 4 → 3 | 4 → 3 |
| T03 | 2 → 1 | 4 → 2 | 4 → 2 | 4 → 2 |
| T04 | 3 → 2 | 2 → 2 | 2 → 2 | 2 → 2 |
| T05 | 6 → 11 | 8 → 10 | 8 → 10 | 8 → 10 |
| T06 | 3 → 10 | 7 → 9 | 7 → 9 | 7 → 9 |
| T07 | 1 → 2 | 1 → 2 | 1 → 2 | 1 → 2 |
| T08 | 45 → 40 | 62 → 47 | 63 → 48 | 66 → 50 |
| T09 | 14 → 10 | 17 → 13 | 17 → 13 | 17 → 13 |
| T10 | 8 → 3 | 6 → 2 | 6 → 2 | 6 → 2 |
| Total listed | 87 → 84 | 119 → 94 | 120 → 95 | 123 → 97 |

Hidden counts are the same in every tree. Mixed subjects after tracking: 8 (baseline), 7, 7; misplaced sightings 17, 16, 16. The rows below compare the baseline with the held part after the review fixes.

- Wrong merge (b), T09, prevented: the untrusted live sighting of A at +104.61 s no longer gives track 2 a place to continue from 38.8 s later in demand mode.
- Wrong merge (a), T08, not prevented: the refinement sighting of A at +184.04 s lies on track 18 at its time and stays with B's subject. Slice 3.
- Correct merge blocked, T08: B's subject of +197.04 to +198.84 s (3 refinement, 1 live) is no longer joined to B's subject of +201.23 to +227.96 s. The baseline joined them by extending from an untrusted live sighting 2.4 s earlier. The live test kept them apart as well.
- Changed by review fix 1, T08 (A's subject, all of it A apart from the 2 swapped boxes): before tracking, the refinement sighting of A at +102.90 s took A's subject through its untrusted live sighting at +101.11 s, 2.9 s after that subject's last main sighting; it was the only such step in T08 and T09. Without it A's refinement sightings of +99.00 to +157.08 s stay 4 subjects before tracking (66 listed, not 63), and 2 of them stay apart from A's track after it (50, not 48):
  - the 19 sightings of +120.06 to +157.08 s (17 of A, the 2 swapped boxes of B): the T08 S2 → S1 merge, which the owner accepted to lose (question 7). The join check refuses it off track (2 pairs). The held part as reviewed had already merged them through the live step, so its replay did not show it.
  - 5 sightings of A, +99.00 to +101.10 s (3 refinement, 2 untrusted live): a further correct merge blocked. Path 8 does not take this subject although its main sightings lie on A's track (IoU 0.96 to 0.99) and its live boxes are near it too (IoU 0.97 and 1.0). The cause: `_live_near` refuses every untrusted live sighting outright, so path 8, which absorbs a subject all or nothing, never takes a subject that holds one. With that refusal disabled in a scratch copy, the replay absorbs it. `[review]`
- Review fix 2 changes nothing on the page data: the replay with and without it groups T08 and T09 identically.
- Neutral moves: one live sighting of B at +243.10 s (T08) moves between two subjects of B; the untrusted live sighting of B at +67.91 s (T09), live-only in the live test, now joins B's subject, probably because the glimpse claim judges it by direct evidence only (inferred).
- Assignment refusals: 0 in the T08 and T09 replays. On the final pages only the T08 S2 → S1 merge holds sightings the gate would refuse (+148.15 s off track, +157.08 s same instant, the 2 swapped boxes), the same merge the cleared part refuses. No untrusted live sighting of a gone subject lies more than 2 s from the target's main sightings.

### Cost of the held part

`[measured]`, the join-cost scenario, rounds of 7 interleaved with the baseline. Medians of the time inside the continuation judge per transaction:

| Transaction | Baseline judge | Held, as reviewed | Held, after review fixes |
| --- | --- | --- | --- |
| Refinement, paths 1 and 2 | | 0.9 to 1.1 ms for 44 lookups | 0.9 to 1.2 ms for 44 lookups |
| Mid-run, trusted camera | 63 to 70 ms | 64 to 73 ms | 67 to 71 ms (baseline 63 to 66 in the same rounds) |
| Finishing, trusted camera | 82 to 98 ms | 91 to 101 ms | 90 to 98 ms (baseline 82 to 87 in the same rounds) |
| Mid-run, untrusted camera | 61 to 72 ms | 38 to 44 ms | 63 to 68 ms (baseline 61 to 63) |
| Finishing, untrusted camera | 81 to 103 ms | 63 to 70 ms | 88 ms (baseline 81 to 83) |

Paired by round, the held part adds 4 to 7 ms to a mid-run judge and 5 to 11 ms to a finishing judge on a camera with trusted geometry; whole-transaction medians move by more than that between rounds on this host, so the upper end is at the budget rather than clearly inside it. The assignment check itself is 2 verdicts in a finishing transaction (under 0.1 ms); the rest is the reworked row and side handling of the judge. Tracking batches make no path 1 or 2 lookups.

The untrusted camera lost the advantage of the reviewed version: a new untrusted live sighting again runs the wide inferred search (review fix 2), for live-only subjects. To keep that inside the budget, the trust flag is read only for sightings without a tracking key (`case when ... not like '%:tracking:%'`): a plain `json_extract` of the flag on every row cost 4 to 12 ms more. The live-only lookup (`SUBJECT_NOT_LIVE_SQL`, one indexed lookup per candidate subject, remembered for the call) runs only when an untrusted live sighting is judged, or when a live place would decide a main sighting's match.

`EPISODE_UNTRUSTED_LIVE_SQL` runs once per projection when the batch itself holds no untrusted live sighting. It reads every sighting of the episode without a tracking key, with one JSON read each, and stops at the first untrusted one: 1.1 to 1.4 ms per lookup at 5 000 rows, 7.3 ms at 20 000 rows with half of them untracked `[review]`. A tracking-heavy episode reads far fewer. It is not bounded to the judge's window: glimpse claims and settling judge stored sightings outside the batch's time span, so one window for the projection is not known in advance, and a lookup per judge call would cost more than this one.

### Changes after the review of the held part

1. A main sighting no longer takes a subject the main recording saw through that subject's untrusted live sighting: the fallback place applies only to live-only subjects. Store tests for the reviewer's two cases (a main subject carried 3 s by a live box; a glimpse and a track linked only through a live box) give 2 subjects; baseline and the reviewed version give 1.
2. Path and rest inference are restored between a live sighting and a live-only subject, untrusted or not; the restriction stays for subjects the main recording saw. Store test: three untrusted live boxes of one walker continue to a fourth 3 s later (reviewed version: 2 subjects; baseline and now: 1).
3. The motion fixture is unchanged from d10265cc; `test_refined_movement_can_connect_already_known_identity` gives each event one sighting instead.
4. Store test for the Q11 guard where it decides: a tracked car labelled truck in the one frame at the live stamp. With the guard 3 subjects (1, 1 and 7 sightings, as the baseline); with only the clock check the live box joins the track (1 and 8).
5. The I3 row, `docs/tracking.md` and this section state the live-against-live behaviour.
6. Nits: a subject proposed by path 1, path 2 and path 4 for one sighting is judged and counted once (`judged` / `verdicts`; store test with the vetoed subject's own key); the comment on `ASSIGNMENT_REFUSALS` no longer says operator associations keep receiving their keys' sightings; the episode lookup's cost is recorded above.

## Span cap and slice 1b

Built on branch `claude/subject-association-span-cap` on top of 9edc9154, after the owner's decisions of 2026-12-19: the span cap, and the narrow demand rule (question 2). Replays and cost are against 9edc9154, with the harness of [Replay of the page data](#replay-of-the-page-data). `[replay]` `[measured]`

### Span cap (included)

The owner reads question 1 (a)'s "never extends a main subject beyond the 2 s window" as covering the subject's span. Untrusted live boxes chained less than 2 s apart used to lengthen a main subject: main sightings at 0 and 0.5 s, then live boxes at 2.4, 4.3, 6.2 and 8.1 s all joined, ending the subject 7.6 s after its last main sighting.

- Rule: a new untrusted live sighting may join a subject that holds a sighting not on the live clock only when it lies within 2 s of one of those sightings. Being near the subject's other untrusted live sightings is not enough. In the continuation judge such a candidate is dropped before the ambiguity test, like a vetoed one; glimpse claims of untrusted live glimpses go through the same judge and follow the same rule. Live-only subjects keep live-to-live path and rest inference.
- What happens to a box that would have chained: it is matched only among live-only subjects, so it starts or continues a live-only subject. In the example the main subject holds 0, 0.5 and 2.4 s; 4.3, 6.2 and 8.1 s form a live-only subject. It is listed: hiding never covers a live-only subject with untrusted geometry (`a7d86245`). Slice 3 does not rejoin it: question 8 moves live sightings only along with the main sightings of a subject they are already in, and a live-only subject has none.
- Arrival order not covered, and it is the usual order in production `[review]`: the live check reports in real time and refinement arrives seconds later (38 of T08's 44 untrusted live sightings with main neighbours were stored before them, question 1). When the live boxes arrive first and chain as a live-only subject, one main sighting within 2 s of ANY box of the chain takes the whole chain (the live-first fallback). Probes: live boxes at 0, 1.5, 3, 4.5 and 6 s, then one refinement sighting at 0.3 s, give one subject that ends 5.7 s after its only main sighting; one main sighting at 4.6 s or 6.5 s takes a chain of 2.4 to 8.1 s the same way. Two main sightings stay apart from the chain only when the first one stored is more than 2 s from every box. So the owner's span decision is met only in the less common order. Options for the owner: (a) accept it until slice 2's move can trim a chain; (b) attach through the live-first fallback only when every sighting of the live-only subject is within 2 s of the new main sighting, which leaves more subjects listed (every person the live check followed for more than 2 s before refinement arrived becomes a main subject plus a listed live-only subject). Decided (question 13): (a), accepted through slices 2 and 3; (b) or (c) is chosen after slice 3's live test. Neither slice trims a chain: slice 3 moves live sightings only along with their subject's main sightings (question 8).
- Replay: no change on the page data. Listed subjects per run and in total are those of 9edc9154 (123 before tracking, 97 after); no subject holding a main sighting has an untrusted live sighting more than 2 s from all of its main sightings, before or after this change. T09's wrong merge stays prevented (by V4); T08's is unchanged. No correct merge is blocked.
- Cost: only an untrusted live sighting judged against a subject the main recording saw pays for it, reading the payloads of that subject's sightings within 2 s. On the join-cost scenario the judge was 67 to 69 ms mid-run and 92 to 93 ms finishing with untrusted geometry (9edc9154: 72 to 74 and 99); with trusted geometry the code path is unchanged and the two rounds differed by -5 to +13 ms in either direction.
- Test: `test_untrusted_live_boxes_chained_less_than_two_seconds_apart_do_not_lengthen_a_main_subject`, both activity values; 9edc9154 gives one subject of 6.

### Slice 1b, the narrow demand rule (implemented, not included)

As specified in [The demand-tracking rule](#the-demand-tracking-rule-held-slice-1b): for a demand job's tracked sightings (`retrospective`, without `activity`, not context) the direct window is 2 s; rest inference across 45 s stays, from a subject seen for at least 1 s in one place; on-path inference is unchanged. Best-cover replays, evidence without supported activity and acquired context keep 45 s. Glimpse claims are unchanged.

- Pass conditions: all met. The doorway case gives 2 subjects in demand mode with trusted and with untrusted live geometry (9edc9154: 1 with trusted; untrusted was already 2 by V4). A stationary subject tracked on demand, in one batch or in 8-second batches, stays one subject. `tests/test_demand_tracking_notifications.py` passes unchanged.
- T09's wrong merge (b): prevented by this rule alone. Applied to d7fce5fc (no held part, so no V4), the untrusted live sighting of A at +104.61 s no longer joins B.
- T08: much worse. Listed subjects after tracking 50 → 43 (total 97 → 90), but sightings on the wrong object 16 → 369 (whole replay; mixed subjects 7 → 7). With a 2 s direct window, the first sample of a new track no longer meets a second subject that was in that place within 45 s, and so no longer stays a separate subject for being ambiguous. Tracks 1, 6, 7, 8 and 9 (A), 15 to 17 (B), 12 (cat) and 19 now continue the right subject at once; these are correct. But track 18, the tracker identity switch, begins on A at +177.45 s and so continues A's whole subject (tracks 1 and 6 to 9, 501 sightings); when the track switches to B, A and B become one subject of about 870 sightings. Today that first sample was ambiguous and track 18 started a subject of its own, so the switch carried only a few of A's sightings into B (wrong merge (a)). Wrong merge (a) itself: A's refinement sighting at +184.04 s now shares a subject with 7 of B's, and with all of B.
- Correct merges newly blocked: 1. An untrusted live sighting of A at +28.99 s, absorbed into A's track subject today, stays a live-only subject; most likely because track 1 now continues an existing subject instead of starting one, so the glimpse claim of a new subject's first 5 seconds no longer runs (inferred, not traced). It is listed.
- The synthetic probe behind the note's "no case worse than today" did not include a track that switches identity. The replay shows the 45 s direct window protecting against exactly that, by ambiguity.
- Cost: lower. Demand judge on the join-cost scenario 67 to 70 ms mid-run and 91 to 96 ms finishing (9edc9154: 77 to 83 and 110 to 121).
- Not included in this branch. Options for the owner: (a) include it as decided and accept the T08 fusion until slice 3 repairs track switches; (b) leave demand tracking at 45 s: wrong merge (b) is already prevented by V4 on cameras with untrusted geometry, and only the trusted doorway case stays open; (c) a variant: 2 s direct evidence, but a candidate seen within 45 s by another subject in that place stays ambiguous, which keeps today's protection. (c) is not designed or replayed yet.

- Decision (owner, 2026-12-19, after the replay): (b). Demand tracking stays at 45 s and slice 1b is not shipped. The trusted doorway case (T09's mechanism on a camera with trusted live geometry) stays open; wrong merge (b) itself stays prevented by V4. The implementation is kept on the local branch `claude/subject-association-1b-held` for reference.

## Slice 2 design

Slice 2 is built on v3.0; the design review of revision 3 found it buildable after the minor fixes made in revision 4. It adds no automatic caller of move, so it changes no stored membership by itself. What users can see: operator associate unites classifier marks and moves embeddings that have no observation id; operator corrections return current alert decisions; alert decisions of other events are current about a second after an automatic join instead of at their next projection. Decisions applied: question 9 (union), question 12 (a) and question 14 (a). Line numbers are at c4107176; everything not marked `[code]` or `[probe]` is the proposal.

### Schema (slice 2)

In `_init_scene_db` (684 to 918), in the script that creates the scene tables:

```sql
create table if not exists scene_demoted_track_keys (
    episode_id text not null references scene_episodes(id) on delete cascade,
    track_key text not null,
    created_at real not null,
    primary key (episode_id, track_key)
) without rowid;
create table if not exists scene_alert_dirty_events (
    event_id integer primary key references events(id) on delete cascade
);
```

The trigger `scene_alert_observation_moved` (846 to 852) gains one statement. `create trigger if not exists` keeps an existing trigger, so `_init_scene_db` drops and recreates this one on every start:

```sql
drop trigger if exists scene_alert_observation_moved;
create trigger scene_alert_observation_moved
after update of event_id,object_id,captured_epoch,object_index,id on scene_observations
when old.event_id is not new.event_id or old.object_id is not new.object_id or old.id is not new.id
    or old.captured_epoch is not new.captured_epoch or old.object_index is not new.object_index
begin
    delete from scene_alert_state where event_id in (old.event_id,new.event_id);
    insert or ignore into scene_alert_dirty_events(event_id) values(old.event_id),(new.event_id);
end;
```

In the object class schema (`object_classes.py` 90 to 94, created by `_init_object_class_db`, `store.py` 560, after `_init_scene_db`):

```sql
create index if not exists object_classifier_ignored_object on object_classifier_ignored(object_id);
```

Why `[probe]` (query plans on the real table definitions):

- `object_classifier_ignored` is keyed `(classifier_id, object_id)`; a lookup by `object_id` alone scans the whole table. The join needs that lookup.
- `scene_demoted_track_keys` read by episode is a primary-key seek.
- The grouped key statement below seeks `scene_observation_episode` (episode_id, captured_epoch). So no index on `scene_observations(episode_id, track_key)` is added: every key query is one statement per episode. The per-key loop of `_scene_rebuild_corrected_aliases` (1142 to 1155) is removed.
- The recreated trigger was run on throwaway tables (SQLite 3.45.1): moving two sightings of one event queues that event once and drops its state; another event is untouched.
- Queuing by trigger instead of by the primitives covers every writer of a sighting's subject without a list, including path 5's joins inside projection and the operator's incident split (path 13). The trigger already runs one delete per moved row; this adds one insert per row, which conflicts on the key after the first row of an event.

Revision 2's `origin` column is dropped: operator corrections refresh their events themselves ([Operator corrections](#operator-corrections)), so the queue holds no operator work.

### Functions

In `scenes.py`, class `EventStoreSceneMixin`:

`_scene_join_subjects(self, conn, retained, duplicate, *, authority="automatic") -> bool` (1025). Changes:

- `authority="operator"`: no verdict and no counting. The operator's associate writes regardless of locks today (3549 to 3557) `[code]`, and still does.
- Before the membership update, the demoted keys the duplicate holds: `select distinct o.episode_id,o.track_key from scene_observations o join scene_demoted_track_keys d on d.episode_id=o.episode_id and d.track_key=o.track_key where o.object_id=?`. It runs only when `select 1 from scene_demoted_track_keys limit 1` finds a row.
- After the existing three statements (membership, aliases, embeddings): `_scene_unite_classifier_marks(conn, retained, duplicate)`, then `_scene_rebuild_key_aliases(conn, keys, demote=False)` for the demoted keys found. A key whose sightings are now all in one subject loses its marker and gets its alias.
- The queue is filled by the trigger.

`_scene_move_sightings(self, conn, observation_ids, target, *, authority, demote=None) -> list[str] | None` (new, next to the join):

1. Read `id, object_id, event_id, episode_id, track_key` of the sightings, in chunks of at most 500 parameters. Rows already in `target` are dropped. Nothing left: return `[]`.
2. `authority="automatic"`: if `target` or any source subject has `association_locked` set or a `label_override`, count `refused_move_locked_attempts` and return `None` (V1, I5). The move asks no V2 or V3: its only automatic caller is the repair, whose plan judges the whole result at once ([Repair plan](#repair-plan)). A check per statement would make the result depend on the order of the statements and break I8.
3. `update scene_observations set object_id=? where id=?` for each sighting.
4. `_scene_rebuild_key_aliases(conn, keys of the moved sightings, demote=(authority == "automatic") if demote is None else demote)`.
5. `_scene_remap_appearance(conn, sources | {target})` (1132 to 1140).
6. `authority="operator"`: `update scene_objects set association_locked=1` for the target and every source subject, as separate does today (3568 to 3571).
7. Classifier ignore marks stay with the source subject. Return the moved ids.

`_scene_rebuild_key_aliases(conn, episode_keys, *, demote) -> None` (new; replaces `_scene_rebuild_corrected_aliases`). For each episode, one statement: `select track_key, count(distinct object_id), min(object_id) from scene_observations where episode_id=? and track_key in (...) group by track_key`. Then, per key:

- held by one subject: `insert or replace` its alias to that subject; delete its marker;
- held by two or more: delete its alias; if `demote` and the key is not a tracking key (`tracked()` in `scene_association.py`), `insert or ignore` a marker;
- held by none: delete its alias.

Behaviour change, listed in the pull request (review finding 9). The held part of slice 1a keeps a refinement key's alias when it judges one of the key's sightings as keyless and that sighting ends in another subject (2034 to 2041), so the alias keeps sending later sightings of the key to their subject, through the gate. Such a key is held by two subjects. When a move touches one of its sightings, the rebuild deletes its alias, and an automatic move also demotes it; later sightings of the key are then judged by place. Operator separate already deletes such aliases today (`_scene_rebuild_corrected_aliases`). In slice 2 no automatic move exists, so the change shows first with slice 3.

`_scene_unite_classifier_marks(conn, retained, duplicate) -> None` (new): see [Classifier ignore marks](#classifier-ignore-marks-question-9).

`refresh_dirty_scene_alerts(self, *, incidents=4) -> int` (new store method): see [Alert drain](#alert-drain).

`_scene_refresh_alerts(conn, event_id)` (1746): its first statement becomes `delete from scene_alert_dirty_events where event_id=?`. Every refresh then takes its event off the queue: the projection's own refresh at 2138 to 2139, the deferred one in `scene_admission.py` 618, the drain, operator corrections and the repair. A queued event never keeps its alert state, because the trigger that queues it also drops the state, so the refresh rebuilds its entries.

`AppearanceIndex.append_event` and `replace_event` (`appearance_index.py` 196 to 242): see [Embeddings](#embeddings).

### Demoted keys in projection

`_scene_project` (1839) reads the episode's markers once, after the episode is resolved: `select track_key from scene_demoted_track_keys where episode_id=?` (one primary-key seek per projection). In the candidate loop, after `track_key = scene_track_key(item)`, it sets `association_key = "" if track_key in demoted else track_key` and uses `association_key` for every association decision:

| Site | Lines | With a demoted key |
| --- | --- | --- |
| Existing sighting: path 5 join and alias insert | 2016 to 2022 | No join, no alias |
| Path 1: alias lookup and gate | 2029 to 2041 | No lookup; `keyless` is set, so `contested()` gets no key |
| Path 4: `continued_subject(..., key=...)` | 2060 to 2064 | `key=""`: the sighting is judged as keyless by `assignment_verdict` too |
| Glimpse claim (`claim_since`) | 2065 to 2066 | Not reached: it needs an alias subject |
| Alias insert for a new sighting | 2073 to 2074 | None |
| `contested()`, frame neighbours | 1961 to 1981 | A neighbour with a demoted key is skipped, as one with an alias is |

Unchanged:

- The stored row keeps `track_key` (insert at 2092 to 2093): raw evidence is not rewritten, and a later join can restore the alias from it.
- `subjects_in_frame` (1934 to 1939) reads aliases only; a demoted key has none, as a key seen for the first time.
- Glimpse claims (1623 to 1658) take only sightings with `track_key=''`, so a demoted key's sighting is still never a glimpse.
- Path 8 reads tracking keys only, and those are never demoted.

### Replay entry points

The marker must survive every path that projects stored sightings again. Each gets a store test: a refinement key split between two unlocked subjects by `_scene_move_sightings(..., authority="automatic")` called directly (no automatic caller exists in slice 2); after the replay the key's sightings are still in two subjects, the key has no alias, and the marker is still there.

| Entry point | Code |
| --- | --- |
| `add_event` with an updated event | `evidence.py` 106, `_scene_ingest` |
| Re-projection through `_finish_evidence_commit` for any reason (`objects_updated` at `store.py` 1428 is the one tested; the others are 938, 1482, 1551, 1642, 2033, 2385) | `evidence.py` 164 |
| `update_object_tracking`, both passes | `store.py` 2701, 2803; `evidence.py` 157 and 161 |
| Tracking cover commit | `store.py` 1759 |
| Best-cover promotion | `best_cover.py` 401, `promote_best_cover` |
| `record_scene_observations` | 3232 |
| `project_pending_scene_context` | `scene_admission.py` 677 to 732, `_project_acquired_context` 734 to 746 |
| Operator incident merge | 3486 to 3502, `_scene_merge_shared_objects` |
| Identity connection | `_connect_scene_incidents` 3300 to 3307; `update_scene_identities` 3309 |

### Operator corrections

`correct_scene_incident` (3475 to 3586). The API, validation and errors do not change.

- Associate (3549 to 3557): for each source, `_scene_join_subjects(conn, ids[0], source, authority="operator")`; then `ids[0]` is locked as today. The validation stays as it is (every id must be a subject of the incident, read from `scene_objects`), so the join always finds both rows and its `len(subjects)!=2` return is never taken: associate's behaviour and errors are unchanged `[built]`. Different from today, and listed in the pull request:
  - embeddings without an observation id move with the subject (`JOIN_SUBJECT_EMBEDDINGS_SQL`, 154, moves by subject id; today's `_scene_remap_appearance` leaves them behind);
  - classifier ignore marks are united;
  - a demoted key whose sightings come together regains its alias.
- Separate (3558 to 3576): validation and the new locked subject as today; then `_scene_move_sightings(conn, ids, new_object, authority="operator", demote=False)`. To keep today's alias result exactly, it then calls `_scene_rebuild_key_aliases(..., demote=False)` for every key of the affected subjects' sightings and every key whose alias names an affected subject (`scene_track_alias_object` index, 905 to 909). That is what `_scene_rebuild_corrected_aliases` does today.
- Split (3503 to 3533) and merge (3486 to 3502) keep their statements. Split stays a direct writer (path 13); the trigger queues its events.
- New, for every operation: before `_scene_changed` (3585), the queued events of the incident (both incidents for a split) are refreshed: `select d.event_id from scene_alert_dirty_events d join scene_event_membership m on m.event_id=d.event_id join scene_episodes p on p.id=m.episode_id where p.incident_id=?`, then `_scene_refresh_alerts` for each. The returned payload (3586) and the correction's own outbox marker then see current alert decisions. Today both see the stored decisions, which stay stale until each event's next projection `[code]`.
- `_scene_changed(conn, incident_id)` keeps `notify=True`, as today. That marker may carry eligibility a separate raised (question 14 (a), decided).

The static writer tests (`tests/test_scene_association_gate.py` 643 to 653) change:

- `MEMBERSHIP_WRITERS` gains `_scene_move_sightings`; `correct_scene_incident` stays, for the split.
- `ALIAS_WRITERS`: `_scene_rebuild_corrected_aliases` becomes `_scene_rebuild_key_aliases`; `correct_scene_incident` stays for the split's alias update (3527); the associate's alias statement goes.

### Alert drain

`EvidenceProjectionWorker.run_once` (`evidence_projection.py` 108 to 185) calls `refresh_dirty_scene_alerts` right after `project_pending_scene_context` (112 to 116), with the same `getattr` guard and `_log_failure` handling. The worker polls every `poll_seconds` (default 1 s, line 23).

`refresh_dirty_scene_alerts` handles up to `incidents` incidents, each in its own transaction (`with self._lock, self._connect() as conn`, `begin immediate`):

1. `select event_id from scene_alert_dirty_events order by event_id limit 1`. None: stop.
2. The event's incident: `scene_event_membership` (one episode per event, primary key on `event_id`, 702 to 706), then the episode's incident. An event in no episode: delete its row and go on.
3. Every queued event of that incident (same join as for operator corrections).
4. `_scene_refresh_alerts` for each; it removes the row.
5. For each incident that holds an event whose `scene_alert_decisions` changed: `_scene_changed(conn, incident_id, notify=False)`, once.

The drain never writes an outbox row. Pins are not needed here, because joins cannot raise eligibility ([Alerts and notifications](#alerts-and-notifications)); operator moves are not pinned (question 12 (a)) and are refreshed by the correction itself.

### Classifier ignore marks (question 9)

On a join, the retained subject keeps the union of both subjects' marks, minus the classifiers it now has a tag for. That matches tagging, which deletes the mark ("A tag is an answer", `object_classes.py` 481 to 484). `_scene_unite_classifier_marks`:

1. If the table does not exist, return. It is created after the scene tables (`store.py` 558 to 560); the check is made once per store and remembered.
2. `select 1 from object_classifier_ignored where object_id in (?,?) limit 1` (retained, duplicate), on the new index. Nothing: return.
3. `insert or ignore into object_classifier_ignored(classifier_id,object_id,created_at) select classifier_id,?,created_at from object_classifier_ignored where object_id=?` (retained, duplicate).
4. `delete from object_classifier_ignored where object_id=?` (duplicate).
5. `delete from object_classifier_ignored where object_id=? and classifier_id in (select s.classifier_id from object_classifier_samples s join scene_observations o on o.id=s.observation_id where o.object_id=?)` (retained, retained). This uses `scene_observation_object` and `object_classifier_samples_observation` (`object_classes.py` 41).

On a move, marks stay with the source subject. The moved sightings' tags follow them, as today, because tags are kept per observation.

### Embeddings

`AppearanceIndex` writes to the main database under the shared write lock (`appearance_index.py` 64 to 79) `[code]`. In `append_event` and `replace_event`, the inserted `scene_object_id` becomes `coalesce((select object_id from scene_observations where id=?), ?)` for a row with an observation id. A join or move between the backfill's read and its insert then no longer leaves the row on the old subject. Whether `scene_observations` exists is checked once per index, because the index is also used without scene tables in tests.

### I7 audit

A test helper, and the slice's pass condition, runs these counts. Each must be zero after every correction in the tests and after every drain:

- an alias whose subject holds no sighting of its key in the episode;
- a demoted key that has an alias;
- an embedding with an observation id whose `scene_object_id` is not that observation's subject;
- a dirty row left after a drain or a correction that refreshed its incident.

The number of keys whose sightings lie in two subjects is reported, not required to be zero.

### Cost (slice 2)

Inside projecting transactions, per T08-size batch, all slice 2 statements together at most 5 ms:

- one marker read per projection;
- per join, the trigger's extra insert per moved row, the classifier check, and the demoted-key check (empty table: one `limit 1` read).

The drain runs in its own transaction: at most 100 ms for the events a T08-size batch queues. Operator corrections have no budget (operator-paced, rare), but the separate of 10 sightings in a T08-size episode is measured and reported. A plan test (`explain query plan`) for each new statement asserts the index it uses.

Measured `[measured]`, on the development host while the live service was running. The scenario is the cleared part's T08-size batch, with its 44 refinement bursts spread over 11 events of one episode so that joins touch other events. That gives 45 subjects before tracking and 23 after, and 42 joins in the finishing `update_object_tracking` transaction. Those joins move rows 4,022 times; the episode ends with 589 sightings. Each statement inside the joins was timed in the transaction, 7 runs per tree, against 6252be5a:

| Slice 2 statement, per T08-size transaction | Time |
| --- | --- |
| Queue insert in the trigger (4,022 moved rows) | about 3 ms: fastest run of the membership update 28.3 to 36.4 ms with it, 25.2 to 27.7 ms without it in the same tree, 24.7 to 26.2 ms at 6252be5a |
| Ignore-mark check, 42 calls | 0.41 ms |
| Demoted-key check (`limit 1` on an empty table), 42 calls | 0.31 ms |
| Table check for the ignore marks, once | 0.04 ms |
| Marker read, one per projection (2) | 0.01 ms |
| Total | about 3.8 ms, inside the 5 ms budget |

Whole-transaction medians did not separate: 416 to 434 ms with slice 2, 418 to 424 ms at 6252be5a, in three interleaved rounds. Medians of the time inside `_scene_join_subjects` were 2.8 to 6.2 ms higher than the baseline in the same rounds. Because the host was busy, the per-statement times above are the better estimate. The queue insert is most of the cost. If a larger batch takes it over budget, the fallback in [Risks](#risks) applies: one queue statement per join in the primitives, and the split queues its own events.

- Drain: 10 events queued, one incident, one transaction. Median 9.8 to 10.3 ms per round, worst 18.5 ms.
- Operator separate of 10 sightings from the largest subject (194 sightings), the whole `correct_scene_incident` call including the returned page. Median 29.8 to 32.8 ms per round, worst 40.6 ms.

Scripts, kept outside the repository: `slice2_cost.py` (scenario, drain and separate), `join_sql.py` (time per statement inside the joins) and `trigger_cost.py`.

### Tests (slice 2)

New file `tests/test_scene_subject_moves.py`, assigned to the pull-request scene group in the CI assignment that `scripts/verify-architecture.sh static` checks:

- Move primitive: automatic authority refuses a locked or relabelled source or target and counts it; operator authority passes and locks target and sources; moved sightings' events are queued; a single-subject key is repointed; a split non-tracking key loses its alias and gets a marker; a tracking key split by the operator loses its alias without a marker; embeddings with an observation id follow, those without stay.
- The marker through every [replay entry point](#replay-entry-points).
- `contested()`: a demoted key of the frame is not a rival.
- Removal: a gated join that brings all of a key's sightings together removes the marker and writes the alias; an operator associate does the same.
- Drain: after a projection whose join touches three events, the two other events are queued. One drain empties the queue; each event's decisions equal a full rebuild; the revision moved once; no outbox row exists. A second drain changes nothing.
- A join never raises the stored notifying set: explicit against legacy, retrospective explicit with live legacy, legacy on both sides, all sightings visible. `_scene_alert_enabled` gives the same or a lower answer. Through the visible filter and the fallback a join can raise (pre-existing, a separate follow-up; [Alerts and notifications](#alerts-and-notifications)); a test records one such case as known, so a later fix shows up.
- Operator separate that raises eligibility (questions 12 (a) and 14 (a)): the returned payload shows the raised outcome at once; the correction writes its one outbox marker, as today, and no other; the notification built from that marker allows the raised outcome.
- Classifier marks: a mark on the duplicate survives a join; marks on both; a tag on one side and a mark on the other leave no mark; a move leaves marks with the source; operator associate unites.
- Embeddings: a backfill insert after a move takes the observation's current subject.
- I7 audit is zero after each correction and drain above.
- The static writer tests with their new sets; plan tests for every new statement.

Changed assertions in existing suites `[built]`, all in `tests/test_scene_association_gate.py`:

- the two exact-dict assertions of the counts (in `test_two_main_boxes_apart_at_one_instant_still_refuse_the_join` and `test_status_shows_only_the_allowlisted_join_counts`) gain `refused_move_locked_attempts`, which slice 2 registers (review S2-1);
- the static writer sets, as listed in [Operator corrections](#operator-corrections).

Existing suites, unchanged or with each changed assertion listed: `test_scene_incidents.py`, `test_scene_associations.py`, `test_scene_association_gate.py`, `test_scene_alert_decisions.py`, `test_scene_live_superseded_query.py`, `test_demand_tracking_notifications.py`, `test_object_classes_store.py`, `test_scene_write_plans.py`, `test_evidence_projection.py`, `test_scene_appearance_backfill.py`, and `scripts/verify-architecture.sh static`. The nightly-only ones are run by hand for the pull request ([Test plan](#test-plan)).

### Rollback (slice 2)

An older build creates its trigger with `create trigger if not exists` (846), so after a downgrade the recreated trigger stays and keeps queuing events that nothing drains. The queue holds at most one row per event whose sightings changed subject, and rows go with their events, so it is bounded and harmless; `scene_demoted_track_keys` is simply unread. To clean up after a downgrade: `drop trigger scene_alert_observation_moved` before starting the older build (it then creates its own version) and `delete from scene_alert_dirty_events`. The release notes of slice 2 say so.

### Pass conditions (slice 2)

- All tests above pass. Every changed assertion in an existing suite is listed with its reason.
- After a drain: the queue is empty, no event of the incident has alert decisions that differ from a full rebuild, the revision moved at most once per incident, and no outbox row was written by the drain.
- The I7 audit is zero after every correction and drain in the tests.
- A separated, unlocked key survives replay through every entry point.
- Cost within the budgets above, measured with the T08-size batch and the drain.

### As built (slice 2)

Built on 6252be5a, uncommitted for review `[built]`. Where the build differs from the sections above:

1. Counter. `_scene_move_sightings` counts `refused_move_locked_attempts`. Slice 2 registers it in `scene_association_counts()` and in the `databases.scene_association` allowlist (review S2-1). Slice 3's [Counters](#counters) lists it as coming from slice 2.
2. Trigger recreation. The drop and the create run inside one `begin immediate` and `commit` in the schema script, so no move commits while the trigger is missing.
3. Table checks. "Checked once and remembered" is remembered only once the table is found: the store rechecks `object_classifier_ignored`, and the index rechecks `scene_observations`, while the table is absent. Without this, a check made before `_init_object_class_db` would be wrong for the life of the store.
4. Embeddings. Every inserted row uses `coalesce((select object_id from scene_observations where id=?), ?)`. A row without an observation id finds nothing and keeps the subject it was given, so the build has one statement, not two.
5. Drain. An event in no episode is deleted in the same transaction and does not count towards `incidents`. The return value is the number of events refreshed. The drain and the operator corrections share one helper, `_scene_refresh_incident_alerts(conn, incident_id, notify=None)`. An empty queue is seen through a read-only polling connection, without the events lock or the writer. An incident whose rebuild fails rolls back, its queued events are passed over for 5 minutes and counted in `alert_drain_failures`, and the error is logged at most once a minute, so one failing event does not stall the queue (slice 2 code review).
6. Split correction. The new incident's queued events are refreshed before its own `_scene_changed`, which runs inside the split branch. The original incident's events are refreshed before the final `_scene_changed`.
7. Projection. `association_key` is also passed to the shared-frame assignment verdict (path 2), which the table above leaves out. The result is the same: the verdict reads the key only to match a tracking key, and tracking keys are never demoted.
8. Separate's alias rebuild, one edge case. Suppose a key's alias names an affected subject while every sighting of the key is in one unaffected subject. `_scene_rebuild_corrected_aliases` deleted that alias; the rebuild now points it at the subject that holds the key. Such an alias already broke I7 before the correction.
9. Replay tests, how three entry points are reached:
   - `add_event` is tested as a new event of the episode. Keys are scoped to their event, so `add_event` projects an existing event again only when a recording is attached, through `_finish_evidence_commit`, and that path is tested through `objects_updated`.
   - Identity connection is tested by calling `_connect_scene_incidents` directly. `update_scene_identities` reaches it only after its identity, activity and route checks.
   - For the incident merge and the identity connection, the shared frame is made by setting another camera's sighting's `source_observation_id` to the first sighting of the moved half.
10. `contested()` test. A detection of the frame with the demoted key is judged by place and joined the first half by rest. That is allowed: the key is demoted and judged without it. The test therefore asserts only that the detection is no rival and does not join the second half. A control test without the marker shows the rival effect.
11. Upgrade. Events whose alert state was dropped before the upgrade are not queued: they stay stale until their next projection, as today.

Existing suites that pass unchanged: `test_scene_incidents.py` (the operator correction tests), `test_scene_associations.py`, `test_scene_alert_decisions.py`, `test_scene_live_superseded_query.py`, `test_scene_write_plans.py`, `test_scene_appearance_backfill.py`, `test_scene_tracking_jobs.py`, every other `test_scene_*.py`, `test_demand_tracking_notifications.py`, `test_incident_analysis_demand.py`, `test_evidence_projection.py`, `test_object_classes_*.py`, `test_appearance_index.py`, `test_appearance_backfill*.py`, `test_local_observability*.py` and `test_camera_worker.py`. The suites with operator corrections, `test_incident_reviews.py`, `test_incident_ai_artifacts.py`, `test_incident_ai_review.py`, `test_scene_review_regressions.py` and `test_scene_zone_admission.py`, also pass unchanged. Only `test_scene_association_gate.py` changes, as listed in [Tests (slice 2)](#tests-slice-2).

## Slice 3 design

Slice 3 is built after slice 2 is merged. It adds the only automatic caller of move: the per-sighting repair of [The repair rule](#the-repair-rule). The repair runs from a durable job when tracking finishes, is computed outside the events lock, and is applied as one guarded transaction. Decisions applied:

- question 5: never raise, by the pin;
- question 6: the two-step update is accepted;
- question 8: live sightings follow their subject;
- question 13: the live-first span-cap gap is accepted;
- question 15: moves that would let an event notify are dropped;
- question 16: a scene-analysis job's episode is repaired once, after its last chunk;
- question 17: eager tracking runs as an automatic scene-analysis job, so an eager incident is repaired after that job ends, about 45 s after activity stops.

Path 8 stays where it is until slice 4. Line numbers are at c4107176.

### Schema (slice 3)

In `_init_scene_db`:

```sql
create table if not exists scene_subject_repair_jobs (
    episode_id text primary key references scene_episodes(id) on delete cascade,
    state text not null check (state in ('queued','done','given_up')),
    attempts integer not null default 0,
    next_attempt_at real not null,
    armed_at real not null,
    last_attempt_at real,
    applied_revision integer,
    result text not null default '',
    created_at real not null
);
create index if not exists scene_subject_repair_jobs_due
    on scene_subject_repair_jobs(state, next_attempt_at);
create table if not exists scene_regrouping_pins (
    observation_id text not null references scene_observations(id) on delete cascade,
    source text not null,
    outcome text not null,
    primary key (observation_id, source, outcome)
) without rowid;
```

About the job table:

- Revision 2 had an `incident_id` column. It is dropped: an incident merge or an operator split moves the episode, so the incident is read from the episode.
- A row stays after its apply, as `done`. Its existence says that tracking of the episode has finished, which the late-sighting trigger needs. There is at most one row per tracked episode, and it goes with the episode.
- `last_attempt_at` rate-limits re-arming ([Trigger](#trigger)).
- `armed_at` is when the current wait began. It is set when the row becomes `queued` and kept while it stays queued, so re-arming does not move it. The drain's maximum wait counts from it ([Drain and its thread](#drain-and-its-thread)).
- `result` holds counts or a reason code (`moved=12 new=1 dropped_events=0`, `guard`, `pin_not_settled`, `error`), never raw error text.

`scene_regrouping_pins` records what the pin marked by observation, source and outcome. A decision id hashes the label too (1691), so this is what keeps the mark on a later decision for the same observation with another label ([Eligibility pin](#eligibility-pin)).

### Trigger

1. Tracking finished, per event. In `_finish_evidence_commit` (`evidence.py` 137), branch `reason == "tracking_updated"` (153 to 162), after the projection passes: if the stored tracking state is in `FINISHED_TRACKING = {"complete", "completed", "interrupted"}` (one constant shared with path 8's test, 2111 to 2115), the event's episode is armed.
   - For an event tracked by a scene-analysis job, every finished chunk reports such a state, so every chunk arms. The drain waits until the job has no chunk pending ([Drain and its thread](#drain-and-its-thread), question 16), so the repair runs once, after the last chunk.
   - Eager tracking is such a job in production `[code]`. With a job store and tracking enabled, `ObjectTrackingLifecycle` enqueues an automatic scene-analysis job for the incident and resumes it (`object_tracking_lifecycle.py` 161 to 176), with an end at least 45 s after the event. `_checkpoint_scene_tracking` extends that end to 45 s after the episode's latest activity, up to `MAX_SCENE_EPISODE_SECONDS` (900 s) from the job's start (`scene_tracking.py` 318 to 321). So an eager incident is repaired once, after its job ends, about 45 s after activity stops, not after each finished event (question 17).
   - Without a job store (`scene_job_store` is `None`, as in some tests and tools), tracking runs as a plain session and its finished state carries no `scene_analysis_job`. Nothing is pending for the drain, so the row arms and is repaired after each finished event. This is a fallback; production does not take it.
2. Late sighting. In `_scene_project`, after the candidate loop: if the projection inserted a sighting on the main clock (`clock_class`) without a tracking key, the episode's existing row is re-armed. That is one primary-key update per such projection, and only for episodes that already have a row.

Arming:

```sql
-- tracking finished
insert into scene_subject_repair_jobs(episode_id,state,attempts,next_attempt_at,armed_at,created_at)
values(:episode, 'queued', 0, :now, :now, :now)
on conflict(episode_id) do update set
    attempts = case when state='queued' then attempts else 0 end,
    next_attempt_at = case when state='queued' then next_attempt_at
                           else max(:now, coalesce(last_attempt_at, 0) + 10) end,
    armed_at = case when state='queued' then armed_at else :now end,
    state = 'queued';

-- late sighting
update scene_subject_repair_jobs set
    attempts = case when state='queued' then attempts else 0 end,
    next_attempt_at = case when state='queued' then next_attempt_at
                           else max(:now, coalesce(last_attempt_at, 0) + 10) end,
    armed_at = case when state='queued' then armed_at else :now end,
    state = 'queued'
where episode_id = :episode;
```

Every expression on the right reads the row as it was before the update, as SQLite evaluates assignments. The rules that follow:

- A queued job keeps its backoff and the start of its wait.
- A done or given-up job starts fresh, but no sooner than 10 s after its last attempt. A busy live episode therefore costs at most one compute every 10 s.

What does not trigger, `[code]`:

- Replays. `reason="tracking_updated"` comes only from `update_object_tracking` (`store.py` 2803). A repeat of the same finished state arms again, harmlessly.
- The tracking cover commit (`tracking_cover`, `store.py` 1759).
- `failed` and `skipped_capacity`. These are not in path 8's set. A scene job's earlier chunks have armed the row already.

### Drain and its thread

The drain runs on a dedicated thread, `SceneRepairWorker` (new, `survng/app/scene_repair_worker.py`). The manager starts and stops it next to `evidence_projection` (`manager.py` 408, 923, 1237). It polls every second, and each pass takes at most one job:

```sql
select j.episode_id from scene_subject_repair_jobs j
where j.state='queued' and j.next_attempt_at<=:now
  and (j.armed_at <= :now - 1200
       or not exists(select 1 from scene_analysis_jobs a where a.episode_id=j.episode_id and (
           (a.state='running' and a.lease_expires>:now)
           or (a.state in ('queued','running')
               and (a.admission='automatic'
                    or (a.requested_until>:now and a.request_end_epoch>a.start_epoch))))))
order by j.next_attempt_at, j.episode_id limit 1
```

Detecting pending chunks (question 16), `[code]`. `scene_analysis_jobs` has one row per episode:

- `_checkpoint_scene_tracking` writes `running` while a chunk runs, `queued` when a chunk finished and work remains, `complete` when the window is consumed, and `deferred` when a demand job stops (`scene_tracking.py` 342 to 367).
- `_defer_lapsed_demand` (67 to 76) moves queued demand work nobody is viewing to `deferred`.
- `_end_scene_tracking` (409 to 422) completes the job when detection is turned off.
- `enqueue_scene_tracking` (78 to 112) can queue it again.

A job's state can stay stale, so the state alone does not say that a chunk is pending (re-review, finding 1) `[code]`:

- A lapsed demand job stays `queued`. `_defer_lapsed_demand` runs only at schema init (64) and when a viewer requests analysis (237), and the claim skips lapsed demand (251 to 253, 271 to 273).
- A demand job whose worker crashed after its view lapsed stays `running`. Reclaiming an expired lease also needs `requested_until > now` (271 to 273).
- A failing automatic job is requeued with a backoff of up to 60 s and no cap on attempts (342 to 366).

So a chunk counts as pending when one of two things holds:

- the job is `running` with an unexpired lease;
- or the claim could take it: `queued`, or `running` with an expired lease, and either automatic, or demand with `requested_until > now` and a window to run. This is the claim's own predicate (271 to 273).

The second branch keeps a crashed automatic job pending, because the claim will reclaim it. Counting only `queued` as claimable would repair in the middle of that job. The rules that follow:

- A queued job waiting for capacity holds the repair back.
- Lapsed demand work, `queued` or `running`, does not. Nothing runs it until a viewer asks again; it then arms the row again when its last chunk finishes.
- `deferred` counts as not pending. If the job resumes, its last chunk arms the row again and the repair runs once more after it. Marks from the earlier run stay.
- Maximum wait: once a job has waited 20 minutes since `armed_at`, the drain takes it even if a chunk still looks pending, and counts `repair_wait_expired`. The analysis window ends at most 900 s after the episode starts, and the wait starts when the first chunk finishes. So 20 minutes covers a whole eager or requested job with 5 minutes of processing lag, and catches an automatic job that fails for ever. If such a job finishes a chunk later, it arms the row again.

Why a thread of its own, and not the projection worker:

- `run_once` also publishes evidence and incident notifications (`evidence_projection.py` 108 to 185). A compute of up to 1 s would delay them.
- The content guard ([Guard](#guard)) means the repair no longer needs the alert drain's thread. The drain moves the revision but changes none of the plan's inputs.
- With one repair thread, repairs never overlap.

The compute is pure Python and competes for the interpreter lock with threads that hold the events lock. After each compute, the worker therefore waits at least as long as the compute took before it takes the next job. The effect on `update_object_tracking` is measured as a pass condition ([Cost (slice 3)](#cost-slice-3)).

The worker also refreshes four gauges at most once a minute, from the tables, for the status entry:

- jobs queued;
- jobs given up;
- dirty alert events;
- the age in seconds of the oldest queued job, measured from `armed_at`.

In-memory counters reset at a restart; the tables do not.

### Snapshot

`repair_scene_subjects(self, episode_id) -> dict` (`scene_repair.py`), compute part. One read connection and one explicit read transaction (`begin` ... `commit`), so every read comes from one WAL snapshot:

1. `select p.incident_id from scene_episodes p where p.id=?`. If the episode is missing, its job row went with it.
2. `select id, object_id, event_id, camera_id, captured_epoch, track_key, payload_json from scene_observations where episode_id=? order by captured_epoch, id` (seeks `scene_observation_episode`).
3. `select id, association_locked, label_override from scene_objects where id in (...)` for the subjects found.
4. The stored tracking state of the member events (`select e.id, e.objects_json from events e join scene_event_membership m on m.event_id=e.id where m.episode_id=?`), read as path 8 reads it (2111 to 2114), and the state of the episode's analysis job.
5. The guard digest of these inputs ([Guard](#guard)).

Then `repair_proposals(...)`, still outside the lock.

### Guard

The guard compares the plan's inputs, not the incident's revision (review finding 3). The apply re-reads, inside its transaction:

- the episode's sightings (id, subject, key, camera, time), in the snapshot's order;
- the lock flags of their subjects;
- the stored tracking state of the member events;
- the episode's analysis job state.

It compares their digest with the snapshot's, and checks that the episode still belongs to the snapshot's incident. A sighting's payload never changes after insert: the only updates of `scene_observations` write `object_id` or `snapshot_path` (2025; `store.py` 2360) `[code]`. So ids stand for payloads.

Why not the incident revision. Identity connection and merges put several episodes in one incident (`_connect_scene_incidents`, 3300 to 3307). Tracking or live projection in any of them moves the shared revision. The apply waits for the events lock behind exactly those transactions, so it would fail on every attempt while another episode is busy, and give up after about 3 minutes; T08 tracked for 290 s. `[review]`

The alternatives:

- A trigger-maintained episode counter needs triggers on `scene_observations`, `scene_objects` and `events` writes, all hot paths, to record what the apply can read for itself.
- Deferring while any analysis job of the incident runs does not cover tracking without a job store (`scene_tracking.py` 299 to 301) or live projections, which hold no lease.

What may change between compute and apply without failing the guard: other episodes, decisions, alert state. Those are read inside the apply (baseline and check), so they are current.

Cost `[probe]`: reading and hashing 20,000 sightings of one episode took 52 to 54 ms on the development host (temporary database, payloads of 600 bytes, three runs). That is about 4 ms at T08's 1,680.

### Repair plan

In `scene_association.py`, pure, in two stages:

```python
@dataclass(frozen=True)
class RepairInput:
    sightings: tuple[Sighting, ...]
    events: Mapping[str, int]       # observation id -> event id
    locked: frozenset[str]          # subjects with association_locked or a label_override
    finished: frozenset[int]        # events whose tracking state is in FINISHED_TRACKING

@dataclass(frozen=True)
class RepairPlan:
    moves: tuple[tuple[str, str], ...]        # (observation id, target); target is a subject id or "new:<n>"
    new_subjects: tuple[tuple[str, str], ...] # ("new:<n>", label)
    unplaced: int                             # non-tracked main sightings on no track
    counts: Mapping[str, int]                 # place, follow, detach, live_follow, dropped_same_instant

def repair_proposals(data: RepairInput) -> Proposals: ...   # rules 1 to 3 per sighting, detach targets
def finalize_plan(data: RepairInput, proposals: Proposals,
                  frozen_events: frozenset[int] = frozenset()) -> RepairPlan: ...
def repair_plan(data: RepairInput) -> RepairPlan:
    return finalize_plan(data, repair_proposals(data))
```

`repair_proposals` does the geometry. It places each main sighting without a tracking key whose subject is unlocked, by rules 1 to 4, and picks each detach target. None of that depends on another sighting's move, so it runs once, outside the lock.

`finalize_plan` is cheap, and the apply re-runs it when it freezes events ([Notification check](#notification-check-question-15)):

1. Drop the proposals of sightings of frozen events.
2. Group detached sightings into new subjects ([Detach target](#detach-target)).
3. Repeat until no move is dropped (review finding 4):
   - (a) Followers: [Live sightings follow](#live-sightings-follow-question-8), from the main moves that remain.
   - (b) V2 on the membership the plan would produce. For each moved sighting `m` and each sighting `s` of `m`'s target after the plan (one camera, within 0.01 s, comparable clocks, overlap below 0.5), drop `m`'s move, and `s`'s if `s` moves too. A dropped follower drops every follower of its source.

Dropping a move can create a conflict: `x` stays, and a sighting moving into `x`'s subject meets it. That is why step 3 repeats. Each round only removes moves, so it ends. Every round reads sets in (epoch, id) order and removes all the conflicts it finds at once, so the result does not depend on row order (I8).

Determinism otherwise: every collection is visited in (epoch, id) order; new subjects are numbered by their first sighting; no decision depends on dict or set order. The shuffled-input test checks I8.

Rival test (review finding 5). A keyless main-time detection that passes the place test against `T`'s sample in that frame is `T`'s own object, not a rival. Path 8's `alone` reaches the same result by skipping detections of the candidate's and the track's subject (1530 to 1537). The repair cannot ask about subjects, so it asks about place.

The geometry that path 8 nests inside `_scene_absorb_explained_subjects` moves into `scene_association.py` as pure functions that path 8 calls. That is place (1516), `pass_of` (1494), `tracking_pass` (1506), `kin` (1512) and `single` (1540). The two rules then cannot drift apart. Every existing path 8 test must pass unchanged.

### Detach target

Blocker 3 and review finding 2. For a sighting `x` that rule 3 detaches from subject `S`, with key `k` and label `l`:

- `k` empty: a new subject for `x` alone.
- Otherwise, `x` goes to a subject `U` of the snapshot if exactly one fits all of these:
  - `U` is not locked and is not `S`;
  - `U` holds no sighting with a tracking key;
  - `U` holds at least one main sighting carrying `k` whose label is `l` or kin to it (`kin`);
  - every main sighting of `U` carries `k`;
  - `assignment_verdict(x, U's sightings within 1 s of x)` is empty.
- Otherwise all sightings of key `k` that rule 3 detaches from `S` go to one new subject.

The third condition keeps out live-only subjects. They meet "every main sighting carries `k`" vacuously, and `assignment_verdict` does not compare a live sighting with a main one, so revision 3 admitted them. It also keeps out subjects of an unrelated label.

No time bound is needed. A key belongs to one event (`scene_track_key`, 1888 to 1890), so its sightings lie within that event.

This replaces "created by a detach", which nothing stored records. The definition reads only membership, keys, labels and tracks, so it is the same whatever order rows are read in. `[inferred]` A second run plans nothing for `x`: its new subject has no track for it to be off.

### Live sightings follow (question 8)

In each round of `finalize_plan`, take each unlocked subject `S` with at least one main sighting. If every main sighting of `S` moves, and all to one target `T`, then every sighting of `S` that is not on the main clock (live and unnamed) moves to `T` too: trusted or untrusted, with no place test. In every other case they stay.

- `S` then has no tracked sighting, because tracked sightings never move.
- Only sources of rules 1 and 2 qualify. A rule 3 source has a track, which stays.
- A chain attached through the live-first fallback follows as it is (question 13, accepted).

### Apply

`repair_scene_subjects`, apply part. One transaction: `with self._lock, self._connect() as conn`, `begin immediate`.

1. Guard ([Guard](#guard)). On failure:
   - `attempts += 1`, `last_attempt_at = now`, `next_attempt_at = now + min(60, 2 ** (attempts - 1))`;
   - at 8 attempts the state becomes `given_up` and `repair_given_up` counts it;
   - commit and return. This write is the apply's own, so nothing rolls it back.
2. Empty plan: the job becomes `done`; the revision does not move. Commit.
3. Affected events `A`: the events of every sighting the plan moves, live ones included.
4. Baseline (blocker 2). For each event in `A`:
   - `_scene_refresh_alerts(conn, e)`;
   - `before_stored[e] = _scene_notifying_outcomes(conn, e)`, for the pin;
   - `visible[e]`: the event's observations in this incident that pass `display_confidence` (`incident_utils.py` 21 to 32), the function `_scene_payload` filters with (36, 2375, 2524 to 2531). It reads only the observation's payload, never its subject, and payloads never change after insert. So this episode's part is computed in the compute phase from the snapshot; only the event's observations in other episodes of the incident are read here. `_DISPLAY_CONFIDENCE_SQL` is not used: its handling of unparsable values differs;
   - `before_effective[e] = notifying_subjects(visible_decision(decision_e, visible[e]))`.
5. Rounds (re-review, finding 2). Each event is judged on its own moves. An event's alert entries, retrospective marks and superseded outcomes are computed from its own sightings, their subjects and their decisions only: `_scene_rebuild_alert_entries` and the retrospective check filter on `o.event_id`, and `LIVE_SUPERSEDED_SQL` (510 to 526) filters on the event at both levels. The pin marks only the event's own decisions ([Eligibility pin](#eligibility-pin)). Aliases and markers belong to event-scoped keys. So whether event `e` would raise depends only on `moves_e`, the moves of its sightings, and not on other events' moves. `moves_e` maps each of the event's moved sightings to its target. A new target is named by its group in the plan, not by its id, because each application creates fresh ids. Starting with `frozen = {}` and `verified = {}`, for at most 3 rounds:
   - `savepoint repair`;
   - create the plan's new subjects: `insert into scene_objects(id, episode_id, facet_label)` with `"object-" + uuid4().hex` and the first sighting's label, as 2067 to 2071 do;
   - move: per target, `_scene_move_sightings(conn, ids, target, authority="automatic")`;
   - for each event of the plan: refresh and pin ([Eligibility pin](#eligibility-pin)), compute `after_effective[e]`, and test `may_raise(before_effective[e], after_effective[e])`. A raising event joins `raising`; any other event is recorded as `verified[e] = moves_e`;
   - if `raising` is empty, `release repair`. This is the usual case, one application of the plan, and the rounds end;
   - otherwise, `rollback to repair` and add `raising` to `frozen`. Then `plan = finalize_plan(data, proposals, frozen)`. The rounds end if the plan is empty. If every event of the new plan has `moves_e == verified[e]`, apply it once more without testing, refreshing and pinning as in a round, and end.

   After the third round, the events still in question are frozen without another test. These are the events that raised in that round, and every event whose `moves_e` differs from `verified[e]`. Freezing them can change other events' moves through the follow rule and the V2 fixed point, so this step repeats, pure and without the database, until the plan stops changing. The final plan is then applied once.

   Every event in the final plan was verified with exactly its final moves. By the independence above it raises nothing. The apply checks this after the final application; if an event raises, it raises an error, which rolls the apply back and counts as `repair_errors`. So the plan is applied at most 4 times, and once in the usual case. A frozen event keeps its old grouping: none of its sightings moves.

   This needs `finalize_plan` to be monotone: freezing more events only removes moves, and never adds or retargets one. A pure test checks it.
6. If anything moved, or the baseline refresh changed any `scene_alert_decisions`: `_scene_changed(conn, incident_id, notify=False)`, once. No outbox row in either mode (I9). Establishment is not refreshed: it depends on event-level activity decisions (`scene_admission.py` 856 to 879).
7. The job becomes `done`: `attempts = 0`, `last_attempt_at = now`, `applied_revision`, and `result` with counts. The in-memory repair counters are updated only after the transaction commits (re-review, finding 5). The counts are collected from the final application, so moves that were rolled back in a round, or with the whole transaction, are never counted. `refused_move_locked_attempts` is the exception, because the move primitive counts it at the refusal; under the guard a refusal is a bug and raises (below).

A refusal from the move primitive raises. Locks change only through operator corrections, which change the guard's inputs, so under the guard a refusal is a bug.

An exception anywhere rolls the whole transaction back, the job row's update included. The worker then logs it (rate-limited) and writes the failure in a separate short transaction, `_scene_repair_failed(episode_id, reason)`. That transaction sets `attempts += 1`, `last_attempt_at`, the same backoff, `result` set to the reason code, and `given_up` at 8. A guard failure and an exception count the same way.

### Eligibility pin

`_scene_notifying_outcomes(conn, event_id) -> dict[str, set[tuple[str, bool]]]` maps each stored notifying outcome to the (subject, explicit) pairs behind it. An outcome is the canonical decision JSON without its label, as in `scene_alert_entries.outcome`. The pairs come from two places:

- the entries with a decision of the same subject, source class and outcome and no retrospective mark (the query at 1771 to 1777);
- the rows of `LIVE_SUPERSEDED_SQL`.

For each event of the current plan, after the moves:

```text
_scene_refresh_alerts(conn, e)      # the moves dropped the state, so the entries are rebuilt
for round in 0, 1, 2, 3:
    after = _scene_notifying_outcomes(conn, e)
    new = {outcome: pairs for outcome, pairs in after.items()
           if eligible(outcome) and outcome not in before_stored[e]}
    if not new:
        break
    if round == 3:
        raise PinNotSettled         # rolls the apply back; never expected (see below)
    for each (subject, explicit) behind each new outcome:
        mark its live decisions of that outcome on this event's sightings (o.event_id = e):
            insert or ignore into scene_retrospective_decisions select d.id ...
        insert or ignore into scene_regrouping_pins(observation_id, source, outcome)
            for each decision marked
    _scene_refresh_alerts(conn, e)  # the state is kept: marks and superseded outcomes are recomputed
```

Blocker 1: why one marking round settles it. This reasons from the code `[inferred]` and was checked by a probe `[probe]`:

- A live explicit decision always notifies wherever it is: its subject has explicit decisions, so an entry for its outcome exists, and the decision itself is live. Its outcome was therefore notifying before and is never new. Every new outcome comes from live legacy decisions, so the pin marks only legacy decisions.
- The review's case is a subject left with only retrospective explicit decisions, whose live legacy outcomes `LIVE_SUPERSEDED_SQL` then surfaces. It needs an explicit decision to be marked, so the pin cannot cause it.
- Marking a legacy decision surfaces nothing. A legacy decision notifies only as an entry of a subject without explicit decisions, or as a superseded outcome, and its mark removes it from both.
- The probe ran 3,000 random events on a temporary store through the real `_scene_refresh_alerts`, `_scene_rebuild_alert_entries`, fold trigger and `LIVE_SUPERSEDED_SQL`. Each event had 2 to 7 sightings in 2 to 4 subjects, with explicit and legacy decisions, a third of them retrospective, and then a random move. Results:
  - no explicit decision was marked;
  - 48 events needed one marking round, none needed two;
  - on the stored notifying set, no event went from not allowing to allowing, and none emptied it;
  - without the pin, 29 would have been raised.

The pin guards the stored set only. The effective answer also depends on which sightings are visible and on the empty-list fallback; the [Notification check](#notification-check-question-15) covers those.

Baseline (blocker 2). The "before" sets are read after `_scene_refresh_alerts`, inside the apply's transaction, after the guard and before the first move. When an earlier write has dropped an event's state, that refresh rebuilds it from the current membership. The baseline is then what the event allows now without the repair.

Marks are permanent (question 5). The mark is by decision id, and the id hashes the label (1691), so a replay that records the same observation under another label would insert an unmarked decision and raise the outcome again (review finding 13). `_scene_record_decision` (1675 to 1697) therefore checks, when it inserts a decision: if `scene_regrouping_pins` holds that observation, source and outcome, it marks the new decision too. That is one primary-key lookup per inserted decision, made only when the table is not empty (one `limit 1` read per projection).

What is not pinned: a new decision on another sighting is new evidence, judged like any other.

### Notification check (question 15)

The pin protects the stored notifying set. The notifier decides on less. `_scene_payload` keeps only the alert objects and `live_superseded_objects` whose last observation is visible (2524 to 2531; the entry names its last observation, 1761). `manager._scene_alert_enabled` falls back to the motion and speech defaults when that list is empty (`manager.py` 1931 to 1938; `exclude_motion` defaults to false, `config.py` 170). `[code]`

A move changes which observation is an entry's last, so it can empty the visible list, or bring a hidden notifying outcome into view. The reviewer's probe flipped 44 of 3,000 events this way after the pin. `[review]`

Decided (owner, 2026-12-19): drop those moves. The repair evaluates the notifier's rule before and after; any event that would go from not allowed to allowed keeps its old grouping ([Apply](#apply), step 5). The notifier itself is not changed.

The rule becomes one pure module, `survng/app/event_store/scene_alert_policy.py`, used by the payload, the manager and the repair:

```python
def visible_decision(decision: dict, visible_ids: Collection[str]) -> dict: ...   # the filter of 2524 to 2531
def notifying_subjects(decision: dict) -> list[dict]: ...  # non-retrospective objects plus live_superseded_objects (manager 1925 to 1926)
def subjects_allow(subjects: list[dict], *, zone_enabled: Callable[[str], bool], fallback: bool) -> bool: ...  # manager 1927 to 1932, then the fallback value
def may_raise(before: list[dict], after: list[dict]) -> bool: ...
```

- `_scene_payload` calls `visible_decision`. `_scene_alert_enabled` keeps its camera, doorbell and motion branches (1907 to 1920) and its fallback computation (1933 to 1938), and calls `notifying_subjects` and `subjects_allow`. Its behaviour is unchanged, and its tests pass unchanged.
- `may_raise(before, after)` is true exactly when some camera configuration (zone switches, the motion setting, the doorbell and speech settings) makes `subjects_allow` false for `before` and true for `after`. The closed form: let `Zb` be the zones of the eligible subjects in `before`. Then `may_raise` holds when every eligible subject in `before` has at least one zone, and either `after` is empty while `before` is not, or some eligible subject in `after` has no zone or a zone outside `Zb`. Why: `before` is false only when every eligible subject of it has zones and all of them are switched off. Switching off exactly `Zb`, with the fallback on, is the setting most favourable to `after`. A test checks the closed form against every zone setting and fallback value on small cases. `[probe]`: 200,000 random pairs of subject lists (0 to 3 subjects, three zones, any eligibility) agreed with brute force over every zone setting and fallback value.
- Every configuration, not the current one, for two reasons: the store does not hold the camera configuration, and the configuration may change before the incident's next notifying change. This is stricter than the current configuration's answer, and drops at most a few more moves.
- The camera gate, "doorbell always" and the motion kind do not depend on grouping: the kind comes from establishment decisions (2295 to 2314), or from labels, which moves keep. `[inferred]` for the labels. A per-event comparison of subjects is therefore enough, and the incident answer is "any event".

Known, pre-existing, and not part of slices 2 and 3: a join can also change an entry's last observation, and so raise an event through the visible filter and the fallback. Joins do this today. It is recorded as a separate follow-up.

### Counters

These join the allowlisted entry `databases.scene_association`, as integers:

- In memory, from process start, updated after the apply commits:
  - `repair_applied`, `repair_moved_sightings`, `repair_new_subjects`, `repair_unplaced_sightings`;
  - `repair_guard_retries`, `repair_given_up`, `repair_pinned_decisions`, `repair_errors`;
  - `repair_dropped_events`: events frozen because they would raise;
  - `repair_capped_events`: events frozen by the three-round cap without a test;
  - `repair_rounds_max`: the most applications of a plan in one apply;
  - `repair_wait_expired`: jobs taken after the 20-minute maximum wait;
  - `refused_move_locked_attempts` (from slice 2).
- Gauges from the tables, refreshed by the worker at most once a minute, which survive restarts: `repair_jobs_queued`, `repair_jobs_given_up`, `repair_oldest_queued_seconds` (from `armed_at`), `alert_dirty_events`.

### Relink and Find similar

ReID relink (`_with_appearance_joins`, 597 to 681) is behind `entity_relink_enabled` and `entity_relink_joins_objects`, both off by default.

- It is decided on read from stored sightings. The repair never moves a tracked sighting, so tracking keys keep their owners and the `reid_relink` claims on tracklets are unchanged.
- First effect: relink lists a tracklet with the earlier track only while the tracklet subject's first stored sighting carries `reid_relink` (623 to 627). Rule 1 can place a non-tracked sighting up to 0.3 s before a track's first sample. That sighting then comes first, and the two are listed separately. Path 8 does the same today when it absorbs an earlier subject into a tracklet's subject. A slice 3 test with both flags on records this as a known limit.
- Second effect: relink refuses when the earlier object is seen after its track ended, beyond `RELINK_SAMPLE_SECONDS` beside its last box (654 to 657). Rule 2 can move a run sighting there, and the refusal is then right by the evidence.
- Relink skips `association_corrected` subjects, which means `association_locked` (2360). Slice 2 keeps the operator's locks as today.

#542 changes which sighting anchors Find similar (`_scene_payload`, about 2338 to 2372), on read. No effect on the design.

### Cost (slice 3)

- Trigger: one upsert per finishing `update_object_tracking` commit, and one primary-key update per projection that stores a non-tracked main sighting into an episode with a row. Under 1 ms.
- Compute, outside the lock: at most 150 ms for T08's size (1,680 sightings after tracking `[page data]`), at most 1 s for 20,000.
- Guard read inside the apply: about 4 ms at T08's size, 52 ms at 20,000 `[probe]`.
- Apply, with the guard, baseline refreshes, moves, alias rebuild, embedding remap, pin and notification check included:
  - T08's size (77 moves): under 250 ms with one application of the plan (the usual case). In the worst case, three test rounds and the final application, under 800 ms.
  - 20,000 sightings (re-review, finding 3): under 1 s with one application, under 3 s in the worst case. The guard re-read alone is 52 to 54 ms there `[probe]`; the baseline and after refreshes of large events are the rest, and are measured.
  - The events lock is held for the whole apply, so these are also its worst-case lock holds. Rounds and frozen events are counted and reported. Over budget, the design returns for review; there is no split into several transactions.
- Interpreter-lock contention, a pass condition (re-review, finding 4). Run T08-size `update_object_tracking` batches on one thread, with and without the worker computing a 20,000-sighting episode on another. Use paired rounds that interleave the two conditions, at least 5 rounds of at least 10 batches each. Judge the batch transaction durations pooled over the rounds:
  - the median may grow by at most 10 %;
  - the 95th percentile may grow by at most 20 %.
  - A single worst batch is reported but does not decide.
  - Over either limit, the design returns for review. The options are a lower duty cycle or computing in a separate process.

### Tests (slice 3)

`tests/test_scene_repair.py`, with pure and store tests, assigned to the pull-request scene group.

Pure tests: plan

- Rules 1 to 4 each alone, with each threshold just inside and just outside.
- Placement on tracks of two subjects stays. Locked subjects are neither source nor target.
- Rivals:
  - a detection from the track's own run with another key blocks;
  - a detection of another tracking run does not;
  - the event's own keyless box of the same object, which passes the place test, does not;
  - a neighbour of the sighting's own pass blocks.
- Detach target:
  - the only fitting subject is reused;
  - a live-only subject, or one of an unrelated label, is not a target;
  - two candidates give a new subject;
  - a keyless sighting gets its own;
  - detached sightings of one key from one subject share one new subject.
- V2 fixed point:
  - the reviewer's case, where dropping `x`'s move leaves `x` beside a sighting moving into its subject, ends with neither conflicting;
  - a follower conflicting with a live sighting of the target drops all of its source's followers;
  - a detach group conflicting with itself.
- Question 8: all main sightings to one target makes live (trusted and untrusted) and unnamed sightings follow. Main sightings to two targets, or one main sighting staying, leaves them.
- `finalize_plan` with frozen events drops exactly their sightings' moves and recomputes followers.
- Shuffled input gives the same plan. After applying a plan, the next plan is empty, with rivals present.
- `finalize_plan` is monotone: on random plans, adding a frozen event only removes moves.

Pure tests: alert policy

- `may_raise` matches brute force over zone settings and fallback values.
- `visible_decision` and `subjects_allow` match the old inline code on the existing manager and payload cases.

Store tests

- The slice 3 rows of the regression table in [Test plan](#test-plan), each failing before the slice.
- Path 8, repair, path 8, repair reaches a fixed point within two rounds. Also: a subject holding two tracking keys, a second tracking run with a new run id, and interrupted tracking.
- Trigger and drain:
  - eager tracking through its automatic job (question 17): a finished chunk is not repaired while later activity has extended the job; once the job is `complete`, about 45 s after activity stops, it is repaired once;
  - fallback, a store without a job store: a finished event arms and is repaired;
  - a scene job with a chunk queued is not repaired;
  - after its last chunk (`complete`), it is repaired once;
  - a lapsed demand job (`deferred`) is repaired, and repaired again after a resumed run ends;
  - stale states (re-review, finding 1):
    - a lapsed demand job still `queued` does not hold the repair back;
    - a crashed lapsed demand job still `running` with an expired lease does not;
    - a crashed automatic job (`running`, lease expired) does, until it is reclaimed and finishes;
  - a failing automatic job holds it back until 20 minutes after `armed_at`, then it is repaired and `repair_wait_expired` counts it; re-arming does not move `armed_at`;
  - the oldest-queued gauge reports the age from `armed_at`;
  - replay entry points do not arm, and `failed` does not;
  - a late sighting re-arms no sooner than 10 s after the last attempt; a queued job keeps its backoff.
- Guard:
  - tracking or live projection in another episode of the same incident does not fail it;
  - a new sighting in the episode, an incident merge or an operator split between compute and apply does, and counts an attempt;
  - 8 failures give up; the job survives a restart;
  - an exception rolls back, and the separate write counts the attempt.
- Pin:
  - (a) a live legacy decision superseded in its old subject stands alone after the move: it is marked, and the event still does not allow a notification;
  - (b) the review's case, a subject whose explicit decisions are all retrospective, with live legacy eligible decisions moving in and out: no explicit decision is marked, and one marking round settles it;
  - (c) stale baseline: an earlier projection dropped the event's state and changed its membership, and the pin marks nothing that the earlier write made notifying;
  - (d) lowering is accepted;
  - (e) the stored notifying set never becomes empty;
  - (f) no outbox row in demand or eager mode, and after the next notifying change (settle) an event that did not allow a notification before the repair still does not;
  - (g) the visible list empties after a move, because the entry's last observation becomes a hidden sighting: the event's moves are dropped, its grouping is kept, and the other events' moves stay;
  - (h) a notifying outcome hidden before becomes visible after: dropped the same way;
  - (i) a replay that relabels a pinned observation inserts a decision that is marked too.
- Rounds (re-review, finding 2):
  - an event that would raise is frozen, and another event's moves change through the follow rule, so that event is tested again;
  - a cascade that needs more than three rounds is cut: the events still in question are frozen untested, and the final plan raises nothing;
  - the plan is applied once when nothing raises;
  - counters are updated after commit only. A rolled-back round, or an apply that raises, counts no moves.
- After a repair: alert decisions name current subjects; the hidden set is recomputed on read; the I7 audit is zero; no dirty rows remain for affected events; the gauges count the job table by state.
- A subject spanning two episodes: only this episode's sightings are judged.
- Relink with both flags on: the first effect above, as a known limit.
- Plan tests for the new statements. The T08-size compute and apply are measured, and the interpreter-lock measurement is run.

Existing suites: those of slice 2, plus `test_scene_tracking_jobs.py`, `test_incident_analysis_demand.py`, and every path 8 test in `test_scene_associations.py`, which must pass unchanged after the geometry helpers move. The manager's notification tests must pass unchanged after the policy module is introduced. CI coverage: see [Test plan](#test-plan).

### Pass conditions (slice 3)

- In the regression cases, every non-tracked main sighting that is on tracks of exactly one unlocked subject is in that subject after the drain, unless its event was frozen by the notification check. Frozen events are counted.
- The I1 and I2 audits are zero for a non-tracked sighting against its own subject's tracks, outside frozen events.
- Sightings left on no track are counted and reported, not required to be zero.
- The I8 and I9 tests pass in both modes, including pin cases (a) to (i).
- Compute, guard and apply are within budget at T08's size and at 20,000 sightings, in the usual case and the worst case. The interpreter-lock measurement passes on the paired-round median and 95th percentile.
- Live test after the slice:
  - the mixed subjects of the listed classes are 0 on new incidents, apart from the stated limits;
  - wrong hides are still 0;
  - `repair_given_up`, `repair_dropped_events`, `repair_unplaced_sightings` and the job gauges are reported from `./survngctl status`.

### Rollback (slice 3)

A downgrade leaves the job table and `scene_regrouping_pins` unused. Retrospective marks stay, by design, and older builds read them as before. Under an older build a relabelling replay of a pinned observation is not marked again (finding 13's limit returns).

As built: an older build ignores both tables and starts no repair thread. Subjects the repair moved stay where it put them, and an older build's projection and path 8 treat them as any other grouping. Queued rows wait. After a later upgrade the drain takes them as usual, and a pending analysis chunk no longer holds back a row armed more than 20 minutes earlier. Rolling back the code alone is enough; no table needs dropping. To stop repairs without a downgrade there is no switch; the job table can be emptied with the service stopped, and the next finished tracking arms again.

### As built (slice 3)

Built on a5a5e0fe and committed as 8b50794f `[built]`; items 12 to 15 come after its code review and are uncommitted for review. Where the build differs from the sections above, or settles what they leave open:

1. New subjects in a plan are named `new:<id of their first proposed sighting>`, not `new:<n>`. The name is what `moves_e` compares across rounds, and an id stays the same when freezing removes an earlier group, where a number would shift and make an unchanged event look changed. New subjects are still created in the order of their first move.
2. V2 in `finalize_plan` is made monotone in two parts:
   - Static drops: a move whose sighting meets, at one instant, any sighting proposed into the same target (raw proposals and every potential follower, frozen events' sightings included, which is what keeps the plan monotone) is dropped before the loop, whether or not that other move survives. Judging only against surviving moves, as [Repair plan](#repair-plan) step 3 (b) reads, is not monotone: freezing an event can remove the move that caused a drop, and the dropped move would then come back.
   - The loop then drops moves that meet a staying original member of the target, and a follower conflict blocks every follower of its source; frozen events' followers are included in that check.
   - The pure tests check monotonicity on 60 random seeds and the fixed point and order independence on 40.
3. "On a track" requires the sighting's label to equal the track's, as path 8's subject test does (its subjects have one label). A sighting is placed only when every track it is on lies in one unlocked subject; a track whose samples lie in two subjects places nothing.
4. The path 8 geometry moved as specified, with two details. `single(observation_id, track_key, item, frame)` takes the frame as `(id, key, item)` triples, so path 8 passes its own frame and the repair its index. `alone` stays in path 8, because it asks about subjects. Path 8's tests pass unchanged.
5. Trigger placement. The arm runs in `_finish_evidence_commit` after the checkpoint and the second ingest of the `tracking_updated` branch. The late-sighting re-arm runs in `_scene_project` after the candidate loop and before the glimpse claims, for an inserted sighting that has no tracking key and whose clock class is main.
6. Drain:
   - The due job is read through the read-only polling connection, without the events lock, as the alert drain does (slice 2). The statement also returns whether a chunk still looked pending, so `repair_wait_expired` is counted when the job is taken, before the compute. A job taken past the wait and then failing the guard is counted again when it is taken again.
   - The store method `repair_pending_scene_subjects` writes the failure of an exception in its own transaction (`_scene_repair_failed`) and raises it again; the worker only logs it, at most once a minute. The reason code is `error`, or the code of a `SceneRepairError`: `refused` (the move primitive refused or moved fewer sightings), `unexpected_raise` (the untested application failed its check) and `pin_not_settled`.
   - After a job, the worker waits as long as the whole job took (snapshot, compute and apply), and at least its 1 s poll. The apply holds the events lock, so this halves the repair's share of both the interpreter lock and the events lock.
   - A failed attempt changes only a row that is still `queued`; a missing row is left missing. `repair_scene_subjects(episode_id)` also runs with no job row, for tests and tools.
7. Counters. `repair_applied` counts every job that ends `done`, an empty plan included. `repair_rounds_max` keeps the largest number of applications since start. The gauges are refreshed by the worker into memory and reported by `scene_association_counts()` beside the counters, so `databases.scene_association` carries all 13 counters (with `repair_too_large`, item 12), 4 gauges and 2 settings (item 13), allowlisted in `local_observability.py`.
8. Pins. "One `limit 1` read per projection" is one read per store: the store remembers that `scene_regrouping_pins` holds a row once it has seen one, or once its own repair has written one. Only the service's store writes pins.
9. Result dicts carry `compute_seconds` (snapshot and plan) and `apply_seconds` for measurement; the job row's `result` keeps the counts text of [Schema (slice 3)](#schema-slice-3) with `capped_events` added.
10. One alias rebuild per application. `_scene_move_sightings` gains `finish=True`; the repair passes `finish=False` for each target and then rebuilds the aliases of every moved key and remaps the embeddings of every source and target once. Both read only the final membership, so the result is the same as rebuilding after each target. Each rebuild reads the whole episode (`KEY_SUBJECTS_SQL` seeks `scene_observation_episode` and filters the key), which made the first build's apply 1.27 s at 20,000 sightings with 91 targets; see the cost below.
11. The guard compares the inputs themselves, kept in the snapshot as tuples, not a digest of them. Hashing the JSON text of 20,000 rows took about 100 ms inside the lock; an exact tuple comparison is cheaper and cannot collide.
12. Size cap (question 18). Before the snapshot, the drain counts the episode's sightings on its polling connection (`scene_observation_episode`). Above the cap the episode is not read or computed: the job becomes `done` with result `too_large`, and `repair_too_large` counts it. A later trigger re-arms it as usual and the count is taken again, so an episode is repaired once the cap is raised past it. The cap is `detector.tracking.scene_repair_max_sightings` (default 5,000, from 100 to 100,000; constant `REPAIR_MAX_SIGHTINGS`).
13. Off switch (question 18). `detector.tracking.scene_repair_enabled` (default on). The worker reads the tracking configuration on every poll, so both settings apply live: the configuration apply classifies them as `TRACKING_REPAIR_FIELDS`, reports `scene_repair` as hot-updated and restarts nothing. Turned off, the worker drains nothing; arming goes on, so turning it back on drains the queued jobs (those armed more than 20 minutes earlier no longer wait for a pending chunk). The status entry carries `repair_enabled` (1 or 0) and `repair_max_sightings`, the settings the worker last applied, and `repair_too_large`. The General settings page has a toggle beside the relink settings; the cap has no field.
14. Detach groups and same-instant partners (code review, finding 3, I8). A detached sighting that forms a same-instant pair with an earlier sighting of its group, or with an earlier detached sighting that chose the same existing subject, gets a new subject of its own. Before, the same-instant check dropped both, and a second run, with the subjects the first had changed, moved one of them: 10 of 12,000 random scenes needed a second run. With the change, 0 of 40,000 do, and order independence and monotonicity still hold on all of them. The test "a detach group conflicting with itself" now expects the later sighting in its own new subject.
15. Arming (code review, finding 4). A finished tracking state arms the job only when the stored state was not finished before, or the write carries different tracked sightings (a later chunk). A repeat of the same finished state no longer re-runs a full repair.

Cost `[measured]`, on the development host with other work running (load about 5), synthetic stores, medians of 5 runs at T08's size and 3 at 20,000. People walk back and forth in separate lanes of one camera, tracked at 5 fps in 30 s runs, with a two-sighting refinement burst every 3 s and a live sighting every 2 s; every fourth burst is put into the next person's subject by SQL. The worst case adds four chained events whose follow rule forces three test rounds, a cap freeze and a final application (`_scene_effective_subjects` forced after the real call). The script is not in the repository.

| | T08 size (1,665 sightings, 78 moves) | 20,000 (19,980 sightings, 878 moves, 91 targets) | Budget |
| --- | --- | --- | --- |
| Snapshot and plan, outside the lock | 29 ms (plan alone 19 ms) | 712 ms (plan alone 577 ms) | 150 ms; 1 s |
| Guard re-read inside the apply | 10 ms | 120 ms | about 4 ms; 52 ms (estimates, not limits) |
| Apply, usual (one application) | 39 ms | 330 ms (564 moves: 350 ms) | 250 ms; 1 s |
| Apply, worst (4 applications) | 67 ms | 1,135 ms | 800 ms; 3 s |

The apply is the events lock's hold. Before items 10 and 11 the 20,000 apply took 1,274 ms usual and 4,464 ms worst, over budget; the alias rebuild per target was 875 ms of it. The guard read is two to three times the probe's estimate; it is included in the apply figures.

Interpreter-lock contention `[measured]`, the pass condition of [Cost (slice 3)](#cost-slice-3): the slice 2 T08-size `update_object_tracking` batch (500 tracked sightings into 11 events), 6 paired rounds of 10 batches per condition, interleaved, with a second thread running the worker's duty cycle (snapshot and plan, then a wait of at least 1 s and at least as long):

| Background episode | Phase | Median without, with | 95th percentile without, with | Result |
| --- | --- | --- | --- | --- |
| 1,665 sightings | a compute starts with every batch | 439, 440 ms (+0.1 %) | 518, 510 ms (-1.4 %) | passes |
| 19,980 sightings | the worker runs freely through each block | 448, 497 ms (+11 %) | 515, 1,180 ms (+129 %) | fails both limits |
| 19,980 sightings | a compute starts with every batch | 440, 1,053 ms (+139 %) | 504, 1,206 ms (+139 %) | fails both limits |

A batch that overlaps a 20,000-sighting plan runs about 2.3 times slower: both threads are pure Python and share the interpreter lock. The duty cycle spaces the 0.6 to 0.8 s plans out but does not shorten them, so any batch that meets one is slowed. **The pass condition fails at 20,000 sightings.** As the cost section says, the design returns for review; the options it names are a lower duty cycle (which lowers how many batches meet a compute, not how much one is slowed) or computing in a separate process. This build does neither; the owner decides.

Correction from the code review: for one batch that meets a 20,000-sighting repair, the worst case is about +0.6 s from the interpreter lock while the plan is computed, plus up to 1.1 s waiting for the events lock while the worst-case apply runs. The free-running condition overstates how often this happens: the worker computes only when a job is queued, which is once per tracked episode and at most once every 10 s after late sightings, not continuously.

Decided (owner, 2026-12-19, question 18): deploy with a size cap and an off switch, and revisit a separate process only if large episodes show up. Episodes above `scene_repair_max_sightings` (5,000 by default) are not computed (item 12), and `scene_repair_enabled` turns the drain off (item 13). At the largest real incident's size (T08, about 1,700 sightings) the measured effect is +0.1 % on the median.

Replay `[measured]` of the page data of the build 7a22645 live test through this tree, with the slice 1a harness (arrival order reconstructed as there), then every repair job drained:

- Subjects holding two objects: 7 after tracking, 4 after the repair; sightings in the wrong subject: 16, then 6. Listed subjects 97, then 70 (the live pages after tracking listed 84).
- 189 sightings moved in 11 jobs (T08: 112, T09: 30 in two episodes), 0 new subjects, 0 dropped or capped events, 12 sightings on no track.
- No event's notifier answer could rise (`may_raise` false for every event before and after, under every configuration), no outbox row was written, and the I1 and I2 audits are 0 in every incident.
- Left mixed: T08's tracker identity switch (the documented limit; the refinement sighting of A at +184.04 still sits with 5 sightings of B), T09's two subjects with one stray sighting each (a refinement sighting of B; a live sighting of A), and T06's two-sighting subject, a tracked sample of B with a refinement sighting of C, which the repair leaves as it is.

Tests: `tests/test_scene_repair.py`, 198 tests, assigned to the pull-request scene group in `ci.yml`. Every case listed in [Tests (slice 3)](#tests-slice-3) has a test. Pin case (e) is asserted inside cases (a) and (d). The regression cases were shown to fail before the slice by running the file with `finalize_plan` patched to return an empty plan: 28 tests fail at 8b50794f (29 with the off-switch test), among them every regression row of the [Test plan](#test-plan) marked 3, the trigger, guard, pin, rounds and after-repair tests and the relink limit. `tests/test_scene_association_gate.py` changes only in its two exact counter dicts, which gain the repair counters, gauges and settings.

## Slice 3 blockers

Found by the code review of the cleared part `[review]`. All six are settled; revision 4 also answers the design review of revision 3.

1. The eligibility pin was not a fixed point after one pass. Marking decisions retrospective can leave a subject whose explicit decisions are all retrospective, and `LIVE_SUPERSEDED_SQL` (510 to 526) then surfaces its live legacy outcomes. Settled:
   - The pin repeats per affected event until nothing new appears. A new outcome never comes from an explicit decision, so only legacy decisions are marked, and the review's case cannot arise. One marking round settles it, and a probe on 3,000 random events agrees ([Eligibility pin](#eligibility-pin)).
   - The design review of revision 3 found that the pin guards the stored set, while the notifier decides on the visible set with a fallback. The notification check closes that, by dropping moves (question 15, [Notification check](#notification-check-question-15)).
2. The "before" set must be fresh. Settled: inside the apply's transaction, after the guard and before the first move, each affected event is refreshed with `_scene_refresh_alerts` (1746 to 1792) and the baselines are read from that ([Apply](#apply), step 4).
3. Nothing stored says a subject was created by a detach. Settled without provenance. The target is the single unlocked subject of the episode with no tracked sighting that holds at least one main sighting of `x`'s key with a kin label, whose main sightings all carry that key, and that passes `assignment_verdict` with `x`. Otherwise `x` goes to one new subject per key and source subject ([Detach target](#detach-target)).
4. Two trigger moments were described. Settled: one trigger, the transaction that stores a finished tracking state (`_finish_evidence_commit`, reason `tracking_updated`, `evidence.py` 153 to 162; its only caller is `store.py` 2803), plus re-arming by a late non-tracked main sighting. For a scene-analysis job, the drain waits until no chunk is pending, so the repair runs once after the last chunk (question 16, [Drain and its thread](#drain-and-its-thread)).
5. Giving up after 8 attempts could run out during a busy incident. Settled:
   - The guard compares the episode's own inputs, so activity in other episodes of the incident no longer fails it ([Guard](#guard)).
   - Waiting for a pending analysis job is not an attempt.
   - Any new trigger re-arms a done or given-up job, rate-limited to one attempt per 10 s.
6. Questions 5, 6 and 8 had to be answered first. Settled: the owner decided all three on 2026-12-19.

## Slice 4 design

Slice 4 takes path 8 out of the finishing transaction. Path 8 is not moved into the repair as a step of its own: its joins are already made by the repair's rules, and three small changes cover the cases where they differ. Line numbers are at 72b6c76c: `scenes.py` unless another file is named. The probes and measurements below ran on temporary stores and on a scratch copy of the tree with path 8 removed and the three changes made ("the scratch tree"); none of that code is in the repository.

### What moves

Path 8 is `_scene_absorb_explained_subjects` (1627 to 1770), called from `_scene_project` when the event's first stored tracking state is finished (2353 to 2357). Slice 4 removes the call. Nothing replaces it inside `_scene_project`.

Path 8's joins are made by rules the repair already applies to the same tracks since slice 3:

- rule 1 (place) for each main sighting that path 8 would have judged;
- rule 2 (follow) for a main sighting just off the track whose run is placed;
- the follow rule ([Live sightings follow](#live-sightings-follow-question-8)) for the live and unnamed sightings of a subject whose main sightings all move to one target. A subject path 8 would have joined then empties into the track's subject.

Probe `[probe]`: the nine suites that exercise path 8 (628 tests at 72b6c76c) were run three ways:

| Variant | Path 8 tests failing |
| --- | --- |
| As built | 0 |
| Path 8 patched out | 6: the five join tests of `test_scene_associations.py` (a finished track explains, only once tracking has finished, the tracking pass saw one object, live sightings go along, one car seen by two passes) and the gate test whose track subject holds a second track (its refusal counter) |
| Path 8 patched out, the repair drained after every tracking write | 2: `test_a_live_sighting_of_another_object_keeps_its_subject_out_of_the_track` and `test_finished_track_does_not_take_a_subject_that_is_off_another_of_its_tracks` |
| The scratch tree, drained the same way | 1: the gate test's refusal counter; its membership assertion passes |

In the third variant 33 tests of `test_scene_repair.py` also fail: they time the repair themselves, and the harness drains it inside the write. They are not path 8 tests.

Why not a subject-level join step in the job, before or after the per-sighting plan:

- Path 8's `alone` asks which subject a detection is in. The repair's rival test was rewritten to ask about place for that reason (review finding 5); a join step would bring the dependency on provisional grouping back into the plan, and I8 with it.
- A join spans events. The notification check freezes events one at a time and needs `finalize_plan` to be monotone; a join that must be dropped whole when any one of its events is frozen would remove moves of other events, and the per-event independence that lets the apply verify each event once would no longer hold.
- Two rule sets over the same tracks (path 8's union of keys and all-or-nothing, the repair's per key and per sighting) would answer differently for one sighting, and the result would depend on their order.
- The probe above shows that the per-sighting rules already reproduce four of path 8's five join tests without a join step.

Differences between path 8 and the repair, and what slice 4 does about each:

| | Path 8 | Repair | Slice 4 |
| --- | --- | --- | --- |
| (a) Unit | A whole subject joins or nothing does | Per sighting | Per sighting. Already live since slice 3: the repair moves the two on-track sightings of a subject that path 8 refused because its third was beyond the track's end, in the existing test and with path 8 present `[probe]` |
| (b) Track | Every tracked sighting of the subject, across keys and events, interpolated across a gap between two keys | One tracking key | Per key, accepted. A sighting in a gap between two keys of one subject, more than 0.3 s from both ends, is not placed by rule 1; rule 2 places it when another sighting of its run is placed. Probe: two keys of one subject 1.3 s apart and a two-sighting refinement subject 0.4 s from the nearer end each: path 8 joins it, slice 4 leaves 2 subjects; with the second key starting 0.1 s after the refinement, both join `[probe]`. No effect on the page-data replay. A bridge across the gap would use a link between two tracks as positional evidence, which the repair does not do anywhere else |
| (c) Rivals | `alone`, by subject | By place (slice 3, review finding 5) | The repair's |
| (d) Live sightings | Each must be near the track within 1 s (`_live_near`), so untrusted ones never go along | Follow with no test (question 8) | Change 2 below, question 19 |
| (e) Targets | Subjects with tracked sightings of the finishing event | Every finished event's tracks in the episode | The repair's (a superset) |
| (f) Join semantics | `_scene_join_subjects`: V1 to V3, classifier marks united | Moves; marks stay with the emptied source | Change 1 (V3's protection) and change 3 (marks) below |
| (g) Replays | Runs on every projection of a finished event | Not armed by replays; its result survives them (demoted keys, slice 3 test) | The repair's |

The three changes to the repair:

1. Rule 1 refuses a target that holds a track the sighting is off. A sighting on tracks of exactly one unlocked subject `T`, other than its own subject, is placed only if it is off no track of `T` ([The repair rule](#the-repair-rule), "off"). Rule 2 has this condition already; rule 1 lacked it. Path 8 got the same protection from J's V3, which is what the gate test asserts: a track subject that also holds a second track, elsewhere at that instant, does not take the sighting. Without the change the repair moves it there and the subject's I2 audit reports a non-tracked sighting off its own subject's track, which slice 3's pass condition excludes; it needs a subject holding two tracks that disagree (a wrong link between tracks, a stated limit). The sighting then stays, or is detached if it is off its own subject's track. A sighting already in `T` stays in `T` as before; the condition applies only to a move.
2. The follow rule keeps path 8's live test where geometry allows one (question 19, recommended (b)). A follower (live or unnamed) whose payload does not say `frame_geometry_trusted: false` goes along only if some sample of one of the target's tracks, on its camera within 1 s, passes `_live_near` with it; otherwise it stays in its source subject. Untrusted followers go along with no test, as question 8 decided. The test reads only tracks and their subjects, so it keeps I8 and monotonicity. `_live_near` (576 to 594) moves to `scene_association.py` as `live_near`, and hiding (`_without_covered_live_subjects`, 597 to 643) calls it from there. This is what makes `test_a_live_sighting_of_another_object_keeps_its_subject_out_of_the_track` pass: the far live box stays as a live-only subject, and the subject's two refinement sightings join the track, where path 8 left all three out.
3. A source subject that the plan empties into one existing subject hands its classifier ignore marks to that subject, through `_scene_unite_classifier_marks` (1332 to 1346), as a join does (question 9). It runs in `_scene_apply_repair_plan` after the moves, inside the round's savepoint, so a rolled-back round takes it back too. A detach never empties a subject, because tracked sightings stay. No subject row is deleted; J does not delete one either.

No raise. Every move the repair makes for path 8's cases goes through the same rounds, pin and notification check as slice 3's moves. A subject whose absorption would let one of its events notify keeps that event's sightings (question 15); its other events' sightings still move. Today path 8's joins can raise through the notifier's fallback (pre-existing, recorded with question 15); slice 4 removes that for these joins. A test applies the freeze to an absorption ([Tests (slice 4)](#tests-slice-4)).

I8 `[probe]`. The changes read only the stored sightings, the tracks and the subject of each track. The reviewer's pure probe of slice 3, run on the scratch tree for 40,000 random scenes: 0 idempotence failures, 0 order failures, 0 monotonicity failures, with 198,930 moves (206,187 at 72b6c76c; the difference is changes 1 and 2).

Replay `[measured]`. The page data of the build 7a22645 test, through the slice 1a harness, then every repair job drained:

| Tree | Listed after tracking (before the repair) | Listed after the repair | Mixed subjects after the repair | Sightings in the wrong subject | Moved |
| --- | --- | --- | --- | --- | --- |
| 72b6c76c (path 8 and the repair) | 97 | 70 | 4 | 6 | 189 |
| Path 8 patched out | 124 | 70 | 4 | 6 | 264 |
| The scratch tree | 124 | 70 | 4 | 6 | 264 |

In every variant no event's notifier answer could rise, no outbox row was written, the I1 and I2 audits are 0, and nothing is dropped or capped. The end state is the same in every run (T01 to T10); the repair now makes 75 more moves, which are path 8's joins.

### When it runs, and what depended on path 8

Path 8 ran in every finishing transaction and in every replay of a finished event. Its joins now appear when the repair runs ([Trigger](#trigger), questions 16 and 17):

| Mode | Path 8 today | Slice 4 |
| --- | --- | --- |
| Eager (an automatic scene-analysis job) | At each chunk's finishing write | After the job ends, about 45 s after activity stops, plus the 1 s poll |
| Demand | At each chunk's finishing write | After the last chunk |
| No job store (tests, tools) | At the finishing write | After the finishing write, at the next poll |
| Replay of a finished event | Every time | Never |

What the user sees meanwhile: duplicates that path 8 used to join stay listed until the repair. In the replay, the ten incidents list 124 subjects after tracking instead of 97 (+28 %; T08 63 instead of 50, T05 14 instead of 10, T01 7 instead of 4). After the repair both list 70. For eager incidents that is the whole incident plus about 45 s; on demand, the length of the requested analysis.

What read path 8's result before the job ended, `[code]` unless marked:

| Reader | Depends on path 8 having run? | What replaces it |
| --- | --- | --- |
| Hiding (`covered_live_subjects`) | No. Computed on read; a live-only subject was never a path 8 candidate (it needs a main sighting), and a covering subject need not be unique (597 to 643) | Nothing needed |
| Alert decisions and eligibility | No. A duplicate holds the same outcomes as the subject it would join, so an event allows the same notification. The repair refreshes its events at commit (slice 3) | Nothing needed |
| Notification roster | Yes. Notifications carry the whole roster (`_build_scene_notification_payload`, 2508 to 2520). After a finishing write the eager notification is built before the repair, so it lists the duplicates; the repair moves the revision without notifying, so the published roster keeps them until the incident's next notifying change | Question 22 |
| Identity connection (path 10) | Yes. `update_scene_identities` (3546) connects incidents only when each event has exactly one person subject (`person_interval`, 3566 to 3572). Eager tracking records identities after its finishing write (`manager.publish_event`, 2294 to 2302, then `_refresh_incident_notification`, 2173 to 2186), while path 8's joins are in place. After slice 4 a duplicate person subject at that moment blocks the connection, and nothing records identities after the repair | Question 21 |
| Glimpse claims (path 6), settle (path 7) | No. Both run before path 8 in the same projection (2346 to 2352) | Nothing needed |
| Relink | No. Decided on read; its first known effect is the same for rule 1 as for path 8 ([Relink and Find similar](#relink-and-find-similar)) | Nothing needed |
| Continuation of later batches (path 4) | Partly. Until the repair, a later sighting can continue the duplicate instead of the track's subject, or find two subjects on one path and start a third (`test_two_subjects_on_one_path_stay_ambiguous`). The replay ends in the same state, but its tracking arrives after the refinement, as on demand; eager order, where refinement of later events arrives after earlier events finish tracking, is not exercised | The repair places what tracks explain; a risk is recorded |
| Establishment, zone admission, demand notifications | No. Establishment reads activity decisions; demand jobs publish no external notification (`publish_event`, 2196 to 2208) | Nothing needed |

### Off switch and size cap

With path 8 gone, an episode the repair does not compute gets neither path 8's joins nor the repair's moves. That is every episode while `scene_repair_enabled` is off, and an episode above `scene_repair_max_sightings` (`too_large`). In the replay, no regrouping at all lists 124 subjects, path 8 alone 97, the repair 70. Question 20 decides whether path 8 comes back in those cases; recommended: only when the switch is off.

If the owner chooses a fallback, path 8's code stays and runs in `_scene_project` as today when the store's `_scene_repair_enabled` is false (the worker sets it on every poll through `configure_scene_repair`; the store's default is on). For the size cap the projection would count the episode's sightings on `scene_observation_episode` in each finishing transaction, which is the reason the recommendation leaves the cap out: over the cap is where the episode is largest and path 8 costs most. Turning the switch back on drains the queued jobs over path 8's result, the combination slice 3 already tests ("path 8, repair, path 8, repair").

How large real episodes get: an episode ends 900 s after it starts (`MAX_SCENE_EPISODE_SECONDS`, 81). At the default 2 fps, two people tracked for the whole 900 s make about 4,300 sightings (the synthetic below: 4,320), under the cap of 5,000; three people would pass it. Adaptive sampling (0.75 fps for still subjects) makes real episodes smaller `[inferred]`. `repair_too_large` in the live status of the slice 3 deployment says how often it happens.

### Cost (slice 4)

Path 8's share of the finishing transaction `[measured]`, on the development host with the live service and other work running. Time inside `_scene_absorb_explained_subjects`, timed by wrapping it, against the whole `update_object_tracking` call; the same scenario with path 8 patched out for the transaction without it. Synthetic sightings on camera-01.

| Scenario | Finishing transaction, path 8 on | Inside path 8 | Path 8 patched out |
| --- | --- | --- | --- |
| T08-size batch (the slice 2 batch: 500 tracked sightings into 11 events, 45 subjects before), 5 runs | median 412 ms (410 to 467) | 6 ms (5 to 6) | median 428 ms (413 to 469): inside the spread |
| Long indoor, 20 events: two people in a room for 300 s, one event every 15 s with two refinement bursts and two live sightings per person, then that event's own 15 s of tracking at 2 fps in one finishing write; 1,440 sightings | median 83 ms | 14 ms; 24 ms in the worst transaction (94 ms) | 67 ms |
| Long indoor, 60 events (900 s, one episode of 4,320 sightings); last 6 finishing transactions | median 147 ms (129 to 166) | 50 ms (41 to 62) | median 98 ms (82 to 138) |
| Long indoor, 120 events (two 900 s episodes); last 12 | median 201 ms (182 to 215) | 51 ms (43 to 71) | median 128 ms (102 to 161) |

Path 8 reads every tracked sighting of each tracked subject of the event in every finishing transaction, so in a long incident where one subject holds the tracks of many events its cost grows with the episode, up to the 900 s episode limit: about a third of the finishing transaction there. At T08's size it is about 1.5 %.

What the repair adds `[measured]`, with slice 3's cost script (people in lanes, tracked at 5 fps, a two-sighting burst every 3 s, every fourth burst put in the next person's subject), whose build stores tracking through `update_object_tracking`, so path 8 joins during the build on 72b6c76c and not on the scratch tree:

| | 72b6c76c | The scratch tree | Budget |
| --- | --- | --- | --- |
| T08 size (1,665 sightings), moves | 78 | 160 | |
| Plan alone; snapshot and plan | 20 ms; 29 ms | 22 ms; 30 ms | 150 ms |
| Guard; apply (usual) | 9 ms; 41 ms | 9 ms; 48 ms | 250 ms |
| 20,000 sightings (19,980), moves, one run | 878 | 1,956 | |
| Snapshot and plan | 736 ms | 835 ms | 1 s |
| Apply (usual) | 360 ms | 418 ms | 1 s |

The 20,000 case is above the default size cap and does not run in production unless the cap is raised. At T08's size the compute added to the interpreter-lock measurement is about 1 ms, so slice 3's +0.1 % stands `[inferred]`.

Budgets:

- The long indoor synthetic (60 events): the median finishing transaction falls by at least 25 %. Measured on the scratch tree: 33 %.
- The T08-size batch is not slower than at 72b6c76c, within the spread of 5 runs.
- The repair keeps slice 3's budgets with path 8's joins included: at T08's size compute at most 150 ms, apply under 250 ms usual and 800 ms worst; at 20,000, 1 s and 1 s (3 s worst).
- Question 21's identity recording runs outside the events lock and outside the repair's transaction.

Live measurement. `./survngctl status`, `databases.subsecond_transactions` (transactions of 250 ms or more) and `databases.slow_transactions` (1 s or more), the site whose name ends in `update_object_tracking` (today `survng/app/event_store/store.py:2722 update_object_tracking`). Fields: `count`, `total_ms`, `max_ms`, `last_ms`, `last_at_epoch_seconds`, `last_write_lock_ms`, `last_scene_project_ms`, `max_scene_project_ms`. Path 8 ran inside the scene projection, so `last_scene_project_ms` is the part it was in.

- Incidents: long indoor incidents, at least 10 minutes with people present on one of the indoor cameras, eager mode, with no other camera tracking at the same time where possible. The indoor cameras are switched by the home automation host; check the journal for those switches before reading a gap as a fault.
- Method: poll the status every 5 s for the incident's span. Each new `last_at_epoch_seconds` is one transaction of 250 ms or more: record `last_ms`, `last_write_lock_ms` and `last_scene_project_ms`, and the deltas of `count` and `total_ms` over the incident. A transaction under 250 ms is not recorded; an incident with none counts as all under 250 ms.
- Baseline: the same measure on 72b6c76c for comparable incidents (same camera, similar duration and number of people), taken before slice 4 is deployed. The slice 3 deployment can collect it now.
- Pass: the worst recorded `update_object_tracking` transaction of each long indoor incident is lower than the baseline's for comparable incidents, and the count of recorded ones does not rise. The repair's own apply appears under the site of `_scene_repair_apply` when it reaches 250 ms; it must stay under its budget. Report `repair_too_large` and `repair_moved_sightings` with it.

### Tests (slice 4)

Every existing path 8 test runs against the new entry point: tracking finishes, then the repair is drained (a test helper, `finish_and_repair`, that calls `update_object_tracking` and then `repair_pending_scene_subjects` until it returns `None`, with `now` past the re-arm interval). With a fallback chosen in question 20, each also runs with the switch off, against path 8.

`tests/test_scene_associations.py`:

| Test | Entry point and expectation |
| --- | --- |
| `test_subjects_a_finished_track_explains_join_it` | Through the repair: 1 subject, unchanged |
| `test_explained_subjects_join_only_once_tracking_has_finished` | Through the repair: 2 subjects after the active write, 1 after the finished write and the drain, unchanged |
| `test_two_objects_the_tracking_pass_saw_apart_are_not_joined` | Unchanged (rival by place) |
| `test_the_same_sightings_join_when_the_tracking_pass_saw_one_object` | Through the repair: 1 subject, unchanged |
| `test_a_subject_seen_beyond_the_track_is_not_joined` | Passes unchanged (2 subjects); also asserts what slice 3 already does: the two on-track sightings join the track's subject and the third stays |
| `test_a_subject_off_the_track_is_not_joined` | Unchanged |
| `test_a_live_only_subject_the_main_recording_covers_is_left_out_of_the_list`, `..._does_not_cover_stays_listed`, `test_a_live_only_person_elsewhere_in_the_frame_stays_listed`, `test_notifications_carry_no_covered_live_subjects` | Unchanged (hiding, now through `live_near`) |
| `test_live_sightings_go_along_with_a_subject_the_track_explains` | Through the repair: unchanged |
| `test_an_operator_correction_is_never_undone_by_a_finished_track` | Unchanged |
| `test_two_people_refinement_saw_side_by_side_are_never_joined_by_a_track` (3 offsets), `test_a_person_refinement_left_unnamed_beside_another_is_never_joined` (2) | Unchanged |
| `test_a_truck_beside_a_car_track_is_another_object` | Unchanged |
| `test_one_car_two_passes_reported_in_the_same_frames_still_joins_the_track` | Through the repair: 1 subject, unchanged |
| `test_a_second_person_the_tracking_pass_saw_but_had_not_tracked_stays_separate` (2 sources) | Unchanged |
| `test_a_live_sighting_of_another_object_keeps_its_subject_out_of_the_track` | Under question 19 (b): passes, 2 subjects, and asserts that the far live sighting is the one left out. Under (a): changed assertion, 1 subject |

`tests/test_scene_association_gate.py`, `test_finished_track_does_not_take_a_subject_that_is_off_another_of_its_tracks`: the membership assertion (`[1, 11]`) passes unchanged with change 1. Changed assertion: `refused_off_track_pairs` no longer counts it, because no join is attempted; the test asserts instead that the repair moved nothing (`repair_moved_sightings == 0`) and `joined == 0`.

`tests/test_scene_repair.py`, changed:

- `test_path_eight_and_the_repair_reach_a_fixed_point_within_two_rounds` becomes "the repair and replay reach a fixed point", same cases (two keys, a second run, interrupted).
- Under question 19 (b): `test_live_sightings_follow_when_every_main_sighting_goes_to_one_target` and `test_freezing_drops_exactly_the_events_moves_and_recomputes_followers` place their trusted live and unnamed sightings 30 px off the track; they gain a trusted follower near the track that goes along, and the far ones stay. These are the only two existing repair tests the scratch tree fails `[probe]`.

New, pure:

- Rule 1 and a target's other track: a sighting on one track of `T` and off a second track of `T` stays (and is detached if off its own subject's track); without the second track it is placed. The same with the sighting already in `T`: no move.
- Follow rule (question 19 (b)): a trusted live follower near a sample of the target's track within 1 s goes along; one 1.02 s away, or beside it but not overlapping (a person), stays; a vehicle within one box width goes along; an untrusted one goes along with no test; an unnamed one is judged like a trusted one.
- The two-key subject: two keys of one subject 1.3 s apart; a sighting 0.4 s from the nearer end is not placed (the stated limit); one within 0.3 s of an end is; a run member placed brings the other along by rule 2.
- Monotonicity and order independence on random scenes that include subjects holding two disagreeing tracks and trusted live followers (the reviewer's probe, kept as a test with a fixed seed range).

New, through the store:

- Whole-subject absorption: a refinement-only subject whose main sightings are all on a track empties into the track's subject; its live followers go with it; its operator ignore mark for a classifier is united into the target, except where the target has a tag for that classifier.
- No raise applied to an absorption: an absorption that would empty its event's visible notifying list (pin case (g)) is dropped for that event and kept for the subject's other event; no outbox row; `repair_dropped_events` counts it.
- Timing: in eager mode, after a chunk's finishing write and before the job ends, the duplicate is still listed and the notification roster lists it; after the job ends and the repair runs, it is gone and no outbox row was written. On demand, the same after the last chunk.
- Replay of a finished event does not join anything and does not arm the repair (path 8 ran there before).
- Switch and cap (question 20): with the switch off, no repair runs and (if a fallback is chosen) path 8 joins in the finishing write as today; an episode over the cap ends `too_large` and keeps its provisional grouping, with no path 8.
- Identity recording (question 21, if (b)): two cameras' events with one accepted identity each, one event holding a duplicate person subject at its finishing write: no connection after the write; after the repair the event is queued, recorded again and the incidents connect.
- Cost plan tests for any new statement (question 21's selection of events with stored identities).

Measured with the slice: the cost tables above, on the built tree; the replay; the pure probe.

### Pass conditions (slice 4)

- Every existing path 8 test passes against the new entry point, with only the changed assertions listed above.
- The pure I8 tests pass with changes 1 and 2, including the new random scenes.
- The page-data replay ends with 70 listed subjects, 4 mixed and 6 sightings in the wrong subject, no rise, no outbox row, audits 0, as at 72b6c76c.
- Cost: the budgets above.
- Live test after the slice: the live measurement above passes; the slice 3 live counts (mixed subjects of the listed classes, wrong hides) are no worse than on 72b6c76c; `repair_too_large`, `repair_dropped_events` and `repair_unplaced_sightings` are reported.

### Rollback and CI (slice 4)

Rollback: no schema change. An older build runs path 8 again in finishing transactions and replays, over whatever the repair left; the repair's moves stay, and an older slice 3 build's repair treats them as any grouping. Classifier marks united by change 3 stay with the target, as after a join. Rolling back the code is enough. Without a downgrade, question 20 decides what the off switch gives.

CI: as for slices 2 and 3. `test_scene_associations.py`, which holds path 8's tests, and `test_demand_tracking_notifications.py` and `test_scene_tracking_jobs.py` stay nightly only (`tests/ci-nightly-only.txt`); the pull request runs them by hand through `scripts/run-tests.sh` and states the command and the result in its description, and review does not start without that. `tests/test_scene_repair.py` and `tests/test_scene_association_gate.py` run on every pull request, so the new pure and store tests go there, including a copy of the path 8 join cases through the repair, so that path 8's cases run on pull requests from this slice on.

## Limits

These stay after all slices unless a later decision changes them.

- A wrong link between two tracks in one subject is never repaired. The audit keeps reporting it.
- A lasting identity swap between two tracks splits a correct refinement subject (see [How far a tracker switch spreads](#how-far-a-tracker-switch-spreads)).
- A sighting on tracks of two subjects is not placed. If it is off its own subject's track it is detached; otherwise it stays.
- A sighting on no track whose run has no placed member stays in its provisional subject (T06 S4 at +5.49 s).
- Two non-tracked main sightings of one subject that conflict at one instant, where neither is on a track, are reported by the audit and not repaired.
- Between the cleared part of slice 1a and slice 3, V2 and V3 block some correct merges of a subject that already holds a wrong sighting (question 7, accepted).
- Embeddings without an observation id cannot follow a sighting-level move.
- A demoted key name stays demoted for later sightings of that name in the episode.
- A subject that spans two episodes of one incident is repaired per episode; its sightings in the other episode are not judged against these tracks.
- A chain of untrusted live sightings that a main sighting took through the live-first fallback stays with that subject, and follows it in a repair (question 13, accepted).
- With ReID relink on, a sighting the repair places just before a tracklet's first sample ends that tracklet's relink ([Relink and Find similar](#relink-and-find-similar)).
- A repair job that gives up leaves the incident's provisional grouping until a new trigger re-arms it.
- An event whose regrouping would let it notify keeps its provisional grouping (question 15); its mixed subjects stay. The audit and `repair_dropped_events` report them.
- A paused demand job (`deferred`) is repaired; if a viewer resumes it, the repair runs again after its last chunk, and marks from the first run stay.
- A later live decision with a pinned outcome on another sighting of the regrouped subject is new evidence and can notify.
- A regrouping pin outlives a later operator correction (re-review, finding 6). Marks are permanent (question 5), and `scene_regrouping_pins` marks a relabelled decision of the same observation too. Take an operator who later separates a pinned sighting into its own subject. Question 12 (a) would let that separate raise the event's eligibility, but the pinned outcome stays retrospective, so this separate cannot raise it. Other outcomes the separate surfaces can still raise, as question 12 (a) allows.
- A repair job whose analysis job keeps looking pending is taken after 20 minutes. If the analysis job was in fact still working, the repair runs again after its next finished chunk; marks from the first run stay.
- From slice 4, duplicates that path 8 joined in each finishing transaction stay listed until the repair runs: in eager mode until about 45 s after activity stops, on demand until the last chunk. The notification roster published before the repair keeps them (question 22).
- From slice 4, a sighting in a gap between two tracking keys of one subject, more than 0.3 s from both ends and with no placed member in its run, is not placed. Path 8 joined such a subject when all its sightings fitted ([Slice 4 design](#what-moves), difference (b)).
- From slice 4, an episode the repair does not compute (switch off, or over the size cap) gets no regrouping after tracking, unless question 20 brings path 8 back for it.

## Test plan

Unit tests with synthetic fixtures. `tests/test_scene_association_gate.py` exists from the cleared part of slice 1a; `tests/test_scene_subject_moves.py` comes with slice 2 and `tests/test_scene_repair.py` with slice 3. The full lists for those two slices are in [Tests (slice 2)](#tests-slice-2) and [Tests (slice 3)](#tests-slice-3); the table below keeps the regression cases by failure class.

- Each veto alone, with the pair just inside and just outside its threshold.
- The clock rule: a live and a main sighting at one timestamp never veto; two live sightings and two main sightings do; an unnamed sighting is compared with both.
- V3: bracketed within reach, beyond reach, the vehicle reach taken from the track's label, a sample in the same frame, a track with one sample, another camera.
- The join reads each subject only where the two time spans meet: the verdict on what it reads equals the verdict on all sightings, with the bracketing samples on the window's edges and with a subject on two cameras.
- Refused pairs are counted once per reason until the bounded set starts again.
- `audit_subjects` reports I1 and I2 violations on hand-built subjects, skips locked subjects, and counts inexact timestamps separately.
- Held and later: V4; operator authority passes where automatic authority is refused; `repair_plan` rules 1 to 4, ambiguous placement, locked subjects neither source nor target, live sightings follow or stay; a second run is empty with rivals present; shuffled input order gives the same plan.

Regression tests through the store, one per failure class, each shown to fail before its slice:

| Case | Reproduces | Slice |
| --- | --- | --- |
| A live box and a main box of one moving car at the same timestamp, apart by the clock difference; their subjects may still join. | T05 S2 and S1 | 1a cleared |
| A subject with a refinement sighting between two samples of another subject's track, away from the track's box there; the two are not joined. | T08 S1, T09 S2 (the join side) | 1a cleared |
| A track that switches person after a gap, with each person's own track beside it. Asserts the bound: no join with either person's subject. | T08 wrong merge | 1a cleared (documents the limit) |
| Locked and relabelled subjects are untouched by every automatic join. | I5 | 1a cleared, 3 |
| A finished track's subject also holds a second track that was elsewhere; a subject the first track explains is not joined (V3 reached through path 8). | Review of the cleared part | 1a cleared |
| A person tracked on the main recording, and a keyless live sighting with untrusted geometry elsewhere at the same stamp, where the person stood just before and after: 2 subjects. | Open question 11 | 1a cleared; passes after the held part, also when the person's subject holds untrusted live sightings of its own there |
| A refinement key jumps to another place; a track of the first object follows. The subject must not hold two boxes at one instant. | T08 S1, T09 S2 | 1a held for a refinement sighting arriving second (added, in a tracked frame and between two), 3 for a tracked sighting arriving second |
| Live sighting first, then refinement, on a camera with untrusted geometry: subject count. | Review finding 1 | 1a held (added) |
| An untrusted live sighting is not the place a demand track begins from (38.5 s), nor the place a subject is extended from by path, and it never makes a subject somewhere else. A vetoed candidate leaves the continuation to the other. | V4, path 4 veto order | 1a held (added) |
| A lone live sighting at a doorway, and a demand-tracked person who entered there 38 s earlier. Trusted and untrusted variants. | T09 wrong merge | 1b |
| A stationary subject tracked on demand, in one large batch and in small batches: subject count. | Review finding 4 | 1b |
| One refinement key spans two cars seconds apart; each car then gets a track. Each car's sightings end on its own subject, and replay keeps them there. | T05 S4, T06 S4 | 3 |
| Two refinement keys swap boxes in two frames; both people are tracked. | T08 S1 and S12 | 3 |
| A key's jump brings another person's place into a subject and that person's next key continues it. | T09 S2 | 3 |
| Path 8, repair, path 8, repair: fixed point within two rounds. A second tracking run with a new run id. Interrupted tracking. | I8 | 3 |
| A writer between compute and apply: a new sighting in the episode, an incident merge, an operator split. The apply does nothing and the job is retried. | Guard | 3 |
| A move that would empty an event's visible notifying list, or bring a hidden notifying outcome into view: that event keeps its grouping, the others are repaired. | Question 15 | 3 |
| The job survives a restart; a job that always fails gives up after 8 attempts and is counted; an analysis job with a chunk pending (running with an unexpired lease, or claimable) defers without counting, up to the 20-minute maximum wait; a new trigger re-arms a given-up job; activity in another episode of the incident does not fail the guard. | Trigger, blocker 5, question 16 | 3 |
| After a repair: alert decisions of every event name current subjects; no outbox row in demand or eager mode; an event that did not allow a notification does not allow one after the repair or after the next notifying change; the hidden set is recomputed. The review's case (all explicit decisions retrospective) settles in one marking round without marking an explicit decision; a stale baseline is rebuilt. | I7, I9, blockers 1 and 2 | 3 |
| A refinement key separated without a lock stays separated through every replay entry point. | Demoted keys | 2 |
| An automatic join queues the other events it touches; the drain rebuilds them, moves the revision once and writes no outbox row. | I7 | 2 |
| A subject spanning two episodes. | Limits | 3 |
| Every path 8 join case through the repair: a finished track explains a subject; only once tracking has finished; one car seen by two passes; live sightings go along. | Path 8 removed | 4 |
| A track's subject also holds a second track that was elsewhere: a sighting on the first is not moved into it (rule 1's target check). | Gate test, I2 | 4 |
| A trusted live sighting far from the track stays out when its subject's main sightings join the track; an untrusted one follows. | Question 19 | 4 |
| An operator's classifier ignore mark on a subject the repair empties survives in its target. | Question 9 | 4 |
| An absorption that would let its event notify is dropped for that event; no outbox row. | I9, question 15 | 4 |
| Two keys of one subject with a gap: a sighting deep in the gap is not placed; near an end it is. | Limits | 4 |
| Eager and demand timing: the duplicate is listed until the job ends, then repaired once; replay joins nothing. | Timing | 4 |
| An identity connection that needed one person subject per event is made after the repair. | Question 21 | 4, if (b) |

Existing suites to run with every slice: `tests/test_scene_associations.py`, `tests/test_scene_incidents.py`, `tests/test_scene_alert_decisions.py`, `tests/test_demand_tracking_notifications.py`, `tests/test_scene_write_plans.py`, `tests/test_object_classes_store.py`, and `scripts/verify-architecture.sh static`; slices 2 and 3 add the suites named in their designs.

CI coverage (review finding 11; slice 4 in [Rollback and CI (slice 4)](#rollback-and-ci-slice-4)). These suites that slices 2 and 3 depend on are listed in `tests/ci-nightly-only.txt` and do not run on pull requests: `test_scene_associations.py` (path 8 among others), `test_scene_alert_decisions.py`, `test_scene_appearance_backfill.py`, `test_scene_tracking_jobs.py`, `test_evidence_projection.py`, `test_demand_tracking_notifications.py` and `test_incident_analysis_demand.py`. Each slice's pull request runs them by hand through `scripts/run-tests.sh` and states the command and the result in its description; review does not start without that. Moving tests between CI groups is left alone: it changes the CI assignment for every other change. The new files, `tests/test_scene_subject_moves.py` and `tests/test_scene_repair.py`, are fast and are assigned to the pull-request scene group, so the new behaviour, including the path 8 fixed-point cases, runs on every pull request.

Cost checks: a plan test for each new statement; the T08-size batch for each slice's budget. Slice 4 adds the long indoor synthetic episode ([Cost (slice 4)](#cost-slice-4)).

Live validation after slices 1, 3 and 4 repeats the method of the build test on new incidents: wrong merges, subjects holding two objects, wrong hides, subject counts before and after tracking, the refusal counts and the lock figures from `./survngctl status`.

## Risks

- False vetoes add duplicates. The 0.3 threshold of V3 has one correct sighting at 0.34 in the test data, so the margin is thin. The counters and the next live test decide whether it holds.
- The clock rule removes a comparison that was invalid but sometimes protective (open question 11). If a path proposes a join between a person's subject and another person's untrusted live-only sighting, the join check no longer refuses it. No path at this commit proposes it in the 12 scenarios the code review ran `[review]`. With the held part, path 4 keeps comparing an untrusted live sighting with main sightings in its frame, and a main sighting stamped in the frame is in any case the nearest place there.
- Held part: when an untrusted live sighting arrives first and a track's first sample comes within 2 s at its place, the two are joined, as option (a) of question 1 accepts; the track then follows its alias. A wrong attachment of this kind remains possible.
- The repair replay omitted the neighbour and rival tests. The implemented rule keeps them and will move fewer sightings than 173.
- Tracks are the anchors. A wrong track makes wrong moves that look justified. The effect is bounded as described, not removed.
- The eligibility pin still rests on a reading of `_scene_alert_enabled`, `_scene_refresh_alerts` and `LIVE_SUPERSEDED_SQL`, not on a test. Its two gaps (blockers 1 and 2) are closed in the design. The one-round bound is an argument checked by a random probe on the real alert SQL, not by a test of the implementation. Slice 3 must prove it with the pin tests (a) to (f) in both modes before any automatic move is enabled; the loop raises rather than notify if the argument is wrong.
- The alert drain moves an incident's revision about once a second while tracking joins subjects. That adds `SceneConflict` reloads for correction forms during tracking, and wakes the notification cache; neither sends anything. `[inferred]`
- The trigger that queues dirty events adds one statement per moved row to every join. Slice 2's budget measures it; if it is over, the queue insert moves into the primitives, at one statement per join.
- The notification check judges every camera configuration, not the current one. It drops a few moves the current configuration would allow. The reason is that the configuration can change before the next notifying change.
- Dropping moves to keep notifications from rising leaves those events mixed. The rate is unknown: the review's random probe flipped 44 of 3,000 synthetic events, which is not a rate on real incidents. `repair_dropped_events` reports it.
- The repair worker's compute competes for the interpreter lock with transactions holding the events lock. The measurement in [Cost (slice 3)](#cost-slice-3) decides whether the duty cycle is enough.
- Moving path 8's geometry helpers into `scene_association.py` touches path 8 in slice 3. It is a refactor with no change of behaviour, held to every existing path 8 test.
- A demoted key name stays demoted for the episode. When refinement reuses a key name for a different object later in the same event, those sightings are judged by place and may become a duplicate.
- A busy episode can keep changing the guard's inputs. Waiting for pending analysis jobs, the backoff, the attempt limit and rate-limited re-arming bound the cost. A counter and a gauge show repairs given up.
- Why four refinement-only subjects were not joined by path 8 in the test is still unknown; the join check does not explain it. `[page data]` One hypothesis: they hold sightings below the display threshold that fit no track; path 8 requires every stored sighting to fit. `[review]` The refusal counters show whether a join was attempted at all.
- Eager mode was not exercised by the live test. Its batches arrive while the incident is live, in a different order.
- Slice 4: in eager mode, duplicates stay during the whole job, and later refinement batches can continue the duplicate or start a third subject where two lie on one path. The replay ends in the same state as with path 8, but its arrival order is the on-demand one. The live test compares listed subjects after the repair with 72b6c76c.
- Slice 4: the identity connection and the published roster read membership before the repair (questions 21 and 22). If the owner accepts the loss, connections that relied on path 8 are missed without a count; the live test should look for incidents a face identified on two cameras that stayed apart.
- Slice 4: changes 1 and 2 change slice 3's deployed behaviour (fewer moves: about 3.5 % fewer on the random scenes; none on the page data). They are covered by the same pure probe and replay, but the slice 3 live test results are then for a slightly different rule.
- Slice 4: if question 20 keeps path 8 for the off switch, two association mechanisms stay in the code, with path 8's tests in two modes.

## Open questions for the owner

Answered on 2026-12-19: the owner accepted every recommendation below, and confirmed the decisions on questions 1, 2, 5 to 9, 11 and 12 again with the request for this revision. Each question carries its decision. For questions 1 and 10 that means checking geometry trust first, then option (a) of question 1; (b) or (c) is decided only if the geometry check does not remove the problem. Questions 13 to 16 were decided on 2026-12-19 after revision 3 and its design review, and question 17 after the re-review of revision 4.

1. Untrusted live sightings. Every live-only duplicate and wrong merge (b) involve the two cameras whose live geometry is untrusted. Before tracking, 44 of 59 (T08) and 14 of 19 (T09) untrusted live sightings sat in subjects with main sightings; they were placed there by position. `[page data]` Options:
   - (a) An untrusted live sighting may be attached to a main subject by place within the 2-second direct window, in either arrival order, and a glimpse claim may still take it. It never extends a main subject beyond that window, never links two main subjects and never vetoes. Cost: a wrong attachment remains possible within 2 s; subject counts stay about as today.
   - (b) Strict: never matched by place, and a live-only untrusted subject is hidden when exactly one main-recording subject of its label is present within 1 s.
   - (c) Strict, with one "seen by the live check, place unknown" entry per label and camera.
   - Cost of strict without a new presentation: 38 of T08's 44 and 10 of T09's 14 such sightings have nearby main sightings only from the same or a later event, so they would be stored first and stay alone. Listed subjects before tracking would go from 45 to about 83 in T08 and from 14 to about 24 in T09. `[review]`; the storage order is inferred from event ids.
   - The first draft's restriction of glimpse claims to main-recording glimpses is withdrawn; any such restriction would be part of (b) or (c).
   - Recommended: (a) for the held part of slice 1a; decide between (b) and (c) only if question 10 does not remove the problem.
   - Decided: (a). Implemented with the held part of slice 1a, with the span cap.
2. The demand-tracking rule (slice 1b). Today 45 s, narrow, or as eager; see [the table](#the-demand-tracking-rule-held-slice-1b). Recommended: narrow. It changes on-demand results only where a stored subject has less than 1 s of history or did not stay put. Decided (owner, 2026-12-19, after the replay): 45 s. The replay showed narrow fusing two people on a track identity switch; slice 1b is dropped.
3. Stored incidents. Leave them as they are, repair them in a rate-limited background pass, or offer a maintenance command? Recommended: leave them until slice 5, then a command.
4. Tracker identity switches. Accept the bounded effect of a short switch and the stated limit for a lasting swap, or add track division at discontinuities as a later slice? Recommended: accept for now; revisit with live counts after slice 3.
5. Notifications after a regrouping. Recommended: never raise, by the mechanism in [Alerts and notifications](#alerts-and-notifications): no outbox row from a repair in either mode, and newly notifying eligible outcomes are marked retrospective. Please confirm the mechanism, including the wider meaning of the retrospective mark and that the mark is permanent. Decided: never raise, with the mark widened and permanent. The mechanism, with blockers 1 and 2 closed, is in [Eligibility pin](#eligibility-pin).
6. Two-step update. From slice 3 the subject list changes in two steps after tracking finishes (sightings stored, then regrouped a moment later). A correction form opened between the steps gets one conflict and must be reloaded. Acceptable? Recommended: yes. Decided: accepted.
7. Blocked correct merges before slice 3. With the cleared part of slice 1a, a subject that already holds a wrong sighting can no longer be joined to its own track's subject; it stays as a duplicate until the repair exists. In the replay this is 1 of 24 correct merges (T08 before-S2, 42 sightings, 2 of them wrong). Options: accept until slice 3; or relax V3 (refuse only when at least half of the bracketed sightings are off the track). Recommended: accept; the blocked merges were putting a wrong sighting into a track's subject. Decided: accept.
8. Live-only remainders. Per-sighting moves take a refinement subject's main sightings to the track's subject and leave its untrusted live sightings behind as a live-only subject (10 in the replay). They would be listed unless the hiding rule covers them, and hiding never covers an untrusted sighting. Options: leave them listed; let live sightings follow their subject's main sightings when all of those went to one subject, without a place test; decide with question 1. Recommended: follow without a place test, since the sighting was already in that subject and the move adds no positional claim. Decided: follow without a place test ([Live sightings follow](#live-sightings-follow-question-8)).
9. Classifier ignore marks on a join. `object_classifier_ignored` is keyed by subject and is not moved today. Options: the retained subject's marks only (the duplicate's are dropped); or the union. Recommended: the union, so an operator's "ignore" survives a join in either direction. Decided: the union. A classifier the joined subject has a tag for loses its mark, as tagging removes it ([Classifier ignore marks](#classifier-ignore-marks-question-9)).
10. Geometry trust. Is fixing the alignment of the two cameras with untrusted live geometry a cheaper lever than a strict I3? Trusted geometry would let hiding cover their live-only subjects and would make option (a) of question 1 safe enough. Recommended: check this before choosing (b) or (c).
11. Live against main in the join check. The cleared part no longer compares a live sighting with a main sighting at one timestamp. On the test's pages that stops refusing 6 subject pairs: 3 of one vehicle (wanted) and 3 of two different people in T08, each through a live-only sighting with untrusted geometry. The code review found no path at this commit that proposes a join of those three pairs; path 4's same-frame test keeps them apart. `[review]` Options: (a) keep full clock separation in the join check, on two conditions: the store test that fixes the two-subject result (added), and a replacement for path 4's protection in the same change that makes path 4 tell the clocks apart; (b) keep the old comparison for people only, which keeps some false refusals, because a walking person can move half a box width in a second. A rule tried on the page data, a live box against the other side's track within 1 s, refuses only 1 of the 3. Recommended, and recommended by the code review: (a). The replacement itself is decided with question 1. Decided: (a); the replacement is the untrusted-live same-frame check of the held part.
12. Eligibility after an operator's separate (slice 2). Separating a sighting can leave a live legacy decision standing alone in the new subject, where no explicit decision supersedes it, and the event then becomes eligible. Options: (a) allow it on the page and in later notifications, because the operator has said the sighting is another object and the superseding decision was never about that object, but send no notification for the rebuild itself; (b) pin it as for automatic regrouping (question 5), so a correction never raises eligibility. Recommended: (a). Decided: (a). How the correction's own notification treats it is question 14.

13. Span cap, reverse arrival order ([Span cap](#span-cap-included)). When untrusted live boxes arrive first and chain as a live-only subject, one main sighting within 2 s of any box takes the whole chain, so the span decision holds only in the less common order. Options: (a) accept it; neither slice 2 nor slice 3 as designed trims a chain, so "until slice 2's move can trim a chain" would need a trim rule of its own, as a later slice; (b) attach through the live-first fallback only when every sighting of the live-only subject is within 2 s of the new main sighting, which lists more subjects; (c) add a trim rule to slice 3: in a repaired episode, untrusted live sightings of a main subject more than 2 s from all its main sightings move out to one live-only subject. Recommended: (a) for slices 2 and 3, and decide between (b) and (c) after the live test of slice 3 counts such chains. Slice 3 with (c) would need its own plan rule, tests and a review. Decided: (a), through slices 2 and 3; (b) or (c) is chosen after slice 3's live test.
14. Operator corrections and notifications (slice 2). Slice 2 refreshes the alert decisions of a correction's events before the correction commits, so the correction's own outbox marker (written today on every correction, `_scene_changed` with `notify` true, 3585) carries current eligibility, including eligibility a separate raised. Today that marker is built from decisions that are stale until each event's next projection, so a raise reaches notifications only through a later change. Options: (a) accept: the correction's own notification may carry the raise; question 12 (a) allows raised eligibility "in later notifications", and the correction's marker is written after the operator's decision; (b) when the refresh raised an event's eligibility, the correction moves the revision with `notify` false, so only the next notifying change carries it; (c) refresh in the drain, not at commit, which makes the result depend on timing. Recommended: (a): simplest, and consistent with the operator's statement that the sighting is another object; (c) is not recommended. Decided: (a).

15. Regrouping and the notifier's fallback (review of revision 3, finding 1). The pin protects the stored notifying set, but the notifier keeps only visible entries and falls back to the motion default when none is left, so a move could still let an event notify. Decided (owner, 2026-12-19): drop those moves. The repair evaluates the notifier's rule before and after; an event that would go from not allowed to allowed keeps its old grouping, and the plan is recomputed without that event's moves until stable. The notifier is unchanged. Joins can already raise through the fallback today; that is a known pre-existing issue and a separate follow-up, not part of slices 2 and 3. How "the notifier's rule" is evaluated without the camera configuration is in [Notification check](#notification-check-question-15).
16. Chunked analysis jobs (review of revision 3, finding 7). Each finished chunk of a scene-analysis job reports a finished tracking state; repairing between chunks would make permanent marks depend on chunk timing. Decided (owner, 2026-12-19): wait for the whole job. A requested scene-analysis job's episode is repaired once, after the last chunk; no repair runs while the job is queued with chunks pending. Eager tracking also runs as such a job; see question 17.
17. Eager tracking and the repair's timing. In production, eager tracking runs as an automatic scene-analysis job that later activity keeps extending (`object_tracking_lifecycle.py` 161 to 176, `scene_tracking.py` 318 to 321), so "repair per finished eager event" does not happen there. Decided (owner, 2026-12-19): repair after quiet. Eager incidents are repaired once, after that job ends, about 45 s after activity stops. Notifications are unaffected, because the repair never raises; only the time the cleaned-up subject list appears changes. Stores without a job store keep the per-event trigger as a fallback ([Trigger](#trigger)).
18. The interpreter-lock pass condition failed at 20,000 sightings (slice 3 build): a plan takes about 0.7 s of pure Python and slows tracking writes that overlap it. Decided (owner, 2026-12-19): a size cap and an off switch; a separate process is revisited only if large episodes show up. See [As built (slice 3)](#as-built-slice-3), items 12 and 13.

Questions 19 to 22 come with [Slice 4 design](#slice-4-design) and are open.

19. Live sightings that are not near the track (slice 4). Path 8 lets a subject's live sighting go along only when it is near the track within 1 s, so a subject holding a live box of another car stays out of the track. The repair's follow rule (question 8) sends every live and unnamed sighting along when all the main sightings go to one subject. One existing path 8 test (`test_a_live_sighting_of_another_object_keeps_its_subject_out_of_the_track`) fails under question 8 as decided. Options:
    - (a) Keep question 8 as decided: every follower goes along; the test's assertion changes (1 subject, holding the far live box).
    - (b) Keep path 8's test where the geometry can be trusted: a follower whose geometry is not marked untrusted goes along only if it is near a sample of one of the target's tracks within 1 s (`_live_near`); otherwise it stays as a live-only subject. Untrusted followers go along with no test, as question 8 decided for the remainders it was about. The main sightings move either way, unlike path 8.
    - Recommended: (b). It keeps a tested protection where a test is possible, the far live box stays listed as what it may be (another object), and on the page data it changes nothing (the cameras with live-only remainders are the two with untrusted geometry). It changes two slice 3 pure tests.
20. Off switch and size cap without path 8 (slice 4). With path 8 removed, an episode the repair does not compute gets no regrouping after tracking at all. In the replay that lists 124 subjects, against 97 with path 8 alone and 70 with the repair. Options:
    - (a) No fallback: off and over the cap both mean no regrouping. Path 8's code is deleted.
    - (b) Fall back to path 8 in the finishing transaction while the switch is off. Over the cap there is no regrouping. Path 8's code stays, with its tests in both modes.
    - (c) Fall back in both cases. The projection counts the episode's sightings in each finishing transaction, and path 8's in-lock cost comes back in the largest episodes, the long indoor ones slice 4 is meant to speed up.
    - Recommended: (b). The switch is the emergency lever, and with (b) it returns to the grouping the service had before slice 3. Over the cap, raise the cap if `repair_too_large` shows real episodes there; a 900 s episode of two people at 2 fps (about 4,300 sightings) is under it.
21. Identity connections after the repair (slice 4). An identity connection between two cameras' incidents needs exactly one person subject in each event. Today path 8 has joined duplicates before eager tracking records identities after its finishing write; after slice 4 a duplicate at that moment blocks the connection, and nothing records identities after the repair (it writes no outbox row). Options:
    - (a) Accept: a connection that needed path 8's join is made only if something records the event's identities again later.
    - (b) After a repair that moved person sightings, queue its events that have accepted stored identities on the existing name-sync queue (`sync_face_identities`, `manager.py` 2025), which records their identities again outside the events lock. A connection made then notifies as a connection does today; the repair itself still writes no outbox row and raises no eligibility.
    - (c) As (b), but a connection made after a repair moves the revision without notifying.
    - Recommended: (b): today's behaviour, later by the repair's wait. (c) would make the connection's notification depend on whether path 8 or the repair made the join.
22. The notification roster after the repair (slice 4). Notifications carry the incident's whole roster. In eager mode the roster published after a finishing write now lists the duplicates path 8 used to join, and the repair, which writes no outbox row (question 5), does not publish the cleaned list; the next notifying change of the incident does. Options:
    - (a) Accept, as slice 3 already does for its own moves: the page is right after the repair; external consumers see the cleaned roster only with the next notifying change.
    - (b) Let the repair write an outbox row in eager mode when it moved sightings and the notification check found no event that could rise. Question 15's check makes that safe for eligibility, but it reverses the "no outbox row" part of question 5.
    - Recommended: (a) for slice 4, and count in the live test how many eager incidents end with a published roster longer than the page; revisit (b) with that count.

## Changes after the re-review of slice 3

The reviewer re-checked the slice 3 parts of revision 4. The slice 2 items are in [As built (slice 2)](#as-built-slice-2).

| Finding | Change |
| --- | --- |
| Question 17 (owner) | Eager tracking is an automatic scene-analysis job in production. It is repaired after the job ends, about 45 s after activity stops. The per-event trigger stays only for stores without a job store. Trigger text and store tests corrected. |
| 1, major: stale job states | A chunk is pending only if the job is running with an unexpired lease, or the claim could take it (the claim's own predicate, so a crashed automatic job stays pending). `armed_at` now marks the start of the wait; maximum wait 20 minutes, counted as `repair_wait_expired`; gauge of the oldest queued job's age; tests for each stale state. |
| 2, major: freeze loop rounds | Each event is judged on its own moves, because its alert entries depend only on its own sightings' subjects. At most three test rounds; after that, the events still in question are frozen untested, and the final plan is applied once. At most 4 applications, 1 in the usual case. Worst-case lock budgets set. `finalize_plan` must be monotone. |
| 3, minor: apply at 20,000 sightings | Budgets: under 1 s usual, under 3 s worst case. |
| 4, minor: interpreter-lock condition | Paired interleaved rounds, judged on the median (+10 %) and 95th percentile (+20 %). |
| 5, minor: counters | Updated after the apply commits, from the final application. |
| 6, minor: pin against operator separate | Stated as a limit. |

## Changes in revision 4

Revision 4 answers the independent design review of revision 3, which found slice 3 not ready and slice 2 buildable after minor fixes.

| Finding | Change |
| --- | --- |
| 1, blocker: the notifier decides on visible entries with a fallback | Pure rule `scene_alert_policy.py` shared by payload, manager and repair; `may_raise` over every configuration; the apply drops moves of events that would rise (question 15); pin cases (g) and (h). Joins raising through the fallback recorded as pre-existing. |
| 2, blocker: detach target admitted unrelated subjects | The target must hold a main sighting of the key with a kin label; no time bound needed (keys are per event). |
| 3: guard starved by other episodes | Content guard on the episode's own inputs plus the incident id; probe of its cost. |
| 4: V2 check single pass | Repeats with the follow rule to a fixed point, after detach groups are known; plan split into proposals and a cheap finalisation. |
| 5: rival test counted the track's own object | A keyless detection that passes the place test against the sample is the track's object. |
| 6: cost and thread | Dedicated repair thread; duty cycle; re-arm rate limit of 10 s; interpreter-lock measurement as a pass condition. |
| 7: half-tracked episodes | Drain waits while the analysis job is queued or running (question 16); `deferred` counts as done. |
| 8: path 8 fixed-point argument | Rewritten on J's per-key V2 and V3; test with a subject holding two tracking keys. |
| 9: aliases kept by the held part | Listed as a behaviour change of `_scene_rebuild_key_aliases`. |
| 10: inconsistencies | Refresh scope stated per caller; attempts after an exception written in a separate transaction; pin loop checks before raising; the late-sighting statement written out. |
| 11: CI coverage | Nightly-only suites named; each slice's pull request runs them by hand and reports the result. |
| 12: rollback | Slice 2 and 3 rollback notes; table gauges that survive restarts. |
| 13: marks by decision id | `scene_regrouping_pins` by observation, source and outcome; a relabelled replay is marked too. |

Also: questions 13 and 14 decided; questions 15 and 16 added as decided; the header moved to revision 4.

## Changes in revision 3

- Written against c4107176. The path table, the move table and the alert sections cite lines at that commit; the Problem section keeps those of 7a22645, marked.
- Status: slice 1a and the span cap merged; slice 1b dropped; decisions on questions 1, 2, 5 to 9, 11 and 12 recorded; questions 13 and 14 added.
- New sections [Slice 2 design](#slice-2-design) and [Slice 3 design](#slice-3-design).
- [Slice 3 blockers](#slice-3-blockers): all six settled.
- The repair rule: the detach target is defined without provenance; a V2 check on the result removes moves; live sightings follow without a place test (question 8), replacing the `_live_near` condition.
- Alert rebuilds: the queue is filled by the moved-sighting trigger instead of by each primitive, has no `origin` column, and operator corrections and repairs refresh their events at commit. The text calling the pin incomplete is replaced by the settled mechanism.
- Guard and trigger: one trigger point; deferral while an analysis lease runs; re-arming. The open note on trigger and attempt limit is removed.
- File boundaries: new mixin `scene_repair.py`; the repair job table loses `incident_id` and keeps its row after an apply; `appearance_index.py` derives a row's subject at insert, closing a backfill race that revision 2 left to a later remap.
- Budgets added for the slice 2 statements, the alert drain and the repair compute.
- Code merged since revision 2: ReID relink and #542 are read-time only; their effects on slices 2 and 3 are in [Relink and Find similar](#relink-and-find-similar).

## Changes after the code review

- Counters: attempts and distinct pairs are counted separately, and the status fields are named for what they count ([Observability](#observability)).
- The static writer tests are described as a tripwire, cover the `update ... as` and `replace into` forms, and have a second set for `scene_track_aliases` (I6).
- "Locked" in the join is `association_locked` set or `label_override` not null, as in the audit and the other paths.
- V3 takes its reach from the track's label, as path 8 does.
- Tests added: the store case for the clock decision, the span window against a full comparison, and a V3 refusal reached through path 8.
- Open question 11 records the review's result; open question 12 and [Alert rebuilds in slice 2](#alert-rebuilds-in-slice-2) are new; [Slice 3 blockers](#slice-3-blockers) is new.

## Changes since revision 1

| Review finding | Change |
| --- | --- |
| 1, blocker: untrusted live singletons | Glimpse restriction withdrawn. I3 and V4 narrowed to "may follow within the direct window, never attract". Estimated subject counts added to question 1. Subject-count regression added. V4 held. |
| 2, blocker: the split rule | I8 restated. Rivals defined without membership. Rule 2 (follow the run) and the detach target added. Slice 3 pass condition corrected. S-C described as a per-sighting repair. |
| 3: notifications | New section with a mechanism; I9 restated for both modes. |
| 4: demand rule | Every `activity`-false call site listed with its rule; three rules probed; narrow rule recommended. |
| 5: clocks | New section: classes, `live_fallback`, inexact timestamps, the exact rule for joins and the proposed rule for path 4. |
| 6: cost | Budget and a cost pass condition per slice; alert rebuilds left lazy and done by the drain; no gate on tracking-key alias assignment before slice 3; attribution of mid-run transactions required before the held part. |
| 7: counters | Cumulative in-memory counters and the status entry; how the audit is reached in a live test. |
| 8: guard and trigger | Incident id plus revision in one read transaction; trigger on the transition; late sightings; backoff and attempt limit; finished tracks only; per-subject fallback dropped. |
| 9: marker, I7, V1 | I7 restated; V1 limited to joins and moves; demoted-key lifecycle; detach grouping. |
| 10: limits | New section. Path 4 veto order decided. |
| 11: test gaps | Added to the test plan; nightly-only suites named. |
| Open questions | 1, 2, 5, 6 reframed; 7 to 10 added; the former question 7 (CI group) dropped as a process matter. Question 11 comes from the replay of the cleared part. |
