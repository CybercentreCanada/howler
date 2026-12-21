"""Helpers for rewriting Release Please notes in Howler's release-note style.

The ``release-notes`` workflow runs three steps around an LLM call:

* ``prepare`` splits a Release Please pull request body, and writes the raw
  notes, commit context and style examples for the model to read.
* ``validate`` checks the model's output against the expected format, so that
  nothing but one-line bullets and links to this repository's pull requests can
  reach a pull request.
* ``render`` produces the new pull request body and the new package changelog.

Release Please builds the GitHub release from the pull request body and needs
its ``## [x.y.z](...)`` heading, so only the content below that heading is
replaced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = os.environ.get("GITHUB_REPOSITORY", "CybercentreCanada/howler")
REPO_URL = f"https://github.com/{REPO}"

NOTE_TYPES = (
    "new feature",
    "bugfix",
    "improvement",
    "technical update",
    "infrastructure update",
    "backend improvement",
    "breaking change",
)
COMPONENT_TITLES = {
    "api": "Howler API",
    "ui": "Howler UI",
    "client": "Howler Client",
    "mcp": "Howler MCP",
    "evidence": "Howler Evidence Plugin",
    "sentinel": "Howler Sentinel Plugin",
    "sync": "Howler Sync Plugin",
}

DELIMITER = "---"
HEADING = re.compile(r"^#{2,} \[?\d+\.\d+\.\d+[^\]]*\]?")
BULLET = re.compile(
    r"^- \*\*[^*\n]{2,80}\*\* _\((?:"
    + "|".join(map(re.escape, NOTE_TYPES))
    + r")\)_: \S"
)
URL = re.compile(r"https?://[^\s)\]>]+")
CODE_SPAN = re.compile(r"`[^`\n]*`")
HTML = re.compile(r"<[A-Za-z/!]")
MENTION = re.compile(r"(?<![\w@/.])@[A-Za-z0-9]")
SHA = re.compile(r"/commit/([0-9a-f]{40})")
ISSUE = re.compile(r"/issues/(\d+)")

MAX_BULLET_LENGTH = 700
COMMIT_CONTEXT_BYTES = 200_000
COMMIT_PATCH_LINES = 150
PATCH_EXCLUDES = (
    ":(exclude)*.lock",
    ":(exclude)*pnpm-lock.yaml",
    ":(exclude)*.tgz",
    ":(exclude)*.svg",
)


class NotesError(Exception):
    """A pull request or generated notes file cannot be used."""


@dataclass
class Body:
    """A Release Please pull request body split around its release notes."""

    head: str
    heading: str
    notes: str
    tail: str


def split_body(body: str) -> Body:
    """Split a Release Please pull request body into header, notes and footer."""
    lines = body.strip().replace("\r\n", "\n").split("\n")
    if lines.count(DELIMITER) < 2:
        raise NotesError("pull request body is not in the Release Please format")

    first = lines.index(DELIMITER)
    last = len(lines) - 1 - lines[::-1].index(DELIMITER)
    content = "\n".join(lines[first + 1 : last]).strip()
    if "<details>" in content:
        raise NotesError(
            "grouped (multi-component) release pull requests are not supported"
        )

    heading, _, notes = content.partition("\n")
    if not HEADING.match(heading):
        raise NotesError("release notes do not start with a version heading")

    return Body(
        head="\n".join(lines[: first + 1]),
        heading=heading.strip(),
        notes=notes.strip(),
        tail="\n".join(lines[last:]),
    )


def is_rewritten(notes: str) -> bool:
    """Return whether the notes no longer contain Release Please's sections."""
    return not any(line.startswith("### ") for line in notes.splitlines())


def git(repo_root: Path, *args: str) -> str:
    """Run a git command and return its output, or an empty string on failure."""
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.stdout if result.returncode == 0 else ""


def commit_context(shas: list[str], repo_root: Path, package_path: str) -> str:
    """Describe each commit with its message and its changes inside the package."""
    chunks: list[str] = []
    used = 0
    for sha in shas:
        message = git(repo_root, "show", "-s", "--format=commit %H%n%B", sha).strip()
        if not message:
            chunks.append(f"commit {sha}\n(commit not available)\n")
            continue

        stat = git(
            repo_root, "show", "--format=", "--stat=140", sha, "--", package_path
        ).rstrip()
        chunk = f"{message}\n\nFiles changed in {package_path}:\n{stat}\n"
        if used < COMMIT_CONTEXT_BYTES:
            patch = git(
                repo_root,
                "show",
                "--format=",
                "-p",
                "--no-color",
                "--no-ext-diff",
                "-U2",
                sha,
                "--",
                package_path,
                *PATCH_EXCLUDES,
            ).splitlines()
            kept = "\n".join(patch[:COMMIT_PATCH_LINES])
            omitted = len(patch) - COMMIT_PATCH_LINES
            note = f"\n[{omitted} more diff lines omitted]" if omitted > 0 else ""
            chunk += f"\nPatch:\n{kept}{note}\n"
        used += len(chunk)
        chunks.append(chunk)
    return "\n\n=====\n\n".join(chunks)


def style_examples(component: str, releases_file: Path) -> str:
    """Return recent archived release notes to use as style examples."""
    sections = re.split(r"^(?=## )", releases_file.read_text(), flags=re.MULTILINE)[1:]
    title = COMPONENT_TITLES.get(component, "")
    own = [s.strip() for s in sections if title and s.startswith(f"## {title} ")]
    return "\n\n".join((own or [s.strip() for s in sections])[:3])


def prepare(args: argparse.Namespace) -> int:
    """Write the model's input files. Exit status 3 means there is nothing to do."""
    out = Path(args.out_dir)
    try:
        body = split_body(Path(args.body).read_text())
        if is_rewritten(body.notes):
            raise NotesError("the notes have already been rewritten")
    except NotesError as error:
        print(f"skip: {error}")
        return 3

    shas = list(dict.fromkeys(SHA.findall(body.notes)))
    prs = sorted(set(ISSUE.findall(body.notes)), key=int)
    entries = sum(1 for line in body.notes.splitlines() if line.startswith("* "))
    breaking = "BREAKING CHANGES" in body.notes

    (out / "out").mkdir(parents=True, exist_ok=True)
    (out / "source.md").write_text(f"{body.heading}\n\n{body.notes}\n")
    (out / "commits.md").write_text(
        commit_context(shas, Path(args.repo_root), args.path)
    )
    (out / "examples.md").write_text(
        style_examples(args.component, Path(args.repo_root) / "docs" / "RELEASES.md")
    )
    digest = hashlib.sha256(f"{body.heading}\n{body.notes}".encode()).hexdigest()[:20]
    (out / "state.json").write_text(
        json.dumps(
            {
                "heading": body.heading,
                "prs": prs,
                "entries": entries,
                "breaking": breaking,
                "hash": digest,
            }
        )
    )
    print(f"hash={digest}")
    return 0


def check_notes(
    text: str, prs: list[str], entries: int, breaking: bool = False
) -> list[str]:
    """Return the problems found in generated notes, or an empty list."""
    problems: list[str] = []
    bullets = [line for line in text.splitlines() if line.strip()]
    if not bullets:
        return ["the notes are empty"]
    if len(bullets) > max(2 * entries, 3):
        problems.append(f"{len(bullets)} bullets for {entries} source entries")

    if breaking and "_(breaking change)_" not in text:
        problems.append(
            "the source has breaking changes but no 'breaking change' bullet"
        )

    allowed = {f"{REPO_URL}/pull/{pr}" for pr in prs}
    for number, line in enumerate(bullets, 1):
        if not BULLET.match(line):
            problems.append(
                f"line {number} is not a '- **Title** _(type)_: text' bullet"
            )
            continue
        if len(line) > MAX_BULLET_LENGTH:
            problems.append(
                f"line {number} is longer than {MAX_BULLET_LENGTH} characters"
            )
        prose = CODE_SPAN.sub("", line)
        if HTML.search(prose) or "![" in line:
            problems.append(f"line {number} contains HTML or an image")
        if MENTION.search(prose):
            problems.append(f"line {number} contains an @mention")
        for url in URL.findall(line):
            if url not in allowed:
                problems.append(
                    f"line {number} links to {url}, which is not a release PR"
                )
    return problems


def validate(args: argparse.Namespace) -> int:
    """Check the generated notes and write the normalized bullets."""
    out = Path(args.out_dir)
    state = json.loads((out / "state.json").read_text())
    path = out / "out" / "notes.md"
    if not path.is_file():
        print(f"error: the model did not write {path}")
        return 1

    lines = path.read_text().strip().splitlines()
    if len(lines) > 1 and lines[0].startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    text = "\n".join(line.rstrip() for line in lines if line.strip())

    problems = check_notes(text, state["prs"], state["entries"], state["breaking"])
    for problem in problems:
        print(f"error: {problem}")
    if problems:
        return 1

    (out / "out" / "validated.md").write_text(text + "\n")
    return 0


def replace_changelog_section(changelog: str, heading: str, bullets: str) -> str:
    """Replace the content of the changelog section that starts with ``heading``."""
    lines = changelog.split("\n")
    if heading not in lines:
        raise NotesError(f"the changelog has no section {heading!r}")

    start = lines.index(heading)
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )
    rest = "\n".join(lines[end:])
    section = f"{heading}\n\n{bullets}\n"
    return (
        "\n".join(lines[:start])
        + ("\n" if start else "")
        + section
        + (f"\n{rest}" if rest else "")
    )


def render(args: argparse.Namespace) -> int:
    """Write the new pull request body and, if given, the new changelog."""
    out = Path(args.out_dir)
    bullets = (out / "out" / "validated.md").read_text().strip()
    body = split_body(Path(args.body).read_text())

    new_body = f"{body.head}\n\n\n{body.heading}\n\n{bullets}\n\n{body.tail}\n"
    (out / "body.new.md").write_text(new_body)
    if args.changelog:
        new_changelog = replace_changelog_section(
            Path(args.changelog).read_text(), body.heading, bullets
        )
        (out / "changelog.new.md").write_text(new_changelog)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the requested subcommand."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--body", required=True)
    prepare_parser.add_argument("--out-dir", required=True)
    prepare_parser.add_argument("--component", required=True)
    prepare_parser.add_argument("--path", required=True)
    prepare_parser.add_argument("--repo-root", default=".")
    prepare_parser.set_defaults(run=prepare)

    validate_parser = commands.add_parser("validate")
    validate_parser.add_argument("--out-dir", required=True)
    validate_parser.set_defaults(run=validate)

    render_parser = commands.add_parser("render")
    render_parser.add_argument("--body", required=True)
    render_parser.add_argument("--out-dir", required=True)
    render_parser.add_argument("--changelog")
    render_parser.set_defaults(run=render)

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except NotesError as error:
        print(f"error: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
