import shlex
import subprocess


def prep_command(cmd: str):
    print(">", cmd)
    return shlex.split(cmd)


def main():
    result = subprocess.check_output(prep_command('find sync -type f -name "*.py"')).decode().strip().split("\n")

    subprocess.check_call(prep_command(f"python -m mypy --disable-error-code=import-untyped {' '.join(result)}"))


if __name__ == "__main__":
    main()
