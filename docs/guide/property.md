# Property

**Property** is an aerial photo of your home or site that shows where each camera points and where your zones are. Zones light up when something is detected in them.

Everyone can look at Property. Only administrators can download the photo, place cameras and zones, or change notifications.

Property is not in the top menu for now. Open it at `http://YOUR-SERVER:8088/survng/property` (change the address if yours differs), or bookmark that page.

![Property: cameras and zones on the aerial photo](images/property.png)

## Get the aerial photo

1. Open Property (see above).
2. Under **Aerial photo**, enter an **Address**, or a **Latitude** and **Longitude**.
3. Set **Width and height (meters)** to how much ground the photo should cover.
4. Choose **Download image**.

SurvNG checks the free aerial photo services for your location and keeps the sharpest recent picture. The photo is stored on your SurvNG server. Its source and date are shown under it. North is at the top.

Use the zoom buttons at the corner of the photo to look closer. **Cameras** and **Zones** at the top of the photo show or hide those drawings.

## Place a camera

1. Under **Cameras**, choose **Place** next to the camera.
2. Drag the camera to where it is mounted.
3. Drag the handle at the end of its wedge to aim it and to set how far it sees.
4. Select the camera's name to fill in its **Make** and **Model**. SurvNG fills in the **Horizontal field of view (degrees)** when it knows the model; otherwise type the angle yourself.

**Remove** takes the camera off the photo.

## Place a zone

Zones are drawn on each camera's own picture first. See [Zones](zones.md). On Property you draw where that zone is on the ground.

1. Under **Zones**, choose **Place** next to the zone.
2. Click the photo to add the outline's corners in order. Drag a corner to move it. **Undo Point** removes the last one.
3. Optional: choose **Conform** to have the AI provider trace the edge of the lawn, driveway or other surface inside your rough outline. Check the suggestion, drag any point that is off, then choose **Accept outline**, or **Discard** to keep yours.

**Conform** needs an AI provider that can read images. See [AI assistant](assistant.md).

The outline on Property is only a picture. It does not change what the camera detects. If a zone is renamed or deleted on its camera, its outline here says **This zone is no longer configured.** and can be removed.

## See activity

When something is detected in a placed zone, the zone lights up with an icon for what was seen, such as a person or a car. The highlight fades over 90 seconds, and starts again with each new detection.

## Notifications

Select a placed camera or zone to see its **Notifications** checkbox. This is the same incident notification setting used everywhere else in SurvNG. Turning it off here turns it off for that camera or zone everywhere.

More detail: [Live view and playback](../live-and-playback.md#property).
