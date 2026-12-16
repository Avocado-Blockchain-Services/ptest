# Context pack — ptest optimize (spec O1-O17)

Worktree: /home/ingmar/worktrees/ptest/cc-optimize/ptest (branch feature/optimize, off local main 0ba5e70)
.pipeline/ is partly TRACKED: never stage it. `git add` files by name only; never `git add -A` / `.`.

## Spec (source of truth)
- docs/specs/2026-12-14-ptest-optimize.md — read O1-O17 in full. Acceptance O17 items name the owning clause.
- Do NOT bump the version (no pyproject/contracts PTEST_VERSION/uv.lock/golden-version edits). Changelog heading is
  `## Unreleased` (test_writing_tests_guidance.py accepts `## (Unreleased|x.y.z)` as lines[2]).
- Follow the secure-by-spec skill (abuse cases O14, negative contracts O15 as tests). After source changes:
  `graphify update .` in your worktree.

## Runner and test commands (ptest repo: root has .ptest.toml)
- runner: ptest. Read docs/ptest-agent.md before touching tests. Never pytest directly.
- after each edit, from the worktree root: `ptest`   (bare; runs the tests the change reaches)
- one file / folder: `ptest tests/ng/test_optimize_worklist.py`
- NEVER `ptest --full` in a task. The ONE integrated gate, Verify phase only, once at the end: `ptest --full`.
- never add --workers/--timeout/--queue-timeout; never pipe ptest output; follow the final `ptest: next:` line.
- coverage command / gate / install command: none (ptest owns setup). localOnlyPaths: []. No DB migrations.
- Do not touch `.ptest.toml`: new `tests/ng/test_optimize_*.py` files need no `groups` entry (as test_remote_*.py).
- Never run `ptest update` / `ptest init` here.

## Precedent to imitate
- src/ptest/next_action.py + tests/ng/test_next_action.py: small pure module, frozen dataclasses,
  `from . import contracts as C`, decisions as `C.NextAction` rendered by `next_action.render_line`,
  reason bound `C.NEXT_REASON_MAX_CHARS` (79) via `_cut`; table-driven tests whose oracle is a spec clause.
- Strictly read-only store reader: `history.read_baseline_file_weights` (history.py ~L1547, `_open_store_read_only`).
- Private state dir: `history._history_directory(domain, checkout, create=...)` (~L299) ->
  `<state domain>/checkouts/<checkout id>/`; session dir is its `optimize/` child (mode 0700,
  `files.ensure_private_dir`, `files.publish_atomic`, bounded `files.read_regular`).

## Files this feature touches (owner task)
New modules (src/ptest/):
- archive.py              T1  ARCHIVE_DIR="tests_archive", is_archive_path(rel), strict bounded ARCHIVE.md reader (1 MiB,
                              closed reasons, traversal-safe paths), consistency check (rows<->files, failed ids),
                              ignore_control(project_root) -> ("--ignore=<root>/tests_archive",) only if ARCHIVE.md exists.
- optimize_worklist.py    T2  pure O6 worklist (groups, 2 s floor, 0.5 s reducible, 80% prefix, 40 cap, clusters, markdown).
- optimize_coverage.py    T3  pure: reduce pytest-cov json (64 MiB raw / 8 MiB reduced) -> file->line ranges;
                              compare before/after -> lost lines; map lost lines to archived tests (O9.6).
- optimize_session.py     T4  session.json + sibling files, phases before->prune->speed->after->finished, budgets
                              (O2.3), deadlines, yardstick digest (O9.4), failed.json (cap 10 000), scoped timings,
                              last.json, mark.json persistence; bounded strict parse -> report on corruption.
- optimize_advice.py      T4  O12 constants + pure decide(R, S, mark) -> (line|None, new_mark); count = fewest tests holding S/2.
- optimize.py             T4  pure status + next decision (C.NextAction) from plain values (phase, clock, counts,
                              archive-check result, comparison result); does NOT import T1-T3; no I/O beyond what it is given.
Edits:
- history.py              T2  add ONLY read_baseline_test_timings(domain, checkout) -> tuple[TestTiming,...]|None and
                              the TestTiming dataclass (in history.py, not contracts.py).
- selection_store.py      T2  add ONLY a strictly read-only per-node-id dependency reader (latest run; functions,
                              modules, data, opaque). No schema change.
- source.py, selection.py, source_index.py, selection_planner.py, selection_ingest.py   T1  use archive.is_archive_path
                              (O10.3: never an input, rename into archive selects nothing, never indexed/dependency/selected,
                              never matches full_triggers; config naming tests_archive explicitly wins).
- resources/recipes/optimize.md (new), checklist.py (_RECIPE_FILES), help.py, docs/changelog.md (## Unreleased),
  docs/ptest-agent.md + src/ptest/resources/repository-agent-guide.md (byte-identical; exactly ONE new line, O13.1),
  agent_rules.py (_PREVIOUS_GUIDE_SHA256S: add sha256 of the CURRENT guide bytes, as 844375b did),
  and the tests that pin those (test_help.py, test_checklist.py, test_agent_rules.py, golden hashes in
  test_agent_assessment_contract.py only if they move)   T5
- cli.py, adapters/pytest.py, operations.py, monorepo.py   T6  `optimize` in _INSPECTION (~L38), parse branch beside
                              guide (~L842), `_run_optimize` beside _run_release (~L2834), ./optimize disambiguation as
                              release (~L610), O12 line near the post-run notices (~L3741, best effort, -q silences);
                              adapter: cov json token next to requested_coverage (~L484) only for a coverage full run in
                              phase before/after, and archive.ignore_control after reject_unowned_controls; post-run hooks:
                              reduce cov.json into the session, append failed ids, store scoped per-test timings.
                              If a contracts.py field is unavoidable, T6 alone edits contracts.py.
New tests (tests/ng/): test_archive.py (T1), test_optimize_worklist.py + reader tests (T2),
test_optimize_coverage.py (T3), test_optimize_session.py + test_optimize_advice.py + test_optimize_decision.py (T4),
test_optimize_cli.py (T6: O17.1-4, 6-10 e2e, O15.2 store snapshots, O15.3 unchanged-output, O14.4 hostile-input table).

## Must not change
doctor TIMING-001; `next_action.decide_next`; config schema (no new key); history._reconcile_full_inventory;
coverage_proof / compatibility record / doctor_fix._has_cov / executability._has_cov behaviour.
