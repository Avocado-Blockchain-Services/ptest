# T1 report
Branch feature/optimize-T1, worktree /home/ingmar/worktrees/ptest/cc-optimize/ptest-T1.
Implemented: archive.py (predicates, strict parser, load, check V1-V7, ignore_control), invisibility in source (_hide_archive), selection.choose_plan, impact (plan, relevant_paths, legacy walk), source_index (iter_python_files(root, config=None)), selection_engine (_current_digests config kw, read_run hidden=), selection_ingest (read_run hidden=, _drop_hidden), selection_planner (archived node skip).
Tests: tests/ng/test_archive.py (129), tests/ng/test_archive_invisible.py (35); test_selection_engine fake signatures widened.
Verification: `ptest --base feature/optimize` -> 1128 passed, next: continue (exit 0).
Deviations / seams: impact keeps a moved path as a change when it is a trigger basename or matches full_triggers (conftest moved into archive still forces full). choose_plan: visible old path of a move still checked against full_triggers. Planner skips archived node only when file not in index (config-wins safe). New optional params: source_index.iter_python_files(root, config=None), impact._iter_py_files(root, config=None), selection_ingest.read_run(..., hidden=None). T6 must call archive.ignore_control with config. history._reconcile_full_inventory untouched.

## Fix pass 3: moved-into-archive test could be reselected (HIGH)

- Cause: choose_plan's archive branch skipped the moved change but left its old path in `inventory`, so a broad group prefix, an `always` prefix or a prior-failure obligation reselected a file no longer on disk (pytest usage error).
- Fix: src/ptest/selection.py (choose_plan) removes the visible old path of every change moved into the archive from `inventory` (only when the config does not claim the archive) before the obligation, group and `always` expansions. `issubset` and `full_ratio` now see the real suite. A prior failure in a moved test now yields full `prior-failure` (absent from inventory).
- Tests (tests/ng/test_archive_invisible.py): broad group + src change, `always` prefix, prior-failure obligation; each asserts the moved file is absent from plan.files. Without the fix those 3 fail (3 failed, 35 passed); with it 38 passed.
- Commands: `ptest tests/ng/test_archive_invisible.py` -> 38 passed; `ptest --base feature/optimize` -> 55 passed, `next: continue`.
