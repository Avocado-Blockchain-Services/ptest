# ptest 0.12.0 — a first-class Jest runner kind, and Jest in `ptest optimize`

Status: draft 2026-12-16, for user approval. Parent specs: `2026-12-16-ptest-optimize-runners.md` (0.11.0,
R1–R21) and `2026-12-14-ptest-optimize.md` (O1–O18). Every R and O clause stays in force unless a clause
here changes it by number. Base: `main` **after 0.11.0 ships**. At the time of writing 0.11 is the chain
`cc-optimize-runners` at `e048f3a` (T1 facts layer and T2 vitest controls landed, T3–T6 open); where this
spec leans on a part that has not landed, it cites the 0.11 clause instead of the code.

## Why

Runner kinds today are pytest, vitest, go, cargo and command. A Jest project can only use `command`: one
opaque exclusive command, no scoped or changed runs that ptest understands, no worker cap, no `--cov`, no
`ptest optimize`. Most Next.js and React projects test with Jest or Vitest (Next.js itself is not a
runner). This spec adds `kind = "jest"`, wired like vitest, and a Jest entry in the 0.11 optimize facts
layer. Rule for every choice: **safety over cleverness**. Where Jest gives ptest less than vitest does,
ptest does less, and says so.

Decided by the user before this spec: 0.12 = Jest kind + Jest optimize facts; Playwright and other
runners are non-goals; optimize stays pytest + vitest + jest.

## What was read in the code (2026-12-16, `main` at `a84f879` and the 0.11 chain at `e048f3a`)

| Fact | Where |
|---|---|
| vitest runs as `node node_modules/vitest/vitest.mjs run <generated> <args> [<full_args>]`; scope tokens are appended to `args` for a scoped plan; `plan.files` must be empty; the exit code is the outcome | `adapters/vitest.py` `prepare`, `operations._effective_config` |
| ptest bounds vitest through `VITEST_MAX_*` environment variables when the version (3+) and the config's literal worker settings are readable; anything unknown keeps the exclusive command; a project's own lower ceiling is kept, never raised | `adapters/vitest.py` `bound`, `_config_limit` |
| The registry is closed: `RunnerAdapter(kind, prepare, _exclusive, automatic_full, _exclusive_for)` | `runners.py` |
| Changed mode for vitest is native: `impact.kind == "vitest"` → scoped argv `("--changed", <sha>) + folders + files`, selection engine `vitest-changed` | `impact.py` 570, `cli.py` 3564–3665, 4325, 4434; `contracts.SELECTION_ENGINES` |
| `-v` in ptest's option position is forwarded as `-v` to pytest and vitest only | `operations._effective_config` |
| `[runner] coverage_args` is pytest only (config parse and `RunnerConfig`); `--cov` on another kind prints `coverage not supported for <kind>` | `config.py` 389, `contracts.py` 499, `progress.format_coverage_unavailable` |
| Detection: `vitest` in a `package.json` dependency table or a `vitest.config.*` file. A fresh vitest config: launcher `["node"]`, `test_roots` = `tests` if it exists else `.`, setup = the lockfile's install command, selection off, `non_input_outputs = ["node_modules"]` | `config.py` 760–780, 1143–1185, `node_install_argv` |
| ptest's own view of vitest: test-file regex, candidates, static test count (`it(`/`test(`), nested `node_modules` as tool output, the `node_modules` doctor fix, the launcher and entry checks | `executability.py` 100, 1056–1300; `operations.estimate_test_count`; `source._is_non_input_output`; `doctor_fix.py` 1234; `init_smoke.choose_candidate` |
| `vitest_full.py` certifies reuse of a green native full run only when **no** vitest/vite config file exists anywhere above the project | `vitest_full.full_command_qualified` |
| Post-test stall detection is pytest only (it needs the bridge's marker). Other kinds have the compound deadline | `2026-10-05-post-test-stall.md` G2 |
| `jest.config.` is already a config prefix for impact, doctor and the agent assessment; nothing else names Jest | `impact._CONFIG_PREFIXES`, `doctor.py` 330, `agent_assessment.py` 117, 736 |
| 0.11 facts layer as landed: `Capabilities` (seven flags), `RunnerFacts` (frozen value of functions: `start_refusal`, `yardstick`, `controls`, `discard`, `collect`, `ready`, `store_times`, `read_times`, `read_deps`, `reduce_lines`, `scope_index`, plus `ids`, `scope_caveat`, `start_notes`), `Controls`, `Collected`, `FileOverhead`, `Times`; `facts_for` is the closed registry and `SUPPORTED` the refusal list | chain `optimize_facts.py` |
| 0.11 id rules: `IdRules` per runner in the leaf module `optimize_ids.py`; `VITEST_RULES` (rows are files, separator ` > `, snapshot rule), `vitest_test_id` | chain `optimize_ids.py` |
| 0.11 vitest controls: `GeneratedControls` + the `GENERATED` context variable in the adapter, path validation (`absolute`, directly below `<S>`, no `..`/NUL/newline), `generated_tokens`, `generated_env`, `package_version(root, package)` | chain `adapters/vitest.py` |

Every Jest behaviour below comes from the **executed probe** in the appendix (Jest 29.7.0 and 30.5.2),
not from memory. Clauses cite it as "probe N".

---

# Part A — the runner kind

## J1. Shape

1. `contracts.RunnerKind.JEST = "jest"`. New module `adapters/jest.py`; one new entry in `runners._REGISTRY`:
   `RunnerAdapter(JEST, jest_adapter.prepare, _exclusive=True, automatic_full=True,
   _exclusive_for=jest_adapter.requires_exclusive)`. No plugin lookup.
2. ptest claims no per-test results outside an optimize session. The Jest exit code is the outcome.
3. Supported Jest: **29 and later** (probed: 29.7.0 and 30.5.2). The installed version is read from
   `node_modules/jest/package.json` with 0.11's `package_version` reader (moved to a shared place, J21).
   Unreadable, or a major below 29: `native-config-invalid: jest 29 or later is needed (found <text>)`.
   The `command` kind stays available for older projects. (Open question 1.)
4. ptest never executes the project's Jest config itself and never runs `jest --showConfig` or
   `jest --listTests`. Everything ptest knows before a run is read statically, bounded and no-follow.

## J2. Config keys

No new key. `kind = "jest"` uses the keys vitest uses, with these rules:

| Key | Rule for jest |
|---|---|
| `launcher` | exactly one token: `node` or an absolute path whose name is `node` (`_require_node_launcher`, shared) |
| `args`, `full_args` | **options only.** Every token starts with `-`; values use the `--name=value` spelling. Refused at config load, exit 2: `jest runner args must be options in --name=value form (found: <token>)`. Also refused: the token `--`, and `--watch`, `--watchAll` (a run that never ends) |
| `coverage_args` | now allowed for jest (was pytest only). Same options-only rule; every token starts with `--coverage` or `--collectCoverage`. See J10 |
| `test_roots` | required, non-empty (as for every first-class kind). ptest's own view only (candidates, estimate); **not** passed to Jest |
| `workers`, `timeout_s`, `full_timeout_s`, `stall_timeout_s`, `reuse` | parsed as today. `stall_timeout_s` and `reuse` have no effect for jest (J9, J13) |
| `[selection]` | `enabled = false` in a fresh config; ptest owns no Jest selection (J6) |

Why options only (probe 9): Jest's array options are greedy **even in `=` form**. In
`jest --reporters=default <pattern>` the pattern is read as a second reporter and the run dies with
`Could not resolve a module for a custom reporter`. A bare token in `args` therefore cannot be told from
a path pattern, and a trailing array option would swallow every scope ptest appends. With options-only
args and scopes after a final `--` (J4), neither can happen.

## J3. Detection and `ptest init`

1. Jest evidence in a directory: `jest` in a `package.json` dependency table (`dependencies`,
   `devDependencies`, `optionalDependencies`, `peerDependencies`), **or** a root file
   `jest.config.{js,ts,mjs,cjs,mts,cts,json}`, **or** a `jest` key in `package.json`. Same static readers
   as the vitest detection.
2. A directory with both vitest and jest evidence yields both kinds, and init follows today's
   more-than-one-kind path (the user passes `--runner`). `ptest init --runner jest` is accepted.
3. Fresh config: `launcher = ["node"]`; `args = []`; `full_args = ["--ci"]` (decided: a missing snapshot
   fails the gate instead of being written; iteration runs keep Jest's default); `coverage_args = ["--coverage"]`;
   `test_roots` by the vitest rule (`tests` if it exists, else `.`); setup = `node_install_argv(root)`
   with `required_paths = ["node_modules"]`; `[selection] enabled = false`,
   `non_input_outputs = ["node_modules", "coverage"]` (`coverage/` is Jest's default report directory; a
   `--cov` run writes it, and it must not read as an input change during the run).
4. One advisory line when `package.json` `scripts.test` exists and is not exactly `jest`:
   `ptest: init: package.json test script is "<text, cut at 120>"; ptest runs jest directly: copy needed
   flags into [runner] args`. Advice only. ptest never runs the script, never copies flags itself.
5. Smoke candidate (`init_smoke.choose_candidate`) and the doctor example accept jest with the candidate
   rule of J12.2.
6. Texts that list kinds gain `jest`: `--runner pytest|vitest|jest|go|cargo` (two help lines), and
   `no pytest, vitest, jest, go or cargo project found here or in its top-level …` (`config.py`).

## J4. Launcher and argv

```
node node_modules/jest/bin/jest.js <generated options> <args> [<full_args>] [<coverage_args>]
                                   [<literal scope tokens>] [-- <patterns>]
```

1. Entry `node_modules/jest/bin/jest.js` (probe 1; present in 29 and 30). No `npx`, no package script,
   no shell. cwd = the project root, resolved (`<R>` below is that real path).
2. Missing entry with no `[setup]`: `jest is not installed (node_modules/jest/bin/jest.js is missing):
   run <install>, or declare it as [setup] in .ptest.toml` (the vitest message, renamed).
3. `<full_args>` only on a full plan. `<coverage_args>` only when `--cov` asked for them (J10).
4. **Literal argv.** ptest never edits, reorders or drops a token of `args`, `full_args`, `coverage_args`
   or of the literal scope tokens. Generated options come first and are listed in the command summary
   (provenance `jest-capped-command` or `jest-exclusive-command`). Patterns come last, after `--`
   (probe 9: `--` protects them on both versions).
5. Generated options outside a session are at most `--maxWorkers=<n>` (J7). ptest never adds
   `--passWithNoTests`, `--forceExit`, `--detectOpenHandles`, `--ci`, `--silent`, `--bail`, `--config`,
   `--rootDir`, `--testPathIgnorePatterns`, `--runInBand` or `--watchAll=false`.
6. `plan.files` must be empty and `plan.execution` is `full` or `scoped` (as vitest).

## J5. Scoped runs: paths become exact patterns

Jest's positional arguments are **regular expressions matched against absolute paths**, case-insensitive,
OR-ed (probes 5, 6). Passing a path as typed is therefore wrong in three ways, all seen in the probe:

- `src/nested` also ran `src/nestedmore/more.test.js` and `tests_archive/src/nested/fail.test.js`;
- `app/[slug]/page.test.js` (a normal Next.js path) ran `app/s/page.test.js` and **not** the file named:
  `[slug]` is a character class;
- `--runTestsByPath` does not accept a directory (exit 1, "No tests found"), and with `--listTests` it
  still treated `[slug]` as a pattern.

So ptest translates a path scope into the one Jest spelling that means exactly that path:

| Scope token | Pattern after `--` |
|---|---|
| existing directory `d` | `^<R>/<d>/` |
| anything else `f` (a file, or a path that does not exist) | `^<R>/<f>$` |
| `.` (the project root) | no pattern |

1. `<R>` and the path are regex-escaped: a backslash before each of ``\ ^ $ . * + ? ( ) [ ] { } |``.
   Nothing else is changed. The typed scope still shows in ptest's start line; the command summary shows
   the pattern.
2. **Which tokens are path scopes:** the scope tokens before the first token that starts with `-`, each
   passing today's `_scope_parts` rule (relative, no `..`, no control characters). Every token from the
   first `-` token on is literal and passed as typed, in order, before `--`
   (`ptest src/a.test.js -t adds` → `… -t adds -- ^<R>/src/a\.test\.js$`).
3. If the literal tokens hold `--findRelatedTests` or `--runTestsByPath`, Jest reads positionals as file
   paths (probe 7), so ptest translates nothing: the path tokens go after `--` as typed.
4. A file that does not exist gives Jest's own `No tests found, exiting with code 1`. ptest adds nothing.
5. Jest matches case-insensitively, so two paths that differ only in case are one scope. Stated, not
   fixed. Windows path separators are out of scope.
6. This holds on 29 and 30. Jest 30 also tests each pattern against the rootDir-relative path (probe 6);
   a pattern that starts with `^/` can only match the absolute form.

## J6. Changed runs: what Jest can and cannot do

| Jest facility | Probe | ptest's use |
|---|---|---|
| `--changedSince=<ref>` | runs the test files Jest's own dependency graph relates to tracked and untracked changes since `<ref>`; exit 0 with `No tests found related to files changed since …` when nothing is related (probe 7) | the changed mode of bare `ptest` |
| `--onlyChanged` | same against the working tree only | never generated (ptest has its own reference) |
| `--findRelatedTests <files>` | positionals become source files | never generated |
| a path pattern together with `--changedSince` | **the pattern wins and `--changedSince` is ignored**: every matching test runs (probe 7) | so the two are never combined |

1. `impact.plan` returns a new impact kind `jest` where it returns `vitest` today (code files changed, no
   full trigger). New selection engine `jest-changed` in `contracts.SELECTION_ENGINES`.
2. **Bare `ptest`** (no folder scope): scoped argv `("--changedSince=<sha or HEAD>",)`, selection report
   `engine="jest-changed"`, note `… → jest --changedSince <label>`. The token is literal (J5.2), so no
   pattern follows.
3. **`ptest <folder>…` in changed mode**: Jest cannot narrow `--changedSince` to a path. ptest runs
   **every test under the folders** (plus the named files) as J5 patterns, without `--changedSince`: a
   superset, never a miss. Note: `<folders> → every test under it (jest cannot narrow --changedSince to
   a folder)`. No selection report. The same in the monorepo child route.
4. **With an archive** (`tests_archive/ARCHIVE.md` is a regular file and `.ptest.toml` does not claim the
   directory): `--changedSince` would also run archived tests related to the change (probe 7), and no
   argv token can stop it (J20). So:
   - if the Jest config visibly ignores the archive (J20.3), rule 2 applies unchanged;
   - otherwise bare `ptest` runs **every test except the archive** (a scoped run whose only pattern is
     the J20 look-ahead). Note: `… → every test (jest cannot hide tests_archive/ from --changedSince; add
     it to testPathIgnorePatterns)`. Safe and slow; one config line makes it fast again. (Open question 3.)
5. ptest's own dependency-recorded selection, the import graph and `[selection]` tiers do not apply to
   jest. `ptest --changed` rejects runner arguments as today.
6. Full triggers for jest, added to the built-in lists for this kind only: prefix `babel.config.`,
   basenames `.babelrc`, `.babelrc.json`, `.swcrc`. These change every transform and are not in Jest's
   dependency graph. (`jest.config.*`, `package.json` and the lockfiles are triggers already.)

## J7. Workers and shards

Jest reads no worker count from the environment. The only cap is `--maxWorkers`, and a CLI value
overrides the config (probes 3, 11 show the override rule for two other keys).

1. `jest_adapter.bound(config)` mirrors vitest's and returns `JestBound(limit)` or `None`:
   - `None` (exclusive command, whole machine, as `command` today) when `args`/`full_args` own the
     workers or the config (`--maxWorkers`, `-w`, `--runInBand`, `-i`, `--config`, `-c`, `--rootDir`,
     `--projects`, `--selectProjects`, `--ignoreProjects`), when the version is unreadable, or when the
     config's worker ceiling could live where ptest cannot read it;
   - the readable case: at most one config source at the root (`jest.config.*`, or the `jest` key of
     `package.json`), comments stripped with the shared `_strip_comments`; no `projects`, no `preset`
     other than J7.2's list, no config-like import, no spread of a package binding; `maxWorkers` absent
     (limit `None`) or one literal integer 1–9999 (the limit). A percentage string, an expression, or
     the word in any other form is unknown.
2. Wrappers accepted as "sets no `maxWorkers`": the `next/jest` factory (`nextJest(...)` /
   `createJestConfig(...)`) and a `preset` whose literal value starts with `ts-jest`. **Both are held
   back until J22 item 1 confirms them on real installs**; unconfirmed, they are unknown (exclusive).
3. A bounded run gets the generated token `--maxWorkers=<min(grant, limit)>` and the capability
   `BOUNDED_NATIVE` with `JEST_CAPPED_NOTE` = `ptest caps Jest at the granted workers (--maxWorkers);
   ptest does not own Jest selection or per-test results`. An exclusive run gets no generated worker
   token and `JEST_EXCLUSIVE_NOTE` = `Jest runs as one exclusive command (node
   node_modules/jest/bin/jest.js); ptest does not own Jest workers, selection or per-test results`.
4. The project's own lower ceiling is kept, never raised. That is why "unknown" means exclusive: a
   generated `--maxWorkers` would override a ceiling ptest could not see.
5. `operations.py` and `cli.py` stop naming vitest for this decision: they ask the adapter
   (`bound`, `DECISION` per adapter). No behaviour change for vitest.
6. **Shards.** `--shard=i/n` exists in 29 and 30 and combines with patterns (probe 12); an empty shard is
   `No tests found`, exit 1. ptest generates no shard token in 0.12 (no ptest runner is sharded locally
   today). A `--shard` in `args` is the project's own: the run works, and J17 refuses it for optimize.

## J8. Exit status

Jest exits 0 or 1. Probe 8: failed tests, a suite that failed to load, a config syntax error, a throwing
config, an unknown test environment, two config sources, an unrecognised option, no tests found and an
unmet coverage threshold are **all exit 1**.

1. 0 → passed. Any other status → failed, with Jest's status as `runner_exit_code`, unchanged. ptest
   parses no Jest output and does not guess the cause; Jest's own text is on the terminal untouched.
   The `next:` action follows the existing rule for a failed runner (`fix-failures`).
2. Signals, deadlines and incomplete runs follow the existing rules of every kind.
3. A changed run with nothing related exits 0 (J6); ptest reports it as a pass of that scoped run.

## J9. Timeouts and stalls

1. The compound deadline is computed as for vitest: `timeout_s`/`full_timeout_s`, else history, else the
   static test count (J12.3), else 600 s. Jest's own `testTimeout` is the project's.
2. No post-test stall detection (pytest only). Probe 13: a test that leaves a server open makes Jest
   hang after its summary on both versions; under ptest that run ends at the deadline, incomplete,
   never as a pass. ptest does not add `--forceExit`. `ptest help run` gains one sentence:
   `jest: a run that hangs after its summary has open handles; find them with --detectOpenHandles`.
3. `--watch`/`--watchAll` cannot be configured (J2).

## J10. Coverage on request

1. `--cov` adds the project's `[runner] coverage_args` to the runs where C2–C4 of
   `2026-10-11-optional-coverage.md` add them for pytest. For jest they are appended after
   `full_args`. A fresh config holds `["--coverage"]`.
2. **The project's thresholds are kept.** ptest generates no `--coverageThreshold` outside an optimize
   measuring run (J16). A threshold that is not met makes Jest exit 1 with every test passed (probe 11),
   and that is the run's result: the coverage gate is Jest's own.
3. A jest project with empty `coverage_args` prints pytest's line, `coverage not configured — add
   [runner] coverage_args to <config>`, and runs without coverage. `coverage not supported for <kind>`
   stays for vitest, go, cargo and command.
4. A run whose ptest-owned argv holds `--coverage` or `--collectCoverage` (not `=false`) is narrated
   `· coverage` (C11). No coverage evidence or proof is claimed (C5–C7 stay pytest's).
5. Reports land where the project says (`coverageDirectory`, default `coverage/`). ptest does not
   redirect them outside a session.

## J11. Verbose

`-v` in ptest's option position appends `--verbose` for jest. Never `-v`: Jest refuses it on both
versions (`Unrecognized option "v"`, exit 1; probe 8).

## J12. ptest's own view of a Jest project

1. **Test files.** `optimize_ids.JEST_TEST_FILE_RE` = the name pattern `.(test|spec).(ts|tsx|js|jsx|
   mts|cts|mjs|cjs)$` (0.11's vitest pattern), plus any file with one of those extensions below a
   `__tests__/` directory. Jest 29's default `testMatch` knows only `[jt]sx?`; 30 adds the `m`/`c`
   forms (probe 2).
2. **Candidates** (init smoke, doctor example): name pattern with `js|jsx|ts|tsx` only, not under
   `node_modules/`, not hidden archive content. `__tests__/` files without the name pattern are not
   candidates (they may be helpers).
3. **Static count:** the vitest `it(`/`test(` count over the same suffixes.
4. `impact._is_code_file`, `source._is_non_input_output` (nested `node_modules`), the `node_modules`
   exemption of `doctor_fix`, `executability` (launcher must be node; entry missing; `parallel: inside
   jest (its own workers)`), `project_facts._RUNNERS`, `recommendations` and the `cli.py` runner set
   treat jest as they treat vitest.
5. `policy_facts`/`policy_render`: `jest coverage thresholds: not inspected` beside the vitest line
   (name match on `jest.config.*` only; configs are code and are never opened there).
6. `deterministic_items`, `checklist`, `recommendations` texts that explain vitest's native changed mode
   gain the jest sentence: `Jest has no ptest-owned per-test selection; bare ptest delegates to native
   --changedSince REF`.
7. `review_context`/`agent_assessment`: no Jest config parser in 0.12. A jest project gets the generic
   review context, with `jest.config.*` and `package.json` cited as config files.

## J13. No reuse of a native Jest full run

`vitest_full`-style certification is not ported. A Jest config is code in nearly every project, so the
vitest rule ("no config file at all") would certify almost nothing. A green `ptest --full` is the gate
result for `next:`; it is never a `verified` record, and `reuse = true` changes nothing for jest.

## J14. Guide, help, doctor and skill text

1. `docs/ptest-agent.md` and the packaged copy: `Never invoke pytest, vitest, jest, \`npm test\`, …`.
   The skill descriptions and one-line rules in `agent_rules.py` gain `jest` the same way. The guide
   hash moves: the 0.11 texts join the "previous managed" lists and the golden doctor hashes are
   re-pinned, as in every guide change.
2. `ptest help`: the `--runner` lists (J3.6); `-v … also forwards -v to pytest/vitest and --verbose to
   jest`; the J9.2 sentence; `ptest help optimize`: `runners: pytest, vitest and jest (vitest and jest:
   whole test files only)`.
3. `resources/recipes/tests.md`: unchanged (its vitest example is syntax both runners share).

---

# Part B — Jest in `ptest optimize`

## J15. Capabilities

One new registry entry, `optimize_facts_jest.FACTS`. `SUPPORTED` gains `JEST`.

| Capability | jest | Note |
|---|---|---|
| `times` | yes | one whole-millisecond number per test, **including `beforeEach`/`afterEach`** (probe 4) |
| `lines` | yes | J19 |
| `archive` | yes | J20: full runs by argv; changed runs need the project's config |
| `deps` | **no** | R8 applies as written |
| `test_rows` | **no** | whole files only, R10 |
| `advice` | **no** | R12 applies as written |
| `scoped_reference` | **yes** | R11 applies as written |

Refusal text (replaces R2.4; still exit 2, `fix-command`):
`optimize supports pytest, vitest and jest (this project runs <kind>)`.

## J16. Generated controls in a session

`adapters/jest.py` gets `GeneratedControls` and `GENERATED`, shaped like 0.11's vitest pair, with the
same path validation. Tokens are never part of `args`, the compatibility record or any stored config.

| When | Generated |
|---|---|
| the archive must be hidden and the run would otherwise carry no path pattern (any run, session or not) | the pattern `-- ^(?!(?:<R>/\|(?:\.\./)*)tests_archive/)` (J20) |
| a session is active in this checkout (any phase, full or scoped) | `--reporters=default` `--reporters=<S>/ptest-jest-reporter.cjs`, plus env `PTEST_JEST_REPORT=<S>/times-<32 hex>.json` |
| phase `before` or `after`, a full run with no caller scope, `--cov` asked | `--coverage` `--coverageReporters=json` `--coverageDirectory=<S>/jcov-<32 hex>` `--coverageThreshold={}` |

1. **Thresholds.** `--coverageThreshold={}` from argv removes every project threshold for that run,
   global and path-keyed alike, on both versions (probe 11). No `--config` overlay is needed, and unlike
   vitest no residue is left. R7.5's line stays as the guard for any other red-with-no-failed-test run.
2. In a measuring run the four tokens **replace** `coverage_args` (they are not appended twice).
3. **Coverage scope is the project's** (`collectCoverageFrom`, `coveragePathIgnorePatterns`, the
   provider). ptest injects none of them. `scope_caveat` is true: the R7.4 line is printed.
4. **Paths.** Fresh names from `secrets`, directly below `<S>`. Jest does **not** empty
   `coverageDirectory` (probe 11), but ptest still creates a dedicated empty directory per run.
5. **Terminal output.** CLI `--reporters` replaces the config's list, so in a session the terminal
   reporter is `default`. Jest 30 alone would pick its `agent` reporter under an AI agent's environment
   (probe 10). This is the one visible difference and it exists only while a session is active.
6. The `--cov` line in a measuring run: `ptest: optimize: measuring coverage for the session (thresholds
   off)` (R4.5).
7. Clean-up, the `--start` sweep and the gate value of a run with these tokens: R4.6, R4.7.

## J17. `--start` checks

Static, exit 2. `start_refusal` returns the closed code; the lines:

| Condition | Line |
|---|---|
| a config that names `projects`, or `--projects`/`--selectProjects`/`--ignoreProjects` in runner args | `tell-user · optimize: jest projects are not supported` |
| a config that names `reporters` (comments stripped), more than one config source, or a config ptest cannot read | `tell-user · optimize: this jest config sets reporters, or cannot be read` |
| `args`/`full_args` hold a reporter, coverage, config or selection flag: `--reporters`, `--json`, `--outputFile`, `--coverage…`, `--collectCoverage…`, `--config`, `-c`, `--rootDir`, `--roots`, `--filter`, `--shard`, `--bail`, `-b`, `--testPathIgnorePatterns`, `--testNamePattern`, `-t`, `--changedSince`, `--onlyChanged`, `-o`, `--lastCommit`, `--onlyFailures`, `-f` | `tell-user · optimize: remove reporter/coverage/config/selection flags from runner args` |

1. The Jest version floor is J1.3; no coverage package check (both providers ship with Jest; probe 11).
2. `test_roots = ["."]` is not refused.
3. `start_notes` (advice, printed after a successful `--start`):
   `add "<rootDir>/tests_archive/" to testPathIgnorePatterns in the jest config before archiving (keeps
   bare ptest on changed tests)`, and R5.3's tsconfig/eslint line.
4. A config that hides `reporters` or `projects` behind an import or a wrapper is not refused; the
   missing report is caught as R6.5 says.

## J18. Per-test times and per-file overhead

1. **Reporter.** `resources/jest/ptest-jest-reporter.cjs`: CommonJS (loads whatever the project's module
   type; probe 10 loaded `.cjs` and `.mjs` from an absolute path outside the project on both versions),
   only `node:fs`, at most 80 lines. It implements **only** `onRunComplete(contexts, results)` and
   writes one JSON document to `process.env.PTEST_JEST_REPORT` when that is an absolute path. It never
   writes elsewhere and never throws into Jest: any error is written as `{"error": "<text>"}`. Copied
   into `<S>` fresh each run, mode 0600, byte-checked (R6.8).
2. **Document** (the prototype in the appendix is the contract): per file `path`, `failed`, `start`,
   `end`, `runtime`, `envStart`, and per test `titles` (`ancestorTitles` + `title`), `status`,
   `duration`. No failure texts, no console output, no coverage map.
3. **Ids, bounds, drop rules:** R6.1–R6.6 unchanged, with `jest_test_id` = `vitest_test_id`
   (`<file> > <titles…>`, whitespace folded, cut at 1024). `it.each` instances are separate ids
   (probe 4: `adds 1`, `adds 2`).
4. `call_s` = `duration` / 1000. Status `pending` (skipped) and `todo` have `duration` null: 0, never a
   target. `failed` → the id is failed. A file with `failed` true and no failed test (a suite that did
   not load; its `perfStats` are all zero, probe 8) → the bare file id is failed.
5. **Overhead is derivable** (probe 4). `wall` = `end` − min(`start`, `envStart` when present);
   `overhead_s` = max(0, `wall` − Σ `duration`) / 1000. Jest 30 reports the environment load before
   `start` (`loadTestEnvironmentStart`); Jest 29 has only `start`/`end`/`runtime`, and its `runtime`
   already includes it. The overhead holds environment start, module loading, setup files and
   `beforeAll`/`afterAll`. A file with zero `perfStats` gets none. File targets, the 2 s threshold and
   the shared 40-target cap: R6.7.
6. A hung run (J9.2) has written its report but is incomplete, so it is never `ready`.

## J19. Covered lines

1. Source: `<jcov dir>/coverage-final.json`. Both providers write the istanbul shape there, absolute
   paths as keys (probe 11). Rules and bounds: R7.1–R7.3, R7.6.
2. The reducer is shared: 0.11's vitest reducer moves to `optimize_istanbul.py` with the test-file rule
   as a parameter; the vitest facts delegate to it and their tests pass unedited. For jest, left out:
   `JEST_TEST_FILE_RE` matches (J12.1), `tests_archive/`, `node_modules/`.
3. Without `collectCoverageFrom`, Jest reports only files a test loaded. The R7.4 caveat covers it.

## J20. Hiding the archive from Jest

Jest has **no additive ignore flag**. Probe 3: `--testPathIgnorePatterns` on the command line *replaces*
the config's list (a config-ignored folder ran again), and `--filter` has two incompatible return
contracts across 29 and 30 (probe 14). ptest cannot read the config's list without running code. So:

1. **Full runs and every run with no path pattern:** one generated pattern,
   `^(?!(?:<R>/|(?:\.\./)*)tests_archive/)`. It matches every path except the archive, in both of
   Jest 30's match forms (absolute, and relative to a project's `rootDir`, including `../../` from a
   nested `rootDir`; probes 6, 15). The project's own `testPathIgnorePatterns` stays in force.
   Added exactly when `tests_archive/ARCHIVE.md` is a regular file and `.ptest.toml` does not claim the
   directory (`archive.ignore_dir`, unchanged).
2. **Scoped runs:** J5 patterns are anchored at `<R>/<path>`, so they cannot reach
   `<R>/tests_archive/…`. No extra token. (A caller who names a path inside the archive runs it: O10.3.)
3. **Changed runs:** see J6.4. "The Jest config visibly ignores the archive" means: a root config
   source (`jest.config.*` text with comments stripped, or the `jest` key of `package.json`) contains
   both `testPathIgnorePatterns` and `tests_archive`. A static, bounded, no-follow read. A false "yes"
   can only make an archived test run in a changed iteration (noise, never a missed test); a false "no"
   only costs time. The gate (`--full`) never depends on it.
4. If the literal scope tokens hold `--changedSince`, `--onlyChanged`, `-o` or `--lastCommit` while the
   archive must be hidden and the config does not ignore it, the run is refused, exit 2:
   `jest cannot hide tests_archive/ from <flag>; add it to testPathIgnorePatterns in the jest config`.
5. ptest's own view (`executability.iter_candidates`, `estimate_test_count`, impact) skips hidden archive
   paths for jest as R9.2 says for vitest.

## J21. Archive rules, yardstick, shared pieces

1. `optimize_ids.JEST_RULES` = `VITEST_RULES` with `runner="jest"`: rows are whole files, the same
   segment rules, the `.snap` rule (Jest's `__snapshots__/<file>.snap` layout is the same), the same
   left-slow grammar. A row id must match the **name** pattern; a file that is a test only by living in
   `__tests__/` cannot be a row in 0.12 (`row id is not a safe test id`).
2. Yardstick digest parts: launcher, `args`, `full_args`, `coverage_args`, `test_roots`; the bytes of
   `.ptest.toml`, `package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, every
   `jest.config.*`, `babel.config.*` and `.babelrc*` at the project root; the installed Jest version.
3. Shared readers move out of `adapters/vitest.py` into `adapters/node_project.py`: `package_version`,
   `_require_node_launcher`, `_read_config`, `_strip_comments`, `_project_root`. `adapters/vitest.py`
   re-exports the names its callers and tests use; no vitest behaviour changes.
4. R8 (no dependency data), R11 (scoped reference), R14 (monorepo, prune clock) apply to jest unchanged.
5. Recipe `resources/recipes/optimize.md`, one new section, at most 20 lines:

   **jest.** As vitest: rows are whole files, moved with their `__snapshots__/…snap`. First add
   `"<rootDir>/tests_archive/"` to `testPathIgnorePatterns`. Reasons: `duplicate-of <file>` or
   `tests-removed-code`. Run a target's file through ptest before editing it, then after. A test's time
   includes its `beforeEach`/`afterEach`. Speed-ups: fake timers (`jest.useFakeTimers`) instead of real
   waits; build read-only setup once in `beforeAll`; `/** @jest-environment node */` in a file that
   needs no DOM; `jest.mock` a heavy module the test does not exercise; render the smallest tree. Edit
   test files only. Never raise a timeout to pass.

## J22. Facts to confirm on a real install before fixtures freeze

The probe used plain CommonJS and the `node` environment. Before T1 and T4 freeze fixtures, the
orchestrator checks on the smoke checkout (J26 row 20) and records the result in this file:

1. `next/jest` and a `ts-jest` preset set no `maxWorkers` (compare `--showConfig` with and without
   `--maxWorkers`); otherwise J7.2 is dropped.
2. The reporter document under `jsdom`, a TypeScript config (`jest.config.ts`) and `next/jest`: same
   keys, overhead non-negative.
3. `--coverageThreshold={}` and the J20 pattern behave as in the probe with `next/jest`.

A fact that fails changes this spec before code is written.

**Recorded 2026-12-17** on `examples/with-jest` (Jest 29.7.0, `next/jest`, jsdom, `jest.config.js`):

1. Holds. `--showConfig` gives `"maxWorkers": 7` (cores − 1, Jest's default) without the flag and `3`
   with `--maxWorkers=3`; `next/jest` sets none, so J7.2 stays. The config is not statically readable,
   so ptest admits the run exclusively.
2. Holds for `next/jest` under jsdom: a whole optimize session read the reporter document (6 tests,
   per-file times). Not exercised: a TypeScript config (`jest.config.ts`); the example uses `.js`.
3. Holds: before and after runs with `--coverageThreshold={}` passed and compared covered lines; with an
   archived file present, scoped, full and changed runs left it out.

## J23. Out of scope

Playwright, Cypress, Mocha, Karma, `node --test`, Bun, Deno: not runner kinds, not planned here. Jest
below 29. Jest `projects` in optimize. Per-test archive rows and partial archiving. `__tests__/`-only
files as rows. A Jest config parser for doctor's review context. Reuse of a native Jest full run.
Post-test stall detection for Jest. Sharded local runs. Windows paths. ptest-owned related-test
selection for Jest. `react-scripts test`, `ng test`, `expo` wrappers (use `command`). No new config key,
so a test script's environment variables (`NODE_OPTIONS`, `TZ`) must be exported by the caller.

## J24. Guards (abuse and hostile input)

| Case | Rule |
|---|---|
| Hostile scope path (`..`, absolute, control characters, a 5 000-character path, regex text such as `.*`, `(?!x)`, `[a-z]`, `\|`, a trailing `$`) | `_scope_parts` rules first; then every regex character is escaped, so the token can only ever match itself. One table-driven test |
| Project root path with regex characters or spaces | escaped in `<R>`; the same table |
| A scope meant to reach the archive by pattern (`src`, which also names `tests_archive/src`) | anchored at `<R>/src/`: cannot match (J20.2) |
| Bare token, `--`, `--watch` in `args` | refused at config load (J2) |
| `args` that own workers or point at another config | exclusive command; no generated worker token (J7) |
| Hostile test title in the report (control characters, ANSI, markdown, `left-slow:`, megabyte title) | R18's row: ids are data, cut at 1024, printed through `render.terminal_text`, never part of a command or path |
| Report or coverage file names a path outside the project root, or with `..` | entry dropped (R6.3, R7.2) |
| Report file or coverage directory swapped for a link during the run | no-follow bounded read; the directory is removed entry by entry (R18) |
| The project's own reporter module would be lost by `--reporters` | visible `reporters`: refused at `--start` (J17); hidden: report missing → `report` (R6.5) |
| A project threshold fails the session's run | all thresholds are off for that run by one token (J16.1) |
| `PTEST_JEST_REPORT` set by the caller outside a session | no reporter is loaded outside a session, so nothing reads it |
| Symlinked `ARCHIVE.md`, symlinks in `tests_archive/` | never followed; no archive, no pattern (as today) |
| Archiving to hide a failure; coverage gaming | R10.4 and R18 unchanged |
| Two runs, two worktrees, a monorepo sibling at once | `<S>` is per checkout; every report name is fresh per run |
| A Jest config that executes code | ptest never loads it; only Jest does, in the run the user asked for |

## J25. Negative contracts

1. **pytest, vitest, go, cargo, command:** argv, environment, output, exit status, result documents and
   state files are those of 0.11.0. Only texts that list runner kinds change (J3.6, J14, J15).
2. **jest outside a session and without an archive:** the argv holds the project's tokens, at most one
   generated `--maxWorkers`, and J5 patterns. Nothing else.
3. ptest writes nothing inside a Jest project. Snapshots and `coverage/` are Jest's own output.
4. ptest never changes a Jest exit status, never hides Jest output, never retries a Jest run.
5. ptest never runs Jest to learn something (no `--showConfig`, no `--listTests`), never executes a
   project config, never needs the network or a model.
6. No new config key. `coverage_args` for jest is an existing key with a wider rule.
7. JavaScript shipped by ptest in 0.12: the one reporter file, loaded only while a session is active.
8. O15.1, O15.2, O15.4, O15.5 and R19.4–R19.5 hold for jest as written.

## J26. Acceptance

Expected values come from this spec and the probe record. ptest's own tests need no Node install: Jest
facts are tested from fixture files and from exact expected argv.

| # | Clause | Check |
|---|---|---|
| 1 | J1 | the registry has jest; version 28 and an unreadable version give the J1.3 line; `command` is untouched |
| 2 | J2 | a bare token, `--`, `--watch`, a non-coverage token in `coverage_args` are each refused at load with the J2 text; `--testTimeout=10000` loads |
| 3 | J3 | each evidence form detects jest; vitest + jest evidence yields both; the fresh config has the J3.3 values; the script advisory prints only for a non-`jest` script |
| 4 | J4 | exact argv for full, scoped and `--cov` runs; token order; missing entry message; generated tokens never in `args` or the compatibility record |
| 5 | J5 | table: directory, file, missing file, `.`, `app/[slug]/page.test.tsx`, a root with a space and a `+`; literal tokens after the first `-` stay typed; `--runTestsByPath` disables translation |
| 6 | J6 | bare changed → `--changedSince=<sha>` and engine `jest-changed`; folder scope → patterns, no `--changedSince`; archive without config ignore → look-ahead only, with the note; archive with config ignore → `--changedSince` |
| 7 | J7 | bounded: `--maxWorkers=min(grant, limit)`; each unknown form → exclusive and no token; a config `maxWorkers: 2` is never raised; vitest admission tests pass unedited |
| 8 | J8, J9 | exit 1 → failed with runner status 1; exit 0 → passed; no stall arming for jest |
| 9 | J10 | `--cov` appends `coverage_args`; no `--coverageThreshold` generated; empty `coverage_args` → the "not configured" line; vitest still prints "not supported" (existing pin stays green) |
| 10 | J11 | `-v` → `--verbose` for jest, `-v` for pytest and vitest |
| 11 | J12 | test-file rule table (29 and 30 forms, `__tests__/`); candidates skip the archive and `node_modules`; nested `node_modules` is tool output for jest |
| 12 | J15 | the capability table test has three entries; go, cargo, command get the new refusal text |
| 13 | J16 | each token row appears exactly under its condition; a measuring run replaces `coverage_args`; path validation refuses what R4.1 refuses |
| 14 | J17 | one case per row; `test_roots = ["."]` starts; the start notes print |
| 15 | J18 | fixture documents for 29 and 30: ids, `pending`/`todo` as 0, suite-failed-to-load → bare file id, overhead from both `perfStats` shapes, error and malformed documents → R6.5 line |
| 16 | J19 | fixture `coverage-final.json` from both providers reduces to the same lines; test files and the archive are left out; vitest reducer tests pass unedited |
| 17 | J20 | the look-ahead text is exact for a root with regex characters; it is added only with `ARCHIVE.md` and no claim; J20.4 refuses each flag; the static ignore check table (config text, `package.json` key, comment only → no) |
| 18 | J21 | `JEST_RULES` hostile-id table (R18's rows with `runner=jest`); yardstick keys; moved readers keep `test_vitest_adapter.py` green unedited |
| 19 | J24, J25 | the hostile-input tables; golden argv and output for pytest and vitest runs equal 0.11.0 |
| 20 | **Smoke: real Jest project** | `vercel/next.js` `examples/with-jest` (Next.js + `next/jest` + jsdom + Testing Library, `jest.config.ts`) at a pinned commit, fetched by sparse checkout into `~/worktrees/ptest/<tool>-jest-runner/smoke-with-jest/`, made its own git repository (`git init`, one commit), then `npm install`. Recorded: `ptest init` detects jest; `ptest --full` green; a scoped file and a scoped folder run exactly those files; an edit to one component makes bare `ptest` run its test through `--changedSince`; `ptest --full --cov` writes `coverage/`; `ptest -v` shows the worker decision; the J22 facts. Needs the user's go-ahead (network, `npm install`) |
| 21 | **Smoke: Jest optimize** | on the same checkout: `ptest optimize --start`, before, prune ("none clear" is a valid result on a small example), speed with one scoped reference pair, after, finish; then one archived file by hand to see J20 in a full run and J6.4 in a bare run. Needs the user's go-ahead |
| 22 | **Smoke: no regression** | ptest's own `ptest --full` gate (pytest), and one vitest run on a scratch vitest project, show 0.11.0 argv and output |
| 23 | Appendix | the probe record matches the fixtures |

The example is small, so row 21 proves the flow, not the value. A larger public Jest repository for
real timings is open question 2.

## J27. Build plan

One worktree per task under `~/worktrees/ptest/<tool>-jest-runner/<slot>`, branched from `main` after
0.11.0. Scoped `ptest` during a task; one `ptest --full` by the orchestrator at the end; then the smokes.

| Task | Owns | Depends on |
|---|---|---|
| **T0 confirm** (orchestrator) | the J22 record in this file | user go-ahead for the smoke checkout |
| **T1 kind and adapter** (barrier) | `contracts.py` (`RunnerKind.JEST`, `SELECTION_ENGINES`, `coverage_args` rule, first-class `test_roots` rule); new `adapters/node_project.py` (J21.3) and the re-exports in `adapters/vitest.py`; new `adapters/jest.py` (`prepare`, `bound`, `requires_exclusive`, J5 translation, J20 pattern and ignore check, `GeneratedControls`, `GENERATED`, tokens, env); `runners.py`; `config.py` (parse rules J2, detection and fresh config J3, kind-list text); `tests/ng/test_jest_adapter.py`, `test_jest_config.py`, `test_jest_scope_patterns.py` | — |
| **T2 execution wiring** | `operations.py` (`-v` token per kind, allowed kinds, adapter-owned bound decision, `_coverage_config` and the `--cov` line for jest, static count); `cli.py` (status capability, the `jest` impact routes and notes, runner set); `impact.py` (kind `jest`, J6.6 triggers); `progress.py`; `source.py`; `tests/ng/test_jest_operations.py`, `test_jest_changed.py` | T1 |
| **T3 own view and doctor** | `executability.py`, `init_smoke.py`, `project_facts.py`, `policy_facts.py`, `policy_render.py`, `doctor_fix.py`, `deterministic_items.py`, `recommendations.py`, `checklist.py`, `review_context.py` and `agent_assessment.py` (config names only); `tests/ng/test_jest_executability.py`, additions to the doctor tests | T1 |
| **T4 optimize facts** | `optimize_ids.py` (`JEST_RULES`, `JEST_TEST_FILE_RE`, `jest_test_id`); `optimize_facts.py` (`SUPPORTED`, `facts_for`); new `optimize_istanbul.py` and the delegation in `optimize_facts_vitest.py`; new `optimize_facts_jest.py`; new `resources/jest/ptest-jest-reporter.cjs`; `optimize.py` (refusal text); fixtures `tests/ng/fixtures/optimize_jest/`; `tests/ng/test_optimize_facts_jest.py`; the pins of the old refusal text | T1 |
| **T5 session acceptance** | `tests/ng/test_optimize_jest_session.py`, additions to `test_archive_invisible.py`; any gap found in `optimize_run.py`/`optimize_cmd.py`/`archive.py` (after 0.11 they name no runner, so none is expected) | T1–T4 |
| **T6 words and version** | `help.py`, `agent_rules.py`, `docs/ptest-agent.md` and its packaged copy, `resources/recipes/optimize.md`, `docs/changelog.md` (`## 0.12.0`), `pyproject.toml` (version, package data for `resources/jest/`), golden doctor hashes, `test_help.py`, `test_optimize_docs.py` | — (texts are in this spec) |

**Barrier:** T1 lands and is reviewed first; it freezes the adapter's public names and the
`GeneratedControls` shape. T2, T3, T4 and T6 then run in parallel. T5 is last. No file has two owners.

**Tests that pin behaviour that must not change** (run unedited unless noted):

- `test_vitest_adapter.py`, `test_vitest_generated_controls.py`, `test_vitest_full_reuse.py`,
  `test_vitest_full_identity.py`, the exact vitest argv tests in `test_operations.py`: vitest.
- every `test_optimize_*.py` and `test_archive*.py` of 0.11, except the pins of
  `optimize supports pytest and vitest` (new text, J15).
- `test_pytest_generated_controls.py`, `test_coverage_on_request.py` (including
  `coverage not supported for vitest`): pytest and `--cov`.
- `test_next_action.py`, `test_contracts.py`, `test_acceptance.py`: the `next:` grammar; no new command
  shape is added.
- Pins that change by design: the `--runner` choice texts, the "no … project found" text, the help
  topic lines of J14.2, the guide hashes (J14.1).

---

## Appendix — probe record (2026-12-16, executed)

Scratch npm projects under `/tmp/claude-1000/s/442480425504/scratchpad/jprobe/` (`j29`, `j30`: nested
describes, passing, failing, skipped, todo, `it.each`; `c29`, `c30`: coverage and thresholds; `p29`,
`p30`: a two-project config), outside every repository. **Jest 29.7.0 and 30.5.2**, Node 26.15.0, plain
CommonJS, `testEnvironment: 'node'`, run with `npx --no-install jest`. Every item was true on **both**
versions unless it says otherwise.

1. **Entry.** `node_modules/jest/bin/jest.js` exists in both.
2. **Default `testMatch`.** 29: `**/__tests__/**/*.[jt]s?(x)`, `**/?(*.)+(spec|test).[tj]s?(x)`.
   30: the same with `?([mc])` before `[jt]s`.
3. **`--testPathIgnorePatterns` replaces the config's list.** Config: `['/node_modules/', '/skipme/']`.
   With `--testPathIgnorePatterns=/tests_archive/` the config-ignored `skipme/ignored.test.js` was
   listed again. The space form is greedy: `--testPathIgnorePatterns /a/ /b/` took both tokens.
4. **Reporter results** (`onRunComplete(contexts, results)`):
   - `results`: `numFailedTests`, `numFailedTestSuites`, `numRuntimeErrorTestSuites`, `success`,
     `testResults[]`, … (16 keys, identical in both).
   - `testResults[]`: `testFilePath` (absolute), `numFailingTests`, `failureMessage`, `testExecError`,
     `perfStats`, `testResults[]`.
   - `perfStats`, 29: `start`, `end`, `runtime`, `slow`. 30 adds `loadTestEnvironmentStart/End`,
     `setupFilesStart/End`, `setupAfterEnvStart/End`; in 30 `loadTestEnvironmentStart` is **before**
     `start` and `runtime` = `end − start`. Same file: 29 `runtime` 258 ms; 30 `runtime` 197 ms plus
     47 ms of environment load.
   - assertion results: `ancestorTitles` (describe chain, no file), `title`, `fullName`, `status`,
     `duration` (whole ms; 0 for a fast test), `failureMessages`, `location` (null), … 30 adds
     `startAt`, `failing`, `retryMessages`.
   - `it.skip` → status `pending`, duration null. `it.todo` → `todo`, null. `it.each` → `adds 1`,
     `adds 2`. Whitespace in a title is kept (`is   slow`).
   - A test with a 60 ms `beforeEach`, a 10 ms body and a 30 ms `afterEach` reported 105–107 ms: the
     hooks are **inside** `duration`. A `beforeAll` is not; it is only in the file's wall time.
   - Overhead is derivable: file with an 80 ms `beforeAll` and 7–8 ms of tests: wall − Σ = 250 ms (29),
     190 ms + 47 ms env (30).
   - Defining `onTestFileResult` suppresses the older `onTestResult` call in both; `onRunComplete`
     alone has everything.
5. **Positional patterns are regexes on absolute paths, case-insensitive.** `src/nested` listed
   `src/nested/fail.test.js`, `src/nestedmore/more.test.js` **and**
   `tests_archive/src/nested/fail.test.js`. `app/[slug]/page.test.js` listed `app/s/page.test.js` only.
   The anchored, escaped forms `^<R>/src/nested/` and `^<R>/app/\[slug\]/page\.test\.js$` listed exactly
   the intended files.
6. **Jest 30 also matches the rootDir-relative path.** A pattern matches when it matches the relative
   path or the absolute path (`@jest/pattern` `TestPathPatternsExecutor.isMatch`). So
   `^(?!<R>/tests_archive/)` and `^(?!.*/tests_archive/)` hide the archive on 29 but **not on 30**.
   `^(?!(?:<R>/|(?:\.\./)*)tests_archive/)` hides it on both, also with `--shard` and with projects.
7. **Changed selection.** In a git repository: `--changedSince=<sha>` with nothing changed → exit 0,
   `No tests found related to files changed since "<sha>"`. After editing `src/math.js` → only
   `src/math.test.js`; an untracked new test file is included. `--onlyChanged` and
   `--findRelatedTests src/math.js` gave the same file. **With any positional pattern,
   `--changedSince` is ignored**: nothing changed, yet the pattern's tests ran (a failing test ran,
   exit 1). With `--findRelatedTests`, positionals are files, not patterns. An archived copy of a
   related test **is** selected by `--changedSince` unless the config's `testPathIgnorePatterns`
   names the archive; with `'<rootDir>/tests_archive/'` in the config it is not.
8. **Exit codes: 0 or 1, nothing else.** Exit 1 for: a failed test; a test file with a syntax error
   (`numFailedTests` 0, `numFailedTestSuites` 1, `numRuntimeErrorTestSuites` 1, `testExecError` set,
   `perfStats` all 0); a config syntax error; a throwing config; an unknown `testEnvironment`
   (`● Validation Error`); two config sources (`● Multiple configurations found`, also
   `jest.config.js` + a `jest` key in `package.json`); an unknown option (`● Unrecognized CLI
   Parameter`); no tests found; a missing `--runTestsByPath` file; an unmet coverage threshold.
   `-v` is not "version": `Unrecognized option "v"`, exit 1. `--passWithNoTests` turns "no tests" into 0.
   30 rejects `--testPathPattern` (renamed `--testPathPatterns`); **29 silently accepts the unknown
   `--testPathPatterns=math` and runs everything**. ptest uses positionals, never either flag.
9. **Array options are greedy even with `=`.** `--reporters=default --reporters=<path> <pattern>` and
   `--reporters default <pattern>` both took the pattern as a reporter module (exit 1). A pattern
   placed before the options, or after `--`, is safe.
10. **Reporter loading and environment.** `--reporters=default --reporters=<absolute path>` loads a
    `.cjs` and a `.mjs` reporter from outside the project; the reporter runs in Jest's main process and
    sees `process.env`. With no reporter flag, **Jest 30 picks its `agent` reporter when an AI agent's
    environment variable is set** (`AI_AGENT`, `CLAUDECODE`, `CODEX_SANDBOX`, … in `@jest/core`), else
    `default`; 29 has no such reporter (`--reporters=agent` would fail there).
11. **Coverage.** `--coverage --coverageReporters=json --coverageDirectory=<abs>` writes only
    `<abs>/coverage-final.json`; keys are absolute source paths with `path`, `statementMap`, `s`,
    `fnMap`, `f`, `branchMap`, `b` (babel provider; `--coverageProvider=v8` adds `all` and writes the
    same shape). The directory is **not** emptied: a sentinel file survived. Nothing else is left in
    the project. `collectCoverageFrom` from the config stays in force (a never-loaded file appeared
    with zero counts). With config thresholds `{ global: {lines: 100, branches: 100},
    './src/math.js': {functions: 100} }` the run is red, exit 1, with every test passed
    (`numFailedTests` 0, `numFailedTestSuites` 0, `success` false). **`--coverageThreshold={}` on the
    command line makes the same run green**, path-keyed threshold included.
12. **Workers and shards.** `--maxWorkers=2` shows as `globalConfig.maxWorkers: 2` in `--showConfig`.
    `--shard=1/2` and `--shard=2/2` split the pattern's files; a shard with no file is "No tests
    found", exit 1.
13. **Open handles.** A test that leaves an HTTP server listening: Jest prints its summary, the reporter
    document is written, and the process does not exit (killed by `timeout` after 8 s).
14. **`--filter`.** The module receives the test paths. 29 expects `{filtered: [{test: path}]}`; 30
    builds `new Set(filtered)` and compares with path strings, so the 29 shape selects nothing on 30.
15. **Projects.** `projects: [{rootDir: 'packages/a', roots: [..., '<rootDir>/../../tests_archive']},
    {rootDir: 'packages/b'}]`: `--showConfig` has `configs[]` (one per project) and
    `globalConfig.projects`; `--listTests` prints one absolute path per line (`--json`: one JSON array),
    all projects together; the J20 pattern hid the archive on both, the absolute-only form did not on 30.
16. **`--runTestsByPath`.** A file works; a directory is "No tests found", exit 1.

Prototype reporter used by the probe (T4 hardens it to J18.1; the document below is the contract):

```js
'use strict';
const { writeFileSync } = require('node:fs');
class PtestJestReporter {
  onRunComplete(_contexts, results) {
    const out = process.env.PTEST_JEST_REPORT;
    if (typeof out !== 'string' || !out.startsWith('/')) return;
    try {
      const files = [];
      for (const f of results.testResults) {
        const p = f.perfStats || {};
        files.push({
          path: f.testFilePath,
          failed: f.numFailingTests > 0 || Boolean(f.testExecError) || Boolean(f.failureMessage),
          start: p.start ?? null, end: p.end ?? null, runtime: p.runtime ?? null,
          envStart: p.loadTestEnvironmentStart ?? null,
          tests: f.testResults.map(t => ({
            titles: [...t.ancestorTitles, t.title], status: t.status, duration: t.duration ?? null })),
        });
      }
      writeFileSync(out, JSON.stringify({ version: 1, failedTests: results.numFailedTests,
                                          failedFiles: results.numFailedTestSuites, files }));
    } catch (e) { try { writeFileSync(out, JSON.stringify({ error: String(e) })); } catch {} }
  }
}
module.exports = PtestJestReporter;
```

Its document for one file on Jest 30.5.2 (times in ms; on 29 `envStart` is null):

```json
{
 "version": 1, "failedTests": 1, "failedFiles": 1,
 "files": [
  {
   "path": "<root>/src/math.test.js", "failed": false,
   "start": 1797445914997, "end": 1797445915141, "runtime": 144, "envStart": 1797445914994,
   "tests": [
    {"titles": ["math", "add", "adds"], "status": "passed", "duration": 0},
    {"titles": ["math", "add", "adds 1"], "status": "passed", "duration": 1},
    {"titles": ["math", "add", "adds 2"], "status": "passed", "duration": 0},
    {"titles": ["math", "add", "is   slow"], "status": "passed", "duration": 121},
    {"titles": ["math", "skipped one"], "status": "pending", "duration": null},
    {"titles": ["math", "todo one"], "status": "todo", "duration": null},
    {"titles": ["top level"], "status": "passed", "duration": 1}
   ]
  }
 ]
}
```

Not probed, and marked where the spec leans on it: `jsdom`, TypeScript configs, `next/jest`, `ts-jest`,
Babel transforms, Jest 27/28, pnpm layouts (J22, J1.3).

## Decided by the user (2026-12-16)

1. **Jest floor: 29.** Jest 29 and 30 are supported; older majors are refused with the clear line and keep
   the `command` kind.
2. **Smoke project: `vercel/next.js` `examples/with-jest` only**, sparse-cloned and installed in a
   worktree under `~/worktrees/ptest/`. No larger repository; the optimize smoke proves the flow, not
   timings.
3. **Bare `ptest` after archiving: the simple rule** (J6.4, J20.3). Every test runs until the project's
   Jest config ignores `tests_archive/`, and ptest tells the user to add it. ptest never runs Jest to
   plan (J25.5 stands).
4. **`--ci` in the gate: yes.** `ptest init` writes `full_args = ["--ci"]` for jest (J3.3), so full runs
   use `--ci` and iteration runs keep Jest's default.
5. **`__tests__/` files as archive rows:** only `*.test.*`/`*.spec.*` files can be rows in 0.12 (J21.1),
   as the spec proposes; the orchestrator took this default.
