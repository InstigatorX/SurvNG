#!/usr/bin/env -S .venv/bin/python
"""Create, list, or delete scoped SurvNG API tokens."""

from __future__ import annotations

import argparse
import shlex
import secrets
import sys
from pathlib import Path

from pydantic import ValidationError

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))

from survng.app.config import ApiTokenConfig, config_path, load_config, save_config  # noqa: E402
from survng.app.config_secrets import secrets_key_path, secrets_path  # noqa: E402
from survng.app.security import hash_api_token  # noqa: E402


RESTART_REMINDER = "Restart SurvNG to apply this change."

EPILOG = """\
This script edits the saved configuration and its encrypted secrets sidecar.
Restart SurvNG afterwards: the running server does not reload the file, and
any configuration save it makes before the restart (from the web interface or
the HTTP API) writes its own copy back and overwrites this change.

delete removes the last token even while API authentication is on, and then
turns API authentication off (the web interface and HTTP API refuse that with
409). API authentication cannot be switched on or off for existing tokens with
this script; --enable applies only to create.

Run from the repository root, or as .venv/bin/python scripts/create-api-token.py.
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create, list, or delete long-lived SurvNG bearer tokens.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=("create", "list", "delete"),
        default="create",
        help="Operation to perform (default: create)",
    )
    parser.add_argument(
        "--id",
        help="Token identifier for create and delete: 1-64 letters, digits, '.', '_' or '-'",
    )
    parser.add_argument("--name", help="Human-readable token name for create (1-128 characters)")
    parser.add_argument(
        "--scope",
        action="append",
        choices=("read", "camera:control", "admin"),
        default=[],
        help="Granted scope for create; repeat as needed (default: read; admin includes the others)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "Configuration file (default: $SURVNG_CONFIG_PATH, else config.json in the "
            "current directory). Secrets are read from $SURVNG_SECRETS_PATH or "
            "secrets.json beside it."
        ),
    )
    parser.add_argument(
        "--enable",
        action="store_true",
        help=(
            "create only: also turn on API authentication (api_auth.enabled), applied "
            "at the next restart. Every /api/ client then needs a bearer token or a "
            "browser sign-in session. If browser sign-in (web_auth.enabled) is off, "
            "the browser console is locked out; turn on sign-in first."
        ),
    )
    return parser.parse_args()


def _uninitialized_config_message(path: Path) -> str | None:
    """Explain how to reach a loadable configuration, or None when one exists.

    Tokens are stored only through the encrypted secrets sidecar, so this
    script never creates a configuration or a sidecar itself.
    """
    init_command = (
        f"  cd {shlex.quote(str(REPOSITORY_ROOT))} && .venv/bin/python -m survng.app.config_init "
        f"--template config.example.json --config {shlex.quote(str(path.absolute()))}"
    )
    if not path.is_file():
        return (
            f"SurvNG configuration does not exist: {path}\n"
            "Initialize a new installation first (this also creates the encrypted "
            "secrets.json and secrets.key):\n"
            f"{init_command}"
        )
    sidecar = secrets_path(path)
    key = secrets_key_path(sidecar)
    missing = [item for item in (sidecar, key) if not item.is_file()]
    if missing:
        # config_init refuses while any of its three artifacts exists.
        present = [item for item in (path, sidecar, key) if item.exists()]
        return (
            "SurvNG secrets sidecar does not exist: "
            f"{', '.join(str(item) for item in missing)}\n"
            f"{path} needs the secrets.json and secrets.key saved with it. Restore "
            "both from the backup taken with this config.json; a config.json "
            "without its sidecar is not supported (see docs/current-only.md).\n"
            "For a new installation, move aside "
            f"{', '.join(str(item) for item in present)} (initialization refuses to "
            "overwrite them) and run:\n"
            f"{init_command}"
        )
    return None


def main() -> int:
    args = parse_args()
    path = args.config or config_path()
    problem = _uninitialized_config_message(path)
    if problem is not None:
        print(problem, file=sys.stderr)
        print("No API token was created or changed.", file=sys.stderr)
        return 2
    config = load_config(path)
    if args.enable and args.action != "create":
        # Accepted for compatibility with existing automation, but it does nothing.
        print(f"Warning: --enable applies only to create; ignored for {args.action}.", file=sys.stderr)
    if args.action == "list":
        print(f"API authentication: {'enabled' if config.api_auth.enabled else 'disabled'}")
        if not config.api_auth.tokens:
            print("No API tokens configured.")
            return 0
        for item in config.api_auth.tokens:
            print(f"{item.id}\t{item.name}\t{','.join(item.scopes)}")
        return 0
    if args.action == "delete":
        if not args.id:
            print("delete requires --id", file=sys.stderr)
            return 2
        retained = [item for item in config.api_auth.tokens if item.id != args.id]
        if len(retained) == len(config.api_auth.tokens):
            print(f"API token id not found: {args.id}", file=sys.stderr)
            return 2
        config.api_auth.tokens = retained
        if not retained:
            config.api_auth.enabled = False
        save_config(config, path, assign_ids=False)
        print(f"Deleted API token: {args.id}")
        if not retained:
            print("API authentication disabled because no tokens remain.")
        print(RESTART_REMINDER, file=sys.stderr)
        return 0
    if not args.id or not args.name:
        print("create requires --id and --name", file=sys.stderr)
        return 2
    if any(item.id == args.id for item in config.api_auth.tokens):
        print(f"API token id already exists: {args.id}", file=sys.stderr)
        return 2
    token = f"survng_{secrets.token_urlsafe(32)}"
    try:
        token_config = ApiTokenConfig(
            id=args.id,
            name=args.name,
            token_hash=hash_api_token(token),
            scopes=args.scope or ["read"],
        )
    except ValidationError as error:
        for item in error.errors(include_input=False, include_url=False):
            field = ".".join(str(part) for part in item["loc"]) or "token"
            print(f"Invalid --{field}: {item['msg']}", file=sys.stderr)
        print("No API token was created or changed.", file=sys.stderr)
        return 2
    config.api_auth.tokens.append(token_config)
    if args.enable:
        config.api_auth.enabled = True
        if not config.web_auth.enabled:
            print(
                "Warning: browser sign-in (web_auth.enabled) is off, so the browser "
                "console will be locked out once API authentication applies.",
                file=sys.stderr,
            )
    save_config(config, path, assign_ids=False)
    print(RESTART_REMINDER, file=sys.stderr)
    # The token stays the last stdout line; callers parse it from there.
    print("SurvNG API token created. Save it now; only its digest was persisted.")
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
