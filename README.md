# ptest

**Run only the tests your change reaches — locally, in parallel, safely next to
other runs.**

ptest is a local-first test coordinator for pytest, Vitest and Jest projects,
and runs Go (`go test ./...`) and Cargo (`cargo test --tests`) suites too. It sits in front of your test runner and:

- **runs the tests your edit reaches**, found from `git diff` and a static
  import graph — no coverage run, no baseline, no setup step;
- **understands monorepos**: a Python API, a React app and a CLI in one
  repository, each with its own runner and config;
- **coordinates concurrent runs** (you, your editor, three coding agents) with
  a machine-wide slot scheduler, so parallel test runs queue instead of
  fighting over CPU, ports and databases;
- **refuses to lie**: a run that cannot prove its result (sources changed
  mid-run, a plugin took over execution) ends `incomplete`, never `passed`;
- **teaches coding agents** how to test: `ptest init` installs short guidance
  for Claude Code, Codex, OpenCode and Gemini.

No cloud account, model API or remote service is needed to run tests.

```text
$ ptest
ptest: server · changed since last green run (93843fe, 23s ago): tests/fullon_credentials/unit/test_backend_switch.py → 1 of 608 test files (1 direct · 0 via importers)
============================== 7 passed in 2.43s ===============================
ptest: passed · 7 tests · 6.6s
ptest: api · no changes
ptest: web · no changes
ptest: total · passed · 6.6s · gate at spec end
```

---

## Install

### One line (macOS and Linux)

```sh
curl -fsSL https://raw.githubusercontent.com/Avocado-Blockchain-Services/ptest/main/get.sh | sh
```

The script detects your OS and CPU, downloads the matching release bundle,
verifies its SHA-256, and installs it to `~/.local/ptest` with a `ptest`
command in `~/.local/bin`. The bundle carries every wheel it needs; nothing
else is fetched from PyPI.

Requirements:

| Need | Why | If missing |
| --- | --- | --- |
| [uv](https://docs.astral.sh/uv/) | builds ptest's private virtualenv | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| CPython 3.11–3.14 | ptest's runtime | the installer asks uv for one, and installs 3.13 with uv if none is found (the macOS system `python3` is too old) |
| `curl`, `tar` | download and unpack | preinstalled on macOS and most Linux |

If `~/.local/bin` is not on your `PATH`, add it:

```sh
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc   # or ~/.bashrc
```

Supported platforms: Linux x86_64 and aarch64 (glibc 2.28+), macOS arm64
(Apple Silicon) and x86_64. Linux is what ptest is developed and verified on.
The macOS bundles are built and validated from the same sources, but have not
yet been verified end to end on real macOS hardware; please open an issue if
anything misbehaves there. Windows is not supported.

### Update, pin a version, remove

```sh
ptest update                   # install the latest release (verified, side by side)
ptest update --check           # only report whether a newer release exists
ptest update --version 0.3.3   # a specific version, older ones included

# or with the one-liner (pin with PTEST_VERSION)
curl -fsSL https://raw.githubusercontent.com/Avocado-Blockchain-Services/ptest/main/get.sh | PTEST_VERSION=0.3.3 sh

ptest --version
ptest uninstall --self     # remove the installation (run ptest uninstall in a repo first to clean it)
```

ptest looks for a newer release at most once a day (2 s network limit,
cached in the state directory; offline means no notice). At a terminal it
asks `ptest 0.3.8 is available (you have 0.3.7). Update now? [Y/n]`, then
runs your command on the new version. Without a terminal (agents, CI,
pipes) it prints `ptest: update available: 0.3.8 (installed 0.3.7) — run: ptest update`
and carries on. Running ptest processes keep their version, so updating is safe
mid-work. `PTEST_NO_UPDATE_CHECK=1`, a truthy `CI`, and `-q` turn the check
off. From a source checkout ptest says `installed from source; update it with git pull`.

### Manual install (air-gapped, audited)

Download `ptest-VERSION-OS-ARCH.tar.gz` and its `.sha256` from the
[releases page](https://github.com/Avocado-Blockchain-Services/ptest/releases),
then:

```sh
sha256sum -c ptest-0.3.3-linux-x86_64.tar.gz.sha256     # macOS: shasum -a 256 -c
tar -xzf ptest-0.3.3-linux-x86_64.tar.gz
./ptest-0.3.3/install.sh                               # or: --dest /absolute/path
```

See [docs/installation.md](docs/installation.md) for the offline
`--wheelhouse/--manifest` form and workspace-local setups.

---

## Quick start

```sh
cd your-repo
ptest init          # detects runners, writes .ptest.toml, offers agent guidance
ptest               # after each edit: runs the tests your change reaches
ptest --full        # once, at the end of the spec or chain
```

Bare `ptest` runs the tests your change reaches:
changes since the last green run (or, before the first green run, since your
branch left the default branch). No baseline or coverage step is needed.
Run `ptest --full` once, at the end of the spec or chain, before merging into a local branch. Run `ptest --full --cov` once, before pushing to origin.

At the end of the spec or chain, before merging, bring the base branch into your branch, run `ptest --full`,
fix and rerun until it is green, then fast-forward the base branch. For pytest
projects a green full gate is shared by every checkout of the project, so
`ptest --full` on the fast-forwarded base prints
`already verified at <sha> in <worktree>` and runs nothing. It must match the
commit, source digest, config and selection policy; installed dependencies are
not compared (the tracked lockfile stands in for them), and a failed or
unfinished full run on the same tree in any checkout withdraws it. When a
pytest full gate cannot reuse a green run it says why on one line
(`ptest: full gate runs: <reason>`), for example gitignored paths that count as
test inputs: `ptest doctor --fix` declares them, or list those tests never
read in `[selection] non_input_outputs` and those they read in `ignored_inputs`.
A worktree's symlinked `.env` may be declared as an output; edits to it then
need `ptest --full --again`.

Vitest can also reuse a verified whole-suite full command, including native
`--maxWorkers=100%`. It preserves the configured command and runner output;
it does not claim a pytest inventory or coverage baseline. Reuse compares
current source, configuration, policy and native Node/Vitest dependency bytes.
Initial qualification supports npm/package-lock installations without native
Vite/Vitest config files. pnpm, executable configs, narrowed commands,
no-test acceptance and uncertain runtime evidence run normally without
earning reusable proof.
A failed or incomplete full rerun withdraws the corresponding proof, including
across worktrees; an older delayed success cannot restore it.

`ptest init` looks at the repository, detects pytest/Vitest/Jest/Go/Cargo projects
(including several in one monorepo), writes a `.ptest.toml` per project, and
reports what it found:

```text
$ ptest init --dry-run
ptest init preview · your-repo

  api  pytest
  web  vitest
```

Run init again at any time; it is idempotent and never rewrites files you
edited. Commit the `.ptest.toml` files.

---

## The five commands

Always run ptest from the repository root.

| You want | Command |
| --- | --- |
| After each edit: the tests your change reaches, whole repo | `ptest` |
| The changed tests under one folder only | `ptest api/tests` |
| One file or one test — always runs it | `ptest api/tests/test_billing.py` · `ptest api/tests/test_billing.py::test_tax` |
| Every test under one folder | `ptest --full api/tests` |
| The integrated gate, once at the end of the spec or chain | `ptest --full` |
| The coverage gate, once before pushing to origin | `ptest --full --cov` |

Any path routes to the nearest `.ptest.toml`, so every sub-project works the
same way: `ptest web/src`, `ptest --full launchpad`, `ptest server/tests/unit`.

### Coverage on request

Coverage costs time on every run it measures (two to three times the test
time on a pytest suite with xdist), so ptest measures it only when asked.
Put the pytest-cov options in `.ptest.toml`:

```toml
[runner]
coverage_args = ["--cov", "--cov-report", "term"]
```

`--cov` adds them to one run, with the project's `fail_under` gate on a full
run: `ptest --full --cov` is the coverage gate, run once before pushing to origin. `ptest` and `ptest <path>`
never measure coverage unless you pass `--cov`; a partial run with `--cov`
reports coverage but never applies the whole-suite gate. Only pytest-cov
options are accepted there (`--cov`, `--cov-report`, `--cov-config`,
`--cov-branch`, `--cov-fail-under`, `--cov-context`). `ptest doctor --fix`
moves `--cov` options out of `args`/`full_args` for you; options left in
`args` still measure every run. A green `--full` without coverage never
stands in for `--full --cov`. Declaring coverage (in `args` or
`coverage_args`) puts a pytest project in the full mode; only measuring it
became optional.

Jest projects take `coverage_args` too, with Jest's own options (every token
starts with `--coverage` or `--collectCoverage`, e.g. `["--coverage"]`); the
gate is Jest's `coverageThreshold`. Vitest projects have no `coverage_args`:
`--cov` there says coverage is not supported.

### Slow suite: `ptest optimize`

`ptest optimize` is a guided cleanup of a slow suite: the coding agent archives
clear duplicate tests and speeds up the slowest ones while ptest measures
covered lines before and after. It works on pytest, Vitest and Jest projects.
After a full run ptest says when it is worth it
(`ptest: slow tests: 41 of 57 min could be saved …`); only you start it
(`ptest optimize --start`, optionally `--budget <hours>`, default 4; in a
monorepo name the child first). It can take all night.

A session moves through phases: before (measure with `ptest --full --cov`),
prune (archive clear duplicates), speed (one attempt at each slow target),
after (measure again and compare covered lines), finished. `ptest optimize`
shows where it stands; `--done prune`, `--done speed` and `--abort` move or
end it, and every command ends with one `ptest: next:` line for the agent.

ptest never edits or deletes a test. Archived tests move with `git mv` into
`tests_archive/`, listed in `tests_archive/ARCHIVE.md`, for you to review; the
archive is never run, selected or counted as a change. On Vitest and Jest
projects the rows are whole test files (`*.test.*`/`*.spec.*`, snapshots move
with them), and a target's time counts as faster only while its file still
has the bytes that were measured. A Jest project needs
`<rootDir>/tests_archive/` in `testPathIgnorePatterns` before `--start`.
The recipe the agent follows is `ptest guide optimize`; the syntax is
`ptest help optimize`.

### Reuse without coverage

In the full mode a clean `ptest --full` records a baseline, so a repeat on the
same code says `already verified` in seconds, an unchanged monorepo child is
skipped, and a fast-forward merge of a green tip is not rerun. A pytest project
that declares no coverage gets the same with one line:

```toml
[runner]
reuse = true
```

The full mode is stricter than the normal one: it refuses conftest code that
changes which tests run or how the exit status is decided, and it counts
gitignored files as test inputs until they are listed in `[selection]
non_input_outputs` or `ignored_inputs`. `graphify-out`, `.ruff_cache` and
`.mypy_cache` at the project root need no entry (since 0.6.4), unless the
config names them; `ptest doctor --fix` drafts the rest: tagged caches as
outputs, anything else as inputs, and it names `.env` files for you to decide.
If it refuses a project, the end line
says `fix the cause above or remove reuse = true from .ptest.toml`. ptest 0.6.2
and older reject the key, so everyone running the repository needs 0.6.3 or
newer. `ptest doctor` suggests it; `doctor --fix` never sets it.

### Examples

```sh
# edited api/app/billing.py
ptest
# ptest: api · changed since last green run (a1b2c3d, 4m ago): app/billing.py → 3 of 212 test files (1 direct · 2 via importers)

# nothing changed since the last green run
ptest
# ptest: no changes vs HEAD — nothing to test

# only look at one area
ptest api/tests/unit
# ptest: api · no changes under api/tests/unit — nothing to test

# run one test, no matter what changed
ptest api/tests/test_billing.py::test_tax

# the whole web suite
ptest --full web

# the final gate over every project
ptest --full
```

Useful flags:

| Flag | Effect |
| --- | --- |
| `-v` | ptest's scheduling/setup detail, and a verbose runner |
| `-q` | silence ptest's own lines (errors still print) |
| `--again` | with `--full`: rerun even if these exact inputs already passed, here or in another checkout of the project |
| `--timeout 2700` | run deadline in seconds (default: from history, else estimated from the test count); for a lasting change set `[runner] timeout` / `full_timeout` in `.ptest.toml` |
| `--workers N` | lower this run's workers below the project's own count (ptest prints a line saying so) |
| `--queue-timeout S` | give up waiting in the queue after S seconds (default 4 hours) |

Plain `ptest` and `ptest --full` need none of these: workers come from the
project (xdist `-n`, `[runner] workers`) and the machine-wide queue shares the
load. The agent guide tells coding agents never to add them on their own.

---

## How "the tests your change reaches" works

1. **What changed.** Changes since the last green run of that project
   (its commit plus any uncommitted work); before the first green run,
   changes since the merge-base with your default branch. Only a run that
   covers the whole project counts as green here (bare `ptest`,
   `--changed`, `--full`); a passing folder or file run leaves changes
   outside it to be tested.
2. **Noise is ignored.** Docs, build output (`build/`, `dist/`,
   `node_modules/`, caches) and non-code files outside source/test areas do
   not trigger tests.
3. **Who imports it.** For pytest, a static AST import graph maps each
   changed file to the test files that import it, directly or through other
   modules. Package `__init__.py` re-exports count, because Python executes
   them.
4. **When to widen.** Lockfiles, `conftest.py`, pytest/ptest config and
   declared `full_triggers` run the whole project's suite, as does a change
   that reaches more than 70% of the test files (`full_ratio`; `full_ratio` and `MAX_SELECTED` apply only to the static engine).
5. **Vitest** projects delegate to `vitest run --changed <base>`.
6. **Jest** projects delegate to `jest --changedSince <base>`.

Untouched projects in a monorepo print `<project> · no changes` and run
nothing.

## Dependency-recorded selection

Once a project has a full run behind it, ptest records which code, data and
fixture each test actually depends on, and a changed run executes only the
tests whose dependencies changed — down to single tests inside a file:

```toml
[selection]
dynamic = false  # opt out of dependency-recorded selection (default true)
```

For pytest projects an iteration run (bare `ptest`, `ptest --changed`) splits
the reached tests into two tiers. Tests the change is certain to matter for
run now; tests reached only through a guess (shared import-time state, data
files, static reach) are deferred to the gate, the one `ptest --full` at the
end of a spec or chain. The end line names them, for example
`ptest: passed · 2 tests · deferred 18 (shared import-time state via
app/models.py) · <t> · gate at spec end`. The gate runs the deferred tests and
learns which of them really depend on a change (learned observers), so later
iteration runs promote exactly those.

Two optional `[selection]` keys tune this:

- `observers`: literal test-path prefixes (no globs). Every test in a
  matching file is an observer of every path: an iteration run whose change
  touches import-time state runs it now instead of deferring it.
- `ambient_fingerprint`: an argv list (no shell) for a read-only, hermetic
  command whose output says whether ambient state changed. It runs once per
  recorded run with a fixed 60 s timeout and capped output. Observer
  promotion then becomes conditional: an unchanged output keeps those tests
  deferred, a changed or absent output (failure, timeout) runs them.

Adding either key changes `.ptest.toml`, which costs one full re-seed.

## Monorepos

The root `.ptest.toml` declares the children; each child has its own config:

```toml
# .ptest.toml (repository root)
version = 2

[monorepo]
children = ["api", "web"]
```

```toml
# api/.ptest.toml
version = 1
project_id = "291b6f5e961ca600b86c8a5f688f1a21"

[runner]
kind = "pytest"
launcher = ["uv", "run", "--locked", "--no-sync", "python"]
args = []
full_args = []
test_roots = ["tests"]          # what --full runs: pytest testpaths, or every folder holding tests
workers = 1
lifecycle = "cooperative-process-group"
# stall_timeout = 120  # pytest: end a run whose tests finished but whose processes stay idle; 0 disables
# reuse = true         # pytest: full mode without coverage, so a repeat --full can say "already verified"

[setup]                         # runs first when required paths are missing or the lockfile changed
argv = ["uv", "sync", "--locked"]
required_paths = [".venv/bin/python"]
network = true
lifecycle_scripts = true

[selection]
enabled = true                  # graph selection for bare `ptest`
full_triggers = []              # extra files that force the whole suite
non_input_outputs = [".venv"]   # outputs that never count as source changes
full_ratio = 0.7
# observers = ["tests/test_snapshot.py"]          # pytest: literal prefixes; their tests run on import-time changes
# ambient_fingerprint = ["python", "-m", "app.fp"] # pytest: argv, no shell, 60 s; unchanged output keeps observers deferred
```

`ptest init` writes these; `ptest doctor --fix` updates older configs (turns
on selection, widens `test_roots` that miss test files, adds missing output
exemptions) without touching values you tuned.

---

## Worktrees and clones

Commit the ptest files (`.ptest.toml` files, `docs/ptest-agent.md`, the
managed block in `AGENTS.md`/`CLAUDE.md`, provider skills): linked git
worktrees and fresh clones only receive committed files.

In a linked worktree whose main checkout holds a `.ptest.toml`
at the same path, ptest refuses with `config-uncommitted` (exit 2) instead
of running: stop, ask the user to commit the config on the base branch, or,
if it is already committed there, to update this branch from it, and
never run `ptest init` there. `ptest init --from-main` copies the main
checkout's config verbatim as a temporary stopgap that may go stale; the
fix is still a commit on the base branch. Delete the copied file(s) before
updating the branch. `--from-main` cannot be combined
with `--runner` or `--child`.

A run warns once on stderr when its config is not committed
(`ptest: .ptest.toml is not committed — new worktrees won't have it`), and
`ptest doctor` lists uncommitted ptest files the same way. A successful
`ptest init` ends by listing the files to commit.

---

## Reading the output

ptest narrates on stderr in `ptest:` lines; your runner's output is untouched.

Every run ends with exactly one final line, `ptest: next: <action> [command] · <reason>`
(also under `-q`), that says what to do. Until it prints, the run is not over.

| Action | Meaning |
| --- | --- |
| `continue` | keep working; green or deferred is iteration only, the spec's gate runs the rest |
| `fix-failures` | fix the code under test, then run the command shown |
| `fix-setup` | fix the setup cause named, then run the command shown |
| `fix-command` | the command or config was wrong (exit 2); correct it |
| `rerun-once` | ptest could not prove the result; rerun the same command once, alone |
| `report` | the same outcome repeated, or only a person can judge it; stop and report |
| `run` | run exactly the command shown (`ptest doctor --fix`, `ptest release <run_id>`) |
| `tell-user` | stop and tell the user (for example `config-uncommitted`) |

`--result-json` carries the same decision as `next_action`. The other lines:

| Line | Meaning |
| --- | --- |
| `changed: <path> → N of M test files` | the tests your change reaches |
| `changed: <path> (+N files) → T tests in F of M files (dynamic · …)` | dependency records selected the tests your change reaches |
| `changed: <path> (+N files) → N of M test files (static: <reason> · D direct · V via importers)` | the static fallback selected the tests your change reaches |
| `changed: <path> → no tests affected: R tests reach these changes and already passed on this code` | the change reaches no new tests (exit 0) |
| `ptest: selection audit: N failing tests would not have been selected — they now run whenever a change statically reaches them` | a full run pinned failing tests to static reach |
| `changed → full suite: <reason>` | this run *is* the full suite (trigger file, too many affected tests, selection off) |
| `no changes … — nothing to test` | nothing to run (exit 0) |
| `waiting for N slots …` / `waiting: <reason>` | queued behind other ptest runs (the reason names what holds it); it starts by itself |
| `setup: uv sync --locked (first run)` | declared setup is running |
| `passed · N tests` / `failed · …` | the verdict |
| `deferred N (<reason>)` · `nothing to run now` · `no tests needed` | the change may reach N tests this iteration run did not run; they stay deferred until the gate runs them, so never run `ptest --full` during a task to clear the count |
| `gate at spec end` / `gate at spec end (no gate recorded)` | the one gate runs once, at the end of the spec or chain |
| `full suite (<reason>)` | this iteration run had to run everything |
| `coverage gate still owed before pushing to origin: ptest --full --cov` | the full run passed without `--cov`; run it once before pushing to origin |
| `selection gate: ran N previously deferred tests · F failed · O observers learned` | a full run ran tests earlier iteration runs deferred |
| `coverage not configured — add [runner] coverage_args to …` | `--cov` had nothing to add there; the run went ahead without coverage |
| `incomplete (exit 70)` + reason | ptest could not prove the result; rerun once, report if it repeats |
| `post-test-stall: tests finished but runner processes stayed idle …` | tests finished, processes hung in teardown/shutdown (exit 70); stack dumps printed above — rerun once alone, report a repeat with the dump; lasting change: `[runner] stall_timeout` in `.ptest.toml` (default 120, `0` disables, `0` or `10..86400`, no CLI flag) |

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | passed (or nothing to test) |
| 1 | tests failed |
| 2 | usage or config error |
| 70 | incomplete: the result could not be proven |
| 75 | queue or coordinator unavailable |
| 124 | timeout (`--timeout` raises it) |
| 130 | cancelled (Ctrl-C prints only `cancelled`) |

---

## Parallel runs and setup

- **pytest + xdist**: when the project's pytest config enables xdist
  (`-n 4`, `-n auto`), ptest requests that many slots and runs the granted
  number of workers; a single slot runs serially. Without xdist, runs are
  serial.
- **Vitest 3 and later**: ptest bounds Vitest to the granted slots through
  its environment (`VITEST_MAX_WORKERS`/`_THREADS`/`_FORKS`) and runs it
  alongside other runs. It asks for the project's `workers` when above 1,
  else half the machine, never more than a literal `maxWorkers`,
  `maxThreads`, `maxForks`, `fileParallelism: false` or single-fork setting
  in the Vitest config; `--workers N` lowers that. Worker settings ptest
  cannot read statically, `--config`/`--pool`/worker flags in the args,
  Vitest 3 workspaces, or an unknown Vitest version keep one exclusive
  `vitest run` that reserves the whole machine. Suites that share a fixed
  port or database across worktrees should declare a `[resources] locks`
  name so their runs never overlap.
- **Jest 29 and later**: Jest reads no worker count from the environment, so
  ptest passes `--maxWorkers=<n>`: the granted slots, never more than a
  literal `maxWorkers` in the Jest config. That needs a plain config ptest
  can read (one `jest.config.*` or the `jest` key of `package.json`, with no
  `projects`, `preset` or imported config). Worker or config flags in the
  args, a `preset`, a wrapper such as `next/jest`, or any config ptest cannot
  read keep one exclusive Jest run that reserves the whole machine.
- **Many runs at once**: every ptest on the machine shares one slot budget.
  Extra runs queue instead of oversubscribing the CPU, and the waiting line
  says why: slots (`waiting for 2 slots (1 of 8 free)`) or what really holds
  the run (`waiting: an exclusive run holds the whole machine`, the job limit,
  a held lock, the same checkout, or earlier queued runs). A run that itself
  needs the whole machine says
  `waiting: this run needs the whole machine; 2 runs are still active`.
- **Setup** runs before the tests when its required paths are missing or its
  lockfile changed, and is skipped otherwise. `ptest init` picks it from the
  project:

  | Project has | Setup |
  | --- | --- |
  | `uv.lock` | `uv sync --locked` |
  | `pyproject.toml` / `setup.py` / `requirements*.txt`, no lock | `uv venv` + `uv pip install` of the project and its test deps (from a requirements file, an extra or dependency group naming pytest, or Poetry dev deps) into `.venv` |
  | `pnpm-lock.yaml` / `yarn.lock` / `bun.lock` / `package-lock.json` | `pnpm install --frozen-lockfile` / `yarn install --frozen-lockfile` (`--immutable` on Yarn 2+) / `bun install --frozen-lockfile` / `npm ci` |

  A bare folder of tests with no package manifest uses the `python` on your
  `PATH`.

### Holding the whole machine for one command

```sh
ptest exclusive -- make check      # queues for every slot, then runs it alone
ptest exclusive --timeout 1800 -- ./scripts/gate
```

`ptest exclusive -- <command>` waits its turn in the same first-come queue as
test runs, then runs the command with no other ptest work beside it. The
command is the literal argv after `--` (no shell, no ptest options), its
output streams live, and its exit code is yours. Run it inside a git checkout,
for non-interactive commands only. `ptest help exclusive` has the details.

---

## pytest plugin compatibility

Supported: pytest 8.x and 9.x, pytest-xdist 3.5 or newer 3.x (parallel runs),
pytest-cov 5 to 7 with coverage 7 (parallel coverage, needed only for runs
that measure coverage).

Installed pytest plugins run as normal (pytest-django, hypothesis,
pytest-asyncio, pytest-benchmark, pytest-codspeed, schemathesis, ...): they
are the project's own declared test dependencies. Your own `conftest.py` may
filter collection, clean up at session end, and observe tests (timing,
logging), including hooks re-exported from your own helper modules.

Plugins that re-run or distribute tests change what "passed" means and are
refused: pytest-rerunfailures, flaky, pytest-retry, pytest-flakefinder,
pytest-repeat, pytest-forked, pytest-parallel (and pytest-xdist outside the
parallel tier). A hook that comes from neither your checkout nor an installed
package is refused too.

A refusal names the hook and how to run without it:

```text
unqualified pytest execution hook is not owned by the serial grant (pytest_pyfunc_call from pytest_custom.plugin) · add "-p no:custom" to [runner] args in .ptest.toml to run without it
```

---

## Coding agents

```sh
ptest init --agents claude,codex      # or: all, none
```

installs `docs/ptest-agent.md` (the rules: the five commands, the
`ptest: next:` actions, test-quality rules), a managed block in
`AGENTS.md`/`CLAUDE.md`, and a `ptest` skill per agent
(`.claude/skills`, `.agents/skills`, `.opencode/skills`, `.gemini/skills`).
When a new ptest ships newer guidance, `ptest` says
`agent guidance is outdated — run ptest rules --apply to update`. With no
prompt, that rewrites the older ptest guide and skills in place and, as
always, adds the ptest reference to instruction files that lack it.
`ptest init` without a terminal only rewrites the older guide and skills,
never instruction files. Neither installs a new skill or touches one you
edited.

### Writing tests: guidance and the optional stricter policy

The installed guide has a short "Writing tests" section for every agent:
each test names its oracle (a spec clause, a bug report, deliberately pinned
behavior, or an invariant), a bug fix starts with a failing test that
reproduces the bug, input that crosses a trust boundary gets one table-driven
hostile-input test, and tests are never added only to raise coverage. The
project's existing coverage gate stays as it is: a floor, not a target.
`ptest guide tests` prints the full checklist (anti-patterns, the test
budget, pytest and vitest examples); plain `ptest guide` includes it too.

A stricter stance is opt-in. It adds `docs/ptest-test-policy.md` and one
reference line to the managed block in `AGENTS.md`/`CLAUDE.md`/`GEMINI.md`:

```sh
ptest init --test-policy                # install it with init, no prompt
ptest init --no-test-policy             # skip the question; never removes a policy
ptest rules --test-policy               # preview only, writes nothing
ptest rules --apply --test-policy       # install it in an initialized repository
```

On a terminal, `ptest init` asks once, right after the agents question (or
when `--agents ...` is given), "Also install the stricter test policy?"
(default No) and lists the exact files it would change; only `y` or `yes`
accepts. It never asks, and never installs, in CI, with a pipe, with
`--json`, with `--dry-run`, or when no agents are chosen. The two flags
cannot be combined. `--test-policy` and `rules --apply --test-policy` print
which files will change before writing anything, and list any line in your
instruction files that names a coverage percentage; ptest never edits those.

Once installed, the policy stays: `rules --apply` keeps it current, and
`ptest init` without a prompt rewrites an older unedited policy file in place
but never touches your instruction files. A policy file you edited is never
overwritten (ptest stops with an error rather than replace it). To opt out,
run `ptest uninstall`, which removes an unedited policy file and the reference
line, or edit the block and delete the file by hand.

`scripts/agent_eval.py` checks that models actually follow the guidance: it
builds a scratch monorepo with the installed guidance, asks 10 scenarios
(`evals/agent-usage/scenarios.toml`) and scores the answers.

```sh
.venv/bin/python scripts/agent_eval.py --dry-run
.venv/bin/python scripts/agent_eval.py \
  --subject 'haiku=claude -p --model haiku {prompt} --add-dir {repo} --allowedTools Read Glob Grep'
```

---

## Doctor: is the suite safe to run in parallel?

```sh
ptest doctor --offline     # static scan, sends nothing
ptest doctor --fix         # apply config updates (no prompts, no model)
ptest doctor               # asks consent, then a bounded model review
```

Doctor looks for what breaks parallel and repeatable test runs: global cache
flushes, database cleanup without ownership, fixed ports, shared fixture
mutation, live network targets, wall-clock sleeps. It writes cited findings
to `recommendations.md`. The model review uses your own Claude Code or Codex
CLI account (default models Codex `gpt-6-sol`, Claude `opus`; override with
`--review-model`), makes one initial call per checklist item plus at most one
bounded verification, and covers only the cited source. Findings are
hypotheses to verify, not a certificate. `ptest help doctor` has the details.

After the grid, doctor prints a **Test policy** section. It is static and
read-only: it sends nothing to any provider, writes no config, and changes no
checklist row, readiness, score or JSON field. It reports, per project, the
coverage gate you already have (coverage.py and pytest-cov settings, as
written), whether branch coverage is on, omit patterns, how many lines are
marked `pragma: no cover`, and instruction-file lines that name a coverage
percentage, with plain-words risks and a copyable suggestion. Vitest and Vite
coverage thresholds are reported as not inspected, because those configs are
code and doctor never runs or opens them. Doctor reports no measured coverage
rate. The same section is added to `recommendations.md` after an online run.

---

## State, privacy, uninstall

- Per-machine state (scheduler, history, review cache) lives under your user
  state directory. To keep it elsewhere, set an absolute
  `PTEST_STATE_DIR` outside any repository; use the same value everywhere you
  want shared limits.
- `ptest uninstall` removes what ptest set up in a repository (`.ptest.toml`
  files, managed guidance including an unedited test policy file, this
  checkout's state). Files you edited are kept.
  It prints the plan first; `--dry-run` changes nothing.
- `ptest uninstall --self` removes the installation.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `ptest: command not found` | add `~/.local/bin` to `PATH` |
| `uv is required` during install | install uv, open a new shell, rerun the one-liner |
| `selection is off in .ptest.toml` | `ptest doctor --fix` |
| `--full` runs fewer tests than plain pytest | `ptest doctor --fix` widens `test_roots` |
| `waiting …` for a long time | `ptest status` shows who holds the machine; `waiting: …` names the blocker |
| `incomplete (exit 70)` / `changed-during-run` | something wrote into the source tree during the run; the message names the path class (tracked, untracked, ignored) |
| a plugin is refused | it re-runs or distributes tests: add `-p no:<name>` to `[runner] args` |
| tests fail with `ModuleNotFoundError` for an optional dependency | ptest installs the test deps only; add the extra to `[setup] argv` (e.g. `--all-extras` or `--extra azure` for `uv sync`) |
| `ptest: update available: …` | `ptest update` (safe while other runs are active) |
| `jest is not installed yet` / `vitest is not installed yet` | a fresh checkout has no `node_modules`: run the project's install (`npm ci`) first |
| `ptest optimize --start` refused on a Jest project | add `"<rootDir>/tests_archive/"` to `testPathIgnorePatterns` and commit it |
| `ptest: slow tests: …` | advice for you: `ptest optimize --start` when you can leave it running |

Every command has help: `ptest help`, `ptest help run`, `ptest help init`,
`ptest doctor --help`.

---

## Developing ptest

```sh
git clone https://github.com/Avocado-Blockchain-Services/ptest && cd ptest
uv sync --locked --extra test
.venv/bin/ptest                         # the changed tests
.venv/bin/ptest tests/ng/test_impact.py
.venv/bin/ptest --full                  # ~9,400 tests, parallel, ~8 minutes
```

Releasing (maintainers):

```sh
# bump version: pyproject.toml, src/ptest/contracts.py, uv.lock, version tests,
# the doctor golden hashes in tests/ng/test_agent_assessment_contract.py, docs/changelog.md
.venv/bin/python scripts/export-schemas.py --check
.venv/bin/ptest --full --cov
git tag -a vX.Y.Z -m "ptest X.Y.Z" && git push origin main vX.Y.Z
uv build --wheel --out-dir /tmp/dist
scripts/build-release-assets.py --ptest-wheel /tmp/dist/ptest_ng-X.Y.Z-py3-none-any.whl \
    --version X.Y.Z --out /tmp/assets
gh release create vX.Y.Z /tmp/assets/* --verify-tag --title "ptest X.Y.Z" --notes-file notes.md
```

`get.sh` always installs the release marked *latest*.

More: [installation](docs/installation.md) · [security](docs/security.md) ·
[support matrix](docs/support-matrix.md) · [changelog](docs/changelog.md).

## License

[MIT](LICENSE)
