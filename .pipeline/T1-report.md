# T1 report
Branch feature/remote-fake-queue-T1, worktree ptest-T1. Files: src/ptest/remote_plan.py, src/ptest/history.py (read_baseline_file_weights only, no new imports), tests/ng/test_remote_plan.py.
Verified: `ptest --base feature/remote-fake-queue` -> 45 passed, next: continue; `ptest tests/ng/test_history.py` -> 153 passed (includes the no-forbidden-imports guard).
Process note: tests and implementation were written before the first run, so no red run was observed; 3 test-expectation errors (not code) were fixed after the first run.
Decisions: dynamic-config refusal fires only when the selected config is parseable-but-nonliteral (a pytest.ini the executability selector cannot parse is skipped by it, as before); empty buckets (zero-weight ties) are dropped so every task has files; unusable weights (nan/inf/negative/bool) fall back to static; files > 8 MiB or unreadable count 1.
Integration notes: Plan.buckets/test_counts feed T3 Job; T4 must pass Listing.files (project-relative) as `files`. Mixed measured/static weighting per design D4.
Not verified: ptest --full (not allowed); .pipeline untouched.
Confidence: medium-high.

## Fix pass 2: finite weights summing to infinity

- Cause: `_usable` checks each weight, nothing bounded the sum, so `math.ceil(total / target)` raised OverflowError.
- Fix: `src/ptest/remote_plan.py` clamps each measured weight to `_MAX_FILE_WEIGHT_S = 1e9` (still finite, still `measured`), so total, bucket sums and plan weights stay finite.
- Test: `test_finite_weights_that_sum_to_infinity_still_give_a_valid_plan` (tests/ng/test_remote_plan.py), five files at 1e308. Without the fix: OverflowError at remote_plan.py:176 (1 failed, 45 passed). With it: 46 passed.
- Commands: `ptest --base feature/remote-fake-queue` -> `next: continue` (46 passed, 795 deferred to gate); `ptest tests/ng/test_remote_plan.py` -> `next: continue` (46 passed).
