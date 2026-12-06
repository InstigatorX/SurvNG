from __future__ import annotations

import json
import logging
import asyncio
import inspect
import os
import signal
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware, GZipResponder, IdentityResponder
from .static_assets import InterfaceStaticFiles

from .weather import create_weather_router
from .config import (
    AppConfig,
    load_config,
    normalize_config,
    save_config,
)
from .config_application import (
    TargetedConfigApplication,
    manager_owned_config,
)
from .property_routes import PropertyRouteDependencies, create_property_router
from .config_routes import (
    ConfigRouteDependencies,
    create_config_router,
)
from .appearance_routes import AppearanceRouteDependencies, create_appearance_router
from .auth_routes import AuthRouteDependencies, create_auth_router, prepare_bootstrap_token
from .camera_api_routes import (
    CameraApiDependencies,
    create_camera_api_router,
)
from .detection_routes import (
    DetectionRouteDependencies,
    create_detection_router,
)
from .frontend_routes import FrontendRouteDependencies, create_frontend_router
from .help_docs import HelpRouteDependencies, create_help_router
from .onvif_inspector_routes import create_onvif_inspector_router
from .manager import AppManager, validate_manager_configuration
from .media_sessions import MediaSessionManager
from .homekit_routes import HomeKitRouteDependencies, create_homekit_router
from .manager_access import ManagerAccessCoordinator
from .config_changes import ConfigChangeActorMiddleware, ConfigChangeLog
from .manager_reload import (
    ManagerGenerationLifecycle,
    ManagerReloadBusy,
    ManagerReloadHooks,
    ManagerReloadRestartPending,
)
from . import process_exit
from .local_observability import LocalObservabilityServer, build_runtime_status
from .perf_samples import SlowSiteTable, TimedLock
from .media_exports import MediaExportManager
from .model_evaluation import ModelEvaluationRunner
from .incident_queries import (
    IncidentQueryDependencies,
    IncidentQueryService,
    create_incident_query_router,
)
from .intelligence_routes import (
    IntelligenceDependencies,
    create_intelligence_router,
)
from .mcp_routes import McpDependencies, create_mcp_router
from .recording_media_runtime import (
    RecordingMediaDependencies,
    RecordingMediaRuntime,
)
from .recording_routes import (
    RecordingRouteDependencies,
    _recording_playback_window,
    _validate_recording_range,
    create_recording_router,
)
from .semantic_routes import (
    SemanticRouteDependencies,
    create_semantic_router,
)
from .operations_routes import OperationsRouteDependencies, create_operations_router
from .support_bundle import SupportBundleDependencies, create_support_bundle_router
from .product_update import ProductUpdateService
from .system_telemetry import (
    SystemTelemetryDependencies,
    SystemTelemetryService,
    create_system_telemetry_router,
)
from .motion_pipeline import build_builtin_motion_registry
from .system_routes import SystemRouteDependencies, create_system_router
from .tls_routes import TlsRouteDependencies, create_tls_router
from .speech_routes import SpeechRouteDependencies, create_speech_router
from .face_capture.routes import FaceCaptureRouteDependencies, create_face_capture_router
from .object_classes.routes import ObjectClassRouteDependencies, create_object_class_router
from .training_routes import TrainingRouteDependencies, create_training_router
from .proxy import apply_trusted_proxy_headers, request_is_secure, scope_header
from .security import (
    authenticate_api_token,
    authenticate_session,
    csrf_request_valid,
    session_cookie_value,
    session_mutation_requires_csrf,
    touch_web_session,
    is_public_api_path,
    redact_secret_text,
    required_api_scope,
)
from .storage_maintenance import StorageMaintenanceRunner

config = load_config()
# One builtin stage registry for the process. Catalog and camera workers
# share it so a manager generation cannot publish a different stage set.
MOTION_PIPELINE_REGISTRY = build_builtin_motion_registry()
LOGGER = logging.getLogger(__name__)
LOG_LINES: deque[dict] = deque(maxlen=1000)
FACE_OBSERVATIONS_SYNCED = False
FACE_OBSERVATIONS_SYNC_LOCK = threading.Lock()
FACE_OBSERVATIONS_SYNC_THREAD_LOCK = threading.Lock()
FACE_OBSERVATIONS_SYNC_THREAD: threading.Thread | None = None
MANAGER_RELOAD_LOCK = threading.RLock()
# Timed so the observability snapshot reports shared-writer wait/hold, and
# which write statement's transaction held it for more than a second.
MAIN_DATABASE_WRITE_LOCK = TimedLock(
    threading.RLock(),
    slow_holds=SlowSiteTable("main database write lock hold", 1000.0),
)
MANAGER_ACCESS = ManagerAccessCoordinator()
MEDIA_SESSIONS = MediaSessionManager()
APPLICATION_STOPPING = threading.Event()
CONFIG_PROBE_LIMITER = threading.BoundedSemaphore(2)
AUDIT_AI_LIMITER = threading.BoundedSemaphore(1)
ASSISTANT_LIMITER = threading.BoundedSemaphore(2)
MCP_CALL_LIMITER = threading.BoundedSemaphore(2)
AI_ACTIVITY_LOCK = threading.Lock()
AI_ACTIVITY_CONDITION = threading.Condition(AI_ACTIVITY_LOCK)
AI_ACTIVE_OPERATIONS: dict[str, int] = {}
AI_SHUTDOWN_DRAIN_SECONDS = 30.0
MANAGER_ACCESS_DRAIN_SECONDS = 15.0
FACE_OBSERVATION_SYNC_STOP_SECONDS = 5.0
SYSTEM_TELEMETRY = SystemTelemetryService()
PROCESS_INSTANCE_ID = SYSTEM_TELEMETRY.process_instance_id
INCIDENT_QUERIES = IncidentQueryService()
STORAGE_MAINTENANCE = StorageMaintenanceRunner()


def get_manager() -> AppManager:
    current = globals().get("manager")
    if current is not None:
        return current
    created = AppManager(
        config,
        database_write_lock=MAIN_DATABASE_WRITE_LOCK,
        media_sessions=MEDIA_SESSIONS,
        motion_pipeline_registry=MOTION_PIPELINE_REGISTRY,
    )
    globals()["manager"] = created
    return created


def __getattr__(name: str):
    if name == "manager":
        return get_manager()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


PRODUCT_UPDATE = ProductUpdateService(
    request_server_restart=lambda: _request_server_restart(),
    restart_unavailable_reason=lambda: _server_restart_unavailable_reason(),
    active_storage_tasks=lambda: _active_storage_tasks(get_manager()),
    homekit_node_path=lambda: config.homekit.node_path,
)
MODEL_EVALUATION = ModelEvaluationRunner(get_manager, lambda: config)
SERVER_RESTART_LOCK = threading.Lock()
SERVER_RESTART_SCHEDULED = False
# Set by lifespan while the application runs: releases ONVIF PullPoint
# subscriptions before Uvicorn drains connections, as ExecStop's SIGUSR1 does,
# so an in-app restart frees camera subscription slots just as early.
EARLY_SHUTDOWN_HOOK: Callable[[], None] | None = None


def _begin_ai_operation(kind: str) -> None:
    with AI_ACTIVITY_CONDITION:
        AI_ACTIVE_OPERATIONS[kind] = AI_ACTIVE_OPERATIONS.get(kind, 0) + 1


def _end_ai_operation(kind: str) -> None:
    with AI_ACTIVITY_CONDITION:
        remaining = AI_ACTIVE_OPERATIONS.get(kind, 0) - 1
        if remaining > 0:
            AI_ACTIVE_OPERATIONS[kind] = remaining
        else:
            AI_ACTIVE_OPERATIONS.pop(kind, None)
        AI_ACTIVITY_CONDITION.notify_all()


def _active_ai_operations() -> dict[str, int]:
    with AI_ACTIVITY_LOCK:
        return dict(AI_ACTIVE_OPERATIONS)


def _wait_for_ai_operations(timeout: float) -> dict[str, int]:
    deadline = time.monotonic() + max(0.0, timeout)
    with AI_ACTIVITY_CONDITION:
        while AI_ACTIVE_OPERATIONS:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            AI_ACTIVITY_CONDITION.wait(timeout=remaining)
        return dict(AI_ACTIVE_OPERATIONS)


class ConfiguredBasePathMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        base_path = config.base_path
        path = scope.get("path", "")
        if base_path and (path == base_path or path.startswith(f"{base_path}/")):
            scope = dict(scope)
            scope["path"] = path[len(base_path):] or "/"
            scope["raw_path"] = scope["path"].encode("utf-8")
        await self.app(scope, receive, send)


def _origin_tuple(
    value: str,
    *,
    allow_root_path: bool = False,
) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or parsed.hostname is None:
            return None
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            return None
        if parsed.path and not (allow_root_path and parsed.path == "/"):
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, parsed.hostname.lower(), port


def _trusted_request_origins(scope: dict) -> set[tuple[str, str, int]]:
    """Return allowed browser origins for the current request authority.

    SurvNG applies ``X-Forwarded-Proto`` only when the immediate peer is in
    ``proxy.trusted_proxies``, then publishes that protocol as
    ``scope['scheme']``. Untrusted clients cannot choose the scheme from
    headers. Raw Host is still not used to select the scheme.

    When explicit trusted origins are configured they are authoritative. The
    fallback uses the HTTP Host authority because it is the only public
    authority ASGI exposes for ordinary LAN DNS/mDNS and reverse-proxy access.
    This is a browser same-origin boundary, not client authentication: browsers
    prevent script from choosing Host independently of the request URL.
    """
    trusted: set[tuple[str, str, int]] = set()
    configured = {
        normalized
        for value in os.environ.get("SURVNG_TRUSTED_ORIGINS", "").split(",")
        if (
            normalized := _origin_tuple(
                value.strip(),
                allow_root_path=True,
            )
        )
    }
    if configured:
        return configured

    scheme = str(scope.get("scheme") or "").lower()
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    server = scope.get("server")
    if (
        scheme in {"http", "https"}
        and isinstance(server, (tuple, list))
        and len(server) == 2
    ):
        server_host = str(server[0] or "").strip().lower()
        try:
            server_port = int(server[1])
        except (TypeError, ValueError):
            server_port = 0
        if (
            server_host
            and server_host not in {"0.0.0.0", "::"}
            and 1 <= server_port <= 65535
        ):
            trusted.add((scheme, server_host, server_port))

    host_values = [
        value.decode("latin-1").strip()
        for name, value in scope.get("headers", [])
        if name.lower() == b"host"
    ]
    if scheme in {"http", "https"} and len(host_values) == 1:
        try:
            authority = urlsplit(f"//{host_values[0]}")
            if (
                authority.hostname is not None
                and not authority.username
                and not authority.password
                and not authority.path
                and not authority.query
                and not authority.fragment
            ):
                port = authority.port or (443 if scheme == "https" else 80)
                trusted.add((scheme, authority.hostname.lower(), port))
        except ValueError:
            pass
    return trusted


def _same_origin_request(scope: dict) -> bool:
    origin = scope_header(scope, b"origin")
    if not origin:
        return scope_header(scope, b"sec-fetch-site").lower() != "cross-site"
    normalized = _origin_tuple(origin)
    return normalized is not None and normalized in _trusted_request_origins(scope)


def _api_scope_path(scope: dict) -> str:
    path = str(scope.get("path") or "")
    base_path = config.base_path
    if base_path and (path == base_path or path.startswith(f"{base_path}/")):
        path = path[len(base_path):] or "/"
    return path


class SecurityBoundaryMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type in {"http", "websocket"}:
            scope = apply_trusted_proxy_headers(scope, config.proxy.trusted_proxies)
        api_path = _api_scope_path(scope)
        method = str(scope.get("method") or "GET")
        if scope_type == "http" and api_path == "/api/mcp":
            # Bearer tokens only. Any scope may open the endpoint; each tool
            # checks its own scope. Browser sessions are not accepted, and the
            # endpoint stays closed when API authentication is disabled.
            authorization = scope_header(scope, b"authorization")
            token_principal = (
                authenticate_api_token(authorization, config.api_auth)
                if config.api_auth.enabled
                else None
            )
            if token_principal is None:
                response = JSONResponse(
                    {"detail": "valid bearer token required"},
                    status_code=401,
                    headers={
                        "Cache-Control": "no-store",
                        "WWW-Authenticate": 'Bearer realm="SurvNG"',
                    },
                )
                await response(scope, receive, send)
                return
            scope = dict(scope)
            scope["survng_principal"] = token_principal
        elif scope_type in {"http", "websocket"} and api_path.startswith("/api/"):
            authorization = scope_header(scope, b"authorization")
            principal = None
            if config.api_auth.enabled:
                principal = authenticate_api_token(authorization, config.api_auth)
            if principal is None and config.web_auth.enabled:
                principal = authenticate_session(
                    scope_header(scope, b"cookie"),
                    config.web_auth,
                )
            if principal is not None:
                scope = dict(scope)
                scope["survng_principal"] = principal
                if getattr(principal, "kind", None) == "user":
                    touch_web_session(
                        session_cookie_value(scope_header(scope, b"cookie")),
                        str((scope.get("client") or ("",))[0] or ""),
                    )
            needs_auth = (
                (config.api_auth.enabled or config.web_auth.enabled)
                and not is_public_api_path(method, api_path)
            )
            if needs_auth:
                required_scope = required_api_scope(method, api_path)
                if principal is None or not principal.permits(required_scope):
                    if scope_type == "websocket":
                        await send({"type": "websocket.close", "code": 1008})
                    else:
                        status = 401 if principal is None else 403
                        headers = {"Cache-Control": "no-store"}
                        if status == 401:
                            headers["WWW-Authenticate"] = (
                                'Bearer realm="SurvNG"'
                                if config.api_auth.enabled and not config.web_auth.enabled
                                else 'Session realm="SurvNG"'
                            )
                        response = JSONResponse(
                            {
                                "detail": (
                                    "sign-in required"
                                    if status == 401 and config.web_auth.enabled and not authorization
                                    else "valid bearer token required"
                                    if status == 401
                                    else f"requires {required_scope} scope"
                                )
                            },
                            status_code=status,
                            headers=headers,
                        )
                        await response(scope, receive, send)
                    return
        if (
            scope_type == "http"
            and APPLICATION_STOPPING.is_set()
            and str(scope.get("method") or "GET").upper() not in {"GET", "HEAD", "OPTIONS"}
            and api_path.startswith("/api/")
            # Stopping without restarting (no managed server): the Restart
            # route answers 409 with how to restart SurvNG from its service
            # manager, instead of this generic refusal.
            and not (
                RESTART_REQUIRED.is_set()
                and api_path in {"/api/system/restart", "/api/auth/login", "/api/auth/logout"}
            )
        ):
            response = JSONResponse(
                {
                    "detail": _settings_frozen_detail()
                    if RESTART_REQUIRED.is_set()
                    else "SurvNG is shutting down; configuration changes are temporarily unavailable"
                },
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "10"},
            )
            await response(scope, receive, send)
            return
        if scope_type == "websocket" and not _same_origin_request(scope):
            await send({"type": "websocket.close", "code": 1008})
            return
        if (
            scope_type == "http"
            and api_path.startswith("/api/")
            and not _same_origin_request(scope)
        ):
            response = JSONResponse(
                {"detail": "cross-origin API requests are not allowed"},
                status_code=403,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "same-origin",
                },
            )
            await response(scope, receive, send)
            return
        if (
            scope_type == "http"
            and api_path.startswith("/api/")
            and session_mutation_requires_csrf(method, api_path)
            and getattr(scope.get("survng_principal"), "kind", None) == "user"
            and not csrf_request_valid(
                scope_header(scope, b"cookie"),
                scope_header(scope, b"x-survng-csrf"),
            )
        ):
            response = JSONResponse(
                {"detail": "CSRF token missing or invalid"},
                status_code=403,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "same-origin",
                },
            )
            await response(scope, receive, send)
            return

        async def send_with_security_headers(message: dict) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {name.lower() for name, _value in headers}
                additions = {
                    b"x-content-type-options": b"nosniff",
                    b"referrer-policy": b"same-origin",
                    b"permissions-policy": b"camera=(), microphone=(), geolocation=()",
                    b"x-frame-options": b"SAMEORIGIN",
                }
                if _api_scope_path(scope).startswith("/api/"):
                    additions[b"cache-control"] = b"no-store"
                if request_is_secure(scope):
                    additions[b"strict-transport-security"] = b"max-age=31536000; includeSubDomains"
                headers.extend(
                    (name, value)
                    for name, value in additions.items()
                    if name not in existing
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


class JsonGZipResponder(GZipResponder):
    """Apply Starlette's gzip implementation only to JSON response bodies."""

    @staticmethod
    def _is_json_content_type(headers: Headers) -> bool:
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        return media_type == "application/json" or media_type.endswith("+json")

    async def _compress(self, body: bytes, *, more_body: bool) -> bytes:
        """Support Starlette versions with either sync or async compression."""
        result = self.apply_compression(body, more_body=more_body)
        if inspect.isawaitable(result):
            return await result
        return result

    async def send_with_compression(self, message: dict) -> None:
        message_type = message["type"]
        if message_type == "http.response.start":
            self.initial_message = message
            headers = Headers(raw=self.initial_message["headers"])
            self.content_encoding_set = "content-encoding" in headers
            self.content_type_is_excluded = not self._is_json_content_type(headers)
        elif message_type == "http.response.body" and (
            self.content_encoding_set or self.content_type_is_excluded
        ):
            if not self.started:
                self.started = True
                await self.send(self.initial_message)
            await self.send(message)
        elif message_type == "http.response.body" and not self.started:
            self.started = True
            body = message.get("body", b"")
            more_body = message.get("more_body", False)
            if len(body) < self.minimum_size and not more_body:
                await self.send(self.initial_message)
                await self.send(message)
            elif not more_body:
                body = await self._compress(body, more_body=False)
                headers = MutableHeaders(raw=self.initial_message["headers"])
                headers.add_vary_header("Accept-Encoding")
                if body != message["body"]:
                    headers["Content-Encoding"] = self.content_encoding
                    headers["Content-Length"] = str(len(body))
                    message["body"] = body
                await self.send(self.initial_message)
                await self.send(message)
            else:
                body = await self._compress(body, more_body=True)
                headers = MutableHeaders(raw=self.initial_message["headers"])
                headers.add_vary_header("Accept-Encoding")
                if body != message["body"]:
                    headers["Content-Encoding"] = self.content_encoding
                    del headers["Content-Length"]
                    message["body"] = body
                await self.send(self.initial_message)
                await self.send(message)
        elif message_type == "http.response.body":
            body = message.get("body", b"")
            message["body"] = await self._compress(
                body,
                more_body=message.get("more_body", False),
            )
            await self.send(message)
        elif message_type == "http.response.pathsend":
            await self.send(self.initial_message)
            await self.send(message)


class JsonGZipMiddleware(GZipMiddleware):
    """Starlette gzip middleware with a JSON-only response boundary."""

    @staticmethod
    def _accepts_gzip(value: str) -> bool:
        explicit_quality: float | None = None
        wildcard_quality: float | None = None
        for item in value.split(","):
            parts = [part.strip() for part in item.split(";")]
            coding = parts[0].lower()
            if not coding:
                continue
            quality = 1.0
            for parameter in parts[1:]:
                name, separator, raw_value = parameter.partition("=")
                if name.strip().lower() != "q":
                    continue
                if not separator:
                    quality = 0.0
                    break
                try:
                    quality = float(raw_value.strip())
                except ValueError:
                    quality = 0.0
                if not 0.0 <= quality <= 1.0:
                    quality = 0.0
                break
            if coding == "gzip":
                explicit_quality = quality
            elif coding == "*":
                wildcard_quality = quality
        accepted_quality = (
            explicit_quality
            if explicit_quality is not None
            else wildcard_quality
        )
        return accepted_quality is not None and accepted_quality > 0.0

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        responder = (
            JsonGZipResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
            if self._accepts_gzip(headers.get("accept-encoding", ""))
            else IdentityResponder(self.app, self.minimum_size)
        )
        await responder(scope, receive, send)


def public_url(path: str) -> str:
    normalized = path if path.startswith("/") else f"/{path}"
    return f"{config.base_path}{normalized}"


def frontend_response(filename: str) -> HTMLResponse:
    html = Path("survng/static", filename).read_text(encoding="utf-8")
    html = html.replace('="/static/', f'="{config.base_path}/static/')
    html = html.replace('href="/manifest.webmanifest"', f'href="{config.base_path}/manifest.webmanifest"')
    runtime_config = f"<script>window.__SURVNG_BASE_PATH__={json.dumps(config.base_path)};</script>"
    html = html.replace("</head>", f"  {runtime_config}\n  </head>")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


class MemoryLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        row = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_log_message(message),
        }
        if record.exc_info:
            error = "".join(traceback.format_exception_only(*record.exc_info[:2])).strip()
            if error:
                # Keep diagnostics useful without exposing credentials that may
                # have been included by a dependency's exception message.
                row["exception"] = redact_log_message(error)[:1000]
        LOG_LINES.append(row)


def redact_log_message(message: str) -> str:
    return redact_secret_text(message)


def install_memory_log_handler() -> None:
    root = logging.getLogger()
    if any(getattr(handler, "name", "") == "survng-memory-log" for handler in root.handlers):
        return
    handler = MemoryLogHandler()
    handler.name = "survng-memory-log"
    handler.setLevel(logging.INFO)
    root.addHandler(handler)
    root.setLevel(min(root.level or logging.INFO, logging.INFO))


install_memory_log_handler()




def _ffmpeg_sibling_tool(name: str) -> str:
    ffmpeg = Path(config.ffmpeg_path)
    if ffmpeg.name == "ffmpeg":
        sibling = ffmpeg.with_name(name)
        if sibling.exists():
            return str(sibling)
    return name


def _ffprobe_path() -> str:
    return _ffmpeg_sibling_tool("ffprobe")


def _ffplay_path() -> str:
    return _ffmpeg_sibling_tool("ffplay")


def _require_recording_camera(camera_id: str) -> None:
    if get_manager().camera(camera_id) is None:
        raise HTTPException(status_code=404, detail="camera not found")


class StorageTasksActiveError(RuntimeError):
    def __init__(self, tasks: list[str]) -> None:
        self.tasks = tasks
        super().__init__(
            "configuration change was not applied because storage work is active: "
            f"{', '.join(tasks)}. Wait for it to finish or cancel it from Maintenance."
        )


class AiOperationsActiveError(RuntimeError):
    def __init__(self, operations: dict[str, int]) -> None:
        self.operations = operations
        labels = ", ".join(
            f"{name.replace('_', ' ')} ({count})"
            for name, count in sorted(operations.items())
        )
        super().__init__(
            "configuration change was not applied because AI analysis is active: "
            f"{labels}. Wait for it to finish and try again."
        )


def _active_storage_tasks(active_manager: AppManager) -> list[str]:
    tasks: list[str] = []
    maintenance = STORAGE_MAINTENANCE.status()
    if maintenance.get("status") in {"running", "cancelling"}:
        mode = str(maintenance.get("mode") or "maintenance").replace("_", " ")
        tasks.append(f"storage {mode}")
    exports = _recording_media_runtime.active_export_jobs()
    if exports:
        kinds = sorted({str(job.get("kind") or "media") for job in exports})
        tasks.append(f"media {'/'.join(kinds)} export")
    return tasks


def _server_restart_unavailable_reason() -> str | None:
    """Why SurvNG cannot restart itself, or None when it can.

    A restart stops the server with exit status 75 and relies on a supervisor
    (systemd ``Restart=on-failure``, a Docker restart policy) to start it
    again; without both, the process would just stop.
    """
    if not process_exit.managed_server_attached():
        return (
            "SurvNG cannot restart itself because it was not started with "
            "'python -m survng.app' (it was started by uvicorn directly or with "
            "--reload). Restart it from its service manager (systemctl or Docker), "
            "and start it with 'python -m survng.app' under a supervisor to "
            "restart it from here."
        )
    if process_exit.supervisor_detected() is None:
        return (
            "SurvNG cannot restart itself because no service manager (systemd or "
            "Docker) is supervising it, so it would stop and not start again. "
            "Restart it from wherever it was started, run 'python -m survng.app' "
            "under systemd or Docker, or set SURVNG_SUPERVISED=1 if your "
            "supervisor restarts it after it exits."
        )
    return None


def _request_server_restart() -> dict[str, object]:
    """Stop the server for a supervisor restart after the response is sent.

    Raises RuntimeError (409 at the routes) without changing any state when
    the restart cannot happen.
    """
    global SERVER_RESTART_SCHEDULED
    with SERVER_RESTART_LOCK:
        # A saved change waiting for a manual restart leaves the process
        # stopping without restarting; that restart is exactly what is asked.
        if SERVER_RESTART_SCHEDULED or (
            APPLICATION_STOPPING.is_set() and not RESTART_REQUIRED.is_set()
        ):
            raise RuntimeError("SurvNG is already restarting or shutting down")
        # RESTART_REQUIRED is only set when no managed server is attached, so
        # this normally refuses it with guidance to use the service manager.
        unavailable = _server_restart_unavailable_reason()
        if unavailable is not None:
            raise RuntimeError(unavailable)
        # A required restart cannot wait for storage work: the operator could
        # not cancel it while settings are frozen.
        active_tasks = [] if RESTART_REQUIRED.is_set() else _active_storage_tasks(get_manager())
        if active_tasks:
            raise RuntimeError(
                "SurvNG cannot restart while storage work is active: "
                f"{', '.join(active_tasks)}. Wait for it to finish or cancel it from Maintenance."
            )
        already_stopping = APPLICATION_STOPPING.is_set()
        SERVER_RESTART_SCHEDULED = True
        APPLICATION_STOPPING.set()

    def undo(error: object) -> None:
        global SERVER_RESTART_SCHEDULED
        detail = redact_secret_text(error)
        LOGGER.error("server restart request failed: %s", detail)
        with SERVER_RESTART_LOCK:
            SERVER_RESTART_SCHEDULED = False
            # A process that was already stopping (a change waiting for
            # this restart) must stay frozen; only undo our own stop.
            if not already_stopping:
                APPLICATION_STOPPING.clear()
        # An update waiting for this restart now needs a manual one.
        PRODUCT_UPDATE.restart_failed(detail)

    def restart_from_supervisor() -> None:
        # Give Uvicorn enough time to flush the accepted response first.
        time.sleep(0.75)
        try:
            if not process_exit.managed_server_attached():
                raise RuntimeError("the managed server was detached before the restart")
            hook = EARLY_SHUTDOWN_HOOK
            if hook is not None:
                # The ExecStop and container-entrypoint order: release ONVIF,
                # wait a second, then stop the server.
                hook()
                time.sleep(1.0)
            if not process_exit.request_supervisor_restart(
                "restart requested by an administrator", requested=True,
            ):
                raise RuntimeError("the managed server was detached before the restart")
        except Exception as error:
            undo(error)

    threading.Thread(
        target=restart_from_supervisor,
        name="server-restart-request",
        daemon=True,
    ).start()
    return {
        "ok": True,
        "status": "restart_scheduled",
        "instance_id": PROCESS_INSTANCE_ID,
    }


def _wait_for_manager_requests(active: AppManager) -> bool:
    """Wait for requests using the active generation; log what still holds it."""
    if MANAGER_ACCESS.wait_idle(active, MANAGER_ACCESS_DRAIN_SECONDS):
        return True
    LOGGER.warning(
        "%d request(s) still used the active manager after %.0f s; "
        "the configuration change was refused",
        MANAGER_ACCESS.active_leases(active),
        MANAGER_ACCESS_DRAIN_SECONDS,
    )
    return False


def reload_manager(
    next_config: AppConfig,
    *,
    assign_ids: bool = False,
    persist: bool = True,
    keep_unapplied: bool = False,
) -> AppConfig:
    """Replace the active manager through the generation lifecycle owner."""
    effective = normalize_config(
        next_config.model_copy(deep=True),
        assign_ids=assign_ids,
    )

    def publish_runtime(next_value: AppConfig, next_manager: AppManager) -> None:
        global config, manager
        config = next_value
        manager = next_manager

    def refresh_runtime_caches() -> None:
        global FACE_OBSERVATIONS_SYNCED
        FACE_OBSERVATIONS_SYNCED = False
        _start_face_observation_sync()
        _recording_media_runtime.rebind_media_exports()
        _recording_media_runtime.clear_runtime_caches()

    lifecycle = ManagerGenerationLifecycle(
        lock=MANAGER_RELOAD_LOCK,
        stopping=APPLICATION_STOPPING,
        manager_factory=lambda app_config: AppManager(
            app_config,
            database_write_lock=MAIN_DATABASE_WRITE_LOCK,
            media_sessions=MEDIA_SESSIONS,
            motion_pipeline_registry=MOTION_PIPELINE_REGISTRY,
        ),
        hooks=ManagerReloadHooks(
            active_storage_tasks=_active_storage_tasks,
            active_ai_operations=_active_ai_operations,
            prewarmer_running=_recording_media_runtime.prewarmer_running,
            stop_prewarmer=_recording_media_runtime._stop_recording_prewarmer,
            start_prewarmer=_recording_media_runtime._start_recording_prewarmer,
            save_config=save_config_with_history,
            publish_runtime=publish_runtime,
            refresh_runtime_caches=refresh_runtime_caches,
            storage_error=StorageTasksActiveError,
            ai_error=AiOperationsActiveError,
            wait_for_manager_idle=_wait_for_manager_requests,
            request_supervisor_restart=process_exit.request_supervisor_restart,
        ),
    )
    # Capture the active generation only after entering the generation lock.
    # Otherwise two callers can both select the same predecessor, allowing the
    # second reload to publish a replacement without retiring the first one.
    with MANAGER_RELOAD_LOCK:
        previous_config = config
        previous_manager = get_manager()
        lifecycle.reload(
            previous_config,
            previous_manager,
            effective,
            persist=persist,
            keep_unapplied=keep_unapplied,
        )
    return effective


CONFIG_CHANGE_LOG = ConfigChangeLog()


# Set when a saved change needs a manual restart (no supervisor restarted us).
RESTART_REQUIRED = threading.Event()


def _settings_frozen_detail() -> str:
    if RESTART_REQUIRED.is_set():
        return "SurvNG needs a restart before settings can change again"
    return "SurvNG is restarting or shutting down; configuration changes are temporarily unavailable"


def save_settings_change(
    next_config: AppConfig,
    path: str | Path | None = None,
    assign_ids: bool = True,
) -> None:
    """Save from a settings route; refused while a restart is pending.

    The running configuration is stale then: saving it with one more change
    would overwrite the change saved for the restart.
    """
    if APPLICATION_STOPPING.is_set():
        raise HTTPException(status_code=503, detail=_settings_frozen_detail())
    save_config_with_history(next_config, path, assign_ids)


def save_config_with_history(
    next_config: AppConfig,
    path: str | Path | None = None,
    assign_ids: bool = True,
) -> None:
    """Persist configuration, then record what changed against the active config."""
    previous = config
    if path is None:
        save_config(next_config, assign_ids=assign_ids)
    else:
        save_config(next_config, path, assign_ids=assign_ids)
    CONFIG_CHANGE_LOG.record(previous, next_config)


def apply_config_update(
    next_config: AppConfig,
    *,
    assign_ids: bool = False,
    persist: bool = True,
    allow_restart_pending: bool = False,
) -> tuple[AppConfig, dict[str, object]]:
    """Apply configuration through the dedicated transaction owner.

    ``allow_restart_pending``: the caller can report a change that is saved
    but applies only when SurvNG restarts (the old manager generation would
    not stop). Other callers keep the all-or-nothing contract: the change is
    not saved and the failure is raised.
    """
    global config
    application = TargetedConfigApplication(
        lock=MANAGER_RELOAD_LOCK,
        save=save_config_with_history,
        active_exports=_recording_media_runtime.active_export_jobs,
        storage_error=StorageTasksActiveError,
    )
    effective = application.normalize(next_config, assign_ids=assign_ids)
    # Classification, application, and publication are one generation
    # transaction. Publishing after TargetedConfigApplication released this
    # lock allowed a concurrent update to leave global and manager config on
    # different commits.
    with MANAGER_RELOAD_LOCK:
        if APPLICATION_STOPPING.is_set():
            # Shutting down, or restarting to apply a saved change. Applying
            # another change to the old in-memory configuration now would
            # overwrite that saved change on disk.
            raise HTTPException(status_code=503, detail=_settings_frozen_detail())
        current = config
        previous_ffmpeg_path = current.ffmpeg_path
        if manager_owned_config(current) != manager_owned_config(effective):
            if effective.ffmpeg_path != previous_ffmpeg_path:
                _recording_media_runtime.clear_hardware_probe_caches()
            try:
                applied = reload_manager(
                    effective,
                    assign_ids=False,
                    persist=persist,
                    keep_unapplied=allow_restart_pending,
                )
            except ManagerReloadRestartPending as pending:
                if not pending.restarting:
                    # The process stays stopping until someone restarts it.
                    RESTART_REQUIRED.set()
                if not pending.persisted:
                    raise
                # Saved, but this process cannot finish the cutover. With a
                # supervisor it restarts with the saved configuration; without
                # one, someone has to restart SurvNG.
                return effective, {
                    "apply_mode": (
                        "restart_pending" if pending.restarting else "restart_required"
                    ),
                    "persisted": True,
                    "applied": False,
                    "camera_workers_restarted": pending.restarting,
                    "subsystems_restarted": ["process"] if pending.restarting else [],
                    "instance_id": PROCESS_INSTANCE_ID,
                    "message": str(pending),
                }
            prepare_bootstrap_token(applied)
            return applied, {
                "apply_mode": "manager_reload",
                "camera_workers_restarted": True,
                "subsystems_restarted": ["manager"],
            }
        effective, result = application.apply(
            current,
            effective,
            get_manager(),
            persist=persist,
        )
        config = effective
        if effective.ffmpeg_path != previous_ffmpeg_path:
            _recording_media_runtime.clear_hardware_probe_caches()
        prepare_bootstrap_token(effective)
        return effective, result


def _record_process_lifecycle(kind: str) -> None:
    """Record restart evidence without making telemetry a lifecycle dependency.

    Building the manager is not telemetry: a startup that cannot build it
    (invalid configuration, an unreadable database) reports that error itself. Later
    events only use a manager that exists, so shutdown never stops here.
    """
    if kind == "startup_started":
        active = get_manager()
    else:
        active = globals().get("manager")
        if active is None:
            return
    try:
        active.telemetry.record_lifecycle_event(PROCESS_INSTANCE_ID, kind)
    except Exception:
        logging.getLogger(__name__).exception(
            "could not persist process lifecycle event %s",
            kind,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global EARLY_SHUTDOWN_HOOK
    APPLICATION_STOPPING.clear()
    SYSTEM_TELEMETRY.reopen()
    RESTART_REQUIRED.clear()
    loop = asyncio.get_running_loop()
    early_onvif_thread: threading.Thread | None = None
    early_onvif_lock = threading.Lock()
    media_exports: MediaExportManager | None = None
    calibration_monitor_task: asyncio.Task | None = None
    local_observability: LocalObservabilityServer | None = None

    def release_onvif_before_server_drain() -> None:
        nonlocal early_onvif_thread
        APPLICATION_STOPPING.set()
        with early_onvif_lock:
            if early_onvif_thread is not None and early_onvif_thread.is_alive():
                return
            active_manager = get_manager()

            def release() -> None:
                logging.getLogger("uvicorn.error").info(
                    "SurvNG early shutdown: releasing ONVIF subscriptions before connection drain"
                )
                try:
                    active_manager.release_onvif_subscriptions()
                except Exception:
                    logging.getLogger("uvicorn.error").exception(
                        "early ONVIF subscription release was incomplete"
                    )

            early_onvif_thread = threading.Thread(
                target=release,
                name="early-onvif-shutdown",
                daemon=False,
            )
            early_onvif_thread.start()

    early_signal_installed = False
    try:
        loop.add_signal_handler(signal.SIGUSR1, release_onvif_before_server_drain)
        early_signal_installed = True
    except (NotImplementedError, RuntimeError):
        logging.getLogger(__name__).warning(
            "early ONVIF shutdown signal is unavailable on this platform"
        )
    _record_process_lifecycle("startup_started")
    prepare_bootstrap_token(config)
    get_manager().start_all()
    try:
        EARLY_SHUTDOWN_HOOK = release_onvif_before_server_drain
        media_exports = _recording_media_runtime._media_export_manager()
        media_exports.start()
        _start_face_observation_sync()
        _recording_media_runtime._start_recording_prewarmer()
        calibration_monitor_task = asyncio.create_task(
            _intelligence_route_bundle.service._calibration_followup_monitor(),
            name="survng-calibration-followup-monitor",
        )

        def local_runtime_status() -> dict:
            with MANAGER_ACCESS.lease(MANAGER_RELOAD_LOCK, get_manager) as active:
                return build_runtime_status(
                    active.config,
                    active,
                    instance_id=PROCESS_INSTANCE_ID,
                    uptime_seconds=(
                        time.monotonic() - SYSTEM_TELEMETRY.process_started_monotonic
                    ),
                    stopping=APPLICATION_STOPPING.is_set(),
                    log_rows=tuple(LOG_LINES),
                )

        local_observability = LocalObservabilityServer(local_runtime_status)
        await local_observability.start()
        _record_process_lifecycle("startup_ready")
        yield
    finally:
        EARLY_SHUTDOWN_HOOK = None
        _record_process_lifecycle("shutdown_requested")
        APPLICATION_STOPPING.set()
        SYSTEM_TELEMETRY.close()
        if local_observability is not None:
            try:
                await local_observability.stop()
            except Exception:
                logging.getLogger(__name__).exception(
                    "local observability shutdown was incomplete"
                )
        if calibration_monitor_task is not None:
            calibration_monitor_task.cancel()
            try:
                await calibration_monitor_task
            except asyncio.CancelledError:
                pass
            except Exception:
                # A monitor that already failed must not skip the rest of
                # shutdown (AI drain, storage tasks, stopping the manager).
                logging.getLogger(__name__).exception(
                    "calibration follow-up monitor had failed"
                )
        remaining_ai = _wait_for_ai_operations(AI_SHUTDOWN_DRAIN_SECONDS)
        if remaining_ai:
            logging.getLogger("uvicorn.error").warning(
                "AI work did not drain before shutdown: %s",
                remaining_ai,
            )
        if early_signal_installed:
            loop.remove_signal_handler(signal.SIGUSR1)
        try:
            if not STORAGE_MAINTENANCE.stop(timeout=5.0):
                logging.getLogger("uvicorn.error").warning(
                    "storage maintenance did not stop before application shutdown"
                )
        finally:
            try:
                if media_exports is not None and not media_exports.stop(timeout=10.0):
                    logging.getLogger("uvicorn.error").warning(
                        "media export worker did not stop before application shutdown"
                    )
            finally:
                try:
                    _recording_media_runtime._stop_recording_prewarmer()
                finally:
                    try:
                        with MANAGER_RELOAD_LOCK:
                            active = globals().get("manager")
                            manager_idle = (
                                active is None
                                or MANAGER_ACCESS.wait_idle(
                                    active,
                                    MANAGER_ACCESS_DRAIN_SECONDS,
                                )
                            )
                            if active is not None and manager_idle:
                                active.stop_all()
                            elif active is not None:
                                logging.getLogger("uvicorn.error").error(
                                    "manager users did not drain before shutdown; "
                                    "preserving the active generation for supervisor cleanup"
                                )
                    finally:
                        if early_onvif_thread is not None and early_onvif_thread.is_alive():
                            early_onvif_thread.join()
                        face_sync_thread = FACE_OBSERVATIONS_SYNC_THREAD
                        if face_sync_thread is not None and face_sync_thread.is_alive():
                            face_sync_thread.join(
                                timeout=FACE_OBSERVATION_SYNC_STOP_SECONDS
                            )
                            if face_sync_thread.is_alive():
                                logging.getLogger("uvicorn.error").warning(
                                    "face observation sync did not stop before shutdown"
                                )
                        try:
                            active = globals().get("manager")
                            if active is not None:
                                active.detector.stop_resource_tracker()
                        except Exception:
                            logging.getLogger("uvicorn.error").exception(
                                "final multiprocessing resource tracker cleanup failed"
                            )
        _record_process_lifecycle("shutdown_completed")


app = FastAPI(title="SurvNG", lifespan=lifespan)
app.include_router(create_homekit_router(HomeKitRouteDependencies(get_manager=get_manager, get_config=lambda: config)))
app.include_router(create_weather_router(lambda: config.weather))


def _publish_config_runtime(next_config: AppConfig) -> None:
    global config
    config = next_config
    get_manager().config = next_config


app.include_router(
    create_config_router(
        ConfigRouteDependencies(
            get_config=lambda: config,
            get_manager=get_manager,
            publish_config=_publish_config_runtime,
            apply_config=apply_config_update,
            reload_manager=reload_manager,
            save_config=save_settings_change,
            validate_config=validate_manager_configuration,
            lock=MANAGER_RELOAD_LOCK,
            probe_limiter=CONFIG_PROBE_LIMITER,
            recent_changes=CONFIG_CHANGE_LOG.recent,
        )
    )
)
app.include_router(
    create_property_router(
        PropertyRouteDependencies(
            get_config=lambda: config,
            apply_config=apply_config_update,
            recent_object_events=lambda limit: get_manager().events.recent_object_events(limit),
            lock=MANAGER_RELOAD_LOCK,
        )
    )
)
app.include_router(
    create_auth_router(
        AuthRouteDependencies(
            get_config=lambda: config,
            apply_config=apply_config_update,
            lock=MANAGER_RELOAD_LOCK,
        )
    )
)
app.include_router(
    create_tls_router(
        TlsRouteDependencies(
            get_config=lambda: config,
            apply_config=apply_config_update,
            request_server_restart=_request_server_restart,
            lock=MANAGER_RELOAD_LOCK,
        )
    )
)
app.include_router(
    create_system_telemetry_router(
        SystemTelemetryDependencies(
            get_config=lambda: config,
            get_manager=get_manager,
        ),
        SYSTEM_TELEMETRY,
    )
)
app.include_router(
    create_operations_router(
        OperationsRouteDependencies(
            get_manager=get_manager,
            manager_lock=MANAGER_RELOAD_LOCK,
            log_rows=lambda: tuple(LOG_LINES),
            storage_maintenance=STORAGE_MAINTENANCE,
            request_server_restart=_request_server_restart,
            product_update=PRODUCT_UPDATE,
        )
    )
)
app.include_router(
    create_support_bundle_router(
        SupportBundleDependencies(
            get_manager=get_manager,
            get_config=lambda: config,
            system_status=SYSTEM_TELEMETRY.system_status,
            log_rows=lambda: tuple(LOG_LINES),
        )
    )
)


@app.exception_handler(StorageTasksActiveError)
async def storage_tasks_active_handler(
    _request: Request,
    error: StorageTasksActiveError,
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": str(error), "active_storage_tasks": error.tasks},
    )


@app.exception_handler(AiOperationsActiveError)
async def ai_operations_active_handler(
    _request: Request,
    error: AiOperationsActiveError,
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": str(error), "active_ai_operations": error.operations},
    )


@app.exception_handler(ManagerReloadBusy)
async def manager_reload_busy_handler(
    _request: Request,
    error: ManagerReloadBusy,
) -> JSONResponse:
    # Transient and nothing changed: 503 with Retry-After ("temporarily
    # unavailable, try again"); "retryable" tells it apart from the 503 for
    # settings frozen while SurvNG restarts.
    return JSONResponse(
        status_code=503,
        content={"detail": str(error), "retryable": True},
        headers={"Retry-After": str(error.retry_after_seconds)},
    )


# Innermost: runs after the security boundary has identified the caller.
app.add_middleware(ConfigChangeActorMiddleware)
app.add_middleware(ConfiguredBasePathMiddleware)
app.add_middleware(SecurityBoundaryMiddleware)
app.add_middleware(JsonGZipMiddleware, minimum_size=1024, compresslevel=5)
app.mount("/static", InterfaceStaticFiles(directory="survng/static"), name="static")







def _sync_face_observations(limit: int = 5000) -> int:
    global FACE_OBSERVATIONS_SYNCED
    with FACE_OBSERVATIONS_SYNC_LOCK:
        if FACE_OBSERVATIONS_SYNCED:
            return 0
        inserted = 0
        while not APPLICATION_STOPPING.is_set():
            with MANAGER_ACCESS.lease(
                MANAGER_RELOAD_LOCK,
                get_manager,
            ) as active_manager:
                inserted += active_manager.faces.ingest_events(
                    active_manager.events.recent(max(1, min(limit, 20000)))
                )
            with MANAGER_RELOAD_LOCK:
                if globals().get("manager") is active_manager:
                    FACE_OBSERVATIONS_SYNCED = True
                    return inserted
        return inserted


def _start_face_observation_sync() -> None:
    global FACE_OBSERVATIONS_SYNC_THREAD
    with FACE_OBSERVATIONS_SYNC_THREAD_LOCK:
        if FACE_OBSERVATIONS_SYNCED:
            return
        if FACE_OBSERVATIONS_SYNC_THREAD is not None and FACE_OBSERVATIONS_SYNC_THREAD.is_alive():
            return

        def synchronize() -> None:
            try:
                _sync_face_observations()
            except Exception:
                logging.getLogger(__name__).exception("background face observation sync failed")

        FACE_OBSERVATIONS_SYNC_THREAD = threading.Thread(
            target=synchronize,
            name="face-observation-sync",
            daemon=True,
        )
        FACE_OBSERVATIONS_SYNC_THREAD.start()


_recording_media_runtime = RecordingMediaRuntime(
    RecordingMediaDependencies(
        get_config=lambda: config,
        get_manager=get_manager,
        ffprobe_path=_ffprobe_path,
        validate_recording_range=_validate_recording_range,
        recording_playback_window=_recording_playback_window,
    )
)

_frontend_route_bundle = create_frontend_router(
    FrontendRouteDependencies(
        frontend_response=frontend_response,
        base_path=lambda: config.base_path,
    )
)
app.include_router(_frontend_route_bundle.router)
app.include_router(
    create_help_router(
        HelpRouteDependencies(base_path=lambda: config.base_path)
    )
)
app.include_router(create_onvif_inspector_router())
app.include_router(create_speech_router(SpeechRouteDependencies(get_manager=get_manager)))
app.include_router(create_face_capture_router(FaceCaptureRouteDependencies(get_manager=get_manager)))
app.include_router(create_object_class_router(ObjectClassRouteDependencies(get_manager=get_manager)))

_semantic_route_bundle = create_semantic_router(
    SemanticRouteDependencies(
        get_manager=get_manager,
        manager_lock=MANAGER_RELOAD_LOCK,
        recording_preview_path=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_preview_path(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        manager_access=MANAGER_ACCESS,
    )
)
app.include_router(_semantic_route_bundle.router)

_system_route_bundle = create_system_router(
    SystemRouteDependencies(
        get_manager=get_manager,
        get_config=lambda: config,
        system_telemetry=SYSTEM_TELEMETRY,
        ffprobe_path=_ffprobe_path,
        ffplay_path=_ffplay_path,
        ffmpeg_qsv_info=_recording_media_runtime._ffmpeg_qsv_info,
        ffmpeg_vaapi_info=_recording_media_runtime._ffmpeg_vaapi_info,
        hardware_acceleration_mode=(
            _recording_media_runtime._hardware_acceleration_mode
        ),
        event_clip_window=lambda before, after: (
            _recording_media_runtime._event_clip_window(before, after)
        ),
        recording_cache_status=_recording_media_runtime.cache_status,
        model_evaluation=MODEL_EVALUATION,
        motion_pipeline_registry=MOTION_PIPELINE_REGISTRY,
    )
)
app.include_router(_system_route_bundle.router)


# Assemble incident/event queries after all assistant consumers are defined.
_incident_query_bundle = create_incident_query_router(
    IncidentQueryDependencies(
        get_manager=get_manager,
        manager_lock=MANAGER_RELOAD_LOCK,
        manager_access=MANAGER_ACCESS,
    ),
    INCIDENT_QUERIES,
)
app.include_router(_incident_query_bundle.router)


_intelligence_route_bundle = create_intelligence_router(
    IntelligenceDependencies(
        get_config=lambda: config,
        get_manager=get_manager,
        manager_lock=MANAGER_RELOAD_LOCK,
        get_audit_ai_limiter=lambda: AUDIT_AI_LIMITER,
        get_assistant_limiter=lambda: ASSISTANT_LIMITER,
        application_stopping=APPLICATION_STOPPING,
        incident_queries=INCIDENT_QUERIES,
        system_telemetry=SYSTEM_TELEMETRY,
        apply_config_update=lambda *args, **kwargs: apply_config_update(
            *args, **kwargs
        ),
        begin_ai_operation=lambda *args, **kwargs: _begin_ai_operation(*args, **kwargs),
        end_ai_operation=lambda *args, **kwargs: _end_ai_operation(*args, **kwargs),
        media_export_manager=lambda: (
            _recording_media_runtime._media_export_manager()
        ),
    )
)
app.include_router(_intelligence_route_bundle.router)
app.include_router(create_mcp_router(McpDependencies(
    get_config=lambda: config,
    get_manager=get_manager,
    manager_lock=MANAGER_RELOAD_LOCK,
    intelligence=_intelligence_route_bundle.service,
    application_stopping=APPLICATION_STOPPING,
    call_limiter=MCP_CALL_LIMITER,
    manager_access=MANAGER_ACCESS,
)))


_camera_api_route_bundle = create_camera_api_router(
    CameraApiDependencies(
        get_manager=get_manager,
        manager_lock=MANAGER_RELOAD_LOCK,
        manager_access=MANAGER_ACCESS,
    )
)
app.include_router(_camera_api_route_bundle.router)


_detection_route_bundle = create_detection_router(
    DetectionRouteDependencies(
        get_manager=get_manager,
        get_config=lambda: config,
        manager_lock=MANAGER_RELOAD_LOCK,
        manager_access=MANAGER_ACCESS,
    )
)
app.include_router(_detection_route_bundle.router)


_appearance_route_bundle = create_appearance_router(
    AppearanceRouteDependencies(
        get_manager=get_manager,
        manager_lock=MANAGER_RELOAD_LOCK,
        manager_access=MANAGER_ACCESS,
        resolve_incident=lambda active, event_id: INCIDENT_QUERIES.resolve_event(
            active, event_id
        ),
    )
)
app.include_router(_appearance_route_bundle.router)


app.include_router(
    create_training_router(
        TrainingRouteDependencies(
            get_config=lambda: config,
            get_manager=get_manager,
            manager_lock=MANAGER_RELOAD_LOCK,
            manager_access=MANAGER_ACCESS,
            recording_preview_path=lambda active_manager, *args, **kwargs: (
                _recording_media_runtime._recording_preview_path(
                    *args, active_manager=active_manager, **kwargs
                )
            ),
            recording_preview_timestamp=_recording_media_runtime._recording_preview_timestamp,
        )
    )
)


# Assemble the recording HTTP boundary after its legacy media helpers exist.
# Route ownership lives in recording_routes; tests call its handlers through
# _recording_route_bundle.handlers.
_recording_route_bundle = create_recording_router(
    RecordingRouteDependencies(
        get_manager=get_manager,
        get_config=lambda: config,
        get_media_exports=lambda: _recording_media_runtime._media_export_manager(),
        public_url=lambda path: public_url(path),
        recording_rows=lambda active_manager, *args, **kwargs: _recording_media_runtime._recording_rows(
            *args,
            active_manager=active_manager,
            **kwargs,
        ),
        recording_day_rows=lambda active_manager, *args, **kwargs: _recording_media_runtime._recording_day_rows(
            *args,
            active_manager=active_manager,
            **kwargs,
        ),
        recording_preview_path=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_preview_path(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        recording_preview_timestamp=(
            _recording_media_runtime._recording_preview_timestamp
        ),
        recording_preview_strip=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_preview_strip(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        recording_segment_frames=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_segment_frames(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        recording_step_frame=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_step_frame(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        recording_segment_path=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_segment_path(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        recording_day_fmp4_paths=lambda active_manager, *args, **kwargs: (
            _recording_media_runtime._recording_day_fmp4_paths(
                *args,
                active_manager=active_manager,
                **kwargs,
            )
        ),
        recording_file_response=lambda *args, **kwargs: _recording_media_runtime._recording_file_response(
            *args,
            **kwargs,
        ),
        event_clip_window=lambda active_manager, before, after: _recording_media_runtime._event_clip_window(
            before,
            after,
            active_manager=active_manager,
        ),
        # Routes run the returned build after releasing the manager lease.
        ensure_event_clip=lambda active_manager, *args, **kwargs: _recording_media_runtime._ensure_event_clip(
            *args,
            active_manager=active_manager,
            defer_build=True,
            **kwargs,
        ),
        encoded_fragment_source=(
            _recording_media_runtime.encoded_fragment_source
        ),
        manager_lock=MANAGER_RELOAD_LOCK,
        manager_access=MANAGER_ACCESS,
    )
)
app.include_router(_recording_route_bundle.router)
