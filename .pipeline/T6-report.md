# T6 report: ptest optimize integration

Branch feature/optimize-T6, worktree /home/ingmar/worktrees/ptest/cc-optimize/ptest-T6, base 233c811, head c048ccd. Touched files are all in the owned set: cli.py, operations.py, optimize_cmd.py, optimize_run.py, tests/ng/test_optimize_cli.py, tests/ng/test_optimize_run.py. adapters/pytest.py was not touched (T3 owns it).

## Acceptance, per bullet
- cli.py parse, refusals, dispatch, `--abort` without session, no slot or lease: MET. cli.py `_parse_optimize`, `_INSPECTION`; tests `test_o2_*`, `test_r1`, `test_r2_*`, `test_r10_*`, `test_n2_abort_without_session`.
- Status calls, phases, `--done` checks, yardstick, restore round, after-run cap, finish mark, abort: MET. `test_before_*`, `test_done_prune_*`, `test_speed_*`, `test_a3_yardstick_and_measured_file_changes`, `test_after_lost_line_*`, `test_after_runs_exhausted_f4`, `test_o17_10_abort_in_every_phase_keeps_the_repository`.
- Generated controls only on a coverage full run in before/after: MET. `test_o17_4_report_token_only_on_full_cov_runs_of_before_and_after` reads the argv the adapter builds (spy on the registered adapter) in a real run sequence: token on before and after, absent without a session, on a scoped run, on a full run in prune, on a full run without `--cov`, and after the session. `test_o5_4_proofs_do_not_see_the_session` pins coverage_proof, repr(RunnerConfig) and doctor_fix plan change_count equal with a session. `test_o5_5_declared_json_report_is_read_in_place_and_kept` covers the declared-path case. A red before run keeps the phase and counts (`test_red_before_run_counts_and_keeps_the_phase`).
- Post-run hooks (lines, failed ids, timings): MET. test_optimize_run.py (`test_o5_6_*`, `test_o7_3_*` both the evidence path and the selection-sink fallback, `test_o8_4_*`, `test_o9_9_*`, `test_d13_*`). Mutation check: with `finish` stubbed to a no-op 13 of 34 then-present tests fail.
- O12 advice line: MET. `test_o12_*` (silent rows, once, -q), `test_o17_11_advice_line_is_wired_into_a_real_full_run` (through the real `operations.execute`, next: stays continue).
- O17.1-4, 6-10: MET. O17.3 now pins all four transitions: `test_o17_3_kill_before_save_*` (before->prune, prune->speed, speed->after, finish) plus damaged and oversized `session.json`.
- O15.2 snapshots: MET. `_audited` wraps every `ptest optimize` call of both real-pytest journeys; the journey asserts the snapshot holds `history.sqlite3` and `last-green/` so it is not vacuous (no selection store exists in that fixture because selection is off in it).
- O15.3: MET. `test_o15_3_without_session_or_archive_a_run_is_unchanged` compares stderr (scrubbed of ids, times, paths), exit code and `--result-json` with a run whose `optimize_run.begin` is patched out, on a second identical project.
- O14.4 hostile table: MET for cov.json (`test_o5_3_missing_or_bad_report_*`), session files, worklist, ARCHIVE.md (`test_o14_4_*`).
- Journeys: MET. `test_o17_journey_duplicate_archived_clean_finish`, `test_o17_journey_lost_line_names_the_test_and_restore_finishes`, `test_o17_9_archive_moves_and_deletion_run_no_full_suite` (real pytest-cov).

## Seams and differences from the frozen text
- `optimize_run.finish(ctx, result, evidence)`: `execute` passes None; evidence arrives through `optimize_run.note_evidence(native_evidence, failure_sink)` called in `_execute`. A refused report or non-advanced run falls back to the ingest sink's failed node ids (operations.py `_failure_evidence` uses the same sink).
- `ctx.skipped` is set by `execute` from `facts.note` in ("already verified", "joined the running full run").
- `optimize` is exempt from the startup update check, so a status call touches no state outside its session directory.
- A green real full run whose baseline was not published stores nothing and sets `no-line-data` (the before step needs the baseline head).
- `config-uncommitted` from config resolution is `tell-user`; other config problems are `fix-command` with the usual line.
- The raw report of a run that raised inside `_execute` is not removed until the next `--start`, `--abort` or finish sweep.

## Verified (cwd = task worktree)
- `ptest tests/ng/test_optimize_cli.py tests/ng/test_optimize_run.py` -> `passed · 120 tests` exit 0 (then one test added to test_optimize_run.py).
- `ptest --base feature/optimize` on the committed tip c048ccd -> `ptest: passed · 514 tests · deferred 7905 · 58.2s`, `next: continue`, exit 0. An earlier wide run after the cli/operations edits: `passed · 2207 tests`, exit 0.
- `uvx ruff check --select F` on the four new/edited files: clean.
- `ptest --full`: NOT RUN (forbidden for tasks).

## Not verified, deferred, discovered
- NOT VERIFIED: a real two-child monorepo run of the root gate with a session in one child (only `--start`, status and abort per child are tested). A kill between "lines stored" and "phase = prune" is covered by injected failures, not a real kill.
- DEFERRED: O17.13 real smoke sessions (release step).
- Discovered, not fixed: this environment's installed ptest is 0.8.1 and prints `update available: 0.9.1` on every run (told, never run). `history.read_baseline_*` readers are patched in the in-process phase tests; the real writers are exercised only by the two journeys.

Confidence: medium-high. Two real pytest-cov sessions pass end to end and every frozen table row has a test; the monorepo gate and a true process kill are the untested parts.

## Fix round 1

- HIGH (O9.5 in a child): `_changed_between` now runs `git diff --relative --name-only -z`, so paths are relative to the project root and match the `before.lines.json` keys (src/optimize_cmd.py:130). New test `test_a3_measured_file_change_in_a_monorepo_child` (monorepo child `api`, sibling `web` changed first, then `api/src/a.py`) expects `tell-user: optimize: before and after are not comparable`; with the `--relative` flag removed it fails (mutation run: 1 failed, 93 passed), restored it passes.
- MEDIUM (O14.4): the session-file table is now parametrized over the phase that reads each file: before/before.lines.json, prune/worklist.md, prune/failed.json (--done prune), speed/timings.json, speed/archived-deps.json (--done speed, after an archive commit), after/before.lines.json, after/after.lines.json, after/archived-deps.json (lost-line path). Payloads: empty, oversized, malformed, plus a traversal key for lines files. Asserts `report` and exit 0 (status) or 2 (action), no traceback, phase unchanged. ARCHIVE.md table gained a traversal row.
- Run: `ptest tests/ng/test_optimize_cli.py` -> 94 passed; `ptest --base feature/optimize` -> 4 passed, `next: continue`.
- Not covered: `mark.json` damage (read in optimize_run, not a session phase read); a non-matching sibling-file negative in the child after phase.
