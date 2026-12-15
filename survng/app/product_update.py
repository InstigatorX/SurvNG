"""Git-backed product update status and apply jobs for native checkouts."""

from __future__ import annotations

import copy
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import homekit_build


LOGGER = logging.getLogger(__name__)
DEFAULT_REMOTE = "origin"
DEFAULT_BRANCH = "main"
FETCH_TIMEOUT_SECONDS = 120.0
PULL_TIMEOUT_SECONDS = 180.0
PIP_TIMEOUT_SECONDS = 900.0
FRONTEND_TIMEOUT_SECONDS = 900.0
HELPER_TIMEOUT_SECONDS = 3600.0
# A successful restart replaces this process (and this state) well within this
# time: the graceful drain plus process_exit's 60 s budget, then the
# supervisor's restart delay. Still "restarting" afterwards means it failed.
RESTART_STATUS_DEADLINE_SECONDS = 300.0
MAX_COMMIT_PREVIEW = 12
_URL_USERINFO = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_repo_root(start: Path | None = None) -> Path | None:
    """Return the SurvNG git checkout root, or None when unavailable."""
    candidates: list[Path] = []
    env_root = os.environ.get("SURVNG_REPO_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root).expanduser())
    if start is not None:
        candidates.append(start)
    candidates.append(Path.cwd())
    # survng/app/product_update.py -> repository root
    candidates.append(Path(__file__).resolve().parents[2])

    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        for path in (resolved, *resolved.parents):
            if path in seen:
                continue
            seen.add(path)
            if _looks_like_survng_checkout(path) and _git_is_work_tree(path):
                return path
    return None


def _looks_like_survng_checkout(path: Path) -> bool:
    return (path / ".git").exists() and (path / "survng").is_dir()


def _git_executable() -> str | None:
    return shutil.which("git")


def _git_command(repo_root: Path, args: Sequence[str]) -> list[str]:
    git = _git_executable()
    if git is None:
        raise FileNotFoundError("git")
    # SurvNG owns this checkout path; allow the service user to inspect it even
    # when directory ownership does not match the process user.
    return [
        git,
        "-c",
        f"safe.directory={repo_root}",
        *args,
    ]


def _git_is_work_tree(repo_root: Path) -> bool:
    try:
        completed = subprocess.run(
            _git_command(repo_root, ["rev-parse", "--is-inside-work-tree"]),
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and completed.stdout.strip() == "true"


def _format_git_failure(error: BaseException) -> str:
    if isinstance(error, FileNotFoundError):
        return "Git is not installed or not on PATH for the SurvNG service."
    if isinstance(error, subprocess.TimeoutExpired):
        return "Git timed out while inspecting the SurvNG checkout."
    if isinstance(error, subprocess.CalledProcessError):
        detail = (error.stderr or error.stdout or "").strip() or str(error)
        lines = [line.strip() for line in detail.splitlines() if line.strip()]
        detail = lines[-1] if lines else str(error)
        if detail.lower().startswith("fatal: "):
            detail = detail[7:]
        lowered = detail.lower()
        if "dubious ownership" in lowered:
            return (
                "Git blocked the SurvNG checkout due to directory ownership. "
                "Fix checkout ownership for the service user, or set SURVNG_REPO_ROOT."
            )
        if "not a git repository" in lowered:
            return (
                "SurvNG could not open a valid Git checkout. Set SURVNG_REPO_ROOT "
                "to the repository root that contains .git and survng/."
            )
        return detail
    return str(error)


def _run_git(
    repo_root: Path,
    args: Sequence[str],
    *,
    timeout: float,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _git_command(repo_root, args),
        cwd=repo_root,
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _describe_update_failure(error: BaseException) -> str:
    """Return an update-job error that names the failed Git command and its stderr."""
    if not isinstance(error, subprocess.CalledProcessError):
        return str(error)
    command = [str(part) for part in (error.cmd or [])]
    # Drop the git executable and the `-c safe.directory=<path>` prefix added
    # by _git_command; keep the subcommand and its arguments.
    args = command[1:]
    if len(args) >= 2 and args[0] == "-c" and args[1].startswith("safe.directory="):
        args = args[2:]
    output = error.stderr or error.stdout or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    detail = next(
        (line for line in lines if line.startswith(("fatal:", "error:"))),
        lines[-1] if lines else "",
    )
    summary = f"git {' '.join(args)} exited with status {error.returncode}"
    if detail:
        summary = f"{summary}: {detail}"
    # Never surface URL credentials (https://user:token@host/...).
    return _URL_USERINFO.sub(r"\1***@", summary)[:500]


def _git_output(repo_root: Path, args: Sequence[str], *, timeout: float = 30.0) -> str:
    return _run_git(repo_root, args, timeout=timeout).stdout.strip()


def _baked_version() -> dict[str, str]:
    sha = os.environ.get("SURVNG_GIT_SHA", "").strip()
    if not sha:
        marker = Path("/app/SURVNG_GIT_SHA")
        if marker.is_file():
            try:
                sha = marker.read_text(encoding="utf-8").strip()
            except OSError:
                sha = ""
    short = sha[:12] if sha else ""
    return {"sha": sha, "short_sha": short}


def _deployment_mode(repo_root: Path | None) -> str:
    if os.environ.get("SURVNG_CONFIG_PATH", "").startswith("/config"):
        return "docker"
    if Path("/.dockerenv").exists():
        return "docker"
    if repo_root is not None:
        return "native_git"
    return "unavailable"


def _parse_commits(log_text: str) -> list[dict[str, str]]:
    commits: list[dict[str, str]] = []
    for line in log_text.splitlines():
        sha, separator, subject = line.partition(" ")
        if not separator:
            continue
        commits.append({"sha": sha, "subject": subject.strip()})
    return commits


def _parse_left_right_counts(counts: str) -> tuple[int, int]:
    ahead_text, _, behind_text = counts.partition("\t")
    if not behind_text:
        ahead_text, _, behind_text = counts.partition(" ")
    return int(ahead_text or "0"), int(behind_text or "0")


def _normalize_branch_name(branch: str | None) -> str | None:
    if branch is None:
        return None
    value = branch.strip()
    if not value or value in {".", ".."}:
        return None
    if value.startswith("-") or "\\" in value or "\x00" in value:
        return None
    if any(part == ".." for part in value.split("/")):
        return None
    if not all(ch.isalnum() or ch in "._/-" for ch in value):
        return None
    return value


def _list_remote_branches(repo_root: Path, *, remote: str = DEFAULT_REMOTE) -> list[str]:
    refs = _git_output(
        repo_root,
        [
            "for-each-ref",
            "--format=%(refname:strip=3)",
            f"refs/remotes/{remote}/",
        ],
    )
    branches: list[str] = []
    seen: set[str] = set()
    for line in refs.splitlines():
        name = line.strip()
        if not name or name == "HEAD" or name in seen:
            continue
        seen.add(name)
        branches.append(name)
    return branches


def _list_remote_branches_ls(repo_root: Path, *, remote: str = DEFAULT_REMOTE) -> list[str]:
    """List heads advertised by the remote (works for --single-branch clones)."""
    completed = _run_git(
        repo_root,
        ["ls-remote", "--heads", remote],
        timeout=FETCH_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        return []
    branches: list[str] = []
    seen: set[str] = set()
    prefix = "refs/heads/"
    for line in completed.stdout.splitlines():
        _sha, _, ref = line.partition("\t")
        ref = (ref or line.partition(" ")[2]).strip()
        if not ref.startswith(prefix):
            continue
        name = ref[len(prefix) :]
        if not name or name in seen:
            continue
        seen.add(name)
        branches.append(name)
    return branches


def _merge_branch_names(*groups: Sequence[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for name in group:
            if not name or name in seen:
                continue
            seen.add(name)
            merged.append(name)
    return merged


def _local_branch_exists(repo_root: Path, branch: str) -> bool:
    return (
        _run_git(
            repo_root,
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            timeout=15.0,
            check=False,
        ).returncode
        == 0
    )


def _restart_required_message(sha: str, error: object) -> str:
    reason = str(error).strip().rstrip(".") or "the restart request failed"
    return (
        f"The update to {sha[:12]} is installed, but SurvNG could not restart "
        f"itself: {reason}. Restart SurvNG to finish the update."
    )


class ProductUpdateService:
    """Inspect and apply fast-forward product updates from the configured remote."""

    def __init__(
        self,
        *,
        repo_root: Path | None = None,
        request_server_restart: Callable[[], dict[str, Any]] | None = None,
        restart_unavailable_reason: Callable[[], str | None] | None = None,
        active_storage_tasks: Callable[[], Sequence[str]] | None = None,
        homekit_node_path: Callable[[], str | None] | None = None,
    ) -> None:
        self._configured_root = repo_root
        self._restart_unavailable_reason = restart_unavailable_reason or (lambda: None)
        self._restart_deadline: float | None = None
        self._homekit_node_path = homekit_node_path or (lambda: None)
        self._request_server_restart = request_server_restart
        self._active_storage_tasks = active_storage_tasks or (lambda: ())
        self._lock = threading.RLock()
        self._state: dict[str, Any] = {"status": "idle"}
        self._thread: threading.Thread | None = None

    def status(
        self,
        *,
        refresh_remote: bool = False,
        branch: str | None = None,
    ) -> dict[str, Any]:
        """Return local version identity and optional remote-ahead summary."""
        with self._lock:
            self._expire_stale_restart()
            job = copy.deepcopy(self._state)
        repo_root = self._configured_root or resolve_repo_root()
        mode = _deployment_mode(repo_root)
        baked = _baked_version()
        helper = self._update_helper_path()
        requested_branch = _normalize_branch_name(branch)

        payload: dict[str, Any] = {
            "deployment_mode": mode,
            "status": job.get("status") or "idle",
            "job": job if job.get("status") not in {None, "idle"} else None,
            "repo_root": str(repo_root) if repo_root else None,
            "remote": DEFAULT_REMOTE,
            "branch": None,
            "target_branch": requested_branch,
            "branches": [],
            "needs_checkout": False,
            "current_sha": baked.get("sha") or None,
            "current_short_sha": baked.get("short_sha") or None,
            "upstream_sha": None,
            "upstream_short_sha": None,
            "behind_count": 0,
            "ahead_count": 0,
            "commits_behind": [],
            "dirty": False,
            "can_check": False,
            "can_update": False,
            "update_method": None,
            "message": "",
        }

        if helper is not None:
            payload["update_method"] = "host_helper"
            payload["can_check"] = repo_root is not None
            payload["can_update"] = True
            payload["message"] = (
                "Updates run through the configured host helper script."
            )

        if repo_root is None:
            if _git_executable() is None:
                payload["message"] = (
                    "Git is not installed or not on PATH for the SurvNG service."
                )
            elif mode == "docker":
                payload["message"] = (
                    "This Docker image is immutable. Run "
                    "scripts/update-from-git.sh on the host checkout, or set "
                    "SURVNG_UPDATE_HELPER to a host-mounted updater."
                )
            else:
                payload["message"] = (
                    "SurvNG is not running from a readable Git checkout. "
                    "Set SURVNG_REPO_ROOT to the repository root, or use "
                    "scripts/update-from-git.sh on the host."
                )
            return payload

        try:
            current_branch = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
            current_sha = _git_output(repo_root, ["rev-parse", "HEAD"])
            # Status is polled while the update worker may be running
            # `git switch`/`git pull`, which require .git/index.lock. A plain
            # `git status` takes that lock to refresh the index and can make
            # the worker's checkout or pull fail, so skip optional locks here.
            dirty = bool(
                _run_git(
                    repo_root,
                    [
                        "--no-optional-locks",
                        "status",
                        "--porcelain",
                        "--untracked-files=no",
                    ],
                    timeout=30.0,
                    check=False,
                ).stdout.strip()
            )
            payload.update(
                {
                    "branch": current_branch,
                    "current_sha": current_sha,
                    "current_short_sha": current_sha[:12],
                    "dirty": dirty,
                    "can_check": True,
                }
            )
            if refresh_remote:
                self._fetch(repo_root)
            local_branches = _list_remote_branches(repo_root)
            if refresh_remote:
                branches = _merge_branch_names(
                    local_branches,
                    _list_remote_branches_ls(repo_root),
                )
            else:
                branches = local_branches
            payload["branches"] = branches

            default_target = (
                current_branch
                if current_branch != "HEAD"
                else DEFAULT_BRANCH
            )
            target_branch = requested_branch or default_target
            if requested_branch is None and target_branch not in branches and branches:
                if DEFAULT_BRANCH in branches:
                    target_branch = DEFAULT_BRANCH
                else:
                    target_branch = branches[0]
            payload["target_branch"] = target_branch

            if requested_branch and requested_branch not in branches:
                # Single-branch clones may lack the tracking ref until fetch.
                if not refresh_remote:
                    self._fetch(repo_root, branch=requested_branch)
                    local_branches = _list_remote_branches(repo_root)
                    branches = _merge_branch_names(
                        local_branches,
                        _list_remote_branches_ls(repo_root),
                    )
                    payload["branches"] = branches
                if requested_branch not in branches:
                    payload["needs_checkout"] = current_branch != requested_branch
                    payload["message"] = (
                        f"Remote branch {DEFAULT_REMOTE}/{requested_branch} was not "
                        "found. Fetch updates first or choose another branch."
                    )
                    payload["can_update"] = False
                    return payload

            upstream = f"{DEFAULT_REMOTE}/{target_branch}"
            upstream_exists = (
                _run_git(
                    repo_root,
                    ["rev-parse", "--verify", upstream],
                    timeout=30.0,
                    check=False,
                ).returncode
                == 0
            )
            if not upstream_exists:
                self._fetch(repo_root, branch=target_branch)
                upstream_exists = (
                    _run_git(
                        repo_root,
                        ["rev-parse", "--verify", upstream],
                        timeout=30.0,
                        check=False,
                    ).returncode
                    == 0
                )
            if not upstream_exists:
                payload["needs_checkout"] = current_branch != target_branch
                payload["message"] = (
                    f"Remote branch {upstream} was not found. Fetch updates first."
                )
                payload["can_update"] = False
                return payload

            upstream_sha = _git_output(repo_root, ["rev-parse", upstream])
            if current_branch == target_branch:
                local_ref = "HEAD"
            elif _local_branch_exists(repo_root, target_branch):
                local_ref = target_branch
            else:
                local_ref = None

            if local_ref is None:
                # New local tracking branch will be created from upstream; local
                # divergence cannot exist yet. Report how far HEAD is from the tip
                # for the Update(N) preview.
                ahead_count = 0
                counts = _git_output(
                    repo_root,
                    ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
                )
                _, behind_count = _parse_left_right_counts(counts)
            else:
                counts = _git_output(
                    repo_root,
                    ["rev-list", "--left-right", "--count", f"{local_ref}...{upstream}"],
                )
                ahead_count, behind_count = _parse_left_right_counts(counts)

            commit_log = _git_output(
                repo_root,
                [
                    "log",
                    "--pretty=format:%h %s",
                    f"--max-count={MAX_COMMIT_PREVIEW}",
                    f"HEAD..{upstream}",
                ],
            )
            on_target_tip = (
                current_branch == target_branch and current_sha == upstream_sha
            )
            payload.update(
                {
                    "upstream_sha": upstream_sha,
                    "upstream_short_sha": upstream_sha[:12],
                    "ahead_count": ahead_count,
                    "behind_count": behind_count,
                    "commits_behind": _parse_commits(commit_log),
                    "needs_checkout": current_branch != target_branch,
                }
            )
            if payload["update_method"] is None and mode == "native_git":
                payload["update_method"] = "native_git"
            needs_change = not on_target_tip
            # A current checkout can still need its HomeKit worker rebuilt (for
            # example after a failed build); Update then retries only that build.
            homekit_rebuild = (
                homekit_build.rebuild_needed(repo_root / "homekit-worker")
                if payload["update_method"] == "native_git"
                and (repo_root / "survng/app/homekit_build.py").is_file()
                else None
            )
            payload["homekit_rebuild"] = homekit_rebuild
            can_update = (
                (needs_change or homekit_rebuild is not None)
                and ahead_count == 0
                and not dirty
                and payload["status"] not in {"running", "restarting"}
                and (
                    payload["update_method"] in {"native_git", "host_helper"}
                )
            )
            # A native update that changes the checkout ends with a restart;
            # without one the new code would sit on disk under the old process.
            restart_blocker = (
                self._restart_unavailable_reason()
                if can_update
                and needs_change
                and payload["update_method"] == "native_git"
                and self._request_server_restart is not None
                else None
            )
            if restart_blocker:
                can_update = False
            payload["can_update"] = can_update
            if dirty:
                payload["message"] = (
                    "Tracked local changes are present. Commit or stash them "
                    "before updating."
                )
            elif ahead_count > 0:
                if current_branch == target_branch:
                    payload["message"] = (
                        "This checkout has local commits that are not on the "
                        "remote. Fast-forward updates are blocked."
                    )
                else:
                    payload["message"] = (
                        f"Local branch {target_branch} has commits that are not "
                        f"on {upstream}. Fast-forward updates are blocked."
                    )
            elif on_target_tip and homekit_rebuild is not None:
                payload["message"] = (
                    f"SurvNG is up to date with {upstream}, but the HomeKit worker "
                    "build is not current. Update rebuilds it."
                )
            elif on_target_tip:
                if len(branches) <= 1:
                    payload["message"] = (
                        f"SurvNG is up to date with {upstream}. "
                        "Check for Updates to load other remote branches."
                    )
                else:
                    payload["message"] = (
                        f"SurvNG is up to date with {upstream}."
                    )
            elif current_branch != target_branch and behind_count == 0:
                payload["message"] = (
                    f"Switch to {target_branch} at {upstream_sha[:12]} "
                    f"(already matches {upstream})."
                )
            elif current_branch != target_branch:
                if payload["update_method"] in {"native_git", "host_helper"}:
                    payload["message"] = (
                        f"Switch to {target_branch} and apply {behind_count} commit"
                        f"{'' if behind_count == 1 else 's'} from {upstream}."
                    )
                else:
                    payload["message"] = (
                        f"{behind_count} commit"
                        f"{'' if behind_count == 1 else 's'} available from {upstream}. "
                        "Run scripts/update-from-git.sh on the host checkout, or set "
                        "SURVNG_UPDATE_HELPER to a host-mounted updater."
                    )
            elif payload["update_method"] in {"native_git", "host_helper"}:
                payload["message"] = (
                    f"{behind_count} commit"
                    f"{'' if behind_count == 1 else 's'} available from {upstream}."
                )
            else:
                payload["message"] = (
                    f"{behind_count} commit"
                    f"{'' if behind_count == 1 else 's'} available from {upstream}. "
                    "Run scripts/update-from-git.sh on the host checkout, or set "
                    "SURVNG_UPDATE_HELPER to a host-mounted updater."
                )
            if restart_blocker:
                payload["message"] = (
                    f"{payload['message']} Updating from here is unavailable: "
                    f"{restart_blocker}"
                ).strip()
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            LOGGER.warning("product update status failed: %s", error)
            payload["message"] = (
                f"Unable to inspect Git state: {_format_git_failure(error)}"
            )
            payload["can_update"] = False
        if job.get("status") == "restart_required" and job.get("error"):
            # The installed update is not running yet; say so over the Git summary.
            payload["message"] = str(job["error"])
        return payload

    def _expire_stale_restart(self) -> None:
        """Turn a restart that never happened into restart_required. Holds the lock."""
        deadline = self._restart_deadline
        if (
            self._state.get("status") != "restarting"
            or deadline is None
            or time.monotonic() < deadline
        ):
            return
        self._restart_deadline = None
        LOGGER.error("SurvNG did not restart after the product update was installed")
        self._state = {
            **self._state,
            "status": "restart_required",
            "phase": "Installed; restart required",
            "error": (
                "The update is installed, but SurvNG did not restart within "
                f"{RESTART_STATUS_DEADLINE_SECONDS / 60:.0f} minutes. Restart SurvNG "
                "from its service manager to finish the update."
            ),
        }

    def restart_failed(self, error: object) -> None:
        """Report that the scheduled restart was abandoned after it was accepted.

        Only an update waiting for its restart changes, to restart_required,
        instead of staying "restarting" until the status deadline.
        """
        with self._lock:
            if self._state.get("status") != "restarting":
                return
            self._restart_deadline = None
            sha = str(self._state.get("current_sha") or "")
            LOGGER.error("product update installed but SurvNG could not restart: %s", error)
            self._state = {
                **self._state,
                "status": "restart_required",
                "finished_at": _utc_now(),
                "phase": "Installed; restart required",
                "error": _restart_required_message(sha, error),
            }

    def start(self, *, branch: str | None = None) -> dict[str, Any]:
        """Start one update job. Returns the live job status payload."""
        with self._lock:
            self._expire_stale_restart()
            if self._state.get("status") in {"running", "restarting"}:
                raise RuntimeError("a product update is already running")
            active = list(self._active_storage_tasks())
            if active:
                raise RuntimeError(
                    "SurvNG cannot update while storage work is active: "
                    f"{', '.join(active)}"
                )
            snapshot = self.status(refresh_remote=True, branch=branch)
            if not snapshot.get("can_update"):
                raise RuntimeError(
                    str(snapshot.get("message") or "No product update is available")
                )
            self._state = {
                "status": "running",
                "started_at": _utc_now(),
                "phase": "Starting",
                "current_sha": snapshot.get("current_sha"),
                "target_sha": snapshot.get("upstream_sha"),
                "target_branch": snapshot.get("target_branch"),
                "behind_count": snapshot.get("behind_count"),
                "update_method": snapshot.get("update_method"),
                "log": [],
            }
            thread = threading.Thread(
                target=self._run,
                name="product-update",
                daemon=True,
            )
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._thread = None
                self._state = {"status": "idle"}
                raise
        return self.status(branch=snapshot.get("target_branch"))
    def _update_helper_path(self) -> Path | None:
        raw = os.environ.get("SURVNG_UPDATE_HELPER", "").strip()
        if not raw:
            return None
        path = Path(raw).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
        return None

    def _fetch(self, repo_root: Path, *, branch: str | None = None) -> None:
        # Explicit refspec so --single-branch clones still learn other release
        # lines (v1.1, v1.2, main, …) when checking for updates.
        if branch:
            refspec = f"+refs/heads/{branch}:refs/remotes/{DEFAULT_REMOTE}/{branch}"
        else:
            refspec = f"+refs/heads/*:refs/remotes/{DEFAULT_REMOTE}/*"
        _run_git(
            repo_root,
            ["fetch", "--prune", DEFAULT_REMOTE, refspec],
            timeout=FETCH_TIMEOUT_SECONDS,
        )

    def _append_log(self, line: str) -> None:
        with self._lock:
            if self._state.get("status") not in {"running", "restarting"}:
                return
            log = list(self._state.get("log") or [])
            log.append(line)
            self._state = {
                **self._state,
                "phase": line,
                "log": log[-40:],
            }

    def _run(self) -> None:
        try:
            method = None
            with self._lock:
                method = self._state.get("update_method")
            if method == "host_helper":
                self._run_host_helper()
            else:
                self._run_native_git()
        except BaseException as error:
            message = _describe_update_failure(error)
            LOGGER.exception("product update failed: %s", message)
            with self._lock:
                self._state = {
                    "status": "failed",
                    "finished_at": _utc_now(),
                    "error": message,
                    "phase": "Failed",
                    "log": list(self._state.get("log") or []),
                }
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _run_host_helper(self) -> None:
        helper = self._update_helper_path()
        if helper is None:
            raise RuntimeError("SURVNG_UPDATE_HELPER is not an executable file")
        with self._lock:
            target_branch = self._state.get("target_branch")
        self._append_log(f"Running host helper {helper}")
        env = os.environ.copy()
        if target_branch:
            env["SURVNG_UPDATE_BRANCH"] = str(target_branch)
        completed = subprocess.run(
            [str(helper)],
            check=False,
            capture_output=True,
            text=True,
            timeout=HELPER_TIMEOUT_SECONDS,
            env=env,
        )
        if completed.stdout.strip():
            self._append_log(completed.stdout.strip().splitlines()[-1][:240])
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "helper failed").strip()
            raise RuntimeError(detail[-500:])
        with self._lock:
            self._state = {
                **self._state,
                "status": "complete",
                "finished_at": _utc_now(),
                "phase": "Host helper finished",
            }

    def _build_homekit_worker(self, repo_root: Path, *, strict: bool = False) -> None:
        """Rebuild the HomeKit worker for the new checkout when this install uses it.

        During an update a failed build does not fail the update: the server's
        freshness check keeps HomeKit blocked, the warning stays in the update
        log, and the server retries the build. A retry-only job (``strict``)
        fails with the build error instead.
        """
        worker = repo_root / "homekit-worker"
        if not (repo_root / "survng/app/homekit_build.py").is_file() or not homekit_build.previously_built(worker):
            return
        self._append_log("Building HomeKit worker")
        command = [sys.executable, "-m", "survng.app.homekit_build", "--root", str(worker), "--if-present"]
        try:
            node = self._homekit_node_path()
        except Exception:  # Configuration is optional here; the builder still finds Node 24.
            LOGGER.warning("HomeKit Node.js path is unavailable for the update build", exc_info=True)
            node = None
        if node:
            command += ["--node", str(node)]
        try:
            completed = subprocess.run(command, cwd=repo_root, check=False, capture_output=True, text=True,
                timeout=homekit_build.BUILDER_TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError) as error:
            detail = str(error)
        else:
            if completed.returncode == 0:
                lines = completed.stdout.strip().splitlines()
                self._append_log((lines[-1] if lines else "HomeKit worker build finished")[:240])
                return
            detail = (completed.stderr or completed.stdout or "build failed").strip()
        if strict:
            raise RuntimeError(f"HomeKit worker build failed: {detail[-400:]}")
        warning = f"HomeKit worker build failed. New workers and encoder updates need a current release: {detail[-400:]}"
        LOGGER.warning("%s", warning)
        self._append_log(warning[:240])
        with self._lock:
            self._state = {**self._state, "warnings": [*(self._state.get("warnings") or []), warning]}

    def _checkout_target_branch(self, repo_root: Path, branch: str) -> None:
        current = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        if current == branch:
            return
        upstream = f"{DEFAULT_REMOTE}/{branch}"
        self._append_log(f"Checking out {branch}")
        if _local_branch_exists(repo_root, branch):
            _run_git(repo_root, ["switch", branch], timeout=60.0)
            return
        _run_git(
            repo_root,
            ["switch", "--create", branch, "--track", upstream],
            timeout=60.0,
        )

    def _run_native_git(self) -> None:
        repo_root = self._configured_root or resolve_repo_root()
        if repo_root is None:
            raise RuntimeError("SurvNG git checkout was not found")
        with self._lock:
            requested = self._state.get("target_branch")
        branch = _normalize_branch_name(
            str(requested) if requested is not None else None
        )
        if not branch:
            branch = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
            if branch == "HEAD":
                branch = DEFAULT_BRANCH
        upstream = f"{DEFAULT_REMOTE}/{branch}"

        self._append_log("Fetching remote commits")
        self._fetch(repo_root)

        dirty = _run_git(
            repo_root,
            ["status", "--porcelain", "--untracked-files=no"],
            timeout=30.0,
            check=False,
        ).stdout.strip()
        if dirty:
            raise RuntimeError("Tracked local changes appeared before pull")

        upstream_exists = (
            _run_git(
                repo_root,
                ["rev-parse", "--verify", upstream],
                timeout=30.0,
                check=False,
            ).returncode
            == 0
        )
        if not upstream_exists:
            raise RuntimeError(f"Remote branch {upstream} was not found after fetch")

        branch_before = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        self._checkout_target_branch(repo_root, branch)

        counts = _git_output(
            repo_root,
            ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
        )
        ahead_count, behind_count = _parse_left_right_counts(counts)
        if ahead_count > 0:
            raise RuntimeError("Local commits prevent a fast-forward update")
        current_sha = _git_output(repo_root, ["rev-parse", "HEAD"])
        upstream_sha = _git_output(repo_root, ["rev-parse", upstream])
        if behind_count <= 0 and current_sha == upstream_sha:
            self._append_log(f"Already on {branch} at {current_sha[:12]}")
            new_sha = current_sha
            if branch_before == branch:
                # Nothing new to deploy: this job is a HomeKit worker build retry.
                # Workers and encoders pick up the rebuilt worker without a restart.
                self._build_homekit_worker(repo_root, strict=True)
                with self._lock:
                    self._state = {**self._state, "status": "complete", "finished_at": _utc_now(),
                        "phase": "HomeKit worker rebuilt", "current_sha": new_sha}
                return
        else:
            if behind_count <= 0:
                raise RuntimeError("No remote commits are available to apply")
            self._append_log(f"Fast-forwarding to {upstream}")
            _run_git(
                repo_root,
                ["pull", "--ff-only", DEFAULT_REMOTE, branch],
                timeout=PULL_TIMEOUT_SECONDS,
            )
            new_sha = _git_output(repo_root, ["rev-parse", "HEAD"])
            self._append_log(f"Now at {new_sha[:12]}")

        self._append_log("Installing Python dependencies")
        pip = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT_SECONDS,
        )
        if pip.returncode != 0:
            detail = (pip.stderr or pip.stdout or "pip install failed").strip()
            raise RuntimeError(detail[-500:])

        frontend_dir = repo_root / "frontend"
        if (frontend_dir / "package.json").is_file():
            npm = shutil.which("npm")
            if npm is None:
                self._append_log("npm not found; skipping frontend rebuild")
            else:
                self._append_log("Building frontend")
                install = subprocess.run(
                    [npm, "ci", "--no-audit", "--no-fund"],
                    cwd=frontend_dir,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=FRONTEND_TIMEOUT_SECONDS,
                )
                if install.returncode != 0:
                    detail = (install.stderr or install.stdout or "npm ci failed").strip()
                    raise RuntimeError(detail[-500:])
                build = subprocess.run(
                    [npm, "run", "build"],
                    cwd=frontend_dir,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=FRONTEND_TIMEOUT_SECONDS,
                )
                if build.returncode != 0:
                    detail = (build.stderr or build.stdout or "npm build failed").strip()
                    raise RuntimeError(detail[-500:])

        self._build_homekit_worker(repo_root)

        if self._request_server_restart is None:
            with self._lock:
                self._state = {
                    **self._state,
                    "status": "complete",
                    "finished_at": _utc_now(),
                    "phase": "Update complete",
                    "current_sha": new_sha,
                }
            return

        self._append_log("Scheduling SurvNG restart")
        with self._lock:
            self._state = {
                **self._state,
                "status": "restarting",
                "phase": "Restarting SurvNG",
                "current_sha": new_sha,
            }
        # Brief pause so the final status poll can observe restarting.
        time.sleep(0.2)
        try:
            restart = self._request_server_restart()
        except Exception as error:
            # The new code is on disk; only the restart is missing. Not
            # "failed" (nothing to retry) and not "complete" (the browser
            # would reload into the old process).
            LOGGER.error("product update installed but SurvNG could not restart: %s", error)
            with self._lock:
                self._state = {
                    **self._state,
                    "status": "restart_required",
                    "finished_at": _utc_now(),
                    "phase": "Installed; restart required",
                    "error": _restart_required_message(new_sha, error),
                    "current_sha": new_sha,
                }
            return
        with self._lock:
            if self._state.get("status") != "restarting":
                return  # restart_failed already reported the abandoned restart
            self._restart_deadline = time.monotonic() + RESTART_STATUS_DEADLINE_SECONDS
            self._state = {
                **self._state,
                "status": "restarting",
                "finished_at": _utc_now(),
                "phase": "Restart scheduled",
                "restart": restart,
                "current_sha": new_sha,
            }
