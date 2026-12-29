# Integrations reference

This page covers API tokens, the native Home Assistant event stream, notification filtering, MQTT topics and discovery, the AI provider and assistant, and the MCP endpoint used by Grok Bot. It supports the [Integrations](guide/integrations.md) guide page. Endpoint lists are in [HTTP API](http-api.md); scope rules are in [Access and security reference](access-security.md#roles-and-api-scopes).

## API tokens

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Require API authentication** | `api_auth.enabled` | `false` | Bearer tokens are accepted and required; needs at least one token |
| Token list | `api_auth.tokens[]` (`id`, `name`, `token_hash`, `scopes`) | empty | Only the SHA-256 digest of each token is stored, in the secrets sidecar |

- Send a token as `Authorization: Bearer TOKEN`. Bearer tokens are honoured only while `api_auth.enabled` is true, whether or not browser sign-in is on.
- Scopes are `read`, `camera:control` and `admin`; `admin` includes the others.
- Deleting the last token while API authentication is on is refused (409). Create the replacement first, or turn API authentication off.
- Revoking a token also closes event streams opened with it: open streams recheck credentials while idle and before each delivery.

Tokens can also be managed from the command line. The script edits the saved configuration, so restart SurvNG afterwards:

```bash
.venv/bin/python scripts/create-api-token.py create \
  --id home-assistant --name "Home Assistant" \
  --scope read --scope camera:control
.venv/bin/python scripts/create-api-token.py list
.venv/bin/python scripts/create-api-token.py delete --id home-assistant
```

`--enable` also turns on API authentication. Unlike the web interface and HTTP API, `delete` removes the last token even while API authentication is on, and then turns API authentication off.

## Home Assistant event stream

The native Home Assistant integration needs no MQTT. It reads `GET /api/integrations/home-assistant` for metadata (base path, cameras, zones, MQTT settings and `incident_notifications.schema_version`, currently `3`) and subscribes to:

```http
GET /api/events/stream?incidents_only=1
Authorization: Bearer TOKEN
```

With `incidents_only=1` the server-sent event stream delivers `incident_lifecycle` events: one payload per incident change, `schema_version` 3, with `incident_id`, `camera_id`, `started_at`, `ended_at`, `objects`, `classes`, `people`, `event_ids`, `image_available`, `snapshot_url` and the incident's `alert_decisions`. A later refinement (better cover picture, recognized person) updates the same incident. The stream also carries `zone_occupancy` events. Adding `state=1` sends `cameras_state`, periodic `system_state` and changed `camera_state` events.

To resume, send `Last-Event-ID` (or `last_event_id=`). While that event is still in the server's buffer, the missed events are replayed. Otherwise, and on a first connection, the stream starts with an `incident_notifications_state` snapshot of current incidents instead.

Each completed look at a scene sends one `zone_occupancy` event listing the camera's occupied zones; a zone it leaves out is empty. Only a detection at or above the zone's confidence occupies a zone. A vehicle (car, truck, bus, van or motorcycle) that has not moved then keeps it occupied, even when a look reads it with less confidence or as another vehicle class. Once at least two looks have seen it in the same place, looks at least 60 seconds apart must miss it before the zone clears, so with the default 120-second look interval the zone clears within about two minutes of a parked vehicle leaving. A person's zone clears on the first look without them. A look that cannot tell in which zone an object is, because the live stream is not aligned with the zones, sends nothing. A second vehicle arriving beside a parked one does not change the sensor; use `zone_alerts` for arrivals.

After a full snapshot and before `connected`, SurvNG sends each camera’s latest unexpired `zone_occupancy` state, including empty zones. Use its original `timestamp` and `fail_safe_seconds` to calculate the remaining lifetime. SurvNG keeps up to 512 camera states.

If the cursor belongs to the running server but has fallen out of the general event buffer, SurvNG also sends `zone_alert_replay` events for missed alerts confirmed less than two minutes ago. It keeps the latest 512 alert-bearing revisions in memory and rechecks notification settings before replay. These events carry incident identity, links and `zone_alerts`. Deduplicate by `alert_id` and leave the incident lifecycle unchanged. First connections and cursors from a previous server instance receive no alert replay. The recovery messages have no event ID. The following `connected` event advances the cursor.

Each lifecycle payload carries `notifications_enabled` (the filters below), `incident_path` (`/incidents/{incident_id}`) and `event_url`. With a notification URL set, `event_url` and `snapshot_url` are absolute and `incidents_url` is added. `zone_alerts` entries name a camera, zone and object class that qualified during detection or confirmation, each with its own `notifications_enabled`; the Home Assistant integration raises them as `survng_zone_alert` events.

Incident lifecycle payloads carry `priority` (`low`, `normal`, or `high`) and
`priority_reason`, a short explanation for display. A Node-RED flow can send
a driveway notification when it first receives `high` for an `incident_id`.
Remember that ID across updates to avoid sending another notification when a
better picture arrives. The delivery settings below still apply.

## Notification filters

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Enable incident notifications** | `integration_notifications.enabled` | `true` | Master switch for Home Assistant and MQTT incident notifications, including replay and recovery snapshots |
| **Exclude motion-only incidents** | `integration_notifications.exclude_motion` | `false` | Skip motion incidents (`kind: motion`): validated motion with no qualifying object, even when ignored, weak or parked objects were seen |
| **Notification URL** | `integration_notifications.base_url` | empty | Public base URL for links, including any path prefix; no credentials, query or fragment |
| **Send incident notifications** (camera, Motion/Object → HA/MQTT Options) | `cameras[].incident_notifications_enabled` | `true` | Per-camera switch; also `PUT /api/cameras/{id}/incident-notifications` |
| **HA/MQTT Notifications** (zone) | `cameras[].zones[].notifications_enabled` | `true` | Per-zone switch; also `PUT /api/cameras/{id}/zone-notifications` |

These settings apply on save without restarting cameras. Detection, recording and evidence are unaffected.

An incident is notified when one of its alert decisions has an eligible object that is in no zone or in at least one zone that allows notifications. A decision with no objects is notified unless **Exclude motion-only incidents** is on; a doorbell press follows `cameras[].doorbell.notify` (`always` by default) and a speech trigger follows `cameras[].speech.notify` (`motion` by default, meaning it is treated like motion). Historical incidents and results of analysis requested after the fact are never notified. Turning a filter back on does not resend earlier notifications.

## MQTT

Settings are under **Admin → Integrations → MQTT/HA → MQTT broker**. A change replaces only the MQTT client; cameras keep running.

| Interface label | Configuration key | Default |
| --- | --- | --- |
| **Enabled** | `mqtt.enabled` | `false` |
| **Broker Host** / **Port** | `mqtt.host` / `mqtt.port` | empty / `1883` |
| **Username** / **Password** | `mqtt.username` / `mqtt.password` | empty (password kept in the secrets sidecar) |
| **Client ID** | `mqtt.client_id` | `survng` |
| **Topic Prefix** | `mqtt.topic_prefix` | `survng` |
| **Discovery Prefix** | `mqtt.discovery_prefix` | `homeassistant` |
| **QoS** | `mqtt.qos` | `0` |
| **TLS** | `mqtt.tls` | `false` |
| **Publish incident events** | `mqtt.incident_events_enabled` | `true` |
| **Home Assistant Discovery** | `mqtt.discovery_enabled` | `true` |
| **Publish SurvNG server status** | `mqtt.server_status_enabled` | `true` |
| **Server Device Name** | `mqtt.server_name` | `SurvNG Server` |
| **Server Metrics Interval** | `mqtt.server_metrics_interval_seconds` | `30` (10–3600) |

### Topics

Topics below use the default prefix `survng`. Payloads are JSON.

| Topic | Retained | Content |
| --- | --- | --- |
| `survng/status` | yes | Online state and lifecycle |
| `survng/server/state`, `survng/server/metrics` | yes | Server status and periodic metrics (system, cameras, detector, storage) |
| `survng/camera/{id}/state` | yes | Camera running (`ON`/`OFF`) |
| `survng/camera/{id}/recording/state`, `.../detection/state` | yes | Recording and detection switches |
| `survng/camera/{id}/activity` | yes | Current camera activity |
| `survng/camera/{id}/motion`, `.../object`, `.../incident` | no | Live motion, detected objects, new incidents |
| `survng/camera/{id}/speech` | no | Speech activity, when speech detection is on |
| `survng/zone/{id}/{zone}/object`, `.../class/{class}` | no | Objects in a zone, and per class, for zones that allow notifications |
| `survng/events/incidents` | no | Incident lifecycle payload, the same as the native stream, when allowed by the filters above |
| `survng/events/identity` | no | Recognized-person updates (best effort) |
| `survng/events/object_class` | no | Classifier assignments for recent incidents (see [HTTP API](http-api.md#object-classes)) |
| `survng/camera/{id}/command/error` | no | Why a command failed |

### Commands

SurvNG subscribes to `survng/camera/+/power/set`, `.../recording/set` and `.../detection/set`. The payload may be `ON`/`OFF`, `true`/`false`, `1`/`0`, or JSON such as `{"state": "ON"}`. Unknown values are ignored; an unknown camera produces a `command/error` message.

### Home Assistant discovery

With discovery on, SurvNG publishes retained configs under `homeassistant/…` for each camera (Power, Recording and Detection switches; Motion, Object and, with speech detection, Speech binary sensors; a Last Objects sensor), for each incident zone (Any Object plus one binary sensor per object class), and for the server (System Status and metrics). Removed cameras and zones have their configs cleared.

A ready-made Node-RED flow that turns `survng/events/incidents` into Home Assistant notifications is in `node-red/survng-incident-notifications.json` in the repository.

## AI provider and assistant

Settings are under **Admin → Integrations → AI Provider**. One provider serves the assistant, Motion Audit, the weekly system review and, when enabled, incident titles. Save settings to apply.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **AI features enabled** | `audit_ai.enabled` | `false` | Master switch for all AI provider use |
| **SurvNG Assistant enabled** | `audit_ai.assistant_enabled` | `true` | Assistant chat; needs AI features enabled |
| **Provider** | `audit_ai.provider` | `openai` | **OpenAI** (`openai`), **Google Gemini** (`gemini`) or **OpenAI compatible** (`openai_compatible`) |
| **Everyday AI model** | `audit_ai.model` | empty (`gpt-4.1-mini`, or `gemini-2.5-flash` for Gemini) | Motion Audit reviews, finding incidents, status questions and straightforward answers |
| **Detailed analysis model** | `audit_ai.assistant_reasoning_model` | empty (the everyday model) | Visual incident reviews, difficult diagnoses, comparisons and tuning advice |
| **API Key** | `audit_ai.api_key` | empty | Kept in the secrets sidecar |
| **Base URL** | `audit_ai.base_url` | empty (provider's standard endpoint) | Required for **OpenAI compatible** |
| **Timeout Seconds** | `audit_ai.timeout_seconds` | `45` (5–120) | Per provider request |
| **AI incident titles** | `audit_ai.incident_titles_enabled` | `false` | Generate a title on demand from scene facts and available incident images |
| **Automatic AI incident reviews** | `audit_ai.incident_reviews_enabled` | `false` | Generate an evidence-based review on opening the incident. Manual reviews are available with the AI provider enabled. |
| **Allow confirmed changes** | `audit_ai.allow_apply_recommendations` | `false` | Lets an administrator apply AI suggestions after confirming them |

- Incident titles and reviews send the provider resolved object classifications and names already associated with the incident, along with their confirmation status and available evidence images.
- Suggestions are never applied without an administrator's confirmation, and only while **Allow confirmed changes** is on. SurvNG recomputes and validates each value before saving it.
- Motion Audit reviews and assistant incident reviews carry a server-issued proof, valid for one hour, bound to the audit or incident, camera, current settings fingerprint and exact values. Edited, replayed or stale suggestions are refused. Camera Advisor reviews are applied only if the camera's settings fingerprint is unchanged.
- At most two assistant requests run at once, and one Motion Audit or Camera Advisor review; further requests get HTTP 429.

Endpoints are listed in [HTTP API](http-api.md).

## Grok Bot (MCP)

`POST /api/mcp` (with the base path, for example `https://survng.example.com/survng/api/mcp`) is a stateless MCP endpoint speaking JSON-RPC: `initialize`, `ping`, `tools/list` and `tools/call`, one JSON result per call, no server-sent stream.

- It answers 401 unless API authentication is on and the bearer token matches. Browser session cookies are not accepted.
- `tools/list` shows only the tools the token's scopes allow.
- At most two tool calls run at once; a third gets HTTP 429 with `Retry-After: 2`. Request bodies over 256 KiB are refused.
- Images are returned as one JPEG with the long edge at most 1280 pixels. Source snapshots over 12 MB, wider or taller than 8192 pixels, or over 16 million pixels are refused before decoding.
- Responses omit credentials, stream URLs and file paths.

| Scope | Tools |
| --- | --- |
| `read` | `get_system_health`, `get_camera_health`, `explain_configuration`, `inspect_incident`, `search_incidents`, `semantic_search_recordings`, `summarize_recent_activity`, `trace_across_cameras`, `get_incident_image`, `get_live_frame` (`source` `live` by default, or `main`), `recent_incidents` |
| `camera:control` | `start_camera`, `stop_camera`, `set_recording`, `set_detection` |
| `admin` | `create_media_export` |

Example client configuration:

```json
{
  "mcpServers": {
    "survng": {
      "url": "https://survng.example.com/survng/api/mcp",
      "headers": { "Authorization": "Bearer TOKEN" }
    }
  }
}
```

A token stored on a shared bot computer is usable by every bot on that account. A `read` token still returns incident snapshots, live frames, recognized names and detection boxes, and those leave the SurvNG host. Give camera control to a separate token only when a bot must start or stop cameras, and keep it off public bots. Publish the endpoint only through the HTTPS reverse proxy described in [Reverse proxy reference](reverse-proxy-reference.md).

## Stream sources

`GET /api/cameras/{id}/stream-source?source=live|main` returns a go2rtc stream descriptor for integrations that play video directly. Treat stream URLs as secrets even with passwords removed.
