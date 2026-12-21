"""Tests for the Release Please note rewriting helpers."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from release_notes import (
    NotesError,
    check_notes,
    is_rewritten,
    main,
    replace_changelog_section,
    split_body,
    style_examples,
)

BODY = """:robot: I have created a release *beep* *boop*
---


## [1.2.0](https://github.com/CybercentreCanada/howler/compare/api-v1.1.0...api-v1.2.0) (2026-12-17)


### Features

* **api:** add a thing ([#12](https://github.com/CybercentreCanada/howler/issues/12)) ([aaaaaaa](https://github.com/CybercentreCanada/howler/commit/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa))

### Bug Fixes

* **api:** fix a thing ([bbbbbbb](https://github.com/CybercentreCanada/howler/commit/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb))

---
This PR was generated with [Release Please](https://github.com/googleapis/release-please). See [documentation](https://github.com/googleapis/release-please#release-please).
"""

CHANGELOG = """# Changelog

## [1.2.0](https://github.com/CybercentreCanada/howler/compare/api-v1.1.0...api-v1.2.0) (2026-12-17)


### Features

* **api:** add a thing

## [1.1.0](https://github.com/CybercentreCanada/howler/compare/api-v1.0.0...api-v1.1.0) (2026-11-01)

### Features

* older

## Changelog

Baseline note.
"""

GOOD = (
    "- **Add Thing** _(new feature)_: Added a thing"
    " ([#12](https://github.com/CybercentreCanada/howler/pull/12)).\n"
    "- **Fix Thing** _(bugfix)_: Fixed a thing."
)


class TestSplitBody(unittest.TestCase):
    """Splitting Release Please pull request bodies."""

    def test_splits_header_heading_notes_and_footer(self: TestSplitBody) -> None:
        """Keep everything outside the notes untouched."""
        body = split_body(BODY)
        self.assertEqual(
            body.head, ":robot: I have created a release *beep* *boop*\n---"
        )
        self.assertTrue(body.heading.startswith("## [1.2.0]("))
        self.assertTrue(body.notes.startswith("### Features"))
        self.assertTrue(body.tail.startswith("---\nThis PR was generated"))

    def test_rejects_grouped_and_foreign_bodies(self: TestSplitBody) -> None:
        """Refuse bodies this workflow does not understand."""
        with self.assertRaises(NotesError):
            split_body("Just a description")
        with self.assertRaises(NotesError):
            split_body(BODY.replace("## [1.2.0]", "<details>\n## [1.2.0]"))
        with self.assertRaises(NotesError):
            split_body(BODY.replace("## [1.2.0]", "Some intro\n## [1.2.0]"))

    def test_detects_rewritten_notes(self: TestSplitBody) -> None:
        """Rewritten notes have no Release Please sections."""
        self.assertFalse(is_rewritten(split_body(BODY).notes))
        self.assertTrue(is_rewritten(GOOD))


class TestCheckNotes(unittest.TestCase):
    """Validation of generated notes."""

    def test_accepts_well_formed_notes(self: TestCheckNotes) -> None:
        """Accept bullets that follow the old style."""
        self.assertEqual(check_notes(GOOD, ["12"], 2), [])

    def test_rejects_malformed_lines(self: TestCheckNotes) -> None:
        """Reject anything that is not a styled one-line bullet."""
        for text in (
            "Some prose",
            "- no bold title _(bugfix)_: text",
            "- **Title** _(chore)_: text",
            "### Features\n" + GOOD,
        ):
            self.assertTrue(check_notes(text, [], 2), text)

    def test_rejects_unexpected_links_and_markup(self: TestCheckNotes) -> None:
        """Only links to the release's own pull requests are allowed."""
        base = "- **Title** _(bugfix)_: Fixed {}."
        for text in (
            "[x](https://evil.example/a)",
            "[#13](https://github.com/CybercentreCanada/howler/pull/13)",
            "<img src=x>",
            "![x](https://github.com/CybercentreCanada/howler/pull/12)",
            "thanks @someone",
        ):
            self.assertTrue(check_notes(base.format(text), ["12"], 1), text)

    def test_allows_code_that_looks_like_markup(self: TestCheckNotes) -> None:
        """Inline code may mention generics and decorators."""
        text = "- **Title** _(bugfix)_: Fixed `list<int>` and `@add_etag()`."
        self.assertEqual(check_notes(text, [], 1), [])

    def test_requires_breaking_change_bullet_when_source_has_one(
        self: TestCheckNotes,
    ) -> None:
        """Do not let a breaking change disappear from the notes."""
        self.assertTrue(check_notes(GOOD, ["12"], 2, breaking=True))
        text = GOOD + "\n- **Big Change** _(breaking change)_: Changed a thing."
        self.assertEqual(check_notes(text, ["12"], 2, breaking=True), [])

    def test_rejects_empty_and_runaway_output(self: TestCheckNotes) -> None:
        """Reject empty output and far more bullets than source entries."""
        self.assertTrue(check_notes("", [], 1))
        many = "\n".join(f"- **Title {i}** _(bugfix)_: Fixed." for i in range(20))
        self.assertTrue(check_notes(many, [], 2))


class TestChangelog(unittest.TestCase):
    """Replacing a changelog section."""

    def test_replaces_only_the_matching_section(self: TestChangelog) -> None:
        """Leave older sections and the baseline footer alone."""
        heading = CHANGELOG.splitlines()[2]
        result = replace_changelog_section(CHANGELOG, heading, GOOD)
        self.assertIn(f"{heading}\n\n{GOOD}\n\n## [1.1.0]", result)
        self.assertIn("* older", result)
        self.assertTrue(result.endswith("Baseline note.\n"))
        self.assertNotIn("* **api:** add a thing", result)

    def test_fails_when_the_section_is_missing(self: TestChangelog) -> None:
        """Do not guess when the release PR did not update the changelog."""
        with self.assertRaises(NotesError):
            replace_changelog_section(CHANGELOG, "## [9.9.9](x) (2026-01-01)", GOOD)


class TestExamples(unittest.TestCase):
    """Style examples from the release archive."""

    def test_prefers_the_components_own_notes(self: TestExamples) -> None:
        """Pick archived notes for the same component first."""
        with TemporaryDirectory() as tmp:
            archive = Path(tmp) / "RELEASES.md"
            archive.write_text(
                "# Archive\n\n## Howler UI `v1.0.0`\n\n- ui\n\n## Howler API `v1.0.0`\n\n- api\n"
            )
            self.assertEqual(
                style_examples("api", archive), "## Howler API `v1.0.0`\n\n- api"
            )
            self.assertIn("ui", style_examples("unknown", archive))


class TestEndToEnd(unittest.TestCase):
    """The prepare, validate and render steps together."""

    def test_pipeline(self: TestEndToEnd) -> None:
        """Round trip a body through the three steps."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "RELEASES.md").write_text(
                "# A\n\n## Howler API `v1.0.0`\n\n- x\n"
            )
            (root / "body.md").write_text(BODY)
            (root / "CHANGELOG.md").write_text(CHANGELOG)
            work = root / "work"
            work.mkdir()

            common = ["--out-dir", str(work)]
            self.assertEqual(
                main(
                    ["prepare", "--body", str(root / "body.md"), "--component", "api"]
                    + ["--path", "api", "--repo-root", str(root)]
                    + common
                ),
                0,
            )
            state = json.loads((work / "state.json").read_text())
            self.assertEqual(state["prs"], ["12"])
            self.assertEqual(state["entries"], 2)

            self.assertEqual(main(["validate", *common]), 1)
            (work / "out" / "notes.md").write_text(f"```markdown\n{GOOD}\n```\n")
            self.assertEqual(main(["validate", *common]), 0)

            self.assertEqual(
                main(
                    ["render", "--body", str(root / "body.md")]
                    + ["--changelog", str(root / "CHANGELOG.md")]
                    + common
                ),
                0,
            )
            body = (work / "body.new.md").read_text()
            self.assertIn("## [1.2.0](", body)
            self.assertIn("- **Add Thing**", body)
            self.assertNotIn("### Features", body)
            self.assertTrue(body.startswith(":robot: I have created a release"))
            self.assertTrue(body.rstrip().endswith("#release-please)."))
            self.assertEqual(split_body(body).notes, GOOD)
            self.assertIn("- **Fix Thing**", (work / "changelog.new.md").read_text())

            (root / "body.md").write_text(body)
            self.assertEqual(
                main(
                    ["prepare", "--body", str(root / "body.md"), "--component", "api"]
                    + ["--path", "api", "--repo-root", str(root)]
                    + common
                ),
                3,
            )


if __name__ == "__main__":
    unittest.main()
