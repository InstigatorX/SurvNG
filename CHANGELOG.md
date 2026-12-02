# Changelog

## Unreleased

- **No incidents from a one-frame insect at night or a parked car broken up by
  light or snow.** In the camera's black-and-white infrared view, something
  seen in only one frame (an insect crossing the lens) no longer counts as
  activity; colour frames are unchanged. A parked car SurvNG already knows no
  longer raises incidents when a light switching off or snow at the lens
  splits or shortens its box: a box lying on the car's place is treated as the
  car when the car is still there before and after it, and a change on a known
  parked car never counts as activity by itself. A second vehicle stopping in
  front of a parked one still counts. Decisions list such boxes in
  `still_place_observation_ids`; stored observations are unchanged. See
  `docs/incident-evidence-data-path.md`.
- **Tapo cameras.** "Person left" ends motion instead of starting a new
  detection and an episode that never closed. The Tapo smart-event,
  intrusion, line-crossing and tamper detectors, previously ignored, are
  camera motion of unknown class, and Tapo vehicle, pet and package fields
  start and stop. Dropped event connections are retried on the same
  subscription instead of resubscribing about 75 times in 10 minutes, and
  repeated copies of the same event are skipped. Event topics ending in `/.`
  match again. Event subscriptions now last 10 minutes instead of an hour and
  renew on time on cameras with a skewed clock. See `docs/guide/cameras.md`.
- **Doorbell presses open an incident and notify.** Tick **This camera is a
  doorbell** on a camera with ONVIF (off by default; many cameras send
  doorbell events without a button). A press opens an incident even when
  nobody is detected and whatever the zones cover, in every motion mode.
  **Doorbell notifications** (`cameras[].doorbell.notify`: `always` by
  default, `motion`, or `never`) chooses whether it alerts; the camera's
  notification switch still wins. Reolink's Visitor topic is recognized by
  default and other topics can be listed in `cameras[].doorbell.topics`. A
  30-second cooldown and at most 5 presses in 5 minutes bound a stuck
  button. Incidents show a Doorbell trigger. See `docs/guide/cameras.md`.
- **Generic camera motion no longer opens an incident on its own.** Only a
  camera report naming a person, vehicle, animal or face, a manual test or
  speech skips verification. A plain motion notice (for example rain on a
  CellMotionDetector) now needs a detection confirmed across frames, so one
  unconfirmed detection can no longer turn rain into an incident. See
  `docs/adaptive-motion.md`.
- **Incident snapshots show the whole path** of each tracked object, drawn as
  a smooth trail.
- **Double-check a parked car before alerting.** In falling snow, or when a
  porch light switched off, a car SurvNG already knew was parked could read
  as undecided activity and raise an incident and a zone alert on its own.
  When the only support for an incident is such a car at its own place, the
  incident now waits for a clearer look before anything is published: a later
  frame showing the car still in its place drops it (the incident is marked
  unconfirmed and its unpublished zone alerts are removed), a frame showing it
  leaving publishes at once, and with no clearer look it is published when
  the time runs out. The new **Double-check a parked car before alerting**
  setting (`detector.parked_double_check_seconds`: 0 (Off), 3, 5, 10 or 30,
  default 5; per camera `inherit` or one of those) sets the wait and applies
  without a restart. People, new arrivals, anything seen moving, and incidents
  with any other support are never held. It applies only while "Parked and
  fixed objects" is Enforce and "When a learned object is just sitting there"
  is "Ignore it until it moves". HomeKit motion still triggers at once, and an
  incident already published is never taken back. Each decision records the
  value it used; decisions recorded before the setting are not held.
- **Timeline player controls on one row.** **Find similar** follows the date
  controls, and Previous, Next, Nearby, Export and Main/Sub sit on the same
  row, pushed to the right; a narrow player wraps them to a second row,
  still on the right. A fisheye or panorama camera's **Fit / Pan** and
  **Flat / Round** sit just above the controls instead of under them.
- **Incident player: the close button shows in the light theme.** It took
  the page's dark text colour over its dark backing, so it only appeared on
  hover. It is now light on dark in every theme.
- **Parked and fixed objects: a subject must be known for a few minutes
  before it is ignored.** A vehicle seen still at the same place in two
  earlier incidents used to become scene context at once, even when those
  incidents were seconds apart, so a car that stopped for a drop-off could be
  ignored about a minute after it stopped. Every scene-context rule, and
  establishment's role for an unstamped box, now also requires the subject to
  have been known at that place for 3 minutes at the `high` stationary object
  tolerance, 5 at `balanced` and 10 at `low`, measured at each event's own
  time. Until then it is admitted like an unknown subject, and its sightings
  still count toward learning it. A newly parked vehicle therefore raises on
  every trigger for that long. Stored evidence records
  `scene_context_memory_known_seconds` and `scene_context_min_known_seconds`.
- **Parked and fixed objects: a remembered vehicle partly hidden stays the
  remembered one.** When people walked in front of a parked car, its smaller
  box no longer matched the memory, so the car was admitted again and learned
  a second time. A vehicle box is now recognised as a remembered vehicle
  partly hidden when it lies within the remembered box, shares three of its
  edges, still shows at least half of it, another detection in the same
  frame covers the hidden part, and the remembered vehicle was seen whole
  and still within the last 3 minutes. Such a sighting is judged with the remembered
  vehicle's sightings and known time and keeps every movement, zone-entry
  and new-appearance guard, but it never adds a sighting, moves the
  remembered box or creates a subject. Duplicates learned earlier from
  partial boxes of one vehicle collapse, and a vehicle that moves out of or
  into part of a remembered vehicle's place forgets it. Recognition depends
  on a recent unobstructed sighting: a vehicle not seen whole for longer is
  judged as before. Stored evidence records `scene_context_occlusion_match`.

- **Fisheye cameras: flattened picture in Live and Timeline.** A camera that
  sends a round 180° picture (for example the Tapo D260) can be marked
  **Round fisheye** under the camera's **Live view framing → Lens**. Live
  tiles, the enlarged live view, Timeline playback and the all-cameras grid
  then show a flattened picture, drawn in the browser.
  - In the enlarged live view and the Timeline player, drag to look around,
    scroll or pinch to zoom and double-click to reset. The view is not
    remembered: tiles and the enlarged live view always start straight ahead,
    and the Timeline player keeps its view while you scrub and resets when you
    pick another camera or leave the page. **Flat / Round** switches back to the picture as
    the camera sends it.
  - **Fit / Pan** in the enlarged live view and the Timeline player: **Fit**
    shows the whole flattened picture at once, unrolled so the sides keep
    their shape, with black bars where it does not fill the player. **Pan**
    is the drag-to-look-around view. The choice is remembered in the browser
    and applies to every fisheye and panorama camera; tiles always pan.
  - The incident preview flattens too: the still and the recording can be
    dragged and zoomed, a click on the still still plays the recording, and
    **Fit / Pan** and **Flat / Round** sit at the top right, beside the
    player's close button. The enlarged live view uses the same place.
    The incident page's player is flattened the same way while it plays; the
    incident page's still keeps the round picture, since its boxes are drawn
    and selected on it.
    Detection boxes, tracks and the AI overlay show the round picture so they
    line up.
  - While a live picture refreshes or reconnects, the last flattened frame
    stays on screen instead of the round picture showing through.
  - **Wide panorama strip** is a second lens choice, for cameras that send a
    stitched 180° strip (for example the Dahua IPC-Color4K-T180). It gets the
    same flattened, draggable view, in which things at the edges keep their
    shape. `live_view.lens.projection` accepts `panorama`, with an optional
    `vertical_fov_degrees` (worked out from the frame shape when not set).
    A panorama view always stays inside the strip, so no empty band shows: it
    opens as wide as the strip's height allows for the shape of the tile or
    player, and drags stop at the strip's edges.
  - Recordings, snapshots, thumbnails, exports and detection keep the round
    picture, and so do the incident player, frame stepping and scrub previews.
    The Timeline AI overlay shows the round picture so its boxes line up.
  - New setting `cameras[].live_view.lens` (`projection`, `fov_degrees`,
    `center_x`, `center_y`, `radius`); saving it does not restart the camera.
- **Incident page: cross-camera trace, technical details, snapshot download,
  Ask assistant and click-a-box Find similar.** These were the remaining
  incident viewer tools, which until now could not be reached anywhere. Each
  moved to the incident page.
  - **Cross-camera trace** and **Technical details** are closed disclosures
    under the player. The trace is looked up only when you open it, and a match
    opens in the incident preview.
  - **Snapshot** in the lower right of the picture downloads the saved
    snapshot. It is greyed out, with the reason, when there is none.
  - Clicking a searchable object's box opens that sighting's own **Find
    similar**.
  - **Ask assistant**, which viewers do not see, opens the assistant with the
    incident as its context. The assistant panel appears on the incident page
    only after you ask.
  - None of these starts incident analysis.
  - The unmounted viewer code in `IncidentCard.jsx` no longer has these parts.
    Its trace panel moved to `CrossCameraTrace.jsx`, and its technical details
    moved to `IncidentTechnicalDetails.jsx`.
- **Incident page: replay analysis, related incidents, zoom and zones.** What
  the side-by-side viewer offered here moves to the incident page.
  **Replay analysis** (closed by default, under the storyline) draws the
  playing recording clean, with stored tracks (with tracking coverage, the time
  analyzed through and FPS), with AI detection, or with depth (**Both**,
  **Boxes**, **Heatmap**). Tracks and Depth stay off, with the reason, when the
  recording has no tracks or depth estimation is not set up, and no mode starts
  incident analysis. **Related incidents** is looked up only when opened; a
  match opens in the preview and closing it returns to the page. The picture
  zooms with the scroll wheel (drag to move, double-click to reset), and
  **Zones** on the picture draws the camera's zones.
- **Incident page: tidier panel and disclosures.** A camera view waiting for
  analysis is named on its button, which starts the analysis without also
  saying **Analyze**, and the status line that repeated those buttons
  ("Extra details waiting") is gone; an error and its **Retry** still show.
  Going from a sighting back to **Why this is an incident** rolls the panel to
  its new height, as opening a correction does. **Evidence images**,
  **Speech** and **Activity, alert policy and corrections** open and close
  with the same chevron, padding and closed height as the storyline.
- **Incidents: the side-by-side viewer is removed.** The incident list is the
  gallery, and each incident has its own page. **Open viewer**, its paged rail,
  list and grid density, previous and next arrows and inspector are gone.
  **Changed:** a link to one incident (`/incidents?incident_id=…` or
  `/incidents?event_ids=…`, as used by **Open in the incident list**,
  notifications without an incident page, assistant answers, search results
  and the Live page) now opens the gallery on that incident's day with the
  incident's preview open, on desktop as on a phone. Closing the preview
  leaves the gallery, or goes back to the page named by `return_to`. Old links
  keep working. Replay analysis, depth replay, related incidents, zoom and the
  zones overlay move to the incident page (see above); the cross-camera trace
  panel, **Ask assistant**, the technical details block and snapshot download
  were only in the viewer and have no replacement yet.
- **Plainer names for the stationary-object settings.** In Object Detection
  and on each camera's Motion/Object tab, "Repeated scene context" is now
  **Parked and fixed objects** (Enforce, Shadow, Off), "Stationary subject
  presence" is **When a learned object is just sitting there** (Ignore it
  until it moves, Count it anyway) and "Still people" is **People standing or
  sitting still** (Always count them, Ignore them like a parked car), each
  with new help text. A camera's inherit option now reads "Use global
  setting:" followed by the global value's option name. Labels only: stored
  values and config fields are unchanged. The three sit together under
  **Things that don't move**, and the second and third are disabled, with
  their values kept, while Parked and fixed objects is effectively Off.
- **Incident page: start analysis, steadier layout.** A camera view whose
  recording has never been analyzed, or is waiting in on-demand mode, is named
  on a button in **Why this is an incident**; **Analyze** starts it
  (`POST /api/incidents/{id}/analysis?start=true`). Analysis that has already
  run is never repeated. **Changed:** in on-demand mode, opening the incident
  page no longer starts analysis by itself; the button does, as in the
  side-by-side viewer. The panel beside the picture rolls to its new height
  when a correction opens instead of jumping, the main picture keeps its own
  shape when the analysis stream has another one, and the storyline is closed
  until opened.
- **Upgrade note: still people count again by default.** A person proven to be
  stationary scene context (someone standing on a porch, people sitting
  indoors) was suppressed like a parked car when "When a learned object is
  just sitting there" was "Ignore it until it moves" and "Parked and fixed
  objects" was "Enforce". The new **People standing or sitting still**
  setting (`detector.stationary_person_suppression`, default
  `exempt`; per camera `inherit`, `exempt` or `suppress`) now lets such a
  person establish incidents and alert. Set a camera, or the global setting, to
  **Ignore them like a parked car** to keep the earlier behaviour.
  Only the `person` label is affected; the role is still recorded as scene
  context, shadow mode reports no counterfactual for an exempt person, and
  incidents recorded before the setting keep their recorded decision.
- Incidents opens on a gallery in place of the viewer. It loads as it is
  scrolled, a day at a time with a step to the day before at its end, with a
  slider for incidents per row. Each picture shows its camera and time, object icons and a
  review mark, and opens the incident overlay used by Live. Filters move to a
  left pane: cameras, object types, zones and known people are multi-select, and
  a confidence threshold is new. The phone layout uses the same gallery and
  filters. The gallery opens on unreviewed incidents, with a review filter and a
  confirmed **Mark all shown**. `/api/incidents/search` gains `min_confidence`, `review` and `compact`, takes
  comma-separated `camera_id`, `object_label`, `zone` and `person_id`, and
  returns `review_verdict` and `image_version` per item;
  `PUT /api/incidents/reviews` marks several incidents at once. See
  `docs/guide/incidents.md`.
- Incident detail: unfinished camera views are named again in "Why this is an
  incident", and a followed object keeps a box, drawn as an estimate, on
  recording frames between analysed frames.
- Faster incident gallery: pictures are requested near their shown size and
  kept by the browser when their URL names the file version (`s=`); other image
  requests answer 304 when unchanged. Large snapshots are decoded at reduced
  size for thumbnails, the interface's scripts and styles are served compressed
  with long-lived caching, and the periodic refresh re-reads only the newest
  incidents. The zone filter no longer walks every row of a zone for each
  incident, which took over a second per day of incidents. Listing an incident
  again reuses its cover choice while its events are unchanged.
- Admin → General has a per-browser **Font** setting beside Text size: Inter
  (default), Figtree, Manrope, DM Sans, Source Sans or the system font. All are
  bundled; none is fetched from another site.
- New incident page: a plain-language title, a storyline with one lane per
  camera episode and a bar per object's visible interval, object cards that
  focus the player and follow an object across cameras, per-object
  corrections, and a review mode with Reviewed / Keep for later / Nothing here
  verdicts (keys E, F, X; J and K move without deciding). Scene objects now
  carry `visible_intervals`; verdicts are stored per incident and served by
  `GET /api/incidents/review-queue` and `GET`/`PUT /api/incidents/{id}/review`.
  A verdict is feedback only and never changes evidence. See
  `docs/guide/incidents.md`.
- Optional AI incident titles (Admin → AI Provider, off by default) word the
  incident page title with the configured provider from scene facts only, and
  fall back to the built-in title when off or on failure. See
  `docs/guide/assistant.md`.
- Database cleanup runs daily at `database_retention.run_at` (host local time,
  default `03:00`) instead of 10 minutes after every restart. A restart only
  starts a catch-up run when the last completed run began more than
  `interval_hours` ago. See `docs/guide/admin.md`.
- Only data written by `v1.2.0` or later is supported. Startup no longer
  upgrades older databases, `secrets.json` must be the encrypted format, and
  completed exports are always served as MP4. Startup drops retired tables that
  no current build reads (`scene_changes`, `tracking_comparisons`, `scene_migrations`,
  `scene_acquisition_migrations`, `scene_discovery_baselines`) and unused
  indexes. See `docs/current-only.md`.
- Removed endpoints with no caller and no documentation: the
  `/api/faces/` diagnostics, benchmark (`/production`, `/camera-pairs`,
  `/by-identity`), `gallery-optimization`, `camera-suitability`,
  `unknown-cluster-health`, `representation-health`, `gallery-candidates` and
  `maintenance/dedupe` routes, and
  `/api/cameras/{id}/recordings/mobile-window.mp4`.
- Removed config fields `detector.depth.motion_evidence_enabled` and
  `cameras[].video_backend`; files that still contain them load unchanged.
  See `docs/dead-code-cleanup-2026-11.md`.
- Timeline: step the paused player one frame back or forward (buttons beside
  the ±10 s skips, or `,` and `.`), with exact server-decoded frames and their
  time to the millisecond. New endpoints `recordings/frames.json` and
  `recordings/frame.jpg`; see `docs/recording-frame-api.md`.
- Cached incident pictures: a thumbnail or snapshot whose URL names its file
  version (`s=`) is now kept by the browser for 30 days instead of a year
  (`Cache-Control: private, max-age=2592000, immutable`). Signing out,
  terminating your own session or deleting your own account answers with
  `Clear-Site-Data: "cache"`, so the browser empties its HTTP cache for the
  SurvNG origin. A browser whose session was ended elsewhere is sent the same
  header the next time it reads its session, which also removes its stale
  cookie. Sign-out leaves the page and stops its loads before logging out, then
  reloads. Browsers act on that header
  over HTTPS or on localhost only; elsewhere, and after a session expires,
  cached pictures last at most 30 days. See `docs/guide/access.md`.

## SurvNG v1.2

Released as `v1.2.0`.

- Recording indexes and snapshot links stay when the expected volume is
  unmounted or cannot be identified, including after a mountpoint directory
  is left behind. A replacement disk is not enrolled automatically.
- Restoring a camera to the site setting no longer changes what that camera
  does today. Rollback puts the previous override back without the forward
  step limit. A dismissed system-review suggestion cannot be applied.
- One failed semantic retry no longer blocks historical indexing. Database
  cleanup keeps a durable claim on motion-audit files until they are actually
  removed, and stops between batches when cleanup is turned off.
- Incident covers stay on the subject that established the incident, gallery
  times match the selected frame, and detection reserves evidence slots before
  tracking can take them.
- Live camera frames for integrations no longer hold the reload lock, and the
  status stream no longer runs git status. Docker installs disable OpenCV
  OpenCL the same way the systemd unit does.
- Added optional per-camera speech detection (Silero VAD on OpenVINO) with
  local English transcription (Whisper via OpenVINO GenAI; `base.en` on CPU,
  `small.en` on GPU with CPU fallback). Off by default globally and per camera;
  transcripts are searchable through admin-scoped APIs, a Home Assistant
  speech sensor is published over MQTT, and transcript text reaches MQTT only
  when explicitly enabled. Install models with
  `install-docker-models.sh --speech`. See `docs/speech-detection.md`.
- Camera motion that no detector class explains now establishes a motion-only
  incident when the qualifier located that motion inside an eligible zone, so
  animals and other unmodelled subjects appear under **Incidents → Motion**.
  Motion placed only in an Ignore zone, or outside a required incident zone,
  still stays unconfirmed.
- Added frame-crop and object-based **Find similar** searches with persistent
  forensic results, nearby-evidence navigation, and Timeline integration.
- Added optional monocular-depth enrichment for incident objects, depth replay
  overlays, distance policies, and decision-scoped depth health telemetry.
- Added **Admin → Health → Detection at a glance** with site and per-camera
  guidance for admission sources, visual-analysis capacity, detector workers,
  and tracking load.
- Reduced detection contention by deferring tracking until recorded refinement
  completes, reserving detector capacity for tracking, and limiting simultaneous
  EMA analysis fairly across cameras.
- Incident cover images now show the subject that established the incident.
  A subject sampled too few times to confirm no longer loses the cover to a
  sharper empty frame, and cover choice weighs subject sharpness with size.
- Incident evidence thumbnails now show when each cover frame was captured,
  not when its event was triggered, and are ordered by that time.
- Incidents can keep up to four additional evidence images, up from two.
  Object tracking now fills the extra slots with distinct full-detail views
  from across the incident once its session completes.
- Added browser sign-in, local users and API tokens, TLS certificate management,
  and trusted reverse-proxy configuration.
- Added privacy-safe support bundle downloads for remote troubleshooting.
- Added selectable product-update branches for branch-based installations.
- Removed native Reolink Baichuan (`reolink://` / port 9000) ingest; use RTSP
  URLs instead. Legacy `baichuan` config keys are ignored.
- Added MIT `LICENSE`, `NOTICE`, and `THIRD_PARTY.md` for redistribution.

## SurvNG 1.0.0

First stable release of SurvNG: local-first RTSP/ONVIF surveillance with live
viewing, continuous recording, motion qualification, OpenVINO detection,
incidents, timeline investigation, people/face workflows, and an installable
progressive web app shell.

## Highlights

- Live workspace with mobile-first composition and installable PWA shell
- Timeline investigation, incidents, Smart Search, and People review
- Recording retention, multi-disk media storage, and export center
- ONVIF/Reolink camera onboarding and Admin configuration
- Optional AI assistant and motion-audit analysis

Requires a network connection for live cameras and API access. The service
worker caches hashed static assets only.
