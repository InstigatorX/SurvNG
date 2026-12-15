"""An unrecoverable in-process failure stops the server and exits non-zero."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from survng.app import process_exit


@pytest.fixture(autouse=True)
def _clean_registry():
    process_exit.detach_server()
    yield
    process_exit.detach_server()


def test_restart_request_stops_the_attached_server_once(caplog: pytest.LogCaptureFixture) -> None:
    server = SimpleNamespace(should_exit=False)
    process_exit.attach_server(server)

    with caplog.at_level(logging.CRITICAL, logger="survng.app.process_exit"):
        assert process_exit.request_supervisor_restart("reload aborted") is True
        assert process_exit.request_supervisor_restart("again") is True

    assert server.should_exit is True
    assert process_exit.requested_exit_status() == process_exit.SUPERVISOR_RESTART_EXIT_STATUS
    assert len(caplog.records) == 1
    assert "reload aborted" in caplog.records[0].getMessage()


def test_without_a_managed_server_the_process_keeps_running() -> None:
    assert process_exit.request_supervisor_restart("reload aborted") is False
    assert process_exit.requested_exit_status() == process_exit.SUPERVISOR_RESTART_EXIT_STATUS


def test_managed_server_attached_follows_attach_and_detach() -> None:
    assert process_exit.managed_server_attached() is False
    server = SimpleNamespace(should_exit=False)
    process_exit.attach_server(server)
    assert process_exit.managed_server_attached() is True
    assert process_exit.server_draining() is False
    server.should_exit = True
    assert process_exit.server_draining() is True
    process_exit.detach_server()
    assert process_exit.managed_server_attached() is False
    assert process_exit.server_draining() is False


def test_an_administrator_restart_is_logged_as_a_restart(caplog: pytest.LogCaptureFixture) -> None:
    server = SimpleNamespace(should_exit=False)
    process_exit.attach_server(server)

    with caplog.at_level(logging.WARNING, logger="survng.app.process_exit"):
        assert process_exit.request_supervisor_restart("restart requested", requested=True) is True

    assert server.should_exit is True
    assert process_exit.requested_exit_status() == process_exit.SUPERVISOR_RESTART_EXIT_STATUS
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "restarting (restart requested)" in record.getMessage()
    assert "cannot recover" not in record.getMessage()


@pytest.fixture
def unsupervised(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in (
        "INVOCATION_ID", "SYSTEMD_EXEC_PID", "KUBERNETES_SERVICE_HOST", "container", "SURVNG_SUPERVISED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(process_exit, "_CONTAINER_MARKERS", ())
    _process_tree(monkeypatch, [4321, 0])  # a shell started from outside
    return monkeypatch


def _process_tree(monkeypatch: pytest.MonkeyPatch, ancestors: list[int]) -> None:
    """Make ``ancestors`` this process's parent, grandparent, and so on."""
    parents = dict(zip([os.getpid(), *ancestors], ancestors))
    monkeypatch.setattr(process_exit, "_parent_pid", parents.get)


# tini (PID 1) -> entrypoint shell -> SurvNG, as in the image.
_IMAGE_CHAIN = [40, 1, 0]
# A shell from `docker exec` or `kubectl exec`: its parent is outside the container.
_EXEC_SHELL = [70, 0]
# A shell under the image's entrypoint, e.g. `docker run -it IMAGE bash`.
_ENTRYPOINT_SHELL = [70, 40, 1, 0]


@pytest.mark.parametrize(
    ("variables", "ancestors", "expected"),
    [
        ({}, _IMAGE_CHAIN, None),
        # The process a systemd unit started.
        ({"INVOCATION_ID": "0123abcd", "SYSTEMD_EXEC_PID": "self"}, _EXEC_SHELL, "systemd"),
        ({"INVOCATION_ID": "0123abcd"}, [1, 0], "systemd"),  # systemd before 248
        # A shell or tmux descended from a systemd service.
        ({"INVOCATION_ID": "0123abcd", "SYSTEMD_EXEC_PID": "4321"}, [1, 0], None),
        ({"INVOCATION_ID": "0123abcd"}, [4321, 1, 0], None),
        ({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, _IMAGE_CHAIN, "kubernetes"),
        ({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, _EXEC_SHELL, None),
        ({"container": "podman"}, _IMAGE_CHAIN, "container"),
        ({"container": "podman"}, [1, 0], "container"),
        ({"container": "podman"}, _EXEC_SHELL, None),
        ({"container": "podman"}, _ENTRYPOINT_SHELL, None),
        ({"SURVNG_SUPERVISED": "1"}, _EXEC_SHELL, "configured"),
        ({"SURVNG_SUPERVISED": "yes"}, _EXEC_SHELL, "configured"),
        ({"INVOCATION_ID": "0123abcd", "SYSTEMD_EXEC_PID": "self", "SURVNG_SUPERVISED": "0"}, [1, 0], None),
        ({"container": "docker", "SURVNG_SUPERVISED": "false"}, _IMAGE_CHAIN, None),
        ({"SURVNG_SUPERVISED": "maybe"}, _EXEC_SHELL, None),
    ],
)
def test_supervisor_detection(
    unsupervised: pytest.MonkeyPatch,
    variables: dict[str, str],
    ancestors: list[int],
    expected: str | None,
) -> None:
    for name, value in variables.items():
        unsupervised.setenv(name, str(os.getpid()) if value == "self" else value)
    _process_tree(unsupervised, ancestors)
    assert process_exit.supervisor_detected() == expected


def test_supervisor_detection_from_container_marker_files(
    unsupervised: pytest.MonkeyPatch, tmp_path,
) -> None:
    marker = tmp_path / ".dockerenv"
    unsupervised.setattr(process_exit, "_CONTAINER_MARKERS", (str(marker),))
    _process_tree(unsupervised, _IMAGE_CHAIN)
    assert process_exit.supervisor_detected() is None
    marker.touch()
    assert process_exit.supervisor_detected() == "container"
    _process_tree(unsupervised, _EXEC_SHELL)
    assert process_exit.supervisor_detected() is None


def test_parent_pid_reads_proc_stat(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    assert process_exit._parent_pid(os.getpid()) == os.getppid()
    monkeypatch.setattr(process_exit, "_PROC_ROOT", str(tmp_path))
    (tmp_path / "40").mkdir()
    # comm may contain spaces and parentheses.
    (tmp_path / "40" / "stat").write_text("40 (sh (x) y) S 1 40 40 0 -1\n")
    assert process_exit._parent_pid(40) == 1
    assert process_exit._parent_pid(41) is None


@pytest.mark.parametrize(
    "path",
    ["deploy/survng.service", "scripts/install-ubuntu-lxc.sh", "README.install.systemd.md"],
)
def test_shipped_systemd_units_declare_supervision(path: str) -> None:
    text = (Path(__file__).resolve().parents[1] / path).read_text(encoding="utf-8")
    assert "\nEnvironment=SURVNG_SUPERVISED=1\n" in text
    assert "\nRestart=on-failure\n" in text


class _FakeServer:
    def __init__(self, config: Any, *, on_run=None, started: bool = True) -> None:
        self.config = config
        self.should_exit = False
        self.started = False
        self._on_run = on_run
        self._started = started

    def run(self) -> None:
        self.started = self._started
        if self._on_run is not None:
            self._on_run()


def _serve(monkeypatch: pytest.MonkeyPatch, **server_options: Any) -> list[_FakeServer]:
    import survng.app.__main__ as server_main

    servers: list[_FakeServer] = []

    def make_server(config: Any) -> _FakeServer:
        servers.append(_FakeServer(config, **server_options))
        return servers[-1]

    monkeypatch.setattr(server_main.uvicorn, "Config", lambda **kwargs: kwargs)
    monkeypatch.setattr(server_main.uvicorn, "Server", make_server)
    server_main._run_server(app="survng.app.main:app", port=8088)
    return servers


def test_entrypoint_exits_with_the_restart_status_after_a_requested_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit) as exited:
        _serve(
            monkeypatch,
            on_run=lambda: process_exit.request_supervisor_restart("reload aborted"),
        )
    assert exited.value.code == process_exit.SUPERVISOR_RESTART_EXIT_STATUS


def test_entrypoint_returns_normally_after_an_ordinary_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    servers = _serve(monkeypatch)
    assert servers[0].config == {"app": "survng.app.main:app", "port": 8088}


def test_entrypoint_reports_a_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from uvicorn.main import STARTUP_FAILURE

    with pytest.raises(SystemExit) as exited:
        _serve(monkeypatch, started=False)
    assert exited.value.code == STARTUP_FAILURE


def test_reload_mode_still_uses_uvicorn_run(monkeypatch: pytest.MonkeyPatch) -> None:
    import survng.app.__main__ as server_main

    captured: dict[str, Any] = {}
    monkeypatch.setattr(server_main.uvicorn, "run", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(server_main.uvicorn, "Server", lambda *_a, **_k: pytest.fail("Server"))
    server_main._run_server(app="survng.app.main:app", reload=True)
    assert captured["reload"] is True
    assert sys.modules["survng.app.process_exit"]._server is None


def test_restart_deadline_ends_a_process_that_does_not_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    exited: list[int] = []
    done = threading.Event()
    monkeypatch.setattr(process_exit, "RESTART_SHUTDOWN_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(process_exit, "_force_exit", lambda status: (exited.append(status), done.set()))
    process_exit.attach_server(SimpleNamespace(should_exit=False), graceful_shutdown_seconds=0)

    process_exit.request_supervisor_restart("reload aborted")

    assert done.wait(5.0)
    assert exited == [process_exit.SUPERVISOR_RESTART_EXIT_STATUS]


def test_no_deadline_is_armed_without_a_managed_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_exit, "_force_exit", lambda status: pytest.fail("forced exit"))
    process_exit.request_supervisor_restart("reload aborted")
    assert process_exit._deadline_timer is None


_SERVE_SCRIPT = """
import sys, threading, time
sys.path.insert(0, sys.argv[1])
from survng.app import process_exit
import survng.app.__main__ as server_main

process_exit.RESTART_SHUTDOWN_BUDGET_SECONDS = 1.0
stuck = sys.argv[2] == "stuck"

async def app(scope, receive, send):
    if scope["type"] != "lifespan":
        return
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            if stuck:
                threading.Thread(target=time.sleep, args=(60,)).start()  # non-daemon
            threading.Timer(0.2, process_exit.request_supervisor_restart, args=("test",)).start()
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            print("lifespan shutdown ran", flush=True)
            await send({"type": "lifespan.shutdown.complete"})
            return

server_main._run_server(
    app=app, host="127.0.0.1", port=0, timeout_graceful_shutdown=0.5, log_level="warning",
)
"""


@pytest.mark.parametrize("mode", ["clean", "stuck"])
def test_real_server_exits_with_the_restart_status(tmp_path, mode: str) -> None:
    import subprocess
    import time
    from pathlib import Path

    script = tmp_path / "serve.py"
    script.write_text(_SERVE_SCRIPT)
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, str(script), str(Path(__file__).resolve().parents[1]), mode],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == process_exit.SUPERVISOR_RESTART_EXIT_STATUS, completed.stderr
    assert "lifespan shutdown ran" in completed.stdout
    # The stuck thread sleeps 60 s; the deadline (0.5 s + 1 s) ends the process first.
    assert time.monotonic() - started < 20


def test_reload_manager_wires_the_supervisor_restart_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    from survng.app import main

    captured: dict[str, Any] = {}

    class Lifecycle:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def reload(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    monkeypatch.setattr(main, "ManagerGenerationLifecycle", Lifecycle)
    main.reload_manager(main.config.model_copy(deep=True), persist=False)

    assert captured["hooks"].request_supervisor_restart is process_exit.request_supervisor_restart
