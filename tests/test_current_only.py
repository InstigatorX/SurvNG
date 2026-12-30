"""Current writers round-trip without compatibility rewriting."""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime

import pytest

from survng.app.config import (
    AppConfig, CameraMotionQualificationConfig,
    MotionQualificationConfig, PropertyZoneOverlay,
    load_config, save_config,
)
from survng.app.config_init import initialize_config
from survng.app.config_secrets import secrets_key_path, secrets_path
from survng.app.event_store import EventStore
from survng.app.incident_utils import portable_media_path
from survng.app.manager import validate_motion_pipeline_configuration
from survng.app.recorder import Recorder


@pytest.mark.parametrize('mode', ['off', 'audit', 'enforce'])
@pytest.mark.parametrize('model', [MotionQualificationConfig, CameraMotionQualificationConfig])
def test_retired_modes_are_rejected(model, mode):
    with pytest.raises(ValueError):
        model(mode=mode)


@pytest.mark.parametrize('model', [MotionQualificationConfig, CameraMotionQualificationConfig])
@pytest.mark.parametrize('value', [True, False, None])
def test_retired_mog2_field_is_rejected(model, value):
    with pytest.raises(ValueError, match='mog2_audit_enabled'):
        model(mog2_audit_enabled=value)


def test_removed_fields_and_rectangle_zones_are_rejected():
    with pytest.raises(ValueError, match='temporal_filter_threshold'):
        MotionQualificationConfig(temporal_filter_threshold=.5)
    with pytest.raises(ValueError):
        PropertyZoneOverlay(camera_id='gate', zone_name='yard', x=.5, y=.5, width=.2, height=.1)


@pytest.mark.parametrize('implementation', ['legacy_qualifier', 'legacy_motion_scorer', 'score_event_state', 'score_trigger', 'depth_object_evidence'])
def test_retired_graphs_are_not_rewritten(implementation):
    config = AppConfig.model_validate({'motion_qualification': {'pipeline': {'qualification': [{'stage_id': 'old', 'implementation': implementation}]}}})
    with pytest.raises(ValueError):
        validate_motion_pipeline_configuration(config)


def test_removed_tracking_section_loads_and_keeps_the_settings_still_used(tmp_path):
    saved = {
        'enabled': True, 'implementation': 'survng_hybrid', 'sample_fps': 2.0, 'max_active_cameras': 4,
        'reid_enabled': True, 'reid_model_path': '/models/person-reid.xml', 'reid_device': 'GPU',
        'vehicle_reid_enabled': True, 'vehicle_reid_model_path': '/models/vehicle-reid.xml',
        'visit_match_threshold': 0.9, 'deferred_reid_rate_per_minute': 6,
        'confirmation_confidence_threshold': 0.42, 'related_sequence_window_seconds': 77,
        'camera_transition_routes': [{'from_camera': 'yard', 'to_camera': 'gate', 'min_seconds': 1, 'max_seconds': 9}],
    }
    path = tmp_path / 'config.json'
    save_config(AppConfig.model_validate({
        'storage_dir': str(tmp_path / 'recordings'),
        'cameras': [{'id': name, 'name': name, 'stream_url': f'rtsp://{name}.invalid/main'} for name in ('yard', 'gate')],
    }), path)
    raw = json.loads(path.read_text())
    for name in ('scene_confirmation_confidence_threshold', 'related_sequence_window_seconds', 'camera_transition_routes'):
        del raw['detector'][name]
    raw['detector']['tracking'] = saved
    path.write_text(json.dumps(raw))
    config = load_config(path)
    detector = config.detector
    assert detector.scene_confirmation_confidence_threshold == 0.42
    assert detector.related_sequence_window_seconds == 77
    assert [(route.from_camera, route.to_camera) for route in detector.camera_transition_routes] == [('yard', 'gate')]
    save_config(config, path)
    written = json.loads(path.read_text())['detector']
    assert 'tracking' not in written
    assert written['scene_confirmation_confidence_threshold'] == 0.42
    assert load_config(path).detector == detector


def test_current_setting_wins_over_the_removed_tracking_section():
    config = AppConfig.model_validate({'detector': {
        'related_sequence_window_seconds': 30, 'tracking': {'related_sequence_window_seconds': 77},
    }})
    assert config.detector.related_sequence_window_seconds == 30


def test_config_with_retired_face_pipeline_fields_still_loads():
    retired = {
        'face_recognition_enabled': True, 'face_embedding_profile': 'adaface',
        'face_detection_model_path': '/models/face_detector/face-detection-retail-0004.xml',
        'face_recognition_device': 'GPU', 'face_match_threshold': 0.3, 'face_max_observations': 1000,
        'face_evidence_enabled': True, 'face_auto_identify_enabled': False,
    }
    config = AppConfig.model_validate({'detector': {**retired, 'face_capture_enabled': True}})
    assert config.detector.face_capture_enabled
    assert not set(retired) & set(config.model_dump()['detector'])


def test_initialize_creates_private_artifacts_and_applies_overrides(tmp_path):
    template = tmp_path / 'template.json'
    template.write_text(json.dumps({'mqtt': {'password': 'template-secret'}}))
    destination = tmp_path / 'installation' / 'config.json'
    initialize_config(template, destination, storage_dir=str(tmp_path / 'media'), ffmpeg_path='/opt/ffmpeg')
    config = load_config(destination)
    assert config.mqtt.password == 'template-secret'
    assert 'template-secret' not in destination.read_text()
    assert config.ffmpeg_path == '/opt/ffmpeg'
    assert config.storage_dir == config.media_storage.locations[0].path == str(tmp_path / 'media')
    artifacts = (destination, secrets_path(destination), secrets_key_path(secrets_path(destination)))
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in artifacts)
    before = [path.read_bytes() for path in artifacts]
    with pytest.raises(FileExistsError):
        initialize_config(template, destination)
    assert before == [path.read_bytes() for path in artifacts]


@pytest.mark.parametrize('name', ['config.json', 'secrets.json', 'secrets.key'])
def test_initializer_refuses_any_existing_artifact(tmp_path, name):
    template = tmp_path / 'template.json'
    template.write_text('{}')
    existing = tmp_path / name
    existing.write_text('keep')
    with pytest.raises(FileExistsError):
        initialize_config(template, tmp_path / 'config.json')
    assert existing.read_text() == 'keep'


def test_initializer_cli_honors_secret_path_overrides(tmp_path):
    destination = tmp_path / 'config.json'
    sidecar = tmp_path / 'private' / 'credentials.json'
    key = tmp_path / 'keys' / 'credentials.key'
    env = {**os.environ, 'SURVNG_SECRETS_PATH': str(sidecar), 'SURVNG_SECRETS_KEY_PATH': str(key)}
    subprocess.run([sys.executable, '-m', 'survng.app.config_init', '--template', 'docker/config.example.json', '--config', str(destination)], env=env, check=True)
    assert destination.is_file() and sidecar.is_file() and key.is_file()


def test_loader_rejects_inline_secrets_even_with_sidecar(tmp_path):
    destination = tmp_path / 'config.json'
    save_config(AppConfig(), destination)
    raw = json.loads(destination.read_text())
    raw['mqtt']['password'] = 'never-log-this'
    destination.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='inline secrets') as error:
        load_config(destination)
    assert 'never-log-this' not in str(error.value)


def test_current_database_reopens_without_migration_tables(tmp_path):
    store = EventStore(tmp_path)
    event = store.add_event(camera_id='gate', kind='motion', topic='motion', message='motion', snapshot_path='', recording_path='')
    reopened = EventStore(tmp_path)
    assert reopened.get(event['id'])
    with reopened._connect() as connection:
        tables = {row[0] for row in connection.execute("select name from sqlite_master where type='table'")}
        assert not tables & {'scene_migrations', 'scene_acquisition_migrations', 'tracking_comparisons'}
    assert reopened.scene_incident(event_id=event['id'])


def test_current_recording_discovery_ignores_old_layout(tmp_path):
    recorder = Recorder('ffmpeg', tmp_path)
    for relative in ('gate/main/2026-11-12/10/current.mp4', 'gate/live/2026-11-12/10/live.mp4', 'gate/2026-11-12/10/old.mp4'):
        path = recorder.recordings_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'video')
    grouped = recorder._recording_files_by_source()
    assert {key: [path.name for path in paths] for key, paths in grouped.items()} == {('gate', 'main'): ['current.mp4'], ('gate', 'live'): ['live.mp4']}
    assert recorder._recording_search_dirs('gate', 'main') == [recorder.recordings_dir / 'gate' / 'main']


def test_portable_paths_do_not_guess_previous_mounts(tmp_path):
    current = tmp_path / 'snapshots' / 'gate' / 'image.jpg'
    current.parent.mkdir(parents=True)
    current.write_bytes(b'image')
    assert portable_media_path(tmp_path, current) == 'snapshots/gate/image.jpg'
    old = '/previous-mount/snapshots/gate/image.jpg'
    assert portable_media_path(tmp_path, old) == old


def test_comparison_routes_are_absent():
    from survng.app.main import app
    assert not any('tracking-comparison' in getattr(route, 'path', '') for route in app.routes)


def test_recent_recording_scan_ignores_old_layout(tmp_path):
    recorder = Recorder('ffmpeg', tmp_path)
    hour = datetime.now().strftime('%Y-%m-%d/%H')
    for relative in (f'gate/main/{hour}/current.mp4', f'gate/{hour}/old.mp4'):
        path = recorder.recordings_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'video')
    grouped = recorder._recent_recording_files_by_source(hours=1)
    assert [path.name for path in grouped[('gate', 'main')]] == ['current.mp4']


@pytest.mark.parametrize('schema_version', [None, 1, 2])
def test_notifications_reject_unsupported_versions(schema_version):
    from survng.app.manager import AppManager
    manager = object.__new__(AppManager)
    manager.config = AppConfig()
    payload = {'schema_version': schema_version, 'classes': ['person'],
               'alert_decisions': [{'objects': [{'eligible': True}]}]}
    assert not manager.incident_notification_allowed(payload)
    assert not manager.incident_notification_payload(payload)['notifications_enabled']


def test_initializer_preserves_explicit_camera_ids(tmp_path):
    template = tmp_path / 'template.json'
    template.write_text(json.dumps({'cameras': [{'id': 'gate', 'name': 'Entrance', 'stream_url': 'rtsp://camera/main'}]}))
    destination = tmp_path / 'config.json'
    initialize_config(template, destination)
    assert load_config(destination).cameras[0].id == 'gate'


def test_initializer_rejects_redacted_template_before_writing(tmp_path):
    template = tmp_path / 'template.json'
    template.write_text(json.dumps({'mqtt': {'password': '__SURVNG_SECRET_SET__'}}))
    destination = tmp_path / 'config.json'
    with pytest.raises(ValueError, match='redacted secrets'):
        initialize_config(template, destination)
    assert not destination.exists()
    assert not secrets_path(destination).exists()
    assert not secrets_key_path(secrets_path(destination)).exists()


def test_v1_2_0_event_index_leftover_is_dropped(tmp_path):
    EventStore(tmp_path)
    with sqlite3.connect(tmp_path / 'survng.sqlite3') as conn:
        conn.execute('create index idx_event_camera_epoch on events(camera_id, julianday(created_at), id)')
    reopened = EventStore(tmp_path)
    with reopened._connect() as conn:
        names = {row[0] for row in conn.execute("select name from sqlite_master where type='index'")}
    assert 'idx_event_camera_epoch' not in names


def test_startup_reports_a_manager_failure_instead_of_a_telemetry_failure():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from survng.app import main

    for failure in (ValueError('invalid configuration'), sqlite3.OperationalError('unreadable')):
        with patch.object(main, 'get_manager', side_effect=failure):
            with pytest.raises(type(failure)):
                main._record_process_lifecycle('startup_started')
    # A failed telemetry write alone stays non-fatal.
    telemetry = Mock()
    telemetry.record_lifecycle_event.side_effect = sqlite3.OperationalError('locked')
    with patch.object(main, 'get_manager', return_value=SimpleNamespace(telemetry=telemetry)):
        main._record_process_lifecycle('startup_started')


def test_shutdown_lifecycle_events_never_build_a_manager():
    from unittest.mock import patch

    from survng.app import main

    with (
        patch.dict(main.__dict__, {'manager': None}),
        patch.object(main, 'get_manager', side_effect=AssertionError('built at shutdown')),
    ):
        main._record_process_lifecycle('shutdown_requested')
        main._record_process_lifecycle('shutdown_completed')


def test_retired_tables_are_dropped_and_scene_changes_is_not_written(tmp_path):
    EventStore(tmp_path)
    with sqlite3.connect(tmp_path / 'survng.sqlite3') as conn:
        conn.execute('create table scene_changes(id integer primary key, incident_id text, revision integer, created_at real)')
        conn.execute('create table tracking_comparisons(id integer primary key)')
        conn.execute('create table scene_migrations(name text primary key)')
        conn.execute('create table scene_acquisition_migrations(name text primary key)')
    store = EventStore(tmp_path)
    event = store.add_event(camera_id='gate', kind='motion', topic='motion', message='motion', snapshot_path='', recording_path='')
    assert store.scene_incident(event_id=event['id'])
    with sqlite3.connect(tmp_path / 'survng.sqlite3') as conn:
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
    assert not tables & {'scene_changes', 'tracking_comparisons', 'scene_migrations', 'scene_acquisition_migrations'}
