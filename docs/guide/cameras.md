# Cameras

Cameras are the heart of SurvNG. Each camera needs at least a video stream SurvNG can read. Motion notices and a second live stream are optional but helpful.

## What to collect from the camera

| Setting | Why it matters |
| --- | --- |
| Name | Human label in Live, Incidents, and Timeline |
| Main stream URL | Continuous recording and detailed evidence |
| Live / sub stream URL | Smooth live view and lighter motion analysis |
| ONVIF host/port/user/password | Camera-sent motion and person/vehicle notices |
| Time zone awareness | SurvNG displays times in your configured zone |

SurvNG accepts RTSP, RTSPS, HTTP, and similar FFmpeg-readable URLs. Native proprietary camera URLs that are not RTSP are outside the normal path — use the camera’s RTSP main/sub links.

## Add a camera (GUI)

1. **Admin → Cameras →** add camera
2. Fill name and stream URLs
3. Optionally fill ONVIF fields
4. Save and wait for the tile to come online on **Live**

You can also clone an existing camera when several devices share similar settings.

## Probe before you commit

Admin can probe camera capabilities. Use that when you are unsure which ONVIF port or stream path a vendor expects.

## Reolink notes

Many Reolink cameras expose RTSP and ONVIF after you enable them in the camera’s network settings. Event topic names vary by model and firmware. SurvNG logs raw ONVIF topics and treats topics containing words like `motion`, `person`, or `vehicle` as useful triggers.

If ONVIF notices are missing or flaky, set that camera’s motion behavior to **EMA only**.

## Doorbell cameras

On a camera with ONVIF enabled, tick **This camera is a doorbell** to have a
button press open an incident and notify, even when nobody is detected (the
visitor often stands too close for the detector, and the press counts whatever
your zones cover). It is off by default: many cameras send doorbell events
without having a button, so turn it on only for a real doorbell.

- **Doorbell notifications**: **Always notify** (default), **Follow motion-only
  rules**, or **Only when an object qualifies**. The camera's own notification
  switch still wins.
- The button is recognized from Reolink's `RuleEngine/MyRuleDetector/Visitor`
  topic by default. For another brand, list its topic in
  `cameras[].doorbell.topics` (up to 8).
- A press is the button changing to pressed; the camera's report on subscribe
  and a held press are not new presses. A 30-second cooldown
  (`cooldown_seconds`) and at most 5 presses in 5 minutes (`max_per_5m`) bound
  a stuck or noisy button.

The incident shows a **Doorbell** trigger, people seen near the door are listed
as supporting evidence, and the ONVIF inspector marks presses.

## Tapo cameras

Tapo cameras (seen on the D260) are supported with these behaviours:

- A person, vehicle, pet or package report in a Tapo smart event starts and
  ends motion like other camera reports; "person left" ends motion instead of
  starting a new detection.
- The Tapo smart-event, intrusion, line-crossing and tamper detectors count as
  camera motion of unknown class. They start object detection but never claim
  a class or skip verification on their own.
- Tapo cameras drop event connections often and repeat the newest event for
  about a second. SurvNG keeps the same subscription through dropped
  connections and skips the repeats.

## Main vs live streams

- Record the **main** stream for history.
- Watch the **sub** stream live when it looks good enough.
- After motion, SurvNG may use a fresh live frame for a quick check, then refine with high-resolution frames from the main recording.

Technical path: [Incident evidence data path](../incident-evidence-data-path.md).

## Camera power and recording toggles

You can start/stop a camera’s capture or recording from Admin controls and, when MQTT is enabled, from Home Assistant. Stopping recording pauses history for that camera; it does not delete what was already saved.

## Related

- [Getting started](getting-started.md)
- [Motion & detection](motion-detection.md)
- [Zones](zones.md)
- [Integrations](integrations.md)
