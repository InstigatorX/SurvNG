from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from survng.app.config import load_config
from survng.app.config_init import initialize_config
from survng.app.config_secrets import SECRET_PLACEHOLDER
from survng.app.security import hash_api_token


class ApiTokenScriptTest(unittest.TestCase):
    @staticmethod
    def initialize(config_path: Path) -> None:
        """Create config.json, secrets.json and secrets.key the supported way."""
        template = config_path.parent / "template.json"
        template.write_text(json.dumps({"cameras": []}), encoding="utf-8")
        initialize_config(template, config_path)

    def run_cli(self, config_path: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                str(Path(__file__).resolve().parents[1] / ".venv/bin/python"),
                "scripts/create-api-token.py",
                *arguments,
                "--config",
                str(config_path),
            ],
            cwd=Path(__file__).resolve().parents[1],
            check=check,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": "."},
        )

    def test_cli_prints_secret_once_and_persists_only_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            self.initialize(config_path)
            result = self.run_cli(config_path,
                    "--id",
                    "home-assistant",
                    "--name",
                    "Home Assistant",
                    "--scope",
                    "read",
                    "--scope",
                    "camera:control",
                    "--enable",
            )
            token = result.stdout.strip().splitlines()[-1]
            saved_text = config_path.read_text(encoding="utf-8")
            saved = json.loads(saved_text)
            secrets_text = (Path(tmpdir) / "secrets.json").read_text(encoding="utf-8")
            loaded = load_config(config_path)

        self.assertTrue(token.startswith("survng_"))
        self.assertNotIn(token, saved_text)
        self.assertNotIn(token, secrets_text)
        self.assertTrue(saved["api_auth"]["enabled"])
        self.assertEqual(saved["api_auth"]["tokens"][0]["id"], "home-assistant")
        self.assertEqual(
            saved["api_auth"]["tokens"][0]["scopes"],
            ["read", "camera:control"],
        )
        # The digest lives in the encrypted secrets.json sidecar, not config.json.
        self.assertEqual(saved["api_auth"]["tokens"][0]["token_hash"], SECRET_PLACEHOLDER)
        self.assertEqual(loaded.api_auth.tokens[0].token_hash, hash_api_token(token))

    def test_cli_lists_metadata_and_deletes_by_id_without_exposing_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            self.initialize(config_path)
            created = self.run_cli(config_path, "create", "--id", "ha", "--name", "Home Assistant", "--enable")
            raw_token = created.stdout.strip().splitlines()[-1]

            listed = self.run_cli(config_path, "list")
            self.assertIn("ha\tHome Assistant\tread", listed.stdout)
            self.assertNotIn(raw_token, listed.stdout)
            self.assertNotIn("token_hash", listed.stdout)

            deleted = self.run_cli(config_path, "delete", "--id", "ha")
            saved = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertIn("Deleted API token: ha", deleted.stdout)
        self.assertEqual(saved["api_auth"]["tokens"], [])
        self.assertFalse(saved["api_auth"]["enabled"])

    def test_cli_refuses_config_without_secrets_sidecar_and_explains_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            original = json.dumps({"cameras": []})
            config_path.write_text(original, encoding="utf-8")
            result = self.run_cli(config_path, "create", "--id", "ha", "--name", "HA", check=False)

            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("secrets sidecar does not exist", result.stderr)
            self.assertIn("Restore both from the backup", result.stderr)
            self.assertIn(f"move aside {config_path}", result.stderr)
            self.assertIn("No API token was created or changed.", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(config_path.read_text(encoding="utf-8"), original)
            self.assertEqual(sorted(path.name for path in Path(tmpdir).iterdir()), ["config.json"])

    def test_cli_refuses_missing_config_and_points_to_initialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            result = self.run_cli(config_path, "create", "--id", "ha", "--name", "HA", check=False)

            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("survng.app.config_init", result.stderr)
            self.assertIn(str(Path(__file__).resolve().parents[1]), result.stderr)
            self.assertIn("No API token was created or changed.", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_cli_refuses_sidecar_without_its_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            self.initialize(config_path)
            (Path(tmpdir) / "secrets.key").unlink()
            before = {path.name: path.read_bytes() for path in Path(tmpdir).iterdir()}
            result = self.run_cli(config_path, "create", "--id", "ha", "--name", "HA", check=False)

            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("secrets.key", result.stderr)
            # Initialization refuses while secrets.json exists, so the advice names it.
            self.assertIn(f"move aside {config_path}, {Path(tmpdir).resolve() / 'secrets.json'}", result.stderr)
            self.assertIn("No API token was created or changed.", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            after = {path.name: path.read_bytes() for path in Path(tmpdir).iterdir()}
            self.assertEqual(after, before)

    def test_help_describes_restart_and_sign_in_instead_of_injected_header(self) -> None:
        result = subprocess.run(
            [str(Path(__file__).resolve().parents[1] / ".venv/bin/python"), "scripts/create-api-token.py", "--help"],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertNotIn("injected Authorization header", result.stdout)
        self.assertIn("Restart SurvNG afterwards", result.stdout)
        self.assertIn("web_auth.enabled", result.stdout)
        self.assertIn("1-64 letters", result.stdout)

    def test_cli_create_reminds_restart_on_stderr_and_keeps_token_last(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            self.initialize(config_path)
            result = self.run_cli(config_path, "create", "--id", "ha", "--name", "HA", "--enable")

        self.assertTrue(result.stdout.strip().splitlines()[-1].startswith("survng_"))
        self.assertIn("Restart SurvNG to apply this change.", result.stderr)
        # The test template leaves browser sign-in off.
        self.assertIn("browser console will be locked out", result.stderr)

    def test_cli_warns_but_succeeds_when_enable_is_given_to_list_or_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            self.initialize(config_path)
            self.run_cli(config_path, "create", "--id", "ha", "--name", "HA")
            before = config_path.read_bytes()
            listed = self.run_cli(config_path, "list", "--enable")
            after_list = config_path.read_bytes()
            deleted = self.run_cli(config_path, "delete", "--id", "ha", "--enable")
            saved = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(listed.returncode, 0)
        self.assertIn("--enable applies only to create", listed.stderr)
        self.assertIn("API authentication: disabled", listed.stdout)
        self.assertEqual(after_list, before)
        self.assertEqual(deleted.returncode, 0)
        self.assertIn("--enable applies only to create", deleted.stderr)
        self.assertFalse(saved["api_auth"]["enabled"])
        self.assertEqual(saved["api_auth"]["tokens"], [])

    def test_cli_rejects_invalid_id_or_name_without_traceback_or_changes(self) -> None:
        cases = (
            ("--id", "bad id", "--name", "HA"),
            ("--id", "ha", "--name", "x" * 129),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments[:2]), tempfile.TemporaryDirectory() as tmpdir:
                config_path = Path(tmpdir) / "config.json"
                self.initialize(config_path)
                before = {path.name: path.read_bytes() for path in Path(tmpdir).iterdir()}
                result = self.run_cli(config_path, "create", *arguments, check=False)
                after = {path.name: path.read_bytes() for path in Path(tmpdir).iterdir()}

                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("Invalid --", result.stderr)
                self.assertIn("No API token was created or changed.", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
