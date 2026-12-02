# Incidents

**Incidents** answers: what happened, who or what was present, and which camera views belong together?

An incident contains a complete inventory of observed objects across its camera episodes. Objects remain included when they are stationary, in an Ignore zone, uncertain, or absent from the cover image. Notification rules control alerts separately. Turning notifications off for an incident zone does not stop that zone from creating an incident.

A detector observation does not, by itself, establish an incident. Periodic
discovery first retains observations, then checks surrounding recorded frames for
physical activity. Zones then decide whether that activity can open or prolong
an incident. Activity that is only inside an enabled Ignore zone does not.
Activity in an eligible zone on the same camera does, and the incident still
contains the rest of that camera episode, including ignored objects. A camera
or motion notice needs a detection in an eligible zone when Ignore zones or
required incident zones are configured; the notice alone is not enough. The
incident explains which evidence established it, separately from why an alert
was sent.

## Browse incidents

**Incidents** opens on a gallery of the selected day. Each picture carries the camera name and the date
and time at its upper left, icons for the observed objects at its lower left,
and a review mark at its upper right.

![The incident gallery with its filter pane](images/incidents-gallery.png)

*The pictures in this illustration are drawn stand-ins for camera snapshots.*

- **Per row** sets how many incidents share a row, from 2 to 8. Pictures grow or
  shrink to fill the row, and SurvNG remembers the setting in this browser.
- There are no pages. Scroll down and the next incidents of the day load as you
  approach the end. The footer says how many are shown, and at the end of the
  day offers **Earlier** to step to the day before.
- Arrow keys move between pictures; Enter opens the one in focus.
- Check the mark on a picture when you have looked at the incident; uncheck it
  to clear. It records the same **Reviewed** verdict as review mode, is shared
  by everyone, and needs an administrator. An incident kept for later stays
  unchecked.
- The gallery opens on **Unreviewed** incidents. A marked picture steps back and
  leaves the list at the next refresh; turn on **Reviewed** in the review filter
  to see it again.
- **Mark all shown** sets or clears the mark on the incidents currently loaded
  in the gallery, after a confirmation. Scroll first to include more. Marking
  leaves alone incidents already decided or kept for later; clearing removes
  only Reviewed marks, never Keep for later or Nothing here.
- Select a picture to preview that incident in the same overlay the Live page
  uses: play it, open the full incident, or close it to return to the gallery.
- A link to one incident, such as **Open in the incident list** on an incident
  page, a notification without its own incident page, or an assistant answer,
  opens the gallery on that incident's day with the incident's preview open.
  Closing the preview leaves the gallery.

On a phone the gallery shows one picture per row with the same marks, loads as
you scroll, and opens an incident's own page when you select a picture.
**Filters** opens the same lists and the confidence threshold.

Filters sit in a pane left of the gallery:

- **Objects** or **Motion**
- **Unreviewed** and **Reviewed**. Turn both on to see every incident.
- Search (describe what you are looking for). Matches follow the camera,
  object, zone, people, review and confidence filters.
- Day
- Cameras, object types, zones and known people. Each is a list of checkboxes:
  check any number, and an incident matches when it has any checked value.
  Nothing checked in a list means all of them. Different lists narrow each
  other, so two cameras and one zone shows that zone on either camera. Zones
  and People start collapsed; select a heading to open its list.
- **Confidence threshold**: keep incidents with at least one detection at or
  above the chosen confidence. With object types checked, one of those objects
  must reach it. It does not apply to motion-only incidents.

Open an incident to see:

- The representative snapshot
- All observed objects, their visible intervals, and supporting evidence
- Camera episodes and analysis coverage
- Corrections for labels, object associations, and incident boundaries
- Related activity nearby in time
- Actions to jump into Timeline at the same moment

Deferred extra analysis can process retained incident recordings even after camera
detection is switched off. Tracking must remain enabled and the camera worker
must be running. Missing or expired footage remains unavailable; saved evidence
and completed analysis remain visible.

## The incident page

Opening an incident on a phone, or from a notification link, shows the incident
page. Its title is built from what was observed, for example *Car arrives, person
walks to Front Door*. Administrators can optionally have the AI provider word
titles instead; see [AI incident titles](assistant.md#ai-incident-titles-optional).

- **Player.** The incident opens on its best frame with every object's box.
  **Play incident** plays each camera episode in order. Scroll over the
  picture to zoom in (up to 6x), drag to move around, and double-click to go
  back to the whole frame. Where the camera has zones, **Zones** in the lower
  right of the picture draws them over it. **Snapshot** beside it downloads
  the incident's saved snapshot at full size. It is greyed out when the
  incident has no saved snapshot. Click an object's box on the picture to
  select that sighting and open its **Find similar**, the same as the sighting's
  own **Find similar** button. Uncertain objects open their correction instead.
- **Storyline.** Closed until you open it, and it stays as you left it in this
  browser. One lane per camera episode on a shared time axis, with a bar for
  each object's visible interval: people blue, vehicles amber, uncertain objects
  dashed violet. A stationary stretch continues the same bar in a muted color. A
  gap in a bar means the object was not observed then, not that it left. Click a
  bar to jump to that camera and moment.
- **Sightings.** Cards show each track's first camera and time, including
  stationary, ignored-zone and uncertain tracks. Select a card to focus the
  frame and storyline. The selected sighting's details and actions sit beside
  the player on desktop and directly below it on phones. Select **Clear selection**
  to return to the full incident.
- **Why this is an incident.** With nothing selected, the panel explains which
  evidence established the incident, whether the alert policy's criteria were
  met (a policy decision), and any known gaps in the recording analysis. A
  camera view whose recording has not been analyzed is named on a button,
  such as **Front Door analysis pending**: select it to start the analysis.
  One press starts every such view of the
  incident. Opening an incident starts nothing by itself, including in
  on-demand mode: the button is how analysis is asked for. Views that are queued, running or ended incomplete say so; analysis
  that has already run is not repeated. Open
  **Activity, alert policy and corrections** for per-camera coverage and the
  observation picker.
- **Corrections.** Selecting an uncertain object offers corrections for that
  object only: confirm its label, change it, or mark it as the same object as
  another one. Other objects offer the same through **Correct this object**. The
  full correction set, activity list and alert policy details remain under
  **Activity, alert policy and corrections**.
- **Replay analysis.** Chooses how the recording is drawn while it plays:
  **Clean**, **Tracks** (stored object tracks, with how much of the recording
  tracking covered, the time it analyzed through and its frame rate), **AI**
  (detection run on the frames as they play) or **Depth** (detection with
  monocular depth: **Both**, **Boxes** or **Heatmap**). Tracks is off when the
  recording has no stored tracks, and Depth when depth estimation is not set
  up. Choosing a mode never starts incident analysis.
- **Related incidents.** Incidents near this one in time that look alike,
  share a route or are linked. They are looked up only when you open the
  section. Select one to preview it; close the preview to come back.
- **Cross-camera trace.** The matches for this incident on other cameras, in
  time order, with how strong each match is (a face, or a visually similar
  appearance). It is looked up only when you open the section, and it does not
  use the assistant. Select a match to preview it.
- **Technical details.** The boxes on the picture shown, in detection-frame
  pixels; the event count, the trigger, additional motion updates, the duration,
  the start and end times, and the loaded picture's size.
- **Ask assistant.** Opens the assistant with this incident as its context and
  asks it to analyze the incident. The assistant panel appears on this page
  only after you ask. Viewers, who have no assistant, do not see the button.
  Asking the assistant does not start the incident analysis described above.

### Review mode

**Review mode** (administrators) adds one bar to the same page: how many of the
day's incidents are left, and three verdicts.

| Verdict | Key | Meaning |
| --- | --- | --- |
| Reviewed | E | You looked at it. |
| Keep for later | F | Come back to it; it is still counted as decided today. |
| Nothing here | X | Not worth attention. Feedback only: the incident and its evidence are unchanged. To fix what the evidence says, use corrections. |

A verdict moves to the next incident without one. **J** and **K** move to the next
and previous incident without deciding. Shortcuts work only in review mode and
never while you are typing in a field. If new evidence arrives after a verdict,
the incident is marked as changed since review.

## Progressive pictures

Snapshots often load a lighter preview first, then a sharper original when you zoom. That keeps browsing responsive on slower links.

## Thumbnail object focus

Under **Admin → Storage**, you can crop compact incident thumbnails to detected objects:

- **Off** keeps the full frame (default)
- **Auto** crops thumbnails to the object union
- **Manual button** shows a focus control on cards that support it

**Object focus zoom** (0.25–5.5) tightens or loosens that crop. `1` fits objects with padding; values below `1` show more context (useful for distant tiny detections); values above `1` zoom tighter. Detection-box overlays are a separate checkbox and do not need to be on for focus/zoom.

Focused compact thumbnails are cropped from the **full-resolution snapshot on the server**, then resized near the tile size — so the client downloads a small crop instead of a large full-frame JPEG. Padding favors showing the full subject (head/feet often sit outside detection boxes). The crop expands with background to match the tile aspect (16:9 in lists, 16:10 in card previews) so tiles stay uniform without letterboxing. Zoom is capped so SurvNG does not over-crop distant detections into empty blur.

## Detection boxes, tracks and AI overlay

In the incident preview, **Tools** turns on detection boxes, stored object
tracks and an AI overlay while the recording plays. On the incident page,
**Replay analysis** offers the same, plus depth replay. Stored object badges may
also show an estimated distance when representative-frame depth enrichment was
available. These values are monocular estimates; use them as scene context
rather than precise measurements.

## Example review flow

1. Open **Incidents**.
2. Filter to `Front Door` and object `person`.
3. Open the latest incident.
4. Confirm the picture matches what you expect.
5. Play the incident. The recording opens on the incident page, already at the incident, and you can scrub across it. Choose **View in Timeline** when you want the surrounding day.

## What is not an incident

**Observations**, linked from incident review, keeps candidates awaiting confirmation,
activity that could not be established, and incomplete analysis. Movement that
stays in an Ignore zone is retained there without becoming an incident, and it
does not keep an otherwise finished incident open. Missing video or
busy inference capacity means the result is unresolved. Low-confidence detections
remain available here and in any incident whose scene contains them.

A parked car SurvNG already knows does not become an incident because snow,
rain or a light switching on or off makes it look different, and something seen
for a single frame in the infrared night view (often an insect) is not activity.
When such a car is the only sign of activity, **Double-check a parked car before
alerting** holds the incident briefly and drops it if the car is still in its
spot (see `docs/adaptive-motion.md`). A doorbell press is the exception to the
zone rules: on a camera marked as a doorbell it always opens an incident (see
`docs/guide/cameras.md`).

Some historical records have no retained evidence that establishes activity.
Their old links still open the preserved record with that limitation explained;
they are no longer listed as established incidents.

**Motion Audit** (in Admin) stores diagnostic samples that did **not** become incidents. Use it when tuning sensitivity — not as your daily event list.

## Related

- [Motion & detection](motion-detection.md)
- [Timeline & exports](timeline.md)
- [AI assistant](assistant.md)
- [People](people.md)

## Scene history and corrections

The observed-object inventory stays the same while you select different frames.
Possible detections are labelled uncertain; detector confidence is available in
evidence details. “No supporting image” or incomplete coverage does not mean an
object was absent. Historical incidents contain the observations that were still
retained at migration time.

An administrator can correct an object label, associate observations of the same
object, separate a mistaken association, or merge/split camera episodes. Changes
preserve original observations and old incident links. If evidence changes while
you are editing, refresh before retrying the correction.

Periodic discovery looks for activity even without a camera notice. It samples
within the configured inference capacity; unchanged scene objects do not create
an endless sequence of incidents.
