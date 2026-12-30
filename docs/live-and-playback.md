# Live view and playback

Settings, limits and endpoints behind the guide pages [Live view](guide/live.md), [Property](guide/property.md), [Timeline](guide/timeline.md), [Exports](guide/exports.md) and [Weather](guide/weather.md). Recording-frame endpoints used by Timeline scrubbing and frame stepping are in [Recording frame API](recording-frame-api.md).

## Live tiles

| Behaviour | Value |
| --- | --- |
| Tile picture while idle | `snapshot.jpg` of the sub stream, refreshed every 2 s (12 s for non-primary tiles on a phone) while the tile and page are visible |
| Tile switches to live video | for 30 s after the camera's last motion, or while a mouse pointer rests on the tile |
| Live transport | WebRTC first; the overlay header shows the transport in use (WebRTC, MSE, MJPEG, Recording or Snapshot) |
| Enlarged view default stream | Main on a desktop, Sub on a phone; the choice is remembered per camera in the browser |
| Idle pause | live media stops after 15 minutes without user activity on the page; recording is unaffected |
| Camera controls in the tile menu | need the `camera:control` API scope or an administrator session |

Layout choices (density, Automatic / Focus / Custom, custom order and sizes, primary camera) are stored in the browser, not on the server.

## Live view framing and lens

Set per camera in **Admin → Cameras → Settings → Live view framing**. These are display-only: recordings, snapshots, thumbnails, exports, detection, the incident player, frame stepping and scrub previews all keep the picture as the camera sends it. Saving them does not restart the camera.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| Tile fill | `cameras[].live_view.{main,live}.fit` | `cover` | `cover` fills the tile and crops edges; `contain` shows the whole image |
| Focus: Horizontal / Vertical (%) | `...focal_x`, `...focal_y` | 50, 50 | Point kept in view when cropping |
| Display zoom (×) | `...zoom` | 1.0 | 1.0 to 3.0 |
| Picture shape | `cameras[].live_view.lens.projection` | `standard` | `fisheye` (round image circle) or `panorama` (stitched wide strip) |
| Field of view (°) | `lens.fov_degrees` | 180 | 90 to 220 |
| Circle radius (% of width) | `lens.radius` | 50 | Fisheye only; 10 to 100 |
| (none) | `lens.center_x`, `lens.center_y` | 50, 50 | Fisheye circle centre, % of frame width and height |
| Vertical field of view (°, blank = automatic) | `lens.vertical_fov_degrees` | `null` | Panorama only; 20 to 180; `null` derives it from the frame shape |

Framing applies separately to the Main (`main`) and Sub (`live`) streams. A flattened view is drawn in the browser. In the enlarged live view, the Timeline player and the incident preview it can be dragged and zoomed; tiles always use the panning view. **Fit / Pan** is stored in the browser and applies to every fisheye and panorama camera. Detection boxes and the Timeline AI overlay use the original picture so they line up with the objects.

## Property

Property layout is stored in the configuration under `property`; the aerial photo is stored under the storage directory at `property/aerial.jpg`.

- Imagery: addresses are geocoded with Nominatim. Candidates come from Esri World Imagery (global) and USGS NAIP (where covered). Among candidates whose ground resolution is within 15% of the sharpest, the most recent capture is kept. Downloads are limited to those three hosts.
- `property.image.width_m` (and height) is 20 to 2000 m.
- Camera placements: `camera_id`, `make`, `model`, `hfov_deg` (1 to 180), `x`, `y` (fractions of the photo), `heading_deg` (0 to 360, north up), `range_m` (1 to 500, default 20). `GET /api/property/fov` looks up the field of view for a make and model.
- Zone overlays: `camera_id`, `zone_name` and up to 32 `points`. They are drawings only and never change the camera's zone.
- **Conform** (`POST /api/property/zones/conform`) sends the photo and the rough outline to the configured AI provider and returns 8 to 32 points that must stay within a few meters of the rough outline. It needs the AI provider enabled with a vision-capable model (**Admin → Integrations → AI Provider**). The suggestion is not saved until accepted.
- Zone highlights come from `GET /api/property/activity` and fade over 90 seconds.
- Notification switches write the same camera and zone incident notification settings as the rest of SurvNG.
- Reading Property needs the `read` scope. Layout, location, imagery and **Conform** changes need `admin`; the notification switches need `camera:control`, like the camera notification settings elsewhere.

## Timeline

| Behaviour | Value |
| --- | --- |
| Link parameters | `/timeline?camera=<id>&at=<epoch>&source=<main or live>&date=<YYYY-MM-DD>&event=<id>`; Find similar adds `trail=<ids>` and `query_mode` |
| Playback speeds | 0.5x, 1x, 2x, 4x |
| Rail zoom | 15 minutes, 1 hour, 6 hours, 24 hours |
| Catch up quiet-stretch thresholds | 2, 5, 15, 30 minutes |
| All cameras grid | each tile plays a 15-minute window of its camera; the page playhead is the only clock |
| Frame stepping | single-camera view only, paused player; see [Recording frame API](recording-frame-api.md#frame-stepping) |
| AI overlay | the browser sends sampled frames of the playing video to `POST /api/detector/frame` (confidence 0.35) and draws the boxes; nothing is stored. Needs the `admin` scope |

Timeline **Find similar** is described in [Forensic visual search](forensic-visual-search.md).

## Exports

Exports are made one at a time by a background worker and served as MP4 (clips) or MP4 timelapses.

| Limit | Value |
| --- | --- |
| Video clip length | up to 24 hours |
| Timelapse range | up to 7 days |
| Timelapse **Capture every** | 5 s, 10 s, 30 s, 1 min, 5 min in the interface (API: 1 to 3600 s) |
| Timelapse **Playback** | 24, 30 or 60 FPS (API: 1 to 60) |
| **Resolution** | output height 480p to 2160p, or Original; width follows the camera's aspect ratio |
| Unprotected exports kept | 24 hours after they finish |
| Export storage budget | 20 GB; the oldest unprotected exports are deleted first when it is exceeded. Protected exports count toward it but are never deleted automatically |
| Name | up to 120 characters |

Clips skip recording gaps and join source-format changes into one H.264 file. Exports are written to media locations that allow exports; see [Storage](storage.md).

Endpoints: `POST /api/exports`, `GET /api/exports`, `GET /api/exports/summary`, `GET /api/exports/{id}`, `GET /api/exports/{id}/download`, `GET /api/exports/{id}/media`, `PATCH /api/exports/{id}/protection`, `PATCH /api/exports/{id}/metadata`, `POST /api/exports/batch` (`protect`, `unprotect`, `delete`; up to 100 ids), `DELETE /api/exports/{id}` (cancels a running job; `?force=true` deletes a protected one). Reading and downloading need `read`; every other call needs `admin`. See [HTTP API](http-api.md).

## Weather tile

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| Show weather and radar in Live | `weather.enabled` | `false` | Enabling requires both coordinates |
| Location name | `weather.name` | `Local weather` | 1 to 80 characters |
| Latitude | `weather.latitude` | `null` | −85 to 85 (map projection limit) |
| Longitude | `weather.longitude` | `null` | −180 to 180 |
| Units | `weather.units` | `imperial` | `imperial` (°F, mph) or `metric` (°C, km/h) |
| Radar zoom | `weather.radar_zoom` | 6 | 2 to 7 |
| Animate recent radar | `weather.animate` | `true` | Starts paused when the browser asks for reduced motion |

Providers are fixed in code:

- [Open-Meteo](https://open-meteo.com/en/docs) supplies modelled current conditions and a 12-hour forecast. The server requests them and caches a success for 10 minutes. The coordinates are sent to Open-Meteo.
- [RainViewer](https://www.rainviewer.com/api/weather-maps-api.html) supplies the radar frame list (cached 5 minutes) and radar tiles: about two hours at ten-minute steps, zoom 7 at most, no forecast frames and no severe-weather alerts. The radar time shown is when the composite was generated.
- [OpenStreetMap](https://www.openstreetmap.org/copyright) supplies the base map. Map and radar images load directly in the browser, so those providers see the area viewed.

The browser polls once a minute while the tile is visible; upstream requests are shared by all viewers. A failed upstream request is retried after 30 seconds, doubling up to 15 minutes, and the last good response is kept. Conditions are marked stale after 20 minutes without a refresh, radar after 15. Changing the location or units starts a fresh conditions cache.

`GET /api/weather/conditions` and `GET /api/weather/radar` need the `read` scope and return 404 while weather is disabled. Read the [Open-Meteo terms](https://open-meteo.com/en/pricing), [RainViewer terms](https://www.rainviewer.com/api.html) and [OSM tile policy](https://operations.osmfoundation.org/policies/tiles/) before enabling it.
