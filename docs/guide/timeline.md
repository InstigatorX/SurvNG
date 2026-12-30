# Timeline

**Timeline** plays back recorded video. Use it to find out what happened on a camera at a certain time.

![Timeline with the player and the event rail](images/timeline-workspace.png)

## Watch a recording

1. Open **Timeline** and pick a camera at the top, or **All cameras**.
2. Choose the day with the date at the top of the rail beside the video. The arrows beside it go one day back or forward, and **Today** returns to today. (In the **Cameras** view the date is under the video.)
3. Scroll or drag the rail beside the video until the time you want is under the line. The newest time is at the top.
4. Let go. Playback starts from that moment.

While you drag, the player shows the picture at that time, so you can see where you are.

## The controls under the video

From left to right:

- Back 10 seconds, **Play** / **Pause**, forward 10 seconds.
- **Previous frame** and **Next frame** (see below), sound on or off, and **AI**, which draws detection boxes over the playing recording (administrators only).
- **Follow**, which zooms in on moving objects and keeps them in view (see below). **AI** and **Follow** are filled blue while they are on.
- The playback speed (**0.5x** to **4x**).
- **Find similar**, to search for something you see in the picture (see below).
- **Previous** and **Next** jump to the event before or after. **Nearby** opens the incidents close to this time. **Export** saves a clip (see [Exports](exports.md)).
- **Main** / **Sub** chooses the full-quality or the lighter recording.

On a narrow screen the buttons wrap onto a second row. For fisheye and panorama cameras, **Fit** / **Pan** and **Flat** / **Round** sit just above the controls and work as in [Live](live.md#fisheye-and-panorama-cameras).

## Find the moment on the rail

- **15m**, **1h**, **6h** and **24h** zoom the rail.
- **All**, **People**, **Vehicles** and **Motion** choose which events the rail shows. Click an event to play it.
- The narrow day strip at the edge covers the whole day. Drag it to jump; slide left while dragging for fine steps.
- On a keyboard, the arrow keys, Page Up/Down and Home/End move the line.

If SurvNG cannot place a recording precisely on the rail, expand **Clips with approximate times**. Each link shows the estimated start time, stream and duration. Select a clip to play it in a new tab.

## Step frame by frame

Use this to find the one frame where a face or licence plate is clearest.

1. Pause the video.
2. Press **Previous frame** or **Next frame**, or the **,** and **.** keys. Hold to keep stepping.
3. The time under the video shows the frame's time to the thousandth of a second.
4. Press **Play** to carry on from that frame.

Each step shows the exact recorded frame. The first step into a new second can take a moment. Where the recording stops, you see **No recording after this frame** or **No recording before this frame**. Frame stepping is not available in **All cameras**.

## Zoom in and follow

To look closer at part of the picture:

- Scroll or pinch on the video to zoom in, up to 6x. Drag to move the zoomed picture.
- Double-click the video, or press **Whole picture**, to see all of it again.

To have the picture follow what moves, press **Follow**:

- The view zooms in on the moving objects, up to 4x, and moves with them. Objects that stay still, such as a parked car, are left out while something else moves.
- With several objects it keeps them all in view. Click one to follow it alone; click away from any object to follow them all again.
- Zooming or dragging yourself turns **Follow** off and keeps the view you made.

**Follow** runs object detection on the recording as it plays. It takes a moment to lock on, uses the detector the cameras share, and is for administrators only. Hover over **Follow** to see what it is doing.

Zooming enlarges the recording you are watching, so **Main** shows more detail than **Sub**. Zoom and **Follow** are not available in **All cameras**, or on fisheye and panorama cameras, which have their own **Pan** view.

## Other views

The buttons next to the camera picker change the view:

- **Timeline**: the player and rail described above.
- **Catch up**: the day as a list of events, newest first, with quiet stretches folded away. Choose **2m**, **5m**, **15m** or **30m** to set how long a quiet stretch must be before it folds. Click an event to play it.
- **Cameras**: one lane per camera on the same clock, so you can follow someone from camera to camera. **Only lanes with activity** hides quiet cameras.

## All cameras

Pick **All cameras** to play every camera at the same moment in a grid. The grid has the same layout choices as Live: the camera count per page, **Automatic**, **Focus** and **Custom**. In **Custom**, tick the cameras you want to see. Click a tile to make it the large one in **Focus**.

To export, step frames, zoom or follow, pick a single camera.

## Find similar

When Smart Search is on, you can search from what you see.

1. Pause near the person, vehicle or object.
2. Choose **Find similar**. The frame freezes.
3. Drag a box around the subject and choose **Find similar** again.

Matches appear under the player. Click one to jump to it; the arrows step through them. **Search further back** looks at older incidents, which takes longer. **Exit** returns to normal playback. Matches are pictures that look alike, not proof that it is the same person or vehicle. See [Search](search.md).

## Share a moment

The address in your browser includes the camera and time. Copy it to bookmark or share the exact moment with someone who can sign in to SurvNG.

More detail: [Live view and playback](../live-and-playback.md#timeline) and [Recording frame API](../recording-frame-api.md).
