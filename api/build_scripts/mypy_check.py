import os
import re
import subprocess
import sys
from pathlib import Path


def _write_summary(message: str) -> None:
    "Append a mypy section to the GitHub job summary, when running in GitHub Actions."
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    with open(summary_path, "a", encoding="utf-8") as summary:
        summary.write(f"### mypy (non-blocking)\n\n{message}\n")


def main() -> None:
    "Run mypy as an advisory check. Exits non-zero on errors; CI runs this step with continue-on-error."
    files = sorted(str(path) for path in Path("howler").rglob("*.py"))

    print("\n=== mypy ===", flush=True)
    print("> python -m mypy howler", flush=True)
    process = subprocess.run([sys.executable, "-m", "mypy", *files], capture_output=True, text=True)
    print(process.stdout, end="")
    print(process.stderr, end="", file=sys.stderr)

    match = re.search(r"Found (\d+) errors?", process.stdout)
    if match:
        _write_summary(f"mypy reported **{match.group(1)}** error(s).")
    elif process.returncode == 0:
        _write_summary("mypy reported **0** error(s).")
    else:
        _write_summary("mypy failed to run; see the step log.")

    sys.exit(process.returncode)


if __name__ == "__main__":
    main()
