# HomeKit

HomeKit lets you add SurvNG cameras to the Apple Home app, so you can watch them on an iPhone, iPad, Mac or Apple TV and let Apple Home record them. SurvNG can also tell Apple Home when it sees a person, car or other object. HomeKit support is experimental.

## What you need

- An Apple Home with a home hub (an Apple TV or HomePod). To record in Apple Home, you also need an iCloud+ plan that includes HomeKit Secure Video.
- Apple devices on the same home network as the SurvNG server.
- The HomeKit add-on for SurvNG, which needs Node.js 24 or 26 on the server. **Admin → HomeKit** tells you if anything is missing.
- Preferably an Intel processor with Quick Sync (QSV) video encoding. Without it, each camera can use slower software encoding instead.

## Turn on HomeKit

1. Open **Admin → HomeKit**.
2. Check **Enable HomeKit**.
3. Enter the **Server LAN IPv4 address**: the address your Apple devices use to reach SurvNG, for example `192.168.1.10`.
4. If the server's normal Node.js is not version 24 or 26, enter the full path of one that is in **Node.js executable**.
5. Click **Save changes**.

If the page says the HomeKit worker needs building, click **Rebuild worker** (or **Retry build** after a failure) and wait for it to finish.

## Add a camera to Apple Home

1. Open **Admin → Cameras**, choose the camera, and open its **Settings** tab.
2. In the **HomeKit** panel, check **Enable HomeKit for this camera**.
3. Choose the **Video source**. **Live stream** (the camera's lighter stream) is the default; **Main stream** gives the best picture.
4. Check **Include camera audio** only if that stream has sound.
5. If your server has no Intel QSV, check **Allow software HEVC fallback**.
6. Click **Save changes** and wait until the panel shows **Ready to pair**.
7. Click **Pair with Apple Home**. A QR code and setup code appear for two minutes.
8. On your iPhone, open the Home app, tap **Add Accessory**, and scan the QR code (or choose **More options** and type the code). Allow the accessory if Home warns that it is not certified.
9. In the Home app, open the camera's settings and choose how it streams and records, for example **Stream & Allow Recording**.

Repeat for each camera. Each camera is paired separately. Keep the setup code private.

## Motion alerts from SurvNG

Check **Trigger HomeKit motion from object detection** for the camera. Choose **Minimum motion priority** to control which [incident priorities](incidents.md#incident-priority) can trigger Apple Home.

- **Low or higher** includes all three priorities.
- **Medium or higher** (the default) includes Medium and High.
- **High only** excludes Low and Medium.

Each qualifying detection starts or extends a ten-second motion window. SurvNG checks the incident's current priority at each detection, so an incident that starts at Low can trigger motion later if its priority rises.

If a live detection has no priority yet, only **Low or higher** can trigger motion immediately. **Medium or higher** and **High only** wait for a qualifying detection within 30 seconds of the original event.

- The camera's **Detection** must be on in SurvNG.
- Turn off activity zones for this camera in the Home app. If they are on, the panel warns that they are blocking these motion events.
- Recording in Apple Home also needs **Stream & Allow Recording** in the Home app.

## Remove or pair again

- Unchecking **Enable HomeKit** keeps every camera paired, so you can turn it back on later.
- **Reset pairing** forgets one camera's HomeKit identity. Remove its old tile in the Home app, then pair it again.

## Extra encoders (advanced)

If the server is short of video-encoding power, another machine can do the encoding. Under **Encoders**, click **Add encoder** and run the command it shows, once, as root on the new machine. Then choose that encoder in the camera's **Encoder** list. Apple Home still connects to the main SurvNG server.

## Tips

- If a camera shows **Media capacity is full**, close another live view and try again.
- Turning a camera off in the Home app, or setting it to Off, does not affect SurvNG's own recording or detection.
- Talking through the camera from the Home app is not available.

More detail: [HomeKit reference](../homekit-reference.md).
