# HTTP API

This page maps SurvNG's HTTP API, used by the browser interface and by integrations. It supports the [Integrations](guide/integrations.md) guide page. The running server also publishes an OpenAPI schema with every parameter at `/docs` (for example `http://host:8088/survng/docs`); treat that schema as authoritative for request and response fields.

## Conventions

- Paths work with or without the web base path: `http://host:8088/survng/api/health` and `http://host:8088/api/health` reach the same route.
- Request and response bodies are JSON, except media and stream routes: pictures (`.jpg`, `snapshot`, `image`, `crops`, `logo`, `/api/property/imagery`), video (`.mp4`, `.m4s`, and the export `/download` and `/media` routes), HLS playlists (`.m3u8`), the MJPEG preview (`stream.mjpg`), and the server-sent `/api/events/stream`. Uploading a class logo sends the image itself as the request body.
- Times are ISO 8601, except recording routes that use Unix epoch seconds (`epoch`, `start_epoch`, `end_epoch`).
- `/api/` responses are `Cache-Control: no-store` unless a route sets its own caching.

## Authentication

Both browser sign-in and API tokens are off by default; then every route is open. Once either is on, every route except the public ones below needs a credential:

- Browser: the `survng_session` cookie from `POST /api/auth/login`, plus the `X-SurvNG-CSRF` header on state-changing requests.
- Integrations: `Authorization: Bearer TOKEN`, accepted only while API authentication is on.

Public routes: `GET /api/health`, `GET /api/auth/session`, `POST /api/auth/login`, `POST /api/auth/logout`, `POST /api/auth/bootstrap`. Scope rules (`read`, `camera:control`, `admin`) are in [Access and security reference](access-security.md#roles-and-api-scopes); routes below are marked `(admin)` or `(camera:control)` where a `GET` or query is not enough.

```bash
curl -s http://127.0.0.1:8088/api/health
# {"status":"ok"}
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8088/api/cameras
```

| Code | Meaning |
| --- | --- |
| 400 | Malformed request value, such as an invalid recording time, image width or cursor |
| 401 | No valid credential |
| 403 | Credential lacks the scope, or a browser request from another origin |
| 404 | Unknown camera, event or incident, or no recording coverage |
| 409 | Conflict, such as a stale `expected_revision` or work that blocks the request |
| 422 | Invalid parameters |
| 429 | Too many requests, or the same work is already running (sign-in attempts, MCP calls, busy clip, preview or frame generators, AI reviews, imagery search); retry after `Retry-After` when present |
| 503 | A dependency (stream, detector, go2rtc) is unavailable |
| 504 | Recording clip, preview, frame or fragment generation timed out |

## Sign-in and security

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/auth/session` | Current session, whether sign-in or a setup token is required |
| POST | `/api/auth/login` | Sign in (`username`, `password`) |
| POST | `/api/auth/logout` | Sign out; answers `Clear-Site-Data: "cache"` |
| POST | `/api/auth/bootstrap` | Create the first administrator (`bootstrap_token` from a non-loopback client) |
| PUT | `/api/auth/settings` | Turn sign-in on or off (admin) |
| GET, POST | `/api/auth/users` | List or create users (admin) |
| PATCH, DELETE | `/api/auth/users/{user_id}` | Change role or display name, or delete (admin) |
| PUT | `/api/auth/users/{user_id}/password` | Set a password; ends the user's other sessions (admin) |
| GET | `/api/auth/sessions` | Signed-in browsers (admin) |
| DELETE | `/api/auth/sessions/{session_id}` | End a session (admin) |
| GET, PUT | `/api/tls` | HTTPS status; set `enabled`, `hostname`, `port` (admin) |
| POST | `/api/tls/self-signed` | Generate a self-signed certificate (admin) |
| POST | `/api/tls/upload`, `/api/tls/certificate` | Store a certificate and key from files or pasted PEM, up to 256 KB each (admin) |
| POST | `/api/tls/apply` | Restart to apply HTTPS; 409 when SurvNG cannot restart itself (admin). See [Restarting from the web interface](operations.md#restarting-from-the-web-interface) |
| GET, POST | `/api/config/api-tokens` | List token metadata; create a token, whose secret is returned once (admin) |
| DELETE | `/api/config/api-tokens/{token_id}` | Delete a token; 409 for the last one while API authentication is on (admin) |

## System

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | Liveness |
| GET | `/api/system/status` | Lifecycle, cameras, storage and detector summary |
| GET | `/api/events/stream` | Server-sent events; see [Integrations reference](integrations-reference.md#home-assistant-event-stream) |
| GET | `/api/telemetry`, `/api/telemetry/availability` | Telemetry snapshot and availability history |
| POST | `/api/telemetry/diagnostics` | Start a bounded diagnostics capture (admin) |
| GET, DELETE | `/api/telemetry/diagnostics/{session_id}` | Read it; end it (admin to end) |
| GET | `/api/accelerator` | Accelerator and device information |
| GET | `/api/logs` | Recent logs (admin) |
| GET | `/api/support-bundle` | Redacted troubleshooting bundle (admin) |
| POST | `/api/system/restart` | Restart the process: it exits with status 75 for its supervisor to start again; 409, with what to do instead, when SurvNG cannot restart itself (admin). See [Restarting from the web interface](operations.md#restarting-from-the-web-interface) |
| GET, POST | `/api/system/update` | Product update status (`refresh_remote`, `branch`); start an update (`{"branch": "v3.0"}`); 409 when no update can start. `can_update` is false when the update would need a restart SurvNG cannot perform; job status `restart_required` means the update is installed and SurvNG must be restarted (admin) |
| GET | `/api/integrations/home-assistant` | Metadata for the Home Assistant integration |
| POST | `/api/mcp` | MCP endpoint for bots; see [Integrations reference](integrations-reference.md#grok-bot-mcp) |
| GET | `/api/weather/conditions`, `/api/weather/radar` | Weather overlay data |

## Configuration

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/config` | Configuration with secrets masked |
| PUT | `/api/config` | Replace the configuration; the answer reports `apply_mode` and what restarted (admin). See [Configuration application](configuration-application.md) |
| GET | `/api/config/changes` | Who changed which setting, and when (admin) |
| PUT | `/api/config/cameras` | Save several cameras at once (admin) |
| PUT, DELETE | `/api/config/cameras/{camera_id}` | Save or remove one camera (admin) |
| PUT | `/api/config/cameras/{camera_id}/zones` | Replace a camera's zones (admin) |
| PUT | `/api/config/cameras/order` | Reorder cameras (admin) |
| POST | `/api/config/probe` | Probe a camera's streams and ONVIF capabilities (admin) |

## Cameras

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/cameras` | Cameras and their runtime state |
| GET | `/api/cameras/{id}/snapshot.jpg` | Current frame |
| GET | `/api/cameras/{id}/zone-snapshot.jpg` | Frame for zone editing |
| GET | `/api/cameras/{id}/live-info`, `/stream-info` | Live transport and stream details |
| GET | `/api/cameras/{id}/stream-source` | go2rtc stream descriptor (`source=live` or `main`) |
| GET | `/api/cameras/{id}/stream.mjpg` | MJPEG preview |
| POST | `/api/cameras/{id}/camera/start`, `/camera/stop` | Start or stop the camera (camera:control) |
| POST | `/api/cameras/{id}/recording/start`, `/recording/stop` | Start or stop recording (camera:control) |
| PUT | `/api/cameras/{id}/recording`, `/detection` | Set the recording or detection switch (camera:control) |
| PUT | `/api/cameras/{id}/incident-notifications` | `{"enabled": bool}` for this camera (camera:control) |
| PUT | `/api/cameras/{id}/zone-notifications` | A zone's notification switch (camera:control) |
| PUT | `/api/incident-notifications` | Global incident-notification switch (camera:control) |
| POST | `/api/cameras/{id}/motion-test` | Inject a manual motion test (admin) |
| GET, PUT | `/api/cameras/{id}/motion-debug` | Motion diagnostics (admin to change) |
| GET | `/api/cameras/{id}/motion-debug/{layer}.jpg` | Diagnostics layer image |

## Incidents

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/incidents/search` | Filtered incident list (parameters below) |
| GET | `/api/incidents/people` | Named people seen in the incidents a search would return |
| GET | `/api/incidents`, `/api/incidents/feed` | Incident list; compact live feed |
| GET | `/api/incidents/{incident_id}` | One incident |
| GET | `/api/incidents/detail`, `/api/incidents/by-event/{event_id}` | Incident by its events |
| GET | `/api/incidents/by-event/{event_id}/cross-camera-trace` | Cross-camera trace. `scene_object_id` with the detector `object_label` and `track_id` follows one subject of the event |
| GET | `/api/incidents/notification/{incident_id}` | Incident as sent in notifications |
| GET, POST | `/api/incident-priority-rules` | List rules and configured camera zones, or create a rule (admin) |
| PUT, DELETE | `/api/incident-priority-rules/{rule_id}` | Replace or delete a rule (admin) |
| POST | `/api/incident-priority-rules/preview` | Preview a draft rule against recent incidents (admin) |
| GET, POST | `/api/incidents/{incident_id}/analysis` | Analysis state; `POST ?start=true` starts analysis of a view that never had any (read) |
| POST | `/api/incidents/{incident_id}/corrections` | Per-object correction with `expected_revision` (admin) |
| GET | `/api/incidents/{incident_id}/title` | AI-worded title, when enabled |
| GET | `/api/incidents/{incident_id}/title/saved` | Read the latest saved title and its evidence revision without calling the provider |
| GET | `/api/incidents/{incident_id}/ai-review` | Review availability or saved review for the current revision. After an evidence change, `previous_review` contains the last saved analysis while a new review is available or pending |
| POST | `/api/incidents/{incident_id}/ai-review` | Generate and save the incident review and title together using available evidence and cross-camera context |
| GET | `/api/incidents/review-queue` | Incidents awaiting review |
| GET, PUT | `/api/incidents/{incident_id}/review` | Review verdict: `reviewed`, `keep`, `nothing_here` or null (admin to set) |
| PUT | `/api/incidents/reviews` | `{"incident_ids": [...], "verdict": ...}` with `reviewed`, `keep`, `nothing_here` or null, at most 500, all or nothing (admin) |
| GET | `/api/incidents/evidence/{observation_id}/snapshot`, `/api/incidents/observations/{observation_id}/snapshot` | Evidence pictures |
| GET | `/api/events`, `/api/events/{event_id}` | Raw events |
| GET | `/api/events/{event_id}/snapshot.jpg`, `/thumbnail.jpg` | Evidence image; thumbnail (`object_focus`, `zoom`, `aspect_w`, `aspect_h`) |
| GET | `/api/events/{event_id}/clip.mp4`, `/stream.m3u8` | Clip, and HLS around the event |
| GET | `/api/events/{event_id}/related-incidents`, `/appearance-matches` | Nearby incidents (`scene_object_id` with the detector `object_label` and `track_id` follows one subject of the event); visual appearance matches |
| POST | `/api/events/{event_id}/detect` | Re-run detection on the event (admin) |
| GET | `/api/observations`, `/api/observations/{record_id}`, `/api/observations/{sample_id}/snapshot` | Observations reached from Incidents |

### Search parameters

The incident search, feed, people facet and review queue accept one or more
comma-separated priority levels (`low`, `normal`, `high`). For example,
`priority=normal,high` matches either level. Omit the filter to include all levels. Each incident carries
`priority` and a displayable `priority_reason`.

The rule creation, replacement and preview endpoints accept the same body,
for example `{"label":"car","priority":"high","targets":[{"camera_id":"gate","zone":"Driveway"},{"camera_id":"lower-garage","zone":"Driveway"}]}`.
Use exact camera IDs and zone names from the rules listing. Each target must be
an enabled incident zone that applies to the object label. Preview returns up to
10 matching incidents from the most recent 100 established incidents. Saving a
rule changes how subsequent activity is classified.

`GET /api/incidents/search` takes `day` (or `start_day` and `end_day`, inclusive, at most 31 days; the first page then carries `day_counts`), `time_zone`, `event_type` (`object`, `motion`, or `all` for both; default `motion`, which returns motion-only incidents), `camera_id`, `object_label`, `zone`, `person_id`, `object_class`, `min_confidence`, `review` (`reviewed`, `unreviewed` or `all`), `compact`, `limit` (at most 100) and `offset`.

- `camera_id`, `object_label`, `zone`, `person_id` and `object_class` accept several comma-separated values and match any of them; different filters narrow each other. Write a comma inside a value as `%2C` and a percent sign as `%25` before URL encoding.
- `min_confidence` (0–1) keeps incidents with a detection at or above it (with `object_label`, that object must reach it). Motion-only incidents have no confidence and are left out by a threshold above 0, unless motion incidents are also requested.
- `compact=true` drops each item's per-event list (`event_ids` remains).
- Each item carries `review_verdict` and, when its picture exists, `image_version`. Passing that as `s=` on the thumbnail or snapshot URL makes the response cacheable for 30 days (`Cache-Control: private, max-age=2592000, immutable`); see [Access and security reference](access-security.md#sign-out-and-the-browser-cache).

```bash
curl -s -G http://127.0.0.1:8088/api/incidents/search \
  --data-urlencode event_type=object --data-urlencode camera_id=front-door \
  --data-urlencode object_label=person --data-urlencode min_confidence=0.8 \
  --data-urlencode limit=20
```

## Recordings and exports

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/cameras/{id}/recordings` | Recording index summary |
| GET | `/api/cameras/{id}/recordings/day`, `/day.m3u8` | One day of segments; day HLS playlist |
| GET | `/api/cameras/{id}/recordings/day/segment/{name}/init.mp4`, `/media.m4s` | Playlist media |
| GET | `/api/cameras/{id}/recordings/segment.mp4` | One segment |
| GET | `/api/cameras/{id}/recordings/window` | Segments covering a time window |
| GET | `/api/cameras/{id}/recordings/preview.jpg`, `/preview-strip.jpg` | Frame near an epoch; scrub strip |
| GET | `/api/cameras/{id}/recordings/frames.json`, `/frame.jpg` | Exact frame times and frames; see [Recording frame API](recording-frame-api.md) |
| GET | `/api/cameras/{id}/recordings/events`, `/updates` | Events in recordings; incremental day updates |
| GET | `/api/recordings/grid/day`, `/api/recordings/grid/updates` | Multi-camera day grid |
| GET | `/api/recordings/cache/status`, `/api/event-clip/settings` | Playback cache; clip window |
| GET, POST | `/api/exports` | List exports; start one (admin) |
| GET | `/api/exports/summary` | Export totals |
| POST | `/api/exports/batch` | Batch operations (admin) |
| GET | `/api/exports/{job_id}`, `/download`, `/media` | Job status, finished MP4, media links |
| PATCH | `/api/exports/{job_id}/protection`, `/metadata` | Protect, or edit label (admin) |
| DELETE | `/api/exports/{job_id}` | Delete (admin) |

```bash
curl -s -X POST http://127.0.0.1:8088/api/exports -H 'Content-Type: application/json' \
  -d '{"camera_id":"front-door","source":"main","start_epoch":1724500000,"end_epoch":1724500045}'
```

## Search

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/semantic-search/status` | Index and model status |
| POST | `/api/semantic-search` | Search by description (`query`, `limit`). Optional comma-separated incident `priority` (e.g. `normal,high`) applies before the result limit (read) |
| POST | `/api/semantic-search/visual` | Search by an event's object crop (`event_id`, `object_index`) (read) |
| POST | `/api/semantic-search/visual-frame` | Search by a normalized crop of a recorded frame (`camera_id`, `epoch`, `source`, `x`, `y`, `width`, `height`) (read) |
| GET | `/api/appearance-index/status` | Appearance index status |
| POST | `/api/appearance-index/backfill` | Backfill appearance signatures (admin) |

See [Smart Search model packages](semantic-search.md).

## People and faces

Faces are captured from recorded person events and grouped by person; a group
is named once on the People page. Every route here needs the admin role except
`/api/face-names`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/face-capture/status` | Capture status, counts and runs over previous incidents |
| POST | `/api/face-capture/seeds` | Start one (`start`, `end`, optional `cameras`) |
| POST | `/api/face-capture/seeds/{seed_id}/{action}` | Control a run (`action` is `pause`, `resume` or `cancel`) |
| GET | `/api/face-groups?status=` | Groups of faces (`unnamed`, `named` or `ignored`) |
| GET | `/api/face-groups/{group_id}` | One group, its faces and visits |
| POST | `/api/face-groups/{group_id}/name` | Name it (`name`; an existing name joins that person) |
| POST | `/api/face-groups/{group_id}/unname` | Remove its name |
| POST | `/api/face-groups/{group_id}/ignore` | Ignore it (`ignored`) |
| POST | `/api/face-groups/{group_id}/merge` | Merge it into another (`into`) |
| POST | `/api/face-captures/{face_id}/remove` | Take a face out of its group |
| GET | `/api/face-captures/{face_id}/image` | Face crop |
| GET | `/api/face-captures/by-events?ids=` | Groups seen in events |
| GET | `/api/face-captures/by-incident/{incident_id}` | Groups seen in an incident, by tracked person |
| GET | `/api/face-people` | Named people |
| GET | `/api/face-people/{person_id}` | One person, groups and visits |
| POST | `/api/face-people/{person_id}/rename` | Rename (an existing name joins them) |
| DELETE | `/api/face-people/{person_id}` | Forget the name |
| GET | `/api/face-names` | Named people, id and name only (read role) |

Names also reach incidents (`identities`), search results and MQTT
`events/identity`.

## Object classes

How classifiers name objects, train and publish: see [Object classifiers](object-classifiers.md).

Reads need the read role, and every change needs the admin role, as does
`POST .../visits` (a lookup, but a POST like the rest of the Classifier page's
tagging flow).

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/object-classifiers` | Classifiers, their classes (measured or tag-trained, tags and visits) and `state` (`active`, `smart_search_off`, `disabled`) |
| POST | `/api/object-classifiers` | Create (`key`, `name`, `labels`, optional `noun`, `background` `auto` or `tagged`, `other_prompts`, `classes`) |
| PATCH | `/api/object-classifiers/{key}` | Change `name`, `enabled`, `labels`, `noun`, `other_prompts` or `min_side` |
| DELETE | `/api/object-classifiers/{key}` | Delete it with its tags and results |
| POST | `/api/object-classifiers/{key}/classes` | Add a class (`key`, `label`, optional `prompts`), or restore an archived class with that key; 409 when an active class has it |
| PATCH | `/api/object-classifiers/{key}/classes/{class}` | Change `label`, `prompts` or `position` |
| DELETE | `/api/object-classifiers/{key}/classes/{class}` | Archive it; its tags are kept |
| POST | `/api/incidents/{incident_id}/objects/{object_id}/class` | Tag an object (`classifier`, `class` or `null` for "Not any of these", `expected_revision`); `class` must be sent |
| DELETE | `/api/incidents/{incident_id}/objects/{object_id}/class?classifier=&expected_revision=` | Remove the object's tags for that classifier |

A tag answers 409 when the incident changed since `expected_revision`, and
422 when the object has no Smart Search pictures yet.

These routes serve the **Classifier** page (`/classifier`). A visit is an
incident, with the classifier's objects in it:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/object-classifiers/{key}/review?limit=&offset=` | Visits the classifier almost named, most likely first, with `total` |
| POST | `/api/object-classifiers/{key}/visits` | `{"observation_ids": [...]}` (for example Smart Search hits) grouped into visits (admin) |
| GET | `/api/object-classifiers/{key}/tagged?class=&limit=&offset=` | Visits tagged with a class (`class=` empty for "Not any of these") |
| POST | `/api/object-classifiers/{key}/tags` | `{"class": key or null, "clear": false, "objects": [object_id, ...]}`, up to 100 objects; `class` is required unless `clear` |
| GET | `/api/object-classifiers/crops/{observation_id}` | An object's picture as JPEG |
| GET | `/api/object-classifiers/{key}/status` | Training status for the page's status line |
| POST | `/api/object-classifiers/{key}/train` | Retrain on the tags now instead of waiting for the retrain pause; answers the status (409 while Smart Search or object classifiers are off or loading) |
| GET | `/api/object-classifiers/{key}/classes/{class}/logo` | The class's logo image |
| PUT | `/api/object-classifiers/{key}/classes/{class}/logo` | Upload a logo: the request body is a PNG, JPEG, WebP or SVG image, up to 256 KB |
| DELETE | `/api/object-classifiers/{key}/classes/{class}/logo` | Remove the logo |
| GET | `/api/object-classifiers/{key}/ignored?limit=&offset=` | Visits with objects the user ignored |
| POST | `/api/object-classifiers/{key}/ignored` | `{"objects": [object_id, ...], "ignored": true}` ignores objects (`false` stops), up to 100 |

Each visit is `{incident_id, start_epoch, end_epoch, camera_ids, hint,
hint_score, answered, objects}`. `answered` is true when any object of the
incident is tagged or ignored for the classifier, including objects not listed: perhaps the
same vehicle, perhaps another, so the page keeps the visit's unanswered objects but does not
tick it for a bulk tag. Each object is `{object_id, crops, tag, class,
status, hint, hint_score, ignored}`, where `tag` is null when the object is
untagged and `""` for "Not any of these". A bulk tag needs no
`expected_revision`. It answers with `tagged` (object ids), `failed`
(`{object_id, detail}`) and the updated classifier.

Ignoring an object removes its tags for the classifier; tagging it later stops
ignoring it. Each classifier in the list carries `ignored: {visits}`. The
ignore route answers like a bulk tag.

The status answers `{state, training_in, training_delay, scoring, trained_at, named}`.
`training_in` is the number of seconds until this classifier's new tags are
trained on instead of waiting for the retrain pause, or null when nothing of
this classifier waits. `scoring` is `{done, fraction}` for the re-walk of past
crops (estimated by embedding id), or null before the classifier is prepared.
`named` counts the objects the classifier names per class, without tags, and
is refreshed at most once a minute.
Each class in the list carries `example`, the observation id of a tagged crop
with a picture (the page shows it as the class's picture; `other_example` for
"Not any of these"), or null, and `logo`, when its logo last changed, or null.
An SVG logo is served with a sandboxing Content-Security-Policy.

In incidents, each sighting in `scene_objects[].observations` carries
`recording_available`. It turns false once the recording behind the sighting has
been deleted. The sighting itself stays. Recent footage missing from the
recording index is not counted as deleted, and neither is footage older than the
index when the index was rebuilt. If it was rebuilt before this field worked this
way, run **Full Scan** and **Repair Full Findings** in Storage Maintenance once.
The field also stays true for links from before the storage was moved, and for up
to a minute after a failed check.
An MQTT incident message has the value from when it was sent. Deleting footage
does not send one.

In incidents, each named object in `scene_objects` carries `classifications`:
a list of `{classifier, classifier_name, class, label, noun, status, value}`,
where `status` is `confirmed` (tagged) or `automatic`. The incident carries
`object_classes` (values such as `delivery_vehicle:fedex`).

MQTT `events/object_class` carries `{"type": "object_class_update", "action":
"assigned" | "cleared", "classifier", "classifier_name", "class", "label",
"noun", "status", "incident_id", "object_id", "event_id", "camera_id",
"published_at"}`.

## Motion intelligence and assistant

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/motion-audit`, `/api/motion-audit/{audit_id}` | Motion audit list and detail |
| GET | `/api/motion-audit/{audit_id}/snapshot.jpg` | Audit image |
| GET | `/api/motion-effectiveness` | Effectiveness summary |
| POST | `/api/motion-audit/{audit_id}/ai-analyze`, `/ai-apply` | AI review of one audit; apply its confirmed advice (admin) |
| POST | `/api/motion-ai-reviews` | Start a Camera Advisor review (admin) |
| GET | `/api/motion-ai-reviews/latest`, `/api/motion-ai-reviews/{review_id}` | Reviews |
| POST | `/api/motion-ai-reviews/{review_id}/apply` | Apply confirmed advice (admin) |
| GET | `/api/camera-intelligence/evaluations/latest` | Latest evaluation |
| POST | `/api/camera-intelligence/evaluations/{evaluation_id}/follow-up` | Follow-up review (admin) |
| GET | `/api/system-review`, `/api/system-review/runs/{run_id}` | Site briefing and runs |
| POST | `/api/system-review/run`, `/settings`, `/runs/{run_id}/dismiss` | Run, configure or dismiss (admin) |
| POST | `/api/calibration/runs` | Start a detection tune-up (admin) |
| GET | `/api/calibration/runs`, `/api/calibration/runs/{run_id}` | Tune-up runs |
| POST | `/api/calibration/runs/{run_id}/cancel`, `/retry`, `/preview`, `/apply` | Control a run, preview or apply its recommendations (admin) |
| GET | `/api/calibration/change-sets` | Applied change sets |
| POST | `/api/calibration/change-sets/{id}/evaluate`, `/keep`, `/rollback` | Evaluate, keep or roll back (admin) |
| GET | `/api/assistant/status` | Whether the assistant is configured |
| POST | `/api/assistant/chat` | Ask the assistant (`message`, optional page context) (admin) |
| POST | `/api/incidents/{event_id}/ai-apply` | Apply a confirmed incident recommendation (admin) |

Recommendations apply only while **Allow confirmed changes** (`audit_ai.allow_apply_recommendations`) is on; SurvNG recomputes the values and rejects stale or edited proposals. The AI provider settings are `audit_ai.*`: `enabled`, `assistant_enabled`, `provider` (`openai`, `gemini`, `openai_compatible`), `api_key`, `base_url`, `model`, `assistant_reasoning_model`, `timeout_seconds` (default 45), `incident_titles_enabled` and `incident_reviews_enabled`. At most two assistant requests run at once.

## Detection and tracking

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/detector/status`, `/api/detector/models` | Detector status; available models |
| POST | `/api/detector/frame` | Detect on a frame (admin) |
| GET, POST, DELETE | `/api/detector/model-evaluation` | Model evaluation job (admin to start or cancel) |
| GET | `/api/object-tracking/catalog`, `/api/motion/pipeline/catalog` | Tracking and motion pipeline catalogs |
| GET | `/api/training/samples` | Incident samples for external labelling; see [Training samples API](training-api.md) |
| GET | `/api/training/motion-audits/{audit_id}/main.jpg` | Main-stream frame for a motion audit |

## Property, speech and HomeKit

| Method | Path | Purpose |
| --- | --- | --- |
| GET, POST | `/api/property/imagery` | The property image; search for and download imagery (admin) |
| PUT | `/api/property/layout`, `/api/property/location` | Camera and zone placement; site location (admin) |
| POST | `/api/property/zones/conform` | Fit a zone's points to the property map (admin) |
| GET | `/api/property/fov`, `/api/property/activity` | Fields of view; recent activity |
| GET | `/api/speech/status` | Speech detection status |
| GET | `/api/speech/segments`, `/api/speech/segments/{segment_id}` | Speech segments and transcripts (admin) |
| GET | `/api/homekit/status` | HomeKit status (admin) |
| POST | `/api/homekit/cameras/{id}/pairing`, `/reset-pairing` | Show pairing code; forget pairing (admin) |
| POST | `/api/homekit/worker/rebuild` | Rebuild the HomeKit worker (admin) |
| POST | `/api/homekit/nodes` | Create an encoder installer (admin) |
| DELETE | `/api/homekit/nodes/{node_id}` | Revoke an encoder (admin) |
| POST | `/api/homekit/nodes/{node_id}/resync` | Ask an encoder to sync (admin) |

Encoder nodes call the other `/api/homekit/nodes/*` and `/api/homekit/enroll/{token}` routes with their own secret or one-time token; see [HomeKit reference](homekit-reference.md#api).

## Storage and maintenance

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/retention/status` | Retention plan and state |
| POST | `/api/retention/run` | Recalculate, or clean up now (`apply`) (admin) |
| GET | `/api/maintenance/databases` | Admin-only [database health](storage-retention.md#database-health), growth estimates and pending cleanup. Missing or null measurements are unavailable. |
| GET, POST, DELETE | `/api/maintenance/storage` | Storage maintenance status; start (`apply`, `full`); cancel (admin) |

See [Storage retention](storage-retention.md).

## ONVIF inspector

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/onvif-inspector/events` | Recently received ONVIF events |
| GET | `/api/onvif-inspector/state` | Inspector state |
| POST | `/api/onvif-inspector/clear` | Clear the buffer (admin) |

Use it to see which motion topics a camera actually sends.

## Related

- [Integrations reference](integrations-reference.md)
- [Access and security reference](access-security.md)
- [Recording frame API](recording-frame-api.md)
- [Training samples API](training-api.md)
- API module boundaries, for developers: `docs/engineering/api-architecture.md` in the repository
