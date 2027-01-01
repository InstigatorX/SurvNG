# Incident evidence data path

An incident is a durable episode of observed activity, potentially spanning
multiple cameras. Scene membership, evidence certainty, and notification policy
are independent. An object outside an alert zone remains part of the scene.
This page covers how evidence is acquired, stored and served. The rules an
administrator tunes (zones, stationary objects, the parked-car double-check,
review verdicts, thumbnails) are summarised in [Incident rules](incident-rules.md);
the guide page is [Incidents](guide/incidents.md).

## Acquisition and evidence

Camera and motion notices request detection. Scene discovery also samples one
full-scene frame per detection-enabled camera when continuous motion analysis
has seen localized change (including sub-threshold and stationary foreground)
since the previous sample, at most every `detector.scene_discovery_interval_seconds`,
and otherwise every `detector.scene_discovery_heartbeat_seconds`. Cameras
without continuous analysis keep the fixed interval.
Discovery is not a durable job: each camera holds only its newest sample in
memory, and the refinement worker analyzes it only when no durable detection,
verification or cover work is due. Samples older than 60 seconds are dropped.
Sampled capture frames are copied into a bounded four-frame buffer; the worker
analyzes the matching retained frame without waiting for recording
finalization, and its actual capture time and generation remain attached to the
observations.
Acquisition is independent of events. Every discovery result is retained in the
acquisition ledger, including successful empty samples and failed attempts.
Objects do not establish activity merely by appearing in a detector's output.
Candidates that can still establish an incident enter a durable confirmation
queue without requiring an incident. A discovery frame whose boxes are all
outside the establishing zones stays in the ledger and does not schedule that
recorded pass. Failed analysis still requests confirmation.
Unchanged observations enrich an existing episode without extending its
activity clock or reopening it.

Confirmation samples the recorded main stream, keeping each original image's
own time, resolution and geometry. Initially it requests ten seconds before
discovery and five seconds after, including the preceding discovery instant when
available within the bounded window. It waits for recording availability and retries within a
five-minute processing deadline. Overlapping work coalesces into windows of at
most 40 seconds, with at most eight frames per pass. These are processing limits;
they do not define when physical activity ended. Configured playback pre/post-roll
remains separate.

The initial scheduled check is 15 seconds after acquisition. A fresh,
unmerged candidate can run sooner when the planned recording window is
ready. A failed early check preserves the scheduled time. Enqueuing a job
for the future wakes the worker so it can recalculate its next deadline.
Only due work can preempt a speculative check. When detection shuts down,
the camera drains scheduled detections, confirmations and required covers
up to its drain deadline. At expiry, unleased confirmations become incomplete
and unleased required covers become exhausted. An active lease stays with
its owner. Renewal, completion and deferral check expiry after the writer
is acquired.

Recorded detections can consult stationary memory while a check is in
progress. Learning follows a committed event or a complete quiet decision.
An intentional early stop on positive consensus qualifies. Damaged reads,
incomplete coverage and revoked recording clocks cannot teach a location.
For an event with a detection intent, a retry can recover the original
verified observation batch after a failed memory write. Event persistence
and memory learning are separate transactions. If processing stops between
them with no replay, the camera may need an additional sighting.

The activity evaluator requires localized image change against a sufficiently
stable surrounding image, or an independently admitted camera/motion notice.
Label churn, repeated boxes, confidence and alert zones are not physical activity
evidence. Measurements retain their source sample and observation references and
policy version. Associating observations alone never advances the activity clock. This is sampled
evidence, not a guarantee of detecting every action or eliminating every false positive.

Zones decide which of that physical evidence can establish or prolong an incident.
They do not remove observations from an incident that eligible activity already
established. The establishment policy is separate from alert eligibility:
`notifications_enabled` and confidence thresholds are not part of it, and
`alert_eligible` is not the gate. The snapshot records zone name, enabled state,
behavior, polygon, object classes, and depth band, plus `require_incident_zone`.
Replay uses that snapshot. Later zone edits do not rewrite a decision already
recorded for an episode.

An enabled Ignore zone wins where it overlaps an incident zone, including by
object class and by a depth band on an Ignore zone. A depth band on an incident
zone does not reject objects outside that band. With no restricting zones, or
when incident zones are not required, the rest of the frame can still establish
activity. When an Ignore zone exists, or incident zones are required, activity
solely in an Ignore zone or outside every incident zone does not create an
incident and does not move the episode's activity clock. A mix of those two
is recorded as `ineligible_zone` rather than described as ignore-only. The configured
inactivity grace still closes the episode. Ignored observations remain in the
acquisition ledger and, once an episode exists, inside that episode's window.

A camera or motion notice is not spatial evidence. Under a restricting snapshot
it establishes activity only when a retained box on the same camera is in an
eligible zone (`verified_camera_notice`). A notice with no such box, and measured
motion that names no observation, cannot satisfy the restriction
(`insufficient_spatial_evidence`). A notice also cannot override a physical
witness that was measured and found ineligible. A box already known as stationary
scene context does not verify a notice or count as in-place `localized_motion`
when the snapshotted policy ignores stationary presence and enforcement is on
(`stationary_scene_context`), unless it is a person and the snapshot exempts still people (`stationary_person_suppression: exempt`, the default). Movement and arrival still count. A snapshot
without that policy, or with presence set to activity, shadow, or off, keeps
its recorded meaning. Cross-camera association uses the
same rule: the camera being admitted needs its own zone-eligible activity.

A supported decision whose every supporting box is an undecided (or unstamped)
non-person box at the place of a parked subject the scene memory has known long
enough is provisional when the snapshot's `parked_double_check_seconds` is above
zero and stationary presence is enforced. The decision carries `provisional`
(`support_epoch` = the first such look, `hold_seconds`, `deadline_epoch` = support
+ hold + 3 s of analysis grace, and the places). Frames of the same label at the
place within the hold settle it: one showing the subject active, moving on its own,
or off its place confirms it; otherwise one showing it still at the place withdraws
it (`unsupported` / `parked_subject_still_at_place`). A held decision is tracked in
`scene_provisional_establishments`; while an incident has no other supported
decision, `scene_pending_notifications` keeps it queued. A later pass resolves it,
or `settle_scene_incidents` confirms it at the deadline. Withdrawal marks the
incident unconfirmed and removes its unpublished zone alerts. Withdrawal is an
exception to the rule that a later rejection never replaces a supported decision;
it never applies to a decision that was not provisional, and a published incident
is never retracted. The same shaky look again does not reopen a withdrawn decision.

Live detection stores the snapshot on the event. A later ignore-only measurement
does not replace a supported decision or advance last activity. The stored
decision keeps the physical assessment and the zone interpretation
(`establishment_zones_v1` when a snapshot was applied).

The candidate acquisition floor is independent of alert confidence and defaults
to 0.25. Every usable acquired observation is retained before temporal consensus,
zone interpretation, or cover selection. Recorded temporal samples
carry camera/frame time, dimensions, confidence, geometry, source media, and an
association key scoped to their analysis. Object certainty uses
`detector.scene_confirmation_confidence_threshold` (default 0.45), independently
of alert confidence. Candidates outside alert zones and
stationary candidates are retained. Uncertain candidates remain uncertain.

Live frames retain receipt-time provenance and are not represented as exact
recorded timestamps. Recorded observations retain their actual frame time when
available. A missing or failed analysis pass cannot erase preceding observations.
Off-cover boxes never inherit the cover's image reference or coordinate plane.

A weak recorded track can suggest a cover before it has enough evidence
for an alert. Sampling can continue within the original plan and deadline.
A confirmed subject can still proceed while a peer remains uncertain.
When a complete later stage shows no remaining subject for a full
confirmation window, a rescue-only attempt may end without claiming an
early positive.

The temporal decision carries the number of ordinary votes separately
from the number in an incident zone. A confirmed track may cross into a
zone for only one sample. For current standard decisions the writer checks
the exact recorded source, matching model version, label, track, zone,
threshold and vetoes. A representative median remains a display value.
It cannot confer eligibility or cancel a supported raw decision. A
different supporting frame requires authorization for the same track
and zone. Legacy decisions without a vote count keep their existing path.

## Scheduling under load

Each camera can use one helper to check recording readiness. A slow check
holds no candidate lease or shared confirmation slot. A busy camera can
request an extra confirmation alongside its ordinary job. Ready cameras
take turns in FIFO order for one extra slot per process. If ownership
changes, the next worker rechecks the queue. Only an unexpired result for
the identical recording window can skip a probe. A scheduled check works
even if the recording never signalled readiness.

The detection queue marks live events still awaiting their first alert
verdict when they enter the queue. For older rows the same policy reads
the saved job. This lets a waiting validation advance between repeated
route checks once competing watches have been served. First checks,
lease recovery and approaching deadlines keep their existing priority.

Missing frames retain their own decode or inference failure alongside the
overall outcome. A proven gap between stable recordings can end a retry
without treating the missing interval as evidence of absence. Uncertain
recording clocks still require a retry. The scheduler reserves time for a
final read before the deadline.

## Durable model

The event database owns:

- `acquired_samples`, `acquired_observations` and their associations: source
  evidence before incident establishment, including failed and empty samples.
  Analyses with different observations of the same capture retain separate
  sample identities; replay of the same analysis remains idempotent. Activity
  verification counts distinct camera/capture timestamps, not analysis variants.
  Projection preserves each observation's original timestamp and geometry rather
  than substituting the enclosing capture's timestamp. Older persisted sample
  IDs remain readable, with later observations retained as additional analyses.
- `scene_activity_measurements` and `scene_activity_decisions`: append-only
  physical evidence and versioned establishment decisions. A zone-aware decision
  records the physical assessment separately from the zone interpretation and
  the observations that supported or failed establishment.
- `scene_candidate_jobs`, `scene_candidate_seeds`, `scene_candidate_admissions`:
  bounded confirmation work, indexed seed ownership and atomic admission per
  generation. Replayed jobs recover the committed event before inference or
  alerts; late coalesced seeds create a new generation of the same work item.
- `scene_incidents`: stable IDs, revisions, activity interval and lifecycle.
- `scene_episodes`: camera intervals, inactivity boundaries and analysis coverage.
- `scene_activity_handoffs` links episodes joined by a short handoff or motion.
  A delayed observation can change the placement without moving the evidence
  out of its original episode. Manual boundaries disable automatic links.
- `scene_context_subjects` and `scene_context_departures` retain stationary
  sightings and movement at the corresponding locations. A camera commits
  both sets together. Movement invalidates earlier sightings and preserves
  newer ones. Once the bounded departure history fills, older observations
  cannot teach suppression across a potentially forgotten departure.
- `scene_event_membership`: legacy event associations to authoritative episodes.
- `scene_objects` and `scene_observations`: object associations and retained model
  evidence, independent of current event covers.
- `scene_alert_decisions`: notification significance, separate from membership.
- `scene_corrections` and `scene_aliases`: operator history and preserved links.
- Main database migration 7 drops the retired `scene_analysis_jobs` queue,
  its tracking cache, indexes and triggers. It marks pending episode analysis
  as discontinued while preserving recorded gaps and analysis timestamps.
- `scene_notification_outbox`: one pending marker per incident with an
  unpublished change.
- `event_best_cover_jobs`: optional whole-episode cover search
  (`detector.best_cover_pass_enabled`), one row per closed episode, owned by
  the episode's first event. Its state is `pending`, `done`, `skipped` or
  `exhausted`. Each row holds a lease, attempts, a deadline, a reason, and a
  bounded result summary (search source, coverage, detector calls). It is
  presentation only and never schedules security work.

Object association uses unambiguous nearby geometry.
A live-only object joins the recorded object that covers the same place in the
recorded frame nearest to it, at most 0.25 s away, when exactly one fits.
A live frame may be checked twice. The same box found by both checks is one
object.
Ambiguous associations remain separate possible objects. Operator corrections
can label objects, associate/separate observations, and merge/split incidents.
Corrections require the expected revision and execute atomically. Splitting an
association across episodes gives the resulting incidents independent subjects.
Original model labels remain on observations. Overlapping episode windows
retain their own associations to a shared source observation; merging those
episodes coalesces supported subjects without removing either episode’s evidence. Different sightings without
concurrent visibility or corrected identity are marked as uncertain continuity;
summaries count sightings rather than asserting a number of unique people.

The initial camera inactivity grace is 45 seconds. Repeated stationary discovery
does not reset it. An episode whose activity was sampled by the detector is
reported as `sampled`; one with a known gap in its footage stays `incomplete`.

When a camera's detection turns off, nothing new is admitted, but queued
refinement for footage captured before that time keeps running for up to ten
minutes. Anything still unfinished is then closed out.

Confirmed and automatic face matches can connect a moving person across
cameras. Possible matches are investigation leads only. Recorded person
intervals determine travel direction. The matching enabled route supplies
the travel window, with a 45 second fallback when none applies. Each
consecutive change of camera must fit its own travel window. Both
sides require physical activity associated with the person and the camera
being admitted must have zone-eligible activity. Detector-box movement alone
cannot connect them. An ignore-only camera cannot bridge the sightings.

Identity joins require a single matching subject on each side and consistent
identity support across involved camera runs. Projecting the same person
into two episodes of one run does not require a second face. Overlapping person
intervals on different cameras, competing incidents, operator split locks
and historical-to-live joins block the connection. The earlier incident
survives, with its ID as a tie-breaker for equal starts. Absorbed IDs resolve
through aliases. Every retained episode contributes its original activity
clock when the store derives the merged state. Revoking or reassigning the
supporting face can set `identity_review_required` and
`continuity_uncertain`. Reviewers can inspect and split the original
membership even when a supporting sighting falls below display confidence.

Identity refresh checks existing links against intermediate sightings and
configured travel times. The store records current contradictions in
`scene_route_conflicts`. A disputed route sets `route_review_required`
and `identity_review_required`. The review follows the supporting evidence.
An event link follows its episode across a correction. A bookmark for an
absorbed incident still opens the surviving incident. Both owners receive
their updated activity state in the transaction that moves the episodes.

## Presentation and consumers

`GET /api/incidents/{incident_id}` and
`GET /api/incidents/detail?incident_id=...` return the canonical incident.
Legacy `event_ids` links resolve full persisted membership. Multiple supplied
IDs that belong to different incidents return their canonical IDs in a 422
response rather than inventing a new grouping. Filtering and pagination select
incidents without changing their membership. Camera/object/zone/type filters and
pagination run in SQLite before full incident history is hydrated. Facets read
scalar metadata rather than loading every unmatched incident.

The optional `playback_episodes` field groups automatic handoffs into
continuous camera windows. Players use this field when present and otherwise
use `episodes`. Each combined window is anchored to its earliest event and
that event's episode. The server checks the association and the requested
time range. Corrections continue to use the individual `episodes`.

The `scene_objects` inventory covers the complete episode history. Top-level
`objects` and current event images remain source-frame presentation fields for
compatible image overlays; they do not define the scene inventory. A scene
object has supporting observations and visibility times. A selected cover is
only a view of the evidence. Activity describes observed position/zone changes
and the last retained sighting; it does not infer disappearance from missing footage.

Each scene object also carries `visible_intervals`: runs of its observations per
camera episode (`camera_id`, `episode_id`, `start_at`, `end_at`, `state`,
`observation_id`, `last_observation_id`, `observation_count`, `zones`). A silence
longer than 60 s starts a new interval, because sampling never establishes
presence between sightings. `state` is `moving` or `stationary` from the
activity attribution (`activity_role`), with box overlap only as a fallback for
evidence without one, and `observed` for a single sighting. The server computes intervals
before notification payloads trim observations. The incident page uses those
intervals to show a sighting’s path and select recording segments for playback.

Playback advances chronologically through camera episodes in 15-minute chunks.
The existing event MP4/HLS routes accept `episode_id`, `start_epoch`, and
`end_epoch`; the server verifies episode membership and bounds and uses a distinct
cache identity per chunk. Empty pre/post-roll remains inside the playback window.

`GET /api/incidents/observations/{observation_id}/snapshot` serves the retained
supporting image with its own source geometry. Missing or expired images return
404 while observation metadata remains inspectable. Retention clears evidence
references and advances the scene revision; cover replacement does not delete
another object's supporting image.

Incident detail includes an establishment explanation, separate from its alert
explanation. Observed objects and activity start collapsed. Larger retained
analyzed images can become the representative image; their own detections supply
the overlays. An additional main-stream image never inherits another frame's boxes.

The representative event is ranked by what its own picture shows: detections
on that frame at or above the display threshold. Detections an event keeps
from other frames (`snapshot_visible` false) and below-threshold candidates do
not rank its picture while it shows a detection. An event whose picture shows
an incident subject (not excluded by zone or confidence policy, nor attributed
as stationary scene context) ranks first and an event with no picture last.
Between them come an event that detected a subject on another frame, then one
whose picture shows only other detections, then one whose picture shows none,
ranked by all its detections. When the representative
event's picture shows no detection, a retained observation image that does
becomes the cover: one of an incident subject first (not excluded by zone or
confidence policy, not stationary scene context), then the largest. Recorded
refinement does not replace a picture that shows a detection with a frame
that shows none; the event keeps its picture, the frame is discarded, and the
refinement's detections are stored as not visible on the kept picture. The incident
list and incident detail apply the same rule.
Source dimensions and capture time remain visible in evidence details.

The Observations workspace uses `GET /api/observations` with a bounded day/window,
camera/status filters and pagination, plus `GET /api/observations/{record_id}`.
Pending, unsupported and incomplete acquisitions stay accessible without appearing
as newly established incidents. Capacity exhaustion or missing video is unresolved
coverage, never a finding that nothing happened. Observation thumbnails use cached
resizing; opening the original preserves its native resolution.

`POST /api/incidents/{incident_id}/corrections` accepts `expected_revision` and
one of `label`, `associate`, `separate`, `merge`, or `split`. Merge also requires
expected revisions for its source incidents. Conflicts return 409. The existing
API security boundary requires admin scope for these mutations.

Review verdicts are operator feedback, not evidence (their meaning is in
[Incident rules](incident-rules.md#review-marks)). `PUT
/api/incidents/{incident_id}/review` with `{"verdict": "reviewed" | "keep" |
"nothing_here" | null}` records or clears one verdict per incident in
`scene_incident_reviews`, with the incident revision it was given at; `GET` on the
same path reads it, including `changed_since_review` once later evidence advances
the revision. A verdict never changes observations, establishment, corrections or
the incident list; "Nothing here" does not move an incident to Observations.
`GET /api/incidents/review-queue?day=&time_zone=` lists the day's listed incidents
in list order (newest first) with their verdicts and `total`, `reviewed`, `kept`
and `remaining` counts. The PUT requires admin scope like corrections.

`GET /api/incidents/{incident_id}/title` returns an optional provider-worded
title when `audit_ai.enabled` and `audit_ai.incident_titles_enabled` are on
(the latter is off by default): `status` is `disabled`, `skipped` (no usable
visual or detector evidence), `ready` (with `title`, `revision`, and `current` false while an older
wording is kept for up to a minute) or `failed` (with a `reason`). The provider
receives detector facts, resolved object classifications, zone transitions and
up to eight chronological evidence images. Up to two images can come from
possible cross-camera matches. Each frame carries a camera and relative time.
The prompt includes names already associated with this incident and records
whether SurvNG confirmed or automatically matched each name. Names describe
incident-level presence. Object classifications carry their own confirmation
status and stay attached to the corresponding object.

SQLite stores successful titles and reviews with their incident revision.
Canonical incident detail and list responses carry the latest saved AI title
so the first render can use it. After a correction or other revision change,
the previous review remains available while an updated review is generated.
The built-in title supplies the heading until the incident has a saved AI title.

Search, assistant investigation, recording views and notifications resolve the
same canonical scene. The semantic index can reference retained
observations independently of current covers. Image/model unavailability remains
explicit; metadata membership does not claim a vector exists for every object.

### Whole-episode cover

With `detector.best_cover_pass_enabled`, a closed episode's cover can be
improved. The pass samples the window uniformly at a low rate
on cheap frames, then runs the detector on at most
`detector.best_cover_max_frames` of them. It saves only the verified winner,
read from the main recording at full detail.

One cover job serves a continuous camera window, including its automatic
handoffs. The entire window must close before analysis. Promotion checks
the incident and its revision again so an intervening split invalidates
the old selection.

It is a uniform sampler, not a motion-guided one. Per-sample foreground
size and position are not retained after the fact:

- The continuous-analysis ring holds seconds.
- The accepted-sample history is in memory only.
- The durable EMA route cache keeps only boxes, without area. It expires
  after ten minutes and records only in the `camera_rescue` and `adaptive`
  trigger modes.

Promotions are revision- and lease-checked and commit with `notify`
off: the browser and indexes update, MQTT does not. Missing main footage is
reported as incomplete; a substream-only camera is reported as `skipped`. See
VIDEO_PIPELINE.md, "Whole-episode best cover".

Notification schema 3 carries the complete object roster and separate alert
decisions. It contains representative evidence per object; full frame history is
available from canonical detail. The outbox holds one pending marker per
changed incident; the incident lifecycle builds the newest snapshot at
publication time, so superseded revisions are coalesced rather than replayed,
and acknowledges only after successful delivery. MQTT is only a
transport; it does not construct incidents. Consumers deduplicate by incident
ID and revision. A crash after delivery but before acknowledgment may replay a
revision. Historical identity enrichment, cover refreshes and background name sync do not
emit new alerts. A pending publication on an absorbed incident transfers
to the survivor, including when a background update caused the join.

For new automatic rollovers, `scene_alert_rollovers` records one link
between consecutive analysis episodes. Alert lookup traverses those links
and camera handoffs inside the current incident and camera. Only the first
matching zone, label and notification state needs a new fact. Previously
queued facts and their frozen settings survive. No link is inferred for
pre-upgrade locked episodes. A manual split removes automatic continuity
on that incident. A manual merge ends it for the absorbed episodes.
Existing fact IDs and per-episode uniqueness remain unchanged.

## Scope of "all objects"

"All objects" means all retained detector observations in analyzed evidence.
Sampling, unavailable recordings and detector uncertainty remain visible;
SurvNG does not claim to recognize every physical object.
