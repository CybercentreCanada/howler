import shlex
import subprocess
import sys


def prep_command(cmd: str) -> list[str]:
    "Take in a raw string and return a split array of entries understood by functions like subprocess.check_output."
    sys.stdout.write(f"> {cmd}\n")
    sys.stdout.flush()
    return shlex.split(cmd)


def main() -> None:
    "Run basedpyright over the MCP package."
    subprocess.check_call(prep_command("python -m basedpyright --project pyproject.toml --level warning"))


if __name__ == "__main__":
    main()
