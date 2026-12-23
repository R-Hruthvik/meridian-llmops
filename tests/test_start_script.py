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
    for key in (
        "VECTOR_BACKEND",
        "QDRANT_HOST",
        "QDRANT_PORT",
        "API_KEYS",
        "LITELLM_MASTER_KEY",
        "APP_ENV",
        "PORT",
        "GATEWAY_PORT",
    ):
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


def _install_fake_tools(tmp_path: Path) -> tuple[Path, Path]:
    """Fake uv/npm that record the exported API_KEYS and run real Python for `uv run python -c`."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    capture = tmp_path / "api_keys.txt"
    uv = fake_bin / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "${{API_KEYS:-}}" >> "{capture}"\n'
        'if [ "${1:-}" = "run" ] && [ "${2:-}" = "python" ] && [ "${3:-}" = "-c" ]; then\n'
        "    shift 3\n"
        '    exec python3 -c "$@"\n'
        "fi\n"
        "exit 0\n"
    )
    uv.chmod(0o755)
    npm = fake_bin / "npm"
    npm.write_text("#!/usr/bin/env bash\nexit 0\n")
    npm.chmod(0o755)
    return fake_bin, capture


def _run_start(
    tmp_path: Path, args: list[str], extra_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess, list[str]]:
    script = _copy_start_script(tmp_path)
    fake_bin, capture = _install_fake_tools(tmp_path)
    env = _clean_env()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ["bash", str(script), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    captured = capture.read_text().splitlines() if capture.exists() else []
    return result, captured


DOTENV_ADMIN_KEYS = '{"from-dotenv":{"tenant":"default","role":"admin"}}'
ENV_LOCAL_ADMIN_KEYS = '{"from-env-local":{"tenant":"default","role":"admin"}}'
ENVIRONMENT_ADMIN_KEYS = '{"from-environment":{"tenant":"default","role":"admin"}}'


def test_api_keys_read_from_dotenv(tmp_path):
    (tmp_path / ".env").write_text(f"API_KEYS={DOTENV_ADMIN_KEYS}\nLITELLM_MASTER_KEY=sk-test\n")
    result, captured = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    assert captured[-1] == DOTENV_ADMIN_KEYS
    assert DOTENV_ADMIN_KEYS not in result.stdout
    assert not (tmp_path / ".env.local").exists()


def test_env_local_api_keys_win_over_dotenv(tmp_path):
    (tmp_path / ".env").write_text(f"API_KEYS={DOTENV_ADMIN_KEYS}\n")
    (tmp_path / ".env.local").write_text(f"API_KEYS={ENV_LOCAL_ADMIN_KEYS}\n")
    result, captured = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    assert captured[-1] == ENV_LOCAL_ADMIN_KEYS


def test_environment_api_keys_win_over_files(tmp_path):
    (tmp_path / ".env").write_text(f"API_KEYS={DOTENV_ADMIN_KEYS}\n")
    (tmp_path / ".env.local").write_text(f"API_KEYS={ENV_LOCAL_ADMIN_KEYS}\n")
    result, captured = _run_start(
        tmp_path, ["--gateway-only"], {"API_KEYS": ENVIRONMENT_ADMIN_KEYS}
    )
    assert result.returncode == 0, result.stderr
    assert captured[-1] == ENVIRONMENT_ADMIN_KEYS


def test_dev_key_generated_only_when_no_keys_configured(tmp_path):
    result, captured = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    local_env = tmp_path / ".env.local"
    assert local_env.exists()
    assert (local_env.stat().st_mode & 0o777) == 0o600
    contents = local_env.read_text()
    assert contents.endswith(" # generated by start.sh\n")
    generated = contents.split("API_KEYS=", 1)[1].split(" # generated", 1)[0].strip()
    assert generated == captured[-1]
    assert generated not in result.stdout


def test_prod_reads_keys_from_dotenv_instead_of_exiting(tmp_path):
    (tmp_path / ".env").write_text(
        f"VECTOR_BACKEND=qdrant_local\nAPI_KEYS={DOTENV_ADMIN_KEYS}\nLITELLM_MASTER_KEY=sk-test\n"
    )
    result, captured = _run_start(tmp_path, ["--prod"])
    assert result.returncode == 0, result.stderr
    assert "must be set for --prod" not in result.stderr
    assert captured[-1] == DOTENV_ADMIN_KEYS
    assert not (tmp_path / ".env.local").exists()


def test_prod_rejects_env_local_only_keys(tmp_path):
    (tmp_path / ".env.local").write_text(
        f"API_KEYS={DOTENV_ADMIN_KEYS}\nLITELLM_MASTER_KEY=sk-test\n"
    )
    result, _ = _run_start(tmp_path, ["--prod"])
    assert result.returncode == 1
    assert "must be set for --prod" in result.stdout + result.stderr


def test_generated_env_local_key_does_not_shadow_dotenv(tmp_path):
    (tmp_path / ".env").write_text(f"API_KEYS={DOTENV_ADMIN_KEYS}\n")
    (tmp_path / ".env.local").write_text(
        f"API_KEYS={ENV_LOCAL_ADMIN_KEYS} # generated by start.sh\n"
    )
    result, captured = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    assert captured[-1] == DOTENV_ADMIN_KEYS
    assert "API_KEYS: loaded from .env.local" not in result.stdout


def test_user_env_local_key_above_generated_line_wins(tmp_path):
    (tmp_path / ".env").write_text(f"API_KEYS={DOTENV_ADMIN_KEYS}\n")
    (tmp_path / ".env.local").write_text(
        f"API_KEYS={ENV_LOCAL_ADMIN_KEYS}\n"
        f"API_KEYS={DOTENV_ADMIN_KEYS} # generated by start.sh\n"
    )
    result, captured = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    assert captured[-1] == ENV_LOCAL_ADMIN_KEYS


def test_export_env_local_key_above_generated_line_wins(tmp_path):
    (tmp_path / ".env").write_text(f"API_KEYS={DOTENV_ADMIN_KEYS}\n")
    (tmp_path / ".env.local").write_text(
        f"export API_KEYS={ENV_LOCAL_ADMIN_KEYS}\n"
        f"API_KEYS={DOTENV_ADMIN_KEYS} # generated by start.sh\n"
    )
    result, captured = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    assert captured[-1] == ENV_LOCAL_ADMIN_KEYS


def test_generated_key_rewrite_removes_duplicate_variants(tmp_path):
    (tmp_path / ".env.local").write_text(
        "export API_KEYS=\n"
        "  API_KEYS = \n"
        "LITELLM_MASTER_KEY=sk-keep\n"
        "KEEP_ME=1\n"
    )
    result, _ = _run_start(tmp_path, ["--gateway-only"])
    assert result.returncode == 0, result.stderr
    lines = (tmp_path / ".env.local").read_text().splitlines()
    api_key_lines = [line for line in lines if "API_KEYS" in line]
    assert len(api_key_lines) == 1
    assert api_key_lines[0].endswith("# generated by start.sh")
    assert "LITELLM_MASTER_KEY=sk-keep" in lines
    assert "KEEP_ME=1" in lines


def test_env_example_template_fails_closed_for_production(tmp_path):
    shutil.copy2(ROOT / ".env.example", tmp_path / ".env")
    result, _ = _run_start(tmp_path, ["--prod"])
    assert result.returncode == 1
    assert "must be set for --prod" in result.stdout + result.stderr
