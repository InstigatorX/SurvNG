# Incidents

**Incidents** is where you look back at what happened. Each incident is one stretch of activity, such as a person walking up to the door or a car pulling in, with every camera that saw it.

## The gallery

**Incidents** opens on a gallery of today's incidents that nobody has reviewed yet and in which an object was detected. To include incidents with motion only, press **Motion** as well (on a phone, choose **Objects and motion** under **Activity** in **Filters**). Each card shows the camera, time, priority, icons for what was seen and a review mark. A [classifier](classifier.md) name such as UPS can refer to any vehicle in the incident, even if the cover shows a different one. A sparkle marks an unconfirmed name.

![The incident gallery with its filter pane](images/incidents-gallery.png)

- Scroll down to load more. At the end of the day, **Earlier** steps to the day before.
- **Per row** sets how many pictures share a row.
- Select the camera name or time in the upper-left corner of a gallery image to open the full incident directly.
- Select a picture to preview it: **Play** the recording, open **Tools** for detection boxes, or choose **Open incident** for the full page.
- Arrow keys move between pictures, and Enter opens the one in focus.

On a phone the gallery shows one picture per row, and selecting a picture opens the incident page. **Filters** at the top holds all the filters described below.

## Filters

The pane on the left narrows the gallery:

- **Objects** and **Motion**: incidents with detected objects, incidents with motion only, or both when you press both.
- **Unreviewed** and **Reviewed**: press both to see everything.
- **Describe what to find**: type a description, such as "person with a red umbrella", and press Enter. **Reset** ends the search. See [Search](search.md).
- **Date**: **Day** shows one day. **Range** shows several days (up to 31), each under its own heading; **Open this day** goes back to one day.
- **Cameras**, **Objects**, **Class**, **Zones** and **People**: tick any number. Nothing ticked means all. Zones and People only list what appears in the incidents you are looking at.
- **Confidence threshold**: hide incidents where the detector was unsure. It does not hide motion-only incidents.
- **Person attributes**, when Smart Search offers them: clothing colours and similar.

**Clear filters** at the bottom puts everything back.

## Incident priority

Use **Priority** to select one or more levels. Incidents starts with all levels
selected. In Live View, **Advanced filters** starts with **Med** (Medium) and **High** selected.
Turning off the last selected level selects the other two. Select a priority
badge to see why an incident received that level.

Administrators can select a sighting and choose **Set priority for similar activity**.
For example, select a car on the road, choose Low and select the
Road zone on each rear camera. Make a second rule for cars in the Driveway
zones at the gate and garage and choose High. Use **Preview matches** to check
recent examples before saving. Edit or remove saved rules using **Rules** beside
the gallery’s **Priority** filter. Rules apply to new activity.

When several sightings contribute to an incident, the highest priority wins.
Activity without a matching rule counts as Medium. A passing car and a newly
arrived car can therefore share a High incident. A parked car that was only
in the background and a detection rejected at final confirmation contribute
no priority.

The cover shows the highest-priority activity with a usable snapshot. For
example, a High driveway sighting replaces a Low road photo even if the road
photo is better framed. Framing and image quality help choose between photos
at the same priority. If no ranked photo is available, including for older
incidents without per-sighting priorities, SurvNG uses the best available image.

**Admin → Health → Activity** counts the incidents you see under **Objects** in
Incidents. Motion alone is not counted, and neither are cars parked in the
background. The main chart splits each bar by priority, with High at the bottom.
Hover over a bar for its numbers. To work with priority there:

- Select **High**, **Medium** or **Low** above the chart to count only that
  priority on the whole page. Select it again to count all of them.
- Select a bar to open incidents that started that day and match the selected
  metric and filters. Select one colour to open only that priority. On a touch
  screen, tap twice. Remove the **Activity** filter in Incidents to include
  incidents that started earlier or matched an object only in the background.
- **Unreviewed** is flagged when a High incident is waiting for review.
- The line under each camera, object and zone shows its share of each priority.
- **High only** beside **Hour of day** shows when High incidents happen.
- **Priority rules to consider** lists objects seen at least five times in a
  camera zone that are nearly always Medium and have no rule. Suggestions
  follow the selected metric and appear when all priorities or Medium are
  selected. **Set priority** opens a new rule for that object and zone.

## Marking incidents as reviewed

Tick the mark on a picture once you have looked at it. It leaves the list at the next refresh unless **Reviewed** is on. **Mark all shown** marks, or clears, the incidents currently loaded in the gallery after you confirm; incidents kept for later are left alone. Review marks are shared by everyone and only administrators can set them.

## The incident page

![An incident with detection boxes for a car and a person and the Sightings list open](images/incident-page.png)

The page title says what happened, for example "Car arrives, person walks to Front Door".

1. **Play incident** plays every camera in order. Scroll over the picture to zoom, drag to move, and double-click to reset.
2. **Detection boxes** above the picture shows or hides outlines, object names and confidence scores for that frame. It switches a flattened fisheye or panorama view to the original picture so the outlines line up. An **estimated** position has a dashed outline and no score. **Zones** draws the camera's zones, and **Snapshot** downloads the full-size picture.
3. **Sightings** lists each person, vehicle or animal seen. Select one to follow it; select a box on the picture to find similar sightings.
4. **Observed objects** shows the detections for the displayed image and their detector confidence. A missing score appears as **Unavailable**. With an AI provider enabled, the section below the list offers an **AI incident review** covering the sequence of events and cross-camera context. The review starts expanded. Opening another section collapses it. Select **AI incident review** to reopen it. Review times follow the **Timezone** setting under **This browser**. Generating the review also saves an AI title for the incident.
5. **View in Timeline** opens the recording around this moment. **Previous** and **Next** move between incidents.

During playback, choose **Saved boxes** when available to show the camera's saved detections. Boxes appear only on matching frames of the recorded stream and clear between samples. **Clean** hides overlays. **AI** runs detection during playback, and **Depth** lets you choose boxes, a heatmap, or both. Open **Technical details** in the lower-right corner for timing, image dimensions, and replay analysis statistics.

Under **Observed objects**, **People** shows each named person with up to three face thumbnails from different moments, ordered by time. Hover, focus, or tap a thumbnail for a larger view and its capture time. Select a name to find more incidents featuring that person or to open the People page. When the incident contains speech, open **Speech** just above **Sightings** to read the transcript. It starts collapsed and shares the same one-section-at-a-time behavior. Open the [AI assistant](assistant.md) at the bottom right to choose a question about this incident or ask your own.

Beside the picture (below it on phones), **Sightings**, **Cross camera**, **Matches**, and **Evidence images** start collapsed. Opening one closes the others. **Cross camera** shows possible matches on other cameras in time order. **Matches** ranks events by timing and expected camera routes. Select a related incident or an evidence image to show it in the main picture. Choose **Original Incident** to restore the incident picture.

### Fixing mistakes

Administrators can choose **Correct this object** on a sighting to open the editor beneath its thumbnail and confirm or change its label, or to say it is the same object as another one. A sighting labelled uncertain opens these choices straight away. Corrections never delete the original evidence. Objects with a [classifier](classifier.md), such as delivery vehicles, can be tagged here too.

### Review mode

On an incident page, administrators can press **Review mode** (**Review** on a phone) to go through the day's incidents one by one.

| Button | Key | Meaning |
| --- | --- | --- |
| **Reviewed** | E | You looked at it. |
| **Keep for later** | F | Come back to it. |
| **Nothing here** | X | Not worth attention. The incident itself is not changed. |

Each choice moves to the next incident. **J** and **K** move without choosing.

## Keeping footage

An incident can still list sightings after some or all of the recording has expired. To keep the full sequence, use **View in Timeline** while the video is available, [export a clip](exports.md) and download or protect it. See [Recordings & storage](storage.md).

## What does not become an incident

By default a car that SurvNG has learned is parked does not start another incident just by staying in view. In a [zone](zones.md), ignoring objects and ignoring motion are separate choices. To exclude both, set **Objects** and **Motion** to **Ignore**. For activity SurvNG could not confirm, choose **Review observations** on the unconfirmed incident.

## More detail

- [Incident rules](../incident-rules.md): how incidents start, parked cars, review marks and thumbnail settings.
- [Incident evidence data path](../incident-evidence-data-path.md): how evidence is stored and served.
- [Timeline](timeline.md), [People](people.md), [Classifier](classifier.md).
