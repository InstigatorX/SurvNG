"""Transactional replacement of an application-manager generation."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .config import AppConfig
from .onvif_handoff import PushContinuity, PushPreflightBusy

if TYPE_CHECKING:
    from .manager import AppManager

LOGGER = logging.getLogger(__name__)


class ManagerReloadRestartPending(RuntimeError):
    """The reload cannot finish in this process; the supervisor restarts it.

    ``persisted`` is true when the requested configuration is on disk, so the
    restarted process starts with it; ``restarting`` is true when the
    supervisor accepted the restart (otherwise someone must restart SurvNG).
    """

    def __init__(self, message: str, *, persisted: bool, restarting: bool = True) -> None:
        super().__init__(message)
        self.persisted = persisted
        self.restarting = restarting


class ManagerReloadBusy(RuntimeError):
    """The reload was refused before anything changed; the caller may retry.

    Requests still using the active generation did not finish within the
    drain period. Nothing was saved, the active generation never stopped,
    and the recording prewarmer is running again as before.
    """

    retry_after_seconds = 5

    def __init__(self) -> None:
        super().__init__(
            "The change was not saved: SurvNG was still finishing other requests "
            "(such as live view images) and could not apply it in time. Nothing "
            "was saved or changed. Wait a few seconds and try again."
        )


@dataclass(frozen=True, slots=True)
class ManagerReloadHooks:
    active_storage_tasks: Callable[[AppManager], list[str]]
    active_ai_operations: Callable[[], dict[str, int]]
    prewarmer_running: Callable[[], bool]
    stop_prewarmer: Callable[[], None]
    start_prewarmer: Callable[[], None]
    save_config: Callable[..., None]
    publish_runtime: Callable[[AppConfig, AppManager], None]
    refresh_runtime_caches: Callable[[], None]
    storage_error: Callable[[list[str]], Exception]
    ai_error: Callable[[dict[str, int]], Exception]
    wait_for_manager_idle: Callable[[AppManager], bool] = lambda _manager: True
    # Asked to stop the process when this generation cannot recover in-process;
    # returns True when the supervisor will restart SurvNG.
    request_supervisor_restart: Callable[[str], bool] = lambda _reason: False


class ManagerGenerationLifecycle:
    """Own full-manager cutover, recovery, and publication as one transaction."""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        stopping: threading.Event,
        manager_factory: Callable[[AppConfig], AppManager],
        hooks: ManagerReloadHooks,
    ) -> None:
        self._lock = lock
        self._stopping = stopping
        self._manager_factory = manager_factory
        self._hooks = hooks

    def _unrecoverable(
        self,
        problem: str,
        *,
        persisted: bool = False,
    ) -> ManagerReloadRestartPending:
        """Ask the supervisor to restart SurvNG and describe the failure.

        Called after the stopping flag is set and the surviving generation is
        published, so the final shutdown cleans up the right manager.
        """
        try:
            restarting = bool(self._hooks.request_supervisor_restart(problem))
        except Exception:
            LOGGER.exception("could not request a supervisor restart")
            restarting = False
        action = (
            "SurvNG is restarting through its supervisor"
            if restarting
            else "restart SurvNG through its supervisor"
        )
        if persisted:
            action += " to apply the saved configuration"
        return ManagerReloadRestartPending(
            f"{problem}; {action}",
            persisted=persisted,
            restarting=restarting,
        )

    def _save_unapplied(self, effective_config: AppConfig) -> bool:
        """Save a change the old generation kept from running; True when saved."""
        try:
            self._hooks.save_config(effective_config, assign_ids=False)
        except Exception:
            LOGGER.exception(
                "could not save the configuration change for the restart to apply"
            )
            return False
        return True

    def reload(
        self,
        previous_config: AppConfig,
        previous_manager: AppManager,
        effective_config: AppConfig,
        *,
        persist: bool,
        keep_unapplied: bool = False,
    ) -> None:
        """Replace the manager generation with one built from ``effective_config``.

        The configuration is saved once the new generation has started, so a
        process that dies mid-cutover restarts with what last ran. When the
        old generation will not stop, the new configuration has never run
        and the process must restart; with ``keep_unapplied`` (the caller can
        tell the user so) it is saved first and the restart applies it.
        """
        with self._lock, PushContinuity(effective_config.cameras) as continuity:
            if self._stopping.is_set():
                raise RuntimeError(
                    "configuration reload refused while SurvNG is shutting down"
                )
            if tasks := self._hooks.active_storage_tasks(previous_manager):
                raise self._hooks.storage_error(tasks)
            if operations := self._hooks.active_ai_operations():
                raise self._hooks.ai_error(operations)

            prewarmer_was_running = self._hooks.prewarmer_running()
            candidate = self._manager_factory(effective_config)
            previous_stop_attempted = False
            previous_stopped = False
            try:
                self._hooks.stop_prewarmer()
                if not self._hooks.wait_for_manager_idle(previous_manager):
                    LOGGER.warning(
                        "configuration reload refused: active API requests did not "
                        "finish in time; the active manager was not stopped"
                    )
                    raise ManagerReloadBusy()
                # Fail a read error before shutdown becomes irreversible. MQTT
                # can still change preferences until command admission closes.
                previous_manager.runtime_preferences()
                continuity.target(effective_config.cameras, candidate)
                previous_stop_attempted = True
                previous_manager.push_continuity = continuity
                try:
                    preferences = previous_manager.stop_all_with_runtime_preferences()
                except PushPreflightBusy as error:
                    previous_stop_attempted = False
                    raise ManagerReloadBusy() from error
                finally:
                    previous_manager.push_continuity = None
                previous_stopped = True
                continuity.adopt_all(candidate, preferences)
                # Startup may invoke its own shutdown before control returns
                # here. It must compare active routes with the recovery target.
                continuity.target(previous_config.cameras, previous_manager)
                candidate.push_continuity = continuity
                # Transfer once before startup. Reapplying after MQTT starts can
                # overwrite commands accepted by the replacement generation.
                candidate.apply_runtime_preferences(preferences, persist=True)
                candidate.start_all()
                if persist:
                    self._hooks.save_config(effective_config, assign_ids=False)
            except BaseException as reload_error:
                cleanup_error = None
                try:
                    candidate.stop_all()
                except Exception as error:
                    cleanup_error = error
                    LOGGER.exception(
                        "failed to clean up replacement manager after reload failure"
                    )
                finally:
                    candidate.push_continuity = None
                if previous_stop_attempted and not previous_stopped:
                    # The old generation would not stop, so the new
                    # configuration never ran. Save it, when the caller can
                    # report that, so the restart applies it.
                    self._stopping.set()
                    self._hooks.publish_runtime(previous_config, previous_manager)
                    persisted = bool(
                        persist and keep_unapplied and self._save_unapplied(effective_config)
                    )
                    raise self._unrecoverable(
                        "configuration reload aborted because previous manager shutdown is "
                        "still active",
                        persisted=persisted,
                    ) from None
                if cleanup_error is not None:
                    self._stopping.set()
                    if previous_stopped:
                        # Keep the surviving generation reachable by final
                        # shutdown; never open the same cameras a second time.
                        self._hooks.publish_runtime(effective_config, candidate)
                    raise self._unrecoverable(
                        "replacement manager cleanup is incomplete"
                    ) from cleanup_error
                if not previous_stop_attempted:
                    if prewarmer_was_running:
                        self._hooks.start_prewarmer()
                    if isinstance(reload_error, ManagerReloadBusy) and not self._stopping.is_set():
                        # The replacement is closed and the prewarmer runs
                        # again: everything is as before, so a retry is safe.
                        # Not while SurvNG began to stop: a retry cannot work.
                        raise reload_error
                    raise RuntimeError(
                        "configuration reload failed before the active manager was stopped"
                    ) from reload_error
                recovery = None
                try:
                    recovery = self._manager_factory(previous_config)
                    continuity.adopt_all(recovery, preferences)
                    recovery.apply_runtime_preferences(preferences, persist=True)
                    recovery.start_all()
                except BaseException as recovery_error:
                    self._stopping.set()
                    if recovery is not None:
                        try:
                            recovery.stop_all()
                        except Exception:
                            LOGGER.exception("failed to clean up recovery manager")
                            self._hooks.publish_runtime(previous_config, recovery)
                    raise self._unrecoverable(
                        "configuration reload failed and the previous manager could not be restored"
                    ) from recovery_error
                self._hooks.publish_runtime(previous_config, recovery)
                self._hooks.refresh_runtime_caches()
                if prewarmer_was_running:
                    self._hooks.start_prewarmer()
                if not isinstance(reload_error, Exception):
                    raise
                raise RuntimeError(
                    "configuration reload failed; the previous configuration was restored"
                ) from reload_error

            candidate.push_continuity = None
            self._hooks.publish_runtime(effective_config, candidate)
            self._hooks.refresh_runtime_caches()
            if prewarmer_was_running:
                self._hooks.start_prewarmer()
