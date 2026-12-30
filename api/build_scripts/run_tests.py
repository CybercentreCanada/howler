import os
import platform
import re
import shlex
import signal
import socket
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

TEST_PREFIX = "howler-test"


def prep_command(cmd: str):
    print(">", cmd)
    return shlex.split(cmd)


def get_available_port() -> int:
    """Reserve an ephemeral local port number for the test API server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_server_ready(server: subprocess.Popen[bytes], port: int, timeout: float) -> None:
    """Wait for the test API server to accept a TCP connection."""
    deadline = time.monotonic() + timeout
    while True:
        return_code = server.poll()
        if return_code is not None:
            raise subprocess.SubprocessError(
                f"Test API server exited with status {return_code} before becoming ready on port {port}."
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.SubprocessError(
                f"Test API server did not become ready on port {port} within {timeout:g} seconds."
            )

        try:
            with socket.create_connection(("127.0.0.1", port), timeout=min(0.2, remaining)):
                return
        except OSError:
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def _stop_server(server: subprocess.Popen[bytes] | None) -> None:
    """Stop and reap the background API server if it is still running."""
    if server is None:
        return

    if server.poll() is None:
        print("Shutting down background server")
        server.send_signal(signal.SIGINT)
    try:
        server.wait(timeout=30)
    except subprocess.TimeoutExpired:
        print("WARN: Background server did not stop, killing it; its coverage data may be lost")
        server.kill()
        server.wait()


def _stop_pytest(pytest: subprocess.Popen[str] | None) -> None:
    """Stop an interrupted pytest run, draining its output so it cannot block on a full pipe."""
    if pytest is None or pytest.returncode is not None:
        return

    # Ctrl+C reaches pytest directly, so give it a chance to exit before signalling it a second time.
    for signum, timeout in ((None, 5), (signal.SIGINT, 10), (signal.SIGKILL, 10)):
        if signum is not None:
            pytest.send_signal(signum)
        try:
            output, _ = pytest.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            continue
        sys.stdout.write(output or "")
        return
    print("WARN: pytest is still holding its output open; continuing with cleanup")


def _cleanup_test_resources(env: dict[str, str]) -> None:
    """Delete what this run created in Elasticsearch, without affecting the test result."""
    command = f"python -m build_scripts.cleanup_test_resources {env['HWL_DATASTORE_INDEX_PREFIX']}"
    try:
        subprocess.check_call(prep_command(command), env=env, cwd=Path(__file__).parent.parent, timeout=300)
    except (subprocess.SubprocessError, OSError) as e:
        print("WARN: Could not clean up test resources:", e)


def _coverage_enabled() -> bool:
    """Return whether the test runner should instrument the API and pytest."""
    return os.environ.get("HWL_TEST_COVERAGE", "true").strip().lower() not in {"", "0", "false", "no", "off"}


def main():  # noqa: C901
    background_server = None
    pytest = None
    test_env: dict[str, str] = {}
    # Treat termination like Ctrl+C so that cleanup still runs.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # Leave runs under nohup alone.
        signal.signal(signal.SIGHUP, signal.default_int_handler)
    try:
        run_id = uuid.uuid4().hex
        api_port = get_available_port()
        coverage_enabled = _coverage_enabled()
        test_env = {
            **os.environ,
            "FLASK_RUN_PORT": str(api_port),
            "HWL_DATASTORE_INDEX_PREFIX": f"{TEST_PREFIX}-{run_id}",
            "HWL_TEST_API_HOST": f"http://localhost:{api_port}",
            "TESTING": "true",
            "HWL_START_BACKGROUND_SERVICES": "false",
            "HWL_CORRELATION_QUEUE_NAME": f"howler.ingestion_queue.test.{run_id}",
            "HWL_ANNOTATION_QUEUE_NAME": f"howler.annotation_queue.test.{run_id}",
        }

        if coverage_enabled:
            print("Removing existing coverage files")
            subprocess.check_call(
                prep_command("coverage erase --data-file=.coverage"),
            )

        server_command = "coverage run -m flask --app build_scripts.coverage_context run --no-reload"
        if coverage_enabled:
            print("Running howler server (with coverage)")
        else:
            print("Running howler server (without coverage)")
            server_command = "flask --app howler.app run --no-reload"
        try:
            background_server = subprocess.Popen(
                prep_command(server_command),
                env={**test_env, "HWL_START_BACKGROUND_SERVICES": "true"},
            )
        except OSError as e:
            raise subprocess.SubprocessError(f"Could not start the test API server: {e}") from e

        startup_timeout = float(os.environ.get("HWL_TEST_API_STARTUP_TIMEOUT", "60"))
        _wait_for_server_ready(background_server, api_port, startup_timeout)
        print("Running pytest")
        pytest_args = sys.argv[1:] if len(sys.argv) > 1 else ["test"]
        pytest_cmd = ["pytest"]
        if coverage_enabled:
            pytest_cmd.extend(
                [
                    "--cov=howler",
                    "--cov-branch",
                    "--cov-config=.coveragerc.pytest",
                    "--cov-context=test",
                    "-p",
                    "build_scripts.coverage_context",
                ]
            )
        pytest_cmd.extend(["-rFE", "-v", *pytest_args])
        if os.environ.get("HWL_TEST_METRICS_PATH"):
            pytest_cmd.extend(["-p", "build_scripts.test_metrics"])
        print(">", shlex.join(pytest_cmd))

        pytest = subprocess.Popen(
            pytest_cmd,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=test_env,
        )

        output_lines: list[str] = []
        if pytest.stdout:
            for line in pytest.stdout:
                output_lines.append(line)
                sys.stdout.write(line)
                sys.stdout.flush()

        output = "".join(output_lines)
        return_code = pytest.wait()
        if return_code > 0:
            if output and os.environ.get("WRITE_MARKDOWN", ""):
                markdown_output = textwrap.dedent(
                    f"""
                ![Static Badge](https://img.shields.io/badge/build%20(Python%20{platform.python_version()})-failing-red)

                <details>
                    <summary>Error Output</summary>
                """
                ).strip()

                raw_failures = re.sub(
                    r"[\s\S]+=+ FAILURES =+([\S\s]+)-+ coverage[\s\S]+",
                    r"\n\1",
                    output,
                )

                markdown_output += "\n".join(("    " + line) for line in raw_failures.splitlines())

                markdown_output += "\n</details>"

                print("Markdown result:")
                print(markdown_output)

                (Path(__file__).parent.parent / "test-results.md").write_text(markdown_output)

            raise subprocess.CalledProcessError(return_code, pytest.args, output=output, stderr=None)

        _stop_server(background_server)

        if coverage_enabled:
            print("Coverage server is down, combining coverage files")

            workdir = Path(__file__).parent.parent
            if not (workdir / ".coverage.server").exists():
                print("WARN: .coverage.server file missing!")

            if not (workdir / ".coverage.pytest").exists():
                print("WARN: .coverage.pytest file missing!")

            subprocess.check_call(
                prep_command("coverage combine --data-file=.coverage .coverage.server .coverage.pytest"),
            )

    except KeyboardInterrupt:
        print("Test run interrupted")
        sys.exit(130)
    except (subprocess.SubprocessError, OSError) as e:
        print("Error occurred while running script:", e)
        sys.exit(e.returncode if isinstance(e, subprocess.CalledProcessError) else 1)
    finally:
        # A second interrupt must not abandon cleanup. The cleanup process inherits this.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        _stop_pytest(pytest)
        _stop_server(background_server)
        if background_server:
            _cleanup_test_resources(test_env)


if __name__ == "__main__":
    main()
