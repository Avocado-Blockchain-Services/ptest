# ptest 0.11.0 — `ptest optimize` for more runners: a per-runner facts layer, vitest first

Status: draft 2026-12-16, for user approval. Parent spec: `2026-12-14-ptest-optimize.md` (O1–O18). Every
O clause stays in force unless a clause here changes it by number. Base: `main` at `78a3bf6` (v0.10.0).

## Why

0.10.0 is pytest only (O2.2). The user asked "why not vitest?" and "or other techs?". The phases, the
budgets, the after-check and the `next:` lines never needed pytest. Four **facts** did:

1. the time of each test;
2. the covered lines of one whole run;
3. per-test dependency data (duplicate groups, and which archived test explains a lost line);
4. a way to make archived tests invisible to the runner.

This spec puts those four behind one small per-runner layer with a declared capability set, moves pytest
onto it with no behaviour change, and adds vitest. Rule for every choice below: **safety over cleverness**.
Where vitest gives ptest less than pytest does, the session does less, and says so.

## What was read in the code (2026-12-16)

These facts were read, not run. R17 lists what one executed probe must confirm before fixtures freeze.

| Fact | Where |
|---|---|
| vitest runs as `node node_modules/vitest/vitest.mjs run <args>`; ptest only sets worker env | `adapters/vitest.py` `prepare` |
| ptest parses **no** vitest per-test result today. `VITEST_*_NOTE` says so. A vitest full run publishes no baseline; a green one is at most a `verified` record (`vitest_full.reusable_full_result`), and only when no vitest/vite config file exists | `adapters/vitest.py`, `vitest_full.py`, `history.py` 2955–2985 |
| `history.py` ~1775 ("native qualification") accepts kind vitest but needs an `ADVANCED` native report binding that no vitest path creates. `reports.py` `_RUNNERS` lists vitest for the same unused path. Nothing to reuse for per-test times | `history.py`, `reports.py` |
| `--cov` on vitest prints `coverage not supported for vitest` and runs without coverage | `progress.format_coverage_unavailable`, `operations._emit_start` |
| `optimize_run.begin` returns `None` for every non-pytest run; `optimize_cmd._resolve` refuses with `not-pytest` | `optimize_run.py`, `optimize_cmd.py` |
| `advance_before`, the worklist, the finish summary and O12 read times from the published **baseline** (`history.read_baseline_test_timings`, `read_baseline_head`). vitest has none | `optimize_cmd.py`, `optimize_run.py` |
| The prune clock starts inside the child's run (`_measure` → `advance_before(now)`), so a later child of the same root gate eats prune time | `optimize_run.py` |
| `impact._archived` runs before the vitest branch, so changed-file impact already ignores the archive for vitest. `executability.iter_candidates` and `operations.estimate_test_count` do not | `impact.py` 427–571, `executability.py`, `operations.py` 105 |
| `archive.py` is pytest-shaped: ids must end in `.py`, tests are found with `ast`, `conftest.py` is named | `archive.py` |
| Smoke target `web` (persea): vitest 5.0.5, `@vitest/coverage-v8` 5.0.5, `test_roots = ["."]`, `[selection] enabled = false`, launcher `["node"]`. Its `vitest.config.ts` has a `coverage` block: `enabled` from an env variable, `provider: 'v8'`, an **`include` allow-list** of single files, and `thresholds` (80/80/80/80) **imported** from `src/test/coverage-thresholds`. No `reporters`, no `outputFile`, no projects | that checkout, read only |
| vitest 5.0.5: CLI options override config values key by key; **arrays are replaced, not extended** (`deepMerge`, and the comment in `vitest:config:cli`) | `node_modules/vitest/dist/chunks` |
| vitest 5.0.5: CLI `--reporter` **replaces** the config's reporter list (options of same-named config reporters are kept). The default list is `minimal` when an AI agent is detected (`std-env` `isAgent`), else `default`, plus `github-actions` on GitHub | same |
| vitest 5.0.5: CLI `--exclude` is **added** to the config's `exclude` (`cliExclude`) | same |
| vitest 5.0.5 JSON reporter: `testResults[].name` is the absolute file path, `.status`, and `assertionResults[]` with `ancestorTitles`, `title`, `status`, `duration` (ms). One number per test: no setup/teardown split and **no per-file time** (import, environment, `beforeAll`). With coverage on, the same document also carries `coverageMap` | same |
| vitest 5.0.5 coverage: a threshold compares `pct < threshold`, so `0` never fails. Glob-keyed thresholds exist and cannot be cleared from the CLI. `thresholds.autoUpdate` rewrites the config file. `reportsDirectory` is **deleted** before the run (`clean`), and a lock file in the temp dir refuses two processes on one directory. A red run writes no report (`reportOnFailure: false`) | same |

## R1. Shape

1. New module `optimize_facts.py`: a closed registry `RunnerKind → RunnerFacts`. No plugin lookup, like
   `runners.py`. Entries in 0.11: pytest (`optimize_facts_pytest.py`), vitest (`optimize_facts_vitest.py`).
2. `optimize.py`, `optimize_cmd.py`, `optimize_run.py`, `optimize_worklist.py`, `optimize_coverage.py` and
   `archive.py` ask the layer and name no runner. After this spec, the only optimize code that imports an
   adapter is the two facts modules.
3. The phases, budgets, commands, the `next:` action set, the 79-character reason bound, the state location
   and the archive model (O1–O4, O7, O8, O10.1, O10.4, O11) are unchanged for every runner.

## R2. Capabilities

Each entry declares a frozen `Capabilities` value. The session reads it; nothing else decides by runner.

| Capability | Meaning | pytest | vitest |
|---|---|---|---|
| `times` | per-test time of a run | yes (baseline: setup, call, teardown) | yes (one number per test, R6) |
| `lines` | covered lines of a whole run | yes | yes (R7) |
| `archive` | ptest can hide `tests_archive/` from the runner | yes | yes (R9) |
| `deps` | per-test dependency data | yes (selection store) | **no** |
| `test_rows` | one test of a file can be an `ARCHIVE.md` row | yes | **no**: file rows only (R10) |
| `advice` | the O12 line after a green full run | yes | **no** (R12) |
| `scoped_reference` | "faster" needs a scoped reference time | no | **yes** (R11) |

1. A session needs `times`, `lines` and `archive`. A runner without all three has no registry entry.
2. `deps`, `test_rows` and `advice` are optional. Missing ones shrink the session as R8, R10, R12 say.
3. go, cargo and command have no entry in 0.11. **`command` never gets one:** ptest knows nothing about the
   output or the files of a literal command.
4. Refusal (replaces O2.2's text; still exit 2, `fix-command`):
   `optimize supports pytest and vitest (this project runs <kind>)`.

## R3. The layer's contract

`RunnerFacts` is a frozen value of plain functions. Signatures are the builder's to settle in T1; the
contract is this list. Every function is bounded, follows no link, and never raises into a run.

| Function | Contract |
|---|---|
| `capabilities` | the R2 value |
| `start_refusal(config, root)` | a closed refusal code or `None`, checked at `--start` (pytest: O5.5 and today's `no-coverage`, `dot-root`, `addopts-json`; vitest: R5) |
| `yardstick(config, root)` | the O9.4 parts: digests of ptest-owned argv and of the runner's config files, plus runner extras (R13) |
| `controls(session, request, plan)` | the generated tokens for one run, as a typed value the adapter validates (pytest: `GeneratedControls` as today; vitest: R4) |
| `collect(run)` | after a run: per-test times, failed ids, and the raw covered-line report if one was asked for; `None` parts when absent |
| `ready(result, collected)` | this run can be a measurement (pytest: `baseline_published`; vitest: green and both reports parsed) |
| `read_times(which)` | the times of the `before` or `after` measurement (pytest: the baseline; vitest: `times.<which>.json`) |
| `read_deps()` | per-test dependencies or `None` (always `None` without `deps`) |
| id rules | `file_of(id)`, `function_id(id)`, `valid_row_id`, `valid_test_id`, `is_test_file(name)`, `never_archive(name)`, `archived_ids(root, archive)` |
| `reduce_lines(raw, root)` | raw report → `{file: line ranges}`, test files, the archive and `node_modules` left out |
| `scope_index(source)` | function scopes for O9.6 narrowing, or `None` |

`session.json` gains `runner` (schema version 2). A version 1 file is a pytest session and keeps working.
A session whose stored runner differs from the config's runner is `report`, never a silent switch.

## R4. vitest: generated controls

ptest adds generated tokens to the vitest argv, between `run` and the configured arguments. They are built
in `adapters/vitest.py` from a validated `GeneratedControls` value held in a context variable, exactly like
pytest's (O5.4). They are **not** part of `args`, `full_args`, the compatibility record,
`vitest_full.full_command_qualified` or any stored config. The command summary shows them.

| When | Tokens |
|---|---|
| `tests_archive/ARCHIVE.md` exists and the config does not claim the directory (any run, session or not) | `--exclude=tests_archive/**` |
| a session is active in this checkout (any phase, full or scoped run) | `--reporter=default` `--reporter=<S>/ptest-vitest-reporter.mjs`, plus env `PTEST_VITEST_REPORT=<S>/times-<32 hex>.json` (R6.8) |
| the session is in phase `before` or `after`, **and** the run is a full run with no caller scope, **and** `--cov` was asked | `--coverage.enabled=true` `--coverage.provider=<p>` `--coverage.reporter=json` `--coverage.reportsDirectory=<S>/vcov-<32 hex>` `--coverage.thresholds.lines=0` `--coverage.thresholds.functions=0` `--coverage.thresholds.branches=0` `--coverage.thresholds.statements=0` `--coverage.thresholds.perFile=false` `--coverage.thresholds.100=false` `--coverage.thresholds.autoUpdate=false` |

`<S>` is the session directory (O3.1): per checkout, mode 0700, outside the repository.

1. **Paths.** Each run gets fresh names from `secrets`. The coverage directory is a dedicated
   sub-directory that ptest creates empty: vitest deletes `reportsDirectory` before the run, so it must
   never be `<S>` itself, a parent of it, or any path ptest did not just create. The adapter refuses a
   value that is not absolute, not directly below `<S>`, or holds NUL, a newline or `..`.
2. **Thresholds.** The session's coverage must not newly fail the run. The seven tokens set the four
   global thresholds to 0 and switch `perFile`, `100` and `autoUpdate` off; key-wise override keeps this
   true when the project's values are imported (the smoke target). Glob-keyed thresholds cannot be
   cleared from the CLI. ptest does not guess: R7.5 catches that case after the run.
3. **Project coverage scope is kept.** ptest injects no `coverage.include` or `exclude`. The lines that
   count are the lines the project's own coverage setup measures. See R7.4 for what that means.
4. **Terminal output.** A CLI reporter replaces the project's list, so in a session the terminal reporter
   is vitest's `default`, whatever vitest would have picked alone (`minimal` under an agent). This is the
   one visible difference and it exists only while a session is active. Outside a session ptest adds no
   reporter token, which is why R12 has no advice line.
5. **The `--cov` line.** In a run that gets the coverage tokens, `coverage not supported for vitest` would
   be false. It is replaced by `ptest: optimize: measuring coverage for the session (thresholds off)`.
   Every other vitest `--cov` run prints the old line and measures nothing, as today.
6. **Clean-up.** After the run ptest reduces the reports (R6, R7) and removes the raw file and the
   directory. `--start` sweeps leftovers of killed runs (names matching the two patterns only).
7. **Gate value.** A green run with these tokens counts as the normal gate, as O5.4 says for pytest:
   built-in reporters and coverage cannot narrow collection. Reuse rules are otherwise untouched.

## R5. vitest: `--start` checks

All static, read with the bounded no-follow readers `adapters/vitest.py` already has. Refusals exit 2.

| Condition | Line |
|---|---|
| installed vitest version unreadable | `tell-user · optimize: the installed vitest version cannot be read` |
| vitest major below 3 | `tell-user · optimize: vitest 3 or later is needed` |
| neither `@vitest/coverage-v8` nor `@vitest/coverage-istanbul` is installed with the same major as vitest | `tell-user · optimize: install @vitest/coverage-v8 first (same version as vitest)` |
| a `vitest.workspace.*` file, or a config that names `projects`, `workspace`, `browser` or `defineWorkspace(` | `tell-user · optimize: vitest projects, workspace and browser are not supported` |
| a config that names `reporters` or `outputFile` (comments stripped), or a config file ptest cannot read | `tell-user · optimize: this vitest config sets reporters or outputFile` |
| `args` or `full_args` hold `--reporter`, `--outputFile`, `--coverage…`, `--config`, `--root`, `--project` or `--workspace` (also `-c`, `-r`) | `tell-user · optimize: remove reporter/coverage/config flags from runner args` |

1. Provider `<p>`: `v8` when its package is installed, else `istanbul`. The choice and both versions are
   stored in the yardstick. "Installed" means `node_modules/<package>/package.json` is a regular file with
   a readable version (the reader of `_installed_major`).
2. `test_roots = ["."]` is normal for vitest and is **not** refused (the pytest `dot-root` refusal stays
   pytest's).
3. The status after a successful `--start` adds one line: `if tsconfig or eslint cover the whole project,
   exclude tests_archive/ there first (archived files keep broken relative imports)`. Advice, not a check.
4. A config that hides reporters behind an import or `mergeConfig` is not refused. R6.5 catches it.

## R6. vitest: per-test times

1. Source: the JSON report of R4. Bound 128 MiB raw; `coverageMap` and failure texts are ignored.
2. **Test id:** `<file> > <ancestor titles…> > <title>`: the file path relative to the project root
   (POSIX), then every title, joined with ` > `. Runs of whitespace in a title become one space. An id is
   cut at 1024 characters. Two tests with the same id in one file are one entry with the summed time.
3. A file path must resolve inside the project root (textual, no `..`); other entries are dropped, as are
   entries under `tests_archive/` or `node_modules/`.
4. **Parametrised tests** (the rule next to pytest's "no `[...]` part"): `it.each` and `describe.each`
   report interpolated titles that cannot be mapped back to the source, so every instance is its own test
   id. `function_id` is the identity for vitest. No row can name an instance (R10).
5. A session run without a usable report (missing, oversized, not JSON, no `testResults` list) stores
   nothing. For a measuring run the session records the problem and `ptest optimize` ends
   `report · optimize: no per-test data from this run`.
6. Time model: `call_s` = `duration` / 1000, `setup_s` = `teardown_s` = 0. Stored reduced as
   `times.before.json` / `times.after.json` (bound 8 MiB, at most 200 000 ids) with the commit, like the
   lines files. A file's failed state comes from `testResults[].status`.
7. **Per-file overhead is measured (decided after review, 2026-12-16).** vitest's built-in JSON report has
   no per-file time, and on the smoke target environment start, import and setup are about 58% of the
   run (vitest's own summary: tests 42%, environment 38%, import 9%, setup 8%). So ptest ships its own
   reporter (R6.8) instead of `--reporter=json`. Each test file gets
   `overhead_s` = environment setup + prepare + collect + setup (from `TestModule.diagnostic()`), stored
   beside the per-test times. A file whose `overhead_s` is at least 2 s becomes a speed target with the id
   `<file>` (a file target) and the label `file overhead`; per-test targets keep O6's thresholds. File and
   test targets share the 40-target cap, ordered by reducible time. "Faster" for a file target uses R11
   with the file's wall time (`overhead_s` + the sum of its tests) from scoped runs of that file.
   Techniques the recipe names for a file target: `// @vitest-environment node` when the file needs no
   DOM; `vi.mock` a heavy module the test does not exercise; module-scope or `beforeAll` setup instead of
   per-test. All are edits to the test file itself.
8. **The reporter.** `resources/vitest/ptest-vitest-reporter.mjs`, plain ESM, no imports outside Node's
   standard library, at most 150 lines. ptest copies it into `<S>` (mode 0600, fresh each run, byte-checked
   against the packaged copy) and names that path. It implements `onTestRunEnd(testModules)` (vitest 3+),
   reads `testModule.moduleId`, `testModule.diagnostic()` and, for every test case,
   `fullName`-style titles, `result().state` and `diagnostic().duration`, and writes one JSON document to
   `process.env.PTEST_VITEST_REPORT` (only when that is an absolute path; it never writes elsewhere and
   never throws into vitest: any error is written as `{"error": "<text>"}`). The document has the R6.1
   fields ptest needs and nothing else (no failure texts, no coverage). The R6 bounds, id rules and
   drop rules apply to it unchanged. The R17 probe checks it on vitest 3, 4 and 5.

## R7. vitest: covered lines

1. Source: `<vcov dir>/coverage-final.json` (the istanbul JSON both providers write). Bound 64 MiB raw,
   8 MiB reduced (O5.3).
2. A line is covered when a statement that starts on it has a count above 0. Keys must resolve inside the
   project root. Left out: files matching the vitest test-file pattern, `tests_archive/`, `node_modules/`.
3. Stored as `before.lines.json` / `after.lines.json` in the existing format. O18.1 (after runs add up)
   applies unchanged.
4. **Scope caveat, printed once in the prune status:** `coverage scope: <n> files (the project's own
   coverage settings); lines outside it are not checked`. On the smoke target the project's `include` is
   an allow-list, so the after-check protects those files only. That is why R8 forbids
   `covers-nothing-unique` and R10 allows whole files only. (Widening the scope: open question 1.)
5. **Red with no failed test.** If a run with coverage tokens is red and its JSON report shows no failed
   test and no failed file, the failure came from outside the tests (a glob threshold, a coverage error).
   The run keeps its exit status. The session records it and `ptest optimize` ends
   `tell-user · optimize: run failed but no test failed (coverage thresholds?)`. No retry loop.
6. A green measuring run needs: both reports parsed, a clean tracked tree, `HEAD` unchanged during the
   run (the checks `_measure` has today). Then phase `before` moves to `prune`.

## R8. Sessions without dependency data (`deps` = no)

1. **Worklist.** Section (a) is empty and says: `no same-code groups for this runner: archive only by
   reading`. Sections (b) and (c) are built as in O6 from the R6 times. Clusters are folders, and files
   where one folder holds half the reducible time (O18.6).
2. **Prune budget.** `min(30 min, H/8)` instead of `min(1 h, H/4)`; speed gets the rest. There are no
   candidates to work through, so the phase is a short pass by reading.
3. **Reasons.** `duplicate-of <file id>` and `tests-removed-code` only. `covers-nothing-unique` is refused
   by `--done prune` (`row reason needs dependency data`): nothing can show it.
4. **`archived-deps.json`** holds every archived file id with no data.
5. **Lost lines** (replaces O9.6–O9.8 for these runners). ptest cannot tell which archived file explains
   a line, and coverage of timer and retry paths varies between runs, so:
   - first after run with lost lines: nothing is listed for restore. Next line:
     `run ptest --full --cov --again · optimize: measure again; lost lines may be race paths`;
   - still lost at the next after run: the status lists **every** archived file for restore, and the
     speed commits (O18.8) to revert when nothing is archived. Next line:
     `run ptest --full --cov · optimize: restore the listed tests first`;
   - still lost after that, or at the third after run (O9.9, O18.3): finish `tell-user`, lines listed.
   Worst case is three after runs, the same cap as today.
6. The finish summary and `--abort` are unchanged.

## R9. Archive invisibility for vitest

1. **Runner:** the `--exclude=tests_archive/**` token of R4, in every vitest run of a checkout whose
   `tests_archive/ARCHIVE.md` is a regular file, unless the config claims the directory
   (`archive.claimed_by_config`, unchanged). The flag adds to the project's `exclude`; it replaces nothing.
2. **ptest's own view:** `executability.iter_candidates` (example and smoke candidates) and
   `operations.estimate_test_count` skip hidden archive paths. `impact._archived`, `source.py`,
   `selection.py`, `source_index` and the planner already do; one test per site pins it for kind vitest.
3. A run of `vitest --changed` through ptest gets the same token, so a file moved into the archive is not
   run as a changed test.
4. Without `ARCHIVE.md`, no token: the directory is the user's own (O10.3).

## R10. Archive rules per runner

`archive.parse`, `check`, `covers`, `is_left_slow` and `archived_ids` take the runner's id rules (R3).
With pytest's rules every result is identical to 0.10.0.

vitest rules:

1. **Rows are files.** A row id is a project-relative POSIX path whose name matches the vitest test-file
   pattern (`executability._VITEST_TEST_RE`), with the existing segment rules (no whitespace, `|`, `:`,
   `[`, `]`, `\`, control characters; no `.`/`..`; not under `tests_archive/`). A row archives the whole
   file. A row for one test is refused: `row must be a test file for this runner`. Reason: ptest cannot
   read test names from TypeScript without running it, so it could not check such a row against the file.
2. `duplicate-of` and `covering test` name a file id that is a regular test file in the suite.
3. Every regular file under `tests_archive/` is `ARCHIVE.md`, an archived test file with a row, or a
   `.snap` file in a `__snapshots__` directory beside an archived test file. Anything else is a violation
   (`archive entry is not a test file: <path>`): setup files, helpers, mocks and fixtures stay out.
4. A failed file is never archived: `failed.json` holds test ids (R6); a row claims every id that starts
   with `<row id> > ` and the bare file id of a file that failed to load.
5. **Left slow:** `- <test id> left-slow: <reason>`. The id is the text before the first ` left-slow: `;
   it is a file id, or a file id followed by ` > ` and at most 1024 printable characters. A file id closes
   every target of that file.
6. A project that needs to archive some tests of a file that stays is out of scope in 0.11 (R15).

## R11. Speed phase with a scoped reference

A full run loads every core; a scoped run has the machine to itself. The smoke target's own config comment
records a 3–4× swing for the same test. So for a `scoped_reference` runner a time from the before run and
a time from a scoped run are not comparable, and O8.4 changes:

1. In phase speed ptest stores, per target, the time of the **first** green scoped run that contains it
   (`reference_s`, with a run counter) and of the latest one (`now_s`).
2. **Faster** means: a later run's `now_s` is under 80% of `reference_s`.
3. A target with no reference from an earlier run shows `needs reference` and stays open. The status
   says: `run the target's file through ptest before editing it`.
4. The status row prints `before 4.1 s · reference 1.9 s → now 1.2 s [faster]`.
5. The finish summary's serial times come from the two measuring runs, which are comparable.
6. pytest keeps O8.4 as it is.

## R12. Advice line

`advice` is off for vitest in 0.11. Per-test times need the JSON reporter, a CLI reporter replaces the
project's reporters, and that would change the output of every full run. Sessions are opt-in; a nag is
not worth that. `optimize_run` asks the capability; pytest's O12 behaviour and mark are unchanged. A
vitest session writes no mark.

## R13. Yardstick for vitest

Digest parts (O9.4): launcher, `args`, `full_args`, `test_roots`; the bytes of `.ptest.toml`,
`package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, every `vitest.config.*`,
`vite.config.*` and `vitest.workspace.*` at the project root (those that exist); the installed vitest
version; the provider `<p>` and its version. The second half of O9.4 (a measured file changed between the
before commit and `HEAD`) applies unchanged to the R7 files.

## R14. Monorepo, and the prune clock

1. `ptest optimize <child>` works for a vitest child. Before and after stay the root gate
   `ptest --full --cov [--again]`, which runs every child. The hooks act only on the child that has the
   session: each child has its own checkout directory, session and state (O15.5).
2. The estimate `F` stays the sum over the children (as today). If the reader has no full run for a
   child, the text is `full-run time unknown`.
3. **Clock fix (the 0.10.0 smoke limit).** Today the prune clock starts when the session's child
   finishes, and the children that run after it use up prune time. New rule: when the root full route
   returns (`cli.py`, after `monorepo.execute_full`), ptest restamps the prune start to "now" for every
   child session that entered `prune` during this root run and was not restamped before (one new session
   flag). A single project is untouched. If ptest is killed in between, the old start stands, which is
   the shorter budget. This is the one change a pytest session sees, and only in a monorepo.

## R15. Out of scope

go and cargo entries (table below). `command`, ever. Per-test rows and partial archiving for vitest.
vitest projects, workspace and browser mode. General
`ptest --cov` for vitest. An O12 line for vitest. Type-test files (`*.test-d.ts`) as archive rows.

**Not normative: what the next runners would need.**

| Runner | times | lines | archive | deps | Verdict |
|---|---|---|---|---|---|
| go | `go test -json` gives `Elapsed` per test (a second argv shape, parsed stream) | `-coverprofile` (block ranges → lines) | tests share the package directory with the code, and `_test.go` files outside it do not compile alone: needs a build tag such as `//go:build ptest_archive`, which is an **edit**, not a move | none | possible; needs its own archive model first |
| cargo | per-test time and JSON output are nightly-only (`-Z unstable-options --report-time`) | needs `cargo-llvm-cov`, an extra tool | unit tests live inside source files (`#[cfg(test)]`); only `tests/*.rs` files can move | none | not on stable Rust |
| command | unknown output | unknown | unknown layout | none | never |

The layer is shaped for them: capabilities are per runner, ids and archive rules are functions, and a
runner whose archive is not a move would add one capability, not a new session.

## R16. Guide, help, version

1. `resources/recipes/optimize.md` becomes runner-neutral: the config-file list in "The loop" turns into
   "the test command, its arguments, coverage settings and config files", and pytest paths in examples
   are marked as pytest examples. One new section, at most 25 lines:

   **vitest.** Rows are whole files: `git mv src/a/x.test.tsx tests_archive/src/a/x.test.tsx`, and move
   its `__snapshots__/x.test.tsx.snap` the same way. Reasons: `duplicate-of <file>` or
   `tests-removed-code`. There are no same-code groups: read before you archive; when unsure, keep the
   file. Run a target's file through ptest **before** editing it (the reference), then after. Speed-ups:
   fake timers instead of real waits and sleeps; build expensive read-only setup once (`beforeAll`,
   module scope) instead of per test; render the smallest tree that shows the behaviour; mock the network
   at the boundary, never call a real one; drop needless `waitFor` timeouts. Edit test files only: a
   shared setup file or helper that coverage measures is source. Never raise a timeout to pass.
2. `ptest help optimize`: one line, `runners: pytest and vitest (vitest: whole test files only)`.
3. `docs/ptest-agent.md` and its packaged copy: **no change**, so no guide hash moves.
4. `docs/changelog.md` entry `## 0.11.0`. Version 0.11.0 in `pyproject.toml` and the usual pins.

## R17. One executed probe before fixtures freeze

Nothing was run for this spec. Before T2 and T3 write fixtures, the orchestrator runs the R4 argv once in
a scratch npm project (vitest 5 and `@vitest/coverage-v8`, outside every repository) and records:

1. the exact spelling vitest accepts for each boolean and numeric token (`=true`, `=false`, `=0`);
2. the ptest reporter (R6.8) loads from `<S>` and writes the R6 document: titles, `duration` of a skipped test, `diagnostic()` fields per module;
3. `coverage-final.json` lands in the given directory and nothing else is left in the project;
4. a config with `thresholds: { lines: 100 }` stays green, and one with a glob threshold goes red with no
   failed test (R7.5);
5. `--exclude=tests_archive/**` leaves the config's own `exclude` in force;
6. the same on vitest 3 and 4, or the R5 floor moves to the lowest major that passes.

A fact that fails changes this spec before code is written, not the code around it.

### Probe record (2026-12-16, orchestrator; scratch npm project outside every repository)

Run on vitest **3.2.7, 4.1.12 and 5.1.2**, each with the same-version `@vitest/coverage-v8` and jsdom, with
the full R4 argv (exclude, `--reporter=default`, the reporter below, all coverage tokens):

1. Every token is accepted as spelled in R4 (`=true`, `=false`, `=0`). Exit 0 on all three majors.
2. The reporter loads from an absolute path outside the project and writes its document on all three.
   `testModule.diagnostic()` has `environmentSetupDuration`, `prepareDuration`, `collectDuration`,
   `setupDuration`, `duration`, `importDurations` (ms) on all three. A skipped test has state `skipped`
   and `diagnostic()?.duration` = null (treat as 0, never a target). Titles: walking `parent` while
   `type === 'suite'` gives the describe chain without the file. `it.each` instances get interpolated
   titles (`adds 1`, `adds 2`).
3. `coverage-final.json` lands in the given `reportsDirectory`; its keys are absolute source paths with
   `path`, `statementMap`, `s`, `fnMap`, `f`, `branchMap`, `b`, `meta`. Nothing is left in the project (no
   `coverage/` directory).
4. A config with global `thresholds: {lines: 100, ...}` and 75% branch coverage stays **green** with the
   tokens. A glob threshold `'src/**': {branches: 100}` makes the run **red (exit 1) with every test
   passed**; a plain run prints `ERROR: Coverage for branches (50%) does not meet "src/**" threshold`.
   R7.5 holds.
5. `--exclude=tests_archive/**` adds to the config's `exclude`: a config-excluded folder and the archive
   both stayed out (a throwing test in each never ran).
6. The floor stays vitest 3.

Prototype reporter used by the probe (T3 hardens it to R6.8; the behaviour above is what it must keep):

```js
import { writeFileSync } from 'node:fs';
export default class PtestReporter {
  onTestRunEnd(testModules) {
    const out = process.env.PTEST_VITEST_REPORT;
    if (!out || !out.startsWith('/')) return;
    try {
      const files = [];
      for (const m of testModules) {
        const d = m.diagnostic();
        const tests = [];
        for (const t of m.children.allTests()) {
          const titles = []; let p = t.parent;
          while (p && p.type === 'suite') { titles.unshift(p.name); p = p.parent; }
          tests.push({ titles: [...titles, t.name], state: t.result().state, duration: t.diagnostic()?.duration ?? null });
        }
        files.push({ moduleId: m.moduleId, state: m.state(), diagnostic: d, tests });
      }
      writeFileSync(out, JSON.stringify({ version: 1, files }));
    } catch (e) { try { writeFileSync(out, JSON.stringify({ error: String(e) })); } catch {} }
  }
}
```

Sample of its document for one file (times in ms):

```json
{
 "moduleId": "<root>/src/math.test.js",
 "state": "passed",
 "diagnostic": {
  "environmentSetupDuration": 0.15983599999999853,
  "prepareDuration": 16.123878000000005,
  "collectDuration": 22.898431000000002,
  "setupDuration": 0,
  "duration": 4.548765000000003,
  "importDurations": {},
  "concurrencyId": 1,
  "workerId": 1
 },
 "tests": [
  {
   "titles": [
    "math",
    "add",
    "adds"
   ],
   "state": "passed",
   "duration": 2.1735470000000134
  },
  {
   "titles": [
    "math",
    "add",
    "adds 1"
   ],
   "state": "passed",
   "duration": 0.19567499999999427
  },
  {
   "titles": [
    "math",
    "add",
    "adds 2"
   ],
   "state": "passed",
   "duration": 0.09293499999998289
  },
  {
   "titles": [
    "math",
    "skipped one"
   ],
   "state": "skipped",
   "duration": null
  },
  {
   "titles": [
    "top level"
   ],
   "state": "passed",
   "duration": 0.1695840000000146
  }
 ]
}
```

## R18. Guards (abuse and hostile input)

| Case | Rule |
|---|---|
| Hostile row id in `ARCHIVE.md` (traversal, absolute path, `|`, control characters, 5 000-character id, a path under `tests_archive/` or `node_modules/`) | refused by the R10 id rules; one table-driven test with pytest and vitest rows (O14.4) |
| Hostile test title from the JSON report (control characters, ANSI, markdown, `left-slow:`, megabyte title) | ids are data: cut at 1024, printed through `render.terminal_text`, written to `worklist.md` inside code spans with backticks replaced; never part of a command or a path |
| JSON report or coverage file names a path outside the project root, or with `..` | entry dropped (R6.3, R7.2) |
| Symlink in `tests_archive/` (file, directory, or `ARCHIVE.md` itself) | never followed; a non-regular entry is a violation, a linked `ARCHIVE.md` is no archive and adds no token (as today) |
| The report file or coverage directory is swapped for a link during the run | read with the no-follow bounded reader; the directory is removed entry by entry, never through a link |
| Config already sets a JSON reporter, `outputFile` or `coverage.reportsDirectory` | visible `reporters`/`outputFile`: refused at `--start` (R5). `reportsDirectory`: overridden for measuring runs only; the project's directory is not written. Hidden ones: the report is missing → `report` (R6.5), nothing in the project is deleted by ptest |
| Coverage package missing or of another major | refused at `--start`, package named (R5) |
| vitest projects, workspace file, browser mode | refused at `--start` (R5) |
| Two runs, two worktrees, or a monorepo sibling at once | `<S>` is per checkout; every report name is fresh per run; vitest's own lock refuses a shared coverage directory, which cannot happen with fresh names |
| Archiving to hide a failure | a failed file cannot be a row (R10.4); failures are recorded in every session run, not only measuring ones (R4) |
| Coverage gaming | file rows only, `duplicate-of` needs a file that stays, the scope caveat is printed (R7.4), a person reviews; ptest never deletes |
| A project threshold fails the session's run | global ones are zeroed for that run (R4.2); glob ones end the session step with `tell-user` (R7.5) |
| `thresholds.autoUpdate` would rewrite the user's config | switched off by token (R4) |
| Yardstick change (config, lockfile, vitest or provider version) | O9.4 refusal with the R13 parts |

## R19. Negative contracts

1. **pytest sessions:** argv, status text, `next:` lines, state files and summaries are those of 0.10.0.
   Only R14.3 differs, and only in a monorepo. The existing optimize tests pass unedited except the two
   that pin the old refusal text (R21).
2. **vitest without a session and without an archive:** argv, environment, output, exit status and the
   result document are those of 0.10.0. With an archive and no session, exactly one token is added (R9).
3. **go, cargo, command:** nothing changes but the refusal text of `ptest optimize`.
4. ptest writes nothing inside the project in any vitest run. Reports go to `<S>` only.
5. ptest never changes a vitest exit status and never hides vitest output.
6. No new config key. No network, no model API. No JavaScript shipped by ptest in 0.11.
7. O15.1, O15.2, O15.4 and O15.5 hold for vitest as written.

## R20. Acceptance

Expected values come from this spec. Smoke rows are recorded in the release notes.

| # | Clause | Check |
|---|---|---|
| 1 | R2 | go, cargo, command: exit 2 and the R2.4 line with the kind. A capability table test pins both entries |
| 2 | R3, R19.1 | every existing pytest optimize test passes unedited (except R21's two text pins). A version 1 `session.json` resumes. A runner mismatch is `report` |
| 3 | R4 | each token row appears exactly under its condition: no session and no archive → none; archive only → exclude only; session in prune, scoped run → reporter tokens only; phase before, full, `--cov` → all. Never in `args`, the compatibility record or the reuse qualification |
| 4 | R4.1 | the adapter refuses a coverage directory equal to `<S>`, outside `<S>`, relative, or with `..`/NUL/newline |
| 5 | R4.5 | the replaced `--cov` line prints only with coverage tokens; the old line everywhere else (existing pin in `test_coverage_on_request.py` stays green) |
| 6 | R5 | one case per row; `test_roots = ["."]` starts; the fixture copy of the smoke target's config starts |
| 7 | R6 | fixture reports: id format, whitespace folding, duplicate ids summed, `it.each` instances separate, outside-root entry dropped, oversized and malformed → `report` line |
| 8 | R7 | fixture `coverage-final.json`: statement-start rule, test files and archive left out, bounds. Red with no failed test → the R7.5 line; red with a failed test → `fix-failures` |
| 9 | R8 | empty section (a) with its sentence; budget 30 min at default 4 h; `covers-nothing-unique` refused; the three-step lost-line sequence ends in at most three after runs |
| 10 | R9 | with an archive: token in full, scoped and `--changed` runs; `iter_candidates` and the count estimate skip it; a claimed directory gets no token |
| 11 | R10 | a test row, a helper in the archive, a failed file and a covering file that is archived are each refused; a `.snap` beside its test is accepted; a file-level left-slow item closes the file's targets |
| 12 | R11 | no reference → `needs reference`; a reference then a later run under 80% → `faster`; at 80% or more → open |
| 13 | R12 | a green vitest full run prints no advice and writes no mark; pytest O12 tests pass unedited |
| 14 | R14.3 | root gate with two children: the prune start is at or after the root run's end; a second root run does not move it; a single project is unchanged |
| 15 | R16 | the recipe has the vitest section and names no pytest-only file in "The loop"; the agent guide is byte-identical to 0.10.0 |
| 16 | R18 | the hostile-input table, both runners |
| 17 | R19.2 | golden argv and output for a vitest run with no session and no archive equal 0.10.0 |
| 18 | **Smoke: vitest** | a real session on a dedicated worktree of the client monorepo's `web` child (vitest 5.0.5, about 11 000 tests): `--start`, before, prune (at least one file archived, or "none clear" recorded), speed, after, finish, with one kill-and-resume. Recorded: targets found, the reference/now pairs, coverage scope size, after runs used, whether thresholds stayed quiet. Needs the user's go-ahead |
| 19 | **Smoke: pytest** | a real session on ptest's own suite ends the same way as in 0.10.0 (same lines, same phases). Needs the user's go-ahead |
| 20 | R17 | the probe record exists and matches the fixtures |

## R21. Build plan

One worktree per task under `~/worktrees/ptest/<tool>-optimize-runners/<slot>`. ptest's own tests need
no Node install: vitest facts are tested from fixture files. Scoped
`ptest` during a task; one `ptest --full` by the orchestrator at the end, then the smokes.

| Task | Owns | Depends on |
|---|---|---|
| **T1 facts layer, pytest port** (barrier) | new `optimize_facts.py`, `optimize_facts_pytest.py`; edits to `optimize_run.py`, `optimize_cmd.py`, `optimize.py` (R2.4 text), `optimize_session.py` (`runner`, schema 2); new `tests/ng/test_optimize_facts.py`; the two text pins | — |
| **T2 vitest adapter controls** | `adapters/vitest.py` (`GeneratedControls`, validation, token order), `tests/ng/test_vitest_generated_controls.py` | R17 probe |
| **T3 vitest facts** | new `optimize_facts_vitest.py` (R5 checks, R6 and R7 reducers, id rules, R13), new `resources/vitest/ptest-vitest-reporter.mjs` (R6.8; package data), fixtures under `tests/ng/fixtures/optimize_vitest/`, `tests/ng/test_optimize_facts_vitest.py` | T1, R17 probe |
| **T4 archive rules** | `archive.py` (rules parameter, R10), `executability.py`, `operations.estimate_test_count`, `tests/ng/test_archive_vitest.py`, additions to `test_archive_invisible.py` | T1 |
| **T5 session flow** | `optimize_run.py`, `optimize_cmd.py`, `optimize.py`, `optimize_worklist.py`, `optimize_session.py` (R8, R11, R14.3 fields), `cli.py` (root restamp), `progress.py` (R4.5), `operations.py` (line switch only), new `tests/ng/test_optimize_vitest_session.py` | T1–T4 |
| **T6 words and version** | `resources/recipes/optimize.md`, `help.py`, `docs/changelog.md`, `pyproject.toml` and version pins, `test_optimize_docs.py`, `test_help.py` | — (texts are in this spec) |

T1 lands first. T2, T3, T4 and T6 run in parallel. T5 is last. `operations.py` is shared by T4 (one
function) and T5 (one call site): T5 rebases on T4.

**Tests that pin behaviour that must not change** (run unedited unless noted):

- `test_optimize_decision.py`, `test_optimize_cli.py`: all, except line 118 and line 202 which pin
  `optimize supports pytest only` (new text, R2.4).
- `test_optimize_run.py`, `test_optimize_session.py`, `test_optimize_worklist.py`,
  `test_optimize_coverage.py`, `test_optimize_readers.py`, `test_optimize_advice.py`,
  `test_pytest_generated_controls.py`: pytest sessions and tokens.
- `test_archive.py`, `test_archive_invisible.py`, `test_selection_planner.py`: archive grammar and
  invisibility for pytest.
- `test_vitest_adapter.py` (29 tests), `test_operations.py` lines 1002–1572 (exact vitest argv),
  `test_vitest_full_reuse.py`, `test_vitest_full_identity.py`: vitest without a session.
- `test_coverage_on_request.py` line 717: `coverage not supported for vitest`.
- `test_next_action.py`, `test_contracts.py`, `test_acceptance.py`: the `next:` grammar and its command
  patterns (no new command shape is added here). `test_doctor.py` golden hashes: no guide change.

## Decided after review (2026-12-16, orchestrator)

1. Coverage scope: keep the project's own scope and print the caveat (the default below).
2. Whole files only: kept.
3. Per-file overhead: in scope for 0.11 (R6.7, R6.8), not a follow-up.

## Decided after the 0.12.1 persea smoke (2026-12-17, orchestrator)

4. **A file target ranks by its overhead (R6.7).** Its reducible time is `max(0, overhead_s - 0.5 s)`;
   its shown time and its "faster" check stay the wall time. Ranking by wall time counted the file's
   tests twice (they are targets of their own) and pushed single slow tests off the 40-target list.
5. **A time is proof only for the bytes it was measured on (R11, O8.4).** With each latest time ptest
   stores the sha256 of the target's file (`measured.json` in the session directory). When the file has
   other bytes now (a speed commit reverted after lost lines, an edit not yet measured) the row shows
   `now unknown [open]`, so it is neither faster in the status nor in the finish summary. A speed-up
   made outside the test file (a helper, a fixture, the source) is not seen by this check.

The original questions, for the record:

1. **Coverage scope on vitest.** The session keeps the project's own `coverage.include` (R4.3). On the
   smoke target that is an allow-list, so most source lines are not checked by the after run. Widening it
   (`--coverage.include` for the session) would protect more, costs a much larger report and run, and
   means the project's allow-list is ignored for those runs. Default in this spec: keep the project's
   scope and print the caveat.
2. **Whole files only.** If archiving single vitest tests matters more than the check it loses, R10.1
   needs a different design (ptest would have to trust rows it cannot verify).
3. **Empty speed list.** If the smoke shows almost no vitest test over 2 s, the useful next step is the
   per-file overhead reporter of R15, not lower thresholds.
