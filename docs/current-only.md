# Current-only compatibility

This page lists which saved data and configuration this build accepts. SurvNG reads only the current generation of its configuration, databases, recording layout and search indexes. It does not migrate older generations, so it is not an upgrade path from them. Keep backups of the application and its data together.

## Databases

Only databases that SurvNG v1.2.0 or later has opened are supported. There is no startup check for older databases. At startup SurvNG drops tables and indexes that no current build reads (`scene_changes`, `tracking_comparisons`, `scene_migrations`, `scene_acquisition_migrations`, `scene_discovery_baselines`, and the object tracking and appearance tables `scene_retrospective_decisions`, `appearance_backfill_jobs` and `appearance_embeddings`) and adds any column a current table needs that its CREATE statement does not already have.

## Configuration and secrets

Credentials are kept in an encrypted sidecar, not in `config.json`. Loading requires the sidecar and rejects inline credentials. Back up these three files together:

| File | Holds |
| --- | --- |
| `config.json` | Settings |
| `secrets.json` | Encrypted credentials: camera stream URLs and ONVIF passwords, MQTT password, AI API key, API-token hashes, user password hashes, session key |
| `secrets.key` | The key for `secrets.json` |

`SURVNG_CONFIG_PATH`, `SURVNG_SECRETS_PATH` and `SURVNG_SECRETS_KEY_PATH` override their locations.

A fresh installation creates its configuration explicitly:

```sh
python -m survng.app.config_init --template config.example.json --config config.json
```

`--storage-dir PATH` sets both `storage_dir` and the primary media location; `--ffmpeg-path PATH` sets FFmpeg. The command refuses to overwrite an existing configuration, sidecar or key. The Docker and native installers run it only for new installs.

## Accepted values

- Motion modes: `camera`, `camera_rescue` (default) and `adaptive`; a camera may also use `inherit`.
- Face embedding profiles: `openvino_raw` (default), `adaface` and `arcface`.
- Property zones use polygon `points`. Custom media locations must be listed explicitly in `media_storage.locations`.
- Recordings use the layout `{camera}/{main|live}/{date}/{hour}` under each recording root. The recording index can be rebased when a mount path changes.
- Semantic search indexes use the declared embedding contract of the installed model package.
- Incident notifications use schema version 3.
- Completed exports are served as MP4.

Retired motion settings and pipeline implementations, rectangle property overlays and the `legacy_openvino` face profile are not accepted.

Object tracking and appearance matching (ReID) were removed. A saved `detector.tracking` section still loads: its camera routes, nearby-camera window and confirmation confidence move to `detector.camera_transition_routes`, `detector.related_sequence_window_seconds` and `detector.scene_confirmation_confidence_threshold`, and the rest is ignored. Track data saved with older incidents stays in the database but is not shown.
