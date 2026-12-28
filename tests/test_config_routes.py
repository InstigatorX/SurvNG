from __future__ import annotations

import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from survng.app.config import (
    ApiTokenConfig,
    AppConfig,
    CameraConfig,
    DetectionZone,
    OnvifConfig,
)
from survng.app.config_routes import (
    ApiTokenCreateRequest,
    ZoneNotificationRequest,
    ConfigProbeRequest,
    ConfigRouteDependencies,
    SECRET_PLACEHOLDER,
    create_config_router,
    redacted_config_payload,
    restore_config_secrets,
)


class ConfigRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = AppConfig(
            mqtt={"password": "broker-secret"},
            cameras=[CameraConfig(
                id="gate",
                name="Gate",
                stream_url="rtsp://admin:camera-secret@gate/main",
            )],
        )
        self.manager = Mock()
        self.manager.workers = {"gate": Mock()}
        self.save = Mock()
        self.apply = Mock(return_value=(self.config, {
            "apply_mode": "hot",
            "camera_workers_restarted": False,
            "subsystems_restarted": [],
            "hot_updated": [],
        }))
        self.publish = Mock(side_effect=self._publish)
        self.limiter = threading.BoundedSemaphore(1)
        dependencies = ConfigRouteDependencies(
            get_config=lambda: self.config,
            get_manager=lambda: self.manager,
            publish_config=self.publish,
            apply_config=self.apply,
            reload_manager=Mock(return_value=self.config),
            save_config=self.save,
            validate_config=Mock(),
            lock=threading.RLock(),
            probe_limiter=self.limiter,
        )
        self.router = create_config_router(dependencies)

    def _publish(self, config: AppConfig) -> None:
        self.config = config
        self.manager.config = config

    def endpoint(self, path: str, method: str):
        return next(
            route.endpoint
            for route in self.router.routes
            if route.path == path and method in route.methods
        )

    def test_notification_url_validates_public_base_and_preserves_proxy_path(self):
        from pydantic import ValidationError
        from survng.app.config import IntegrationNotificationConfig
        for invalid in ("ha.example", "ftp://ha.example", "https://user:secret@ha.example",
                        "https://ha.example?token=secret", "https://ha.example/#fragment",
                        "https://ha.example:invalid", "https://ha example"):
            with self.assertRaises(ValidationError):
                IntegrationNotificationConfig(base_url=invalid)
        settings = IntegrationNotificationConfig(base_url=" https://ha.loebees.com/survng/ ")
        self.assertEqual(settings.base_url, "https://ha.loebees.com/survng")
        self.assertEqual(IntegrationNotificationConfig(base_url="").base_url, "")

    def test_motion_notification_filter_round_trips_and_is_hot_applied(self):
        from survng.app.config_application import hot_config_changes
        self.assertFalse(self.config.integration_notifications.exclude_motion)
        edited = self.config.model_copy(deep=True)
        edited.integration_notifications.exclude_motion = True
        restored = AppConfig.model_validate(edited.model_dump())
        self.assertTrue(restored.integration_notifications.exclude_motion)
        self.assertEqual(hot_config_changes(self.config, restored), ["integration_notifications"])

    def test_global_notification_control_persists_and_preserves_camera_preferences(self):
        from survng.app.config_routes import CameraNotificationRequest
        from survng.app.security import required_api_scope
        endpoint = self.endpoint("/api/incident-notifications", "PUT")
        self.assertEqual(required_api_scope("PUT", "/api/incident-notifications"), "camera:control")
        before = self.config.cameras[0].model_dump()
        self.assertFalse(endpoint(CameraNotificationRequest(enabled=False))["enabled"])
        self.assertFalse(self.config.integration_notifications.enabled)
        self.assertEqual(self.config.cameras[0].model_dump(), before)
        self.apply.assert_not_called()
        self.save.side_effect = OSError("disk full")
        with self.assertRaises(OSError):
            endpoint(CameraNotificationRequest(enabled=True))
        self.assertFalse(self.config.integration_notifications.enabled)

    def test_camera_notification_control_persists_without_restarting(self):
        from survng.app.config_routes import CameraNotificationRequest
        from survng.app.security import required_api_scope
        endpoint = self.endpoint("/api/cameras/{camera_id}/incident-notifications", "PUT")
        self.assertEqual(required_api_scope("PUT", "/api/cameras/gate/incident-notifications"), "camera:control")
        result = endpoint("gate", CameraNotificationRequest(enabled=False))
        self.assertFalse(result["incident_notifications_enabled"])
        self.assertFalse(self.config.cameras[0].incident_notifications_enabled)
        self.save.assert_called_once()
        self.apply.assert_not_called()
        self.assertFalse(self.manager.workers["gate"].mock_calls)
        self.save.side_effect = OSError("disk full")
        with self.assertRaises(OSError):
            endpoint("gate", CameraNotificationRequest(enabled=True))
        self.assertFalse(self.config.cameras[0].incident_notifications_enabled)
        with self.assertRaises(HTTPException) as error:
            endpoint("missing", CameraNotificationRequest(enabled=True))
        self.assertEqual(error.exception.status_code, 404)

    def test_zone_notification_control_preserves_detection_and_persists(self):
        zone = DetectionZone(name="Porch", exclude_from_ema=True)
        self.assertTrue(zone.notifications_enabled)
        self.config.cameras[0].zones = [zone]
        expected = zone.model_dump() | {"notifications_enabled": False}
        result = self.endpoint("/api/cameras/{camera_id}/zone-notifications", "PUT")(
            "gate", ZoneNotificationRequest(zone="Porch", enabled=False))
        self.assertFalse(result["notifications_enabled"])
        self.assertEqual(self.config.cameras[0].zones[0].model_dump(), expected)
        self.save.assert_called_once()
        self.apply.assert_not_called()
        self.assertFalse(self.manager.workers["gate"].mock_calls)
        self.assertFalse(AppConfig.model_validate(self.config.model_dump()).cameras[0].zones[0].notifications_enabled)

    def test_zone_notification_save_failure_preserves_current_config(self):
        self.config.cameras[0].zones = [DetectionZone(name="Porch")]
        self.save.side_effect = OSError("disk full")
        with self.assertRaises(OSError):
            self.endpoint("/api/cameras/{camera_id}/zone-notifications", "PUT")(
                "gate", ZoneNotificationRequest(zone="Porch", enabled=False))
        self.assertTrue(self.config.cameras[0].zones[0].notifications_enabled)
        self.publish.assert_not_called()

    def test_zone_notification_control_rejects_unknown_or_ambiguous_target(self):
        endpoint = self.endpoint("/api/cameras/{camera_id}/zone-notifications", "PUT")
        for camera, names, status in (("missing", ["Porch"], 404), ("gate", [], 404),
                                      ("gate", ["Porch", "Porch"], 409)):
            self.config.cameras[0].zones = [DetectionZone(name=name) for name in names]
            with self.assertRaises(HTTPException) as raised:
                endpoint(camera, ZoneNotificationRequest(zone="Porch", enabled=False))
            self.assertEqual(raised.exception.status_code, status)
        self.save.assert_not_called()

    def test_config_read_masks_every_secret(self) -> None:
        payload = self.endpoint("/api/config", "GET")()

        self.assertEqual(payload["mqtt"]["password"], SECRET_PLACEHOLDER)
        self.assertIn(SECRET_PLACEHOLDER, payload["cameras"][0]["stream_url"])
        self.assertNotIn("camera-secret", str(payload))
        self.assertNotIn("broker-secret", str(payload))
        self.assertEqual(payload["cameras"][0]["live_view"], {
            "main": {"fit": "cover", "focal_x": 50.0, "focal_y": 50.0, "zoom": 1.0},
            "live": {"fit": "cover", "focal_x": 50.0, "focal_y": 50.0, "zoom": 1.0},
            "lens": {"projection": "standard", "fov_degrees": 180.0, "center_x": 50.0, "center_y": 50.0, "radius": 50.0, "vertical_fov_degrees": None},
        })

    def test_onvif_transport_is_opt_in_and_survives_camera_save(self) -> None:
        from pydantic import ValidationError
        from survng.app.config_application import manager_owned_config

        self.config.cameras[0].onvif = OnvifConfig(enabled=True, password="saved-password")
        camera = self.endpoint("/api/config", "GET")()["cameras"][0]
        self.assertEqual(camera["onvif"]["transport"], "pullpoint")
        camera["onvif"]["transport"] = "push"
        result = self.endpoint("/api/config/cameras/{camera_id}", "PUT")(
            "gate", CameraConfig.model_validate(camera),
        )
        applied = self.apply.call_args.args[0]
        self.assertEqual(applied.cameras[0].onvif.transport, "push")
        self.assertEqual(applied.cameras[0].onvif.password, "saved-password")
        self.assertNotEqual(manager_owned_config(self.config), manager_owned_config(applied))
        self.assertEqual(result["camera"]["onvif"]["transport"], "push")
        self.assertEqual(result["camera"]["onvif"]["password"], SECRET_PLACEHOLDER)
        camera["onvif"]["transport"] = "auto"
        with self.assertRaises(ValidationError):
            CameraConfig.model_validate(camera)

    def test_multiple_masked_api_tokens_round_trip_through_config_put(self) -> None:
        self.config.api_auth.tokens = [
            ApiTokenConfig(id="one", name="One", token_hash="a" * 64),
            ApiTokenConfig(id="two", name="Two", token_hash="b" * 64),
        ]
        payload = self.endpoint("/api/config", "GET")()
        payload["base_path"] = "/updated"
        self.endpoint("/api/config", "PUT")(AppConfig.model_validate(payload))
        restored = self.apply.call_args.args[0]
        self.assertEqual([token.token_hash for token in restored.api_auth.tokens], ["a" * 64, "b" * 64])
        self.assertEqual(restored.base_path, "/updated")
        payload["api_auth"]["tokens"][1]["id"] = "unknown"
        with self.assertRaises(HTTPException) as error:
            self.endpoint("/api/config", "PUT")(AppConfig.model_validate(payload))
        self.assertEqual(error.exception.status_code, 422)

    def test_url_query_secrets_redact_and_restore_without_reencoding(self) -> None:
        original = "http://admin:user%40pass@gate/live?channel=0&password=a%26b&token=x+y&token=z%2Bv&API%5FKEY=secret&empty=&flag#view"
        self.config.cameras[0].stream_url = original
        self.config.cameras[0].live_stream_url = "http://gate/sub?user=admin&pass=subsecret&quality=high"
        payload = self.endpoint("/api/config", "GET")()
        camera = payload["cameras"][0]
        for secret in ("user%40pass", "a%26b", "x+y", "z%2Bv", "subsecret"):
            self.assertNotIn(secret, str(camera))
        self.assertEqual(camera["stream_url"].count(SECRET_PLACEHOLDER), 5)
        self.endpoint("/api/config", "PUT")(AppConfig.model_validate(payload))
        restored = self.apply.call_args.args[0].cameras[0]
        self.assertEqual(restored.stream_url, original)
        self.assertEqual(restored.live_stream_url, self.config.cameras[0].live_stream_url)
        camera["stream_url"] = camera["stream_url"].replace("channel=0", "channel=1").replace("token=" + SECRET_PLACEHOLDER, "token=new%2Bsecret", 1)
        self.endpoint("/api/config/cameras/{camera_id}", "PUT")("gate", CameraConfig.model_validate(camera))
        updated = self.apply.call_args.args[0].cameras[0].stream_url
        self.assertIn("channel=1", updated)
        self.assertIn("token=new%2Bsecret&token=z%2Bv", updated)

    def test_query_placeholders_need_existing_credentials(self) -> None:
        body = CameraConfig(id="new", name="New", stream_url=f"http://new/live?password={SECRET_PLACEHOLDER}")
        with self.assertRaises(HTTPException) as error:
            self.endpoint("/api/config/cameras/{camera_id}", "PUT")("new", body)
        self.assertEqual(error.exception.status_code, 422)
        self.config.cameras[0].stream_url = "http://gate/live"
        body.id = "gate"
        with self.assertRaises(HTTPException):
            self.endpoint("/api/config/cameras/{camera_id}", "PUT")("gate", body)

    def test_unresolved_placeholder_is_rejected_instead_of_saved(self) -> None:
        """Placeholder text left after restoration would stop the next startup."""
        from survng.app.config_routes import CameraBatchUpdate

        camera = self.endpoint("/api/config", "GET")()["cameras"][0]
        partial = CameraConfig.model_validate({
            **camera, "stream_url": f"rtsp://admin:{SECRET_PLACEHOLDER}x@gate/main",
        })
        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config/cameras/{camera_id}", "PUT")("gate", partial)
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("cameras.gate.stream_url", raised.exception.detail)
        self.assertNotIn("camera-secret", raised.exception.detail)

        payload = self.endpoint("/api/config", "GET")()
        payload["cameras"][0]["live_stream_url"] = f"http://gate/sub?password={SECRET_PLACEHOLDER}z"
        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config", "PUT")(AppConfig.model_validate(payload))
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("cameras.gate.live_stream_url", raised.exception.detail)

        in_path = CameraConfig.model_validate({
            **camera, "stream_url": f"rtsp://admin:new-secret@gate/{SECRET_PLACEHOLDER}",
        })
        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config/cameras", "PUT")(CameraBatchUpdate(cameras=[in_path]))
        self.assertEqual(raised.exception.status_code, 422)
        self.apply.assert_not_called()

        # An untouched masked URL, or one edited elsewhere, still saves.
        edited = CameraConfig.model_validate({
            **camera, "stream_url": camera["stream_url"].replace("/main", "/main2"),
        })
        self.endpoint("/api/config/cameras", "PUT")(CameraBatchUpdate(cameras=[edited]))
        self.assertEqual(
            self.apply.call_args.args[0].cameras[0].stream_url,
            "rtsp://admin:camera-secret@gate/main2",
        )
        self.endpoint("/api/config", "PUT")(AppConfig.model_validate(self.endpoint("/api/config", "GET")()))
        self.assertEqual(self.apply.call_count, 2)

    def test_config_cannot_expose_or_clear_persisted_revocations(self) -> None:
        self.config.web_auth.revoked_sessions = {"a" * 64: 2_000_000_000}
        payload = redacted_config_payload(self.config)
        self.assertNotIn("revoked_sessions", payload["web_auth"])
        payload["web_auth"]["revoked_sessions"] = {"b" * 64: 2_000_000_000}
        restored = restore_config_secrets(AppConfig.model_validate(payload), self.config)
        self.assertEqual(restored.web_auth.revoked_sessions, self.config.web_auth.revoked_sessions)

    def test_config_update_reports_runtime_storage_validation_as_422(self) -> None:
        self.apply.side_effect = OSError(
            "no writable media location supports snapshots (Media 1: directory is not writable)"
        )

        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config", "PUT")(self.config)

        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("Media 1: directory is not writable", raised.exception.detail)

    def test_api_token_create_lists_metadata_and_returns_secret_once(self) -> None:
        self.apply.side_effect = lambda next_config, **_kwargs: (next_config, {
            "apply_mode": "hot", "camera_workers_restarted": False,
            "subsystems_restarted": [], "hot_updated": ["api_auth"],
        })
        created = self.endpoint("/api/config/api-tokens", "POST")(
            ApiTokenCreateRequest(id="ha", name="Home Assistant", scopes=["read", "camera:control"])
        )
        # FastAPI normally validates the request model before invoking the handler.
        self.assertTrue(created["token"].startswith("survng_"))
        self.assertNotIn("token_hash", created["credential"])

    def test_api_token_list_never_exposes_hashes(self) -> None:
        self.config.api_auth.tokens = [ApiTokenConfig(
            id="ha", name="Home Assistant", token_hash="a" * 64, scopes=["read"],
        )]

        result = self.endpoint("/api/config/api-tokens", "GET")()

        self.assertEqual(result["tokens"], [{
            "id": "ha", "name": "Home Assistant", "scopes": ["read"],
        }])
        self.assertNotIn("token_hash", str(result))

    def test_api_token_delete_rejects_last_enabled_token(self) -> None:
        self.config.api_auth.enabled = True
        self.config.api_auth.tokens = [ApiTokenConfig(
            id="ha", name="Home Assistant", token_hash="a" * 64, scopes=["read"],
        )]
        self.apply.side_effect = lambda next_config, **_kwargs: (next_config, {
            "apply_mode": "hot", "camera_workers_restarted": False,
            "subsystems_restarted": [], "hot_updated": ["api_auth"],
        })
        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config/api-tokens/{token_id}", "DELETE")("ha")
        self.assertEqual(raised.exception.status_code, 409)
        self.apply.assert_not_called()
        self.assertTrue(self.config.api_auth.enabled)
        self.assertEqual(len(self.config.api_auth.tokens), 1)

    def test_order_rejects_missing_runtime_worker_before_persistence(self) -> None:
        self.manager.workers = {}

        endpoint = self.endpoint("/api/config/cameras/order", "PUT")
        with self.assertRaises(HTTPException) as raised:
            endpoint(["gate"])

        self.assertEqual(raised.exception.status_code, 409)
        self.save.assert_not_called()
        self.publish.assert_not_called()

    def test_display_name_edit_preserves_camera_identity(self) -> None:
        endpoint = self.endpoint("/api/config/cameras/{camera_id}", "PUT")
        result = endpoint("gate", CameraConfig(id="front-gate", name="Front Gate", stream_url="rtsp://gate/main"))
        self.assertEqual(result["camera"]["id"], "gate")
        self.assertEqual(self.apply.call_args.args[0].cameras[0].id, "gate")

    def test_camera_batch_applies_every_camera_in_one_configuration_change(self) -> None:
        self.config.cameras.append(
            CameraConfig(id="yard", name="Yard", stream_url="rtsp://admin:yard-secret@yard/main")
        )
        payload = self.endpoint("/api/config", "GET")()
        gate, yard = (CameraConfig.model_validate(camera) for camera in payload["cameras"])
        gate.recording_fragmented = True
        yard.recording_fragmented = True
        yard.name = "Back Yard"
        added = CameraConfig(id="new-camera", name="Porch", stream_url="rtsp://porch/main")

        from survng.app.config_routes import CameraBatchUpdate

        result = self.endpoint("/api/config/cameras", "PUT")(
            CameraBatchUpdate(cameras=[gate, yard, added])
        )

        self.apply.assert_called_once()
        applied = {camera.id: camera for camera in self.apply.call_args.args[0].cameras}
        self.assertEqual(list(applied), ["gate", "yard", "porch"])
        self.assertTrue(applied["gate"].recording_fragmented)
        self.assertTrue(applied["yard"].recording_fragmented)
        self.assertEqual(applied["yard"].name, "Back Yard")
        # Redacted credentials come back as the stored ones.
        self.assertEqual(applied["gate"].stream_url, "rtsp://admin:camera-secret@gate/main")
        self.assertEqual(applied["yard"].stream_url, "rtsp://admin:yard-secret@yard/main")
        self.assertEqual([camera["id"] for camera in result["cameras"]], ["gate", "yard", "porch"])
        self.assertNotIn("camera-secret", str(result))

    def test_new_cameras_in_one_batch_never_replace_each_other(self) -> None:
        from survng.app.config_routes import CameraBatchUpdate

        first = CameraConfig(id="camera", name="Camera 2", stream_url="rtsp://one/main")
        second = CameraConfig(id="camera-2", name="Porch", stream_url="rtsp://two/main")

        result = self.endpoint("/api/config/cameras", "PUT")(
            CameraBatchUpdate(cameras=[first, second])
        )

        applied = self.apply.call_args.args[0].cameras
        self.assertEqual([camera.id for camera in applied], ["gate", "camera-2", "porch"])
        self.assertEqual([camera.name for camera in applied], ["Gate", "Camera 2", "Porch"])
        self.assertEqual([camera["id"] for camera in result["cameras"]], ["camera-2", "porch"])

    def test_new_cameras_with_the_same_name_in_one_batch_get_distinct_ids(self) -> None:
        from survng.app.config_routes import CameraBatchUpdate

        first = CameraConfig(id="camera", name="Camera 2", stream_url="rtsp://one/main")
        second = CameraConfig(id="camera-2", name="Camera 2", stream_url="rtsp://two/main")

        self.endpoint("/api/config/cameras", "PUT")(CameraBatchUpdate(cameras=[first, second]))

        ids = [camera.id for camera in self.apply.call_args.args[0].cameras]
        self.assertEqual(ids, ["gate", "camera-2", "camera-2-2"])

    def test_a_configuration_with_duplicate_camera_ids_is_never_applied(self) -> None:
        self.config.cameras.append(self.config.cameras[0].model_copy(deep=True))
        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config/cameras/{camera_id}", "PUT")(
                "new", CameraConfig(id="new", name="New", stream_url="rtsp://new/main"),
            )
        self.assertEqual(raised.exception.status_code, 422)
        self.apply.assert_not_called()

    def test_camera_batch_rejects_empty_and_duplicate_lists(self) -> None:
        from survng.app.config_routes import CameraBatchUpdate

        endpoint = self.endpoint("/api/config/cameras", "PUT")
        gate = self.config.cameras[0].model_copy(deep=True)
        for cameras in ([], [gate, gate.model_copy(deep=True)]):
            with self.subTest(count=len(cameras)):
                with self.assertRaises(HTTPException) as raised:
                    endpoint(CameraBatchUpdate(cameras=cameras))
                self.assertEqual(raised.exception.status_code, 400)
        self.apply.assert_not_called()

    def test_camera_batch_validation_failure_applies_nothing(self) -> None:
        from survng.app.config_routes import CameraBatchUpdate

        body = CameraConfig(id="new", name="New", stream_url=f"http://new/live?password={SECRET_PLACEHOLDER}")
        with self.assertRaises(HTTPException) as raised:
            self.endpoint("/api/config/cameras", "PUT")(
                CameraBatchUpdate(cameras=[self.config.cameras[0].model_copy(deep=True), body])
            )
        self.assertEqual(raised.exception.status_code, 422)
        self.apply.assert_not_called()

    def test_full_config_save_preserves_existing_camera_ids(self) -> None:
        edited = self.config.model_copy(deep=True)
        edited.cameras[0].name = "Front Gate"
        self.endpoint("/api/config", "PUT")(edited)
        self.assertFalse(self.apply.call_args.kwargs["assign_ids"])
        self.assertEqual(self.apply.call_args.args[0].cameras[0].id, "gate")

    def test_probe_capacity_is_bounded_and_released(self) -> None:
        self.assertTrue(self.limiter.acquire(blocking=False))
        endpoint = self.endpoint("/api/config/probe", "POST")
        request = ConfigProbeRequest(host="camera.local")
        with self.assertRaises(HTTPException) as raised:
            endpoint(request)
        self.limiter.release()
        with patch("survng.app.config_routes._tcp_reachable", return_value=False):
            available = endpoint(request)

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.headers["Retry-After"], "2")
        self.assertFalse(available["onvif"]["reachable"])
        self.assertTrue(self.limiter.acquire(blocking=False))
        self.limiter.release()

    def test_masked_probe_credentials_cannot_be_forwarded_to_another_host(self) -> None:
        self.config.cameras[0].onvif = OnvifConfig(
            enabled=True,
            host="gate.local",
            port=8000,
            username="viewer",
            password="camera-secret",
        )
        endpoint = self.endpoint("/api/config/probe", "POST")

        with self.assertRaises(HTTPException) as raised:
            endpoint(ConfigProbeRequest(
                camera_id="gate",
                host="attacker.example",
                username="viewer",
                password=SECRET_PLACEHOLDER,
            ))

        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("configured camera endpoint", raised.exception.detail)

    def test_masked_probe_credentials_allow_the_configured_camera_endpoint(self) -> None:
        self.config.cameras[0].onvif = OnvifConfig(
            enabled=True,
            host="gate.local",
            port=8000,
            username="viewer",
            password="camera-secret",
        )
        endpoint = self.endpoint("/api/config/probe", "POST")
        with patch("survng.app.config_routes._tcp_reachable", return_value=False):
            result = endpoint(ConfigProbeRequest(
                camera_id="gate",
                host="gate.local",
                username="viewer",
                password=SECRET_PLACEHOLDER,
            ))

        self.assertFalse(result["onvif"]["reachable"])

    def test_zone_persistence_failure_restores_runtime_zones(self) -> None:
        self.config.cameras[0].zones = [
            DetectionZone(
                name="driveway",
                points=[
                    {"x": 0.0, "y": 0.0},
                    {"x": 1.0, "y": 0.0},
                    {"x": 1.0, "y": 1.0},
                ],
            )
        ]
        self.save.side_effect = OSError("disk unavailable")
        endpoint = self.endpoint("/api/config/cameras/{camera_id}/zones", "PUT")
        replacement = [
            DetectionZone(
                name="porch",
                points=[
                    {"x": 0.0, "y": 0.0},
                    {"x": 0.5, "y": 0.0},
                    {"x": 0.5, "y": 0.5},
                ],
            )
        ]

        with self.assertRaises(OSError):
            endpoint("gate", replacement)

        self.assertEqual(self.manager.update_camera_zones.call_count, 2)
        first, rollback = self.manager.update_camera_zones.call_args_list
        self.assertEqual(first.args[0], "gate")
        self.assertEqual(first.args[1][0].name, "porch")
        self.assertEqual(rollback.args[1][0].name, "driveway")
        self.publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
