# Subject association: a shared gate and splitting

Design note, 2026-12-18, revision 2. Written against commit 7a22645. Line numbers refer to `survng/app/event_store/scenes.py` at that commit unless another file is named.

Status:

- Revision 1 was reviewed independently (verdict: sound with changes; 2 blockers, 6 majors; no code claim refuted). This revision answers every finding. [Changes since revision 1](#changes-since-revision-1) lists them.
- One part is implemented with this revision: [slice 1a, cleared part](#migration-order). Everything else is a proposal.
- The held part of slice 1a is implemented after the owner's decisions of 2026-12-19, on branch `claude/subject-association-gate` on top of d10265cc. [Held part of slice 1a](#held-part-of-slice-1a-implementation-and-replay) records what was built, the replay, the cost and what turned out different from this note. It has been reviewed independently and the review's fixes are applied.
- The span cap (owner's decision of 2026-12-19) is implemented on branch `claude/subject-association-span-cap` on top of 9edc9154. Slice 1b (the narrow demand rule) was implemented and replayed there too, but on the page data it fuses the two people of T08 into one subject. After that replay the owner chose to keep demand tracking at 45 s (option (b)), so slice 1b is not shipped; see [Span cap and slice 1b](#span-cap-and-slice-1b).
- The implemented part was reviewed independently (verdict: ready to commit with minor changes; no correctness bug found). Its findings are applied; [Changes after the code review](#changes-after-the-code-review) lists them. The review also found blockers for slice 3, listed in [Slice 3 blockers](#slice-3-blockers).
- The owner answered the open questions on 2026-12-19 and accepted every recommendation. [Open questions for the owner](#open-questions-for-the-owner) records the decisions. The body of the note still states the options as they were weighed.
- This is Tier 4 work under `AGENTS.md`. The revised note needs a second review before slice 3.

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
- A new sighting with no alias and no shared frame is assigned by `_scene_continued_subject` (line 1768). `[code]`
- Tracking started from the Tracks button is a demand job. `_finish_evidence_commit` sets `notify = activity = not demand` (`evidence.py` lines 153 to 158), and `_scene_ingest` passes that `activity` on to `_scene_project` (`scene_admission.py` line 566). `[code]`
- With `activity` false, `_scene_continued_subject` treats any overlapping sighting within 45 s as direct evidence (`direct = SUBJECT_REST_SECONDS`, line 1001). With `activity` true the window is 2 s. `[code]`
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

Membership is the `object_id` column of `scene_observations`. Thirteen paths lead to a write of it. `J` in the table is the check inside `_scene_join_subjects` (lines 916 to 937 at 7a22645): it refuses when either subject is locked or has a label override, or when any two of their sightings on one camera within 0.01 s overlap by less than 0.5.

| # | Path | Trigger | What it checks | What it misses |
| --- | --- | --- | --- | --- |
| 1 | Alias assignment, `_scene_project` 1747 to 1751, 1773 | A new sighting whose key already has an alias | Nothing | Everything: same-instant conflict, the subject's track, a key that spans two objects |
| 2 | Shared-frame assignment, 1753 to 1765 | A new sighting; one unlocked subject has the same detection in the same exact frame (overlap 0.95) | Same recording, exact timestamps, label, unlocked | Nothing material |
| 3 | Shared-frame join, 1764 | As 2, when the sighting's key already points to another subject | J | See J below |
| 4 | Continuation, 1768, `_scene_continued_subject` 978 to 1108 | A new sighting with no alias and no shared frame | Label, unlocked, subject elsewhere in the frame (0.65), same pass, recording gaps, ambiguity, the direct, path and rest rules | Geometry trust of the new and the stored sighting; live and main clocks compared as one; the 45 s rule applied to demand tracking; the subject's track |
| 5 | Replay join, 1735 to 1738 | A stored sighting is projected again and its key's alias names another subject. The alias is created again on replay when the key has none (1739 to 1740). | J | Re-joins two halves of a key that was separated without a lock `[probe]` |
| 6 | Glimpse claim, `_scene_claim_glimpses` 1350 to 1385 | A keyed sighting stored after an earlier one of its key | Glimpse has no key and one sighting, same label, time window, continuation as judge, J | The judge's gaps as in 4 |
| 7 | Settle, `_scene_settle_subject` 1110 to 1161 | Every subject that received a sighting in the batch | Unlocked, 1 to 45 s old, stayed put, nobody else there, rested subject not elsewhere, J | Trust and clock, as in 4. It refuses when the new subject already spans more than 45 s (1128 to 1131), so its result depends on how large the batch was. `[review]` |
| 8 | Explained by a track, `_scene_absorb_explained_subjects` 1163 to 1348 | The event's stored objects report tracking complete or interrupted. That is read on every projection of the event (1817 to 1821), so the path runs again on every replay of a tracked event. | Every main sighting on one track (place, reach, rivals), live sightings near the track by `_live_near`, unlocked, fits exactly one track, J | All or nothing per subject: a subject that holds two objects fits no track or two, and stays mixed |
| 9 | Shared frame across merged incidents, `_scene_merge_shared_objects` 1387 to 1400 | Incidents are merged | Same source observation, J | Nothing material |
| 10 | Identity connection, `update_scene_identities` 3083 | An accepted identity connects two cameras' incidents | One person subject per event, intervals do not overlap, route windows, J | J's same-instant test is per camera, so it never applies here (acceptable) |
| 11 | Operator associate, `correct_scene_incident` 3233 to 3241 | Operator | Subjects belong to the incident | Writes directly, not through `_scene_join_subjects` |
| 12 | Operator separate, 3242 to 3261 | Operator | Sightings belong to the incident | Writes directly; the only caller of `_scene_rebuild_corrected_aliases` |
| 13 | Operator incident split, 3187 to 3219 | Operator | Episode selection | Writes directly |

Gaps in J itself at 7a22645 `[code]`:

- It compares a live sighting with a main-recording sighting as if their clocks agreed. The live check is stamped up to 1.04 s late `[report]`, so the same moving car can fail the overlap test. T05 S2 and S1 are both car A; a live box of one and a refinement box of the other, stamped within 0.01 s, overlap by 0.13. That pair would block any join of the two. `[page data]`
- It ignores `frame_geometry_trusted`.
- It does not look at where the retained subject's track was between samples.
- Its SQL joins on `abs(b.captured_epoch-a.captured_epoch)<=0.01`, which cannot use the time index: every row of one subject is compared with every row of the other.
- It moves aliases and embeddings but not `object_classifier_ignored`, and it refreshes no alert entries (see [What a move must carry](#what-a-move-must-carry)).

The first, third and fourth gaps are closed by the cleared part of slice 1a.

Corrections to the code leads this work started from:

- `update_scene_identities` is the identity-connection path, not the operator path. Operator corrections are in `correct_scene_incident`.
- `_live_near` (line 503) is the only place that reads `frame_geometry_trusted` in this file. It serves hiding and path 8 only.
- The insert path does bypass the join check, through paths 1, 2 and 4. Path 1 is the one that produced the same-instant conflicts.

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
| I6 | One writer. Only the join and move primitives, the insert of a new sighting, and (until slice 2) the three operator statements change `scene_observations.object_id`. | Two static tests scan the SQL text in the package's string literals, one for writes of `object_id` and one for writes of `scene_track_aliases`, and name the functions allowed to hold them. They are a tripwire, not a guarantee: a statement built at run time, or a spelling the pattern does not know, passes unseen. | 4 update statements and the insert, reached from 13 paths `[code]`. The static tests exist from the cleared part of slice 1a. |
| I7 | Side tables follow. After any join or move: each alias names a subject that holds at least one sighting of its key in the episode; no demoted key has an alias; each embedding with an observation id names that observation's subject. Alert entries of every affected event are current after the next drain of the projection worker, not necessarily at commit. | Audit: SQL counts that must be zero (slice 2). The number of keys whose sightings lie in two subjects is reported, not required to be zero. | Alert entries of other events stay stale until their next projection `[code]` |
| I8 | The repair is idempotent and does not depend on row order. For a fixed stored state (sightings, which subject each track is in, locks), the plan is the same whatever order the rows are read in, and after applying it a second run plans nothing. It does not make the result independent of how the provisional grouping arose: a sighting that no track can place keeps its provisional subject. | Tests: shuffled row order gives the same plan; a second run is empty; path 8, repair, path 8, repair reaches a fixed point within two rounds. | No repair exists |
| I9 | A regrouping after the fact never raises notification. The repair writes no notification outbox row, in demand and in eager mode, and it never changes an event's alert decisions from not allowing a notification to allowing one. | Tests in the style of `tests/test_demand_tracking_notifications.py`, for both modes, including the next notifying change after a repair. | Not applicable yet |

## What a move must carry

Everything keyed by subject id, and what happens to it today `[code]`:

| State | Keyed by | On a join today | Needed for a split or move |
| --- | --- | --- | --- |
| `scene_observations.object_id` | sighting | Updated | Updated per sighting |
| `scene_track_aliases` | episode and key | Repointed by subject id | Rebuilt from the resulting membership. A key whose sightings end in two subjects loses its alias and must not regain it on replay. |
| `appearance_embeddings.scene_object_id` | subject, with `observation_id` on newer rows | Updated by subject id | `_scene_remap_appearance` derives it from the observation. Rows without an observation id stay with the source subject. Rows the backfill writes after a move carry the subject id it read earlier; the drain remaps the subjects of the last apply once more. |
| `scene_alert_entries` | event, subject, outcome | A trigger drops the event's `scene_alert_state`; entries are rebuilt only when that event is next projected | Same lazy drop inside projecting transactions. The projection worker's drain rebuilds the events named in a dirty-events queue, in its own short transaction ([Alert rebuilds in slice 2](#alert-rebuilds-in-slice-2)). |
| `scene_alert_decisions.payload_json` | event; each entry names a subject and its last observation | Rebuilt with the entries | Same. `_scene_payload` already rewrites each entry's subject from its observation when the page is read (lines 2142 to 2152), so a reader never sees a missing subject, only stale grouping. |
| Notification payload | incident revision | `_scene_changed` writes one outbox marker; the payload is built from `_scene_payload` | The repair calls `_scene_changed` with `notify` false in both modes, and pins eligibility ([Alerts and notifications](#alerts-and-notifications)). |
| `covered_live_subjects` | computed on read | Nothing stored | Nothing stored. A move can change which subjects are live-only, and the next read reflects it. |
| Retrospective decision marks | decision | Not affected | The pin adds marks; see [Alerts and notifications](#alerts-and-notifications). |
| `object_classifier_ignored` | classifier and subject | Not moved (gap) | Open question 9. On a split, stay with the source subject. |
| Classifier tags and samples | observation | Follow automatically | Follow automatically |
| Face bindings, incident title facts, priority candidates | computed from the payload | Follow automatically | Follow automatically |
| `scene_objects` row of an emptied subject | subject | Left in place, unreferenced | Same |
| Subject ids held by the page (Find similar, trail, related incidents, correction forms) | browser state | The id of a joined-away subject disappears; corrections are guarded by `expected_revision` | Same class of staleness as today's 26 merges per test run. A repair moves the revision once, so a correction form opened before it gets one `SceneConflict` and must be reloaded (open question 6). |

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
| `record_scene_observations(activity=...)`, line 2916 | Its one caller (`decision_handler.py` 794) passes the default, true | Not affected |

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
- A track `T` has a rival in one of its frames when a detection of `T`'s own tracking run with another key, or a main-time detection with no key, of a kin label, overlaps `T`'s sample there by at least 0.3, other than `x` itself. This replaces path 8's `alone`, which skips rivals by subject id and therefore changes its answer when a sighting moves. `[review]` A detection of another tracking run is not a rival: a second run sees the same object again.
- `x` is on `T` when: `T` has samples on both sides of `x` within reach (or one within 0.3 s at an end of `T`, or one in `x`'s frame); `x` passes path 8's place test against `T`'s box there (overlap 0.65, area ratio 0.6, centre within a quarter of the shorter side); `x` has no neighbour; and `T` has no rival in the frames used.
- `x` is off `T` when it shares a frame with a sample of `T` and overlaps it by less than 0.5 (I1), or is bracketed by `T`'s samples within reach and overlaps the interpolated box by less than 0.3 (I2).
- The run of `x` is the sightings of `x`'s key with no gap above 1 s between neighbours in time. A sighting with no key is a run by itself.

For each main sighting `x` that is not tracked and whose subject is unlocked, the first rule that applies decides:

1. Place. The tracks `x` is on all lie in one unlocked subject. `x` belongs to that subject.
2. Follow. `x` is on no track; the tracks that the other sightings of its run are on all lie in one unlocked subject; and `x` is off no track of that subject. `x` belongs to that subject.
3. Detach. `x` is off a track of its own subject. `x` leaves: to the subject without tracks that already holds sightings of `x`'s key and was created by a detach, if there is exactly one; otherwise to a new subject. A sighting with no key always gets a new subject.
4. Otherwise `x` stays.

Afterwards:

- A non-tracking key whose sightings now lie in two subjects is demoted ([Demoted keys](#demoted-keys)).
- A subject whose main sightings all went to one subject sends its live sightings along if they satisfy `_live_near` for a track of that subject within 1 s, as path 8 does today. Other live sightings stay behind as a live-only subject for the hiding rule to judge. Untrusted ones therefore always stay.
- Tracks are never divided or moved, and track-to-track links made by the gated paths are not re-judged.

Why I8 holds: rules 1 and 2 depend only on the stored sightings and on which subject each track is in, and the repair never moves a tracked sighting. A sighting moved by rule 1 or 2 is then already where the rule puts it. A sighting moved by rule 3 is in a subject without tracks and can no longer be off its own subject's track. So one application reaches a fixed point of the repair.

Path 8 and the repair together: path 8 never takes a sighting out of a track's subject, and it can join a detached subject into a track's subject only if every sighting passes its place test there, in which case the sighting is not off that track and stays. Two rounds at most; a test asserts it. In slice 4 the path 8 rule becomes part of the repair and the question disappears.

### Demoted keys

A demoted key is recorded in `scene_demoted_track_keys(episode_id, track_key)`.

- Effect: the key has no alias and gets none. A new or replayed sighting of the key is treated as if it had no key in paths 1 and 5 (lines 1735 to 1751), so replay does not join the halves back. `contested()` (1679 to 1699) treats a key with no alias as a new track; a demoted key is skipped there as an aliased key is.
- Refinement emitting the same key name again: the marker is by episode and key name, so later sightings of that name are also judged without the key. This is safe (they are judged by place) and may cost a duplicate.
- Removal: when a gated join or an operator association brings all sightings of the key into one subject, the marker is removed and the alias is written. The join primitive checks this only for episodes that have markers.
- Operator separate keeps its own mechanism (locks and `_scene_rebuild_corrected_aliases`).
- Tests run the marker through every replay entry point: `add_event` replay, `record_scene_observations`, `update_object_tracking`, `project_pending_scene_context`, and an incident merge.

### Why not reuse the operator's separate as it is

Its mechanics are right and should be shared: move sightings, rebuild aliases from the result, remap embeddings. Its lock is wrong for an automatic split: a locked subject is frozen against every later automatic improvement, is shown as corrected, and is exempt from hiding. But without the lock, replay undoes the separation: projecting the event again re-creates the alias from the first half and path 5 joins the second half back. `[probe]` The demoted-key marker replaces the lock for automatic splits.

`_scene_rebuild_corrected_aliases` reads the episode once per key, and there is no index on `(episode_id, track_key)`. `[review]` The repair rebuilds aliases with one grouped statement over the affected subjects' keys; a plan test decides whether an index is needed.

### Replay on the test's page data

A simplified version of the rule (rule 1 only, without the neighbour and rival tests) was replayed on the after-tracking pages of all 10 runs. `[page data]` It is an estimate, not a test of an implementation.

- 503 main non-tracking sightings judged; 173 would move; none would detach.
- Of the 15 sightings the report names as wrong, 13 move to the right subject: T09 S2's 7 sightings of person B; T08 S1's 2 and S12's 2 swapped boxes; T06 S4's sighting at +5.44 s; T05 S4's sighting at +16.05 s.
- T05 S4 at +16.55 s is on no track (the next tracked sample of car C is 0.95 s away, beyond the 0.6 s reach). Rule 2 moves it: its run is +16.05 and +16.55 s, and +16.05 s is placed on car C's track.
- T06 S4 at +5.49 s is on no track (0.65 s from the next sample) and is alone in its run (the key's next sighting is at +10.45 s). It stays. After the other moves that subject would hold this sighting of car C, one sighting of car A and one live sighting. This is a stated limit, not a failure of the pass condition.
- All other moves but one go between subjects that the report's ground truth gives the same real object. The exception is T09 S4's sighting at +103.37 s, which moves to person A's subject (the unlisted sighting above; not checked against frames).
- 21 subjects would lose every main sighting that is not tracked: 9 would disappear, 1 holds a trusted live sighting that follows if it is near the track, 10 would remain as untrusted live-only subjects, and 1 would keep a single tracked sighting. The 10 remainders are open question 8.
- The refinement sighting of wrong merge (a) stays: it is on track 18.

### How far a tracker switch spreads

- A sighting joins or moves to a track only where the track's box was at the sighting's own time. Track 18 was on person A for two samples, so one sighting of person A followed it. Later sightings of person A lie on track 20 and cannot enter. `[page data]`
- V2 stops the track's subject from joining either person's main subject, because tracks 19 and 20 run beside track 18 with separate boxes: 2 same-instant pairs against person B's subject and 37 against person A's, all overlapping by less than 0.5. The switch cannot fuse the two people; it leaves a duplicate subject that is mostly person B. `[page data]`
- Not corrected: the track's own boxes from before the switch stay in that subject. Dividing a track at a discontinuity (a gap, a jump, and another track at the old place) is possible inside this design but is a separate decision (open question 4).
- The bound holds for a short switch. If two tracks swap people for good, rule 1 places each person's later refinement sightings on the other person's track, and a refinement subject that was right is split in two. Path 8's all-or-nothing rule does not do that today. `[review]`

## Alerts and notifications

How eligibility is stored `[code]`:

- Decisions are per sighting (`scene_observation_decisions`, `source` explicit or legacy). `_scene_rebuild_alert_entries` (1522 to 1544) keeps one entry per subject and outcome; within a subject, explicit decisions supersede legacy ones.
- `_scene_refresh_alerts` marks an entry `retrospective` when only decisions from analysis after the fact reached it, and lists `live_superseded_objects`: live legacy outcomes of subjects whose explicit decisions are all retrospective.
- `manager._scene_alert_enabled` (`manager.py`, about 1905 to 1936) reads the notifying outcomes of an event: entries not marked retrospective, plus `live_superseded_objects`. If any of them is eligible in an enabled zone, the event allows a notification.

What a move can do `[inferred]` from that code:

- The notifying outcomes of an event are the outcomes of its live explicit decisions, plus the live legacy outcomes of subjects that have no live explicit decision. Moving a sighting never empties that set, because every live decision stays in one of the two groups.
- Raise: a live legacy decision that was superseded in its old subject stands alone in its new subject, and its outcome becomes notifying. If it is eligible, the event flips to allowing a notification. Under a demand job no outbox row is written, but the next notifying change of the incident (for example `settle_scene_incidents`, 3147 to 3157) would publish it. `[review]`
- Lower: a live legacy eligible decision becomes superseded when a sighting with a live explicit decision moves into its subject. Joins already do this today.

Mechanism (slice 3, open question 5):

1. The repair calls `_scene_changed` with `notify` false in both modes. The page still updates through the revision.
2. Before the apply moves anything, it reads the notifying outcomes of each affected event (the canonical outcome JSON without label: eligible, reasons, zones).
3. After the move it rebuilds the entries of those events. For each notifying, eligible outcome that was not a notifying outcome of that event before, it inserts the decisions behind it into `scene_retrospective_decisions`.
4. `_scene_alert_enabled` asks whether some notifying outcome is eligible in an enabled zone. After step 3 the eligible notifying outcomes are a subset of those before, so the answer cannot change from no to yes. The marked outcomes stay visible on the page as retrospective.
5. Lowering is accepted, as for joins today, and has a test.

This widens what a retrospective mark means: from "reached only by analysis requested after the fact" to "or surfaced only by regrouping after the fact". The mark is permanent. The alternative is to let an eager-mode repair notify when it uncovers a separate eligible subject; that contradicts "never" and is not recommended.

The mechanism as written is incomplete: see the first two items of [Slice 3 blockers](#slice-3-blockers).

### Alert rebuilds in slice 2

Finding the events to rebuild:

- A missing `scene_alert_state` row does not identify them. The row is also missing for an event that was never projected and for events stored before the table existed. `[review]`
- The primitives write `scene_alert_dirty_events(event_id, origin)` for every event one of whose sightings changed subject. `origin` is `automatic` or `operator`; an operator write replaces an automatic one. The existing trigger keeps dropping `scene_alert_state`, so a projection of the event in the meantime still rebuilds it, and that projection removes the queue row.
- The drain takes the queue rows of one incident, rebuilds each event's entries and `scene_alert_decisions` with `_scene_refresh_alerts`, and removes the rows, in one short transaction.

Revision and notification:

- If any event's `scene_alert_decisions` changed, the drain moves the incident's revision once, with `notify` false. A rebuild is not a new observation, so the drain never writes an outbox row. The notification cache is keyed on revision and follows.
- Automatic joins: a join can lower eligibility (an explicit decision of one side supersedes a legacy decision of the other), as it does today once the event is next projected. It cannot raise it: joining two subjects never takes a decision out from under an explicit one. `[inferred]`; slice 2 has a test.
- Operator separate: it can raise eligibility. Proposed rule, open question 12: the raised eligibility stands on the page and in the payload of any later notifying change, and the rebuild itself sends nothing.
- Operator associate behaves as a join.

## Observability

- The existing scene profile fields are values of one transaction, reported as last and maximum per site, and only for transactions of 1 s or more (`main_database.py` 86 to 98; allowlist in `local_observability.py` 247 to 272). `[review]` They cannot count refusals.
- Cumulative counters are kept in memory on the store, incremented inside `_scene_join_subjects` under the events lock. They start at zero when the process starts.
- A refused pair is proposed again on every replay of its event, on every later projection of a finished event (path 8) and at every shared frame. So each reason (`locked`, `same_instant`, `off_track`) has two counts:
  - `refused_<reason>_attempts`: every refusal verdict.
  - `refused_<reason>_pairs`: each pair of subjects once per reason, whichever of the two was proposed as retained. The pairs are remembered in a set of at most 4,096 entries. When it is full it is emptied and `refused_pair_resets` goes up by one; pairs seen before a reset can then be counted again, so with resets above zero the pair counts are upper bounds.
- `joined` counts joins made. All counts include the verdicts of a transaction that later rolls back.
- `./survngctl status` shows them as `databases.scene_association`, an allowlisted entry of these eight integer counts only. Implemented with the cleared part of slice 1a.
- The held part adds two counts to that entry: `refused_assignment_same_instant_attempts` and `refused_assignment_off_track_attempts`, the new sightings refused a subject they were sent to by key, shared frame or continuation. The continuation judge also runs for rivals, glimpses and settling, so these count verdicts, not sightings. There is no pair memory for them.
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
| Side tables on join and move (slice 2) | Inside | No alert rebuild for other events inside projecting transactions: the trigger drops their state, as today, and the drain rebuilds once per event. At most 10 ms added per T08-size batch. | To be measured with the slice |
| Repair, compute (slice 3) | Outside the lock, one read transaction | One read of the episode's sightings in the tracks' window and one pass in Python. Path 8 already does this read inside the lock. | `[inferred]`: tens of ms for T08's size |
| Repair, apply (slice 3) | Inside, one short transaction | One update per moved sighting, one grouped alias rebuild, embedding remap per affected subject, alert rebuild per affected event. Under 250 ms for T08's size (77 moves). | To be measured with the slice |

In slice 4, path 8 leaves the finishing transaction.

Measurement for the cleared part `[measured]`. One store per run, synthetic sightings: two people walk for 75 s, each on one track of 150 samples; 20 short tracks elsewhere; 44 refinement bursts along the two long tracks and one live sighting, which make 45 subjects before tracking. The 500 tracked sightings are stored with `update_object_tracking` as one finishing transaction, after which 23 subjects remain and the largest holds 194 sightings. The time inside `_scene_join_subjects` is summed over the transaction's 42 joins. Three rounds of 7 runs for each of the two source trees, on the development host while the live service was running.

| | 7a22645 | With the cleared part |
| --- | --- | --- |
| Inside `_scene_join_subjects`, per transaction, median of each round | 33.0, 33.1, 33.6 ms | 34.3, 34.5, 36.7 ms |
| Range over all runs | 30.6 to 38.7 ms | 30.0 to 40.3 ms |
| Whole transaction, median of each round | 469, 478, 485 ms | 457, 466, 472 ms |

The difference is inside the spread between runs. Most of the time inside the function is the move of the joined subject's rows, which did not change.

The same run gives a first attribution of such a transaction: joins take about 7% of it. A profile of one run puts most of the rest in the projection loop (continuation about 14%, glimpse claims about 7%, settle about 6%) and in sample acquisition (about a third). This is one synthetic case, not T08; it suggests the join check is not what made T08's mid-run transactions slow.

### Guard and trigger

- Guard. The compute reads the incident id, its revision and all rows in one explicit read transaction. The apply does nothing unless the episode still belongs to that incident and the incident still has that revision. An incident merge or an operator split moves the episode to another incident with its own counter, so the id is part of the guard. `[review]`
- One apply. The plan is applied in one transaction and moves the revision once. The first draft's fallback of one transaction per source subject is dropped: each would move the revision, defeat the guard for the rest and refill the notification cache keyed on revision. `[review]` If the measured apply is over budget, the design returns for review.
- Trigger. A job row is written on the transition of an event's tracking to finished (complete or interrupted), in the transaction that stores that state, and not on later replays of the event. Path 8's condition is true on every replay; using it would repair stored incidents whenever they are replayed and contradict "stored incidents are not migrated". `[review]`
- Late sightings. A main sighting stored in an episode after its tracking finished writes a job row too (one row per episode; a second request coalesces).
- Starvation. Tracking batches each move the revision (T09 went from 16 to 108 in 57 s `[review]`), and the apply waits behind them on the events lock. The job is therefore triggered at the end of the analysis job, not per batch. A failed guard leaves the row with an attempt count and a next-attempt time that backs off (1 s, doubling to 60 s). After 8 attempts the row is marked given up, counted, and kept for inspection; the incident keeps its provisional grouping. Both the trigger point and the attempt limit are open: see [Slice 3 blockers](#slice-3-blockers).
- Durability. The job row is written in the same transaction as the trigger and removed in the apply's transaction, so it survives a restart. A job that raises is retried with the same attempt count and backoff.
- Partial tracks. Only tracks of events whose tracking finished are inputs (see the rule).

## Recommendation

1. Build the shared gate (G-B): one pure module for verdicts, two write primitives as the only writers of membership, counted refusals. The join part is built with this revision.
2. Keep demand tracking at 45 s (owner, 2026-12-19, after the replay). The narrow rule (2 s direct evidence, rest inference kept) fused two people on a track identity switch in the replay; revisit it only after slice 3 repairs track switches.
3. Add the per-sighting repair (S-C): a pure rule anchored on tracks, run from a durable job when tracking finishes, computed outside the events lock, applied as a guarded difference, with eligibility pinned.
4. Share the operator's move mechanics but not its lock; demote contradicted keys instead.
5. Do not derive membership at read time.
6. Leave the tracker alone; accept a bounded effect from short identity switches for now.

## File and API boundaries

- `survng/app/event_store/scene_association.py` (new, cleared part of 1a). Pure functions, no SQL, no store: the geometry helpers the rules share, `clock_class`, `join_verdict`, `audit_subjects`; later `assignment_verdict` and `repair_plan`. Inputs are plain sighting records (id, subject, camera, time, key, payload). This is the unit under test.
- `scenes.py` keeps the SQL. `_scene_join_subjects` keeps its name and callers, loads the two sides' sightings where their time spans meet, asks `join_verdict`, and owns the side tables. A new `_scene_move_sightings(conn, observation_ids, target, *, authority)` is the split primitive (slice 2). Both take `authority` (`automatic` or `operator`) from slice 2; only `operator` may touch locked subjects, and it sets the lock as today.
- `correct_scene_incident` calls the two primitives for associate and separate (slice 2). Its API and results do not change.
- Store methods: `scene_subject_audit(incident_id)` and `scene_association_counts()` (cleared part of 1a); `repair_scene_subjects(episode_id)` (slice 3).
- New tables, created in `_init_scene_db`: `scene_demoted_track_keys(episode_id, track_key)` (slice 2) and `scene_subject_repair_jobs(episode_id, incident_id, attempts, next_attempt_at, state, created_at)` (slice 3), the latter modelled on `scene_context_projection_jobs`.
- `survng/app/evidence_projection.py` drains repair jobs in `run_once`, next to `project_pending_scene_context`. One drain thread means repairs never overlap.
- `survng/app/local_observability.py`: one allowlisted entry, `databases.scene_association`.
- No HTTP API change and no change to the incident payload's shape. The subject list changes only through new revisions.
- `docs/tracking.md` ("Subjects in an incident") is updated in each slice that changes what a user sees. The cleared part of 1a changes which joins are refused; the section gains one entry on what a join refuses.

## Migration order

Each slice is one reviewable change with its own pass condition. Slices 1 and 2 leave the membership of stored incidents as it is.

| Slice | Change | Pass condition |
| --- | --- | --- |
| 1a, cleared now | `scene_association.py` with `join_verdict` and `audit_subjects`; `_scene_join_subjects` (paths 3 and 5 to 10) asks it: V1, V2 with the clock rule, V3; its lookup is indexed; cumulative counters and their status entry; `scene_subject_audit`; static test for I6. | New unit tests pass. Regression cases for the cross-clock false veto and for a join against the other side's track fail at 7a22645 and pass after. Existing scene suites pass unchanged, or each changed assertion is listed. Cost within the budget above. The replay below states how many of the test's merges the new checks would block. |
| 1a, held part (implemented after the owner's decisions; reviewed, review fixes applied) | The gate on assignments: paths 2 and 4, and path 1 for non-tracking keys; V4; the cross-clock rule in path 4. Needs open questions 1 and 7, the attribution of mid-run transactions, and a replay of the path 4 rule. | Regression cases for the alias conflict with a refinement key and for the untrusted live place pass. Subject-count regression: live sighting first, then refinement, on a camera with untrusted geometry, gives the count the owner chose. Cost within budget. Met, with the cost at the budget's edge for finishing transactions; see [Held part of slice 1a](#held-part-of-slice-1a-implementation-and-replay). |
| 1b, dropped: the owner kept 45 s after the replay ([Span cap and slice 1b](#span-cap-and-slice-1b)) | Demand tracking judged by the rule the owner chooses (open question 2). No change to glimpse claims. | The doorway case passes in demand mode for trusted and untrusted live sightings. Subject-count regression: a stationary subject, tracked on demand with one large batch and with small batches, stays one subject. `tests/test_demand_tracking_notifications.py` passes unchanged. |
| 2 | `_scene_move_sightings`; demoted keys and their use in paths 1 and 5 and in `contested()`; operator associate and separate routed through the primitives; a dirty-events queue for alert state, rebuilt by the drain ([Alert rebuilds in slice 2](#alert-rebuilds-in-slice-2)); classifier ignore marks per open question 9. No automatic caller of move yet. Needs open question 12. | Operator tests pass unchanged. After a drain the queue is empty and no event of the incident has stale alert decisions; the revision moved at most once per incident; no outbox row was written by the drain. I7 audit is zero after every correction in tests and after a drain. A separated, unlocked key survives replay through every entry point. Cost within budget. |
| 3 | `repair_plan`, the job table, the trigger, the drain, the guarded apply, the eligibility pin. Path 8 stays where it is. Blocked by the items in [Slice 3 blockers](#slice-3-blockers), which include the second review and open questions 5, 6 and 8. | Every non-tracked main sighting that is on tracks of exactly one unlocked subject is in that subject. The I1 and I2 audits are zero for a non-tracked sighting against its own subject's tracks. Sightings left on no track are counted and reported, not required to be zero. I8 and I9 tests pass in both modes. Apply within budget. Live test: the mixed subjects of the listed classes are 0 on new incidents apart from the stated limits; wrong hides still 0. |
| 4 | Path 8 becomes part of the repair and leaves the finishing transaction. | Every existing path 8 test passes against the new entry point. Live test: worst `update_object_tracking` transaction for a long indoor incident is lower than before the slice. |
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
- What happens to a box that would have chained: it is matched only among live-only subjects, so it starts or continues a live-only subject. In the example the main subject holds 0, 0.5 and 2.4 s; 4.3, 6.2 and 8.1 s form a live-only subject. It is listed: hiding never covers a live-only subject with untrusted geometry (`a7d86245`). Slice 3 (question 8: live-only remainders follow their subject) is where it would rejoin.
- Arrival order not covered, and it is the usual order in production `[review]`: the live check reports in real time and refinement arrives seconds later (38 of T08's 44 untrusted live sightings with main neighbours were stored before them, question 1). When the live boxes arrive first and chain as a live-only subject, one main sighting within 2 s of ANY box of the chain takes the whole chain (the live-first fallback). Probes: live boxes at 0, 1.5, 3, 4.5 and 6 s, then one refinement sighting at 0.3 s, give one subject that ends 5.7 s after its only main sighting; one main sighting at 4.6 s or 6.5 s takes a chain of 2.4 to 8.1 s the same way. Two main sightings stay apart from the chain only when the first one stored is more than 2 s from every box. So the owner's span decision is met only in the less common order. Options for the owner: (a) accept it until slice 2's move can trim a chain; (b) attach through the live-first fallback only when every sighting of the live-only subject is within 2 s of the new main sighting, which leaves more subjects listed (every person the live check followed for more than 2 s before refinement arrived becomes a main subject plus a listed live-only subject).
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

## Slice 3 blockers

Found by the code review of the cleared part `[review]`. None is resolved here; each must be settled in the next revision of this note, before the second design review.

1. The eligibility pin is not a fixed point after one pass. Marking decisions retrospective can leave a subject whose explicit decisions are all retrospective, and `LIVE_SUPERSEDED_SQL` then surfaces that subject's live legacy outcomes as notifying. The pin must iterate until nothing new is notifying, or mark those legacy decisions too.
2. The "before" set of notifying outcomes must be rebuilt fresh. When an earlier write in the same or a previous transaction has already dropped the event's alert state through the trigger, the stored entries and `scene_alert_decisions` are stale and are not a valid baseline.
3. Rule 3 sends a detached sighting to "the subject without tracks that already holds sightings of its key and was created by a detach". Nothing stored says how a subject was created. That needs provenance in the schema, or another definition of the target.
4. The trigger is described in two ways: on the transition of an event's tracking to finished, and at the end of the analysis job. They need not be the same moment. One must be chosen.
5. Giving up after 8 attempts with backoff can run out during a long, busy incident, while tracking batches keep moving the revision. Either a new trigger re-arms a given-up job, or attempts are not counted while a tracking lease is running.
6. Open questions 5, 6 and 8 must be answered first.

## Limits

These stay after all slices unless a later decision changes them.

- A wrong link between two tracks in one subject is never repaired. The audit keeps reporting it.
- A lasting identity swap between two tracks splits a correct refinement subject (see [How far a tracker switch spreads](#how-far-a-tracker-switch-spreads)).
- A sighting on tracks of two subjects is not placed. If it is off its own subject's track it is detached; otherwise it stays.
- A sighting on no track whose run has no placed member stays in its provisional subject (T06 S4 at +5.49 s).
- Two non-tracked main sightings of one subject that conflict at one instant, where neither is on a track, are reported by the audit and not repaired.
- Between the cleared part of slice 1a and slice 3, V2 and V3 block some correct merges of a subject that already holds a wrong sighting (open question 7).
- Embeddings without an observation id cannot follow a sighting-level move.
- A demoted key name stays demoted for later sightings of that name in the episode.
- A subject that spans two episodes of one incident is repaired per episode; its sightings in the other episode are not judged against these tracks.

## Test plan

Unit tests with synthetic fixtures. `tests/test_scene_association_gate.py` exists from the cleared part of slice 1a; `tests/test_scene_repair.py` comes with slice 3.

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
| A writer between compute and apply: a new sighting, an incident merge, an operator split. The apply does nothing and the job is retried. | Guard | 3 |
| The job survives a restart; a job that always fails gives up after 8 attempts and is counted. | Trigger | 3 |
| After a repair: alert decisions of every event name current subjects; no outbox row in demand or eager mode; an event that did not allow a notification does not allow one after the repair or after the next notifying change; the hidden set is recomputed. | I7, I9 | 3 |
| A subject spanning two episodes. | Limits | 3 |

Existing suites to run with every slice: `tests/test_scene_associations.py`, `tests/test_scene_incidents.py`, `tests/test_scene_alert_decisions.py`, `tests/test_demand_tracking_notifications.py`, `tests/test_scene_write_plans.py`, `tests/test_object_classes_store.py`, and `scripts/verify-architecture.sh static`. Three of them are listed in `tests/ci-nightly-only.txt` and are not run on pull requests: `test_scene_associations.py`, `test_demand_tracking_notifications.py` and `test_scene_alert_decisions.py`. They are run by hand for each slice. New gate tests are fast and are assigned to the pull-request scene group.

Cost checks: a plan test for each new statement; the T08-size batch for each slice's budget.

Live validation after slices 1, 3 and 4 repeats the method of the build test on new incidents: wrong merges, subjects holding two objects, wrong hides, subject counts before and after tracking, the refusal counts and the lock figures from `./survngctl status`.

## Risks

- False vetoes add duplicates. The 0.3 threshold of V3 has one correct sighting at 0.34 in the test data, so the margin is thin. The counters and the next live test decide whether it holds.
- The clock rule removes a comparison that was invalid but sometimes protective (open question 11). If a path proposes a join between a person's subject and another person's untrusted live-only sighting, the join check no longer refuses it. No path at this commit proposes it in the 12 scenarios the code review ran `[review]`. With the held part, path 4 keeps comparing an untrusted live sighting with main sightings in its frame, and a main sighting stamped in the frame is in any case the nearest place there.
- Held part: when an untrusted live sighting arrives first and a track's first sample comes within 2 s at its place, the two are joined, as option (a) of question 1 accepts; the track then follows its alias. A wrong attachment of this kind remains possible.
- The repair replay omitted the neighbour and rival tests. The implemented rule keeps them and will move fewer sightings than 173.
- Tracks are the anchors. A wrong track makes wrong moves that look justified. The effect is bounded as described, not removed.
- The eligibility pin rests on a reading of `_scene_alert_enabled` and the entry rebuild, not on a test, and the code review found it incomplete (slice 3 blockers 1 and 2). Slice 3 must prove it with tests in both modes before any automatic move is enabled.
- A busy incident can keep moving the revision. The trigger at the end of the analysis job, the backoff and the attempt limit bound the cost; a counter shows repairs given up.
- Why four refinement-only subjects were not joined by path 8 in the test is still unknown; the join check does not explain it. `[page data]` One hypothesis: they hold sightings below the display threshold that fit no track; path 8 requires every stored sighting to fit. `[review]` The refusal counters show whether a join was attempted at all.
- Eager mode was not exercised by the live test. Its batches arrive while the incident is live, in a different order.

## Open questions for the owner

Answered on 2026-12-19: the owner accepted every recommendation below. Question 2 was later changed: after the replay of slice 1b the owner kept 45 s. For questions 1 and 10 that means checking geometry trust first, then option (a) of question 1 for the held part of slice 1a; (b) or (c) is decided only if the geometry check does not remove the problem. Question 11 is (a), and question 12 is (a).

1. Untrusted live sightings. Every live-only duplicate and wrong merge (b) involve the two cameras whose live geometry is untrusted. Before tracking, 44 of 59 (T08) and 14 of 19 (T09) untrusted live sightings sat in subjects with main sightings; they were placed there by position. `[page data]` Options:
   - (a) An untrusted live sighting may be attached to a main subject by place within the 2-second direct window, in either arrival order, and a glimpse claim may still take it. It never extends a main subject beyond that window, never links two main subjects and never vetoes. Cost: a wrong attachment remains possible within 2 s; subject counts stay about as today.
   - (b) Strict: never matched by place, and a live-only untrusted subject is hidden when exactly one main-recording subject of its label is present within 1 s.
   - (c) Strict, with one "seen by the live check, place unknown" entry per label and camera.
   - Cost of strict without a new presentation: 38 of T08's 44 and 10 of T09's 14 such sightings have nearby main sightings only from the same or a later event, so they would be stored first and stay alone. Listed subjects before tracking would go from 45 to about 83 in T08 and from 14 to about 24 in T09. `[review]`; the storage order is inferred from event ids.
   - The first draft's restriction of glimpse claims to main-recording glimpses is withdrawn; any such restriction would be part of (b) or (c).
   - Recommended: (a) for the held part of slice 1a; decide between (b) and (c) only if question 10 does not remove the problem.
2. The demand-tracking rule (slice 1b). Today 45 s, narrow, or as eager; see [the table](#the-demand-tracking-rule-held-slice-1b). Recommended: narrow. It changes on-demand results only where a stored subject has less than 1 s of history or did not stay put. Superseded (owner, 2026-12-19, after the replay): the replay showed narrow fusing two people on a track identity switch, so demand tracking stays at 45 s.
3. Stored incidents. Leave them as they are, repair them in a rate-limited background pass, or offer a maintenance command? Recommended: leave them until slice 5, then a command.
4. Tracker identity switches. Accept the bounded effect of a short switch and the stated limit for a lasting swap, or add track division at discontinuities as a later slice? Recommended: accept for now; revisit with live counts after slice 3.
5. Notifications after a regrouping. Recommended: never raise, by the mechanism in [Alerts and notifications](#alerts-and-notifications): no outbox row from a repair in either mode, and newly notifying eligible outcomes are marked retrospective. Please confirm the mechanism, including the wider meaning of the retrospective mark and that the mark is permanent.
6. Two-step update. From slice 3 the subject list changes in two steps after tracking finishes (sightings stored, then regrouped a moment later). A correction form opened between the steps gets one conflict and must be reloaded. Acceptable? Recommended: yes.
7. Blocked correct merges before slice 3. With the cleared part of slice 1a, a subject that already holds a wrong sighting can no longer be joined to its own track's subject; it stays as a duplicate until the repair exists. In the replay this is 1 of 24 correct merges (T08 before-S2, 42 sightings, 2 of them wrong). Options: accept until slice 3; or relax V3 (refuse only when at least half of the bracketed sightings are off the track). Recommended: accept; the blocked merges were putting a wrong sighting into a track's subject.
8. Live-only remainders. Per-sighting moves take a refinement subject's main sightings to the track's subject and leave its untrusted live sightings behind as a live-only subject (10 in the replay). They would be listed unless the hiding rule covers them, and hiding never covers an untrusted sighting. Options: leave them listed; let live sightings follow their subject's main sightings when all of those went to one subject, without a place test; decide with question 1. Recommended: follow without a place test, since the sighting was already in that subject and the move adds no positional claim.
9. Classifier ignore marks on a join. `object_classifier_ignored` is keyed by subject and is not moved today. Options: the retained subject's marks only (the duplicate's are dropped); or the union. Recommended: the union, so an operator's "ignore" survives a join in either direction.
10. Geometry trust. Is fixing the alignment of the two cameras with untrusted live geometry a cheaper lever than a strict I3? Trusted geometry would let hiding cover their live-only subjects and would make option (a) of question 1 safe enough. Recommended: check this before choosing (b) or (c).
11. Live against main in the join check. The cleared part no longer compares a live sighting with a main sighting at one timestamp. On the test's pages that stops refusing 6 subject pairs: 3 of one vehicle (wanted) and 3 of two different people in T08, each through a live-only sighting with untrusted geometry. The code review found no path at this commit that proposes a join of those three pairs; path 4's same-frame test keeps them apart. `[review]` Options: (a) keep full clock separation in the join check, on two conditions: the store test that fixes the two-subject result (added), and a replacement for path 4's protection in the same change that makes path 4 tell the clocks apart; (b) keep the old comparison for people only, which keeps some false refusals, because a walking person can move half a box width in a second. A rule tried on the page data, a live box against the other side's track within 1 s, refuses only 1 of the 3. Recommended, and recommended by the code review: (a). The replacement itself is decided with question 1.
12. Eligibility after an operator's separate (slice 2). Separating a sighting can leave a live legacy decision standing alone in the new subject, where no explicit decision supersedes it, and the event then becomes eligible. Options: (a) allow it on the page and in later notifications, because the operator has said the sighting is another object and the superseding decision was never about that object, but send no notification for the rebuild itself; (b) pin it as for automatic regrouping (question 5), so a correction never raises eligibility. Recommended: (a).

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
