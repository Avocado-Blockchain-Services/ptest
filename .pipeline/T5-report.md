# T5 report
Branch feature/optimize-T5, worktree /home/ingmar/worktrees/ptest/cc-optimize/ptest-T5, one commit on da593ce.
Done: recipes/optimize.md (+_RECIPE_FILES last), guide line in both guide files (one added line, byte-identical, sha 9d18282f...), _PREVIOUS_GUIDE_SHA256S entry, help topic + overview + topics line, changelog ## Unreleased, README subsection, fixture c85be09, tests/ng/test_optimize_docs.py, test_help.py VALID_TOPICS/banned list.
Touched outside the brief's owned list: tests/ng/test_remote_cli.py (hash literal + oracle comment only), required by design.md T5 acceptance 6; without it test_agent_guidance_is_byte_identical goes red.
Tests: `ptest --base feature/optimize <10 pin-related files>` 519 passed; bare `ptest` 497 passed (exit 0). No --full run.
Integration note: recipe template is embedded byte-for-byte (test asserts); T1/T6 parse tests can read it from the recipe. Help text mentions tests_archive and ARCHIVE.md behaviour per design.
Not done: README/test_checklist/test_agent_rules/test_resources/test_writing_tests_guidance/test_agent_assessment_contract needed no change (no hash moved).

## Fix round 2: Restore guidance vs O9.7 / design 2.5
- optimize.md loop step 5 and Restore step 3 now tell the agent to `git revert` the speed commit the status names for lost lines no archived test explains, in the same round as the restores; only lines remaining after the last after-run are reported.
- Added test_recipe_restore_reverts_the_speed_commit_for_unexplained_lines (tests/ng/test_optimize_docs.py).
- `ptest --base feature/optimize`: 20 passed; final `ptest: next: continue`.
