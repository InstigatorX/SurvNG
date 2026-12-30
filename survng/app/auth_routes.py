"""Browser sign-in and local user administration."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import AppConfig, WebRole, WebUserConfig
from .proxy import ip_is_loopback_peer
from .security import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    authenticate_password,
    authenticate_session,
    csrf_cookie_value,
    encode_session,
    hash_password,
    issue_csrf_token,
    public_user_payload,
    register_web_session,
    revoke_web_session,
    revoke_web_sessions_for_user,
    session_cookie_value,
    session_times,
    session_ttl_seconds,
    web_session_revocation,
)

USERNAME_PATTERN = r"^[A-Za-z][A-Za-z0-9._-]{2,63}$"
_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILURES = 8
_LOGIN_IP_MAX_FAILURES = 20
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_FAILURE_LOCK = threading.Lock()
_LOGIN_FAILURE_SWEEP_SECONDS = 60.0
_LOGIN_FAILURE_MAX_KEYS = 8192
_login_failure_last_sweep = 0.0
_BOOTSTRAP_TOKEN_NAME = "bootstrap.token"
# Sent on a response that ends the requesting browser's own session. Pinned
# interface images may be kept by the browser without asking again (see
# image_cache.IMMUTABLE_IMAGE); this drops them, with every other HTTP-cached
# response for the origin, so they cannot be shown after sign-out. Only the
# cache: cookies and storage belong to the whole origin, not to the base path,
# and logout already removes its own cookies. Browsers act on it in a secure
# context only (HTTPS or localhost).
CLEAR_SITE_DATA_HEADER = "Clear-Site-Data"
CLEAR_BROWSER_CACHE = '"cache"'
LOGGER = logging.getLogger(__name__)


class AuthCredentials(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=USERNAME_PATTERN)
    password: str = Field(min_length=8, max_length=1024)
    display_name: str = Field(default="", max_length=128)
    bootstrap_token: str = Field(default="", max_length=128)


class UserCreateRequest(AuthCredentials):
    role: WebRole = "viewer"


class UserUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    role: WebRole | None = None


class PasswordChangeRequest(BaseModel):
    password: str = Field(min_length=8, max_length=1024)


class WebAuthSettingsRequest(BaseModel):
    enabled: bool


@dataclass(frozen=True, slots=True)
class AuthRouteDependencies:
    get_config: Callable[[], AppConfig]
    apply_config: Callable[..., tuple[AppConfig, dict[str, object]]]
    lock: threading.RLock


def _client_ip(request: Request) -> str:
    if request.client is not None and request.client.host:
        return request.client.host
    return ""


def _client_key(request: Request, username: str) -> str:
    return f"{_client_ip(request) or 'unknown'}:{username.strip().casefold()}"


def _ip_failure_key(ip: str) -> str:
    return f"{ip or 'unknown'}:"


def _live_login_stamps(key: str, now: float) -> list[float]:
    """Return the unexpired failures for ``key``, forgetting spent entries.

    Callers must hold ``_LOGIN_FAILURE_LOCK``. Keys are dropped once their
    failures age out so that tracking an attempt does not permanently reserve a
    dictionary slot for the attempted address and username.
    """
    stamps = [
        stamp
        for stamp in _LOGIN_FAILURES.get(key, [])
        if now - stamp < _LOGIN_WINDOW_SECONDS
    ]
    if stamps:
        _LOGIN_FAILURES[key] = stamps
    else:
        _LOGIN_FAILURES.pop(key, None)
    return stamps


def _sweep_login_failures(now: float) -> None:
    """Discard throttle entries that can no longer block a sign-in.

    Callers must hold ``_LOGIN_FAILURE_LOCK``. Per-key expiry only runs when the
    same address and username are seen again, so a caller rotating either one
    would otherwise retain an entry per identity for the process lifetime.
    """
    global _login_failure_last_sweep
    if now - _login_failure_last_sweep < _LOGIN_FAILURE_SWEEP_SECONDS:
        return
    _login_failure_last_sweep = now
    cutoff = now - _LOGIN_WINDOW_SECONDS
    for key in [
        key
        for key, stamps in _LOGIN_FAILURES.items()
        if not any(stamp > cutoff for stamp in stamps)
    ]:
        del _LOGIN_FAILURES[key]
    if len(_LOGIN_FAILURES) <= _LOGIN_FAILURE_MAX_KEYS:
        return
    # A flood of distinct addresses can outrun expiry inside a single window.
    # Evicting least-recent activity first keeps the entries most likely to be
    # actively throttling, in exchange for forgetting long-idle offenders.
    ranked = sorted(
        _LOGIN_FAILURES,
        key=lambda key: max(_LOGIN_FAILURES[key], default=cutoff),
    )
    for key in ranked[: len(_LOGIN_FAILURES) - _LOGIN_FAILURE_MAX_KEYS]:
        del _LOGIN_FAILURES[key]


def _login_blocked(key: str, ip: str) -> bool:
    now = time.monotonic()
    with _LOGIN_FAILURE_LOCK:
        _sweep_login_failures(now)
        user_stamps = _live_login_stamps(key, now)
        ip_stamps = _live_login_stamps(_ip_failure_key(ip), now)
        return len(user_stamps) >= _LOGIN_MAX_FAILURES or len(ip_stamps) >= _LOGIN_IP_MAX_FAILURES


def _record_login_failure(key: str, ip: str) -> None:
    now = time.monotonic()
    with _LOGIN_FAILURE_LOCK:
        _sweep_login_failures(now)
        for failure_key in (key, _ip_failure_key(ip)):
            stamps = _live_login_stamps(failure_key, now)
            stamps.append(now)
            _LOGIN_FAILURES[failure_key] = stamps


def _clear_login_failures(key: str) -> None:
    with _LOGIN_FAILURE_LOCK:
        _LOGIN_FAILURES.pop(key, None)


def _request_is_secure(request: Request) -> bool:
    return str(request.scope.get("scheme") or request.url.scheme).lower() in {"https", "wss"}


def _cookie_path(config: AppConfig) -> str:
    return config.base_path or "/"


def _attach_session_cookie(
    response: Response,
    request: Request,
    token: str,
    *,
    ttl_seconds: int,
    config: AppConfig,
) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_request_is_secure(request),
        path=_cookie_path(config),
    )


def _attach_csrf_cookie(
    response: Response,
    request: Request,
    token: str,
    *,
    ttl_seconds: int,
    config: AppConfig,
) -> None:
    # Readable by the SPA so it can mirror the value into X-SurvNG-CSRF.
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=False,
        samesite="lax",
        secure=_request_is_secure(request),
        path=_cookie_path(config),
    )


def _clear_session_cookie(response: Response, request: Request, config: AppConfig) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path=_cookie_path(config),
        httponly=True,
        samesite="lax",
        secure=_request_is_secure(request),
    )


def _clear_csrf_cookie(response: Response, request: Request, config: AppConfig) -> None:
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        path=_cookie_path(config),
        httponly=False,
        samesite="lax",
        secure=_request_is_secure(request),
    )


def _issue_csrf_for_response(
    response: Response,
    request: Request,
    *,
    ttl_seconds: int,
    config: AppConfig,
    existing: str = "",
) -> str:
    token = existing.strip() or issue_csrf_token()
    _attach_csrf_cookie(
        response, request, token, ttl_seconds=ttl_seconds, config=config
    )
    return token


def _ensure_session_key(config: AppConfig) -> AppConfig:
    if config.web_auth.session_key and config.web_auth.session_key != "__SURVNG_SECRET_SET__":
        return config
    next_config = config.model_copy(deep=True)
    next_config.web_auth.session_key = secrets.token_hex(32)
    return next_config


def bootstrap_token_path(config: AppConfig) -> Path:
    return Path(config.storage_dir) / _BOOTSTRAP_TOKEN_NAME


def load_or_create_bootstrap_token(config: AppConfig) -> str:
    path = bootstrap_token_path(config)
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{token}\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    LOGGER.warning("SurvNG first-admin setup token written to %s", path)
    return token


def clear_bootstrap_token(config: AppConfig) -> None:
    bootstrap_token_path(config).unlink(missing_ok=True)


def _bootstrap_token_matches(config: AppConfig, provided: str) -> bool:
    stored = load_or_create_bootstrap_token(config)
    provided_token = provided.strip()
    if not stored or not provided_token:
        return False
    digest = hashlib.sha256(stored.encode("utf-8")).digest()
    candidate = hashlib.sha256(provided_token.encode("utf-8")).digest()
    return hmac.compare_digest(digest, candidate)


def prepare_bootstrap_token(config: AppConfig) -> None:
    if config.web_auth.users or not config.web_auth.enabled:
        clear_bootstrap_token(config)
        return
    load_or_create_bootstrap_token(config)


def _new_user_id(existing: list[WebUserConfig], username: str) -> str:
    base = username.strip().casefold()
    used = {user.id for user in existing}
    if base not in used:
        return base
    index = 2
    while f"{base}-{index}" in used:
        index += 1
    return f"{base}-{index}"


def _admin_count(users: list[WebUserConfig], *, excluding: str = "") -> int:
    return sum(1 for user in users if user.role == "admin" and user.id != excluding)


def session_payload(
    config: AppConfig,
    user: WebUserConfig | None,
    *,
    client_ip: str = "",
    csrf_token: str = "",
) -> dict[str, Any]:
    bootstrap_required = bool(config.web_auth.enabled) and not config.web_auth.users
    payload: dict[str, Any] = {
        "enabled": config.web_auth.enabled,
        "bootstrap_required": bootstrap_required,
        "bootstrap_token_required": bootstrap_required and not ip_is_loopback_peer(client_ip),
        "user": public_user_payload(user) if user is not None else None,
    }
    if csrf_token:
        payload["csrf_token"] = csrf_token
    return payload


def create_auth_router(deps: AuthRouteDependencies) -> APIRouter:
    router = APIRouter()

    def current_user(request: Request) -> WebUserConfig | None:
        principal = request.scope.get("survng_principal")
        if principal is None or getattr(principal, "kind", None) != "user":
            return None
        return next(
            (user for user in deps.get_config().web_auth.users if user.id == principal.token_id),
            None,
        )

    def require_admin(request: Request) -> WebUserConfig | None:
        config = deps.get_config()
        principal = request.scope.get("survng_principal")
        if not config.web_auth.enabled and not config.api_auth.enabled:
            if principal is not None and getattr(principal, "kind", None) == "user":
                return next(
                    (user for user in config.web_auth.users if user.id == principal.token_id),
                    None,
                )
            return None
        if principal is None:
            raise HTTPException(status_code=401, detail="sign-in required")
        if not principal.permits("admin"):
            raise HTTPException(status_code=403, detail="administrator access required")
        if getattr(principal, "kind", None) == "user":
            return next(
                (user for user in config.web_auth.users if user.id == principal.token_id),
                None,
            )
        return None

    def _persist_revocation(digest: str, expires: int) -> None:
        # Apply/persist before acknowledging logout. A failed save must not claim success.
        with deps.lock:
            current = deps.get_config()
            if digest in current.web_auth.revoked_sessions:
                return
            next_config = current.model_copy(deep=True)
            now = int(time.time())
            next_config.web_auth.revoked_sessions = {
                key: expiry for key, expiry in current.web_auth.revoked_sessions.items() if expiry > now
            }
            next_config.web_auth.revoked_sessions[digest] = expires
            deps.apply_config(next_config, assign_ids=False)

    @router.get("/api/auth/session")
    def get_session(request: Request) -> JSONResponse:
        config = deps.get_config()
        user = current_user(request)
        csrf = ""
        if user is not None:
            csrf = csrf_cookie_value(request.headers.get("cookie", "")) or issue_csrf_token()
        response = JSONResponse(
            session_payload(
                config, user, client_ip=_client_ip(request), csrf_token=csrf
            )
        )
        if user is not None:
            _issue_csrf_for_response(
                response,
                request,
                ttl_seconds=session_ttl_seconds(config.web_auth.session_days),
                config=config,
                existing=csrf,
            )
        elif config.web_auth.enabled and session_cookie_value(request.headers.get("cookie", "")):
            # This browser still sends a session cookie that no longer signs
            # it in: the session was ended from another browser, the user was
            # removed, or a password change signed it out. The app reads the
            # session on every load and after every 401, so this is where that
            # browser learns it is signed out. Drop the stale cookies and the
            # pictures it may still hold, once.
            _clear_session_cookie(response, request, config)
            _clear_csrf_cookie(response, request, config)
            response.headers[CLEAR_SITE_DATA_HEADER] = CLEAR_BROWSER_CACHE
        return response

    @router.post("/api/auth/login")
    def login(request: Request, body: AuthCredentials) -> JSONResponse:
        config = deps.get_config()
        if not config.web_auth.enabled:
            raise HTTPException(status_code=404, detail="sign-in is not enabled")
        ip = _client_ip(request)
        key = _client_key(request, body.username)
        if _login_blocked(key, ip):
            raise HTTPException(status_code=429, detail="too many failed sign-in attempts; try again later")
        user = authenticate_password(body.username, body.password, config.web_auth)
        if user is None:
            _record_login_failure(key, ip)
            raise HTTPException(status_code=401, detail="invalid username or password")
        _clear_login_failures(key)
        ttl = session_ttl_seconds(config.web_auth.session_days)
        token = encode_session(
            user.id,
            config.web_auth.session_key,
            ttl_seconds=ttl,
            session_epoch=user.session_epoch,
        )
        issued, expires = session_times(token) or (int(time.time()), int(time.time()) + ttl)
        register_web_session(token, user.id, issued, expires, ip)
        csrf = issue_csrf_token()
        response = JSONResponse(
            session_payload(config, user, client_ip=ip, csrf_token=csrf)
        )
        _attach_session_cookie(response, request, token, ttl_seconds=ttl, config=config)
        _attach_csrf_cookie(response, request, csrf, ttl_seconds=ttl, config=config)
        return response

    @router.post("/api/auth/logout")
    def logout(request: Request) -> JSONResponse:
        token = session_cookie_value(request.headers.get("cookie", ""))
        with deps.lock:
            config = deps.get_config()
            principal = authenticate_session(
                request.headers.get("cookie", ""),
                config.web_auth.model_copy(update={"enabled": True}),
            )
            times = session_times(token) if principal is not None else None
            if times is not None:
                digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
                _persist_revocation(digest, times[1])
                revoke_web_session(digest)
        response = JSONResponse({"ok": True})
        cleared = deps.get_config()
        _clear_session_cookie(response, request, cleared)
        _clear_csrf_cookie(response, request, cleared)
        response.headers[CLEAR_SITE_DATA_HEADER] = CLEAR_BROWSER_CACHE
        return response

    @router.post("/api/auth/bootstrap", status_code=201)
    def bootstrap(request: Request, body: AuthCredentials) -> JSONResponse:
        client_ip = _client_ip(request)
        with deps.lock:
            current = deps.get_config()
            if current.web_auth.users:
                raise HTTPException(status_code=409, detail="an administrator already exists")
            if not ip_is_loopback_peer(client_ip) and not _bootstrap_token_matches(
                current, body.bootstrap_token
            ):
                raise HTTPException(
                    status_code=403,
                    detail="a setup token from this server is required to create the first administrator",
                )
            next_config = _ensure_session_key(current.model_copy(deep=True))
            next_config.web_auth.users.append(WebUserConfig(
                id=_new_user_id([], body.username),
                username=body.username,
                display_name=body.display_name.strip() or body.username,
                role="admin",
                password_hash=hash_password(body.password),
            ))
            next_config.web_auth.enabled = True
            effective, result = deps.apply_config(next_config, assign_ids=False)
            clear_bootstrap_token(effective)
        user = effective.web_auth.users[0]
        ttl = session_ttl_seconds(effective.web_auth.session_days)
        token = encode_session(
            user.id,
            effective.web_auth.session_key,
            ttl_seconds=ttl,
            session_epoch=user.session_epoch,
        )
        issued, expires = session_times(token) or (int(time.time()), int(time.time()) + ttl)
        register_web_session(token, user.id, issued, expires, client_ip)
        csrf = issue_csrf_token()
        payload = session_payload(effective, user, client_ip=client_ip, csrf_token=csrf)
        payload.update(result)
        response = JSONResponse(payload, status_code=201)
        _attach_session_cookie(response, request, token, ttl_seconds=ttl, config=effective)
        _attach_csrf_cookie(response, request, csrf, ttl_seconds=ttl, config=effective)
        return response

    @router.get("/api/auth/users")
    def list_users(request: Request) -> dict[str, Any]:
        require_admin(request)
        auth = deps.get_config().web_auth
        return {
            "enabled": auth.enabled,
            "users": [public_user_payload(user) for user in auth.users],
        }

    @router.get("/api/auth/sessions")
    def list_sessions(request: Request) -> dict[str, Any]:
        require_admin(request)
        from .security import list_web_sessions

        return {"sessions": list_web_sessions()}

    @router.delete("/api/auth/sessions/{session_id}")
    def terminate_session(request: Request, response: Response, session_id: str) -> dict[str, bool]:
        require_admin(request)
        if len(session_id) != 16 or any(character not in "0123456789abcdef" for character in session_id):
            raise HTTPException(status_code=400, detail="invalid session id")
        revocation = web_session_revocation(session_id)
        if revocation is None:
            raise HTTPException(status_code=404, detail="session not found")
        _persist_revocation(*revocation)
        revoke_web_session(session_id)
        own = session_cookie_value(request.headers.get("cookie", ""))
        if own and hashlib.sha256(own.encode("utf-8")).hexdigest() == revocation[0]:
            # Ending this browser's own session signs it out.
            response.headers[CLEAR_SITE_DATA_HEADER] = CLEAR_BROWSER_CACHE
        return {"ok": True}

    @router.put("/api/auth/settings")
    def put_settings(request: Request, body: WebAuthSettingsRequest) -> dict[str, Any]:
        require_admin(request)
        with deps.lock:
            current = deps.get_config()
            next_config = _ensure_session_key(current.model_copy(deep=True))
            next_config.web_auth.enabled = body.enabled
            try:
                effective, result = deps.apply_config(next_config, assign_ids=False)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            prepare_bootstrap_token(effective)
        return {
            "ok": True,
            "enabled": effective.web_auth.enabled,
            "users": [public_user_payload(user) for user in effective.web_auth.users],
            **result,
        }

    @router.post("/api/auth/users", status_code=201)
    def create_user(request: Request, body: UserCreateRequest) -> dict[str, Any]:
        require_admin(request)
        with deps.lock:
            current = deps.get_config()
            if find_username(current, body.username) is not None:
                raise HTTPException(status_code=409, detail="username already exists")
            next_config = _ensure_session_key(current.model_copy(deep=True))
            user = WebUserConfig(
                id=_new_user_id(next_config.web_auth.users, body.username),
                username=body.username,
                display_name=body.display_name.strip() or body.username,
                role=body.role,
                password_hash=hash_password(body.password),
            )
            next_config.web_auth.users.append(user)
            effective, result = deps.apply_config(next_config, assign_ids=False)
            if effective.web_auth.users:
                clear_bootstrap_token(effective)
        created = next(item for item in effective.web_auth.users if item.id == user.id)
        return {"user": public_user_payload(created), **result}

    @router.patch("/api/auth/users/{user_id}")
    def update_user(request: Request, user_id: str, body: UserUpdateRequest) -> dict[str, Any]:
        require_admin(request)
        with deps.lock:
            current = deps.get_config()
            next_config = current.model_copy(deep=True)
            user = next((item for item in next_config.web_auth.users if item.id == user_id), None)
            if user is None:
                raise HTTPException(status_code=404, detail="user not found")
            last_admin = (
                body.role == "viewer"
                and user.role == "admin"
                and _admin_count(next_config.web_auth.users, excluding=user.id) < 1
            )
            if last_admin and next_config.web_auth.enabled:
                raise HTTPException(
                    status_code=409,
                    detail="turn off sign-in before demoting the last administrator",
                )
            if body.display_name is not None:
                user.display_name = body.display_name.strip() or user.username
            if body.role is not None:
                user.role = body.role
            effective, result = deps.apply_config(next_config, assign_ids=False)
        updated = next(item for item in effective.web_auth.users if item.id == user_id)
        return {"user": public_user_payload(updated), **result}

    @router.put("/api/auth/users/{user_id}/password")
    def change_password(request: Request, user_id: str, body: PasswordChangeRequest) -> JSONResponse:
        actor = require_admin(request)
        with deps.lock:
            current = deps.get_config()
            next_config = current.model_copy(deep=True)
            user = next((item for item in next_config.web_auth.users if item.id == user_id), None)
            if user is None:
                raise HTTPException(status_code=404, detail="user not found")
            user.password_hash = hash_password(body.password)
            user.session_epoch += 1
            revoke_web_sessions_for_user(user.id)
            effective, result = deps.apply_config(next_config, assign_ids=False)
        updated = next(item for item in effective.web_auth.users if item.id == user_id)
        payload: dict[str, Any] = {"ok": True, "id": user_id, **result}
        response = JSONResponse(payload)
        if actor is not None and actor.id == user_id:
            ttl = session_ttl_seconds(effective.web_auth.session_days)
            token = encode_session(
                updated.id,
                effective.web_auth.session_key,
                ttl_seconds=ttl,
                session_epoch=updated.session_epoch,
            )
            issued, expires = session_times(token) or (int(time.time()), int(time.time()) + ttl)
            register_web_session(token, updated.id, issued, expires, _client_ip(request))
            csrf = issue_csrf_token()
            payload["csrf_token"] = csrf
            response = JSONResponse(payload)
            _attach_session_cookie(response, request, token, ttl_seconds=ttl, config=effective)
            _attach_csrf_cookie(response, request, csrf, ttl_seconds=ttl, config=effective)
        return response

    @router.delete("/api/auth/users/{user_id}")
    def delete_user(request: Request, user_id: str) -> JSONResponse:
        actor = require_admin(request)
        with deps.lock:
            current = deps.get_config()
            user = next((item for item in current.web_auth.users if item.id == user_id), None)
            if user is None:
                raise HTTPException(status_code=404, detail="user not found")
            remaining_admins = _admin_count(current.web_auth.users, excluding=user.id)
            deleting_self = actor is not None and actor.id == user_id
            if deleting_self and remaining_admins >= 1 and current.web_auth.enabled:
                raise HTTPException(status_code=409, detail="you cannot delete your own account")
            next_config = current.model_copy(deep=True)
            next_config.web_auth.users = [item for item in next_config.web_auth.users if item.id != user_id]
            revoke_web_sessions_for_user(user_id)
            if remaining_admins < 1:
                next_config.web_auth.enabled = False
            effective, result = deps.apply_config(next_config, assign_ids=False)
        payload = {
            "ok": True,
            "id": user_id,
            "enabled": effective.web_auth.enabled,
            "users": [public_user_payload(item) for item in effective.web_auth.users],
            **result,
        }
        response = JSONResponse(payload)
        if deleting_self:
            _clear_session_cookie(response, request, effective)
            response.headers[CLEAR_SITE_DATA_HEADER] = CLEAR_BROWSER_CACHE
        return response

    return router


def find_username(config: AppConfig, username: str) -> WebUserConfig | None:
    wanted = username.strip().casefold()
    return next((user for user in config.web_auth.users if user.username.casefold() == wanted), None)
