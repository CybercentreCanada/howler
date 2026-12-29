import shlex
import subprocess


def prep_command(cmd: str) -> list[str]:
    print(">", cmd, flush=True)
    return shlex.split(cmd)


def main() -> None:
    subprocess.check_call(prep_command("python -m basedpyright --project pyproject.toml --level warning"))


if __name__ == "__main__":
    main()
