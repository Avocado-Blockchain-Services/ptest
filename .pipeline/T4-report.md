# T4 report — remote.py orchestration + CLI/monorepo wiring

status: DONE
taskWorktree: /home/ingmar/worktrees/ptest/cc-remote-fake-queue/ptest-T4
taskBranch: feature/remote-fake-queue-T4
commit: 2058a16 (base a003ce9)

Files: src/ptest/remote.py (new), src/ptest/cli.py (edit), tests/ng/test_remote_cli.py (new). Nothing else touched; docs/ptest-agent.md sha256 unchanged (e1aa13f8...870f); contracts.py/help.py untouched.

Evidence: `ptest tests/ng/test_remote_cli.py` -> 51 passed (RED first: ImportError, no ptest.remote). `ptest --base feature/remote-fake-queue` -> 1474 passed, 16 skipped, `next: continue`.

Notes
- Checkout identity comes from operations._checkout(config) (resolved configs carry checkout=None).
- Snapshot oracle excludes seen-versions/ (update-check note written at startup before path choice) and remote/.
- Local-child stub in monorepo tests carries a next_action (decide_next) since a bare SimpleNamespace decides UNAVAILABLE.
- --base with --full is refused by the existing parser, so "accepts --base" is not reachable (design D10).
- After a simulated Ctrl-C in a monorepo, later children are not started.
- Not run: ptest --full (orchestrator's gate). Optional real-subprocess unset --full test not added.
