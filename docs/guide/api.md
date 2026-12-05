# HTTP API

SurvNG exposes an HTTP API used by the browser UI and by automations. This page is the operator-friendly map of those endpoints. Interactive OpenAPI docs are also available at `/docs` on the SurvNG host when the service is running (with your configured `base_path` prefix, for example `/survng/docs`).

## Conventions

- Base URL example: `http://127.0.0.1:8088`
- If `base_path` is `/survng`, browser URLs look like `http://host:8088/survng/...`
- Unprefixed `/api/...` routes remain available to local clients
- JSON request and response bodies unless a path ends with `.jpg`, `.mp4`, or `.m3u8`
- Timestamps are generally ISO 8601; some recording endpoints use Unix epoch seconds

### Authentication

Browser users and API tokens are optional and off by default.

#### Browser sessions

Enable sign-in under **Admin → Access**. The UI then uses an HTTP-only session cookie after `POST /api/auth/login`.

| Role | Typical use |
| --- | --- |
| `admin` | Full console, including configuration |
| `viewer` | Watch and review; cannot change configuration |

#### API tokens

When API authentication is enabled, send:

```http
Authorization: Bearer YOUR_TOKEN
```

| Scope | Typical use |
| --- | --- |
| `read` | List cameras, incidents, recordings, status |
| `camera:control` | Start/stop camera, recording, detection |
| `admin` | Change configuration, run maintenance, most POST/PUT/PATCH/DELETE |

`GET /api/health` and the sign-in routes stay reachable without a session.

See [Integrations](integrations.md) for creating tokens and [Access](access.md) for browser users.

### Quick health check

```bash
curl -s http://127.0.0.1:8088/api/health
```

```json
{"status":"ok"}
```

---

## System and status

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | Liveness |
| GET | `/api/system/status` | Lifecycle, cameras, storage, detector summary |
| GET | `/api/telemetry` | Detailed telemetry snapshot |
| POST | `/api/telemetry/diagnostics` | Start a diagnostics capture |
| GET | `/api/telemetry/diagnostics/{session_id}` | Read diagnostics session |
| DELETE | `/api/telemetry/diagnostics/{session_id}` | End diagnostics session |
| GET | `/api/accelerator` | Accelerator / device info |
| GET | `/api/detector/status` | Object detector status |
| GET | `/api/detector/models` | Discoverable models |
| GET | `/api/object-tracking/catalog` | Tracking engine catalog |
| GET | `/api/motion/pipeline/catalog` | Motion pipeline catalog |
| GET | `/api/integrations/home-assistant` | Home Assistant integration summary |
| GET | `/api/logs` | Recent logs (`admin`) |
| GET | `/api/events/stream` | Server-sent events for live UI updates |
| GET | `/api/auth/session` | Current browser session |
| POST | `/api/auth/login` | Sign in |
| POST | `/api/auth/logout` | Sign out |
| GET | `/api/auth/users` | List local users (`admin`) |
| GET | `/api/support-bundle` | Download a redacted troubleshooting bundle (`admin`) |
| GET | `/api/tls` | HTTPS certificate status (`admin`) |
| POST | `/api/tls/upload` | Store a PEM certificate and key from files (`admin`) |
| POST | `/api/tls/certificate` | Store pasted PEM certificate and key (`admin`) |

### Example: system status

```bash
curl -s http://127.0.0.1:8088/api/system/status | python -m json.tool
```

---

## Cameras

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/cameras` | List cameras and runtime state |
| GET | `/api/cameras/{camera_id}/snapshot.jpg` | Fresh snapshot |
| GET | `/api/cameras/{camera_id}/zone-snapshot.jpg` | Snapshot for zone editing |
| GET | `/api/cameras/{camera_id}/live-info` | Live transport details |
| GET | `/api/cameras/{camera_id}/stream-source` | go2rtc stream descriptor (`source=live\|main`) |
| GET | `/api/cameras/{camera_id}/stream.mjpg` | MJPEG preview stream |
| POST | `/api/cameras/{camera_id}/camera/start` | Start camera (`camera:control`) |
| POST | `/api/cameras/{camera_id}/camera/stop` | Stop camera (`camera:control`) |
| POST | `/api/cameras/{camera_id}/recording/start` | Start recording (`camera:control`) |
| POST | `/api/cameras/{camera_id}/recording/stop` | Stop recording (`camera:control`) |
| PUT | `/api/cameras/{camera_id}/recording` | Set recording enabled flag (`camera:control`) |
| PUT | `/api/cameras/{camera_id}/detection` | Set detection enabled flag (`camera:control`) |
| POST | `/api/cameras/{camera_id}/motion-test` | Inject a manual motion test |
| GET/PUT | `/api/cameras/{camera_id}/motion-debug` | Motion diagnostics controls |
| GET | `/api/cameras/{camera_id}/motion-debug/{layer}.jpg` | Diagnostics layer image |

### Example: list cameras

```bash
curl -s http://127.0.0.1:8088/api/cameras | python -m json.tool
```

### Example: Home Assistant stream descriptor

```bash
curl -s 'http://127.0.0.1:8088/api/cameras/front-door/stream-source?source=live'
```

---

## Configuration

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/config` | Current configuration (secrets masked) |
| PUT | `/api/config` | Replace configuration (`admin`) |
| PUT | `/api/config/cameras/{camera_id}` | Update one camera (`admin`) |
| DELETE | `/api/config/cameras/{camera_id}` | Remove camera (`admin`) |
| PUT | `/api/config/cameras/{camera_id}/zones` | Replace zones (`admin`) |
| PUT | `/api/config/cameras/order` | Reorder cameras (`admin`) |
| POST | `/api/config/probe` | Probe camera/ONVIF capabilities (`admin`) |
| GET | `/api/config/api-tokens` | List token metadata |
| POST | `/api/config/api-tokens` | Create token (`admin`) |
| DELETE | `/api/config/api-tokens/{token_id}` | Delete token (`admin`) |

### Example: read masked config

```bash
curl -s http://127.0.0.1:8088/api/config | python -m json.tool
```

---

## Incidents and events

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/events` | Recent raw events |
| GET | `/api/incidents` | Incident list |
| GET | `/api/incidents/feed` | Compact live feed |
| GET | `/api/incidents/detail` | Detailed incident payload |
| GET | `/api/incidents/search` | Filtered incident search |
| PUT | `/api/incidents/reviews` | Set or clear one verdict on several incidents (`{"incident_ids": [...], "verdict": "reviewed" \| null}`, at most 500, all or nothing) |
| GET | `/api/incidents/by-event/{event_id}` | Incident containing an event |
| GET | `/api/events/{event_id}/snapshot.jpg` | Full evidence image |
| GET | `/api/events/{event_id}/thumbnail.jpg` | Resized thumbnail (`object_focus=true` crops to detected objects from the full snapshot before resize; optional `zoom`, `aspect_w`, `aspect_h`) |
| GET | `/api/events/{event_id}/clip.mp4` | Generated clip |
| GET | `/api/events/{event_id}/stream.m3u8` | HLS around the event |
| GET | `/api/events/{event_id}/related-incidents` | Nearby related incidents |
| GET | `/api/events/{event_id}/appearance-matches` | Visual appearance matches |
| POST | `/api/events/{event_id}/detect` | Re-run detection helpers |
| POST | `/api/incidents/{event_id}/ai-apply` | Apply confirmed incident AI recommendation |

### Example: search person incidents on one camera

```bash
curl -s -G 'http://127.0.0.1:8088/api/incidents/search' \
  --data-urlencode 'event_type=object' \
  --data-urlencode 'camera_id=front-door' \
  --data-urlencode 'object_label=person' \
  --data-urlencode 'min_confidence=0.8' \
  --data-urlencode 'limit=20' | python -m json.tool
```

`min_confidence` (0 to 1) keeps incidents with a detection at or above that confidence; with `object_label` set, that object must reach it. An incident with no detections (motion only) has none to compare, so a threshold above 0 leaves it out. `camera_id`, `object_label`, `zone` and `person_id` each accept several values separated by commas and match any of them; different filters narrow each other. Inside a value, write a comma as `%2C` and a percent sign as `%25` (before URL encoding). `review=unreviewed` or `review=reviewed` keeps incidents without or with a Reviewed or Nothing here verdict. `compact=true` leaves out each item's per-event list (`event_ids` remains), which is most of a busy incident's card. `object_class=delivery_vehicle:fedex` keeps incidents with an object of that class (see [Object classes](#object-classes)); several values separated by commas (at most 128) match any of them, and the facets list the classes in use as `object_classes`.

Each item carries `review_verdict` (`reviewed`, `keep`, `nothing_here` or null) and, when its picture is on disk, `image_version`. Passing that value as `s=` to the item's thumbnail or snapshot URL lets the browser keep the response for 30 days (`Cache-Control: private, max-age=2592000, immutable`; see [Access](access.md#sign-out-and-cached-pictures)); without it the image is revalidated on every use. `limit` is capped at 100; page with `offset`.

Exact query parameter names follow the live OpenAPI schema at `/docs` if your build adds filters.

---

## Recordings, timeline, and exports

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/cameras/{camera_id}/recordings` | Recording index summary |
| GET | `/api/cameras/{camera_id}/recordings/day` | One day of segments |
| GET | `/api/cameras/{camera_id}/recordings/day.m3u8` | Day HLS playlist |
| GET | `/api/cameras/{camera_id}/recordings/window` | Segments covering a window |
| GET | `/api/cameras/{camera_id}/recordings/preview.jpg` | Frame near an epoch |
| GET | `/api/cameras/{camera_id}/recordings/events` | Events overlapping recordings |
| GET | `/api/cameras/{camera_id}/recordings/updates` | Incremental day updates |
| GET | `/api/recordings/grid/day` | Multi-camera day grid |
| GET | `/api/recordings/grid/updates` | Grid incremental updates |
| POST | `/api/exports` | Start export job |
| GET | `/api/exports` | List exports |
| GET | `/api/exports/summary` | Export totals |
| POST | `/api/exports/batch` | Batch export operations |
| GET | `/api/exports/{job_id}` | Job status |
| GET | `/api/exports/{job_id}/download` | Download finished file |
| GET | `/api/exports/{job_id}/media` | Media URL helpers |
| PATCH | `/api/exports/{job_id}/protection` | Protect / unprotect |
| PATCH | `/api/exports/{job_id}/metadata` | Edit export metadata |
| DELETE | `/api/exports/{job_id}` | Delete export |

### Example: exact frame at a timestamp

```bash
curl -s -o frame.jpg \
  'http://127.0.0.1:8088/api/cameras/front-door/recordings/preview.jpg?epoch=1724500000&source=main&width=1280&exact=true' \
  -D -
```

Response headers can include `X-SurvNG-Requested-Timestamp` and `X-SurvNG-Actual-Timestamp`. Details: [Recording frame API](../recording-frame-api.md).

### Example: start an export

```bash
curl -s -X POST http://127.0.0.1:8088/api/exports \
  -H 'Content-Type: application/json' \
  -d '{
    "camera_id": "front-door",
    "source": "main",
    "start_epoch": 1724500000,
    "end_epoch": 1724500045
  }'
```

Field names must match your running build’s OpenAPI schema — use `/docs` if this example needs adjusting for a newer export payload.

---

## Smart Search

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/semantic-search/status` | Index and model status |
| POST | `/api/semantic-search` | Search by text description |
| POST | `/api/semantic-search/visual` | Search by object crop from an event |
| POST | `/api/semantic-search/visual-frame` | Search by a normalized crop from a recorded frame |

### Example

```bash
curl -s -X POST http://127.0.0.1:8088/api/semantic-search \
  -H 'Content-Type: application/json' \
  -d '{"query":"person in a red jacket","limit":20}' | python -m json.tool
```

```bash
curl -s -X POST http://127.0.0.1:8088/api/semantic-search/visual \
  -H 'Content-Type: application/json' \
  -d '{"event_id":123,"object_index":0,"limit":20}' | python -m json.tool
```

For a Timeline frame crop, provide the source camera and epoch plus normalized
crop coordinates:

```bash
curl -s -X POST http://127.0.0.1:8088/api/semantic-search/visual-frame \
  -H 'Content-Type: application/json' \
  -d '{"camera_id":"front-door","epoch":1788012123.5,"source":"main","x":0.2,"y":0.15,"width":0.4,"height":0.6,"limit":20}' \
  | python -m json.tool
```

Setup: [Smart Search model packages](../semantic-search.md).
Roadmap: [Forensic visual search](../forensic-visual-search.md).

---

## People and faces

Faces are captured from recorded person events and grouped by person; a group
is named once on the People page. Every route here needs the admin role except
`/api/face-names`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/face-capture/status` | Capture status, counts and runs over previous incidents |
| POST | `/api/face-capture/seeds` | Start one (`start`, `end`, optional `cameras`) |
| POST | `/api/face-capture/seeds/{seed_id}/{pause\|resume\|cancel}` | Control a run |
| GET | `/api/face-groups?status=unnamed\|named\|ignored` | Groups of faces |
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

---

## Object classes

Classifiers name objects from their Smart Search pictures: the built-in
**Delivery vehicle** classifier tells FedEx, UPS, USPS and Amazon vehicles
apart (detector label `car`), and an administrator can add classifiers for
any detector label (for example names of cats) and classes to a classifier.
Classes the built-in classifier was measured on work at once; any other class
names objects once it has tags from 2 visits. Reads need the read role, and
every change needs the admin role, as does `POST .../visits` (a lookup, but a
POST like the rest of the Classifier page's tagging flow). Smart Search must be on;
`semantic_search.object_classifiers: false` stops the background job.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/object-classifiers` | Classifiers, their classes (measured or tag-trained, tags and visits) and state |
| POST | `/api/object-classifiers` | Create (`key`, `name`, `labels`, optional `noun`, `background` `auto` or `tagged`, `other_prompts`, `classes`) |
| PATCH | `/api/object-classifiers/{key}` | Change `name`, `enabled`, `labels`, `noun`, `other_prompts` or `min_side` |
| DELETE | `/api/object-classifiers/{key}` | Delete it with its tags and results |
| POST | `/api/object-classifiers/{key}/classes` | Add a class (`key`, `label`, optional `prompts`) |
| PATCH | `/api/object-classifiers/{key}/classes/{class}` | Change `label`, `prompts` or `position` |
| DELETE | `/api/object-classifiers/{key}/classes/{class}` | Archive it: it stops naming objects; its tags are kept |
| POST | `/api/incidents/{incident_id}/objects/{object_id}/class` | Tag an object (`classifier`, `class` or `null` for "Not any of these", `expected_revision`); `class` must be sent |
| DELETE | `/api/incidents/{incident_id}/objects/{object_id}/class?classifier=&expected_revision=` | Remove the object's tags for that classifier |

A tag answers 409 when the incident changed since `expected_revision`, and
422 when the object has no Smart Search pictures yet.

The **Classifier** page (`/classifier`, administrators) tags many visits at
once. A visit is an incident, with the classifier's objects in it:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/object-classifiers/{key}/review?limit=&offset=` | Visits the classifier almost named, most likely first, with `total` |
| POST | `/api/object-classifiers/{key}/visits` | `{"observation_ids": [...]}` (for example Smart Search hits) grouped into visits (admin) |
| GET | `/api/object-classifiers/{key}/tagged?class=&limit=&offset=` | Visits tagged with a class (`class=` empty for "Not any of these") |
| POST | `/api/object-classifiers/{key}/tags` | `{"class": key or null, "clear": false, "objects": [object_id, ...]}`, up to 100 objects; `class` is required unless `clear` |
| GET | `/api/object-classifiers/crops/{observation_id}` | An object's picture as JPEG |
| GET | `/api/object-classifiers/{key}/status` | Training status for the page's status line |
| POST | `/api/object-classifiers/{key}/train` | Retrain on the tags now instead of after the 2-minute pause; answers the status (409 while Smart Search or object classifiers are off or loading) |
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
status, hint, hint_score}`, where `tag` is null when the object is untagged
and `""` for "Not any of these". A bulk tag needs no `expected_revision`. It
answers with `tagged` (object ids), `failed` (`{object_id, detail}`) and the
updated classifier.

Ignoring an object ("can't tell") takes it out of the review queue and out of
training: its tags for the classifier are removed. Tagging it later stops
ignoring it. Each object in a visit also carries `ignored`, and each
classifier in the list carries `ignored: {visits}`. The ignore route answers
like a bulk tag.

The status answers `{state, training_in, training_delay, scoring, trained_at, named}`.
`training_in` is the number of seconds until this classifier's new tags are
trained on, or null when nothing of this classifier waits. Tags wait for a
2-minute pause in tagging; a classifier edit applies after 5 seconds. `scoring` is `{done, fraction}` for the re-walk of past
crops (estimated by embedding id), or null before the classifier is prepared.
`named` counts the objects the classifier names per class, without tags, and
is refreshed at most once a minute.
Each class in the list carries `example`, the observation id of a tagged crop
with a picture (the page shows it as the class's picture; `other_example` for
"Not any of these"), or null, and `logo`, when its logo last changed, or null.
An SVG logo is served with a sandboxing Content-Security-Policy.

In incidents, each named object in `scene_objects` carries `classifications`:
a list of `{classifier, classifier_name, class, label, noun, status, value}`,
where `status` is `confirmed` (tagged) or `automatic`. The incident carries
`object_classes` (values such as `delivery_vehicle:fedex`) and its summary
uses the class ("FedEx vehicle observed"). The object's `label` stays the
detector's (`car`), so `object_label` filters are unchanged.

When a class reaches or leaves an object of an incident that ended less than
30 minutes ago, the incident is published again on `events/incidents`, and
MQTT `events/object_class` carries `{"type": "object_class_update", "action":
"assigned" | "cleared", "classifier", "classifier_name", "class", "label",
"noun", "status", "incident_id", "object_id", "event_id", "camera_id",
"published_at"}`. Like `events/identity`, it is best effort. Classifying
older incidents (the first run over the archive, or after a classifier
changes) publishes nothing. A tag publishes the incident on
`events/incidents` only.

---

## Motion intelligence and assistant

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/motion-audit` | Motion audit list |
| GET | `/api/motion-audit/{audit_id}` | Audit detail |
| GET | `/api/motion-audit/{audit_id}/snapshot.jpg` | Audit image |
| GET | `/api/motion-effectiveness` | Effectiveness summary |
| POST | `/api/motion-audit/{audit_id}/ai-analyze` | Analyze one audit |
| POST | `/api/motion-audit/{audit_id}/ai-apply` | Apply confirmed audit advice |
| POST | `/api/motion-ai-reviews` | Start camera intelligence review |
| GET | `/api/motion-ai-reviews/latest` | Latest review |
| GET | `/api/motion-ai-reviews/{review_id}` | Review detail |
| POST | `/api/motion-ai-reviews/{review_id}/apply` | Apply confirmed review advice |
| GET | `/api/camera-intelligence/evaluations/latest` | Latest evaluation |
| POST | `/api/camera-intelligence/evaluations/{evaluation_id}/follow-up` | Follow-up review |
| GET | `/api/assistant/status` | Assistant readiness |
| POST | `/api/assistant/chat` | Chat with tools |
| POST | `/api/calibration/runs` | Start detection tune-up |
| GET | `/api/calibration/runs` | List tune-up runs |
| GET | `/api/calibration/runs/{run_id}` | Run detail |
| POST | `/api/calibration/runs/{run_id}/cancel` | Cancel run |
| POST | `/api/calibration/runs/{run_id}/retry` | Retry run |
| POST | `/api/calibration/runs/{run_id}/preview` | Preview recommendations |
| POST | `/api/calibration/runs/{run_id}/apply` | Apply selected recommendations |
| GET | `/api/calibration/change-sets` | Applied change sets |
| POST | `/api/calibration/change-sets/{change_set_id}/evaluate` | Evaluate after wait |
| POST | `/api/calibration/change-sets/{change_set_id}/keep` | Keep changes |
| POST | `/api/calibration/change-sets/{change_set_id}/rollback` | Roll back changes |

### Example: assistant chat

```bash
curl -s -X POST http://127.0.0.1:8088/api/assistant/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"Which cameras need attention?"}' | python -m json.tool
```

---

## Detection utilities

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/detector/frame` | Detect on an uploaded/selected frame |
| GET | `/api/detector/model-evaluation` | Evaluation job status |
| POST | `/api/detector/model-evaluation` | Start evaluation |
| DELETE | `/api/detector/model-evaluation` | Cancel evaluation |
| GET | `/api/appearance-index/status` | Appearance index status |
| POST | `/api/appearance-index/backfill` | Backfill appearance signatures |
| GET | `/api/event-clip/settings` | Clip window settings |
| GET | `/api/recordings/cache/status` | Playback cache status |

---

## Training samples

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/training/samples` | Paginated incident samples for external labeling |

### Example

```bash
curl -s -G 'http://127.0.0.1:8088/api/training/samples' \
  --data-urlencode 'start_at=2026-08-01T00:00:00-04:00' \
  --data-urlencode 'end_at=2026-08-08T00:00:00-04:00' \
  --data-urlencode 'camera_ids=gate,front-door' \
  --data-urlencode 'object_labels=person,car' \
  --data-urlencode 'limit=100' | python -m json.tool
```

Full contract: [Training samples API](../training-api.md).

---

## Operations and maintenance

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/retention/status` | Retention plan / status |
| POST | `/api/retention/run` | Run retention cleanup |
| GET | `/api/maintenance/storage` | Storage maintenance status |
| POST | `/api/maintenance/storage` | Start storage maintenance |
| DELETE | `/api/maintenance/storage` | Cancel storage maintenance |
| POST | `/api/system/restart` | Request process restart |
| GET | `/api/system/update` | Product update status; optional `refresh_remote` and `branch` query parameters |
| POST | `/api/system/update` | Start product update; optional `{"branch":"v1.2"}` body |

---

## ONVIF inspector

Prefix: `/api/onvif-inspector`

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/onvif-inspector/events` | Recent inspected ONVIF events |
| GET | `/api/onvif-inspector/state` | Inspector state |
| POST | `/api/onvif-inspector/clear` | Clear buffer |

Useful when learning which motion topics a camera actually emits.

---

## Errors you may see

| Code | Meaning |
| --- | --- |
| 401 | API auth enabled and token missing/invalid |
| 403 | Token lacks required scope |
| 404 | Unknown camera, event, or missing recording coverage |
| 409 | Conflict such as active storage or AI work blocking restart |
| 503 | Dependency unavailable (stream, detector, go2rtc) |

---

## Related reading

- [Integrations](integrations.md)
- [API architecture](../api-architecture.md) (developer-oriented module boundaries)
- [Recording frame API](../recording-frame-api.md)
- [Training samples API](../training-api.md)
