# T1 report
Commit e2b0252 on feature/fixture-run-pairing-T1 (worktree ptest-T1). Files: contracts.py, selection_store.py, selection_planner.py + 3 test files only.
- F1 DependencySnapshot.fixture_runs (last field, default {}); F2 store fills raw per-(fixture,run) rows inside the existing guard, union untouched; F3 _paired_fixtures used for R22 distance, missing_fixture, own/lenient, fixture_opaque.
- TDD red: with planner fix stashed, 3 planner tests fail (sticky union, opaque stickiness, R22 distance); store test red before store change. Green: `ptest --base feature/fixture-run-pairing` -> passed 654 tests, exit 0 (deferred 6060, gate at spec end).
- No schema/protocol/write-path change: fixture_deps PK(fixture_id, run_id) already (selection_store.py ~172). grep: only selection_planner reads deps.fixtures (engine/status/report do not).
- test_contracts.py did not pin the field list; extended defaults test with fixture_runs == {}.
- Test-authoring note: first draft of the R22 test and a "twin" were vacuous/wrong (LIB changed made r-old select anyway); fixed with a boot-unchanged variant, then confirmed red without the fix.
- graphify update run. Probe replay (persea, planning only): no crash, selected tests 6038, files 472.
- Seam: other tasks consume snapshot.fixture_runs / _paired_fixtures unchanged.
