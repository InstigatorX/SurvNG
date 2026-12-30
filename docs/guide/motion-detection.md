# Motion & detection

Motion alerts tell SurvNG when to look for people, vehicles and animals. If no qualifying object explains the movement, validated motion can still create a motion-only incident where **Motion** is set to **Report**. Select **Motion** in [Incidents](incidents.md) to see these visits. [Doorbell presses](cameras.md#doorbells) and [speech](../speech-detection.md) can also start incidents.

## Choose what starts detection

Each camera's **Motion/Object** tab has **What starts object detection?**. The same setting for all cameras is under **Admin → Detection → Motion Validation**; a camera set to **Use global setting** follows it.

| Choice | When to use it |
| --- | --- |
| **Camera + EMA backup** | The default, and the right choice for most cameras. The camera's own motion alerts start detection straight away, and SurvNG also watches the video so a missed alert is still caught. Uses more CPU. |
| **Camera only** | The lowest CPU. Choose it when the camera's alerts are reliable and you have many cameras. |
| **Camera + EMA validation** | Choose it when a camera sends many false alerts, for example from trees or rain. SurvNG checks the picture before running detection, but it cannot catch an alert the camera never sent. |
| **EMA only** | Choose it when the camera has no ONVIF alerts, or they do not work. |

**EMA** (Enhanced Motion Analysis) is SurvNG watching the camera's sub stream itself. It learns what the quiet scene looks like and reacts only to lasting change, not to every flicker of light.

Camera alerts that already say "person", "vehicle", "animal" or "face" skip the extra picture check, because the camera has done that work. SurvNG's own detector still decides what is in the picture.

## Turn on object detection

1. Open **Admin → Detection → Object Detection**.
2. Tick **Detector enabled** and choose a **Model**.
3. Leave **Incident confidence** and **Object confirmation** at their defaults to start with.
4. Choose **Save changes**, then walk past a camera and check **Incidents**.

**Incident confidence** is how sure the detector must be. **Object confirmation** is how many video frames must agree, which removes one-frame mistakes. **Per-object confirmation and confidence** lets you be stricter for one kind of object, for example a lawn robot, without changing the others.

**Incident eligibility** decides where detections count. With **Zones** (the default), once a camera has a zone with **Objects** set to **Report**, only objects inside a matching zone count; a camera with no zones still uses the whole picture. With **Zones + Full Frame**, objects anywhere count. See [Zones](zones.md).

## Things that don't move

These settings, on **Object Detection** and on each camera's **Motion/Object** tab, stop a parked car or a garden statue from raising an incident every time something else moves.

| Setting | What it does | Usual choice |
| --- | --- | --- |
| **Parked and fixed objects** | Lets SurvNG learn objects that keep sitting in the same place | **Enforce** |
| **When a learned object is just sitting there** | Whether a learned object can raise incidents just by being in view | **Ignore it until it moves** |
| **People standing or sitting still** | Whether a person who stays in one place still counts | **Always count them** outdoors; **Ignore them like a parked car** for rooms where people sit for long periods |
| **Double-check a parked car before alerting** | When the only change is a known parked car looking slightly different (snow, a light switching off), waits this long for a clearer look before alerting | **5 seconds** |

Anything that moves, arrives or leaves always counts. A newly parked car keeps raising incidents for a few minutes before it is learned.

## More detection features

| Feature | Where | Read more |
| --- | --- | --- |
| Expected movement between cameras | **Detection → Camera Routes** | [Detection settings](../detection-settings.md#camera-routes) |
| Estimated distance to objects | **Detection → Depth Estimation** | [Detection settings](../detection-settings.md#depth-estimation) |
| Searching incidents by description | **Detection → Smart Search** | [Search](search.md) |
| Faces of people | **Detection → Faces** | [People](people.md) |
| Listening for speech | **Detection → Speech** | [Speech detection](../speech-detection.md) |

## Check and tune

- **Admin → Motion Audit** shows motion that SurvNG looked at and did not turn into an incident. Use it to see whether a zone or setting is too strict or too loose.
- **Admin → Health → Detection at a glance** summarises the last seven days and points to the setting to change.
- **Admin → System review** suggests small adjustments for you to apply.

Change one thing at a time, then watch for a day before changing another. See [Admin](admin.md).

## Tips

- Draw zones before raising confidence. Most false incidents come from parts of the picture you do not care about.
- Turn off **Send incident notifications** on a camera's **Motion/Object** tab to stop sending its incident notifications to Home Assistant and MQTT. Recording and detection continue.

**More detail:** [Motion triggers and validation](../adaptive-motion.md) · [Detection settings](../detection-settings.md) · [Cameras and ONVIF reference](../cameras-and-onvif.md#camera-reports)
