"""Non-destructive checks for start.sh Qdrant backend validation and mode gating."""

import os
import shutil
import signal
import subprocess
import time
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


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _read_pid(path: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            content = path.read_text().strip()
            if content:
                return int(content)
        except (OSError, ValueError):
            pass
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for PID in {path}")


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def test_sigint_stops_wrapper_and_uvicorn_process_tree(tmp_path):
    script = _copy_start_script(tmp_path)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    uv = fake_bin / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "sync" ]; then exit 0; fi\n'
        'if [ "${1:-}" = "run" ] && [ "${2:-}" = "python" ]; then shift 2; fi\n'
        'if [ "${1:-}" = "-" ]; then cat >/dev/null; exit 0; fi\n'
        'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "uvicorn" ]; then\n'
        f'    printf "%s\\n" "$$" > "{pid_dir}/reloader.pid"\n'
        "    sleep 300 &\n"
        f'    printf "%s\\n" "$!" > "{pid_dir}/worker.pid"\n'
        "    wait\n"
        "    exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    uv.chmod(0o755)

    env = _clean_env()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["VECTOR_BACKEND"] = "qdrant_local"
    env["API_KEYS"] = '{"test":{"tenant":"default","role":"admin"}}'
    env["LITELLM_MASTER_KEY"] = "sk-test"
    proc = subprocess.Popen(
        ["bash", str(script), "--backend-only"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    reloader_pid = worker_pid = None
    try:
        reloader_file = pid_dir / "reloader.pid"
        worker_file = pid_dir / "worker.pid"
        reloader_pid = _read_pid(reloader_file)
        worker_pid = _read_pid(worker_file)

        proc.send_signal(signal.SIGINT)

        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 130, stderr
        assert "All services stopped cleanly" in stdout
        assert _wait_until(lambda: not _pid_alive(reloader_pid))
        assert _wait_until(lambda: not _pid_alive(worker_pid))
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        for pid in (reloader_pid, worker_pid):
            if pid and _pid_alive(pid):
                _kill_process_group(pid)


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
