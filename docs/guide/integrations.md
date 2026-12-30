# Integrations

SurvNG can send incident notifications to Home Assistant, publish to an MQTT broker, and answer questions from AI bots. This page shows how to connect them. All settings are under **Admin → Integrations**. For Apple Home, see [HomeKit](homekit.md).

## API tokens

Other programs sign in to SurvNG with an API token, a long password made for one program. Each token has permissions:

| Permission | Lets the program |
| --- | --- |
| **Read** | See cameras, incidents, pictures and status |
| **Camera control** | Also turn cameras, recording and detection on or off |
| **Admin** | Do everything, including changing settings |

Give each program its own token with the least permission it needs.

1. Open **Admin → Integrations → API Tokens**.
2. Enter a **Token ID** (for example `home-assistant`) and a **Name**.
3. Under **Token scopes**, check what the program needs.
4. Click **Create token**.
5. Copy the token from **Copy this token now**. SurvNG never shows it again.
6. If **Require API authentication** is not checked yet, check it.
7. Click **Save changes**.

To revoke a token, click **Delete** next to it. Programs using it are cut off at once. You cannot delete the last token while API authentication is required; create its replacement first.

## Home Assistant

The SurvNG integration for Home Assistant, installed in Home Assistant, shows your cameras and zones, sends phone notifications for incidents, and can switch cameras on and off. It does not need MQTT.

1. Create a token with **Read** (add **Camera control** if Home Assistant should switch cameras), as above, and turn on **Require API authentication**.
2. In Home Assistant, add the SurvNG integration and give it SurvNG's address and the token.
3. Keep SurvNG and the Home Assistant integration updated together.

A zone sensor can stay occupied briefly after a parked vehicle leaves. SurvNG waits for checks at least 60 seconds apart to agree that it is gone. A person clears on the first check that no longer sees them. See [Integrations reference](../integrations-reference.md).

## Choose what is notified

Under **Admin → Integrations → MQTT/HA**, the **General** settings apply to both Home Assistant and MQTT:

- **Enable incident notifications** turns all incident notifications on or off. Detection and recording carry on either way.
- **Exclude motion-only incidents** suppresses notifications for motion alone. [Doorbells](cameras.md#doorbells) and [speech](../speech-detection.md) have their own notification settings.
- **Notification URL** is the address used in notification links, for example `https://survng.example.com/survng`. Leave it blank if links already work.

You can also silence one camera or one zone:

- Camera: **Admin → Cameras**, choose the camera, **Motion/Object → HA/MQTT Options → Send incident notifications**.
- Zone: in the camera's **Zones** tab, select the zone and clear **HA/MQTT Notifications**.

An incident is still notified if any zone it touched allows notifications. Turning notifications back on does not resend old ones.

## MQTT

MQTT is a messaging system many home automation tools use. SurvNG can publish camera status, motion, objects and incidents to your MQTT broker, and Home Assistant can discover them automatically.

1. Open **Admin → Integrations → MQTT/HA** and find **MQTT broker**.
2. Check **Enabled** and enter **Broker Host**, **Port**, and the broker's **Username** and **Password**.
3. Keep **Home Assistant Discovery** checked if Home Assistant should create SurvNG devices by itself.
4. Click **Save changes**. The connection status appears next to the heading.

Other tools can switch a camera off by publishing `OFF` to `survng/camera/front-door/power/set` (use your camera's ID, and your **Topic Prefix** if you changed it). `ON` switches it back on.

## Doorbell event

Enable ONVIF and [Doorbells](cameras.md#doorbells) on the camera. With a version of the native SurvNG integration that supports doorbells, the **Doorbell** event entity receives each live `press` over the authenticated event stream. A chime automation can use the `survng_doorbell` event filtered by `camera_id`. Presses missed while disconnected are skipped on reconnect.

If you use MQTT discovery instead, **Home Assistant Discovery** creates a **Doorbell** event entity in Home Assistant 2023.8 or later. Leave discovery off when using the native integration to avoid duplicate devices.

SurvNG publishes one unretained MQTT message per recognized press to `survng/camera/CAMERA_ID/doorbell`. Use your camera's ID and your **Topic Prefix** if you changed it.

```json
{"camera_id": "front-door", "event_type": "press", "pressed_at": "2026-11-22T16:45:43+00:00",
 "received_at": "2026-11-22T16:45:43.4+00:00", "source_topic": "tns1:RuleEngine/MyRuleDetector/Visitor",
 "incident_check_queued": true}
```

When the cooldown or rate limit prevents another incident check, you still receive the press with `incident_check_queued` set to `false`.

## AI chat bots

Some AI chat bots, such as Grok Bot, can connect to other programs through MCP, a standard way for AI assistants to use outside tools. Connected to SurvNG, such a bot can check health, search and summarize incidents, and fetch incident pictures.

1. Create a token with **Read** only, and turn on **Require API authentication**.
2. Point the bot at SurvNG's address followed by `/api/mcp`, for example `https://survng.example.com/survng/api/mcp`, and give it the token.

A read token still lets the bot see your camera pictures and the names of recognized people. Anyone who can use the bot can see them too. Keep **Camera control** and **Admin** tokens away from shared or public bots.

## Keep it safe

- Do not expose SurvNG's port to the internet. Use a [Reverse proxy](reverse-proxy.md) if integrations need to reach SurvNG from outside.
- Treat tokens like passwords. Delete a token you no longer use.

More detail: [Integrations reference](../integrations-reference.md) and [HTTP API](../http-api.md).
