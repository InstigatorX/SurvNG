"""Stop the server so the process supervisor restarts SurvNG.

Some failures leave the application unable to recover in-process: a reload
that could not finish stopping the previous manager generation refuses to
start another one, because the old generation may still own cameras,
recorders or inference workers. Before this module the process stayed up with
every camera stopped until someone restarted it by hand.

``request_supervisor_restart`` asks the running Uvicorn server to shut down
gracefully, so the normal final shutdown still retries cleanup, and the
entrypoint then exits with ``SUPERVISOR_RESTART_EXIT_STATUS``. A deadline
ends the process with that status if shutdown or a leftover non-daemon
thread holds it longer. systemd
(``Restart=on-failure``) and Docker (``restart: unless-stopped``) both restart
a process that exits with a non-zero status. Raising SIGTERM instead would not
work: Uvicorn re-raises a captured SIGTERM after shutdown, and systemd treats
death by SIGTERM as a clean stop that ``on-failure`` does not restart.

An administrator's Restart, product Update and HTTPS apply use the same path
(``requested=True``). They are refused up front unless a managed server is
attached and ``supervisor_detected`` finds something that will start the
process again, because exiting without one would leave SurvNG stopped.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

LOGGER = logging.getLogger(__name__)

# EX_TEMPFAIL: a temporary failure that a restart is expected to clear.
SUPERVISOR_RESTART_EXIT_STATUS = 75
# Time allowed for the application shutdown after the server stops accepting
# work. The failures that request a restart can leave non-daemon worker
# threads running, and those would keep a normal interpreter exit waiting
# forever, so the process is ended outright once the deadline passes.
RESTART_SHUTDOWN_BUDGET_SECONDS = 60.0
# Explicit answer to "will something start SurvNG again after it exits?":
# 1/true/yes/on for supervisors that are not detected (supervisord, runit, a
# pod whose container init is not this process's parent or grandparent),
# 0/false/no/off to refuse restarts. The shipped systemd units set it to 1.
SUPERVISED_ENVIRONMENT_VARIABLE = "SURVNG_SUPERVISED"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
# How far up the process tree a container's PID 1 may be: the image runs
# tini (PID 1) -> entrypoint shell -> SurvNG (gosu execs in place). A shell
# from `docker exec` or `kubectl exec` has parent 0 and never reaches PID 1;
# a shell under the entrypoint puts SurvNG one level further away.
_CONTAINER_INIT_MAX_DEPTH = 2
_PROC_ROOT = "/proc"

_lock = threading.Lock()
_server: Any = None
_exit_deadline_seconds: float | None = None
_requested_status: int | None = None
_deadline_timer: threading.Timer | None = None
_force_exit = os._exit


def attach_server(server: Any, *, graceful_shutdown_seconds: float = 30.0) -> None:
    """Register the Uvicorn server the entrypoint is running."""
    global _server, _exit_deadline_seconds
    with _lock:
        _server = server
        _exit_deadline_seconds = (
            max(0.0, float(graceful_shutdown_seconds)) + RESTART_SHUTDOWN_BUDGET_SECONDS
        )


def managed_server_attached() -> bool:
    """True when the entrypoint registered a server this module can stop."""
    with _lock:
        return _server is not None


def server_draining() -> bool:
    """End open-ended HTTP responses before Uvicorn waits for lifespan shutdown.

    Both signals and supervised restarts set should_exit. A settings freeze or
    an unsuccessful restart request alone must leave existing streams intact.
    """
    with _lock:
        return _server is not None and _server.should_exit


def _parent_pid(pid: int) -> int | None:
    """The parent of ``pid`` from /proc, or None where that is unavailable."""
    if pid == os.getpid():
        return os.getppid()
    try:
        with open(os.path.join(_PROC_ROOT, str(pid), "stat"), encoding="ascii", errors="replace") as stat:
            # "pid (comm) state ppid ...": comm may contain spaces or ")".
            fields = stat.read().rsplit(")", 1)[1].split()
        return int(fields[1])
    except (OSError, IndexError, ValueError):
        return None


def _started_by_init(max_depth: int) -> bool:
    """True when PID 1 is this process or an ancestor at most ``max_depth`` up."""
    pid: int | None = os.getpid()
    for _ in range(max_depth):
        if pid == 1:
            return True
        if pid is None or pid <= 1:
            return False
        pid = _parent_pid(pid)
    return pid == 1


def supervisor_detected() -> str | None:
    """Name what restarts SurvNG after a non-zero exit, or None if nothing does.

    The environment alone is not enough: a shell started with ``docker exec``,
    ``kubectl exec`` or from inside a systemd service sees the same container
    markers and ``INVOCATION_ID`` as the supervised process, but nothing
    restarts a SurvNG started from it. So systemd counts only for the process
    the unit started (``SYSTEMD_EXEC_PID``, or a parent that is PID 1 on
    systemd before 248), and a container only when its init is this process,
    its parent or its grandparent. ``SURVNG_SUPERVISED`` overrides the
    detection either way.
    """
    override = os.environ.get(SUPERVISED_ENVIRONMENT_VARIABLE, "").strip().lower()
    if override in _TRUE_VALUES:
        return "configured"
    if override in _FALSE_VALUES:
        return None
    if os.environ.get("INVOCATION_ID"):
        exec_pid = os.environ.get("SYSTEMD_EXEC_PID", "").strip()
        if exec_pid == str(os.getpid()) or (not exec_pid and _parent_pid(os.getpid()) == 1):
            return "systemd"
    in_kubernetes = bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
    in_container = bool(os.environ.get("container")) or any(
        os.path.exists(path) for path in _CONTAINER_MARKERS
    )
    if (in_kubernetes or in_container) and _started_by_init(_CONTAINER_INIT_MAX_DEPTH):
        return "kubernetes" if in_kubernetes else "container"
    return None


def detach_server() -> None:
    global _server, _requested_status, _exit_deadline_seconds, _deadline_timer
    with _lock:
        timer = _deadline_timer
        _server = None
        _requested_status = None
        _exit_deadline_seconds = None
        _deadline_timer = None
    if timer is not None:
        timer.cancel()


def _exit_after_deadline(status: int, deadline: float) -> None:
    LOGGER.critical(
        "SurvNG did not finish shutting down within %.0f s of a restart request; "
        "exiting with status %d",
        deadline,
        status,
    )
    for handler in logging.getLogger().handlers + logging.getLogger("uvicorn.error").handlers:
        try:
            handler.flush()
        except Exception:  # best effort: the process ends on the next line
            pass
    _force_exit(status)


def request_supervisor_restart(reason: str, *, requested: bool = False) -> bool:
    """Stop the server and exit non-zero; True when a managed server will stop.

    Only the first request logs and records the exit status. Without a
    managed server (``--reload`` or an embedding host) the process keeps
    running and an operator must restart it. ``requested`` marks a restart
    an administrator asked for, which is logged as such rather than as a
    failure; the exit status and deadline are the same.
    """
    global _requested_status, _deadline_timer
    with _lock:
        first = _requested_status is None
        if first:
            _requested_status = SUPERVISOR_RESTART_EXIT_STATUS
        server = _server
        deadline = _exit_deadline_seconds
        if first and server is not None and deadline is not None:
            _deadline_timer = threading.Timer(
                deadline, _exit_after_deadline, args=(SUPERVISOR_RESTART_EXIT_STATUS, deadline),
            )
            _deadline_timer.daemon = True
            _deadline_timer.name = "survng-restart-deadline"
            _deadline_timer.start()
    if server is None:
        if first and requested:
            LOGGER.warning(
                "SurvNG restart requested (%s), but it is not running under a "
                "managed server; restart SurvNG through its supervisor",
                reason,
            )
        elif first:
            LOGGER.critical(
                "SurvNG cannot recover in-process (%s) and is not running under a "
                "managed server; restart SurvNG through its supervisor",
                reason,
            )
        return False
    if first and requested:
        LOGGER.warning(
            "SurvNG is restarting (%s); stopping with exit status %d so its "
            "supervisor starts it again",
            reason,
            SUPERVISOR_RESTART_EXIT_STATUS,
        )
    elif first:
        LOGGER.critical(
            "SurvNG cannot recover in-process (%s); stopping so its supervisor "
            "restarts it (exit status %d)",
            reason,
            SUPERVISOR_RESTART_EXIT_STATUS,
        )
    server.should_exit = True
    return True


def requested_exit_status() -> int | None:
    with _lock:
        return _requested_status
