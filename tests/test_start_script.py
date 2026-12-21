"""Non-destructive checks for start.sh Qdrant backend validation and mode gating."""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _copy_start_script(tmp_path: Path) -> Path:
    target = tmp_path / "start.sh"
    shutil.copy2(ROOT / "start.sh", target)
    return target


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("VECTOR_BACKEND", "QDRANT_HOST", "QDRANT_PORT"):
        env.pop(key, None)
    return env


def _check_qdrant(tmp_path: Path, extra_env: dict[str, str] | None = None):
    script = _copy_start_script(tmp_path)
    env = _clean_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(script), "--check-qdrant"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_start_script_syntax():
    result = subprocess.run(
        ["bash", "-n", str(ROOT / "start.sh")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_qdrant_local_skips_compose_and_server_preflight(tmp_path):
    result = _check_qdrant(tmp_path, {"VECTOR_BACKEND": "qdrant_local"})
    assert result.returncode == 0, result.stderr
    assert "VECTOR_BACKEND=qdrant_local" in result.stdout
    assert "skipping Docker Compose and server health check" in result.stdout
    assert not (tmp_path / "storage").exists()


def test_qdrant_local_read_from_dotenv(tmp_path):
    (tmp_path / ".env").write_text("VECTOR_BACKEND='qdrant_local'\n")
    result = _check_qdrant(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "embedded local backend" in result.stdout


def test_qdrant_local_read_from_dotenv_with_export_spaces_and_comment(tmp_path):
    (tmp_path / ".env").write_text(
        "# local config\nexport   VECTOR_BACKEND = \"qdrant_local\" # embedded\n"
    )
    result = _check_qdrant(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "embedded local backend" in result.stdout


def test_env_vector_backend_wins_over_dotenv(tmp_path):
    (tmp_path / ".env").write_text("VECTOR_BACKEND=qdrant_local\n")
    result = _check_qdrant(tmp_path, {"VECTOR_BACKEND": "qdrant"})
    assert result.returncode == 1
    assert "docker-compose.yml is missing" in result.stderr


def test_external_qdrant_config_skips_missing_compose(tmp_path):
    result = _check_qdrant(tmp_path, {"QDRANT_HOST": "qdrant.example.internal"})
    assert result.returncode == 0, result.stderr
    assert "external server configured" in result.stdout


def test_gateway_only_skips_compose_validation_and_qdrant_stack(tmp_path):
    script = _copy_start_script(tmp_path)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uv_log = tmp_path / "uv.log"
    docker_log = tmp_path / "docker.log"
    uv = fake_bin / "uv"
    uv.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{uv_log}"\nexit 0\n')
    uv.chmod(0o755)
    docker = fake_bin / "docker"
    docker.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{docker_log}"\nexit 0\n')
    docker.chmod(0o755)

    env = _clean_env()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["API_KEYS"] = '{"test":{"tenant":"default","role":"admin"}}'
    env["LITELLM_MASTER_KEY"] = "sk-test"
    result = subprocess.run(
        ["bash", str(script), "--gateway-only"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "docker-compose.yml is missing" not in result.stderr
    assert "uvicorn services.gateway.app:app" in uv_log.read_text()
    assert not docker_log.exists()


def test_server_qdrant_missing_compose_fails_with_guidance(tmp_path):
    result = _check_qdrant(tmp_path, {"VECTOR_BACKEND": "qdrant"})
    assert result.returncode == 1
    assert "docker-compose.yml is missing" in result.stderr
    assert "VECTOR_BACKEND=qdrant_local" in result.stderr
    assert "QDRANT_HOST/QDRANT_PORT" in result.stderr


def test_server_qdrant_with_compose_passes_check(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    result = _check_qdrant(tmp_path)
    assert result.returncode == 0, result.stderr
