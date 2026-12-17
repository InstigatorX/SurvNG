from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from survng.app.operations_routes import (
    OperationsRouteDependencies,
    create_operations_router,
)
from survng.app.product_update import (
    ProductUpdateService,
    _describe_update_failure,
    _format_git_failure,
    _git_command,
    resolve_repo_root,
)

def _endpoint(router, path: str, method: str):
    return next(
        route.endpoint
        for route in router.routes
        if route.path == path and method in route.methods
    )


def _router(*, request_server_restart: Mock | None = None, product_update: Mock | None = None):
    return create_operations_router(OperationsRouteDependencies(
        get_manager=Mock(),
        manager_lock=threading.RLock(),
        log_rows=lambda: (),
        storage_maintenance=Mock(),
        request_server_restart=request_server_restart or Mock(),
        product_update=product_update or Mock(),
    ))


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _init_survng_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "SurvNG"
    repo.mkdir()
    (repo / "survng").mkdir()
    (repo / "survng" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "requirements.txt").write_text("# test\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", "survng", "requirements.txt")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "branch", "-M", "main")
    return repo


def test_restart_server_returns_scheduled_restart() -> None:
    request_restart = Mock(return_value={
        "ok": True,
        "status": "restart_scheduled",
        "instance_id": "old-instance",
    })

    result = _endpoint(
        _router(request_server_restart=request_restart),
        "/api/system/restart",
        "POST",
    )()

    assert result["status"] == "restart_scheduled"
    request_restart.assert_called_once_with()


def test_restart_server_reports_restart_safety_conflict() -> None:
    request_restart = Mock(side_effect=RuntimeError("storage repair is active"))

    with pytest.raises(HTTPException) as raised:
        _endpoint(
            _router(request_server_restart=request_restart),
            "/api/system/restart",
            "POST",
        )()

    assert raised.value.status_code == 409
    assert raised.value.detail == "storage repair is active"


def test_product_update_status_route_returns_service_payload() -> None:
    product_update = Mock()
    product_update.status.return_value = {
        "deployment_mode": "native_git",
        "can_update": False,
        "behind_count": 0,
        "message": "SurvNG is up to date with the remote branch.",
    }

    result = _endpoint(
        _router(product_update=product_update),
        "/api/system/update",
        "GET",
    )(refresh_remote=True)

    assert result["deployment_mode"] == "native_git"
    product_update.status.assert_called_once_with(refresh_remote=True, branch=None)


def test_product_update_start_route_reports_conflict() -> None:
    product_update = Mock()
    product_update.start.side_effect = RuntimeError("No product update is available")

    with pytest.raises(HTTPException) as raised:
        _endpoint(
            _router(product_update=product_update),
            "/api/system/update",
            "POST",
        )()

    assert raised.value.status_code == 409
    assert raised.value.detail == "No product update is available"


def test_product_update_start_route_passes_branch() -> None:
    product_update = Mock()
    product_update.start.return_value = {"status": "running", "target_branch": "develop"}
    from survng.app.operations_routes import ProductUpdateRequest

    result = _endpoint(
        _router(product_update=product_update),
        "/api/system/update",
        "POST",
    )(ProductUpdateRequest(branch="develop"))

    assert result["status"] == "running"
    product_update.start.assert_called_once_with(branch="develop")


def test_resolve_repo_root_finds_survng_checkout(tmp_path: Path) -> None:
    repo = _init_survng_repo(tmp_path)
    assert resolve_repo_root(repo / "survng") == repo.resolve()


def test_git_commands_allow_survng_checkout_safe_directory(tmp_path: Path) -> None:
    repo = _init_survng_repo(tmp_path)
    command = _git_command(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    assert command[1:3] == ["-c", f"safe.directory={repo}"]
    assert command[-3:] == ["rev-parse", "--abbrev-ref", "HEAD"]


def test_format_git_failure_prefers_stderr_and_ownership_guidance() -> None:
    error = subprocess.CalledProcessError(
        128,
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        stderr="fatal: detected dubious ownership in repository at '/root/SurvNG'\n",
    )
    assert "ownership" in _format_git_failure(error).lower()

    missing = FileNotFoundError("git")
    assert "not installed" in _format_git_failure(missing).lower()


def test_describe_update_failure_names_command_and_redacts_url_credentials() -> None:
    error = subprocess.CalledProcessError(
        128,
        ["/usr/bin/git", "-c", "safe.directory=/srv/SurvNG", "fetch", "--prune", "origin"],
        stderr=(
            "hint: ignored\n"
            "fatal: unable to access 'https://user:s3cret@example.com/SurvNG.git/'\n"
        ),
    )
    message = _describe_update_failure(error)
    assert message.startswith("git fetch --prune origin exited with status 128: fatal:")
    assert "s3cret" not in message and "user:" not in message
    assert "https://***@example.com/SurvNG.git/" in message
    assert _describe_update_failure(RuntimeError("pip failed")) == "pip failed"


def test_product_update_status_reports_behind_commits(tmp_path: Path) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")

    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    (work / "survng" / "marker.txt").write_text("next\n", encoding="utf-8")
    _git(work, "add", "survng/marker.txt")
    _git(work, "commit", "-m", "next change")
    _git(work, "push", "origin", "main")

    service = ProductUpdateService(repo_root=repo)
    status = service.status(refresh_remote=True)

    assert status["deployment_mode"] == "native_git"
    assert status["behind_count"] == 1
    assert status["can_update"] is True
    assert status["target_branch"] == "main"
    assert "main" in status["branches"]
    assert status["commits_behind"][0]["subject"] == "next change"


def test_product_update_status_supports_selected_branch(tmp_path: Path) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")

    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-b", "develop")
    (work / "survng" / "develop.txt").write_text("develop\n", encoding="utf-8")
    _git(work, "add", "survng/develop.txt")
    _git(work, "commit", "-m", "develop change")
    _git(work, "push", "origin", "develop")

    service = ProductUpdateService(repo_root=repo)
    status = service.status(refresh_remote=True, branch="develop")

    assert status["branch"] == "main"
    assert status["target_branch"] == "develop"
    assert status["needs_checkout"] is True
    assert status["can_update"] is True
    assert "develop" in status["branches"]
    assert status["behind_count"] == 1
    assert status["commits_behind"][0]["subject"] == "develop change"
    assert "develop" in status["message"]


def test_product_update_discovers_branches_from_single_branch_clone(tmp_path: Path) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))

    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-b", "v1.2")
    (work / "survng" / "v12.txt").write_text("v1.2\n", encoding="utf-8")
    _git(work, "add", "survng/v12.txt")
    _git(work, "commit", "-m", "v1.2 change")
    _git(work, "push", "origin", "v1.2")

    single = tmp_path / "single"
    _git(tmp_path, "clone", "--branch", "main", "--single-branch", str(bare), str(single))
    assert "v1.2" not in _git(single, "branch", "-r")

    service = ProductUpdateService(repo_root=single)
    status = service.status(refresh_remote=True, branch="v1.2")

    assert "v1.2" in status["branches"]
    assert status["target_branch"] == "v1.2"
    assert status["needs_checkout"] is True
    assert status["can_update"] is True
    assert status["behind_count"] >= 1


def test_product_update_start_checks_out_selected_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")

    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-b", "develop")
    (work / "survng" / "develop.txt").write_text("develop\n", encoding="utf-8")
    _git(work, "add", "survng/develop.txt")
    _git(work, "commit", "-m", "develop change")
    _git(work, "push", "origin", "develop")

    restart = Mock(return_value={"ok": True, "status": "restart_scheduled", "instance_id": "abc"})
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart)
    real_run = subprocess.run
    real_which = shutil.which

    def fake_run(command, **kwargs):
        cmd = [str(part) for part in command]
        if len(cmd) >= 4 and cmd[1:4] == ["-m", "pip", "install"]:
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        if Path(cmd[0]).name == "npm":
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr("survng.app.product_update.subprocess.run", fake_run)
    monkeypatch.setattr(
        "survng.app.product_update.shutil.which",
        lambda name: None if name == "npm" else real_which(name),
    )
    monkeypatch.setattr("survng.app.product_update.time.sleep", lambda _seconds: None)

    started = service.start(branch="develop")
    assert started["status"] == "running"

    for _ in range(200):
        status = service.status(refresh_remote=False, branch="develop")
        if status["status"] in {"restarting", "complete", "failed"}:
            break
        threading.Event().wait(0.05)
    status = service.status(refresh_remote=False, branch="develop")
    assert status["status"] == "restarting", status
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "develop"
    assert (repo / "survng" / "develop.txt").read_text(encoding="utf-8") == "develop\n"
    restart.assert_called_once_with()


def test_product_update_status_poll_does_not_lock_or_rewrite_index(tmp_path: Path) -> None:
    # Status is polled while the update worker runs `git switch`/`git pull`,
    # which must create .git/index.lock. A plain `git status` refreshes stale
    # stat data by taking that lock and rewriting the index, so a concurrent
    # poll could make the worker's checkout fail with exit 128
    # ("Unable to create '.git/index.lock': File exists").
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")

    # Make the index's cached stat data stale without changing content, so a
    # locking `git status` would deterministically rewrite the index.
    tracked = repo / "requirements.txt"
    old_ns = tracked.stat().st_mtime_ns - 10_000_000_000
    os.utime(tracked, ns=(old_ns, old_ns))
    index = repo / ".git" / "index"
    before = (index.stat().st_ino, index.stat().st_mtime_ns, index.read_bytes())

    status = ProductUpdateService(repo_root=repo).status(refresh_remote=False)

    assert status["dirty"] is False
    assert status["can_check"] is True
    after = (index.stat().st_ino, index.stat().st_mtime_ns, index.read_bytes())
    assert after == before
    assert not (repo / ".git" / "index.lock").exists()


def test_product_update_failure_reports_git_command_and_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")

    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-b", "develop")
    (work / "survng" / "develop.txt").write_text("develop\n", encoding="utf-8")
    _git(work, "add", "survng/develop.txt")
    _git(work, "commit", "-m", "develop change")
    _git(work, "push", "origin", "develop")

    service = ProductUpdateService(repo_root=repo, request_server_restart=Mock())
    real_run = subprocess.run
    lock = repo / ".git" / "index.lock"

    def fake_run(command, **kwargs):
        cmd = [str(part) for part in command]
        if "switch" in cmd and threading.current_thread().name == "product-update":
            # Simulate another Git process holding the index lock.
            lock.write_text("", encoding="utf-8")
            try:
                return real_run(command, **kwargs)
            finally:
                lock.unlink()
        return real_run(command, **kwargs)

    monkeypatch.setattr("survng.app.product_update.subprocess.run", fake_run)

    service.start(branch="develop")
    for _ in range(200):
        status = service.status(refresh_remote=False, branch="develop")
        if status["status"] in {"restarting", "complete", "failed"}:
            break
        threading.Event().wait(0.05)

    assert status["status"] == "failed", status
    error = status["job"]["error"]
    assert "git switch --create develop --track origin/develop" in error
    assert "128" in error
    assert "index.lock" in error and "File exists" in error
    assert "safe.directory" not in error


def test_product_update_start_fast_forwards_and_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")

    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    (work / "survng" / "marker.txt").write_text("next\n", encoding="utf-8")
    _git(work, "add", "survng/marker.txt")
    _git(work, "commit", "-m", "next change")
    _git(work, "push", "origin", "main")

    restart = Mock(return_value={"ok": True, "status": "restart_scheduled", "instance_id": "abc"})
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart)
    real_run = subprocess.run
    real_which = shutil.which

    def fake_run(command, **kwargs):
        cmd = [str(part) for part in command]
        if len(cmd) >= 4 and cmd[1:4] == ["-m", "pip", "install"]:
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        if Path(cmd[0]).name == "npm":
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr("survng.app.product_update.subprocess.run", fake_run)
    monkeypatch.setattr(
        "survng.app.product_update.shutil.which",
        lambda name: None if name == "npm" else real_which(name),
    )
    monkeypatch.setattr("survng.app.product_update.time.sleep", lambda _seconds: None)

    started = service.start()
    assert started["status"] == "running"

    for _ in range(200):
        status = service.status(refresh_remote=False)
        if status["status"] in {"restarting", "complete", "failed"}:
            break
        threading.Event().wait(0.05)
    status = service.status(refresh_remote=False)
    assert status["status"] == "restarting", status
    assert (repo / "survng" / "marker.txt").read_text(encoding="utf-8") == "next\n"
    restart.assert_called_once_with()


@pytest.mark.parametrize("build_exit", [0, 1])
@pytest.mark.parametrize("legacy_build", [True, False])
def test_product_update_rebuilds_homekit_worker_without_failing_the_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_exit: int, legacy_build: bool,
) -> None:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")
    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    (work / "survng" / "marker.txt").write_text("next\n", encoding="utf-8")
    _git(work, "add", "survng/marker.txt")
    _git(work, "commit", "-m", "next change")
    _git(work, "push", "origin", "main")
    # This install built the worker before, so the update must rebuild it.
    (repo / "survng" / "app").mkdir()
    (repo / "survng" / "app" / "homekit_build.py").touch()
    worker = repo / "homekit-worker"
    if legacy_build:
        (worker / "dist").mkdir(parents=True)
    else:
        releases = worker / ".releases"
        (releases / "previous").mkdir(parents=True)
        (releases / "current").symlink_to("previous", target_is_directory=True)

    restart = Mock(return_value={"ok": True, "status": "restart_scheduled"})
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart,
        homekit_node_path=lambda: "/opt/node24/bin/node")
    builds: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(command, **kwargs):
        cmd = [str(part) for part in command]
        if len(cmd) >= 4 and cmd[1:4] == ["-m", "pip", "install"]:
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        if cmd[1:3] == ["-m", "survng.app.homekit_build"]:
            builds.append(cmd)
            assert kwargs["cwd"] == repo
            if build_exit:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="Node.js 24 or 26 was not found")
            return subprocess.CompletedProcess(command, 0, stdout="HomeKit worker built (abc)\n", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr("survng.app.product_update.subprocess.run", fake_run)
    monkeypatch.setattr("survng.app.product_update.time.sleep", lambda _seconds: None)

    service.start()
    for _ in range(200):
        status = service.status(refresh_remote=False)
        if status["status"] in {"restarting", "complete", "failed"}:
            break
        threading.Event().wait(0.05)
    status = service.status(refresh_remote=False)

    assert status["status"] == "restarting", status
    restart.assert_called_once_with()
    assert builds == [[builds[0][0], "-m", "survng.app.homekit_build", "--root", str(repo / "homekit-worker"),
        "--if-present", "--node", "/opt/node24/bin/node"]]
    warnings = status["job"].get("warnings") or []
    if build_exit:
        assert len(warnings) == 1 and "need a current release" in warnings[0] and "Node.js 24 or 26" in warnings[0]
    else:
        assert warnings == []
        assert "HomeKit worker built (abc)" in status["job"]["log"]


def test_product_update_skips_homekit_build_for_installs_without_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_survng_repo(tmp_path)
    (repo / "survng" / "app").mkdir()
    (repo / "survng" / "app" / "homekit_build.py").touch()
    service = ProductUpdateService(repo_root=repo)
    monkeypatch.setattr("survng.app.product_update.subprocess.run",
        Mock(side_effect=AssertionError("no build expected")))
    service._build_homekit_worker(repo)


def test_product_update_skips_homekit_build_after_switch_to_older_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_survng_repo(tmp_path)
    (repo / "homekit-worker" / "dist").mkdir(parents=True)
    service = ProductUpdateService(repo_root=repo)
    monkeypatch.setattr("survng.app.product_update.subprocess.run",
        Mock(side_effect=AssertionError("this checkout has no builder")))
    service._build_homekit_worker(repo)


def _current_checkout_with_stale_worker(tmp_path: Path) -> Path:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")
    _git(repo, "branch", "--set-upstream-to=origin/main", "main")
    # A build left behind by a failed or skipped rebuild (no manifest).
    (repo / "survng" / "app").mkdir()
    (repo / "survng" / "app" / "homekit_build.py").touch()
    (repo / "homekit-worker" / "dist").mkdir(parents=True)
    return repo


def test_up_to_date_checkout_offers_a_homekit_worker_rebuild(tmp_path: Path) -> None:
    repo = _current_checkout_with_stale_worker(tmp_path)
    service = ProductUpdateService(repo_root=repo)
    status = service.status(refresh_remote=False)
    assert status["behind_count"] == 0
    assert status["homekit_rebuild"] == "worker_build_stale"
    assert status["can_update"] is True
    assert "HomeKit worker build is not current" in status["message"]


@pytest.mark.parametrize("build_exit", [0, 1])
def test_homekit_rebuild_job_only_builds_and_reports_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_exit: int,
) -> None:
    repo = _current_checkout_with_stale_worker(tmp_path)
    restart = Mock()
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart)
    real_run = subprocess.run
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        cmd = [str(part) for part in command]
        if cmd[1:3] == ["-m", "survng.app.homekit_build"]:
            commands.append(cmd)
            if build_exit:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="HAP download refused")
            return subprocess.CompletedProcess(command, 0, stdout="HomeKit worker built (abc)\n", stderr="")
        if cmd[1:3] == ["-m", "pip"] or Path(cmd[0]).name == "npm":
            pytest.fail(f"a rebuild-only job must not run {cmd}")
        return real_run(command, **kwargs)

    monkeypatch.setattr("survng.app.product_update.subprocess.run", fake_run)
    service.start()
    for _ in range(200):
        status = service.status(refresh_remote=False)
        if status["status"] in {"restarting", "complete", "failed"}:
            break
        threading.Event().wait(0.05)

    assert len(commands) == 1
    restart.assert_not_called()
    if build_exit:
        assert status["status"] == "failed"
        assert "HAP download refused" in status["job"]["error"]
    else:
        assert status["status"] == "complete"
        assert status["job"]["phase"] == "HomeKit worker rebuilt"


def _repo_one_commit_behind(tmp_path: Path) -> Path:
    repo = _init_survng_repo(tmp_path)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "fetch", "origin")
    work = tmp_path / "publisher"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    (work / "survng" / "marker.txt").write_text("next\n", encoding="utf-8")
    _git(work, "add", "survng/marker.txt")
    _git(work, "commit", "-m", "next change")
    _git(work, "push", "origin", "main")
    return repo


def _skip_dependency_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run
    real_which = shutil.which

    def fake_run(command, **kwargs):
        cmd = [str(part) for part in command]
        if len(cmd) >= 4 and cmd[1:4] == ["-m", "pip", "install"]:
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr("survng.app.product_update.subprocess.run", fake_run)
    monkeypatch.setattr(
        "survng.app.product_update.shutil.which",
        lambda name: None if name == "npm" else real_which(name),
    )
    monkeypatch.setattr("survng.app.product_update.time.sleep", lambda _seconds: None)


def _wait_for_job(service: ProductUpdateService) -> dict:
    for _ in range(200):
        status = service.status(refresh_remote=False)
        if status["status"] not in {"running"}:
            return status
        threading.Event().wait(0.05)
    return service.status(refresh_remote=False)


def test_native_update_is_unavailable_when_survng_cannot_restart_itself(tmp_path: Path) -> None:
    repo = _repo_one_commit_behind(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    restart = Mock()
    service = ProductUpdateService(
        repo_root=repo,
        request_server_restart=restart,
        restart_unavailable_reason=lambda: "No service manager supervises SurvNG.",
    )

    status = service.status(refresh_remote=True)
    assert status["behind_count"] == 1
    assert status["can_update"] is False
    assert status["message"].endswith(
        "Updating from here is unavailable: No service manager supervises SurvNG."
    )
    with pytest.raises(RuntimeError, match="No service manager supervises SurvNG"):
        service.start()
    assert service.status()["status"] == "idle"
    assert _git(repo, "rev-parse", "HEAD") == head
    restart.assert_not_called()


def test_an_update_whose_restart_fails_reports_it_is_installed_and_needs_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo_one_commit_behind(tmp_path)
    _skip_dependency_installs(monkeypatch)
    restart = Mock(side_effect=RuntimeError("SurvNG is already restarting or shutting down"))
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart)

    service.start()
    status = _wait_for_job(service)

    assert status["status"] == "restart_required", status
    assert (repo / "survng" / "marker.txt").is_file()
    error = status["job"]["error"]
    assert "is installed" in error and "already restarting" in error
    assert "Restart SurvNG to finish the update" in error
    assert status["message"] == error
    restart.assert_called_once_with()
    # Not stuck: a new job is not refused as "already running".
    with pytest.raises(RuntimeError) as refused:
        service.start()
    assert "already running" not in str(refused.value)


def test_a_restart_abandoned_after_it_was_scheduled_reports_restart_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo_one_commit_behind(tmp_path)
    _skip_dependency_installs(monkeypatch)
    restart = Mock(return_value={"ok": True, "status": "restart_scheduled", "instance_id": "abc"})
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart)

    service.restart_failed("not for an idle job")
    assert service.status()["status"] == "idle"

    service.start()
    assert _wait_for_job(service)["status"] == "restarting"
    # The restart thread gave up, e.g. the managed server was detached.
    service.restart_failed("the managed server was detached before the restart")

    status = service.status(refresh_remote=False)
    assert status["status"] == "restart_required"
    assert service._restart_deadline is None
    error = status["job"]["error"]
    assert "is installed" in error
    assert "itself: the managed server was detached before the restart. Restart SurvNG" in error
    with pytest.raises(RuntimeError) as refused:
        service.start()
    assert "already running" not in str(refused.value)


def test_a_restart_that_never_happens_stops_blocking_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from survng.app import product_update

    repo = _repo_one_commit_behind(tmp_path)
    _skip_dependency_installs(monkeypatch)
    restart = Mock(return_value={"ok": True, "status": "restart_scheduled", "instance_id": "abc"})
    service = ProductUpdateService(repo_root=repo, request_server_restart=restart)

    service.start()
    assert _wait_for_job(service)["status"] == "restarting"
    with pytest.raises(RuntimeError, match="already running"):
        service.start()

    # The process was not replaced within the deadline.
    assert service._restart_deadline is not None
    assert service._restart_deadline - product_update.time.monotonic() > 60
    service._restart_deadline = product_update.time.monotonic() - 1
    status = service.status(refresh_remote=False)
    assert status["status"] == "restart_required"
    assert "did not restart" in status["job"]["error"]
    with pytest.raises(RuntimeError) as refused:
        service.start()
    assert "already running" not in str(refused.value)
