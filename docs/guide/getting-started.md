# Getting started

This walkthrough takes you from a fresh install to a camera that shows live video, records, and creates incidents. It assumes SurvNG is already installed; if not, follow the [installation guide](https://github.com/InstigatorX/SurvNG/blob/HEAD/README.install) first.

## 1. Open SurvNG

In a browser, open the address of the computer SurvNG runs on, for example:

```text
http://192.168.1.50:8088/survng/
```

On that computer itself you can use `127.0.0.1` instead of the address.

## 2. Sign in

If SurvNG shows **Create the administrator**, choose a username and password; this is the account that can change settings. If it also asks for a **Setup token**, ask whoever installed SurvNG: the token is in a file called `bootstrap.token` on the server; [Access](access.md#the-first-administrator) shows where to find it.

If SurvNG opens without asking you to sign in, turn sign-in on now:

1. Open **Admin**, then **Users & Access**.
2. Tick **Require sign-in for the browser console**.
3. Select **Save changes**, then create the administrator when asked.

Do this before anyone outside your home or office can reach SurvNG. More about accounts: [Access](access.md). Reaching SurvNG from the internet: [Reverse proxy](reverse-proxy.md).

## 3. Add a camera

1. Open **Admin**, then **Cameras**, and select **Add camera**.
2. Give it a clear **Name**, such as Front Door.
3. Paste the camera's main video address into **Main Stream URL** and leave **Record** ticked.
4. If the camera has a smaller second stream, paste it into **Live/Sub Stream URL**. Live view uses it, which saves bandwidth.
5. If the camera supports ONVIF motion alerts, tick **Enabled** under **ONVIF** and fill in **Host**, **Port**, **Username** and **Password**.
6. Select **Save changes**.

![Camera settings in Admin](images/admin-cameras.png)

The camera's manual or app lists its video addresses. For many Reolink cameras they look like this, and ONVIF uses port 8000:

```text
rtsp://USER:PASSWORD@CAMERA-IP:554/h264Preview_01_main
rtsp://USER:PASSWORD@CAMERA-IP:554/h264Preview_01_sub
```

If someone else set SurvNG up for you, they may have given you a different address for each camera, often starting with `rtsp://127.0.0.1:8554/`. Use that address instead. More detail: [Cameras](cameras.md).

## 4. Check live video

Open **Live**. The new camera should appear within a few seconds. If its tile stays dark, check that the address plays in another player such as VLC, and look at the camera's **Info** tab under **Admin → Cameras**. See [Live view](live.md) and [Troubleshooting](troubleshooting.md).

![Live camera grid](images/live-command-center.png)

## 5. Check recording

Wait a few minutes, then open **Timeline** and look at the camera near the current time. You should see recorded video. If not, check that **Record** is ticked next to **Main Stream URL**. See [Timeline](timeline.md).

## 6. Choose what starts detection

Open the camera's **Motion/Object** tab. Under **Motion behavior**, **What starts object detection?** decides what makes SurvNG look for people, vehicles and animals. A new camera shows **Use global setting**, which is **Camera + EMA backup** unless someone changed it:

- **Camera + EMA backup**: the camera's own motion alert, with SurvNG's video check (EMA) as a backup when the camera misses something.
- **EMA only**: for cameras whose motion alerts are missing or unreliable.

Leave the default unless you have a reason to change it. See [Motion & detection](motion-detection.md).

## 7. Turn on object detection

If detection models were installed with SurvNG, detection is already on. To check, open **Admin → Detection** and make sure **Detector enabled** is ticked. Then walk past the camera and open **Incidents**: a new incident should appear with a label such as person. Without models, SurvNG still records and notes motion, but cannot tell a person from a car.

## 8. Draw a zone (optional)

A zone limits incidents to the part of the picture you care about, such as a path or a driveway. On the camera's **Zones** tab, select **Add Zone**, click around the area on the picture, then select **Save changes**. See [Zones](zones.md).

## 9. Check your storage plan

Open **Admin → Storage & Retention → Retention & Cleanup**. Review the recording limits and select **Recalculate** to see how much space the cameras use. Automatic cleanup is off by default. See [Recordings & storage](storage.md) before enabling it.

## Next

- [Incidents](incidents.md): review what happened.
- [Exports](exports.md): save a clip.
- [Search](search.md): find something by describing it.
- [Integrations](integrations.md): connect Home Assistant or MQTT.
- [Admin](admin.md): a map of all the settings.
