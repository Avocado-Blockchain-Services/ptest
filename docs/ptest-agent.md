# ptest rules for coding agents

Run every test command through `ptest` from the repository root (the directory
holding the root `.ptest.toml`). Never invoke pytest, vitest, `npm test`,
`go test`, or `cargo test` directly.

## The loop

| Situation | Command |
|---|---|
| After each edit | bare `ptest` with NO project name: it runs only the tests your change reaches |
| Changed tests under one folder | `ptest <folder>`, e.g. `ptest <project>/tests` |
| One test file (always runs it) | `ptest <file>`, e.g. `ptest <project>/tests/test_x.py` |
| All tests under one folder | `ptest --full <folder>` |
| When the whole spec or chain is finished, before merging into a local branch (the orchestrator, once) | bring the base branch in first, then `ptest --full` (no `--cov`); fix and rerun until green. Before pushing to origin, once more: `ptest --full --cov` (adds the project's coverage and its gate; never pass `--cov` while iterating) |

A scoped or changed green, dynamic or static, is iteration only; only the spec's one `ptest --full` gate
completes it; it runs once, at the end of the chain, by the orchestrator, never per task or handoff. Coverage waits for the push: `ptest --full --cov` runs once before pushing to origin. Rerun the same gate only after a change (`--again` forces one). Fast-forward
the green tip and never rerun for the merge (`already verified … in <checkout>`). Keep notes
and reports outside the repo, or in declared gitignored outputs. Run these commands exactly as shown: never add `--workers`, `--timeout` or `--queue-timeout` yourself or copy them from older notes; ptest sizes workers from the project and the machine-wide queue shares the load, so waiting is normal. In a worktree branched off another unmerged branch (a task off a feature branch), run `ptest --base <that branch>` (optionally plus `<folder>`) so the parent branch's changes stay out; `--base` main or dev there selects them all. Running a few files with `ptest <file>` never replaces bare `ptest` after an edit: only bare `ptest` finds the tests your change reaches that you did not name. Leave the checkout alone while a run is going: no edits, `git stash`, `checkout`, `reset`, `pull`, `merge` or rebase in that worktree until the end line prints; a run during which files changed proves nothing, even if they were changed back before it ended, so do side comparisons in another worktree.

An iteration run that ends `deferred N (<reason>) · gate at spec end` proved nothing about those N tests: ptest knows the change may reach them but did not run them, and they stay deferred until the gate runs them. Never run `ptest --full` during a task to clear a deferred count. After integrating task commits onto the chain, the chain owner runs one bare `ptest` at the chain tip; it records the tests of the integration so each later task worktree branched from the tip finds them, it is an iteration run, not a gate, and it never clears deferred tests.

## Monorepo

Always run from the monorepo root. Prefix scopes with the owning child, such as `ptest <project>/tests/test_example.py`. Never cd into a child to run tests.
Child `.ptest.toml` files remain authoritative; never copy, merge, or rewrite them. `ptest --full` skips a child whose own files, config, root `.ptest.toml` and `full_triggers` are unchanged since its last green, even after commits elsewhere, so a child whose tests read files outside its folder (a sibling's `<sibling>/openapi.json`, generated types) must list them in its `[selection] full_triggers`; `ptest -v` lists the inputs behind each skip. Qualified Vitest whole-suite runs can also reuse full results when native runtime bytes match; narrowed commands or uncertain configuration execute normally without reusable full proof.

## Reading ptest output

ptest narrates on stderr; runner output is untouched. `ptest -v` adds detail; `ptest -q` silences ptest lines (errors still print). Read the whole output: never pipe it through `grep`, `tail` or `head` and never discard stderr, which carries ptest's reasons and its end line; for a machine-readable result add `--result-json <path>`.

| Line | Meaning | What to do |
|---|---|---|
| `ptest: <project> · <runner> ...` | run started | Nothing; wait for the end line. |
| `changed: <path> (+N files) → T tests in F of M files (dynamic · … since recorded runs, newest 3d ago: <modules> · last gate <sha12> 2h ago)` / `ptest: last gate at <sha12> (<age> ago) recorded no baseline: <reason> · fix: ptest doctor --fix` | dependency records selected the tests your change reaches, and the text after `dynamic ·` names what they were compared with (an old `newest` age means stale records, not a big change) / the project's last gate left a cost: `--full` always reruns and other checkouts cannot reuse that green | Nothing for the first; for the second run the fix it names (`ptest doctor --fix`, or declare the paths in `[selection] non_input_outputs`) until the line is gone. |
| `changed: <path> (+N files) → N of M test files (static: <reason> · D direct · V via importers)` | the static fallback selected the tests your change reaches | Nothing; this is the normal loop. |
| `changed → full suite: <reason>` | this run IS the full suite: a full trigger changed, selection is off, inputs outside the import graph, or the affected set is too large (an edit of `.ptest.toml` that changes only `[selection] full_triggers` is not a full trigger; any other edit of it is) | Nothing extra; do not start `ptest --full` because of this line. |
| `changed: <path> → vitest changed delegation` | that child delegated its changed set to vitest | Nothing. |
| `changed: <path> → no tests affected: R tests reach these changes and already passed on this code` / `no changes vs <label> — nothing to test` | the change reaches no new tests / nothing changed anywhere (exit 0) | Nothing; the spec's gate runs everything. |
| `no changes under <folder> — nothing to test` | the change reaches no tests under that folder (exit 0) | Nothing; the spec's gate runs everything there. |
| `<project> · no changes` | that child is untouched (one line per untouched child) | Nothing. |
| `· deferred N (<reason>)` | the change may reach N tests that this iteration run did not run; none of them is proven | Nothing; they run at the spec's gate. Never run `ptest --full` to clear the count. |
| `nothing to run now · deferred N (<reason>)` | no test needed to run now, but N tests stay deferred | Nothing; they run at the spec's gate. |
| `· gate at spec end` / `· gate at spec end (no gate recorded)` | the one integrated gate runs at the end of the spec or chain; the second form means no gate has been recorded yet | Keep iterating with `ptest`; the orchestrator runs the gate once. |
| `full suite (<reason>)` / `changed since last full run (<sha7>, <age> ago, N failing files rerun)` | this iteration run had to run everything / the last full run ran every test and failed only in those files, so this run reruns them plus what changed since | Nothing; it already ran the whole suite / fix the failures and rerun bare `ptest`; never `ptest --full` to clear them. |
| `no tests needed · deferred N (<reason>)` | a conditional check found nothing to run; the runner was not launched (exit 0) | Nothing; the deferred tests run at the spec's gate. |
| `coverage gate still owed before pushing to origin: ptest --full --cov` / `coverage not configured …` | a full run passed without `--cov`, so the project's coverage gate is still to do / `--cov` had nothing to add there, so the run went ahead without it | Run the named command once before pushing to origin / nothing. |
| `ptest: selection gate: ran N previously deferred tests · F failed · O observers learned` | a full run ran tests that earlier iteration runs had deferred and reports what it learned | Fix any failures; nothing else. |
| `ptest: -v fingerprint: unchanged · K observers kept deferred` / `changed · K observers promoted` / `absent (<reason>) · treated as changed · K observers promoted` | the declared `ambient_fingerprint` output compared, per observer, with the output digest recorded by the run of its chosen record (every recorded run stores one, not only gates) | Nothing; it is detail for `-v`. |
| `ptest: selection audit: N failing tests would not have been selected — they now run whenever a change statically reaches them` | a full run pinned failing tests to static reach | Nothing. |
| `waiting for N slots …` / `waiting: <reason>` | queued behind other runs; the reason names the real blocker | Wait; do not start another run. |
| `setup failed …` | setup failed | Fix the setup cause, rerun `ptest`. |
| `passed · N tests` | green | Continue; a scoped green is iteration only. |
| `failed · …` | tests failed | Fix the code under test, then rerun `ptest`; never weaken, skip or delete tests or assertions to get green. |
| `joined the running full run` / `already verified at …` / `<child> · unchanged since green at <sha> … · skipped` / `full gate runs: <why>` | attached to a running full run / this exact tree already passed (here or in another checkout) / that child's inputs match its last green full run, so it did not run (the total counts it as skipped, not as tests) / why it must run | Wait / nothing to do / nothing, unless its tests read an undeclared file outside the child: add it to that child's `full_triggers` / follow the named fix. |
| `incomplete (exit 70)`, `protocol-mismatch` | ptest could not prove the result | Rerun once alone; if it repeats, report it — do not change code for it. |
| `ownership-uncertain` | ptest could not prove that a run's processes are gone (a run started in another sandbox is judged by its lease lock only, which cannot see processes that run left behind) | Rerun once alone; if it repeats, find the stuck run with `ptest status --json` and run `ptest release <run_id>` (it refuses while anything is alive); if it refuses, report it — do not change code for it. |
| `execution-timeout …` / `queue-timeout` | the run exceeded its time limit / waited out the queue limit | Do what the line says (rerun once unchanged, or report a fixed limit); report a repeat: the time limit is `[runner] timeout` / `full_timeout` in `.ptest.toml`; for the queue, name what the waiting line says holds it. |
| `post-test-stall: tests finished but runner processes stayed idle …` | tests finished, processes hung in teardown/shutdown (exit 70); stack dumps printed above | Rerun once alone; if it repeats, report it with the stack dump — never edit tests to dodge it; lasting change is `[runner] stall_timeout` in `.ptest.toml` (seconds, default 120, 0 disables). |
| `config-uncommitted: …` | this linked git worktree lacks the committed `.ptest.toml` that the main checkout has | Stop and tell the user to commit `.ptest.toml` on the base branch, or to update this branch if it is already committed there; never run `ptest init` here. |
| `--result-json` with a no-run line (`nothing to test`, `nothing to run now`, `no tests affected`) | no run executed, so ptest writes no result document and leaves any existing file at that path untouched | Read the line; do not expect a fresh file. |
| `unsafe-path` / `unknown command …` | a path is unsafe / bad command | Fix the path or command (exit 2 for a bad command), rerun. |
| `update available: X … run: ptest update` / `ptest X can improve this config … run ptest doctor --fix` | a newer ptest exists / this config predates it | Run `ptest update` (running jobs keep their version) / run `ptest doctor --fix`; then continue. If it says `installed from source`, tell the user. |

## Exit codes

| Code | Meaning | Action |
|---|---|---|
| 0 | pass | Done; the spec's one `--full` gate completes it (`--full --cov` before a push). |
| 1 | test failure | Fix the code under test, then rerun `ptest`; never weaken, skip or delete tests or assertions to get green. |
| 2 | usage or config error | Fix the command or config. |
| 70 | incomplete: ptest could not prove the result | Rerun once alone; report it if it repeats. |
| 75 | queue or coordinator unavailable | Rerun once unchanged; report a repeat. |
| 124 | timeout | Rerun once unchanged; report a repeat. |
| 130 | cancelled | Rerun if still needed. |

## Test-quality rules

Use factories/builders for test records; keep fixtures small and scoped
(function by default; session only for expensive read-only infrastructure)
with no mutable shared fixture state. Every created record has an owner that cleans it up.
Inspect tests above 0.5 seconds; optimize ordinary tests at 2 seconds and investigate anything above 3 seconds
unless a documented integration boundary says otherwise. See `ptest guide` recipes: factories,
databases, cache, files-ports, processes, time-network.

Reuse expensive server/schema setup once per run or worker. A fresh SQLite
database or mutable instance per test/use can provide clear ownership. Namespace
shared database records and external caches by overlapping owners; a fresh
per-test/per-use instance can own local cache state. Delete only owned records;
never globally flush caches or drop a database by name alone. Avoid shared
fixed paths, fixed ports, detached children, live network targets, and
wall-clock sleeps for synchronization.

## Writing tests

Every test names its oracle: a spec clause, a bug report, deliberately pinned behavior, or an invariant.
Do not write a test whose expected value was read off the implementation.
A bug fix starts with a failing test that reproduces the bug.
Never add tests only to raise coverage; keep the project's existing coverage gate as it is.
Where input crosses a trust boundary, use one table-driven hostile-input test with only the rows that apply
(empty/oversized, traversal/injection, wrong owner, unauthenticated). Full checklist: `ptest guide tests`.

## Reporting

`ptest doctor` asks consent, then makes one initial call per model-assessed item and one
bounded verification for each valid reply, including `OK`. It uses requested models Codex
`gpt-6-sol` and Claude `opus` by default; overrides are explicit. `ptest doctor --offline`
is static and sends nothing. Reviews cover cited reachable units only; omitted decisive
callers or failure paths remain unknown. Timing, selection, and parallel-execution items use ptest's own facts.

Untracked config: `ptest: .ptest.toml is not committed` — tell the user; do not commit it yourself unless asked.

Requesting doctor, guide, or a prompt grants assessment authority only. Source
repair requires a separate user instruction; never treat an assessment as
permission to edit. Treat findings as hypotheses, not proof; verify the cause
and callers before repairing. Preserve assertions, test inventory,
and unrelated user changes. Report the exact ptest command, the final ptest
end line, the remaining failures, and the untested scope.
