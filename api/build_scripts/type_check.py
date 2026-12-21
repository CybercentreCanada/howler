import shlex
import subprocess


def prep_command(cmd: str) -> list[str]:
    "Take in a raw string and return a split array of entries understood by functions like subprocess.check_output."
    print(">", cmd, flush=True)
    return shlex.split(cmd)


def main() -> None:
    "Main type checking script. basedpyright is the blocking type gate; see mypy_check.py for the advisory mypy run."
    print("\n=== basedpyright ===", flush=True)
    subprocess.check_call(prep_command("python -m basedpyright --project pyproject.toml --level warning"))


if __name__ == "__main__":
    main()
