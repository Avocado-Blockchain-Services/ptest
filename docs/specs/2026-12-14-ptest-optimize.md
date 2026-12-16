# ptest 0.10.0 — `ptest optimize`: a fast, bounded cleanup of a test suite, driven by the coding agent

Status: approved 2026-12-16 (user: build it and release). Drafted 2026-12-14.

## Why

A few slow tests take most of a suite's time: in ptest's own 0.9.1 baseline the slowest 186 tests (2.4%)
take half of the 60 serial minutes. Suites also collect tests that check nothing other tests do not
already check. Every `ptest --full` pays for both. The user's constraint, verbatim: "important must be a
fast prunning then test speed up. can't do weeks of fixing tests you know?" So: **prune fast, then speed
up, and every phase has a hard bound.** When a bound is reached the session moves on. It never grinds.

## O1. Shape

ptest does not edit tests. `ptest optimize` guides the coding agent one step at a time. ptest owns the
facts (recorded timings, which tests touch the same code, which lines are covered) and the checks. The
agent owns every edit and commit. Redundant tests are **archived, never deleted**, until a person reviews
them. Every `ptest optimize` call prints the session status on stderr and ends with one line in the 0.8.0
format, `ptest: next: <action>[ <command>] · <reason>`. The action set stays closed (`continue`,
`fix-failures`, `fix-setup`, `fix-command`, `rerun-once`, `report`, `run`, `tell-user`). There is no
`done` action: a finished session ends `tell-user`. The reason keeps the 79-character bound. The agent
follows the line, does the work, and runs `ptest optimize` again.

## O2. Commands

| Command | Effect |
|---|---|
| `ptest optimize` | Prints status and the next line. Without a session: the warning (O4). |
| `ptest optimize --start [--budget <h>]` | Creates the session. Only the user's yes allows it. |
| `ptest optimize --done prune` | Checks the archive (O7) and moves to phase speed. |
| `ptest optimize --done speed` | Moves to phase after. |
| `ptest optimize --abort` | Ends the session (O11). |

1. Monorepo: `ptest optimize <child> […]`, one child at a time. At a monorepo root without a child the
   answer is `fix-command` and lists the children. Each child has its own session.
2. pytest only. Any other runner: exit 2, `fix-command · optimize supports pytest only`.
3. `--budget <h>` takes 0.5 to 24 (hours of agent work in total). Default 4: prune 1 h, speed 3 h. With
   `--budget H`, prune gets `min(1 h, H/4)` and speed gets the rest.
4. Wrong use is exit 2 with `fix-command`: `--start` with an active session, `--done <phase>` in another
   phase, an unknown flag, two flags at once. `--abort` without a session prints `no session` and exits 0.
5. `--start` refuses with `tell-user` when `tests_archive/` already exists from an earlier session:
   "review tests_archive/ first". Two sessions never share one archive.
6. If a path named `optimize` exists in the working directory, use the same disambiguation text as
   `release` (`cli.py` near line 610): `ptest ./optimize` for its tests.
7. Status calls exit 0. Refusals exit 2. ptest takes no worker slot and no lease for `ptest optimize`.

## O3. Session state

1. Location: `<state domain>/checkouts/<checkout id>/optimize/` (the per-checkout directory `history.py`
   already uses; in a monorepo the child's own). Mode 0700. Nothing is written inside the repository.
2. Files: `session.json` (schema version, phase, phase start times, budgets, the before commit, the
   yardstick digest, counters, the worklist targets and their state), `before.lines.json`,
   `after.lines.json`, `archived-deps.json`, `failed.json`, `worklist.md`, and `mark.json` (O12, which
   outlives sessions). Every write is atomic (`files.publish_atomic`). Every file has a size bound; a
   file over its bound or unparsable is a `report`, never a silent restart.
3. Phases, in order: `before`, `prune`, `speed`, `after`, `finished`. A session only moves forward.
4. The session survives a killed agent, a reboot and a new agent session. `ptest optimize` always resumes
   from the stored phase. It never starts over and never repeats a finished full run.
5. Budgets are wall-clock deadlines from the phase start. A paused session keeps counting. When a
   deadline has passed, the phase is over and the next line says to move on (O7, O8). That is the bound.
6. A finished or aborted session is kept as `last.json` (one file, overwritten) for the summary and O12.

## O4. Phase 0: warn, and only the user starts

Without a session, `ptest optimize` prints an estimate and changes nothing:
- two `ptest --full --cov` runs, from the checkout's last recorded full-run time `F` (prefer a strictly
  read-only reader; if no full run is recorded, say "full-run time unknown");
- plus the agent budget (4 h by default). Estimate `2 × F + budget`, worst case `3 × F + budget`;
- full runs hold every test slot, so other ptest runs on the machine wait.

It ends `ptest: next: tell-user · optimize can take all night (~6 h): ask, then ptest optimize --start`.
The agent never runs `--start` on its own; the agent guide says so (O13).

## O5. Phase before

1. Next line: `run ptest --full --cov --again · optimize: measure the suite before any change`. `--again`
   forces a real run, because a reused green gate produces no coverage data. In a monorepo the command is
   the one that runs the child's whole suite and publishes its baseline.
2. A red run follows the normal rule: `fix-failures`. A failing test is never archived. The fix must be
   quick. If one attempt does not make the suite green, the agent tells the user and stops; the status
   text says this. The session stays in `before`.
3. **Covered lines.** While a session is in phase `before` or `after`, a full run that measures coverage
   gets one extra generated token: `--cov-report=json:<the run's private report directory>/cov.json`.
   After the run ptest reduces that file to file path + covered line numbers (as ranges), stores it as
   `before.lines.json` or `after.lines.json`, and removes the raw file. Bound: 64 MiB raw, 8 MiB reduced.
   A missing or oversized file ends `report · optimize: no coverage line data from this run`.
4. The token is added where the pytest argv is built (`adapters/pytest.py`, next to
   `requested_coverage`, near line 484), like the generated xdist suffix. It is **not** part of
   `config.runner.coverage_args`, `coverage_proof`, the compatibility record or any stored config.
   To test: `doctor_fix._has_cov` (line 396, counts `--cov-report` as coverage) and
   `executability._has_cov` (line 480, does not) read the config only, so neither sees the token and
   `doctor --fix` plans no change because of a session. The after run counts as the normal `--full --cov`
   gate: a later `ptest --full --cov` at the same tip reuses it exactly as without a session.
5. pytest-cov keeps one path per report type, so a second `json` report would redirect the user's own.
   If ptest-owned argv (`args`, `full_args`, `coverage_args`) already declares a `json` report, ptest
   adds nothing and reads the declared path after the run (default `coverage.json` at the project root),
   read-only. If the project's pytest config files declare one in `addopts` (plain text check of the
   yardstick files, O9.4), `--start` refuses with `tell-user · move --cov-report=json to coverage_args`.
6. On a green run with line data, ptest records the before commit, writes the worklist (O6), sets the
   phase to `prune` and starts its clock. The before run needs a clean tracked tree; otherwise
   `fix-setup · optimize: commit or stash tracked changes first`.

## O6. The worklist (no separate measuring run)

There is no "measure alone" run. Timings come from the baseline the before run just published.

1. Add `history.read_baseline_test_timings(domain, checkout) -> tuple[TestTiming, ...] | None` next to
   `read_baseline_file_weights` (line 1547), with the same strictly read-only rules: `_open_store_read_only`
   only, no marker, never `read_history`, `None` on any error. Each item: test id, file, `setup_s`,
   `call_s`, `teardown_s`. A test's time `t` is the sum of the three.
2. Add a strictly read-only reader to `selection_store.py` that returns, per node id of the latest run,
   the test file and the decoded dependency sets (functions, modules, data, opaque). No schema change.
3. ptest writes `worklist.md` into the session directory and prints its path. Content:
   - **(a) Prune candidates.** Dependencies are joined per test function (the node id without its
     parameter part). A candidate group is two or more test functions **in the same file** whose joined
     sets are identical, non-empty and not opaque. Groups are ranked by `group time − cheapest member`
     and cut at 200 groups. Without a usable selection store this section says so and stays empty.
   - **(b) Speed-up targets.** Reducible time of a test is `max(0, t − 0.5 s)`. Take tests with
     `t > 2 s` (the agent guide's "optimize at 2 s"), ranked by reducible time. Keep the smallest prefix
     that holds 80% of the suite's reducible time, and at most 40 tests. Each row shows setup, call and
     teardown seconds, so the agent sees where the time goes. This list is closed for the session.
   - **(c) Suggested clusters.** Folders with their serial time, reducible time, targets and candidate
     groups, biggest first. A suggestion only: the agent chooses its own clusters.
4. `optimize_worklist.py` is pure (timings and dependency sets in, a worklist value and markdown out) and
   deterministic: the same inputs give the same bytes.

## O7. Phase prune (fast)

1. Next line while the clock runs:
   `continue · prune: archive clear duplicates by cluster, 38 min left`. The status names the worklist
   path and the rule: archive only clear redundancy (a prune candidate, or an obvious duplicate). Decide
   quickly. **When unsure, keep the test.**
2. One commit per cluster. No test run between clusters: the check that matters is phase after.
3. Never archived: a test in `failed.json` (every test that failed in any ptest run of this checkout
   while the session is active, cap 10 000 ids); `conftest.py`; fixtures and helper modules.
4. After the deadline: `run ptest optimize --done prune · prune budget used: commit and move on`.
5. `--done prune` checks, read-only: the tracked tree is clean; every test under `tests_archive/` has a
   row in `ARCHIVE.md` and every row has its test; every reason is from the closed list (O10); no
   archived test is in `failed.json`. A violation ends
   `fix-setup ptest optimize --done prune · <what is wrong>` and the phase does not change.
6. On success ptest copies the archived tests' dependency sets from the selection store into
   `archived-deps.json` (the store may drop them after the next full run), then starts phase speed.
   Archiving nothing is valid.

## O8. Phase speed (bounded)

1. Only the worklist's speed-up targets that are still in the suite. Nothing else is rewritten.
2. **One rewrite attempt per test**, following the `ptest guide` recipes (factories, databases, cache,
   files-ports, processes, time-network). Assertions are never weakened, skipped or removed.
3. After each cluster the agent runs scoped `ptest <files>`. It must be green. A test that is not green,
   or not faster, is reverted to its before content and logged in the `## Left slow` section of
   `ARCHIVE.md` as `left-slow: <reason>`. Then one commit for the cluster, then `ptest optimize`.
4. "Faster" means the new time is under 80% of the baseline time. `ptest optimize` prints
   `before → now` per target from the per-test timings of the latest green scoped run. If scoped runs do
   not keep per-test timings today, ptest stores them in the session directory while a session is active.
5. Next line: `continue · speed: 12 of 31 targets left, 1 h 40 min left`. A target is closed when it is
   faster, logged left-slow, or archived.
6. Hard limits: the phase deadline (3 h by default) and the 40-test cap. After the deadline, or when no
   target is open: `run ptest optimize --done speed · speed budget used: commit and move on`.
7. `--done speed` requires a clean tracked tree, then starts phase after. Open targets are listed as
   "not attempted" in the summary. That is an accepted outcome, not an error.

## O9. Phase after

1. If no commit was made since the before commit, the session finishes at once: "nothing changed".
2. Next line: `run ptest --full --cov · optimize: measure the suite after the changes`.
3. A red run is `fix-failures`. Per-cluster commits make the culprit a short bisect. One fix attempt per
   failing cluster; if it does not work, `git revert` that cluster's speed commit and log `left-slow`.
4. **Yardstick.** At `--start` ptest stores a digest of: the launcher, `args`, `full_args`,
   `coverage_args`, `test_roots`, and the bytes of `.ptest.toml`, `pyproject.toml`, `pytest.ini`,
   `tox.ini`, `setup.cfg`, `.coveragerc` (those that exist). If the digest differs at comparison time, or
   a file measured in the before set changed between the before commit and `HEAD` (line numbers would
   shift), ptest refuses: `tell-user · optimize: before and after are not comparable`, and names what
   changed. The archive and commits stay. No comparison is printed.
5. On a green run `ptest optimize` compares `after.lines.json` with `before.lines.json`. A **lost line**
   was covered before and is not covered now.
6. Each lost line maps to archived tests through `archived-deps.json`: archived tests whose recorded
   dependencies include the lost line's file, narrowed to the function (code object) that holds the line
   when the store has it. Without dependency data, every archived test maps.
7. With lost lines, round 1: the status lists the tests to restore (`git mv` back, drop the row), and for
   lost lines no archived test explains, the speed commit to revert. Next line:
   `run ptest --full --cov · optimize: restore the listed tests first`.
8. **At most one restore round.** If lines are still lost after it, the status says to restore every
   archived test of the affected files, and the session finishes `tell-user` with the remaining lines
   listed. No further full run.
9. Full runs per session: 2. With a restore round: 3. A red after run adds one rerun. The session counts
   after runs and allows 3; after the third without a clean comparison it finishes `tell-user`.

## O10. Archive

1. `tests_archive/` at the project root (the child root in a monorepo). Archived files keep their
   original relative path below it (`tests/a/test_x.py` → `tests_archive/tests/a/test_x.py`), so a
   restore is one `git mv`. A single archived test function moves into the file at the same relative
   path under `tests_archive/`, with the imports it needs.
2. `tests_archive/ARCHIVE.md`: one table row per archived test with id, cluster, time, reason, covering
   test. Reasons are a closed list: `duplicate-of <test id>`, `covers-nothing-unique`,
   `tests-removed-code`. `duplicate-of` and `covers-nothing-unique` need a covering test. A second
   section, `## Left slow`, holds the O8 log. The agent creates the file from the template in
   `ptest guide optimize`. ptest parses it strictly and bounded (1 MiB) and never writes it.
3. **Invisible everywhere in ptest.** One predicate in a new `archive.py` (`ARCHIVE_DIR`,
   `is_archive_path`) is the single source of truth, used by:
   - **collection:** when `tests_archive/ARCHIVE.md` exists, ptest adds the generated control
     `--ignore=<project root>/tests_archive` to every pytest run. Chosen over a `fix-setup` refusal: a
     refusal would lock out projects whose test root is `.`, and with the usual `test_roots = ["tests"]`
     the directory is not collected anyway. The user's argv is untouched; a user-supplied `--ignore`
     stays refused by `reject_unowned_controls`. Without `ARCHIVE.md` the directory is the user's own;
   - **source snapshot and static selection** (`source.py`, `selection.py`): a tracked change under
     `tests_archive/` is never an input (no `unknown-input · changed path has no declared group`). A test
     file renamed into the archive does not give `incomplete-inventory · inventory test was deleted or
     renamed` (`selection.py` line 183); it selects nothing. A plain test deletion keeps today's behavior;
   - **`source_index`, the dependency planner, selection ingest:** archive files are not indexed, are not
     dependencies and are never selected;
   - **full-inventory reconciliation** (`history._reconcile_full_inventory`): unchanged. Archived tests
     carry no obligation, because failing tests are never archived;
   - **`full_triggers`:** an archive path never matches one. A config that names `tests_archive` in a
     selection field wins, as with the built-in outputs.
   Deleting `tests_archive/` in one commit (the approval) also triggers nothing.
4. Review is outside ptest. Approve: delete `tests_archive/` in one commit. Reject a row: `git mv` the
   test back.

## O11. Finish and abort

1. Finish: ptest prints tests archived, tests restored, targets faster / left slow / not attempted,
   serial time before and after (from the two baselines), and `coverage: no covered line lost` or the
   lost lines. It ends `ptest: next: tell-user · optimize finished: review tests_archive/ARCHIVE.md`.
   It sets the O12 mark to the new reducible time.
2. `--abort` ends the session in any phase. The archive and all commits stay. ptest prints the before
   commit and how to undo: `git mv` each archived test back, or `git revert` the listed session commits.
   It ends `tell-user · optimize aborted: archive and commits were kept`. The mark is not changed.

## O12. Recommendation outside sessions

After a green `ptest --full` that published a baseline, and with no active session, ptest computes
reducible time `R` (the sum of `max(0, t − 0.5 s)`) and serial time `S` from that baseline. It keeps a
mark `M` in `mark.json`. `M` is absent until the first time the line prints or a session finishes. It is
set to `R` each time the line prints, and to `R` at the end of a finished session. Between those it only
moves down: `min(M, R)` on every measurement. It prints one advice line when all hold:

1. `R ≥ 10 min` (a small suite is never nagged);
2. `R ≥ 30%` of `S`;
3. `M` is absent (the suite has never been told: tell it once), **or** `R ≥ 1.25 × M` **and**
   `R − M ≥ 5 min` (hysteresis: after the line shows once, or after a cleanup, it stays quiet until
   debt builds again by a quarter and at least 5 minutes).

Example: `ptest: slow tests: 44 of 60 min could be saved (186 tests hold half the time) · tell the user:
ptest optimize (can take all night)`. The count is the smallest number of tests that hold half of `S`.
The `next:` decision is unchanged (`continue`). `-q` silences the line. Reused gates, red runs, non-pytest
runners and runs without per-test timings print nothing and do not move the mark. In a monorepo the line
is per child and names it. The thresholds are constants in `optimize_advice.py`, not configuration. Any
error while computing means silence; it never changes a run's output or exit status otherwise.

## O13. Guide, help, modules

1. `docs/ptest-agent.md` and its packaged copy get **exactly one line**: "`slow tests: … tell the user`
   is advice: tell the user; never start `ptest optimize` yourself; in a session follow its `next:`
   line." The usual guide hash list (`agent_rules.py`) and golden hashes move.
2. `ptest guide optimize` (new `resources/recipes/optimize.md`, registered in `checklist._RECIPE_FILES`)
   holds the full recipe: the loop, the prune rules, the one-attempt rule, the `ARCHIVE.md` template,
   restore and review. `ptest help` gets the command. Changelog entry. Version 0.10.0, usual pins.
3. New small modules: `archive.py` (predicate, strict `ARCHIVE.md` reader, consistency check);
   `optimize_session.py` (session files, phases, budgets, yardstick); `optimize_worklist.py` (O6);
   `optimize_coverage.py` (reduce, compare, map lost lines); `optimize_advice.py` (O12);
   `optimize.py` (status and the next decision, as a `C.NextAction` rendered by
   `next_action.render_line`; `decide_next` for normal runs is not changed).
4. `cli.py`: add `optimize` to `_INSPECTION` (line 38), a parse branch beside `guide` (line 842) with
   new `ParsedArgs` fields, and `_run_optimize` in the dispatch beside `_run_release` (line 2834). The
   advice line is emitted where the other post-run advice lines are (near line 3741), best effort.

## O14. Guards (abuse cases)

1. **Archiving to escape a failure.** Only in a session, in phase prune, never a test in `failed.json`
   (O7.5 enforces it). Outside a session the existing rule stands: never remove a test to get green.
2. **Coverage gaming.** Equal covered lines are necessary, not sufficient. So every row names its
   covering test and a person reviews the archive. ptest never deletes.
3. **Changing the yardstick.** O9.4 refuses. **Machine time.** O4 warns, the user starts, budgets bound
   the agent work, full runs are counted.
4. **Hostile or broken state.** `ARCHIVE.md`, `cov.json` and the session files are parsed bounded and
   strictly. Paths in them must stay inside the project root (no `..`, no absolute path, no symlink
   followed). One table-driven hostile-input test covers empty, oversized, traversal and malformed rows.

## O15. Negative contracts

1. ptest never edits, moves, deletes or commits a test file, a source file, `ARCHIVE.md` or any other
   user file. It runs no git command that writes.
2. `ptest optimize` itself never runs a test and never writes history, a baseline, the selection store,
   `verified`, `lastgreen` or the `next:` repeat marker. Those change only through the normal full and
   scoped runs the agent runs. The regression test snapshots them around every `ptest optimize` call.
3. With no session and no `tests_archive/ARCHIVE.md`, a run's argv, stderr (except the O12 line), exit
   code and `--result-json` document are unchanged from 0.9.1.
4. No network, no model API, no cloud service. No new config key.
5. A session in one checkout or child never reads or changes another's state.

## O16. Out of scope (first version)

Runners other than pytest. Mutation testing. Any automatic edit by ptest. More than one child at a time.
**`ptest doctor` TIMING-001 is not changed** (small blast radius). A median over several runs for O12.
Configurable thresholds.

## O17. Acceptance

Each item names its clause; expected values come from this spec, not from the code.

1. O2: each refusal in O2.2–O2.6 gives the stated exit and line; `--abort` without a session exits 0.
2. O4: without a session nothing is created and the line is `tell-user`. Only `--start` creates one.
3. O3: kill the process between any two steps: the next `ptest optimize` reports the same phase and next
   line. A corrupt or oversized session file gives `report`.
4. O5: the token is present only on a coverage-measuring full run in phase before/after (not in
   prune/speed, scoped runs, or without a session). `coverage_proof`, the compatibility record and the
   `doctor --fix` plan are identical with and without a session. A project `json` report is not
   redirected. A red before run ends `fix-failures` and the phase stays `before`.
5. O6: both readers leave store bytes unchanged and return `None` on a damaged store. Worklist: same-file
   identical sets group; other files, opaque and empty sets do not; the 2 s floor, the 80% prefix and the
   40 cap each decide one case; output is deterministic.
6. O7: `--done prune` refuses a row without a file, a file without a row, an unknown reason, a test in
   `failed.json` and a dirty tree. After the deadline the line is `run ptest optimize --done prune`.
7. O8: after the deadline the line is `run ptest optimize --done speed`; a left-slow target is closed.
8. O9: changed `coverage_args`, `test_roots`, pytest config file or measured source file each refuse with
   `tell-user`. A lost line maps to the right archived test; after the restore and a clean rerun the
   session finishes. Still lost after one round: finish `tell-user`, lines listed, no further `run`.
9. O10: with an archive present, collection (also with `test_roots = ["."]`), the source snapshot, static
   selection, `source_index`, the planner and ingest ignore it; a `git mv` into the archive and deleting
   `tests_archive/` cause no full-run escalation. Without `ARCHIVE.md` no `--ignore` is added.
10. O11: `--abort` in each phase leaves the repository byte-identical and prints the restore steps.
11. O12: a 9-minute `R` never prints; 30%, 25% and 5 min each have a case just below and just above;
    with no mark a qualifying `R` prints once and the next green full with the same `R` is silent;
    after a finished session the same `R` is silent; `next:` stays `continue`.
12. O13: the agent guide differs from the 0.9.1 copy by exactly one line. O15: the O15.2 snapshots and
    the O15.3 unchanged-output check. O14.4: the hostile-input table.
13. **Smoke, real sessions end to end** (recorded in the release notes): one on ptest's own suite and one
    on a dedicated worktree of a client monorepo child, each from `--start` to the finish line with one
    kill-and-resume on the way. Both need the user's go-ahead for the night.

## O18. Amendments from the smoke sessions (2026-12-16)

Found by driving real sessions on ptest's own suite (8,509 tests), recorded here so the spec matches the
release.

1. **After runs add up.** `after.lines.json` is the union of the covered lines of every after run in the
   session. Race and retry branches (an exit race, a zombie, an `already-exists` race) were covered before
   and missed by one after run, and the status blamed a good speed commit. Sound because O9.5 forbids
   measured source changes, so line numbers stay comparable.
2. **Unexplained lines are not "restore".** A finish with lost lines and nothing left to restore says
   `optimize finished: lost lines no archived test explains (often race branches)`. The recipe says to
   rerun once before reverting a speed commit for them.
3. **The run cap ends every round.** Lost lines at the third after run finish the session even inside
   the restore round at an unchanged commit (it could ask for a fourth run before).
4. **Planner invisibility.** A recorded test file moved into `tests_archive/` is no input change for the
   dependency planner either: a move deferred 7,431 tests as shared import-time state via the moved
   module. A plain deletion keeps the conservative rule.
5. **Empty directories are no archive.** A restore by `git mv` leaves empty directories (git tracks none);
   they no longer refuse `--start` or `--done prune`. An entry named `ARCHIVE.md` of any type still counts.
6. **Worklist wording.** Prune groups say `up to X s if the slower tests are true duplicates` and that the
   same code is not the same check; a folder holding half the reducible time across several files is
   listed by file (ptest keeps every test in one folder).
7. **Recipe.** Edit test files only (a source hook makes before and after not comparable, so such a test
   is left slow with that reason); faster means under 80%; archive only in prune; how to archive one
   function; revert before the restore commit.
8. **Revert list.** The commits offered for unexplained lines are the speed commits only (those not
   touching `tests_archive/`); diffs use `--no-renames` so a renamed measured file still refuses.
