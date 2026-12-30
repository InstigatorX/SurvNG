# Live view

**Live** shows what your cameras see right now, with the latest activity beside them.

![Live with the camera grid and Recent Activity](images/live-command-center.png)

## What you see

- A grid of camera tiles. Each tile shows the camera name, a status dot (connected, reconnecting or offline), the time, and whether it is recording and detecting.
- A tile shows a regularly refreshed picture and switches to live video when the camera sees motion. On a computer, pointing at a tile also plays it live.
- **Recent Activity** on the right lists the latest incidents. **Object** and **Motion** choose which kind. Open **Advanced filters** to narrow the list by camera, object, zone or [priority](incidents.md#incident-priority). By default, **Med** and **High** are selected. Select **Low** as well to see all priorities.
- If you leave Live untouched for 15 minutes, live video pauses to save bandwidth. Recording continues. Choose **Resume live view** to start it again.

## Arrange the grid

The bar above the grid controls the layout:

- The grid button fits every camera on one screen. **4**, **6**, **9**, **16** and **25** show that many per page, with arrows to page through.
- **Automatic** arranges the tiles for you.
- **Focus** (on a computer) shows one large camera with the others around it. Point at a tile and choose **Make primary** to change it.
- **Custom** (on a computer) lets you drag a tile by **Move** and resize it from its corner. **Reset** goes back to the default arrangement.
- The full-screen button fills the screen with the grid.

If the weather tile is turned on, it joins the grid like a camera. See [Weather](weather.md).

## Watch one camera

1. Point at a tile and choose **Live view**, or click the tile.
2. Use the stream button at the top to switch between **Main** (full quality) and **Sub** (lighter, smaller picture).
3. Close with the **X** or the Escape key.

**Review footage** on a tile opens [Timeline](timeline.md) for that camera at the current time.

The **⋮** menu on a tile can start or stop recording, detection, or the camera itself. Only administrators can do this.

## Fisheye and panorama cameras

When a camera is marked as a round fisheye or a wide panorama strip, Live shows a flattened picture instead of the bent one.

- In the enlarged live view, drag to look around, scroll or pinch to zoom, and double-click to reset.
- **Fit** shows the whole flattened picture at once. **Pan** is the drag-to-look-around view. Your choice is remembered in this browser.
- **Flat** / **Round** switches back to the picture as the camera sends it.

An administrator sets this under **Admin → Cameras**, on the camera's **Settings** tab, in **Live view framing → Lens**. Framing and lens settings change only how the picture is shown. Recordings, detection and exports are not changed.

## Check a recent incident

1. Select an incident in **Recent Activity**.
2. Choose **Play** to watch its recording, or **Open incident** for the full story.
3. **Tools** turns on **Detection boxes** and other overlays.

**View all incidents** opens [Incidents](incidents.md).

## On a phone

The phone layout shows one large camera with the others below it. Tap a camera name at the top, or tap a smaller tile, to make it the large one. Press and hold a tile to preview it, and let go to close the preview.

To open SurvNG like an app, use your browser's Add to Home Screen or Install app option. Some browsers offer it only when SurvNG uses HTTPS; see [Access](access.md#serve-survng-over-https).

![Live and Timeline on a phone](images/mobile-live-timeline.png)

## Tips

- If a tile stays on a still picture or shows reconnecting, check the camera's network and **Admin → Health**. See [Troubleshooting](troubleshooting.md).
- Sub streams are lighter on your network and usually clear enough for watching.

More detail: [Live view and playback](../live-and-playback.md).
