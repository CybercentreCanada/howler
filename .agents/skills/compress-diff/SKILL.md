---
name: compress-diff
description: Compress a branch or PR diff to reduce hand-authored churn and added lines while preserving behavior. Use when a change or test diff feels bloated, before opening or updating a PR, or when asked to shrink, tighten, or split a branch diff using scripts/diff_summary.py.
---

# Compress PR Diff

Reduce a change's top-level line count—primarily `totals.hand_authored_churn` and secondarily `totals.added` from `scripts/diff_summary.py`—without changing shipped behavior or breaking repository invariants. Keep all edits uncommitted in the working tree; leave staging, commits, and history unchanged.

## 1. Resolve Base Ref and Capture Baseline

Determine the comparison ref `<base>` in order:

1. An explicit `--base <ref>` or target branch given by the user.
2. Otherwise, the associated open PR's base branch via `gh pr view --json baseRefName -q .baseRefName` (if `gh` succeeds). Verify that `<base>` resolves locally (`git rev-parse --verify --quiet "<base>^{commit}"`), falling back to `origin/<base>` when only the remote tracking ref exists.
3. Otherwise, omit `--base` so `scripts/diff_summary.py` uses its `main` / `origin/main` default.

Capture the baseline report with `scripts/diff_summary.py`:

```bash
python3 scripts/diff_summary.py --json -v [--base <resolved-ref>]
```

Record baseline `totals.hand_authored_churn`, `totals.added`, `totals.churn`, `totals.test_to_core_code_ratio`, and per-group / per-package metrics. Rank `files` by `churn` descending (and `added` on ties), prioritizing `Tests` and `Code`, then `Configs` and `Non-Code`.

If `totals.lockfile_and_generated_churn > 0`, note which lockfiles or `ui/src/models/entities/generated/` files changed so unexpected churn can be flagged—edit only hand-authored sources, never lockfiles or generated code by hand.

**Done when**: baseline metrics are recorded and every non-zero churn file is ranked for inspection.

## 2. Compress In-Place (Auto-Apply Safe Reductions)

Work through the ranked hotspots from Step 1 until no behavior-preserving reductions remain (or a user-specified line budget is reached). Auto-apply strictly behavior-preserving reductions; queue anything that drops distinct coverage or alters product behavior for user confirmation in Step 4.

### Tests (highest priority when `Tests` churn or `test_to_core_code_ratio` is high)

- **Delete integration-covered unit tests**: When an integration test in the branch or repo exercises the exact same usage and assertions as a newly added unit test, remove the redundant unit test. Keep unit tests that cover distinct error paths, edge cases, or branches not exercised by the integration test.
- **Parameterize repetitive cases**: Collapse copy-pasted test functions/blocks into `@pytest.mark.parametrize` or Vitest `it.each` / `test.each` tables.
- **Deduplicate setup and mocks**: Replace repeated inline payloads, setup, or mocks with concise local helpers or existing repo test factories/fixtures—only when doing so strictly reduces net lines.
- **Trim dead test weight**: Remove unused imports, redundant helper wrappers, and duplicate assertions hitting the exact same path.

### Code (reuse, tighten, trim)

- **Reuse existing codebase code**: Before keeping a new helper, hook, validator, or component, search the surrounding package and shared utilities/services for existing implementations you can call or extend cleanly.
- **Simplify verbose implementations**: Inline single-use micro-abstractions that add boilerplate, collapse duplicated branches, and remove dead variables, unused imports, or speculative defensive code.
- **Revert incidental churn**: Undo unrequested formatting changes, unrelated cleanups, or touched lines outside the change's actual purpose (`git diff <compare_sha> -- <path>`).

### Configs and Non-Code

- Trim redundant comments, verbose fixture blobs, or unrequested doc/config edits. Leave lockfiles and generated files untouched and flag unexpected churn in the final report.

### Guardrails (always enforce)

- Follow `AGENTS.md` architecture and High-Risk Invariants: keep Flask routes thin and delegated to services, preserve `@add_etag()`, keep `SocketProvider.addListener` unique keys, preserve Pydantic `optional()` metadata, and preserve UI API module hierarchy. Never collapse structural boundaries solely to save lines.
- Queue rather than auto-apply any deletion of distinct edge/error-case tests or reduction of user-facing behavior.

**Done when**: every hotspot in the ranked list has been inspected and all safe, behavior-preserving reductions are applied in the working tree.

## 3. Validate Touched Sections

Run only focused formatting, lint/typecheck, and targeted tests for the specific packages and files modified in Step 2 (consult `AGENTS.md` for each package's exact commands; avoid broad full-suite runs).

- Fix or revert any compression edit that causes a lint, type, or test failure, re-verifying the touched section afterward.
- If an existing integration test cannot run locally (for example, missing Docker services), inspect the coverage equivalence carefully and report the environment-blocked check transparently.

**Done when**: focused checks pass on every modified section (or any blocked check is verified and noted).

## 4. Re-Measure and Report

Re-run `scripts/diff_summary.py` with the exact same `--base` flag used in Step 1:

```bash
python3 scripts/diff_summary.py --json -v [--base <resolved-ref>]
```

Present a concise four-part summary:

1. **Before / After Metrics**: Table comparing baseline vs. current `hand_authored_churn`, `totals.added`, `totals.churn`, `test_to_core_code_ratio`, and changed `Code` / `Tests` / `Configs` / `Non-Code` churn (plus any flagged lockfile/generated-code churn).
2. **Applied Reductions**: Per-file list of auto-applied compressions, technique used, and lines saved, plus focused validation results.
3. **Confirmation-Needed Cuts** _(if any)_: Riskier reductions (such as dropping distinct edge-case tests or trimming secondary features) with estimated line savings, awaiting explicit approval.
4. **Suggested Follow-Up PR Splits** _(if large orthogonal chunks remain)_: Independent packages, refactors, docs, or features identified in the remaining diff that can be extracted cleanly into prerequisite or follow-up PRs, with their approximate churn.
