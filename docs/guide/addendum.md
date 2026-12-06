# Technical addendum

The guide keeps to what you see and do. These pages are for administrators and integrators: every setting with its configuration key and default, limits, APIs, and how SurvNG works inside.

## Running SurvNG

- [Operations](../operations.md): start options, environment variables, `survngctl status`, support bundle, hardware acceleration
- [Docker deployment](../docker.md): networking, image tags, upgrades, backups
- [Admin operations](../admin-operations.md): Health, Motion Audit, System review, Diagnostics, Storage Maintenance, database cleanup
- [Configuration application](../configuration-application.md): which saved settings apply live and which restart something
- [Current-only compatibility](../current-only.md): what older data and configuration this version reads

## Cameras and detection

- [Cameras and ONVIF](../cameras-and-onvif.md): camera settings, streams, lenses, ONVIF events and vendor notes
- [Motion triggers and validation](../adaptive-motion.md): how motion is noticed and checked
- [Detection settings](../detection-settings.md): object detection, zones, parked and fixed objects, depth
- [Automatic detector model settings](../detector-model-settings.md): what SurvNG reads from a model file
- [Object tracking](../tracking.md): following objects across frames
- [Incident rules](../incident-rules.md): what makes an incident, zones, parked objects, review marks
- [Incident evidence data path](../incident-evidence-data-path.md): how evidence is stored and shown

## Recognition and search

- [Smart Search](../semantic-search.md): models, index, speed and calibration
- [Forensic visual search](../forensic-visual-search.md): Find similar and frame search
- [People and face capture](../people-rebuild.md): face capture, grouping and naming, the previous face pipeline, and checking tools
- [Face detector model](../face-detection-training.md): the model contract for the previous face pipeline (face capture uses YuNet)
- [Object classifiers](../object-classifiers.md): delivery vehicles and other classes
- [Speech detection and transcription](../speech-detection.md)

## Video and storage

- [Live view and playback](../live-and-playback.md): Live tiles, lens views, Timeline, exports, weather tile
- [Multi-disk media storage](../storage.md): media locations and layout
- [Storage retention](../storage-retention.md): quotas, age limits and free-space watermarks
- [Recording frame API](../recording-frame-api.md): single frames from recordings

## Access and integrations

- [Access and security](../access-security.md): sign-in, roles, sessions, HTTPS
- [Reverse proxy reference](../reverse-proxy-reference.md): nginx and trusted proxies
- [Integrations reference](../integrations-reference.md): MQTT, Home Assistant, API tokens
- [HomeKit reference](../homekit-reference.md)
- [HTTP API](../http-api.md): endpoints, authentication and examples
- [Training samples API](../training-api.md): exporting incident images and boxes for training

## For developers

Developer notes are in the repository rather than in the app: `VIDEO_PIPELINE.md` (the end-to-end video pipeline) and `docs/engineering/` (designs, reviews and benchmarks).
