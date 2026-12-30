# Cameras

This page shows how to add a camera and set up its video, recording and camera alerts. Cameras are managed in **Admin → Cameras**.

![Camera settings in Admin](images/admin-cameras.png)

## What you need from the camera

- A **main stream** address. This is the full-quality video that SurvNG records. It starts with `rtsp://`, `rtsps://`, `http://` or `https://`.
- A **sub stream** address, if the camera has one. This lighter video makes live view smoother and motion checks cheaper.
- The camera's user name and password, and ONVIF turned on in the camera's own settings, if you want SurvNG to receive the camera's motion alerts. ONVIF is the standard way cameras report motion and other events.

Many cameras (Reolink, Tapo and others) ship with RTSP and ONVIF switched off. Turn them on in the camera's app or web page first. Use the camera's RTSP or HTTP stream addresses. Links that only work in the camera maker's app or cloud are not supported.

## Add a camera

1. Open **Admin → Cameras** and choose **Add camera**.
2. On the **Settings** tab, enter a **Name**, the **Main Stream URL** and, if you have one, the **Live/Sub Stream URL**.
3. To receive camera alerts, tick **Enabled** under **ONVIF**. SurvNG fills **Host**, **Username** and **Password** from the stream address when they are empty; the usual **Port** is 8000, but check your camera.
4. Choose **Auto-detect** to check that SurvNG can reach the camera's ONVIF service. The result appears on the **Info** tab.
5. Choose **Save changes** at the bottom of the page. The camera appears on **Live** once its video connects.

**Clone** copies the selected camera's settings into a new one, which saves typing when several cameras are alike. **Remove** takes the camera out of SurvNG as soon as you confirm; it does not delete recordings already saved. **Edit Order** changes the order of the camera list.

## The camera tabs

| Tab | What it holds |
| --- | --- |
| **Settings** | Name, streams and recording, ONVIF and doorbell, live view framing, HomeKit, and per-camera recording retention |
| **Motion/Object** | What starts object detection, which detections can become incidents, things that don't move, and Home Assistant/MQTT notifications. See [Motion & detection](motion-detection.md). |
| **Zones** | Areas of the picture that matter or should be ignored. See [Zones](zones.md). |
| **Info** | The camera's ID, its current status, recent motion analysis, and the **Auto-detect** result |

## Streams and recording

- **Record** beside **Main Stream URL** keeps continuous history of the main stream. This is the usual choice.
- **Record** beside **Live/Sub Stream URL** also keeps a lighter copy of the sub stream, which can be kept for longer.
- **Fragmented recording segments** makes each recording file readable while it is being written and after an unclean stop, such as a power cut. It applies to new files. Saving this setting reconnects all cameras.
- **Camera recording retention** sets how many days of main and sub stream history this camera keeps. Leave it empty to use the site setting from [Recordings & storage](storage.md).

## ONVIF event delivery

Under **Settings → ONVIF → Event transport**, leave **PullPoint** selected for SurvNG to request events from the camera. **Push** lets the camera send events directly to SurvNG. It requires the camera to reach the server on a shared LAN port.

Saving a change of transport reloads all camera workers. With **Push**, check the ONVIF Inspector after triggering motion. **Subscribed** means the camera accepted the subscription. **Verified** means SurvNG received a valid notification. Retries use the same transport. To switch back, select **PullPoint** and save. See [ONVIF events](../cameras-and-onvif.md#onvif-events).

## Doorbells

For a camera with a real button, enable ONVIF and tick **This camera is a doorbell** under **Settings → ONVIF**. Many cameras advertise doorbell events without having a button. The default topic is Reolink's `RuleEngine/MyRuleDetector/Visitor`.

The ONVIF Inspector shows each recognized button press as `PRESS`. SurvNG ignores the initial state report when it subscribes. A press can open a **Doorbell** incident even when nobody is detected or the visitor is outside your zones. **Doorbell notifications** chooses whether a press always notifies, follows the motion-only rules, or notifies only when a person or other object is found.

By default, SurvNG waits 30 seconds between incident checks and allows up to five checks in five minutes. [Home Assistant's MQTT doorbell event](integrations.md#doorbell-event) still fires for every recognized press.

## Live view framing and lens

Use **Live view framing** to adjust the camera tile and lens. These display settings leave recordings and detection unchanged.

- **Tile fill** crops the picture to fill its tile, or fits the whole picture inside it.
- **Focus** and **Display zoom** choose which part of a cropped picture stays in view.
- **Picture shape** under **Lens** is for unusual lenses. Choose **Round fisheye** for a camera that sends a round 180° picture, or **Wide panorama strip** for a stitched wide strip. The enlarged Live view, Timeline and incident viewer can then show a flattened picture you can drag to look around.

## Start and stop a camera

On **Live**, a camera's controls include **Stop camera**, **Stop recording** and **Stop detection** (and their **Start** versions). Stopping recording pauses new history; it does not delete what is already saved. With Home Assistant connected, the same switches appear there. See [Integrations](integrations.md).

## Tips

- If live view works but recordings look poor, check that the main stream address is the high-resolution one.
- If a camera's motion alerts are missing or unreliable, set its **What starts object detection?** to **EMA only**. See [Motion & detection](motion-detection.md).
- To pair a camera with Apple Home, see [HomeKit](homekit.md).

**More detail:** [Cameras and ONVIF reference](../cameras-and-onvif.md) · [Configuration application](../configuration-application.md)
