# Incident rules

This page states the rules behind the [Incidents](guide/incidents.md) guide page:
what establishes an incident, how zones and stationary objects affect it, what
review marks mean, how the gallery filters combine, and the thumbnail settings.
Storage, tables and API payloads are in
[Incident evidence data path](incident-evidence-data-path.md).

## What establishes an incident

A detection on its own does not create an incident. SurvNG keeps every
detection as an observation, then checks recorded frames around it for
physical activity: localized image change against a stable surrounding image,
or a camera or motion notice that the zone rules accept. Label changes,
repeated boxes and confidence are not activity.

Zones then decide whether that activity may open or extend an incident:

| Situation | Result |
| --- | --- |
| No Ignore zones and incident zones not required | Activity anywhere in the frame counts. |
| Activity only inside an enabled Ignore zone | No incident. The episode's activity clock does not move. |
| Incident zones required, activity outside every incident zone | No incident. |
| Ignore zone overlaps an incident zone | The Ignore zone wins, by object class and depth band. |
| Camera or motion notice with Ignore zones or required incident zones | Counts only when a box on the same camera is in an eligible zone. |
| Activity in an eligible zone | Incident. It still lists every object of that camera episode, including ones in Ignore zones, stationary ones and uncertain ones. |

Notification settings and alert confidence do not take part: turning
notifications off for a zone does not stop it creating incidents. Each
decision stores the zone settings it used, so later zone edits do not rewrite
past incidents.

An incident closes after 45 seconds without activity on a camera. Unchanged
stationary objects, recording padding and background observations do not keep
it open. A new incident can start on the same camera during those 45 seconds.

- SurvNG checks all confirmed activity in the window for a matching class
  and incident zone. The class comes from the detector's own observation
  and is paired with the zones recorded for that observation. Full-frame
  detections without named zones can match by class. A match suggests
  continuity but cannot prove identity. If two single tracks have the same
  latest capture time and their recorded paths do not overlap, keep them
  separate even when their labels and zones match.
- Within 10 seconds of confirmed activity, a passenger can step out in the
  vehicle's zone or a subject can cross into another zone. When the class
  and named zone both differ, the events stay separate. Missing class or
  zone evidence still permits a short handoff. Neither a late trigger nor
  an empty frame can supply a handoff. A zone alone cannot link distant
  paths across a class change. For two single tracks with usable recorded
  boxes, the gap must be at most the larger box width horizontally and the
  larger height vertically. This check does not rule out a moving subject
  returning to the same zone within the 45-second activity window.
- When only one incident is a candidate, motion without a qualifying object
  can continue activity in the same named zone. For example, more movement
  on the road can extend a vehicle incident. After a quiet period, a person
  crossing the lawn starts a separate incident.
- When several incidents are nearby, matching evidence takes precedence
  over a short handoff. Competing handoffs stay separate unless one new
  sighting falls between two unambiguous sightings and shares the named
  zone with one and the class with the other. For example, a late report
  can place a passenger by a car before the passenger crosses the lawn.

Late confirmation can still join two incidents when the recorded activity
matches within the 45-second window. Timing alone cannot merge existing
incidents. For example, when two unrelated incidents already exist and a
late third subject is close to both, it stays separate. On a merge, the
earlier link stays valid and the newer one redirects to it. Older camera
notices that predate zone policies retain their original grouping behavior
with one another.

A short handoff or motion extension stays reversible. If an earlier
observation arrives or a recorded pass identifies a different object,
SurvNG rechecks the affected camera episodes in capture order. Each episode
keeps its evidence, event links and alert IDs. A published alert is not
queued again when its episode moves. Manual boundaries, operator corrections
and confirmed identity associations take precedence.

Playback, speech matching and cover selection use one continuous window
for episodes joined by that automatic handoff. The correction view retains
individual episodes. Existing incidents keep their original episode
boundaries when you upgrade.

Across cameras, an accepted face can connect a single moving person when
the recorded sightings fit the travel window. A later face correction can
flag the link for review. A newly identified sighting between two cameras
can also expose impossible travel. SurvNG flags the existing link and
prevents further automatic joins through that disputed route. Removing the
contradicting evidence clears that warning. Operators can inspect the
evidence and decide whether to split the incident.

SurvNG divides prolonged activity into 15-minute analysis episodes. Crossing
that boundary alone does not issue another alert for the same class and
zone on a continuing camera visit. A separate visit or a newly eligible
zone can still alert. Splitting episodes manually ends that automatic
suppression, even if the operator later merges their incident pages.

## Things that don't move

These settings sit under **Admin → Detection → Object Detection → Things that
don't move**, and per camera on the camera's Motion/Object tab (where each also
offers "Use global setting"). They apply without a restart.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Parked and fixed objects** | `detector.object_activity_attribution` | `enforce` (Enforce) | Learn objects that keep sitting in one place. Enforce ignores them; Shadow records what would have been ignored; Off does not learn. While Off, the three settings below have no effect. |
| **When a learned object is just sitting there** | `detector.stationary_subject_presence` | `ignore` (Ignore it until it moves) | `activity` (Count it anyway) lets a parked car raise incidents just by being in view. |
| **People standing or sitting still** | `detector.stationary_person_suppression` | `exempt` (Always count them) | `suppress` (Ignore them like a parked car) treats a still person like a parked car. Only the `person` label is affected. |
| **Double-check a parked car before alerting** | `detector.parked_double_check_seconds` | `5` | 0 (Off), 3, 5, 10 or 30 seconds. See below. |

Anything that moves, arrives or leaves always counts.

SurvNG learns a stationary location only from accepted evidence. If an
earlier recording finishes after a later one, the camera still uses the
times of the observations. Movement clears the old sightings at that
location, and a subject that settles there later starts a new history.

### How long before an object is ignored

An object becomes "known" scene context only after it has been seen at the
same place for a minimum time, set by **Stationary object policy**
(`motion_qualification.stationary_object_tolerance`):

| Stationary object policy | Value | Known after |
| --- | --- | --- |
| Strong | `high` | 3 minutes |
| Standard (default) | `balanced` | 5 minutes |
| Light | `low` | 10 minutes |

Until then a newly parked car is treated like any new arrival and can raise
incidents on each trigger. A known vehicle that is partly hidden, for example
by someone walking in front of it, is still recognised as the same vehicle when
its box lies within the remembered box, shares three of its edges, shows at
least half of it, another detection covers the hidden part, and the vehicle
was seen whole and still within the last 3 minutes.

### Double-check of parked cars

Snow, rain or a porch light switching off can make a known parked car look
like activity. When the only support for an incident is such a car at its own
place, SurvNG holds the incident for the double-check time:

- a later frame showing the car still in place drops it: the incident is
  marked unconfirmed and its unpublished alerts are removed;
- a frame showing the car moving or gone publishes it at once;
- with no clearer look, it is published when the time runs out (plus 3 s of
  analysis grace).

People, new arrivals, anything seen moving, and incidents with any other
support are never held. It applies only while Parked and fixed objects is
Enforce and the second setting is Ignore it until it moves. HomeKit motion
still triggers at once, and a published incident is never taken back.

## Observations

Activity that was seen but did not become an incident stays under
**Observations** (`/observations`), by day, camera and status:

| Status | Meaning |
| --- | --- |
| Awaiting confirmation | More evidence is being checked. |
| Activity not established | The observations did not show activity in an eligible place. |
| Analysis incomplete | Missing video or busy inference capacity stopped the check. This does not mean nothing happened. |
| Established incident | The observations belong to an incident. |

**Motion Audit** (Admin → Observe) holds diagnostic motion samples that did
not become incidents; use it for tuning sensitivity, not daily review.

## Review marks

Review verdicts are feedback, not evidence. They are shared by all users and
need an administrator to set.

| Verdict | Stored value | Effect |
| --- | --- | --- |
| Reviewed | `reviewed` | Listed under **Reviewed**. The mark on a gallery picture sets and clears this verdict. |
| Keep for later | `keep` | Still listed under **Unreviewed**, so it stays in the default gallery. Counts as decided in review mode's progress. |
| Nothing here | `nothing_here` | Listed under **Reviewed**. Does not change the incident or its evidence, and does not move it to Observations. |

If new evidence arrives after a verdict, the incident is flagged as changed
since review. **Mark all shown** sets Reviewed only on loaded incidents that
have no verdict, and clears only Reviewed verdicts, never Keep for later or
Nothing here.

## Gallery filters

- Values ticked within one list match any of them; different lists narrow
  each other.
- **Confidence threshold** keeps incidents with at least one detection at or
  above it; with objects ticked, one of those objects must reach it.
  Motion-only incidents have no confidence and stay listed when Motion is shown.
- **Class** lists classes an [object classifier](object-classifiers.md) named
  in the days shown, narrowed to classifiers for the ticked objects.
- **Zones** lists zones of the ticked cameras in incidents with the ticked
  objects and classes. **People** lists named people seen in those incidents.
  A value already ticked stays listed so it can be cleared.
- **Describe what to find** is a visual search over objects only, so showing
  Motion ends it.
- A **Range** covers at most 31 days, with presets for 3, 7, 14 and 30 days.

The API parameters are in [HTTP API](http-api.md).

## Incident thumbnails

Under **Admin → Storage & Retention → Media**:

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Incident thumbnail object focus** | `incident_thumbnail_object_focus` | `off` | `off` (full frame), `auto` (crop to the detected objects) or `button` (a focus button on cards that support it). |
| **Object focus zoom** | `incident_thumbnail_object_focus_zoom` | `1` | 0.25 to 5.5. 1 fits the objects with padding; lower shows more context, higher zooms tighter. Also used by Smart Search results. |
| **Show detection boxes on incident thumbnails** | `incident_thumbnail_annotations` | off | Draws stored boxes on compact thumbnails in Incidents and Live. Independent of focus. |

Focused thumbnails are cropped on the server from the full-resolution
snapshot, padded to favour the whole subject, widened with background to the
tile shape, and resized near tile size. Zoom is capped so distant detections
are not cropped into blur. The incident page shows a light preview first and
loads the original behind it for sharp zoom.
