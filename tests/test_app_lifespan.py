from __future__ import annotations

import asyncio
import os
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from survng.app import main, process_exit


@pytest.fixture(autouse=True)
def isolated_observability_socket(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        main, "LocalObservabilityServer",
        partial(main.LocalObservabilityServer, socket_path=tmp_path / "runtime" / "observability.sock"),
    )


@pytest.fixture
def restart_state(monkeypatch):
    """A managed server and a clean restart state, reset afterwards."""
    for name in (
        "INVOCATION_ID", "SYSTEMD_EXEC_PID", "KUBERNETES_SERVICE_HOST", "container", "SURVNG_SUPERVISED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(process_exit, "_CONTAINER_MARKERS", ())
    # Far from PID 1, as in a shell: only the variables decide.
    monkeypatch.setattr(process_exit, "_parent_pid", lambda _pid: 0)
    # The restart arms a real deadline timer; detach_server cancels it, and it
    # must never end the test process.
    monkeypatch.setattr(process_exit, "_force_exit", lambda _status: None)
    monkeypatch.setattr(main, "_active_storage_tasks", lambda _manager: [])
    monkeypatch.setattr(main, "get_manager", Mock())
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)
    scheduled: list = []

    def request() -> dict:
        # Capture the restart thread only while scheduling: the restart itself
        # starts process_exit's real deadline timer.
        with patch.object(
            main.threading, "Thread",
            lambda *, target, **_kwargs: SimpleNamespace(start=lambda: scheduled.append(target)),
        ):
            return main._request_server_restart()

    main.SERVER_RESTART_SCHEDULED = False
    main.APPLICATION_STOPPING.clear()
    main.RESTART_REQUIRED.clear()
    process_exit.detach_server()
    server = SimpleNamespace(should_exit=False)
    process_exit.attach_server(server)
    yield SimpleNamespace(server=server, scheduled=scheduled, request=request)
    process_exit.detach_server()
    main.SERVER_RESTART_SCHEDULED = False
    main.APPLICATION_STOPPING.clear()
    main.RESTART_REQUIRED.clear()
    main.EARLY_SHUTDOWN_HOOK = None


def _as_systemd_main_process(monkeypatch, exec_pid: int | None = None) -> None:
    """The variables systemd sets for the process a unit started."""
    monkeypatch.setenv("INVOCATION_ID", "0123abcd")
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid() if exec_pid is None else exec_pid))


def test_server_restart_releases_onvif_then_exits_for_the_supervisor(restart_state, monkeypatch) -> None:
    _as_systemd_main_process(monkeypatch)
    order: list[str] = []
    monkeypatch.setattr(
        main, "EARLY_SHUTDOWN_HOOK",
        lambda: order.append(f"onvif released, should_exit={restart_state.server.should_exit}"),
    )

    result = restart_state.request()

    assert result == {
        "ok": True,
        "status": "restart_scheduled",
        "instance_id": main.PROCESS_INSTANCE_ID,
    }
    # Scheduled, not run: the response goes out first.
    assert len(restart_state.scheduled) == 1
    assert restart_state.server.should_exit is False
    assert main.SERVER_RESTART_SCHEDULED is True
    assert main.APPLICATION_STOPPING.is_set()

    restart_state.scheduled[0]()

    assert order == ["onvif released, should_exit=False"]
    assert restart_state.server.should_exit is True
    assert process_exit.requested_exit_status() == process_exit.SUPERVISOR_RESTART_EXIT_STATUS


@pytest.mark.parametrize(
    "case", ["no-server", "no-supervisor", "inherited-invocation-id", "supervision-disabled"],
)
def test_server_restart_is_refused_up_front_when_nothing_would_restart_it(
    restart_state, monkeypatch, case: str,
) -> None:
    if case == "no-server":
        _as_systemd_main_process(monkeypatch)
        process_exit.detach_server()
        expected = "python -m survng.app"
    elif case == "inherited-invocation-id":
        # A shell descended from a systemd service: nothing restarts its children.
        _as_systemd_main_process(monkeypatch, exec_pid=os.getpid() + 1)
        expected = "SURVNG_SUPERVISED"
    elif case == "supervision-disabled":
        _as_systemd_main_process(monkeypatch)
        monkeypatch.setenv("SURVNG_SUPERVISED", "0")
        expected = "SURVNG_SUPERVISED"
    else:
        expected = "SURVNG_SUPERVISED"

    with pytest.raises(RuntimeError, match=expected):
        restart_state.request()

    assert restart_state.scheduled == []
    assert main.SERVER_RESTART_SCHEDULED is False
    assert not main.APPLICATION_STOPPING.is_set()
    assert restart_state.server.should_exit is False
    assert process_exit.requested_exit_status() is None
    assert main._server_restart_unavailable_reason() is not None


def test_server_restart_undoes_its_stop_when_the_server_detaches_first(restart_state, monkeypatch) -> None:
    monkeypatch.setenv("SURVNG_SUPERVISED", "1")
    hook = Mock()
    monkeypatch.setattr(main, "EARLY_SHUTDOWN_HOOK", hook)
    restart_failed = Mock()
    monkeypatch.setattr(main.PRODUCT_UPDATE, "restart_failed", restart_failed)
    restart_state.request()
    process_exit.detach_server()

    restart_state.scheduled[0]()

    hook.assert_not_called()  # ONVIF stays subscribed in a process that keeps running
    # An update waiting for this restart reports restart_required at once.
    restart_failed.assert_called_once()
    assert "detached" in str(restart_failed.call_args.args[0])
    assert main.SERVER_RESTART_SCHEDULED is False
    assert not main.APPLICATION_STOPPING.is_set()


def test_server_restart_refuses_active_storage_work(restart_state, monkeypatch) -> None:
    _as_systemd_main_process(monkeypatch)
    monkeypatch.setattr(main, "_active_storage_tasks", lambda _manager: ["media recording export"])
    with pytest.raises(RuntimeError, match="media recording export"):
        restart_state.request()

    assert main.SERVER_RESTART_SCHEDULED is False
    assert not main.APPLICATION_STOPPING.is_set()


def test_ai_shutdown_drain_waits_for_registered_work() -> None:
    main._begin_ai_operation("test-drain")
    release = threading.Timer(0.02, main._end_ai_operation, args=("test-drain",))
    release.start()
    try:
        assert main._wait_for_ai_operations(1.0) == {}
    finally:
        release.join(timeout=1)
        main._end_ai_operation("test-drain")
    assert main._active_ai_operations() == {}


def test_ai_shutdown_drain_reports_work_that_exceeds_deadline() -> None:
    main._begin_ai_operation("test-timeout")
    try:
        assert main._wait_for_ai_operations(0.0) == {"test-timeout": 1}
    finally:
        main._end_ai_operation("test-timeout")
    assert main._active_ai_operations() == {}


def test_lifespan_starts_calibration_monitor_through_intelligence_owner() -> None:
    assert main._active_ai_operations() == {}
    async def exercise() -> None:
        async def monitor_forever() -> None:
            await asyncio.Event().wait()

        active_manager = SimpleNamespace(
            start_all=Mock(),
            stop_all=Mock(),
            release_onvif_subscriptions=Mock(),
            detector=SimpleNamespace(stop_resource_tracker=Mock()),
        )
        exports = SimpleNamespace(start=Mock(), stop=Mock(return_value=True))
        monitor = AsyncMock(side_effect=monitor_forever)

        with (
            patch.object(main, "manager", active_manager),
            patch.object(main, "_record_process_lifecycle"),
            patch.object(
                main._recording_media_runtime,
                "_media_export_manager",
                return_value=exports,
            ),
            patch.object(main._recording_media_runtime, "media_exports", exports),
            patch.object(
                main._recording_media_runtime,
                "_start_recording_prewarmer",
            ),
            patch.object(
                main._recording_media_runtime,
                "_stop_recording_prewarmer",
            ),
            patch.object(
                main._intelligence_route_bundle.service,
                "_calibration_followup_monitor",
                monitor,
            ),
            patch.object(main.STORAGE_MAINTENANCE, "stop", return_value=True),
        ):
            async with main.lifespan(main.app):
                await asyncio.sleep(0)
                # The in-app restart's early ONVIF release, as SIGUSR1 does.
                assert main.EARLY_SHUTDOWN_HOOK is not None
                main.EARLY_SHUTDOWN_HOOK()
                assert main.APPLICATION_STOPPING.is_set()

        assert main.EARLY_SHUTDOWN_HOOK is None
        active_manager.release_onvif_subscriptions.assert_called_once_with()
        monitor.assert_awaited_once_with()
        active_manager.start_all.assert_called_once_with()
        active_manager.stop_all.assert_called_once_with()
        exports.start.assert_called_once_with()
        exports.stop.assert_called_once_with(timeout=10.0)

    asyncio.run(exercise())


def test_lifespan_stops_the_export_worker_a_reload_put_in_place() -> None:
    """Startup must not keep the export manager it started.

    A manager reload replaces it, and the first one's recorder callback holds
    the manager generation it was built for: kept by the lifespan, that
    generation's frame buffers and search cache stayed in memory until exit.
    """
    import gc
    import weakref

    class Exports:
        def __init__(self) -> None:
            self.start = Mock()
            self.stop = Mock(return_value=True)

    async def exercise() -> None:
        async def monitor_forever() -> None:
            await asyncio.Event().wait()

        active_manager = SimpleNamespace(
            start_all=Mock(),
            stop_all=Mock(),
            detector=SimpleNamespace(stop_resource_tracker=Mock()),
        )
        runtime = main._recording_media_runtime
        first = Exports()
        first_start, first_stop = first.start, first.stop
        first_ref = weakref.ref(first)
        replacement = Exports()

        with (
            patch.object(main, "manager", active_manager),
            patch.object(main, "_record_process_lifecycle"),
            # Set, not patched to ``first``: the patcher would keep it alive.
            patch.object(runtime, "media_exports", None),
            patch.object(runtime, "_media_export_manager", side_effect=lambda: runtime.media_exports),
            patch.object(runtime, "_start_recording_prewarmer"),
            patch.object(runtime, "_stop_recording_prewarmer"),
            patch.object(
                main._intelligence_route_bundle.service,
                "_calibration_followup_monitor",
                AsyncMock(side_effect=monitor_forever),
            ),
            patch.object(main.STORAGE_MAINTENANCE, "stop", return_value=True),
        ):
            runtime.media_exports = first
            del first
            async with main.lifespan(main.app):
                await asyncio.sleep(0)
                first_start.assert_called_once_with()
                # What rebind_media_exports does at a manager reload.
                runtime.media_exports = replacement
                gc.collect()
                assert first_ref() is None
            replacement.stop.assert_called_once_with(timeout=10.0)
            first_stop.assert_not_called()

    asyncio.run(exercise())


def test_lifespan_drains_manager_lease_before_stop() -> None:
    async def exercise() -> None:
        async def monitor_forever() -> None:
            await asyncio.Event().wait()

        actions: list[str] = []
        active_manager = SimpleNamespace(
            start_all=Mock(),
            stop_all=Mock(side_effect=lambda: actions.append("manager-stop")),
            detector=SimpleNamespace(stop_resource_tracker=Mock()),
        )
        exports = SimpleNamespace(start=Mock(), stop=Mock(return_value=True))
        monitor = AsyncMock(side_effect=monitor_forever)

        def wait_idle(manager, timeout: float) -> bool:
            assert manager is active_manager
            assert timeout == main.MANAGER_ACCESS_DRAIN_SECONDS
            actions.append("manager-drain")
            return True

        with (
            patch.object(main, "manager", active_manager),
            patch.object(main.MANAGER_ACCESS, "wait_idle", side_effect=wait_idle),
            patch.object(main, "_record_process_lifecycle"),
            patch.object(
                main._recording_media_runtime,
                "_media_export_manager",
                return_value=exports,
            ),
            patch.object(main._recording_media_runtime, "media_exports", exports),
            patch.object(main._recording_media_runtime, "_start_recording_prewarmer"),
            patch.object(main._recording_media_runtime, "_stop_recording_prewarmer"),
            patch.object(
                main._intelligence_route_bundle.service,
                "_calibration_followup_monitor",
                monitor,
            ),
            patch.object(main.STORAGE_MAINTENANCE, "stop", return_value=True),
        ):
            async with main.lifespan(main.app):
                await asyncio.sleep(0)

        assert actions == ["manager-drain", "manager-stop"]

    asyncio.run(exercise())
