from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from survng.app import auth_routes, security
from survng.app.auth_routes import (
    AuthRouteDependencies,
    create_auth_router,
    load_or_create_bootstrap_token,
)
from survng.app.config import AppConfig, WebAuthConfig, WebUserConfig, load_config, save_config
from survng.app.config_routes import restore_config_secrets
from survng.app.security import (
    SESSION_COOKIE_NAME,
    authenticate_password,
    authenticate_session,
    decode_session,
    encode_session,
    hash_password,
    is_public_api_path,
    required_api_scope,
    list_web_sessions,
    register_web_session,
    revoke_web_session,
    session_times,
    scopes_for_web_role,
    verify_password,
)


def make_user(username: str = "alex", role: str = "admin", password: str = "correct-horse") -> WebUserConfig:
    return WebUserConfig(
        id=username,
        username=username,
        display_name=username.title(),
        role=role,
        password_hash=hash_password(password),
    )


class PasswordAndSessionTest(unittest.TestCase):
    def test_web_session_registry_lists_metadata_without_cookie_secret(self) -> None:
        token = encode_session("alex", "a" * 64, now=1_700_000_000, ttl_seconds=3600)
        register_web_session(token, "alex", 1_700_000_000, 1_700_003_600, "192.0.2.10")
        sessions = [item for item in list_web_sessions(now=1_700_000_060) if item["user_id"] == "alex"]
        self.assertTrue(sessions)
        self.assertEqual(sessions[0]["client_ip"], "192.0.2.10")
        self.assertEqual(sessions[0]["duration_seconds"], 60)
        self.assertNotIn(token, sessions[0].values())
        self.assertTrue(revoke_web_session(sessions[0]["id"]))

    def test_revoked_session_cookie_is_rejected(self) -> None:
        auth = WebAuthConfig(enabled=True, session_key="a" * 64, users=[make_user()])
        token = encode_session("alex", auth.session_key)
        issued, expires = session_times(token) or (0, 1)
        register_web_session(token, "alex", issued, expires)
        self.assertTrue(revoke_web_session(list_web_sessions()[0]["id"]))
        self.assertIsNone(authenticate_session(f"{SESSION_COOKIE_NAME}={token}", auth))

    def test_password_round_trip_and_rejects_wrong_secret(self) -> None:
        digest = hash_password("correct-horse")
        self.assertTrue(digest.startswith("scrypt$"))
        self.assertTrue(verify_password("correct-horse", digest))
        self.assertFalse(verify_password("wrong-horse", digest))

    def test_verify_password_rejects_expensive_parameters(self) -> None:
        huge = "scrypt$1048576$8$1$" + ("ab" * 16) + "$" + ("cd" * 32)
        self.assertFalse(verify_password("correct-horse", huge))

    def test_session_token_expires_and_rejects_tampering(self) -> None:
        token = encode_session("alex", "a" * 64, now=1_700_000_000)
        self.assertEqual(decode_session(token, "a" * 64, now=1_700_000_100), ("alex", 0))
        self.assertIsNone(decode_session(token, "b" * 64, now=1_700_000_100))
        self.assertIsNone(decode_session(token[:-1] + ("0" if token[-1] != "0" else "1"), "a" * 64, now=1_700_000_100))
        self.assertIsNone(decode_session(token, "a" * 64, now=1_700_000_000 + 15 * 24 * 60 * 60))

    def test_session_token_uses_configured_lifetime(self) -> None:
        token = encode_session("alex", "a" * 64, now=1_700_000_000, ttl_seconds=60)
        self.assertEqual(decode_session(token, "a" * 64, now=1_700_000_030), ("alex", 0))
        self.assertIsNone(decode_session(token, "a" * 64, now=1_700_000_061))

    def test_password_change_invalidates_older_session_tokens(self) -> None:
        token = encode_session("alex", "a" * 64, now=1_700_000_000, session_epoch=0)
        self.assertEqual(decode_session(token, "a" * 64, now=1_700_000_100), ("alex", 0))
        later = encode_session("alex", "a" * 64, now=1_700_000_000, session_epoch=2)
        self.assertEqual(decode_session(later, "a" * 64, now=1_700_000_100), ("alex", 2))

    def test_viewer_scope_is_read_only(self) -> None:
        self.assertEqual(scopes_for_web_role("viewer"), frozenset({"read"}))
        self.assertIn("admin", scopes_for_web_role("admin"))

    def test_auth_and_tls_writes_require_admin_scope(self) -> None:
        self.assertEqual(required_api_scope("GET", "/api/auth/users"), "admin")
        self.assertEqual(required_api_scope("GET", "/api/tls"), "admin")
        self.assertEqual(required_api_scope("POST", "/api/semantic-search/visual"), "read")
        self.assertEqual(required_api_scope("POST", "/api/semantic-search/visual-frame"), "read")
        self.assertTrue(is_public_api_path("GET", "/api/auth/session"))
        self.assertTrue(is_public_api_path("POST", "/api/auth/login"))


class WebAuthConfigTest(unittest.TestCase):
    def test_sign_in_requires_an_administrator_when_users_exist(self) -> None:
        user = make_user("pat", role="viewer")
        with self.assertRaises(ValidationError):
            WebAuthConfig(enabled=True, session_key="a" * 64, users=[user])

    def test_sign_in_can_be_enabled_before_the_first_user(self) -> None:
        auth = WebAuthConfig(enabled=True, users=[])
        self.assertTrue(auth.enabled)
        self.assertEqual(auth.users, [])

    def test_config_save_does_not_reset_session_epoch(self) -> None:
        user = make_user()
        user.session_epoch = 4
        current = AppConfig(
            web_auth=WebAuthConfig(enabled=True, session_key="a" * 64, users=[user]),
        )
        payload = current.model_dump(mode="json")
        payload["web_auth"]["users"][0]["session_epoch"] = 0
        payload["web_auth"]["users"][0]["password_hash"] = "__SURVNG_SECRET_SET__"
        restored = restore_config_secrets(AppConfig.model_validate(payload), current)
        self.assertEqual(restored.web_auth.users[0].session_epoch, 4)

    def test_enabling_sign_in_through_config_save_mints_a_session_key(self) -> None:
        current = AppConfig()
        payload = current.model_dump(mode="json")
        payload["web_auth"]["enabled"] = True
        restored = restore_config_secrets(AppConfig.model_validate(payload), current)
        self.assertTrue(restored.web_auth.enabled)
        self.assertEqual(len(restored.web_auth.session_key), 64)

    def test_usernames_are_unique(self) -> None:
        with self.assertRaises(ValidationError):
            WebAuthConfig(users=[make_user("alex"), make_user("Alex")])

    def test_session_days_are_bounded(self) -> None:
        self.assertEqual(WebAuthConfig().session_days, 14)
        with self.assertRaises(ValidationError):
            WebAuthConfig(session_days=0)
        with self.assertRaises(ValidationError):
            WebAuthConfig(session_days=366)


class AuthRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        for registry in (security._WEB_SESSIONS, security._REVOKED_WEB_SESSIONS):
            isolated = patch.dict(registry, {}, clear=True)
            isolated.start()
            self.addCleanup(isolated.stop)
        self.admin = make_user("alex", role="admin")
        self.viewer = make_user("pat", role="viewer", password="viewer-pass")
        self.config = AppConfig(
            storage_dir="/tmp/survng-auth-test",
            web_auth=WebAuthConfig(
                enabled=True,
                session_key="a" * 64,
                users=[self.admin, self.viewer],
            ),
        )
        self.apply = Mock(side_effect=self._apply)
        self.app = FastAPI()

        @self.app.middleware("http")
        async def attach_session_principal(request, call_next):
            auth = self.config.web_auth
            principal = authenticate_session(request.headers.get("cookie") or "", auth)
            if principal is None and not auth.enabled and auth.session_key:
                principal = authenticate_session(
                    request.headers.get("cookie") or "",
                    auth.model_copy(update={"enabled": True}),
                )
            if principal is not None:
                request.scope["survng_principal"] = principal
            return await call_next(request)

        self.app.include_router(create_auth_router(AuthRouteDependencies(
            get_config=lambda: self.config,
            apply_config=self.apply,
            lock=threading.RLock(),
        )))
        self.client = TestClient(self.app)

    def _apply(self, next_config: AppConfig, assign_ids: bool = False) -> tuple[AppConfig, dict[str, object]]:
        self.config = next_config
        return next_config, {"apply_mode": "hot", "subsystems_restarted": []}

    def _sign_in(self, user: WebUserConfig | None = None) -> None:
        actor = user or self.admin
        token = encode_session(actor.id, self.config.web_auth.session_key or "a" * 64)
        self.client.cookies.set(SESSION_COOKIE_NAME, token)

    def test_login_sets_http_only_cookie(self) -> None:
        response = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["role"], "admin")
        self.assertIn("survng_session", response.cookies)
        self.assertIn("survng_csrf", response.cookies)
        self.assertTrue(response.json().get("csrf_token"))
        self.assertEqual(response.json()["csrf_token"], response.cookies.get("survng_csrf"))
        cookie = response.headers.get("set-cookie") or ""
        self.assertIn("HttpOnly", cookie)
        self.assertIn("samesite=lax", cookie.lower())
        self.assertIn("max-age=1209600", cookie.lower())
        # CSRF cookie must be readable by the SPA (not HttpOnly).
        csrf_parts = [
            part for part in cookie.split(",")
            if "survng_csrf=" in part
        ] or [
            part for part in cookie.split("\n")
            if "survng_csrf=" in part
        ]
        self.assertTrue(csrf_parts)
        self.assertNotIn("httponly", csrf_parts[0].lower())

    def test_login_cookie_uses_configured_session_days(self) -> None:
        self.config.web_auth.session_days = 2
        response = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        self.assertEqual(response.status_code, 200)
        cookie = (response.headers.get("set-cookie") or "").lower()
        self.assertIn("max-age=172800", cookie)

    def test_admin_can_list_and_terminate_a_browser_session(self) -> None:
        login = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        token = login.cookies.get(SESSION_COOKIE_NAME)
        self.client.cookies.set(SESSION_COOKIE_NAME, token)
        listed = self.client.get("/api/auth/sessions")
        self.assertEqual(listed.status_code, 200)
        sessions = listed.json()["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["user_id"], "alex")
        self.assertNotIn("survng_session", sessions[0].values())
        ended = self.client.delete(f"/api/auth/sessions/{sessions[0]['id']}")
        self.assertEqual(ended.status_code, 200)
        self.assertIsNone(authenticate_session(f"{SESSION_COOKIE_NAME}={token}", self.config.web_auth))

    def test_only_responses_that_end_this_browsers_session_clear_its_cache(self) -> None:
        self.assertEqual(auth_routes.CLEAR_BROWSER_CACHE, '"cache"')
        login = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        self.assertNotIn("clear-site-data", login.headers)
        token = login.cookies.get(SESSION_COOKIE_NAME)
        self.client.cookies.set(SESSION_COOKIE_NAME, token)
        self.assertNotIn("clear-site-data", self.client.get("/api/auth/session").headers)
        # Ending another browser's session leaves this one's cache alone.
        other = TestClient(self.app).post("/api/auth/login", json={"username": "pat", "password": "viewer-pass"})
        other_id = hashlib.sha256(other.cookies.get(SESSION_COOKIE_NAME).encode()).hexdigest()[:16]
        ended_other = self.client.delete(f"/api/auth/sessions/{other_id}")
        self.assertEqual(ended_other.status_code, 200)
        self.assertNotIn("clear-site-data", ended_other.headers)
        # A password change for yourself keeps this browser signed in.
        changed = self.client.put("/api/auth/users/alex/password", json={"password": "new-password"})
        self.assertEqual(changed.status_code, 200)
        self.assertNotIn("clear-site-data", changed.headers)
        token = changed.cookies.get(SESSION_COOKIE_NAME)
        self.client.cookies.set(SESSION_COOKIE_NAME, token)
        own_id = hashlib.sha256(token.encode()).hexdigest()[:16]
        ended_own = self.client.delete(f"/api/auth/sessions/{own_id}")
        self.assertEqual(ended_own.status_code, 200)
        self.assertEqual(ended_own.headers["clear-site-data"], '"cache"')
        # Logout clears the cache even when the session is already gone.
        logout = self.client.post("/api/auth/logout")
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(logout.headers["clear-site-data"], '"cache"')

    def test_session_read_with_a_stale_cookie_clears_the_cache_once(self) -> None:
        # No cookie at all: an ordinary signed-out read, nothing to clear.
        self.assertNotIn("clear-site-data", TestClient(self.app).get("/api/auth/session").headers)
        login = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        self.client.cookies.set(SESSION_COOKIE_NAME, login.cookies.get(SESSION_COOKIE_NAME))
        other = TestClient(self.app)
        other_token = other.post("/api/auth/login", json={"username": "pat", "password": "viewer-pass"}).cookies.get(SESSION_COOKIE_NAME)
        other.cookies.set(SESSION_COOKIE_NAME, other_token)
        self.assertNotIn("clear-site-data", other.get("/api/auth/session").headers)
        # An administrator ends that browser's session from this one.
        other_id = hashlib.sha256(other_token.encode()).hexdigest()[:16]
        self.assertEqual(self.client.delete(f"/api/auth/sessions/{other_id}").status_code, 200)
        stale = other.get("/api/auth/session")
        self.assertEqual(stale.status_code, 200)
        self.assertIsNone(stale.json().get("user"))
        self.assertEqual(stale.headers["clear-site-data"], '"cache"')
        self.assertIn(f"{SESSION_COOKIE_NAME}=", stale.headers.get("set-cookie") or "")
        self.assertIn("max-age=0", (stale.headers.get("set-cookie") or "").lower())
        # The stale cookie is gone, so the next read does not clear again.
        other.cookies.clear()
        self.assertNotIn("clear-site-data", other.get("/api/auth/session").headers)

    def test_logout_clears_the_browser_cache(self) -> None:
        self._sign_in()
        response = self.client.post("/api/auth/logout")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["clear-site-data"], '"cache"')

    def test_deleting_your_own_account_clears_the_browser_cache(self) -> None:
        self._sign_in()
        deleted_other = self.client.delete("/api/auth/users/pat")
        self.assertEqual(deleted_other.status_code, 200)
        self.assertNotIn("clear-site-data", deleted_other.headers)
        deleted_self = self.client.delete("/api/auth/users/alex")
        self.assertEqual(deleted_self.status_code, 200)
        self.assertEqual(deleted_self.headers["clear-site-data"], '"cache"')

    def _reload_persisted_auth_without_memory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            save_config(self.config, path, assign_ids=False)
            self.config = load_config(path)
        security._WEB_SESSIONS.clear()
        security._REVOKED_WEB_SESSIONS.clear()

    def test_password_change_cookie_is_listed_and_logout_survives_restart(self) -> None:
        login = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        old = login.cookies.get(SESSION_COOKIE_NAME)
        self.client.cookies.set(SESSION_COOKIE_NAME, old)
        changed = self.client.put("/api/auth/users/alex/password", json={"password": "new-password"})
        self.assertEqual(changed.status_code, 200)
        token = changed.cookies.get(SESSION_COOKIE_NAME)
        self.client.cookies.set(SESSION_COOKIE_NAME, token)
        sessions = self.client.get("/api/auth/sessions").json()["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["id"], hashlib.sha256(token.encode()).hexdigest()[:16])
        other = encode_session("alex", self.config.web_auth.session_key, session_epoch=1)
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        self._reload_persisted_auth_without_memory()
        for revoked in (old, token):
            self.assertIsNone(authenticate_session(f"{SESSION_COOKIE_NAME}={revoked}", self.config.web_auth))
        self.assertIsNotNone(authenticate_session(f"{SESSION_COOKIE_NAME}={other}", self.config.web_auth))

    def test_logout_revokes_valid_unregistered_cookie_and_prunes_expired(self) -> None:
        self.config.web_auth.revoked_sessions = {"f" * 64: 1}
        token = encode_session("alex", self.config.web_auth.session_key)
        self.client.cookies.set(SESSION_COOKIE_NAME, token)
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        self.assertNotIn("f" * 64, self.config.web_auth.revoked_sessions)
        self._reload_persisted_auth_without_memory()
        self.assertIsNone(authenticate_session(f"{SESSION_COOKIE_NAME}={token}", self.config.web_auth))

    def test_session_termination_survives_restart(self) -> None:
        login = self.client.post("/api/auth/login", json={"username": "alex", "password": "correct-horse"})
        token = login.cookies.get(SESSION_COOKIE_NAME)
        session_id = hashlib.sha256(token.encode()).hexdigest()[:16]
        self.client.cookies.set(SESSION_COOKIE_NAME, token)
        ended = self.client.delete(f"/api/auth/sessions/{session_id}")
        self.assertEqual(ended.status_code, 200)
        self._reload_persisted_auth_without_memory()
        self.assertIsNone(authenticate_session(f"{SESSION_COOKIE_NAME}={token}", self.config.web_auth))

    def test_logout_does_not_persist_forged_cookies(self) -> None:
        self.client.cookies.set(SESSION_COOKIE_NAME, encode_session("alex", "b" * 64))
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        self.apply.assert_not_called()
        self.assertEqual(self.config.web_auth.revoked_sessions, {})

    def test_logout_does_not_persist_invalidated_user_sessions(self) -> None:
        for user_id, epoch in (("alex", 99), ("deleted-user", 0)):
            self.client.cookies.set(SESSION_COOKIE_NAME, encode_session(user_id, self.config.web_auth.session_key, session_epoch=epoch))
            self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        self.apply.assert_not_called()

    def test_logout_save_failure_does_not_claim_success(self) -> None:
        token = encode_session("alex", self.config.web_auth.session_key)
        self.apply.side_effect = OSError("disk unavailable")
        client = TestClient(self.app, raise_server_exceptions=False)
        client.cookies.set(SESSION_COOKIE_NAME, token)
        self.assertEqual(client.post("/api/auth/logout").status_code, 500)
        self.assertIsNotNone(authenticate_session(f"{SESSION_COOKIE_NAME}={token}", self.config.web_auth))

    def test_login_rejects_bad_password(self) -> None:
        response = self.client.post("/api/auth/login", json={"username": "alex", "password": "nope-nope"})
        self.assertEqual(response.status_code, 401)

    def test_bootstrap_creates_first_admin_when_empty(self) -> None:
        self.config.web_auth = WebAuthConfig()
        response = self.client.post("/api/auth/bootstrap", json={
            "username": "rootadmin",
            "password": "bootstrap-secret",
            "display_name": "Root",
        })
        self.assertEqual(response.status_code, 201)
        self.assertTrue(self.config.web_auth.enabled)
        self.assertEqual(self.config.web_auth.users[0].role, "admin")
        self.assertEqual(len(self.config.web_auth.session_key), 64)

    def test_session_asks_for_bootstrap_only_when_sign_in_is_on_without_users(self) -> None:
        self.config.web_auth = WebAuthConfig()
        response = self.client.get("/api/auth/session")
        self.assertEqual(response.json(), {
            "enabled": False,
            "bootstrap_required": False,
            "bootstrap_token_required": False,
            "user": None,
        })
        self.config.web_auth.enabled = True
        response = self.client.get("/api/auth/session")
        self.assertEqual(response.json()["bootstrap_required"], True)
        self.assertTrue(response.json()["enabled"])
        self.assertFalse(response.json()["bootstrap_token_required"])
        with patch("survng.app.auth_routes.ip_is_loopback_peer", return_value=False):
            remote = self.client.get("/api/auth/session")
        self.assertTrue(remote.json()["bootstrap_token_required"])

    def test_settings_can_enable_sign_in_before_the_first_user(self) -> None:
        self.config.web_auth = WebAuthConfig()
        response = self.client.put("/api/auth/settings", json={"enabled": True})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.config.web_auth.enabled)
        self.assertEqual(self.config.web_auth.users, [])
        self.assertEqual(len(self.config.web_auth.session_key), 64)

    def test_can_delete_last_admin_after_sign_in_is_disabled(self) -> None:
        self.config.web_auth.enabled = False
        self.config.web_auth.users = [self.admin]
        response = self.client.delete("/api/auth/users/alex")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.config.web_auth.users, [])
        self.assertFalse(self.config.web_auth.enabled)

    def test_can_demote_last_admin_after_sign_in_is_disabled(self) -> None:
        self.config.web_auth.enabled = False
        self.config.web_auth.users = [self.admin]
        response = self.client.patch("/api/auth/users/alex", json={"role": "viewer"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.config.web_auth.users[0].role, "viewer")
        self.assertFalse(self.config.web_auth.enabled)

    def test_cannot_demote_last_admin_while_sign_in_is_required(self) -> None:
        self._sign_in()
        self.config.web_auth.users = [self.admin]
        response = self.client.patch("/api/auth/users/alex", json={"role": "viewer"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.config.web_auth.users[0].role, "admin")

    def test_deleting_last_admin_turns_sign_in_off(self) -> None:
        self._sign_in()
        self.config.web_auth.users = [self.admin]
        response = self.client.delete("/api/auth/users/alex")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.config.web_auth.enabled)
        self.assertEqual(self.config.web_auth.users, [])
        cookie = response.headers.get("set-cookie") or ""
        self.assertIn(SESSION_COOKIE_NAME, cookie)

    def test_cannot_delete_own_account_while_another_admin_exists(self) -> None:
        other = make_user("root", role="admin", password="other-admin")
        self.config.web_auth.users = [self.admin, other, self.viewer]
        self._sign_in(self.admin)
        response = self.client.delete("/api/auth/users/alex")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(self.config.web_auth.users), 3)

    def test_password_can_be_changed_while_sign_in_is_on(self) -> None:
        self._sign_in()
        response = self.client.put("/api/auth/users/pat/password", json={"password": "new-viewer-pass"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(authenticate_password("pat", "new-viewer-pass", self.config.web_auth))
        self.assertIsNone(authenticate_password("pat", "viewer-pass", self.config.web_auth))
        self.assertEqual(self.config.web_auth.users[1].session_epoch, 1)

    def test_password_change_rejects_older_session_cookie(self) -> None:
        self._sign_in(self.admin)
        self.assertIsNotNone(authenticate_session(
            f"{SESSION_COOKIE_NAME}={encode_session('pat', self.config.web_auth.session_key, session_epoch=0)}",
            self.config.web_auth,
        ))
        response = self.client.put("/api/auth/users/pat/password", json={"password": "rotated-secret"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(authenticate_session(
            f"{SESSION_COOKIE_NAME}={encode_session('pat', self.config.web_auth.session_key, session_epoch=0)}",
            self.config.web_auth,
        ))

    def test_password_can_be_changed_while_sign_in_is_off(self) -> None:
        self.config.web_auth.enabled = False
        response = self.client.put("/api/auth/users/alex/password", json={"password": "brand-new-secret"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(authenticate_password("alex", "brand-new-secret", self.config.web_auth))

    def test_public_bootstrap_requires_the_server_setup_token(self) -> None:
        self.config.web_auth = WebAuthConfig()
        with patch("survng.app.auth_routes.ip_is_loopback_peer", return_value=False):
            denied = self.client.post("/api/auth/bootstrap", json={
                "username": "rootadmin",
                "password": "bootstrap-secret",
            })
            self.assertEqual(denied.status_code, 403)
            token = load_or_create_bootstrap_token(self.config)
            allowed = self.client.post("/api/auth/bootstrap", json={
                "username": "rootadmin",
                "password": "bootstrap-secret",
                "bootstrap_token": token,
            })
        self.assertEqual(allowed.status_code, 201)
        self.assertEqual(self.config.web_auth.users[0].username, "rootadmin")

    def test_lan_bootstrap_requires_the_server_setup_token(self) -> None:
        self.config.web_auth = WebAuthConfig()
        with patch("survng.app.auth_routes._client_ip", return_value="10.0.0.55"):
            denied = self.client.post("/api/auth/bootstrap", json={
                "username": "rootadmin",
                "password": "bootstrap-secret",
            })
            self.assertEqual(denied.status_code, 403)
            token = load_or_create_bootstrap_token(self.config)
            allowed = self.client.post("/api/auth/bootstrap", json={
                "username": "rootadmin",
                "password": "bootstrap-secret",
                "bootstrap_token": token,
            })
        self.assertEqual(allowed.status_code, 201)
        self.assertEqual(self.config.web_auth.users[0].username, "rootadmin")


class SessionPrincipalTest(unittest.TestCase):
    def test_cookie_authenticates_configured_user(self) -> None:
        user = make_user()
        auth = WebAuthConfig(enabled=True, session_key="a" * 64, users=[user])
        token = encode_session(user.id, auth.session_key)
        principal = authenticate_session(f"survng_session={token}", auth)
        self.assertIsNotNone(principal)
        self.assertEqual(principal.username, "alex")
        self.assertTrue(principal.permits("admin"))

    def test_password_lookup_is_case_insensitive(self) -> None:
        user = make_user("Alex")
        auth = WebAuthConfig(users=[user])
        matched = authenticate_password("alex", "correct-horse", auth)
        self.assertEqual(matched.id, "Alex")


class LoginThrottleMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        auth_routes._LOGIN_FAILURES.clear()
        auth_routes._login_failure_last_sweep = 0.0
        self.addCleanup(auth_routes._LOGIN_FAILURES.clear)

    def _sweep_at(self, offset: float) -> None:
        with auth_routes._LOGIN_FAILURE_LOCK:
            auth_routes._sweep_login_failures(time.monotonic() + offset)

    def test_checking_an_unknown_identity_retains_no_entry(self) -> None:
        self.assertFalse(auth_routes._login_blocked("10.0.0.1:alex", "10.0.0.1"))
        self.assertEqual(auth_routes._LOGIN_FAILURES, {})

    def test_successful_sign_in_forgets_the_user_entry(self) -> None:
        auth_routes._record_login_failure("10.0.0.2:alex", "10.0.0.2")
        auth_routes._clear_login_failures("10.0.0.2:alex")
        self.assertNotIn("10.0.0.2:alex", auth_routes._LOGIN_FAILURES)

    def test_failures_expire_for_identities_that_never_return(self) -> None:
        auth_routes._record_login_failure("10.0.0.3:alex", "10.0.0.3")
        self.assertTrue(auth_routes._LOGIN_FAILURES)
        self._sweep_at(
            auth_routes._LOGIN_WINDOW_SECONDS + auth_routes._LOGIN_FAILURE_SWEEP_SECONDS + 1
        )
        self.assertEqual(auth_routes._LOGIN_FAILURES, {})

    def test_flood_of_distinct_identities_stays_capped(self) -> None:
        for index in range(auth_routes._LOGIN_FAILURE_MAX_KEYS + 500):
            ip = f"10.0.{index // 256 % 256}.{index % 256}"
            auth_routes._record_login_failure(f"{ip}:user{index}", ip)
        self._sweep_at(auth_routes._LOGIN_FAILURE_SWEEP_SECONDS + 1)
        self.assertLessEqual(
            len(auth_routes._LOGIN_FAILURES),
            auth_routes._LOGIN_FAILURE_MAX_KEYS,
        )

    def test_repeated_failures_still_block_the_user(self) -> None:
        for _ in range(auth_routes._LOGIN_MAX_FAILURES):
            auth_routes._record_login_failure("10.0.0.4:alex", "10.0.0.4")
        self.assertTrue(auth_routes._login_blocked("10.0.0.4:alex", "10.0.0.4"))

    def test_repeated_failures_still_block_the_address(self) -> None:
        for index in range(auth_routes._LOGIN_IP_MAX_FAILURES):
            auth_routes._record_login_failure(f"10.0.0.5:user{index}", "10.0.0.5")
        self.assertTrue(auth_routes._login_blocked("10.0.0.5:fresh", "10.0.0.5"))
