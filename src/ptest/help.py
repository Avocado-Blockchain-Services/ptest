"""Single source of truth for static task-oriented help text.

Pure string constants only: no config inspection, no filesystem writes, no
subprocess, no network, no model APIs. Every ``ptest help`` route renders
from here so the overview, ``ptest help <topic>``, and
``<command> --help`` can never drift apart.
"""
from __future__ import annotations

_OVERVIEW = """ptest: local-first test coordinator. No cloud account, model API, or remote service required.

Getting started:
  ptest init [--runner pytest|vitest|jest|go|cargo] [--agents codex,claude] [--dry-run]
  ptest help agents               # self-contained agent workflow

Running tests from the repository root:
  ptest                           # default loop: tests your change reaches (changes since the last green run; no baseline needed)
  ptest api/tests                 # changed tests under one folder only
  ptest api/tests/test_x.py       # one file (or file::test): always runs it
  ptest --full api/tests          # every test under one folder
  ptest --full                    # integrated gate, once at the end of the spec or chain (add --cov before pushing to origin)
  ptest -- -k slow                # literal runner tail, standalone v1 only (see ptest help run)

Inspect and review:
  ptest where                     # checkout identity and runner summary
  ptest status                    # queued/active leases and limits
  ptest plan                      # full-execution preview; single-project v1 only
  ptest history                   # committed run summaries; single-project v1 only
  ptest register                  # registration preview
  ptest doctor                    # consented CLI review; use --offline for static-only
  ptest guide [TOPIC]             # render bundled repair guide text or one recipe
  ptest rules [--apply] [--test-policy]  # preview agent guidance
  ptest uninstall                 # remove what ptest set up (see ptest help uninstall)
  ptest update                    # install the latest release (see ptest help update)
  ptest release <run_id>          # free a stuck run's slots (see ptest help release)
  ptest optimize                  # guided cleanup of a slow suite; only the user starts it (see ptest help optimize)
  ptest exclusive -- <command>    # run a command holding the whole machine (see ptest help exclusive)

Local state:
  PTEST_STATE_DIR=/absolute/path  # config, coordination, history, review cache
  Parent must exist and be owned/non-writable by others; existing state must be 0700.
  Use one value across projects to share limits. Explicit --fixture-domain wins.
  PTEST_REMOTE=fake               # development only: simulated remote ptest --full; exit 79, never a real green
  PTEST_REMOTE_FAKE=pass          # its scripted outcome: pass, fail:<i>, lost:<i>, hang:<i>, delay:<s>

Machine output:
  --json on init/register/where/status/history/plan/doctor/update; guide is text-only.

Discover commands:
  ptest help <topic>              # init register where status history plan doctor guide rules run agents uninstall update release exclusive optimize
  ptest <inspection-command> --help  # e.g. ptest doctor --help
  ptest --help | -h               # this overview

Examples:
  ptest init --agents codex,claude --json
  ptest tests/test_example.py
  ptest --full
  ptest doctor"""

_INIT = """ptest init: create .ptest.toml after bounded validation. Writes config (and guidance unless --dry-run).

Syntax:
  ptest init [--runner pytest|vitest|jest|go|cargo]
             [--child NAME --runner KIND]...
             [--agents none|all|claude,codex,opencode,gemini]
             [--test-policy | --no-test-policy]
             [--dry-run] [--reveal-command] [--json]
             [--from-main]
             [--doctor | --no-doctor]
             [--reviewer auto|claude|codex|opencode]
             [--allow-model-review] [--review-timeout SECONDS]
             [--review-model MODEL] [--review-concurrency 1..8]
             [--smoke | --no-smoke]

Notes:
  --dry-run previews without writing. --json is non-interactive (never
  prompts) and emits the init document. Without --agents/--json on a TTY,
  init asks which agents to install guidance for (default: all). --child pairs declare
  monorepo children; each --child requires a following --runner. Omit
  --runner to autodetect (including multi-child monorepos). command is not
  a usable init --runner choice: it requires an explicit pre-authored
  configuration. --agents installs guidance only and is separate from
  model-review consent. After successful initialization, --doctor requests
  the review offer and --no-doctor suppresses it. Review flags cannot be
  combined with --json or --dry-run. --review-model (or PTEST_REVIEW_MODEL)
  overrides the requested default model; --review-concurrency 1..8 (default 4)
  bounds parallel model calls. After init, --smoke runs one small real
  test per project through the scoped runner, --no-smoke skips it, and a
  TTY asks once naming the files. --dry-run and --json never run smoke;
  a smoke failure keeps the written config and the exit status. Declared
  setup never runs silently: a TTY is asked once per project before its
  smoke test, and non-interactive smoke skips with the setup command.
  Fresh pytest configs enable change selection, so bare ptest runs only
  the tests a change reaches with no coverage or baseline step; existing
  configs are never rewritten (ptest doctor --fix turns selection on).
  --test-policy also installs the stricter test policy
  (docs/ptest-test-policy.md plus one reference line in the managed
  instruction block); --no-test-policy only suppresses the prompt and
  never removes an installed policy. Without either flag, a TTY init
  asks once (default No), right after the agents question or when
  --agents is given. It never prompts with --json, --dry-run, CI, a
  pipe, --agents none, either flag, or when a policy is already
  recorded. The two flags cannot be combined or repeated.
  In a linked git worktree whose main checkout holds a `.ptest.toml`
  at the same path, init refuses with `config-uncommitted`:
  worktrees only receive committed files, so the fix is to commit the
  config on the base branch, or, if it is already committed there, to
  update this branch from it. `--from-main` copies the main checkout's
  config verbatim as a temporary stopgap that may go stale; it cannot be
  combined with `--runner` or `--child`. A successful init ends by
  listing the files to commit: worktrees and clones only get committed
  config."""

_REGISTER = """ptest register: static registration preview. Read-only, never writes.

Syntax:
  ptest register [--json]

Reports initialized versus preview, the proposed runner, and required actions."""

_WHERE = """ptest where: static checkout identity, runner capability, and command summary. Read-only.

Syntax:
  ptest where [--json] [--reveal-command]

--reveal-command prints the literal launcher command to stderr only, labelled
unredacted-command-disclosure; it is never persisted and never appears on stdout."""

_STATUS = """ptest status: queued/active lease counts and effective limits. Read-only.

Syntax:
  ptest status [--json]"""

_HISTORY = """ptest history: committed run summaries and obligations. Read-only; requires a single-project v1 configuration.

Syntax:
  ptest history [--json] [--limit 1..200 (default 20)]

Unavailable on a root v2 dispatcher. Test/file filters are not supported
in this slice; a filter argument fails closed instead of reporting an
empty result."""

_PLAN = """ptest plan: static full-execution preview. Read-only; requires a single-project v1 configuration.

Syntax:
  ptest plan [--json] [--base VALUE]

Static preview only: unavailable on a root v2 dispatcher. Selection stays
disabled pending a verified execution identity."""

_DOCTOR = """ptest doctor: consented bounded CLI review by default, offline static inspection, or an explicit live probe.

Review syntax (default mode):
  ptest doctor [--reviewer auto|claude|codex|opencode]
               [--allow-model-review] [--json]
               [--review-timeout 10..900] [--scope PATH]
               [--review-model MODEL] [--review-concurrency 1..8]

Offline static syntax (never launches a provider or writes a report):
  ptest doctor --offline [--json] [-q | --quiet] [--scope PATH] [--max-entries N]
               [--max-files N] [--max-file-bytes N] [--max-total-bytes N]

Fix syntax (never runs a model review; static plan plus guarded write):
  ptest doctor --fix [--offline] [--dry-run] [-v]

Probe syntax (EXECUTES tests and setup; not a static inspection; single-project v1 only):
  ptest doctor --probe --scope S [--repeat 1..5 (default 2)]
               [--workers 1..64 (default 2)]
               [--attempt-timeout 1..120 (default 30)]
               [--no-setup] [--result-json PATH]

Notes:
  Doctor also prints a static read-only Test policy section after the grid,
  naming coverage gates, omit patterns, pragma counts, and conflicting
  instruction lines for you to review; it sends nothing to any provider,
  writes nothing, and changes no score or JSON field.
  Offline static inspection prints one progress line per project to stderr on a
  TTY; -q/--quiet suppresses it.
  Without an explicit concrete --reviewer, default review on a TTY lists the
  qualified installed reviewers in a stable order: one is used directly, while
  two or more are offered once by number (an empty, invalid, out-of-range, or
  EOF answer declines the review). It then discloses the
  selected provider and asks for invocation-local consent. It sends bounded
  source text using your existing provider account; provider or account costs
  may apply, and ptest cannot perfectly detect secrets. Declining the offer
  runs offline static output.
  In automation, provide both --reviewer PROVIDER and --allow-model-review;
  --reviewer auto never selects a provider without an interactive TTY.

  Claude and Codex are qualified reviewers. OpenCode is not supported
  because its free tier refuses tool-free runs (HTTP 403 FreeTierError).
  Selecting an unqualified provider, or auto finding only unqualified
  providers, fails closed with provider-unqualified. Normal test execution
  remains local and model-free.
  --json emits the versioned review document. Offline --json emits the
  same document kind built from static facts only: items ptest cannot
  decide offline are unknown with a reason.

  --fix diffs each `.ptest.toml` against the config ptest would write
  today plus deterministic fixes (stale `-n 0`, setup extras/groups,
  a `[selection]` draft under coverage, and `--cov` options moved from
  [runner] args/full_args to coverage_args) and applies the diff directly:
  the --fix flag itself is the consent, and --dry-run shows a short
  per-key summary only (`-v` shows the full diff). Writes are atomic,
  never follow
  symlinks, fail closed on concurrent edits, keep unmanaged settings
  byte-identical, and are idempotent. Model-review findings about test
  code are never applied.

  Each model-assessed checklist item receives one initial review call.
  Every valid model reply, including satisfied and not-applicable, receives
  one independent verification call; no reply gets a second verification.
  Timing, selection and parallel execution items use ptest's own facts with
  no model call. Default requested models are Codex gpt-6-sol and Claude
  opus. --review-model (or PTEST_REVIEW_MODEL) overrides the requested model;
  normal provider qualification still applies. --review-concurrency 1..8
  (default 4) bounds parallel calls. Consent discloses the requested model
  and maximum initial-plus-verification call count. Reviews cite opaque IDs
  for automatically selected source units and assess only representative,
  reachable evidence in the supplied scope. A decisive caller or cleanup
  path omitted from the units remains unknown. Citations appear in
  recommendations.md.

  Full model review disclosure: the selected provider may receive bounded
  source text from the reviewed project using your existing account.
  Provider or account costs may apply. ptest cannot perfectly detect
  secrets in source. Excluded from review: secrets/private files, agent
  instructions/configuration, dependency environments, caches,
  coverage/build outputs, generated/minified files, and .ptest private
  runtime state. Use --offline for the static doctor instead.

  Parallel pytest: a pytest project whose checked-in config enables xdist
  runs one worker per granted slot (``-n N`` requests N slots; ``-n auto``
  requests the machine's slot count; ``ptest --workers W`` caps it). The
  scheduler grants what is free and the run serializes with ``-n 0`` when
  only one slot is granted or xdist cannot be verified; ``-n 0`` in
  [runner] args opts out of parallel runs. Coverage (--cov) runs in
  parallel under xdist when the project environment holds the qualified
  pytest-cov/coverage pair, and serially otherwise.

  --probe requires --scope and a single-project v1 configuration, cannot
  combine output modes or static scan limits, and probe options require
  --probe. A root monorepo supports static doctor, not live --probe. Probing
  executes configured setup/tests, may use configured services/network, and
  requires deliberate authorization with safe isolation. Never infer
  readiness from an unknown or incomplete static scan: a clean or truncated
  scan is never a pass."""

_GUIDE = """ptest guide: print the bundled local repair guide. Read-only except for --write.

Syntax:
  ptest guide [TOPIC]
  ptest guide --write PATH

Text only: guide accepts no --json. TOPIC prints exactly one packaged
recipe; an unknown TOPIC fails and lists the valid topics. --write
exports to one exclusive new file resolved from the project root;
existing files are never overwritten. TOPIC and --write cannot combine."""

_RULES = """ptest rules: preview (default) or install repository-local agent guidance.

Syntax:
  ptest rules [--apply] [--test-policy]

Without --apply nothing is written. Rules always works at the repository
root, wherever you run it. --apply adds references to existing
instruction files, creating AGENTS.md only if none exist (plus
docs/ptest-agent.md), and refreshes the ptest skills already installed
here; it never installs a new per-agent skill (use init --agents) and
never overwrites one you edited. --test-policy previews (without
--apply) or installs the stricter test policy (docs/ptest-test-policy.md
plus one reference line in the managed instruction block); an installed
policy is honoured even without the flag. Failures roll back guidance
writes. Rules accepts no --json."""

_UNINSTALL = """ptest uninstall: remove what ptest set up, keeping your work.

Syntax:
  ptest uninstall [--yes] [--dry-run] [--json] [--self]

Removes the repository `.ptest.toml` files (root and declared monorepo
children), ptest-managed guidance (docs/ptest-agent.md,
docs/ptest-test-policy.md when ptest installed it unchanged, the managed
block in either variant in AGENTS.md/CLAUDE.md/GEMINI.md, managed
provider skills), the un-edited recommendations.md report, and this
checkout's private state (its history, setup records, and scheduler
rows). Files you edited are kept and reported as kept (edited);
symlinks, unbalanced marker blocks, and anything outside the repository
root are never touched and reported as skipped.

The full plan prints first, grouped by action (remove, kept (edited),
skipped). Skipped entries are informational and exit 0; only refusals
(active run, missing --yes, failures) exit non-zero. On a TTY, uninstall
asks once: `Remove these? [y/N]`. Non-interactive runs require --yes;
without it the plan prints and the command exits non-zero. --dry-run
prints the plan and changes nothing. --json emits the versioned
uninstall document; without --yes it prints the plan document with
applied=false and exits non-zero without prompting. A second run
reports nothing to remove and exits 0. --self also removes the local
ptest installation (default ~/.local/ptest) when it looks like an
install.sh layout: only installer-created entries go (the bundle dirs,
the installer symlink, leftover temp links), plus a PATH ptest symlink
only when it resolves into that root. Anything else inside the root is
kept and reported, and the root itself stays when it is not empty.
--self works outside any repository. Run uninstall with the same
PTEST_STATE_DIR used for runs, so it inspects the same machine-state
location; the plan names that location as `state: ...`, with
(PTEST_STATE_DIR) appended when the variable selected it."""

_RUN = """Running tests: scoped iteration and the integrated full gate, from the repository root.

Syntax (ptest options precede scoped/native arguments):
  ptest [--workers 1..64] [-v | --verbose] [-q | --quiet] [<scoped paths>...]
  ptest --changed | --full [--again] [--workers 1..64] [-v] [-q]
  ptest [--queue-timeout 1..86400 (default 14400)] [--base X]
        [--timeout 1..86400 (default: history, else test-count estimate, else 600)]
        [--no-setup] [--shadow] [--result-json PATH] [-- SCOPES...]
  e.g. ptest tests/test_example.py  # workers come from the project; --workers only lowers them

Notes:
  Mode is changed by default; --full switches to all; a path only
  narrows where. `ptest <folder>` runs the changed tests under that
  folder, printing `no changes under <folder>` when the change reaches
  nothing there; `ptest <file>` or `ptest <file>::<test>` always runs
  it. `ptest --full <folder>` runs every test under that folder (not
  the integrated gate: no already-verified skip, no join); bare `ptest
  --full` runs the integrated gate. Any path resolves to the nearest
  `.ptest.toml` at or above it, so no root manifest is needed to route
  a path (bare `ptest` still uses it to discover projects).
  Standalone v1 only: the scoped form passes runner arguments literally;
  everything from the first native token (or --) reaches the runner
  untouched, e.g. ptest -- -k slow. An explicit -- still preserves
  parsing. -v/--verbose and -q/--quiet are ptest options only before
  the scope: ptest -v tests/a.py is ptest-verbose, while
  ptest tests/a.py -v leaves -v as runner data (pytest verbose only).
  From a monorepo root, scoped paths must be child-prefixed
  paths selecting exactly one child
  (e.g. <project>/tests/test_example.py).
  Arbitrary runner flags are rejected by root scope validation. --changed
  and --full are mutually exclusive; --changed rejects runner arguments
  while --full takes only folders. A bare ptest is the default loop:
  it runs the tests the change reaches (changes since the last green
  run: the verified commit plus the worktree state of the last passing
  run, no baseline or coverage needed). With no green run recorded it
  falls back to git diff vs the branch base: the merge-base of HEAD
  with the default branch (origin/HEAD, else main/master/dev; the
  worktree diff on that branch itself); --base X compares against
  the merge-base of HEAD and X instead, ignoring the green record. --base
  is unavailable with --full. --shadow requires automatic mode. Root
  --full preflights all children, then runs them sequentially with output
  preserved, returning the first nonzero exit after all children finish.
  Exit status mirrors the outcome: 0 passes, nonzero fails; only --full
  completes the change, a scoped green is iteration.

Run output (stderr; runner stdout/stderr stay untouched):
  ptest prints short ptest:-prefixed status lines: a start line naming
  project, runner, workers and scope; a waiting line when admission
  queues (with the active runs, the limit, and the holders when known);
  setup lines naming the setup command and its state; and an end line
  with ptest's own verdict, bridge counts, and duration (one per child
  plus a total for root --full). Refusals keep their code: message line.
  A failure or refusal names ptest -v once per run; a clean pass never
  does. -v adds detail lines (admission and grant, queue position, setup
  state and command, the runner command, per-phase timings, the scope
  decision) and also forwards -v to pytest/vitest and --verbose to jest.
  jest: a run that hangs after its summary has open handles; find them
  with --detectOpenHandles. -q suppresses ptest's own status lines; errors,
  refusals and the final next: line still
  print. Every run command ends with exactly one final `ptest: next:`
  line (action, optional command, reason; the action is continue,
  fix-failures, fix-setup, fix-command, rerun-once, report, run or
  tell-user); until it prints the run is not over, and --result-json
  carries the same next_action (in a monorepo, each child's document
  carries that child's own). -v and -q never change --json or
  --result-json documents; status lines never go to stdout."""

_AGENTS = """Agent workflow (normal test execution needs no model APIs or extra runtime).

1. Set up once, noninteractively, from the repository root (monorepo root
   when applicable):
     ptest init --agents codex,claude --json
   --agents accepts none|all|claude,codex,opencode,gemini (comma-separated).
   --json never prompts and emits the typed init document. Omitting
   --runner autodetects, including multi-child monorepos; for an explicit
   monorepo use --child NAME --runner KIND pairs.

2. Always run from the repository root (monorepo root when applicable;
   the directory holding the root .ptest.toml). Prefix scopes with the
   owning child; never copy or merge child configs.
   Standalone: ptest tests/test_example.py
   Monorepo:   ptest <project>/tests/test_example.py
   From a monorepo root, scoped paths must be child-prefixed scopes for
   exactly one child; arbitrary runner flags are rejected by root scope
   validation.
   `config-uncommitted` means stop and tell the user to commit `.ptest.toml`
   on the base branch, or to update this branch if it is already
   committed there; never run ptest init in a linked worktree.

3. Loop changed, then gate full:
     ptest                           # default loop after each edit (runs the tests the change reaches: changes since the last green run, no baseline or coverage needed)
     ptest <folder>                  # changed tests under that folder (monorepo: ptest <project>/tests)
     ptest <file>                    # one file always runs (ptest <project>/tests/test_example.py)
     ptest --full <folder>           # all tests under that folder (not the integrated gate)
     ptest --full                  # after bringing the base branch in; fix and rerun until green
     ptest --full --again          # force already-verified inputs
   A scoped or changed green is iteration only; only --full completes the
   change. A changed run may still run everything when the change is
   unselectable (a full trigger changed, inputs outside the import graph,
   or the affected set is too large); no baseline or coverage step is needed.
   --full skips already-verified inputs, also when another checkout of the
   project passed this exact tree (--again forces them); a duplicate full
   run joins the running one. Merge the green tip by fast-forward and never
   rerun for the merge; rerun only after a change. Never invoke pytest, vitest,
   jest, or npm test directly; never cd into a child to run tests. The installed
   docs/ptest-agent.md says what each action of the final
   `ptest: next:` line means; follow that line.
   Workers come from the project; never add --workers, --timeout or
   --queue-timeout on your own. Standalone v1 passes runner arguments literally: everything
   from the first native token or -- passes through untouched. Exit status
   mirrors the outcome: 0 passes, nonzero fails, and root --full keeps the
   first child failure after all children finish.

4. Review with consent or inspect offline:
     ptest doctor                  # separately consented source review on a TTY
     ptest doctor --offline        # static scan: hypotheses, read-only
     ptest doctor --json           # versioned review document
     ptest doctor --offline --json # same document from static facts only
   Doctor review is separately consented and may send bounded source text to
   the selected provider; costs may apply. Claude and Codex are qualified
   reviewers; OpenCode is not supported because its free tier refuses
   tool-free runs. Use --offline for static output. Never infer readiness
   from an unknown or incomplete static scan: report unknown honestly;
   a clean or truncated scan is never a pass
   and never proves parallel, timing, or execution readiness.
   ptest doctor --probe --scope tests/test_example.py EXECUTES tests and
   setup (may use configured services/network): requires deliberate
   authorization with safe isolation; use it only to reproduce, never to
   inspect. history, plan, and doctor --probe require single-project v1;
   a root monorepo supports static doctor, not live --probe. That gap is
   a known limitation.

5. Guidance and isolation:
     ptest guide
   Findings are hypotheses about cited, reachable callers; they do not
   certify an entire suite. Verify callers before repairing. Use factories,
   reuse expensive server/schema setup per run or worker, allow fresh owned
   SQLite databases or mutable instances per test/use, namespace shared
   services by overlapping owners, keep tests/coverage/assertions, and never global-flush,
   blanket-drop, or use fixed paths, fixed ports, detached processes, live
   network targets, or wall-clock sleeps."""

_UPDATE = """ptest update: install the latest ptest release, verified and side by side.

Syntax:
  ptest update [--check] [--version X.Y.Z] [--json]

Without flags, ptest resolves the latest release (or the named --version),
downloads ptest-X-<os>-<arch>.tar.gz and its .sha256 over HTTPS from the
fixed GitHub release host (at most 64 MiB), verifies the SHA-256 before
anything from the bundle runs, extracts safely, and installs side by side
through the bundled install.sh, switching the launcher atomically. Older
bundles are never deleted and a failed install keeps the old launcher. An
explicit --version may name an older release; without it there is never a
downgrade. Already current prints `ptest is up to date (Y)` and exits 0.
--check only reports (`ptest X is available (installed Y) — run: ptest update`)
without downloading. --json emits the versioned update document.

Before every other command, ptest looks for a newer release at most once a
day (24 h cache in the state directory, honouring PTEST_STATE_DIR; a 2 s
network limit; offline means no notice). At a terminal it asks
`Update now? [Y/n]`, then runs your command on the new version; running
processes keep their version. Without a terminal it prints
`ptest: update available: X (installed Y) — run: ptest update` and carries
on. PTEST_NO_UPDATE_CHECK=1, a truthy CI, --fixture-domain and -q turn the
check off. From a source checkout ptest says `installed from source; update
it with git pull` and `ptest update` refuses with that text."""

_RELEASE = """ptest release: free a stuck run's slots once its processes are provably gone.

Syntax:
  ptest release <run_id> [--force]

Find the run id with `ptest status --json` (an UNCERTAIN lease). release
frees a run only when its owner, its guard and its lease lock are all gone:
proven by a free lease lock, or by this machine's process table for a run
started in the same PID namespace. Runs started by ptest 0.4.6 or older
carry no namespace record and are judged by the process table here. It
refuses while anything is alive or unproven, and it never waits.
A run started in another sandbox is judged by its lease lock only, which
cannot see processes that run left behind.
--force skips the process checks, only for a run granted more than 25
hours ago (past every ptest time limit); it never frees a run whose lease
lock is held.
Prints exactly what it released. Exit 0 released or already finished,
1 refused, 2 bad command or unknown run id."""

_OPTIMIZE = """ptest optimize: guided cleanup of a slow test suite. ptest never edits tests; the coding agent does.

Syntax:
  ptest optimize [<child>]                       # status and the next step
  ptest optimize [<child>] --start [--budget H]  # only the user decides this; H = 0.5 to 24 hours, default 4
  ptest optimize [<child>] --done prune          # check the archive, move to phase speed
  ptest optimize [<child>] --done speed          # move to phase after
  ptest optimize [<child>] --abort               # end the session; archive and commits stay

A session measures the suite with `ptest --full --cov`, lets the agent archive
clear duplicates under tests_archive/ (listed in tests_archive/ARCHIVE.md),
then speed up the slowest tests, then measures again and compares covered
lines. Archived tests are invisible to ptest and never run. ptest never edits
or deletes a test; a person reviews the archive at the end. The agent follows
each `ptest: next:` line and never runs --start itself. In a monorepo name the
child first. `ptest guide optimize` prints the recipe for the agent.
runners: pytest, vitest and jest (vitest and jest: whole test files only)"""

_EXCLUSIVE = """ptest exclusive: run one command while it holds the whole machine.

Syntax:
  ptest exclusive [--queue-timeout S] [--timeout S] [-q] [-v] -- <command> [args...]

Queues first-come-first-served for every slot, so nothing else managed by
ptest runs beside the command. The command is the literal argv after `--`:
no shell, no expansion, no ptest options. Run it inside a git checkout.
Its output streams live and unchanged; ptest adds only the waiting line and
errors, and records no run. Exit code is the command's own (128 + signal
number if a signal killed it); ptest's own failures print one `ptest:` line
first (2 bad command, 75 queue timeout). A ptest run or another exclusive
started inside it is refused at once. Ctrl-C, SIGTERM or SIGHUP cancels
while queued (130/143/129). While it runs, the signal reaches the command's
process group (SIGHUP as SIGTERM) and the descendants that left it (a step
started in its own session); what outlives the grace is killed. Under nohup
SIGHUP stays ignored.
For non-interactive commands only: it has no controlling terminal."""

_TOPIC_TEXTS = {
    "init": _INIT,
    "register": _REGISTER,
    "where": _WHERE,
    "status": _STATUS,
    "history": _HISTORY,
    "plan": _PLAN,
    "doctor": _DOCTOR,
    "guide": _GUIDE,
    "rules": _RULES,
    "run": _RUN,
    "agents": _AGENTS,
    "uninstall": _UNINSTALL,
    "update": _UPDATE,
    "release": _RELEASE,
    "exclusive": _EXCLUSIVE,
    "optimize": _OPTIMIZE,
}

TOPICS = tuple(_TOPIC_TEXTS)

HINT = "topics: " + " ".join(TOPICS)


def overview() -> str:
    """Return the task-oriented help overview."""
    return _OVERVIEW


def topic(name: str) -> str | None:
    """Return the help text for a known topic, else None (fail closed)."""
    return _TOPIC_TEXTS.get(name)


__all__ = ["TOPICS", "HINT", "overview", "topic"]
