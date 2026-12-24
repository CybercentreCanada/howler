import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

API_DIR = Path(__file__).resolve().parents[2]
RUNNER_PATH = API_DIR / "build_scripts" / "run_tests.py"


def _write_executable(path: Path, source: str) -> None:
    path.write_text(f"#!{sys.executable}\n{source}")
    path.chmod(0o755)


def _create_fake_commands(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "commands.jsonl"
    helpers = """
import json
import os
import signal
import socket
import sys
import time

def record(command, arguments):
    with open(os.environ["RUNNER_TEST_LOG"], "a", encoding="utf-8") as log_file:
        log_file.write(json.dumps([command, arguments]) + "\\n")

def run_server():
    mode = os.environ.get("FAKE_SERVER_MODE", "ready")
    if mode == "crash":
        sys.exit(23)
    if mode == "never_ready":
        while True:
            time.sleep(0.02)
    if mode == "delayed":
        time.sleep(float(os.environ.get("FAKE_SERVER_DELAY", "0.2")))
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", int(os.environ["FLASK_RUN_PORT"])))
    server.listen()
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    while True:
        connection, _ = server.accept()
        connection.close()
"""
    coverage_source = (
        helpers
        + """
record("coverage", sys.argv[1:])
if sys.argv[1:2] == ["run"]:
    run_server()
"""
    )
    flask_source = (
        helpers
        + """
record("flask", sys.argv[1:])
run_server()
"""
    )
    pytest_source = (
        helpers
        + """
record("pytest", sys.argv[1:])
record("pytest_started", [time.time()])
record("run_prefix", [os.environ["HWL_DATASTORE_INDEX_PREFIX"]])
print("UTF-8 output: café 🧪", flush=True)
time.sleep(float(os.environ.get("FAKE_PYTEST_DELAY", "0")))
print("pytest finished", flush=True)
sys.exit(int(os.environ.get("FAKE_PYTEST_EXIT", "0")))
"""
    )
    python_source = (
        helpers
        + """
record("python", sys.argv[1:])
sys.exit(int(os.environ.get("FAKE_CLEANUP_EXIT", "0")))
"""
    )
    _write_executable(bin_dir / "coverage", coverage_source)
    _write_executable(bin_dir / "flask", flask_source)
    _write_executable(bin_dir / "pytest", pytest_source)
    _write_executable(bin_dir / "python", python_source)
    return bin_dir, log_path


def _run_test_runner(
    tmp_path: Path,
    bin_dir: Path,
    log_path: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _runner_env(bin_dir, log_path, extra_env=extra_env)
    return subprocess.run(
        [sys.executable, str(RUNNER_PATH)],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        env=env,
        text=True,
        timeout=8,
    )


def _runner_env(bin_dir: Path, log_path: Path, *, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "RUNNER_TEST_LOG": str(log_path),
        "HWL_TEST_API_STARTUP_TIMEOUT": "1",
        "PYTHONUNBUFFERED": "1",
    }
    env.pop("HWL_TEST_COVERAGE", None)
    env.update(extra_env or {})
    return env


def _read_commands(log_path: Path) -> list[tuple[str, list[str]]]:
    return [tuple(json.loads(line)) for line in log_path.read_text().splitlines()]


def test_waits_for_test_api_readiness_without_fixed_startup_sleep(tmp_path: Path) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)
    started = time.time()

    result = _run_test_runner(
        tmp_path,
        bin_dir,
        log_path,
        extra_env={"FAKE_SERVER_MODE": "delayed", "FAKE_SERVER_DELAY": "0.2"},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    pytest_started = next(
        arguments[0] for command, arguments in _read_commands(log_path) if command == "pytest_started"
    )
    assert pytest_started - started < 1.5


def test_reports_test_api_crash_before_starting_pytest(tmp_path: Path) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)

    result = _run_test_runner(tmp_path, bin_dir, log_path, extra_env={"FAKE_SERVER_MODE": "crash"})

    assert result.returncode == 1
    assert "Test API server exited with status 23" in result.stdout
    assert not any(command == "pytest" for command, _ in _read_commands(log_path))


def test_reports_test_api_readiness_timeout(tmp_path: Path) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)

    result = _run_test_runner(
        tmp_path,
        bin_dir,
        log_path,
        extra_env={"FAKE_SERVER_MODE": "never_ready", "HWL_TEST_API_STARTUP_TIMEOUT": "0.25"},
    )

    assert result.returncode == 1
    assert "Test API server did not become ready" in result.stdout
    assert "within 0.25 seconds" in result.stdout
    assert not any(command == "pytest" for command, _ in _read_commands(log_path))


def test_streams_complete_utf8_pytest_lines_before_pytest_exits(tmp_path: Path) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)
    process = subprocess.Popen(
        [sys.executable, str(RUNNER_PATH)],
        cwd=tmp_path,
        env=_runner_env(bin_dir, log_path, extra_env={"FAKE_PYTEST_DELAY": "0.5"}),
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    output_lines: list[str] = []
    streamed_before_exit = False
    assert process.stdout is not None

    while True:
        ready, _, _ = select.select([process.stdout], [], [], 3)
        if not ready:
            output_lines.append("Timed out waiting for runner output")
            break

        line = process.stdout.readline()
        if not line:
            break
        output_lines.append(line)
        if "UTF-8 output:" in line:
            streamed_before_exit = process.poll() is None

    remaining, _ = process.communicate(timeout=3)
    output = "".join(output_lines) + remaining

    assert process.returncode == 0, output
    assert "UTF-8 output: café 🧪" in output
    assert streamed_before_exit


@pytest.mark.parametrize(
    ("coverage_value", "coverage_enabled"),
    [(None, True), ("false", False)],
    ids=("default-enabled", "disabled"),
)
def test_coverage_mode_applies_to_server_and_pytest(
    tmp_path: Path, coverage_value: str | None, coverage_enabled: bool
) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)
    extra_env = {"HWL_TEST_COVERAGE": coverage_value} if coverage_value is not None else None

    result = _run_test_runner(tmp_path, bin_dir, log_path, extra_env=extra_env)

    assert result.returncode == 0, result.stdout + result.stderr
    commands = _read_commands(log_path)
    pytest_args = next(arguments for command, arguments in commands if command == "pytest")
    if coverage_enabled:
        assert ("coverage", ["erase", "--data-file=.coverage"]) in commands
        assert (
            "coverage",
            ["run", "-m", "flask", "--app", "build_scripts.coverage_context", "run", "--no-reload"],
        ) in commands
        assert ("coverage", ["combine", "--data-file=.coverage", ".coverage.server", ".coverage.pytest"]) in commands
        assert {"--cov=howler", "--cov-branch", "--cov-config=.coveragerc.pytest", "--cov-context=test"} <= set(
            pytest_args
        )
        assert "build_scripts.coverage_context" in pytest_args
    else:
        assert any(command == "flask" for command, _ in commands)
        assert not any(command == "coverage" for command, _ in commands)
        assert not any(argument.startswith("--cov") for argument in pytest_args)


def _cleanup_commands(log_path: Path) -> list[list[str]]:
    """Return the arguments of each cleanup command the runner started."""
    return [arguments for command, arguments in _read_commands(log_path) if command == "python"]


@pytest.mark.parametrize("pytest_exit", [0, 5], ids=("passing", "failing"))
def test_cleans_up_only_its_own_resources_after_the_run(tmp_path: Path, pytest_exit: int) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)

    result = _run_test_runner(tmp_path, bin_dir, log_path, extra_env={"FAKE_PYTEST_EXIT": str(pytest_exit)})

    assert result.returncode == pytest_exit, result.stdout + result.stderr
    run_prefix = next(arguments[0] for command, arguments in _read_commands(log_path) if command == "run_prefix")
    assert _cleanup_commands(log_path) == [["-m", "build_scripts.cleanup_test_resources", run_prefix]]


@pytest.mark.parametrize(
    ("signum", "whole_group"),
    [(signal.SIGINT, True), (signal.SIGTERM, False), (signal.SIGHUP, True)],
    ids=("ctrl-c", "terminated", "terminal-closed"),
)
def test_cleans_up_when_the_run_is_interrupted(tmp_path: Path, signum: signal.Signals, whole_group: bool) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)
    process = subprocess.Popen(
        [sys.executable, str(RUNNER_PATH)],
        cwd=tmp_path,
        env=_runner_env(bin_dir, log_path, extra_env={"FAKE_PYTEST_DELAY": "30"}),
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert process.stdout is not None
    while "UTF-8 output:" not in (line := process.stdout.readline()):
        assert line, "Runner exited before pytest started"

    if whole_group:
        os.killpg(process.pid, signum)
    else:
        process.send_signal(signum)
    output, _ = process.communicate(timeout=20)

    assert process.returncode == 130, output
    assert len(_cleanup_commands(log_path)) == 1


def test_cleanup_failure_is_reported_without_changing_the_exit_code(tmp_path: Path) -> None:
    bin_dir, log_path = _create_fake_commands(tmp_path)

    result = _run_test_runner(tmp_path, bin_dir, log_path, extra_env={"FAKE_CLEANUP_EXIT": "1"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Could not clean up test resources" in result.stdout
