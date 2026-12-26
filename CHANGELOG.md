# Changelog

## Unreleased

- **Incident cards show classifier names.** A card carries the names a
  classifier gave in that incident, such as the carrier of a delivery vehicle,
  with a small mark until someone confirms them. The name belongs to the
  incident, so the cover can show another vehicle. Cards refresh when a name
  changes.
- **The Classifier page shows the pictures that a tag trains on.** Search,
  review and tagging now prefer the same ones: main-stream crops that are large
  enough, then the largest. Each picture shows its stream and size. Search
  shows the best match of an incident that has no answer yet. In the API,
  `POST /api/object-classifiers/{key}/search` replaces `/visits`.
- **Recordings start at the right time.** A new recording was named after the
  moment FFmpeg opened its first file, which is 1 to 5 seconds after the video
  arrived. The recorder worked that off at 50 ms a minute, so times were wrong
  for up to an hour and a half after every restart. FFmpeg now reports when the
  packets arrived. The first file is named after those, and later files stay
  on that time even when a camera's own clock runs fast or slow.
- **Live frames carry the time their video arrived.** They were stamped when
  the decoded picture reached SurvNG, 0.3 to 1 second later and by a varying
  amount. Live and recorded sightings of the same moment now carry nearly the
  same time.
- **A live sighting joins the recorded object it shows.** Only the first look
  of a recorded track was compared with live sightings, so something that
  moved often appeared twice in an incident. The recorded frame nearest to the
  live one now decides, within a quarter second. A live frame that was checked
  twice no longer shows everything in it twice. Unclear matches and corrected
  objects stay as they are, and stored incidents are not changed.
- **Motion on the next camera of a route is no longer dropped.** The short
  watch a sighting opens on the next camera can be triggered more than once.
  When the first trigger shared its batch with a follow-up, the second was
  taken for a different sighting, failed three times and was lost, with
  "detection job identity collision" in the log. It now joins the first one.
- **Later motion during that watch gets its own recorded check.** One recorded
  check answers for about the first 7 seconds of a 30-second watch. Motion
  after that was counted as already checked. A watch still produces one
  incident, and it starts at the first check that finds something.
- **A parked car no longer ends such a check early.** The check stopped once
  everything in view was confirmed, even if that could not open an incident.
  It now looks through its whole recording first.
- **A watch that already has its incident no longer has recordings searched.**
  Those checks ran to the end, their result was thrown away, and Motion Audit
  called them "no object". They now end at once, read "Already covered by an
  incident", and are no longer reviewed as possible misses or offered as
  training pictures without objects.
- **Adding an event no longer reads a camera's whole incident history.** With
  no incident open, the search for one read every past episode of that camera
  while other writers waited, and took longer as history grew.
- **Linking a recognized face to an incident no longer reads every past
  activity record.** The lookup had no index, so each accepted face could hold
  the main database for a second or more, and longer as history grew. The
  first start after the update builds the index once.
- **Nightly cleanup and snapshot checks hold the main database less.** They
  read from disk before taking the write lock. Cleanup also starts with small
  batches and no longer waits for a disk sync to delete unlinked analysis
  records. After a power cut, the next run deletes any that came back.
- **Saving an event no longer stops to tidy the main database file.** About
  every 1,000 logged pages, one commit copied the write-ahead log back into
  the database file while every other writer waited. A background thread now
  does that every 30 seconds. What survives a power cut is unchanged.
- **Incident writes hold the main database much less.** Refining a busy
  incident ran about 1,300 SQL statements under the shared write lock, and
  every statement could wait for detector threads. It now runs about 90. Reads
  and writes also no longer call back into Python while SQLite prepares them.
  Stored incidents are unchanged. An incident's revision advances once per
  batch of added context instead of once per frame.
- **Slow verification and cover work keeps its claim.** Work that ran longer
  than its 60-second claim was refused when it finished ("lease expired").
  Claims are now renewed while the work is active.
- **Faces are found while the cameras are busy.** Incident detection goes before
  the face search, and one frame turned away made the search drop the whole
  event and start it over. With people in view for hours, hardly any event
  finished, and events older than the look-back (24 hours by default) were
  never searched. The search now waits a moment and offers the same frame
  again. Incident detection still goes first.
  Other checks in the background, such as confirming an object seen in a
  periodic look, now wait up to 0.65 seconds for their turn instead of giving
  up, so the face search does not crowd them out.
- **The People page says when the face search is behind.** The status line
  shows how many person events are waiting and, once the oldest has waited an
  hour, how old it is.
- **Docker images for v3.1.** `ghcr.io/instigatorx/survng:v3.1-intel` and
  `v3.1-model-installer` are published when the `v3.1` branch changes. The
  Docker guide installs them; `v3.0-` tags still follow the `v3.0` branch.
- **The version is 3.1.0,** and the scripted and manual systemd installs check
  out the `v3.1` branch. Startup migrates the main database to schema 7, which
  3.0 cannot open: going back needs a backup from before the upgrade.
- **Object tracking and appearance matching (ReID) are removed.** SurvNG no
  longer follows objects through a recording after an incident is confirmed,
  and no longer compares people or vehicles by overall appearance.
  - Gone from the interface: **Tracking & ReID** settings, the **Tracks**
    overlay, the button that started analysis of a camera view, and matches
    based on appearance. **Find similar** uses Smart Search only. **Matches**
    and **Cross camera** use confirmed faces, timing and camera routes.
  - Camera routes, the nearby-camera window and the best-cover settings stay.
    Routes and the window moved to **Admin → Detection → Camera Routes** and
    are carried over from a saved `detector.tracking` section; the rest of
    that section is ignored.
  - Timeline **Follow** now always uses the detector, so it is for
    administrators only.
  - An incident keeps up to two extra evidence images instead of four.
  - Home Assistant zone occupancy updates only when the detector looks at the
    scene.
  - Removed from the API: `/api/incidents/{id}/analysis`,
    `/api/events/{id}/appearance-matches`, `/api/appearance-index/*`,
    `/api/object-tracking/catalog`, and the MQTT topic
    `survng/camera/{id}/object_tracking`.
  - `scripts/install-docker-models.sh` no longer accepts `--skip-reid`,
    `--skip-person-reid` or `--skip-vehicle-reid`: a script that still passes
    one stops with `Unknown option`. It now uses the
    `v3.1-model-installer` image by default. The 3.0 installer image still
    downloads the ReID models, which this version does not use.
  - **Stored appearance signatures are deleted at the first start and cannot
    be recovered.** Tracks saved with older incidents stay in the database but
    are not shown. Recognized faces and object classifiers are not affected.
- **Incident footage now expires like any other recording.** Every segment in
  which object tracking saw something used to be kept forever. With a
  parked car in view that was nearly all footage, so storage never shrank.
  Cleanup now keeps only the one recording each incident links as its own. An
  incident without such a link keeps none.
  **If automatic cleanup is on, the first runs after this update delete the
  footage kept this way that is past its age or space limit.** Incidents keep
  their sightings and images. To keep more, raise the retention days
  before updating. In the incident API and MQTT, a sighting whose footage was
  deleted now has `recording_available: false`.
- **Open pages follow every saved correction and class tag.** When reading the
  incident back failed, the change was reported as not saved, open pages did
  not update and saving again was refused.
- **Activity shows incident priority.** Each bar in the main chart of **Admin →
  Health → Activity** is split into High, Normal and Low. The legend shows the
  totals, and hovering over a bar shows its numbers.
  - The legend filters the whole page to one priority.
  - A bar opens its day in Incidents, and a colour opens only that priority.
  - Unreviewed is flagged when a High incident is waiting, not above 20.
  - The ranked lists show the share of each priority, and **Hour of day** can
    show High only.
  - **Priority rules to consider** lists busy objects in a camera zone that are
    nearly always Normal and have no rule, and opens a rule for them.
- **Incidents opens on filters from its address:** `day`, `camera`, `object`,
  `priority` and `review`.
- **Activity counts incidents with an object only.** Motion, doorbell and speech
  incidents were counted in every number, so it disagreed with Incidents. They
  now only show that a camera is not silent. Also on this page:
  - A car parked in the background no longer adds to Vehicles, Objects or Zones.
  - A silent camera is always listed. With more than eight cameras it could be
    left out. **Show all** opens the full list.
  - Vehicles includes vans, SUVs, pickups, motorbikes and boats.
  - **Hour of day** marks hours with people only while After hours is flagged.
  - After a clock change, the previous period ends at the same time of day.
- **Overview and Health count incidents, not events.** One visit with six events
  was shown as six incidents. In `/api/telemetry`, `object_incidents` is now the
  number of incidents, and `object_events` the number of events with an object.
- **Admin → Health shows object activity again.** Activity attribution,
  context prevented and object admission always read zero, because the server
  did not send the counters.
- **Long incidents take less database space.** Each new activity decision
  linked every earlier sample of its incident, so links grew fourfold whenever
  an incident doubled in length. It now links its own samples and the first
  one. Links that are already saved stay in the database.
- **Nightly database cleanup no longer holds up incidents.** It deleted in
  fixed batches that could hold the database writer for over 1.5 seconds,
  13 times in one run, delaying incidents arriving meanwhile. Batches now
  shrink while they hold the writer longer than 250 ms and grow back when
  quick, and the cleanup waits after each batch as long as it held the
  writer, up to half a second.
- **HomeKit runs on Node.js 24 or 26.** It previously needed exactly 24.
  Servers and encoders already on 24 keep working. A new native install and
  a new encoder get Node.js 26. The setting is now named **Node.js
  executable**.
- **Zoom into incident recordings from any camera.** While an incident
  plays, in the incident preview or on the incident page, scroll or pinch
  over the video to zoom, drag to move around and double-click or use
  *Reset zoom* to see the whole picture again, as the Timeline and fisheye
  and panorama cameras already allowed. Panning stops at the picture's edges.
  The zoom is off while AI or depth overlays are shown so their boxes
  line up.
- Refining an incident's detections or cover no longer drops the recording
  link from its acquired evidence. A link dropped this way is restored when
  that incident is next updated. Incidents that are never updated again keep
  the gap.
- Face crops from before the cleanup journal are removed again once their
  events are pruned or recaptured, after the worker verifies each file. Older
  face images load again when the data folder is reached through a symlink
  or a relative path. Re-running `chown` or `chmod` on the data folder no
  longer leaves retired crops on disk.
- An interrupted earlier telemetry upgrade that left an empty conversion
  table no longer stops startup. A main-database read that has finished no
  longer makes the next write fail while another writer is active.

## SurvNG v3.0

Released as `v3.0.0`.

**Before upgrading**, stop all SurvNG writers and verify a consistent backup
of the configuration, databases, sidecars, volume identities and matching
media. Startup migrates the main database to schema 6 and the recording
index to schema 2. Returning to an earlier version requires the matching
pre-upgrade state. See [SQLite schema changes](docs/engineering/development.md#sqlite-schema-changes).

- Cleanup checks incident links, playback leases, volume identity and
  segment timing before removing a recording. It also checks for a new
  recording at a reused path.
- Retention planning reuses verified daily counts. Semantic search refreshes
  changed blocks of embeddings, reducing repeated reads on large libraries.
- The Docker images and native installer now follow the `v3.0` branch.

- Keeping a promoted incident picture after an empty refinement no longer
  creates another sighting. Incident cards and detail pages prioritize the
  subject over larger images of stationary objects, including in shadow mode.
- **Incident covers no longer land on a picture that shows nothing.** An
  incident with several triggers picked its cover from stored framing scores,
  including those of detections made on a different frame or kept below the
  display threshold, so a later trigger's empty picture could replace one that
  showed the subject; an incident could also be left with no picture while
  another of its triggers showed the subject. A main-stream frame with no
  detection on it no longer holds the cover over a retained image of the
  subject, and the incident list and the incident page now make the same
  choice.
- **A later look that finds nothing no longer replaces the picture of the
  subject.** Recorded refinement that came back with an empty frame, or only a
  detection below the display threshold, used to overwrite the incident
  picture that showed the subject. The picture is now kept, in the incident,
  its thumbnails and its notifications, and the new detections are still
  recorded. When an incident falls back to a retained image, one showing the
  incident's subject is chosen ahead of a larger one showing only a bystander
  such as a parked car.
- **Incident priority.** Assign Low, Normal, or High priority to activity by
  object, camera and zone. Preview a rule on recent incidents, filter the
  gallery by priority and read the reason on the incident or in its notification.
- **Inspect incident evidence in one viewer.** Select a sighting, cross-camera
  candidate, match, or evidence image to see it in the main viewer. Sightings
  are ordered by time. The side panel shows the objects and confidence scores
  for the displayed frame, with inline corrections for selected sightings.
  Select the camera or time on a gallery image to open the incident directly.
  Named people appear below the objects with up to three face thumbnails
  from different moments. Hover or tap a thumbnail to enlarge it.
  Select a name to find their incidents or open People. When speech is
  available, its transcript opens from a collapsed section above Sightings.
  Replay controls and technical details now sit on the viewer. On phones,
  the controls wrap above the image without shrinking it.
- **Save AI incident reviews and titles.** When enabled, an incident review
  uses scene facts and up to eight evidence images, including available
  cross-camera candidates. Review times follow the configured display time
  zone. Titles and reviews can use object classifications and people named
  in the incident. The saved title appears as soon as the incident opens,
  and the last review stays visible while corrected evidence is reviewed.
  The review starts expanded and collapses when another section opens.
  You can also request a title from the heading or ask the assistant about
  the incident.
- **Timeline can zoom into the recording and follow what moves.** On a single
  camera, scroll or pinch on the video to zoom in (up to 6x), drag to move
  the picture, and double-click or **Whole picture** to see all of it again.
  **Follow** zooms in on the moving objects and moves with them, from the
  tracks saved with each incident; click an object to follow it alone. For
  footage with no saved tracks, **Follow** runs object detection on the
  recording as it plays (administrators only, at most one request at a time
  and about two a second). Zooming or dragging by hand turns **Follow** off.
  Not available in **All cameras** or on fisheye and panorama cameras.
- **Timeline: the playback speed list can be clicked again.** It sat in the
  part of the player that passes clicks through to the video, so a click or
  tap never opened it (the keyboard still worked).
- **Timeline: the day controls moved to the rail.** Previous day, the date
  and time, next day and **Today** are now above the **All** / **People** /
  **Vehicles** / **Motion** filter instead of under the video. The
  **Cameras** view keeps them under the video. **AI** is filled blue while it
  is on, like **Follow**.
- **Pages no longer spring when you scroll with a mouse where nothing
  scrolls.** On macOS browsers a wheel over a screen that fills the window
  (Timeline, Live and others) dragged the whole page and let it spring back.
  Lists and panels inside a page scroll as before, and touch screens keep
  their pull to refresh.
- **The previous face pipeline is removed.** Face capture (YuNet and AdaFace,
  the People page) is the only face pipeline. Gone: the retail-0004 face
  detector and ArcFace recognizer in the face worker, refinement's face
  search, the old face store and visit projection, the **Legacy face
  detection** card under Admin > Detection > Faces, the `face_funnel` and
  `face_frame_search` tools, and `scripts/install-face-model.sh`. The model
  installer no longer downloads those three models or writes their settings;
  `--skip-face` is still accepted and does nothing. Configuration files that
  still hold the old `detector.face_*` settings (`face_recognition_enabled`,
  `face_detection_model_path`, `face_match_threshold` and the rest) load as
  before and drop them at the next save. System telemetry no longer reports a
  `face_recognition` block.
- **The previous face pipeline's tables are dropped.** At startup SurvNG
  removes `face_people`, `face_observations`, `face_unknown_members`,
  `face_rejections`, `event_face_requirements` and `person_visit_decisions`
  from `survng.sqlite3`, with any rows they still hold. Snapshot retention no
  longer keeps images those rows pinned, so they now expire with the rest of
  incident history. Storage repair no longer counts or clears face-image
  links, and the `missing_face_snapshots` and `face_media_references_cleared`
  fields are gone from its results. Face crops the old pipeline saved in the
  snapshot folder now show up as unlinked media in a full storage scan.
  `face-detection-dataset.sqlite3` and
  `face-detection-crops/` in the database folder are no longer used by
  anything and can be deleted.
- **Admin settings share one layout.** Every Admin settings section uses the
  same frame, so moving between sections no longer shifts or restyles the
  content, and the layout is tuned for wide screens and phones.
- **Account menu: Light, Dark or Auto.** The account menu has the same theme
  choice as Admin > General > Theme, and stays open so the change can be seen
  and undone.
- **Property is hidden from the navigation for now.** The page still opens at
  `/property` (for example `http://YOUR-SERVER:8088/survng/property`).

- **Restart Server, Update and Restart with HTTPS restart SurvNG through its
  supervisor.** They no longer run `systemctl restart survng.service`, which
  a non-root service user such as the installer's `survng` may not be allowed
  to do. SurvNG releases the cameras' ONVIF subscriptions, stops gracefully
  and exits with status 75; systemd (`Restart=on-failure`) or a Docker restart
  policy (`restart: unless-stopped`) starts it again. This needs SurvNG
  started with `python -m survng.app` under a declared or detected
  supervisor: the shipped systemd units set `SURVNG_SUPERVISED=1`, and
  otherwise SurvNG must be the process a systemd unit started, or a
  container's init or its child or grandchild (as in the image). A SurvNG
  started from a `docker exec`, `kubectl exec` or other shell is not
  counted. Without a supervisor, `POST /api/system/restart` and
  `POST /api/tls/apply` answer 409 with what to do instead and nothing
  changes, and on a Git checkout **Update** is not offered when it would
  change the code. The new `SURVNG_SUPERVISED` variable overrides the
  detection: `1` for a supervisor SurvNG does not recognise, `0` to refuse
  restarts from the web interface. A container without a restart policy is
  still detected and stays stopped after a restart. An update that is
  installed but not restarted (the restart request failed, or SurvNG was
  still restarting after 5 minutes) reports the new job status
  `restart_required` and asks for a restart to finish the update, instead
  of staying at "restarting". **Restart with HTTPS** waits for the restarted
  server and, when the scheme or port changes, shows the new address as a
  link and opens it once the browser can reach it (not before it trusts a
  self-signed certificate, nor `http://` from an `https://` page). While a
  saved change waits for a manual restart, **Restart Server** answers 409
  and says to restart SurvNG from its service manager. The last `ExecStop` in `deploy/survng.service` and in the
  installer's unit is `-/bin/kill -TERM $MAINPID`, so a process that has
  already exited does not count as a failed stop. See `docs/operations.md`.
- **Admin → Cameras: a saved stream password shows as `••••••`.** A saved
  password in a stream URL, or a secret query value such as `token=` or
  `password=`, showed as the literal `__SURVNG_SECRET_SET__`. It now shows as
  bullets with the hint "Saved — type over •••••• to replace". Leaving the
  bullets keeps the saved password; typing over them, or deleting part of
  them, replaces it. **Clone** also clears saved secret query values, not
  only the `user:password@` part. **Recently changed** on the Admin overview shows
  masked URL secrets as `***`, including older entries cut off mid-token.
  `PUT /api/config`, `PUT /api/config/cameras` and
  `PUT /api/config/cameras/{camera_id}` answer 422, naming the field, when
  the reserved placeholder is left anywhere after saved secrets are
  restored; such a save used to succeed and SurvNG then refused to start.
- **API token script: clearer help and errors.** `scripts/create-api-token.py
  --help` explains that the script edits the saved configuration and secrets
  file, so SurvNG must be restarted (a settings save from the web interface
  before then overwrites the change), and that deleting the last token turns
  API authentication off. After a create or delete it prints "Restart SurvNG
  to apply this change." on stderr; a new token is still the last line on
  stdout. An invalid `--id` (1-64 characters of `A-Za-z0-9._-`) or `--name`
  (1-128 characters) prints `Invalid --id: …` or `Invalid --name: …` and
  exits 2 without changing anything, instead of a traceback. `--enable` with
  `list` or `delete` prints a warning that it is ignored (the exit status is
  unchanged), and `create --enable` with browser sign-in off warns that the
  browser console will be locked out once API authentication applies.
- **`survngctl` finds the service socket as the service user.** After
  `--socket` and `SURVNG_OBSERVABILITY_SOCKET`, it uses
  `/run/survng/observability.sock` when it runs as root or that socket exists,
  so `sudo -u survng survngctl status` works without setting the variable.
  See `docs/operations.md`.
- **Live: "View all incidents" clear of the assistant button.** On screens
  wider than 1050 px the link at the foot of the activity list leaves room
  for the floating assistant button, which covered it.
- **Native (LXC) installer: SurvNG starts through `python -m survng.app`,
  with sign-in on.** The service gets the network-binding check, built-in
  HTTPS, restart handling and redacted logs, which starting Uvicorn directly
  skipped. A new configuration has browser sign-in on and keeps its
  databases under `/var/lib/survng`. An existing configuration with sign-in
  and API tokens both off is refused before anything changes;
  `--enable-sign-in` turns sign-in on. The health check and closing message
  follow the HTTPS settings, and the closing message says where the
  first-administrator setup token is. The installer defaults to the v2.1
  branch and the v2.1 model installer, can switch the branch of an earlier
  single-branch clone, needs Node.js 22.12 or later (it installs 24), and a
  new `go2rtc.yaml` keeps go2rtc's RTSP restream on 127.0.0.1. See
  `README.install.systemd.md` and `docs/access-security.md`.
- **Interface text that described missing features is corrected.** The
  tracker settings and the incident tracking tooltip no longer mention a
  Compare tool, the face detector model hint no longer points to scoring on
  People, and the first-administrator text says the setup token is needed in
  any browser not connected through the server's own address (127.0.0.1),
  not only from outside a private network. `THIRD_PARTY.md` names the
  `v2.1-model-installer` image, and `VIDEO_PIPELINE.md` names Sparse Identity
  as the default tracker.
- **Documentation reorganised.** The user guide (`docs/guide/`) is rewritten
  in plain language, with new Classifier, Exports, Weather, HomeKit and
  Troubleshooting pages in the in-app help menu and screenshots of the v2.1
  interface. Settings, limits and APIs are in the technical addendum
  (`docs/*.md`, served at `/help/reference` and listed in
  `docs/guide/addendum.md`), including the new `docs/operations.md`,
  `docs/incident-rules.md` and `docs/object-classifiers.md`; the HTTP API
  reference moves from `docs/guide/api.md` to `docs/http-api.md`. Designs,
  audits and plans move to `docs/engineering/`. `README.md` is a short front
  page, and the install guides describe the current v2.1 image and native
  install. Links in the in-app help keep their `#section` anchors.
- **People page: the Classifier's look and a face capture status bar.**
  A state pill (Capturing, Stopped, Off), a status line, and a bar that is
  blue while earlier incidents are processed (`/api/face-capture/status`).
  Named people are smaller portrait cards. Naming, ignoring and editing are
  unchanged.
- **Incident page: sharp zoom.** The page shows the quick thumbnail first,
  then loads the original snapshot behind it and switches when it is ready,
  so zooming in stays sharp.
- **Light theme: Daylight colours.** White panels and top bar, firmer lines,
  and the dark theme's blue accent in place of teal in both themes. Secondary
  and status text are at least 5.4:1 on white (were 2.7-4.3:1), primary
  buttons darken on hover instead of looking disabled, and the healthy green
  is a plain green. The Timeline playhead is neutral.
- **Classifier page: every classifier in one list, editable without the
  API.** Classifiers are listed on the left by detector label, including
  ones that are off. The selected one has **Clone**, **Turn off/on** and
  **Remove**, and **Classes** and **Settings** tabs. **New classifier** (and
  Clone) opens a four-step form with a Smart Search preview of each class's
  prompts. The current tab is a rounded box, leaving the bar below for
  training status.
- **Faster Health page.** Polling `/api/telemetry` no longer re-reads every
  event or checks the recording disk each time, and history older than two
  hours is no longer re-read when it expires (the first request after five
  idle minutes took up to 17 s).
- **Smart Search under a second for the last 30 days.** Recent vectors, from
  the last `semantic_search.search_cache_days` (Settings: **Fast search
  days**, default 30; 0 keeps everything, within 512 MB), are held in
  memory, and older ones are read from the database only when a search
  reaches back that far. Before, the in-memory cache no longer fit a large
  install, so every search read the database and took about a minute. Smart
  Search and the Classifier's **Find more** have a period choice (Last 7, 30
  or 90 days, Last year, All time), defaulting to the fast window, and a note
  says when older matches take longer. **Similar** and the Timeline frame
  search search the window first and offer **Search further back**. The
  status `search_cache` adds `window_days`, `horizon`, `older_rows` and
  `older_read_seconds`.
- **Smaller stored incidents.** Each analysed frame of an incident used to
  store a full copy of its observations; new incidents store their ids
  instead (`observation_refs`), about 32% smaller. The API shows the same
  shape; incidents stored earlier are unchanged, and an older build shows
  such samples without observations.
- **Incidents: a range of days, with one day still the default.** The date
  control has a **Day | Range** switch. Day works as before. Range shows
  **From** and **To** dates, buttons for the last 3, 7, 14 or 30 days, and
  arrows that move the whole range; a range covers at most 31 days. The
  gallery lists a range a day at a time, each day under a heading that stays
  in view while its pictures scroll, with that day's count and **Open this
  day**, which goes back to the day view on that day. The end of a range
  offers to add the day before it. `/api/incidents/search` accepts
  `start_day` and `end_day` (inclusive) in place of `day`, and the first page
  of a range carries `day_counts`.
- **Incidents: Objects and Motion together.** Objects and Motion are two
  toggles, like Reviewed and Unreviewed: press both to list both kinds. With
  both shown, a confidence threshold applies to incidents with detections and
  leaves motion-only incidents, which have no confidence, in the list. A
  visual search finds objects only, so showing motion as well ends it, as
  switching to Motion did. On a phone the Activity list has **Objects and
  motion**.
- **Incidents: Zones and People follow the chosen cameras, objects and
  classes.** Zones lists the zones of the chosen cameras, in incidents with
  the chosen objects and classes; People lists the named people seen in
  those incidents (new `/api/incidents/people`). Cameras, Objects and Class
  still list everything in the days shown, and a zone or person already
  chosen stays listed so it can be cleared.
- **Incidents: the visual search box says "Describe what to find"** and
  searches on Enter; the Search button is gone.
- **Object classifiers: name delivery vehicles (FedEx, UPS, USPS, Amazon).**
  A new **Classifier** page (administrators only) names objects more finely
  than the detector, using the picture vectors Smart Search already stores;
  no new model is downloaded. **Delivery vehicle** (on `car`) is provided.
  Each class starts from text prompts; tag examples from at least 2 visits
  and SurvNG trains on them and names new objects as they arrive. The page
  shows per-class progress, a training bar (countdown, training, re-scoring
  progress, done) with **Train now**, a **To review** list of almost-named
  visits, a Smart Search pull-in grouped by visit, bulk tags, **Ignore** for
  visits you cannot tell, and optional class logos uploaded by an
  administrator (PNG, JPEG, WebP or SVG up to 256 KB; no carrier artwork
  ships with SurvNG). Incidents carry each named object's class, incident
  summaries and MQTT publish class changes, and existing incidents are
  classified silently the first time. The Incidents filter pane gains a
  **Class** section, narrowed by the chosen objects, and
  `/api/incidents/search` takes `object_class` (`classifier:class`, comma
  separated, at most 128). New `/api/object-classifiers` endpoints; writes
  need the admin role. `semantic_search.object_classifiers` (default on)
  stops new scoring; stored classes and tags still show. See
  `docs/object-classifiers.md`, `docs/http-api.md` and
  `docs/engineering/vehicle-classification-design.md`.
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
- **Smart Search and Incidents: person attribute filters.** Person results
  can be filtered by calibrated attributes, such as clothing, with chips on
  results and on Incidents tiles, and a **Person attributes** section in
  the Incidents filter pane. An attribute is offered only once it is
  calibrated for the active model with `scripts/calibrate-semantic-attributes.py`
  (`semantic-attributes.json` beside the database, or
  `semantic_search.attribute_calibration_path`).
  `semantic_search.person_attributes` (default on) turns them off. See
  `docs/semantic-search.md`.
- **No incidents from a one-frame infrared insect or a parked car broken up
  by light or snow.** In an infrared (black-and-white) frame, a subject seen
  in a single frame only no longer counts as activity. A box on a known
  parked car's place, with the car still there in a later frame, counts as
  that car (the decision lists it in `still_place_observation_ids`).
- **ONVIF: Tapo cameras.** Dropped PullMessages connections are retried on
  the same subscription instead of resubscribing (about 75 times per 10
  minutes before). Repeated copies of a notification are skipped. A person
  leaving (`IsPeople=false`) ends motion instead of starting it again. The
  TPSmartEvent, Intrusion, LineCross and Tamper detectors count as motion of
  unknown class. Topics ending in `/.` match again. Subscriptions last 10
  minutes (were 1 hour) and renew on time when the camera's clock is skewed.
  New counters appear in camera status and `survngctl`.
- A relative SigLIP 2 model path (such as `models/siglip2-base-patch16-224`)
  is read from the SurvNG folder, not the storage folder. A model already
  downloaded under storage is still used.
- **Every page shows the server's reason when a request is refused**,
  including the field for a validation error, instead of "[object Object]"
  or a bare status code.
- **Renaming a camera keeps its ID.** Saving settings rebuilt every
  camera's ID from its name, which refused the save or cut the camera off
  from its recordings, incidents and zones.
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
- **Settings saves while SurvNG is busy.** A save that cannot run because
  requests are still in progress answers 503 (`retryable`, `Retry-After: 5`)
  and changes nothing (it answered 500). Watching an incident clip or a
  recording on a phone no longer blocks saves.
- **Analysis started after the fact never alerts.** Pressing Analyze on an
  old incident can update its decision on the page, but no notification or
  MQTT event is sent for it (`"retrospective": true`).
- **Recording G.711 cameras.** When MP4 rejects a camera's G.711 audio, the
  recorder restarts by itself and transcodes it to AAC, instead of writing
  every segment empty.
- **Storage repair never touches an offline location.** It no longer
  clears snapshot references or deletes snapshots on a disabled location
  or an absent required mount. The API token script explains a missing
  configuration or secrets file instead of printing a traceback.
- **Optional best cover after activity ends**
  (`detector.best_cover_pass_enabled`, default off;
  `best_cover_max_frames`, default 12; Settings: **Pick the best cover after
  activity ends**). After an episode closes, a light background pass samples
  it and replaces the cover only with a clearly better view from the main
  recording. It works without tracking and sends no new alert.
- Gallery tiles crop a saved cover on the server, so a subject near a
  corner fills the tile without empty bands.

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
  bundled; none is fetched from another site. **Amazon Ember (if installed)**
  is used only when the device has it; it is not bundled, and Inter is used
  otherwise.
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
  See `docs/engineering/dead-code-cleanup-2026-11.md`.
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
