"""Optional per-camera HKSV3 workers, owned by the active manager generation.

Only the supervisor pipe carries source credentials. The owner-only socket is
separate from observability; setup material is returned only by admin routes.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import select
import signal
import shutil
import socket
import sqlite3
import stat
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from . import homekit_build
from .event_store.incident_priority import LEVELS as PRIORITY_LEVELS
from .homekit_nodes import EncoderUploadClaim, NodeRegistry, assignment_revision

from .media_sessions import (
    MediaResourceClass, MediaSessionKind, MediaSessionManager, MediaSessionRequest,
)

LOGGER = logging.getLogger(__name__)
BUILD_RECHECK_SECONDS = 10.0
# Local startup can run three 15-second qualification commands per backend
# (QSV and software), then a 15-second source probe before opening control.sock.
LOCAL_STARTUP_GRACE_SECONDS = 120


def camera_port(camera) -> int:
    return camera.homekit.port or 52000 + int.from_bytes(hashlib.sha256(camera.id.encode()).digest()[:4], "big") % 10000


def worker_settings(config, camera, remote: dict | None = None) -> dict:
    """Local workers receive the source URL. Remote workers receive only the feed path."""
    settings = {"version": 1, "bind": config.homekit.bind, "port": camera_port(camera), "name": camera.name,
        "ffmpeg": config.ffmpeg_path, "audio": bool(camera.homekit.audio),
        "allowSoftwareEncoding": bool(camera.homekit.allow_software_encoding),
        "transport": config.capture_rtsp_transport, "remote": remote is not None}
    if remote is None:
        settings["url"] = camera.source_url(camera.homekit.source)
    else:
        settings["feeds"] = remote["feeds"]
        settings["profile"] = remote["profile"]
        settings["encoding"] = remote["encoding"]
    return settings


_GATE_ERRORS = {"offline": "encoder_offline", "software_not_allowed": "encoder_software_not_allowed",
    "waiting": "encoder_waiting", "unavailable": "encoding_unavailable"}


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("unsafe HomeKit state directory")


def control(path: Path, method: str, params: dict | None = None) -> dict:
    request = {"version": 1, "id": "supervisor", "method": method, "params": params or {}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(path / "control.sock"))
        connection.sendall(json.dumps(request).encode() + b"\n")
        response = bytearray()
        while b"\n" not in response:
            chunk = connection.recv(8192)
            if not chunk or len(response) + len(chunk) > 32768:
                raise RuntimeError("invalid HomeKit response")
            response.extend(chunk)
    value = json.loads(response.split(b"\n", 1)[0])
    if value.get("version") != 1 or value.get("error") or not isinstance(value.get("result"), dict):
        raise RuntimeError("HomeKit request failed")
    return value["result"]


class CameraWorker:
    def __init__(self, service: HomeKitService, config, camera) -> None:
        self.service, self.config, self.camera = service, config, camera
        self.path = service.directory / camera.id
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"homekit-{camera.id}", daemon=True)
        self.lock = threading.Lock()
        self.state: dict = {"state": "starting", "paired": False, "port": camera_port(camera)}
        self.process: subprocess.Popen | None = None
        self.leases: dict = {}
        self.pending_snapshot: tuple | None = None

    def status(self) -> dict:
        with self.lock:
            return dict(self.state)

    def _state(self, **values) -> None:
        with self.lock:
            self.state.update(values)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stopping.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=12)
        if self.thread.is_alive():
            raise RuntimeError("HomeKit worker shutdown incomplete")
        if self.process is not None:
            self._terminate()

    def _admission(self, message: dict) -> None:
        token = message.get("token")
        if message.get("version") != 1 or not isinstance(token, str) or len(token) > 40:
            raise RuntimeError("invalid HomeKit media protocol")
        ok = False
        if message.get("method") == "release":
            lease = self.leases.pop(token, None)
            if lease:
                lease.close()
            ok = True
        elif message.get("method") == "started":
            pid = message.get("pid")
            lease = self.leases.get(token)
            if lease is not None and isinstance(pid, int):
                try:
                    if os.getpgid(pid) == self.process.pid:
                        lease.attach_process(pid)
                        ok = True
                except ProcessLookupError:
                    pass
        elif message.get("method") == "snapshot":
            if (self.pending_snapshot is None and not self.stopping.is_set()
                    and self.camera.homekit.encoder != "local"):
                destination = self.path / "remote-snapshot.jpg"
                waiter = self.service.nodes.begin_snapshot(self.camera.id, destination)
                self.pending_snapshot = (message, waiter, time.monotonic() + 12)
                return
        elif message.get("method") == "acquire" and not self.stopping.is_set() and token not in self.leases:
            try:
                purpose = message.get("purpose", "encoder")
                resource = {"encoder": MediaResourceClass.TRANSCODE_PROCESS,
                            "relay": MediaResourceClass.RELAY,
                            "snapshot": MediaResourceClass.JPEG_ENCODER}.get(purpose)
                if resource is None:
                    raise RuntimeError("invalid media purpose")
                lease = self.service.media.acquire(MediaSessionRequest(
                    kind=MediaSessionKind.HOMEKIT, camera_id=self.camera.id,
                    source=self.camera.homekit.source,
                    resources={resource: 1}, metadata={"purpose": purpose},
                    owner_generation=self.service.generation,
                ), blocking=False)
                lease.set_phase("homekit_media")
                self.leases[token] = lease
                self._state(mediaCapacity="available")
                ok = True
            except RuntimeError:
                self._state(mediaCapacity="unavailable")
        self._reply(message, ok)

    def _reply(self, message: dict, ok: bool) -> None:
        self.process.stdin.write(json.dumps({"version": 1, "id": message.get("id"), "ok": ok}).encode() + b"\n")
        self.process.stdin.flush()

    def _poll_snapshot(self, cancel: bool = False) -> None:
        if self.pending_snapshot is None:
            return
        message, waiter, deadline = self.pending_snapshot
        if cancel or waiter[0].is_set() or time.monotonic() >= deadline:
            self.pending_snapshot = None
            self.service.nodes.end_snapshot(self.camera.id, waiter)
            if cancel:
                waiter[1].unlink(missing_ok=True)
            self._reply(message, not cancel and waiter[0].is_set() and waiter[1].is_file())

    def _terminate(self) -> None:
        if self.pending_snapshot is not None:
            _, waiter, _ = self.pending_snapshot
            self.service.nodes.end_snapshot(self.camera.id, waiter)
            self.pending_snapshot = None
        process = self.process
        if process is None:
            return
        # Signal the entire owned session so a crashed Node process cannot leave
        # FFmpeg alive. Reservations are released only after the group is killed.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=2)
        (self.path / "remote-snapshot.jpg").unlink(missing_ok=True)
        for stream in (process.stdin, process.stdout):
            if stream:
                stream.close()
        for lease in self.leases.values():
            lease.close("cancelled", "homekit_worker_stopped")
        self.leases.clear()
        self.process = None

    def _run(self) -> None:
        owner = None
        try:
            private_directory(self.service.directory)
            private_directory(self.path)
            # The lock is never deleted. flock releases ownership on crashes.
            fd = os.open(self.path / "owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            owner = os.fdopen(fd, "w")
            while True:
                try:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self._state(state="waiting", error="state_in_use")
                    if self.stopping.wait(1):
                        return
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind((self.config.homekit.bind, 0))
            except OSError:
                self._state(state="blocked", error="bind_address_unavailable")
                return
            version = subprocess.run([self.config.homekit.node_path, "--version"], capture_output=True, timeout=5, check=True)
            major = version.stdout.decode("ascii", "replace").strip().removeprefix("v").split(".")[0]
            if major not in homekit_build.SUPPORTED_NODE_MAJORS:
                self._state(state="blocked", error="node_version_unsupported")
                return
            encoders = subprocess.run([self.config.ffmpeg_path, "-hide_banner", "-encoders"], capture_output=True, timeout=5, check=True)
            if any(codec not in encoders.stdout for codec in (b"libopus", b"aac", b"mjpeg")):
                self._state(state="blocked", error="encoder_unavailable")
                return
            failures = 0
            while not self.stopping.is_set():
                if not self.service.camera_active(self.camera.id):
                    self._state(state="paused", error="camera_off")
                    self.stopping.wait(1)
                    continue
                revision = assignment_revision(self.config, self.camera)
                decision = self.service.nodes.decision(self.camera, revision)
                if decision not in {"local", "remote"}:
                    self._state(state="blocked" if decision != "waiting" else "starting", error=_GATE_ERRORS[decision])
                    self.stopping.wait(2)
                    continue
                remote = None if decision == "local" else self.service.nodes.remote_for(self.camera, revision)
                if decision == "remote" and remote is None:
                    self._state(state="starting", error="encoder_waiting")
                    self.stopping.wait(2)
                    continue
                release, build_problem = homekit_build.verified_release()
                if release is None:
                    self._state(state="blocked", error=build_problem)
                    self.service.ensure_worker_build()
                    self.stopping.wait(BUILD_RECHECK_SECONDS)
                    continue
                node_left = False
                try:
                    # Only this lock owner may remove a dead worker's stale socket.
                    (self.path / "control.sock").unlink(missing_ok=True)
                    for endpoint in self.path.glob("source-*.sock"):
                        if stat.S_ISSOCK(endpoint.lstat().st_mode):
                            endpoint.unlink()
                    env = {**os.environ, "DEBUG": "", "NODE_DEBUG": ""}
                    self.process = subprocess.Popen([self.config.homekit.node_path, str(release / "dist/src/camera.js")],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        start_new_session=True, env=env, umask=0o077, pass_fds=(owner.fileno(),))
                    settings = worker_settings(self.config, self.camera, remote)
                    settings.update(state=str(self.path.resolve()), ownerFd=owner.fileno())
                    self.process.stdin.write(json.dumps(settings).encode() + b"\n")
                    self.process.stdin.flush()
                    self._state(state="starting", error=None)
                    pending = b""
                    control_failures = 0
                    started_at = time.monotonic()
                    # Forgive failed control polls during local qualification.
                    # A successful exchange ends the grace period immediately.
                    startup_grace_until = started_at + LOCAL_STARTUP_GRACE_SECONDS if remote is None else None
                    poll_at = started_at + 1
                    while not self.stopping.is_set() and self.process.poll() is None and self.service.camera_active(self.camera.id):
                        self._poll_snapshot()
                        if any(lease.cancelled() for lease in self.leases.values()):
                            break
                        if select.select([self.process.stdout], [], [], 0.2)[0]:
                            chunk = os.read(self.process.stdout.fileno(), 16384)
                            if not chunk:
                                break
                            pending += chunk
                            if len(pending) > 32768:
                                raise RuntimeError("worker message too large")
                            while b"\n" in pending:
                                line, pending = pending.split(b"\n", 1)
                                # HAP may print a startup message; never log it or
                                # mistake it for the versioned admission protocol.
                                if line.startswith(b'{"version":'):
                                    self._admission(json.loads(line))
                        if time.monotonic() >= poll_at:
                            poll_at = time.monotonic() + 1
                            try:
                                snapshot = control(self.path, "status")
                                if remote is not None:
                                    encoder = self.service.nodes.encoder_status(self.camera)
                                    if encoder:
                                        snapshot = {**snapshot, "encoder": encoder}
                                    if self.service.nodes.decision(self.camera, revision) != "remote":
                                        node_left = True
                                        break
                                self._state(state="running", error=None, runtime=snapshot, paired=bool(snapshot.get("paired")))
                                if not snapshot.get("homeKitActive"):
                                    self.service.clear_motion(self.camera.id)
                                    self._poll_snapshot(cancel=True)
                                control(self.path, "motion", {"active": self.service.motion_active(self.camera.id)})
                                failures = 0
                                control_failures = 0
                                startup_grace_until = None
                            except (OSError, ValueError, RuntimeError):
                                self._state(state="starting", error="control_unavailable")
                                control_failures += 1
                                if startup_grace_until is not None:
                                    if time.monotonic() >= startup_grace_until:
                                        break
                                elif control_failures >= 3:
                                    break
                    self.service.clear_motion(self.camera.id)
                    if self.process.poll() == 42:
                        self._state(state="blocked", error="encoding_unavailable")
                        return
                    if node_left:
                        pass
                    elif not self.stopping.is_set():
                        self._state(state="restarting", error="worker_stopped")
                except (OSError, ValueError, RuntimeError):
                    self._state(state="restarting", error="worker_start_failed")
                finally:
                    self._terminate()
                if node_left:
                    continue
                failures += 1
                self.stopping.wait(min(30, 2 ** min(failures, 5)))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self._state(state="blocked", error="runtime_or_state_unavailable")
            LOGGER.warning("HomeKit camera %s could not start; inspect HomeKit admin status", self.camera.id)
        finally:
            self._terminate()
            if owner:
                owner.close()


class HomeKitService:
    def __init__(self, config, media: MediaSessionManager, generation: str, camera_active: Callable[[str], bool],
                 detection_active: Callable[[str], bool] | None = None, *,
                 incident_priority: Callable[[int], str | None] | None = None) -> None:
        self.config, self.media, self.generation, self.camera_active = config, media, generation, camera_active
        self.directory = Path(config.database_dir or config.storage_dir).resolve() / "homekit"
        self.lock = threading.RLock()
        self.workers: dict[str, CameraWorker] = {}
        self._draining: set[str] = set()
        self._closing = False
        # Keep independent deadlines so raising the minimum preserves qualifying motion.
        self.motion: dict[str, dict[str, float]] = {}
        self.incident_priority = incident_priority
        self._next_priority_warning = 0.0
        self.started = False
        self.operations = threading.RLock()
        self.detection_active = detection_active or camera_active
        self.nodes = NodeRegistry(self.directory)
        self.builder = homekit_build.AutoBuilder()

    def ensure_worker_build(self, *, force: bool = False) -> bool:
        with self.lock:
            config = self.config
            started = self.started
        with self.nodes.lock:
            enrolled = bool(self.nodes.nodes)
        if not force and not (started and (config.homekit.enabled or enrolled)):
            return False
        return self.builder.ensure(config.homekit.node_path, force=force)

    def start(self) -> None:
        with self.operations, self.lock:
            if self._closing:
                raise RuntimeError("HomeKit shutdown incomplete")
            if self.started:
                return
            if self.workers:
                raise RuntimeError("Close the incomplete HomeKit startup before retrying")
            self.nodes.reopen()
            self._start_workers(self.config)
            self.started = True
        self.ensure_worker_build()

    def _start_workers(self, config) -> None:
        if not config.homekit.enabled:
            return
        errors: list[Exception] = []
        for camera in config.cameras:
            if camera.homekit.enabled and camera.id not in self.workers:
                try:
                    self._start_worker(config, camera)
                except Exception as error:
                    errors.append(error)
        if errors:
            raise RuntimeError("HomeKit worker startup incomplete") from ExceptionGroup("worker startup", errors)

    def _start_worker(self, config, camera) -> None:
        worker = CameraWorker(self, config, camera)
        self.workers[camera.id] = worker
        try:
            worker.start()
        except Exception:
            self._draining.add(camera.id)
            raise

    def _drain_workers(self, workers: list[tuple[str, CameraWorker]]) -> list[Exception]:
        # The operation lock serializes replacements. Workers consult service
        # state while exiting, so never join one under the state lock.
        errors: list[Exception] = []
        for camera_id, worker in workers:
            with self.lock:
                self._draining.add(camera_id)
            try:
                worker.close()
            except Exception as error:
                errors.append(error)
            else:
                with self.lock:
                    self.workers.pop(camera_id)
                    self._draining.discard(camera_id)
        return errors

    def reconfigure(self, config, *, rollback: bool = False) -> None:
        with self.operations:
            self._reconfigure(config, rollback=rollback)
        self.ensure_worker_build()

    def _reconfigure(self, config, *, rollback: bool) -> None:
        def signature(app, camera):
            settings = camera.homekit.model_dump(exclude={"object_motion", "motion_min_priority"})
            return (app.homekit.bind, app.homekit.node_path, app.ffmpeg_path, app.capture_rtsp_transport,
                    camera.name, camera.source_url(camera.homekit.source), settings)
        with self.lock:
            if self._closing:
                raise RuntimeError("HomeKit shutdown incomplete")
            incoming = {camera.id: camera for camera in config.cameras}
            if not self.started:
                if self.workers:
                    raise RuntimeError("HomeKit startup incomplete")
                self._publish_config(config, incoming)
                return
            self.nodes.reopen()
            previous = self.config
            retiring = [(key, worker) for key, worker in self.workers.items()
                if key in self._draining or not config.homekit.enabled or key not in incoming
                or signature(worker.config, worker.camera) != signature(config, incoming[key])]
        errors = self._drain_workers(retiring)
        with self.lock:
            target = previous if errors and not rollback else config
            if rollback:
                # The outer transaction has already restored this desired
                # config, even if one residual prevents complete cutover.
                self._publish_config(target, incoming)
            try:
                self._start_workers(target)
            except Exception as error:
                if not errors:
                    raise
                errors.append(error)
            if errors:
                raise RuntimeError("HomeKit reconfiguration shutdown incomplete") from ExceptionGroup("worker replacement", errors)
            if not rollback:
                self._publish_config(target, incoming)

    @staticmethod
    def _motion_levels(camera) -> tuple[str, ...]:
        if not camera or not camera.homekit.enabled or not camera.homekit.object_motion:
            return ()
        return PRIORITY_LEVELS[PRIORITY_LEVELS.index(camera.homekit.motion_min_priority):]

    def _publish_config(self, config, cameras: dict) -> None:
        self.config = config
        for key, deadlines in list(self.motion.items()):
            allowed = self._motion_levels(cameras.get(key)) if config.homekit.enabled else ()
            self.motion[key] = {level: end for level, end in deadlines.items() if level in allowed}
            if not self.motion[key]:
                del self.motion[key]

    def close(self) -> None:
        with self.operations:
            self._close()

    def _close(self) -> None:
        with self.lock:
            self._closing = True
            self.started = False
            workers = list(self.workers.items())
        errors = self._drain_workers(workers)
        with self.lock:
            self.motion.clear()
        try:
            self.nodes.close()
        except Exception as error:
            errors.append(error)
        if errors:
            raise RuntimeError("HomeKit shutdown incomplete") from ExceptionGroup("HomeKit shutdown", errors)
        with self.lock:
            self._closing = False

    def observe_objects(self, payload: dict) -> None:
        if not self.config.homekit.enabled:
            return
        # Do not replay stored detections, manual reviews, or stale source events.
        if payload.get("historical") or str(payload.get("source") or "").startswith("manual"):
            return
        if not isinstance(payload.get("timestamp"), str):
            return
        try:
            observed = datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00"))
            if observed.tzinfo is None:
                return
            age = datetime.now(timezone.utc).timestamp() - observed.timestamp()
        except (ValueError, KeyError, TypeError):
            return
        objects = payload.get("incident_objects")
        if objects is None:
            objects = payload.get("objects") or []
        if not isinstance(objects, list) or not 0 <= age <= 30 or not any(isinstance(item, dict) and item.get("label")
                and item.get("incident_eligible") is not False for item in objects):
            return
        camera_id = str(payload.get("camera_id") or "")
        if not self.camera_active(camera_id) or not self.detection_active(camera_id):
            return
        config = self.config
        camera = next((camera for camera in config.cameras if camera.id == camera_id), None)
        allowed = self._motion_levels(camera)
        if not allowed:
            return
        # Read the committed incident outside the service lock. A later look can
        # promote the same incident, so resolve its priority on every detection.
        priority = payload.get("priority")
        if self.incident_priority and payload.get("event_id"):
            try:
                priority = self.incident_priority(int(payload["event_id"]))
            except (sqlite3.Error, TypeError, ValueError, OverflowError):
                now = time.monotonic()
                if now >= self._next_priority_warning:
                    self._next_priority_warning = now + 30
                    LOGGER.warning("HomeKit motion skipped for %s: incident priority unavailable", camera_id, exc_info=True)
                return
        if priority is None:
            # A first live look may have no incident yet, or only an unranked
            # motion notice. Only Low accepts every possible refinement. The
            # recorded pass publishes again with its own eligibility and rank.
            provisional = any(isinstance(item, dict) and item.get("provisional_detection") for item in objects)
            priority = "low" if provisional else "normal"
        with self.lock:
            if self.config is not config:
                camera = next((camera for camera in self.config.cameras if camera.id == camera_id), None)
                allowed = self._motion_levels(camera)
            if self.config.homekit.enabled and priority in allowed:
                self.motion.setdefault(camera_id, {})[priority] = time.monotonic() + 10

    def clear_motion(self, camera_id: str) -> None:
        with self.lock:
            self.motion.pop(camera_id, None)

    def motion_active(self, camera_id: str) -> bool:
        if not self.camera_active(camera_id) or not self.detection_active(camera_id):
            self.clear_motion(camera_id)
            return False
        with self.lock:
            return max(self.motion.get(camera_id, {}).values(), default=0) > time.monotonic()

    def remove_encoder(self, node_id: str) -> None:
        with self.operations, self.lock:
            assigned = [camera.id for camera in self.config.cameras if camera.homekit.encoder == node_id]
            self.nodes.remove(node_id, assigned)

    def claim_encoder_upload(
        self, node: dict, camera_id: str, tier: str, revision: str,
    ) -> EncoderUploadClaim | None:
        with self.lock:
            return self.nodes.claim_feed(node, camera_id, tier, self.node_assignments(), revision)

    def write_encoder_upload(
        self, node: dict, camera_id: str, tier: str, claim: EncoderUploadClaim, data: bytes,
    ) -> bool:
        # Recheck the live assignment for every chunk received from the encoder.
        with self.lock:
            return self.nodes.write_upload(node, camera_id, tier, claim, data, self.node_assignments())

    def release_encoder_upload(self, camera_id: str, tier: str, claim: EncoderUploadClaim) -> None:
        self.nodes.release_upload(camera_id, tier, claim)

    def accept_encoder_snapshot(self, node: dict, camera_id: str, data: bytes, request_id: str) -> bool:
        with self.lock:
            return self.nodes.accept_snapshot(node, camera_id, data, self.node_assignments(), request_id)

    def node_assignments(self) -> list[dict]:
        with self.lock:
            config = self.config
        if not config.homekit.enabled:
            return []
        assignments = []
        for camera in config.cameras:
            encoder = camera.homekit.encoder or "local"
            if not camera.homekit.enabled or encoder == "local" or not self.camera_active(camera.id):
                continue
            with self.nodes.lock:
                node = self.nodes.nodes.get(encoder)
                hardware = node.get("hardware") if node else ""
            if hardware == "qsv" or (hardware == "software" and camera.homekit.allow_software_encoding):
                assignments.append({"id": camera.id, "encoder": encoder,
                    "url": camera.source_url(camera.homekit.source), "audio": bool(camera.homekit.audio),
                    "transport": config.capture_rtsp_transport,
                    "allowSoftwareEncoding": bool(camera.homekit.allow_software_encoding),
                    "revision": assignment_revision(config, camera)})
        return assignments

    def status(self) -> dict:
        with self.lock:
            config = self.config
            status = {"enabled": config.homekit.enabled, "experimental": True,
                "nodeError": self.nodes.error,
                "cameras": [
                {"id": camera.id, "name": camera.name, "enabled": camera.homekit.enabled,
                 "encoder": camera.homekit.encoder,
                 **self._worker_status(camera)}
                for camera in config.cameras
            ]}
        status["nodes"] = self.nodes.public_status(config.cameras)
        status["workerBuild"] = homekit_build.verify()
        status["workerBuildJob"] = self.builder.status()
        return status

    def _worker_status(self, camera) -> dict:
        worker = self.workers.get(camera.id)
        if camera.id in self._draining:
            return {"state": "stopping", "paired": None, "port": camera_port(worker.camera) if worker else None}
        return worker.status() if worker else {"state": "disabled", "paired": None, "port": camera_port(camera)}

    def pairing(self, camera_id: str) -> dict:
        with self.lock:
            worker = None if camera_id in self._draining or self._closing else self.workers.get(camera_id)
        if worker is None or worker.status().get("state") != "running":
            raise RuntimeError("Enable this camera and wait for HomeKit to start")
        return control(worker.path, "pairing")

    def reset_pairing(self, camera_id: str) -> None:
        with self.operations:
            self._reset_pairing(camera_id)

    def _reset_pairing(self, camera_id: str) -> None:
        with self.lock:
            if self._closing:
                raise RuntimeError("HomeKit shutdown incomplete")
            camera = next((camera for camera in self.config.cameras if camera.id == camera_id), None)
            worker = self.workers.get(camera_id)
        if (not self.started or not self.config.homekit.enabled or camera is None
                or not camera.homekit.enabled or worker is None or camera_id in self._draining):
            raise RuntimeError("Enable this camera before resetting its pairing")
        errors = self._drain_workers([(camera_id, worker)])
        if errors:
            raise RuntimeError("HomeKit worker shutdown incomplete") from errors[0]
        try:
            private_directory(worker.path)
            fd = os.open(worker.path / "owner.lock", os.O_RDWR | os.O_NOFOLLOW)
            with os.fdopen(fd, "r+") as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                hap = worker.path / "hap"
                if hap.exists():
                    private_directory(hap)
                    shutil.rmtree(hap)
                (worker.path / "identity.json").unlink(missing_ok=True)
        finally:
            # A rejected reset must still restore supervision of the old identity.
            with self.lock:
                self.motion.pop(camera_id, None)
                self._start_worker(self.config, camera)
