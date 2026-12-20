from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

from survng.app.config import load_config
from survng.app.config_init import initialize_config


ROOT = Path(__file__).resolve().parents[1]


class DockerPackagingTest(unittest.TestCase):
    def test_docker_config_is_valid_camera_free_and_secret_free(self) -> None:
        path = ROOT / "docker" / "config.example.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            destination = Path(tmpdir) / "config.json"
            initialize_config(path, destination)
            config = load_config(destination)

        self.assertEqual(config.cameras, [])
        self.assertFalse(config.detector.enabled)
        self.assertFalse(config.mqtt.enabled)
        self.assertFalse(config.audit_ai.enabled)
        self.assertEqual(payload["mqtt"]["password"], "")
        self.assertEqual(payload["audit_ai"]["api_key"], "")

    def test_build_context_excludes_confidential_runtime_material(self) -> None:
        patterns = set(
            line.strip()
            for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )

        for expected in (
            "config.json",
            ".env",
            ".env.*",
            "docker-data/",
            "runtime/",
            "*.sqlite3*",
            "*.pem",
            "*.key",
            "*.crt",
            "*.onnx",
            "*.xml",
            "*.bin",
        ):
            with self.subTest(pattern=expected):
                self.assertIn(expected, patterns)

    def test_compose_mounts_state_outside_the_image(self) -> None:
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")

        self.assertIn("SURVNG_CONFIG_PATH: /config/config.json", compose)
        self.assertIn("SURVNG_GIT_SHA: ${SURVNG_GIT_SHA:-}", compose)
        self.assertIn(":/config", compose)
        self.assertIn(":/data", compose)
        self.assertIn(":/media", compose)
        self.assertIn(":/models:ro", compose)
        self.assertNotIn("password:", compose.lower())
        self.assertNotIn("api_key:", compose.lower())

    def test_dockerfile_records_optional_git_sha(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG SURVNG_GIT_SHA=", dockerfile)
        self.assertIn("ENV SURVNG_GIT_SHA=$SURVNG_GIT_SHA", dockerfile)
        self.assertIn("/app/SURVNG_GIT_SHA", dockerfile)
        self.assertIn("add-apt-ppa-retry", dockerfile)

    def test_runtime_image_installs_hash_locked_requirements(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("--require-hashes -r requirements.lock", dockerfile)
        self.assertNotIn("-r requirements.txt", dockerfile)

    def test_runtime_image_includes_help_documentation_and_assets(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")

        self.assertIn("COPY docs/ ./docs/", dockerfile)
        self.assertNotIn("docs/**/*.png", dockerignore)
        self.assertNotIn("docs/**/*.jpg", dockerignore)

    def test_add_apt_ppa_retry_script_is_executable(self) -> None:
        script = ROOT / "docker" / "add-apt-ppa-retry.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))

    def test_update_from_git_script_is_executable(self) -> None:
        script = ROOT / "scripts" / "update-from-git.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))
        text = script.read_text(encoding="utf-8")
        self.assertIn("git pull --ff-only", text)
        self.assertIn("docker compose", text)

    def test_github_runner_cleanup_script_is_executable(self) -> None:
        script = ROOT / "scripts" / "github-runner-cleanup.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))
        result = subprocess.run(
            [str(script), "--help"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("--aggressive", result.stdout)
        self.assertTrue((ROOT / ".github/workflows/runner-maintenance.yml").is_file())

    def test_lxc_override_is_explicit_and_not_part_of_default_compose(self) -> None:
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        lxc_override = (ROOT / "compose.lxc.yaml").read_text(encoding="utf-8")

        self.assertNotIn("apparmor=unconfined", compose)
        self.assertNotIn("privileged: true", compose)
        self.assertIn("apparmor=unconfined", lxc_override)

    def test_intel_image_uses_modern_pinned_ubuntu_gpu_userspace(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("FROM ubuntu:24.04 AS runtime-base", dockerfile)
        self.assertIn("INTEL_COMPUTE_VERSION=26.44.40734.11-1~24.04~ppa1", dockerfile)
        self.assertIn("INTEL_IGC_VERSION=2.43.10-1~24.04", dockerfile)
        self.assertIn("INTEL_GMMLIB_VERSION=22.10.2-1~24.04~ppa1", dockerfile)
        self.assertIn("INTEL_LEVEL_ZERO_VERSION=1.34.0-1~24.04~ppa1", dockerfile)
        self.assertIn("INTEL_MEDIA_VERSION=26.4.3-1~24.04~ppa1", dockerfile)
        self.assertIn("INTEL_VPL_VERSION=1:2.17.0-1~24.04~ppa1", dockerfile)
        self.assertIn("ppa:kobuk-team/intel-graphics", dockerfile)
        self.assertIn('"libze-intel-gpu1=${INTEL_COMPUTE_VERSION}"', dockerfile)
        self.assertIn('"intel-media-va-driver-non-free=${INTEL_MEDIA_VERSION}"', dockerfile)
        self.assertNotIn("intel-media-va-driver \\", dockerfile)
        # Legacy docker builders reject COPY --chmod (BuildKit-only).
        self.assertNotIn("COPY --chmod=", dockerfile)
        self.assertIn(
            "COPY docker/entrypoint.sh /usr/local/bin/survng-entrypoint",
            dockerfile,
        )
        self.assertIn("RUN chmod 755 /usr/local/bin/survng-entrypoint /usr/local/bin/survng-healthcheck", dockerfile)

    def test_lxc_builder_is_persistent_and_scope_limited(self) -> None:
        script = (ROOT / "scripts" / "docker-build-lxc.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("--security-opt apparmor=unconfined", script)
        self.assertIn("--privileged", script)
        self.assertIn('docker-container://${BUILDER_CONTAINER}', script)
        self.assertIn("--restart unless-stopped", script)
        self.assertIn('survng-buildkit-state', script)
        self.assertNotIn("trap cleanup EXIT INT TERM", script)
        self.assertIn('runtime|runtime-intel', script)

    def test_docker_readme_covers_safe_migration_and_rollback(self) -> None:
        readme = (ROOT / "docker" / "README.md").read_text(encoding="utf-8")

        self.assertIn("systemctl stop survng.service", readme)
        self.assertIn("up -d --no-build", readme)
        self.assertIn("systemctl start survng.service", readme)
        self.assertIn("SURVNG_CONFIG_DIR=", readme)
        self.assertIn("SURVNG_MEDIA_DIR=", readme)
        self.assertIn("OpenVINO should report both `CPU` and `GPU`", readme)
        self.assertNotIn("privileged: true", readme)
        self.assertIn("scripts/install-docker-models.sh", readme)
        self.assertIn("yolo26s_openvino_model", readme)

    def test_install_docker_models_script_is_executable(self) -> None:
        script = ROOT / "scripts" / "install-docker-models.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))
        text = script.read_text(encoding="utf-8")
        self.assertIn(
            "https://storage.openvinotoolkit.org/repositories/open_model_zoo/2023.0/models_bin/1/person-reidentification-retail-0286/FP16",
            text,
        )
        self.assertIn(
            "https://storage.openvinotoolkit.org/repositories/open_model_zoo/public/2022.1/vehicle-reid-0001/osnet_ain_x1_0_vehicle_reid.onnx",
            text,
        )
        self.assertIn(
            "4aaad3e5db648618b0df3d2ff21c61323985ff9e50194c3d2edd4fb87c92d91f",
            text,
        )
        self.assertIn("yolo26s_openvino_model", text)
        self.assertIn("/models/", text)
        self.assertIn("mobileclip2-b-openvino-fp16", text)
        self.assertIn("AGPL-3.0", text)
        self.assertIn("Apple", text)
        self.assertIn("No SurvNG Git checkout is required", text)
        self.assertIn("raw.githubusercontent.com/InstigatorX/SurvNG", text)
        self.assertIn("--native", text)
        self.assertIn('SURVNG_INSTALLER_REF:-v3.0}', text)
        self.assertIn('SURVNG_MODEL_INSTALLER_IMAGE:-ghcr.io/instigatorx/survng:v3.0-model-installer}', text)
        self.assertIn("--lxc", text)
        self.assertIn("apparmor=unconfined", text)
        self.assertIn("download.pytorch.org/whl/cpu", text)
        self.assertIn("opencv-python>=4.14.0.94,<5", text)
        self.assertIn("uninstall -y opencv-python-headless", text)
        self.assertIn("survng-install-venvs", text)
        self.assertIn("ensure_models_readable", text)
        self.assertIn("--skip-face", text)
        self.assertIn("--skip-depth", text)
        self.assertNotIn("face-recognition-resnet100-arcface-onnx", text)
        self.assertNotIn("face-detection-retail-0004", text)
        self.assertIn("THIRD_PARTY_MODELS.md", text)
        self.assertIn("quantize=16", text)
        self.assertNotIn("resolve_survng_root", text)

    @staticmethod
    def _installer_functions(*names: str) -> str:
        """Extract top-level shell functions from the installer without running it."""
        lines = (ROOT / "scripts" / "install-docker-models.sh").read_text(encoding="utf-8").splitlines()
        chunks: list[str] = []
        for name in names:
            start = lines.index(f"{name}() {{")
            end = lines.index("}", start)
            chunks.append("\n".join(lines[start : end + 1]))
        return "\n".join(chunks)

    def test_install_step_failure_inside_function_is_reported(self) -> None:
        # Regression: `install_semantic || note_step_failure` disabled set -e
        # inside the step, so a failed export still logged success.
        script = "\n".join(
            [
                "set -euo pipefail",
                "INSTALL_FAILURES=0",
                "err() { printf '%s\\n' \"$*\" >&2; }",
                self._installer_functions("note_step_failure", "run_step"),
                "failing_step() { false; echo 'step reported success'; }",
                "passing_step() { echo 'passing step ran'; }",
                'run_step "failing" failing_step',
                'run_step "passing" passing_step',
                'echo "failures=$INSTALL_FAILURES"',
            ]
        )
        completed = subprocess.run(
            ["bash", "-c", script], check=True, capture_output=True, text=True
        )
        self.assertNotIn("step reported success", completed.stdout)
        self.assertIn("passing step ran", completed.stdout)
        self.assertIn("failures=1", completed.stdout)
        self.assertIn("FAILED: failing", completed.stderr)

    def test_installer_keeps_tool_caches_off_unwritable_home(self) -> None:
        # Regression: `docker run --user UID` leaves HOME=/ and pip/HF/Xet
        # wrote to /.cache, failing the MobileCLIP2 download.
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            cache.mkdir()
            script = "\n".join(
                [
                    "set -euo pipefail",
                    f"CACHE_DIR={cache}",
                    "IN_CONTAINER=1",
                    "HOME=/",
                    "unset HF_HOME",
                    self._installer_functions("configure_tool_caches"),
                    "configure_tool_caches",
                    'printf "%s\\n" "$HOME" "$XDG_CACHE_HOME" "$PIP_CACHE_DIR" "$HF_HOME"',
                ]
            )
            completed = subprocess.run(
                ["bash", "-c", script], check=True, capture_output=True, text=True
            )
            paths = completed.stdout.split()
            self.assertEqual(len(paths), 4)
            for value in paths:
                self.assertTrue(value.startswith(str(cache)), value)
                self.assertTrue(Path(value).is_dir(), value)
            self.assertEqual(paths[3], str(cache / "hf"))

    def test_person_reid_install_only_publishes_complete_valid_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = root / "models"
            person = models / "person_reid_model"
            xml = person / "person-reidentification-retail-0286.xml"
            weights = xml.with_suffix(".bin")
            # A different model still gets configured after the person step fails.
            vehicle = models / "vehicle_reid_model"
            vehicle.mkdir(parents=True)
            (vehicle / "vehicle-reid-0001.onnx").write_bytes(b"onnx")
            config = root / "config.json"
            curl = root / "curl"
            curl.write_text("""#!/bin/bash
while [[ "$1" != "-o" ]]; do shift; done
case "$3" in
  *.xml) printf '%s' "$MODEL_XML" > "$2" ;;
  *.bin) printf '%s' "$MODEL_BIN" > "$2"; exit "$BIN_EXIT" ;;
  *) exit 2 ;;
esac
""")
            curl.chmod(0o755)
            good = '<net name="reid"><data offset="0" size="4"/></net>'

            def install(*options: str, model: str = good, binary: str = "data", code: int = 0) -> tuple[int, dict]:
                config.write_text(json.dumps({"detector": {"tracking": {
                    "reid_enabled": False, "reid_model_path": "/models/custom.xml",
                }}}))
                result = subprocess.run(
                    [str(ROOT / "scripts/install-docker-models.sh"), "--native",
                     "--python", sys.executable, "--models-dir", str(models), "--config", str(config),
                     "--skip-detector", "--skip-depth", "--skip-semantic", "--skip-vehicle-reid", *options],
                    env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "MODEL_XML": model,
                         "MODEL_BIN": binary, "BIN_EXIT": str(code)},
                    cwd=root, capture_output=True, text=True,
                )
                tracking = json.loads(config.read_text())["detector"]["tracking"]
                self.assertTrue(tracking["vehicle_reid_enabled"])
                if result.returncode:
                    self.assertIn("FAILED: person ReID download", result.stderr)
                return result.returncode, tracking

            def unchanged(expected: int, *options: str, **kwargs) -> None:
                status, tracking = install(*options, **kwargs)
                self.assertEqual(status, expected)
                self.assertFalse(tracking["reid_enabled"])
                self.assertEqual(tracking["reid_model_path"], "/models/custom.xml")

            unchanged(1, model="<html>error</html>")
            self.assertFalse(xml.exists())
            self.assertFalse(weights.exists())
            unchanged(1, model="<net/>")
            unchanged(1, model='<net><data offset="0" size="0"/></net>')
            unchanged(1, binary="bad")
            self.assertFalse(xml.exists())
            # A previous release may have left an incomplete or malformed pair.
            person.mkdir(exist_ok=True)
            xml.write_text(good)
            unchanged(0, "--skip-reid")
            weights.write_bytes(b"data")
            xml.write_text('<net name="incomplete">')
            unchanged(0, "--skip-person-reid")
            status, tracking = install()
            self.assertEqual(status, 0)
            self.assertTrue(tracking["reid_enabled"])
            self.assertEqual(tracking["reid_model_path"], f"/models/person_reid_model/{xml.name}")
            self.assertEqual(xml.read_text(), good)
            unchanged(1, "--force", model='<net name="new"/>', binary="partial", code=22)
            self.assertEqual(xml.read_text(), good)
            self.assertEqual(weights.read_bytes(), b"data")
            self.assertEqual(set(person.iterdir()), {xml, weights})
            updated = good.replace("reid", "updated")
            status, tracking = install("--force", model=updated, binary="next")
            self.assertEqual(status, 0)
            self.assertTrue(tracking["reid_enabled"])
            self.assertEqual(xml.read_text(), updated)
            self.assertEqual(weights.read_bytes(), b"next")

    def test_install_docker_models_runs_with_packaged_config_tooling_without_repo_checkout(self) -> None:
        script = ROOT / "scripts" / "install-docker-models.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            standalone = tmp_path / "install-docker-models.sh"
            shutil.copy2(script, standalone)
            standalone.chmod(0o755)
            # Match the installer image's minimal configuration package.
            for relative in ("survng/__init__.py", "survng/app/__init__.py", "survng/app/config.py", "survng/app/config_secrets.py", "survng/app/config_init.py", "survng/app/proxy.py", "survng/app/system_review.py"):
                destination = tmp_path / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, destination)
            shutil.copy2(ROOT / "docker/config.example.json", tmp_path / "config.docker.example.json")
            models = tmp_path / "models"
            config_path = tmp_path / "config" / "config.json"
            models.mkdir()
            (models / "yolo26s_openvino_model").mkdir()
            (models / "yolo26s_openvino_model" / "yolo26s.xml").write_text(
                "<net name='det'></net>\n", encoding="utf-8"
            )
            (models / "yolo26s_openvino_model" / "yolo26s.bin").write_bytes(b"det")
            (models / "yolo26s_openvino_model" / "classes.txt").write_text(
                "person\n", encoding="utf-8"
            )
            completed = subprocess.run(
                [
                    str(standalone),
                    "--native",
                    "--python", sys.executable,
                    "--models-dir",
                    str(models),
                    "--config",
                    str(config_path),
                    "--cache-dir",
                    str(tmp_path / "cache"),
                    "--skip-detector",
                    "--skip-depth",
                    "--skip-reid",
                    "--skip-semantic",
                    "--skip-face",
                ],
                check=True,
                capture_output=True,
                text=True,
                cwd=str(tmp_path),
            )
            self.assertIn("SurvNG Docker model installer", completed.stdout)
            self.assertNotIn("Could not locate SurvNG repository root", completed.stdout)
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue((config_path.parent / "secrets.json").is_file())
            self.assertTrue((config_path.parent / "secrets.key").is_file())
            self.assertEqual(
                payload["detector"]["model_path"],
                "/models/yolo26s_openvino_model/yolo26s.xml",
            )

    def test_install_docker_models_patches_config_without_wiping_cameras(self) -> None:
        script = ROOT / "scripts" / "install-docker-models.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            models = tmp_path / "models"
            config_path = tmp_path / "config" / "config.json"
            detector = models / "yolo26s_openvino_model"
            person = models / "person_reid_model"
            vehicle = models / "vehicle_reid_model"
            semantic = models / "mobileclip2-b-openvino-fp16"
            face = models / "face_model"
            face_det = models / "face_detector"
            detector.mkdir(parents=True)
            person.mkdir()
            vehicle.mkdir()
            semantic.mkdir()
            face.mkdir()
            face_det.mkdir()
            (detector / "yolo26s.xml").write_text("<net name='det'></net>\n", encoding="utf-8")
            (detector / "yolo26s.bin").write_bytes(b"det")
            (detector / "classes.txt").write_text("person\ncar\n", encoding="utf-8")
            (person / "person-reidentification-retail-0286.xml").write_text(
                "<net name='reid'><data offset='0' size='4'/></net>\n", encoding="utf-8"
            )
            (person / "person-reidentification-retail-0286.bin").write_bytes(b"reid")
            (vehicle / "vehicle-reid-0001.onnx").write_bytes(b"onnx")
            (semantic / "semantic_model.json").write_text("{}\n", encoding="utf-8")
            (semantic / "image_encoder.xml").write_text("<net></net>\n", encoding="utf-8")
            (face / "face-recognition-resnet100-arcface-onnx.xml").write_text(
                "<net name='arc'></net>\n", encoding="utf-8"
            )
            (face / "face-recognition-resnet100-arcface-onnx.bin").write_bytes(b"arc")
            (face / "landmarks-regression-retail-0009.xml").write_text(
                "<net name='lm'></net>\n", encoding="utf-8"
            )
            (face / "landmarks-regression-retail-0009.bin").write_bytes(b"lm")
            (face_det / "face-detection-retail-0004.xml").write_text(
                "<net name='fd'></net>\n", encoding="utf-8"
            )
            (face_det / "face-detection-retail-0004.bin").write_bytes(b"fd")

            payload = json.loads(
                (ROOT / "docker" / "config.example.json").read_text(encoding="utf-8")
            )
            payload["cameras"] = [{"name": "front-gate", "enabled": False}]
            payload["mqtt"]["host"] = "keep-this-broker.example"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

            completed = subprocess.run(
                [
                    str(script),
                    "--native",
                    "--models-dir",
                    str(models),
                    "--config",
                    str(config_path),
                    "--device",
                    "GPU",
                    "--cache-dir",
                    str(tmp_path / "cache"),
                    "--skip-depth",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Updated", completed.stdout)

            updated = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["cameras"], payload["cameras"])
            self.assertEqual(updated["mqtt"]["host"], "keep-this-broker.example")
            self.assertTrue(updated["detector"]["enabled"])
            self.assertEqual(
                updated["detector"]["model_path"],
                "/models/yolo26s_openvino_model/yolo26s.xml",
            )
            self.assertEqual(
                updated["detector"]["labels_path"],
                "/models/yolo26s_openvino_model/classes.txt",
            )
            self.assertEqual(updated["detector"]["device"], "GPU")
            self.assertEqual(updated["detector"]["cache_dir"], "/data/openvino-cache")
            tracking = updated["detector"]["tracking"]
            self.assertTrue(tracking["reid_enabled"])
            self.assertEqual(
                tracking["reid_model_path"],
                "/models/person_reid_model/person-reidentification-retail-0286.xml",
            )
            self.assertTrue(tracking["vehicle_reid_enabled"])
            self.assertEqual(
                tracking["vehicle_reid_model_path"],
                "/models/vehicle_reid_model/vehicle-reid-0001.onnx",
            )
            self.assertTrue(updated["semantic_search"]["enabled"])
            self.assertEqual(
                updated["semantic_search"]["model_dir"],
                "/models/mobileclip2-b-openvino-fp16",
            )
            self.assertEqual(updated["semantic_search"]["device"], "GPU")
            # Models of the retired face pipeline left on disk are not configured.
            for retired in ("face_recognition_enabled", "face_embedding_model_path",
                            "face_landmark_model_path", "face_detection_model_path"):
                self.assertNotIn(retired, updated["detector"])
            mode = stat.S_IMODE(config_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_install_docker_models_patches_config_without_semantic(self) -> None:
        script = ROOT / "scripts" / "install-docker-models.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            models = tmp_path / "models"
            config_path = tmp_path / "config" / "config.json"
            detector = models / "yolo26s_openvino_model"
            person = models / "person_reid_model"
            vehicle = models / "vehicle_reid_model"
            detector.mkdir(parents=True)
            person.mkdir()
            vehicle.mkdir()
            (detector / "yolo26s.xml").write_text("<net name='det'></net>\n", encoding="utf-8")
            (detector / "yolo26s.bin").write_bytes(b"det")
            (detector / "classes.txt").write_text("person\ncar\n", encoding="utf-8")
            (person / "person-reidentification-retail-0286.xml").write_text(
                "<net name='reid'><data offset='0' size='4'/></net>\n", encoding="utf-8"
            )
            (person / "person-reidentification-retail-0286.bin").write_bytes(b"reid")
            (vehicle / "vehicle-reid-0001.onnx").write_bytes(b"onnx")

            completed = subprocess.run(
                [
                    str(script),
                    "--native",
                    "--models-dir",
                    str(models),
                    "--config",
                    str(config_path),
                    "--cache-dir",
                    str(tmp_path / "cache"),
                    "--skip-detector",
                    "--skip-depth",
                    "--skip-reid",
                    "--skip-semantic",
                    "--skip-face",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Updated", completed.stdout)
            updated = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(updated["detector"]["enabled"])
            self.assertEqual(
                updated["detector"]["model_path"],
                "/models/yolo26s_openvino_model/yolo26s.xml",
            )
            tracking = updated["detector"]["tracking"]
            self.assertTrue(tracking["reid_enabled"])
            self.assertTrue(tracking["vehicle_reid_enabled"])
            self.assertFalse(updated["semantic_search"]["enabled"])
            self.assertEqual(updated["semantic_search"]["model_dir"], "")
            self.assertFalse(updated["detector"].get("face_recognition_enabled", False))

    def test_model_installer_dockerfile_and_notices_exist(self) -> None:
        dockerfile = ROOT / "Dockerfile.model-installer"
        self.assertTrue(dockerfile.is_file())
        text = dockerfile.read_text(encoding="utf-8")
        self.assertIn("model-installer", text)
        self.assertIn("THIRD_PARTY_MODELS.md", text)
        self.assertIn("install-docker-models.sh", text)
        self.assertIn("libxcb1", text)
        self.assertIn("libgl1", text)
        notice = ROOT / "docker" / "model-installer" / "NOTICE"
        models_doc = ROOT / "docker" / "model-installer" / "THIRD_PARTY_MODELS.md"
        self.assertTrue(notice.is_file())
        self.assertTrue(models_doc.is_file())
        self.assertIn("vehicle-reid-0001", models_doc.read_text(encoding="utf-8"))
        self.assertIn("ONNX", models_doc.read_text(encoding="utf-8"))


    def _lxc_installer_text(self) -> str:
        return (ROOT / "scripts" / "install-ubuntu-lxc.sh").read_text(encoding="utf-8")

    def test_lxc_installer_unit_starts_the_guarded_entrypoint(self) -> None:
        text = self._lxc_installer_text()
        readme = (ROOT / "README.install.systemd.md").read_text(encoding="utf-8")

        def exec_start(source: str) -> str:
            lines = [line for line in source.splitlines() if line.startswith("ExecStart=${SURVNG_ROOT}")]
            self.assertEqual(len(lines), 1, lines)
            return lines[0]

        unit_exec = exec_start(text)
        self.assertIn("/.venv/bin/python -m survng.app --host 0.0.0.0 --port 8088", unit_exec)
        self.assertNotIn("uvicorn", unit_exec)
        self.assertEqual(unit_exec, exec_start(readme))
        self.assertIn("Environment=SURVNG_OBSERVABILITY_SOCKET=/run/survng/observability.sock", text)
        self.assertIn("Restart=on-failure", text)
        self.assertNotIn("SURVNG_ALLOW_OPEN_BIND=1\n", text.split("[Service]")[-1].split("EOF")[0])
        self.assertIn('listen: "127.0.0.1:8554"', text)
        # The health check follows the configured scheme and port.
        self.assertNotIn("http://127.0.0.1:8088", text)
        self.assertIn('health_url="${web_scheme}://127.0.0.1:${web_port}/api/health"', text)
        self.assertIn("bootstrap.token", text)

    def test_lxc_installer_defaults_to_current_release(self) -> None:
        text = self._lxc_installer_text()
        self.assertIn('SURVNG_GIT_BRANCH="${SURVNG_GIT_BRANCH:-v3.0}"', text)
        self.assertIn("raw.githubusercontent.com/InstigatorX/SurvNG/v3.0/scripts/install-ubuntu-lxc.sh", text)
        self.assertIn("(default: v3.0)", text)
        self.assertNotRegex(text, r"\bv[12]\.\d")
        self.assertIn('remote set-branches --add origin "$SURVNG_GIT_BRANCH"', text)

    def test_lxc_installer_refuses_sign_in_off_before_changing_the_install(self) -> None:
        text = self._lxc_installer_text()
        start = "<<'PREFLIGHT_SIGN_IN' || preflight_status=$?\n"
        self.assertEqual(text.count(start), 1)
        # The preflight runs before the checkout, pip install and frontend build.
        preflight_at = text.index(start)
        for step in ('log "Checking out', "pip\" install -r", "npm run build"):
            self.assertLess(preflight_at, text.index(step), step)
        self.assertLess(text.index("unit_open_bind=\"$(systemctl show"), preflight_at)
        snippet = text.split(start, 1)[1].split("\nPREFLIGHT_SIGN_IN\n", 1)[0]
        self.assertNotIn("survng", snippet)  # needs only the standard library

        with tempfile.TemporaryDirectory() as tmpdir:
            script = Path(tmpdir) / "preflight.py"
            script.write_text(snippet, encoding="utf-8")
            config = Path(tmpdir) / "config.json"

            def run(raw: object | str, open_bind: str = "") -> int:
                config.write_text(raw if isinstance(raw, str) else json.dumps(raw), encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, "-I", str(script), str(config), open_bind],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return result.returncode

            self.assertEqual(run({}), 3)
            self.assertEqual(run({"web_auth": {"enabled": False}, "api_auth": {"enabled": False}}), 3)
            self.assertEqual(run({"web_auth": {"enabled": "false"}}), 3)
            self.assertEqual(run({"web_auth": {"enabled": True}}), 0)
            self.assertEqual(run({"api_auth": {"enabled": True}}), 0)
            self.assertEqual(run({"web_auth": {"enabled": "true"}}), 0)
            self.assertEqual(run({}, open_bind="1"), 0)
            self.assertEqual(run({}, open_bind="0"), 3)
            self.assertEqual(run("{not json"), 2)
            self.assertEqual(run([]), 2)

            example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
            self.assertEqual(run(example), 3)

    def test_lxc_installer_config_step_turns_on_sign_in_and_checks_bind_policy(self) -> None:
        text = self._lxc_installer_text()
        start = "<<'PREPARE_CONFIG' || config_status=$?\n"
        self.assertEqual(text.count(start), 1)
        snippet = text.split(start, 1)[1].split("\nPREPARE_CONFIG\n", 1)[0]
        environ = {key: value for key, value in os.environ.items() if key != "SURVNG_ALLOW_OPEN_BIND"}
        environ["PYTHONPATH"] = str(ROOT)

        with tempfile.TemporaryDirectory() as tmpdir:
            script = Path(tmpdir) / "prepare_config.py"
            script.write_text(snippet, encoding="utf-8")

            def run(config: Path, new_config: str, enable: str, open_bind: str = "") -> int:
                result = subprocess.run(
                    [sys.executable, str(script), str(config), new_config, enable],
                    env={**environ, "SURVNG_ALLOW_OPEN_BIND": open_bind},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return result.returncode

            fresh = Path(tmpdir) / "fresh" / "config.json"
            fresh.parent.mkdir()
            initialize_config(ROOT / "config.example.json", fresh, storage_dir="/srv/survng/media")
            self.assertEqual(run(fresh, "1", "0"), 0)
            config = load_config(fresh)
            self.assertTrue(config.web_auth.enabled)
            self.assertEqual(config.database_dir, "/var/lib/survng/database")
            self.assertEqual(config.recording_index_dir, "/var/lib/survng/recording-index")
            self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o600)

            existing = Path(tmpdir) / "existing" / "config.json"
            existing.parent.mkdir()
            initialize_config(ROOT / "config.example.json", existing, storage_dir="/srv/survng/media")
            before = existing.read_text(encoding="utf-8")
            self.assertEqual(run(existing, "0", "0"), 3)
            self.assertEqual(run(existing, "0", "0", open_bind="1"), 0)
            self.assertEqual(existing.read_text(encoding="utf-8"), before)
            self.assertEqual(run(existing, "0", "1"), 0)
            self.assertTrue(load_config(existing).web_auth.enabled)
            self.assertEqual(load_config(existing).database_dir, "")


if __name__ == "__main__":
    unittest.main()
