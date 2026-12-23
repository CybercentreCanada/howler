"""Collect per-phase pytest timings and branch-level test redundancy metrics."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import coverage
import pytest

_ENV_METRICS_PATH = "HWL_TEST_METRICS_PATH"
_RUN_SUFFIX = "|run"
_PHASE_ORDER = ("setup", "call", "teardown")

CoverageItem = tuple[str, int, int] | tuple[str, int]


@dataclass
class TestTiming:
    """Timing breakdown for a single pytest node."""

    nodeid: str
    file: str
    setup: float = 0.0
    call: float = 0.0
    teardown: float = 0.0
    outcome: str = "unknown"
    http: bool = False

    @property
    def total(self) -> float:
        """Return total elapsed duration across setup, call, and teardown."""
        return self.setup + self.call + self.teardown

    def to_dict(self) -> dict[str, Any]:
        """Serialize this timing record for JSON output."""
        return {
            "nodeid": self.nodeid,
            "file": self.file,
            "setup": round(self.setup, 6),
            "call": round(self.call, 6),
            "teardown": round(self.teardown, 6),
            "total": round(self.total, 6),
            "outcome": self.outcome,
            "http": self.http,
        }


@dataclass(frozen=True)
class TestRedundancy:
    """In-process coverage redundancy metrics for a single test body."""

    nodeid: str
    duration: float
    covered: int
    unique: int
    redundancy_pct: float
    closest_peer: str
    closest_overlap_pct: float


@dataclass(frozen=True)
class RedundancyReport:
    """Aggregated test redundancy report."""

    unit_label: str
    ranked: list[TestRedundancy]
    zero_unique_count: int
    no_direct_coverage_count: int
    http_count: int
    total_direct_tests: int


class _TimingCollectorPlugin:
    """Pytest plugin recording setup, call, and teardown durations to JSON."""

    def __init__(self, output_path: Path) -> None:
        self._output_path = output_path
        self._timings: dict[str, TestTiming] = {}
        self._http_nodeids: set[str] = set()

    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        """Note which tests call the live API server, identified by their use of the ``host`` fixture."""
        self._http_nodeids.update(item.nodeid for item in items if "host" in getattr(item, "fixturenames", ()))

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Accumulate duration and outcome for each test phase."""
        if report.when not in _PHASE_ORDER:
            return

        record = self._timings.get(report.nodeid)
        if record is None:
            record = TestTiming(
                nodeid=report.nodeid,
                file=report.nodeid.split("::", 1)[0],
                http=report.nodeid in self._http_nodeids,
            )
            self._timings[report.nodeid] = record

        setattr(record, report.when, getattr(record, report.when) + float(report.duration))

        if report.when == "call":
            record.outcome = str(report.outcome)
        elif record.outcome == "unknown" and report.outcome != "passed":
            record.outcome = str(report.outcome)
        elif record.outcome == "unknown" and report.when == "setup":
            record.outcome = str(report.outcome)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        """Write collected timings sorted slowest-first at session end."""
        del session, exitstatus
        ordered = sorted(self._timings.values(), key=lambda item: item.total, reverse=True)
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "tests": [item.to_dict() for item in ordered],
        }
        self._output_path.parent.mkdir(parents=True, exist_ok=True)
        self._output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def pytest_configure(config: pytest.Config) -> None:
    """Register the timing collector plugin when HWL_TEST_METRICS_PATH is set."""
    target = os.environ.get(_ENV_METRICS_PATH, "").strip()
    if not target:
        return
    if not config.pluginmanager.has_plugin("howler_test_metrics_collector"):
        config.pluginmanager.register(_TimingCollectorPlugin(Path(target)), "howler_test_metrics_collector")


def load_timings(timings_path: Path) -> list[TestTiming]:
    """Load test timing records from a JSON file written by the pytest plugin."""
    raw = json.loads(timings_path.read_text(encoding="utf-8"))
    records: list[TestTiming] = []
    for entry in raw.get("tests", []):
        records.append(
            TestTiming(
                nodeid=str(entry["nodeid"]),
                file=str(entry["file"]),
                setup=float(entry.get("setup", 0.0)),
                call=float(entry.get("call", 0.0)),
                teardown=float(entry.get("teardown", 0.0)),
                outcome=str(entry.get("outcome", "unknown")),
                http=bool(entry.get("http", False)),
            )
        )
    return records


def _normalize_file(filename: str, package_root: Path | None) -> str:
    if package_root is None:
        return filename
    try:
        return str(Path(filename).resolve().relative_to(package_root.resolve()))
    except ValueError:
        return filename


def _find_closest_peer(
    nodeid: str,
    own_items: frozenset[CoverageItem],
    all_test_items: dict[str, frozenset[CoverageItem]],
) -> tuple[str, float]:
    best_peer = ""
    best_overlap = 0
    for peer_id, peer_items in all_test_items.items():
        if peer_id == nodeid:
            continue
        overlap = len(own_items & peer_items)
        if overlap > best_overlap:
            best_overlap = overlap
            best_peer = peer_id
    if not best_peer or not own_items:
        return "", 0.0
    return best_peer, (100.0 * best_overlap / len(own_items))


def _collect_run_items(
    data: coverage.CoverageData,
    package_root: Path | None,
    has_arcs: bool,
) -> tuple[dict[str, frozenset[CoverageItem]], Counter[CoverageItem]]:
    test_files: dict[str, set[str]] = defaultdict(set)
    for measured_file in data.measured_files():
        for contexts in data.contexts_by_lineno(measured_file).values():
            for context in contexts:
                if context.endswith(_RUN_SUFFIX):
                    test_files[context[: -len(_RUN_SUFFIX)]].add(measured_file)

    test_items: dict[str, frozenset[CoverageItem]] = {}
    hit_counts: Counter[CoverageItem] = Counter()

    for nodeid, files in test_files.items():
        data.set_query_context(f"{nodeid}{_RUN_SUFFIX}")
        items: set[CoverageItem] = set()
        for measured_file in files:
            rel_file = _normalize_file(measured_file, package_root)
            if has_arcs:
                items.update((rel_file, start, end) for start, end in data.arcs(measured_file) or [])
            else:
                items.update((rel_file, lineno) for lineno in data.lines(measured_file) or [])
        if items:
            frozen = frozenset(items)
            test_items[nodeid] = frozen
            hit_counts.update(frozen)

    return test_items, hit_counts


def analyze_coverage_redundancy(
    coverage_path: Path,
    timings: list[TestTiming],
    package_root: Path | None = None,
    top_n: int = 25,
) -> RedundancyReport:
    """Compute per-test coverage redundancy from dynamic test-function contexts.

    Only ``|run`` contexts are counted so shared fixture setup and teardown do not
    distort uniqueness. Server-side HTTP coverage is stored under the empty context,
    so tests that call the live API server are neither ranked nor offered as peers:
    their per-test coverage only reflects client-side setup and assertions.
    """
    data = coverage.CoverageData(basename=str(coverage_path))
    data.read()

    has_arcs = bool(data.has_arcs())
    unit_label = "arcs" if has_arcs else "lines"
    test_items, hit_counts = _collect_run_items(data, package_root, has_arcs)

    duration_by_nodeid = {record.nodeid: record.total for record in timings}
    all_known_nodeids = set(duration_by_nodeid) | set(test_items)
    no_direct_coverage_count = len(all_known_nodeids - set(test_items))

    http_nodeids = {record.nodeid for record in timings if record.http}
    ranked_items = {nodeid: items for nodeid, items in test_items.items() if nodeid not in http_nodeids}

    candidates: list[tuple[bool, float, float, int, str, int, int]] = []
    zero_unique_count = 0

    for nodeid, items in ranked_items.items():
        covered = len(items)
        unique = sum(1 for item in items if hit_counts[item] == 1)
        is_zero_unique = unique == 0
        if is_zero_unique:
            zero_unique_count += 1
        redundancy_pct = 100.0 * (covered - unique) / covered
        duration = duration_by_nodeid.get(nodeid, 0.0)
        candidates.append((is_zero_unique, redundancy_pct, duration, covered, nodeid, covered, unique))

    # Surface fully shadowed tests first (slowest first), then highest partial redundancy (slowest first).
    candidates.sort(key=lambda row: (row[0], round(row[1], 1), row[2], row[3]), reverse=True)

    ranked: list[TestRedundancy] = []
    for is_zero_unique, redundancy_pct, duration, _, nodeid, covered, unique in candidates[:top_n]:
        del is_zero_unique
        closest_peer, closest_overlap_pct = _find_closest_peer(nodeid, ranked_items[nodeid], ranked_items)
        ranked.append(
            TestRedundancy(
                nodeid=nodeid,
                duration=duration,
                covered=covered,
                unique=unique,
                redundancy_pct=redundancy_pct,
                closest_peer=closest_peer,
                closest_overlap_pct=closest_overlap_pct,
            )
        )

    return RedundancyReport(
        unit_label=unit_label,
        ranked=ranked,
        zero_unique_count=zero_unique_count,
        no_direct_coverage_count=no_direct_coverage_count,
        http_count=len(http_nodeids),
        total_direct_tests=len(test_items),
    )


def _format_seconds(value: float) -> str:
    return f"{value:.2f}s"


def render_metrics_markdown(
    timings: list[TestTiming],
    redundancy: RedundancyReport | None,
    top_n: int = 20,
) -> str:
    """Render test timing breakdowns and redundancy rankings as GitHub Markdown."""
    total_duration = sum(item.total for item in timings)
    total_setup = sum(item.setup for item in timings)
    total_call = sum(item.call for item in timings)
    total_teardown = sum(item.teardown for item in timings)

    unit_timings = [item for item in timings if item.file.startswith("test/unit/")]
    integration_timings = [item for item in timings if item.file.startswith("test/integration/")]
    unit_total = sum(item.total for item in unit_timings)
    integration_total = sum(item.total for item in integration_timings)

    total_summary = (
        f"{_format_seconds(total_duration)} "
        f"({_format_seconds(total_setup)} / {_format_seconds(total_call)} / {_format_seconds(total_teardown)})"
    )
    lines = [
        "# Howler API - Test Timing & Redundancy",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Tests timed | {len(timings)} |",
        f"| Total duration (setup / call / teardown) | {total_summary} |",
        f"| Unit tests (`test/unit/`) | {len(unit_timings)} tests, {_format_seconds(unit_total)} |",
        (
            f"| Integration tests (`test/integration/`) | "
            f"{len(integration_timings)} tests, {_format_seconds(integration_total)} |"
        ),
    ]

    if redundancy is not None:
        lines.extend(
            [
                f"| Tests with direct `|run` coverage ({redundancy.unit_label}) | {redundancy.total_direct_tests} |",
                f"| Tests with 0 unique direct {redundancy.unit_label} | {redundancy.zero_unique_count} |",
                (
                    "| Tests with no direct `|run` coverage (e.g., HTTP server-only) | "
                    f"{redundancy.no_direct_coverage_count} |"
                ),
                f"| Tests excluded from ranking (call the live API server) | {redundancy.http_count} |",
            ]
        )

    lines.extend(
        [
            "",
            f"## Slowest Tests (Top {min(top_n, len(timings))})",
            "",
            "| Test | Setup | Call | Teardown | Total |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for item in sorted(timings, key=lambda rec: rec.total, reverse=True)[:top_n]:
        lines.append(
            f"| `{item.nodeid}` | {_format_seconds(item.setup)} | {_format_seconds(item.call)} "
            f"| {_format_seconds(item.teardown)} | {_format_seconds(item.total)} |"
        )

    file_totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    for item in timings:
        bucket = file_totals[item.file]
        bucket[0] += item.setup
        bucket[1] += item.call
        bucket[2] += item.teardown
        bucket[3] += 1.0

    sorted_files = sorted(file_totals.items(), key=lambda pair: pair[1][0] + pair[1][1] + pair[1][2], reverse=True)
    lines.extend(
        [
            "",
            f"## Slowest Test Files (Top {min(top_n, len(sorted_files))})",
            "",
            "| File | Tests | Setup | Call | Teardown | Total |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for file_path, (setup, call, teardown, count) in sorted_files[:top_n]:
        total = setup + call + teardown
        lines.append(
            f"| `{file_path}` | {int(count)} | {_format_seconds(setup)} | {_format_seconds(call)} "
            f"| {_format_seconds(teardown)} | {_format_seconds(total)} |"
        )

    if redundancy is None:
        lines.extend(
            [
                "",
                "## Highest-Redundancy Tests",
                "",
                "_Coverage database not available; redundancy analysis skipped._",
            ]
        )
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "",
            f"## Highest-Redundancy Tests (Top {len(redundancy.ranked)})",
            "",
            f"Based on in-process pytest `|run` {redundancy.unit_label} "
            "(excluding `|setup`, `|teardown`, and the empty server/import context). "
            "Fully shadowed tests (`0` unique) are listed first, slowest first. "
            "Server-side code hit over HTTP in `.coverage.server` does not carry per-test context, "
            "so tests that call the live API server are excluded from this table.",
            "",
            f"| Test | Duration | Covered ({redundancy.unit_label}) | Unique | Redundancy | Closest Peer |",
            "| :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for entry in redundancy.ranked:
        peer = f"`{entry.closest_peer}` ({entry.closest_overlap_pct:.0f}%)" if entry.closest_peer else "—"
        lines.append(
            f"| `{entry.nodeid}` | {_format_seconds(entry.duration)} | {entry.covered} "
            f"| {entry.unique} | {entry.redundancy_pct:.1f}% | {peer} |"
        )

    return "\n".join(lines) + "\n"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate Markdown report for test timings and coverage redundancy.")
    parser.add_argument("--timings", type=Path, required=True, help="Path to JSON timings file.")
    parser.add_argument("--coverage", type=Path, default=Path(".coverage"), help="Path to coverage.py data file.")
    parser.add_argument("--output", type=Path, default=Path("test-metrics.md"), help="Output Markdown path.")
    parser.add_argument("--top-n", type=int, default=20, help="Rows to show per table.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point to build the test timing and redundancy Markdown report."""
    args = _parse_args(argv)
    if not args.timings.is_file():
        sys.stderr.write(f"Timings file not found: {args.timings}\n")
        return 1

    timings = load_timings(args.timings)
    redundancy: RedundancyReport | None = None
    if args.coverage.is_file():
        try:
            redundancy = analyze_coverage_redundancy(
                coverage_path=args.coverage,
                timings=timings,
                package_root=Path.cwd(),
                top_n=args.top_n,
            )
        except coverage.CoverageException as error:
            sys.stderr.write(f"Warning: could not analyze coverage redundancy from {args.coverage}: {error}\n")

    markdown = render_metrics_markdown(timings, redundancy, top_n=args.top_n)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(markdown, encoding="utf-8")
    sys.stdout.write(f"Wrote test metrics report to {args.output}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
