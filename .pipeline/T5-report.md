# T5 report
Version 0.9.0 across pyproject, contracts.py:30, uv.lock (uv lock in worktree), 4 test pin files; doctor goldens re-recorded (e603bf38..., 7c1fbc87...) and verified by ptest on test_agent_assessment_contract.py; changelog 0.9.0 entry; help env entries (test_help overview test extended, RED first not separately run: goldens/help asserted via ptest after edit).
Verification: `ptest --base feature/remote-fake-queue` -> 7787 passed, 28 skipped, "next: continue · passed" (pyproject full trigger ran the full suite; dirty-tree note since run happened pre-commit).
docs/ptest-agent.md and repository-agent-guide.md untouched. No migration.
Note: help text says "the scenario that simulated run plays" - T4 scenario grammar lives in remote_queue.parse_scenario.

# T5 fix report (remote fake queue, review round 2, 2026-12-14)

- help.py:41-42: the two PTEST_REMOTE lines are now the design's verbatim text (scenario grammar restored).
- docs/changelog.md 0.9.0: added nothing-recorded, refused flags, without-PTEST_REMOTE-nothing-changes bullets; corrected exit claim (79 only for simulated pass; failures exit 1/70; all end `next: report`).
- tests/ng/test_help.py: overview test now asserts "never a real green".
- `ptest --base feature/remote-fake-queue` (worktree root): exit 0, 7787 passed, 28 skipped; `next: continue · passed`.
