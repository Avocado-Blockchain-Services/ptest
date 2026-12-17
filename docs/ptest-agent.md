# ptest rules for coding agents

Run every test command through `ptest` from the repository root (the directory
holding the root `.ptest.toml`). Never invoke pytest, vitest, jest, `npm test`,
`go test`, or `cargo test` directly.

## The loop

| Situation | Command |
|---|---|
| After each edit | bare `ptest` with NO project name: it runs only the tests your change reaches |
| Changed tests under one folder | `ptest <folder>`, e.g. `ptest <project>/tests` |
| One test file (always runs it) | `ptest <file>`, e.g. `ptest <project>/tests/test_x.py` |
| All tests under one folder | `ptest --full <folder>` |
| When the whole spec or chain is finished, before merging into a local branch (the orchestrator, once) | bring the base branch in first, then `ptest --full` (no `--cov`); fix and rerun until green. Before pushing to origin, once more: `ptest --full --cov` (adds the project's coverage and its gate; never pass `--cov` while iterating) |

A scoped or changed green, dynamic or static, is iteration only; only the spec's one `ptest --full` gate completes it; it runs once, at the end of the chain, by the orchestrator, never per task or handoff. Rerun the same gate only after a change (`--again` forces one). Never run `ptest --full` during a task to clear a deferred count. After integrating task commits, the chain owner runs one bare `ptest` at the chain tip (an iteration run, never a gate). Running a few files with `ptest <file>` never replaces bare `ptest` after an edit: only bare `ptest` finds the tests your change reaches that you did not name.
Never add `--workers`, `--timeout` or `--queue-timeout`; ptest sizes workers and queues runs, so waiting is normal. In a worktree branched off another unmerged branch run `ptest --base <that branch>` so the parent's changes stay out. Read the whole output: never pipe it through `grep`, `tail` or `head` and never discard stderr. Leave the checkout alone (no edits, `git stash`, `checkout`, `reset`, `pull`, `merge`, rebase) until `ptest: next:` prints; a run during which files changed proves nothing, even if they were changed back before it ended.

## Monorepo

Always run from the monorepo root and prefix scopes with the owning child, such as `ptest <project>/tests/test_example.py`; never cd into a child. Child `.ptest.toml` files stay authoritative; never copy, merge or rewrite them. A child whose tests read files outside its folder must list them in its `[selection] full_triggers`.

## Reading ptest output

ptest narrates on stderr; runner output is untouched. `-v` adds detail, `-q` silences every ptest line except errors and the final `next:`; `--result-json <path>` writes a result whose `next_action` equals the line (in a monorepo, each child's document carries that child's own decision); a no-run outcome (`nothing to test`) writes no result document and leaves any existing file at that path untouched. Until `ptest: next:` prints, the run is not over: wait. The last line, `ptest: next: <action> [command] · <reason>`, says what to do; follow it and ignore the other lines.

| `ptest: next:` action | What to do |
|---|---|
| `continue` | Keep working. Green or deferred is iteration only; the spec's gate runs the rest. `coverage gate still owed before pushing to origin: ptest --full --cov` is for the push. |
| `fix-failures` | Fix the code under test, then run the command shown; never weaken, skip or delete tests or assertions to get green. |
| `fix-setup` | Fix the setup cause named in the reason, then run the command shown. |
| `fix-command` | The command or config was wrong (exit 2): correct it and rerun; no command is given. |
| `rerun-once` | ptest could not prove the result (incomplete, timeout, queue, stall): rerun the same command once, alone; never change code for it. If the same `rerun-once` repeats, report it. |
| `report` | The same outcome repeated, or only a person can judge it: stop and report it; do not rerun. |
| `run` | Run exactly the command shown (`ptest doctor --fix`, or `ptest release <run_id>` for a stuck run), then continue. |
| `tell-user` | Stop and tell the user (config-uncommitted: commit `.ptest.toml` on the base branch, or update this branch; never run `ptest init` here). |

## Test-quality rules

Use factories/builders for test records; keep fixtures small and scoped (function by default; session only for expensive read-only infrastructure) with no mutable shared fixture state. Every created record has an owner that cleans it up. Inspect tests above 0.5 seconds; optimize ordinary tests at 2 seconds and investigate anything above 3 seconds unless a documented integration boundary says otherwise. See `ptest guide` recipes: factories, databases, cache, files-ports, processes, time-network.
Reuse expensive server/schema setup once per run or worker. A fresh SQLite database or mutable instance per test/use can provide clear ownership. Namespace shared database records and external caches by overlapping owners; a fresh per-test/per-use instance can own local cache state. Delete only owned records; never globally flush caches or drop a database by name alone. Avoid shared fixed paths, fixed ports, detached children, live network targets, and wall-clock sleeps for synchronization.

## Writing tests

Every test names its oracle: a spec clause, a bug report, deliberately pinned behavior, or an invariant.
Do not write a test whose expected value was read off the implementation.
A bug fix starts with a failing test that reproduces the bug.
Never add tests only to raise coverage; keep the project's existing coverage gate as it is.
Where input crosses a trust boundary, use one table-driven hostile-input test with only the rows that apply
(empty/oversized, traversal/injection, wrong owner, unauthenticated). Full checklist: `ptest guide tests`.

## Reporting

`ptest doctor` asks consent, then makes one initial call per model-assessed item and one bounded verification for each valid reply, including `OK`. It uses requested models Codex `gpt-6-sol` and Claude `opus` by default; overrides are explicit. `ptest doctor --offline` is static and sends nothing. Reviews cover cited reachable units only; omitted decisive callers or failure paths remain unknown. Timing, selection, and parallel-execution items use ptest's own facts. `update available … run: ptest update` and `can improve this config … run ptest doctor --fix` are advice: run them, then continue; if it says `installed from source`, tell the user.
`slow tests: … tell the user` is advice: tell the user; never start `ptest optimize` yourself; in a session follow its `next:` line.
Untracked config (`ptest: .ptest.toml is not committed`): tell the user; do not commit it yourself unless asked.
Requesting doctor, guide, or a prompt grants assessment authority only. Source repair requires a separate user instruction; never treat an assessment as permission to edit. Treat findings as hypotheses, not proof; verify the cause and callers before repairing. Preserve assertions, test inventory, and unrelated user changes. Report the exact ptest command, the final `next:` line, the remaining failures, and the untested scope.
