# T2 report

Commit 12d2e32 on feature/optimize-T2 (base 77ddbe9).

Implemented: history.TestTiming, read_baseline_test_timings, read_baseline_head, read_last_full_run_seconds; selection_store.TestDependencies, read_test_dependencies; optimize_worklist.py (build, render_markdown).

Verified: `ptest tests/ng/test_optimize_worklist.py` 33 passed; `ptest tests/ng/test_optimize_readers.py` 34 passed; `ptest --base feature/optimize` 196 passed; history, selection_store, remote_plan suites 272 passed. All next: continue.

Notes: tests were written alongside the implementation, not strictly before it. A symlinked history store was followed by _open_store_read_only, so the new readers lstat the file first (read_baseline_file_weights is unchanged and still follows a symlink). selection_store.__all__ edit is the one changed line. Empty-inventory stores publish no baseline, so all baseline readers give None. optimize_worklist imports history/selection_store types only under TYPE_CHECKING.
