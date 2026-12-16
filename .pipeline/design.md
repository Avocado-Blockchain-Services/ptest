# Design: ptest 0.10.0, `ptest optimize` (spec O1-O17)

Created: 2026-12-16 · Author: architect-agent · Branch: feature/optimize (off local main 0ba5e70) · Tasks T1-T6.

Spec (source of truth): `docs/specs/2026-12-14-ptest-optimize.md`. Where this document and the spec
disagree, the spec wins, except for the decisions in section 1 that say "deviation" (each names its reason).
Precedent to imitate: `src/ptest/next_action.py` + `tests/ng/test_next_action.py`.

Rules for every task: tests only through `ptest --base feature/optimize` (bare) or `ptest <file>`; never
`ptest --full`; never pytest directly; never `--workers/--timeout/--queue-timeout`; read the whole output
and follow `ptest: next:`. Follow `secure-by-spec`. After source changes run `graphify update .` (its
output is gitignored). Stage files by name. Never stage `.pipeline/`. No version bump (`pyproject.toml`,
`C.PTEST_VERSION`, `uv.lock`, golden version hashes stay). Never edit `.ptest.toml`.

## 0. Task graph and ordering

```
shared edit (contracts.py, section 3)  -- applied to feature/optimize BEFORE any task forks
        |
        +-- T1 archive + invisibility            (parallel)
        +-- T2 readers + worklist                (parallel)
        +-- T3 coverage lines + pytest generated controls (adapter, bridge)   (parallel)
        +-- T4 session + advice + decision       (parallel)
        +-- T5 guide recipe, agent-guide line, help, changelog               (parallel)
                 \________________________________________/
                                   |
                                  T6 integration   dependsOn: T1, T2, T3, T4, T5
```

T1-T5 import nothing from each other. Everything two of them share is in `contracts.py` (section 3,
applied before the fork) or is frozen text in section 2. T6 starts after T1-T5 are merged and reads
their landed code; if a landed signature differs from section 2 in a detail, T6 adapts to the landed
code and reports the difference (it never edits another task's file).

Changes against triage (ownership moved, no task added):
- `src/ptest/adapters/pytest.py` and `tests/ng/test_pytest_adapter.py` move T6 -> T3, and T3 also gets
  `src/ptest/runtime/pytest_bridge.py`. Reason: the bridge refuses any `--ignore` on a full run and
  hashes `option.ignore` into the runtime identity (see D7). Nobody owned the bridge; without the change
  the first full run with an archive is refused and every selected run after it escalates.
- T1 also gets `src/ptest/impact.py` and `src/ptest/selection_engine.py`: bare `ptest` decides through
  `impact.plan`, and the engine walks `.py` files itself. Without them O17.9 cannot hold.
- T2 also adds `history.read_last_full_run_seconds` and `history.read_baseline_head` (O4, O3.4).
- T6 creates two small glue modules (`optimize_cmd.py`, `optimize_run.py`) so `cli.py` and
  `operations.py` only get call sites.

## 1. Decisions

D1. **Command grammar (O2).** `ptest optimize [<child>] [--start [--budget <h>] | --done prune | --done speed | --abort]`.
The child, when given, is the first token. No `-q`, `-v`, `--json`. `optimize` joins `cli._INSPECTION`
(so no ledger, no worker slot, no lease). The command prints status lines on stderr, each starting
`ptest: optimize: `, then exactly one `ptest: next:` line through `next_action.render_line`. Nothing on stdout.
Usage errors never raise out of the parser: `_parse_inspection("optimize", ...)` returns
`ParsedArgs(command="optimize", optimize_error=<code>)` and `_run_optimize` prints the `fix-command` line (O2.4).

D2. **Exit codes (O2.7).** A call without an action flag is a status call: exit 0, whatever the line says
(also `report`), except the refusals R1, R2, R10, R11 and "not initialized" (exit 2). A call with an
action flag exits 0 when the action was done and 2 when it was refused or the state is unreadable.
`--abort` without a session prints `no session`, exit 0. `--abort` always ends a session, also a damaged one.

D3. **`next:` command templates.** `C.NextAction` gets the optimize templates through the shared edit
(section 3): `run` may carry `ptest --full --cov`, `ptest --full --cov --again`,
`ptest optimize[ <child>] --done prune|speed`; `fix-setup` may carry `ptest optimize[ <child>][ --done prune|speed]`.
A child appears in a command only if it fully matches `C.NEXT_OPTIMIZE_CHILD_PATTERN`; another child
name is refused (R11). `next_action.decide_next` is not changed.

D4. **Monorepo (O2.1, O5.1).** `ptest --full <child>` is a scoped run and publishes no baseline, and
`--again` takes no scope. So the before/after command in a monorepo is the root gate
`ptest --full --cov --again` / `ptest --full --cov`: it runs every child and publishes each baseline.
The estimate `F` at a monorepo is the sum of every child's last full-run time (unknown if one is unknown).
Each child has its own session directory (its own checkout id), so O15.5 holds by construction.

D5. **Session directory (O3.1).** `history._history_directory(domain, checkout, create=...)/optimize/`, mode 0700.
Files and bounds: `session.json` 256 KiB, `before.lines.json` / `after.lines.json` / `archived-deps.json`
/ `failed.json` 8 MiB each, `worklist.md` 2 MiB, `timings.json` 256 KiB, `mark.json` 1 KiB, `last.json`
256 KiB, plus `session.lock` and raw `cov-<32 hex>.json` files (D6). `timings.json` is the O8.4 store.
A finished or aborted session writes `last.json`, then removes every session file except `mark.json`
and `last.json`; `session.json` goes last. Every mutation holds `session.lock` (flock, 2 s) and ends with
one `files.publish_atomic` of `session.json`; sibling files are written before it. That is the O3.4 rule:
a kill between two steps leaves the old `session.json`, and the next call redoes the same idempotent step.

D6. **Coverage json token (O5.3, O5.4), deviation in the file name.** ptest has no per-run report
directory (reports of one checkout share `reports/`), and coverage.py fails the run when the parent of the
json path is missing. The raw report path is therefore `<session dir>/cov-<32 hex>.json`: private, unique per
`operations.execute` call, in a directory that exists as long as a session ever existed. The token
`--cov-report=json:<path>` is generated in `adapters/pytest.py` next to `requested_coverage`, only on a
`full` plan that measures coverage, and only when ptest-owned argv declares no json report. It never
enters `coverage_args`, `coverage_proof`, the compatibility record, `RunnerConfig` or any stored config:
it travels in a context variable (precedent: `adapters/vitest.DECISION`). The hook removes the raw file
after every run that had one; `--start`, finish and `--abort` sweep leftover `cov-*.json`.

D7. **Archive `--ignore` and the bridge (O10.3 collection).** The adapter appends the generated control
`--ignore=<project root>/tests_archive` after `reject_unowned_controls` (a user `--ignore` stays refused)
and before the positional files. The bridge today (a) refuses every `--ignore` in a full run's argv,
(b) refuses an effective `option.ignore` it cannot attribute to checked-in addopts, on the controller and
on xdist workers, and (c) hashes `option.ignore` into the runtime identity. T3 changes the bridge so that
exactly the one ptest-owned path, bound by the env variable `PTEST_PYTEST_ARCHIVE_IGNORE`, is exempt from
(a) and (b) and removed from (c). Without (c), creating or deleting the archive would change the runtime
identity and every later selected run would escalate to a full run (O17.9).

D8. **"Config wins" (O10.3).** `archive.claimed_by_config(config)` is true when a selection field
(`input_roots`, `full_triggers`, `always`, `ignored_inputs`, `no_tests`, `non_input_outputs`, a group's
`sources`/`tests`) or a test root equals `tests_archive` or lies below it. Then nothing is hidden and no
`--ignore` is added: the directory is the user's own. A bare `"."` entry does not claim it.

D9. **Test code is not the yardstick (O9.4, O9.5).** When coverage also measures test files (`--cov=.`),
every archived or rewritten test would count as a "changed measured file" and as "lost lines". The
reduction drops files under the project's `test_roots` and under `tests_archive/` (parameter `exclude`).
The comparison is about product code.

D10. **Prune candidates ignore own-file entries (O6.3a).** Every test executes its own function body, so
two tests can never have identical raw dependency sets. Before comparing, entries of the test's own test
file are dropped (functions whose path is the test file, and the test file as a module). "Non-empty"
is checked after dropping. Candidates are hints; the rule "when unsure, keep the test" stays.

D11. **Dependency reader (O6.2).** Per node id the newest record; its sets are the node's own context
joined with the contexts of its higher-scope fixtures (the fixture row of the same run, else the
fixture's union row; a fixture without a row is skipped); opaque if any part is opaque; unresolvable ids
are skipped. The store is opened with a `mode=ro` URI and `PRAGMA query_only=ON`, never through
`storage.open_database` (that one may recover a journal).

D12. **Before run (O5).** The hook stores line data only when the run was a real pytest full run of this
process (not skipped, not joined), green, with `baseline_published`, a clean tracked tree and one commit
(`input_before.head == input_after.head == HEAD`). It then calls the same idempotent
`optimize_cmd.advance_before` that `ptest optimize` calls, so a kill between "lines stored" and
"phase = prune" is repaired by the next `ptest optimize` without a second full run (O3.4). A red before
run counts `before_red_runs`; at 2 the status line is `tell-user` (O5.2: one attempt). The phase stays `before`.

D13. **After phase (O9).** `after_runs` counts real coverage full runs in phase after, green or red; 3 are
allowed (O9.9). A gate that was reused or joined in phase after sets `after_reused`; the next line then
carries `--again` (a reused green has no coverage data). The comparison runs in `ptest optimize`, never
in the hook. Restore round: at the first comparison with lost lines the session stores
`restore_round = 1` and `compared_commit`; while `after.lines.json` still names that commit the call
re-prints the same list and line (kill-safe, no extra file); a measurement at another commit that still
loses lines finishes the session (O9.8). "Not comparable" (O9.4) is a stateless refusal: the session stays
in `after`, the user reverts or aborts.

D14. **Archive only in phase prune (O14.1).** `--done speed` re-runs the archive check and refuses a
test that was archived after `--done prune` (its id is not a key of `archived-deps.json`).

D15. **`--start` preconditions beyond O2** (each saves a wasted full run): the project must be a
qualified pytest profile that measures coverage with `--cov` (`pytest_adapter.qualified_profile` and
`measures_coverage` with coverage requested) and must not use a `"."` test root (ptest refuses `--full` there).

D16. **Path collision (O2.6).** Bare `ptest optimize` beside a path named `optimize`, with no active
session, is refused with the release wording (R10). With an active session the bare call is the status call.
Calls with a child or an action flag are never ambiguous.

D17. **Session note on runs.** While a session is active, every pytest run of that checkout passes the
note `optimize session active: run ptest optimize[ <child>]` into the existing `note` input of the run's
`next:` decision (lowest precedence, so `fix-failures`, deferred counts and gate hints still win). This
keeps an unattended agent in the loop. Without a session nothing changes (O15.3).

D18. **O12 under `-q`.** The line is not printed and the mark is not raised to `R`; only the
`min(M, R)` lowering applies. The advice then shows on the next green full run that is not quiet.

D19. **git (O15.1).** `ptest optimize` and the hooks run only these, always with `--no-optional-locks`
and a 10 s timeout: `rev-parse HEAD`, `rev-parse --show-toplevel`,
`status --porcelain=v1 -z --untracked-files=no -- .`, `diff --name-only -z <a> <b>`,
`log --format=%h%x09%s -n 200 <a>..HEAD`. Nothing that writes, not even an index refresh.

D20. **Generated option labels.** A run with a generated token lists it in
`CommandSummary.generated_options`: `coverage.report=json`, `collection.ignore=tests_archive`.

Out of scope (O16): other runners, mutation testing, any edit by ptest, doctor TIMING-001, config keys.

## 2. Frozen interfaces

### 2.1 Text every task shares

**Command grammar:** D1. **Phases:** `before`, `prune`, `speed`, `after`, `finished`.

**Budgets (O2.3):** `--budget H`, `0.5 <= H <= 24`, default 4. `prune_s = min(3600, H*3600/4)`,
`speed_s = H*3600 - prune_s`, both rounded to whole seconds.

**Time left:** `m = ceil(seconds/60)` (at least 1). `m < 60` -> `"<m> min left"`; else
`"<h> h <r> min left"`, or `"<h> h left"` when `r == 0`.

**Agent-guide line (O13.1), exact bytes, inserted as one new line directly after the line that starts
`` `ptest doctor` asks consent`` and before the line that starts `Untracked config`, in
`docs/ptest-agent.md` and `src/ptest/resources/repository-agent-guide.md` (byte-identical files):**

```
`slow tests: … tell the user` is advice: tell the user; never start `ptest optimize` yourself; in a session follow its `next:` line.
```

**O12 advice line:**
`ptest: slow tests: <R> of <S> min could be saved (<N> tests hold half the time) · tell the user: ptest optimize (can take all night)`
with `<R> = int(R // 60)`, `<S> = round(S / 60)`. For a monorepo child `api`:
`ptest: slow tests: api: <R> of <S> min could be saved (<N> tests hold half the time) · tell the user: ptest optimize api (can take all night)`.

**Run note (D17):** `optimize session active: run ptest optimize` (child: `... run ptest optimize api`).

**The `next:` table.** `{c}` is empty or ` <child>`. Reasons are passed through `render.terminal_text` and cut to 79.

| # | Situation | exit | action | command | reason |
|---|---|---|---|---|---|
| N1 | no session, status | 0 | tell-user | | `optimize can take all night (~<n> h): ask, then ptest optimize{c} --start` |
| N1u | same, full-run time unknown | 0 | tell-user | | `optimize can take all night (time unknown): ask, then ptest optimize{c} --start` |
| N2 | `--abort`, no session (also prints `no session`) | 0 | continue | | `no session` |
| R1 | runner is not pytest | 2 | fix-command | | `optimize supports pytest only` |
| R2 | monorepo root, no child | 2 | fix-command | | `optimize needs one child: <child> <child> …` |
| R2b | unknown child / child in a standalone project | 2 | fix-command | | `optimize: unknown child` / `optimize takes no child here` |
| R3 | `--start`, session active | 2 | fix-command | | `optimize: a session is already active (phase <p>)` |
| R4 | `--done X` in another phase / no session | 2 | fix-command | | `optimize: --done <X> is for phase <X> (now: <p>)` / `optimize: no session` |
| R5 | usage | 2 | fix-command | | `optimize: unknown option` / `optimize: one action at a time` / `optimize: --budget takes 0.5 to 24 (hours)` / `optimize: --budget needs --start` / `optimize: --done takes prune or speed` |
| R6 | `--start`, `tests_archive/` exists | 2 | tell-user | | `optimize: review tests_archive/ first (an earlier session left it)` |
| R7 | `--start`, addopts declare a json report | 2 | tell-user | | `move --cov-report=json to coverage_args` |
| R8 | `--start`, no measured coverage (D15) | 2 | tell-user | | `optimize needs coverage_args with --cov and --cov-report in .ptest.toml` |
| R9 | `--start`, `"."` test root (D15) | 2 | tell-user | | `optimize needs ptest --full: a "." test root does not support it` |
| R10 | path collision (D16) | 2 | fix-command | | `optimize is both a command and a path here` |
| R11 | child name outside the pattern (D3) | 2 | fix-command | | `optimize: this child name cannot be used in a command` |
| B1 | before, tracked tree dirty | 0 | fix-setup | `ptest optimize{c}` | `optimize: commit or stash tracked changes first` |
| B2 | before | 0 | run | `ptest --full --cov --again` | `optimize: measure the suite before any change` |
| B3 | before, 2 red before runs | 0 | tell-user | | `optimize: suite still red after one fix: stop and decide` |
| B4 | before/after, last run left no line data | 0 | report | | `optimize: no coverage line data from this run` |
| P1 | prune, clock runs | 0 | continue | | `prune: archive clear duplicates by cluster, <left>` |
| P2 | prune, deadline passed | 0 | run | `ptest optimize{c} --done prune` | `prune budget used: commit and move on` |
| P3 | `--done prune` refused | 2 | fix-setup | `ptest optimize{c} --done prune` | first violation (2.2 V-texts) or `optimize: commit or stash tracked changes first` |
| S1 | speed, open targets, clock runs | 0 | continue | | `speed: <open> of <total> targets left, <left>` |
| S2 | speed, deadline passed | 0 | run | `ptest optimize{c} --done speed` | `speed budget used: commit and move on` |
| S3 | speed, no open target | 0 | run | `ptest optimize{c} --done speed` | `speed: no target left: commit and move on` |
| S4 | `--done speed` refused | 2 | fix-setup | `ptest optimize{c} --done speed` | violation or `optimize: commit or stash tracked changes first` |
| A1 | after, measurement owed | 0 | run | `ptest --full --cov` | `optimize: measure the suite after the changes` |
| A1b | same, last gate was reused (D13) | 0 | run | `ptest --full --cov --again` | `optimize: measure the suite after the changes` |
| A2 | after, tracked tree dirty | 0 | fix-setup | `ptest optimize{c}` | `optimize: commit or stash tracked changes first` |
| A3 | after, yardstick or measured file changed | 0 | tell-user | | `optimize: before and after are not comparable` |
| A4 | after, lost lines, restore round owed | 0 | run | `ptest --full --cov` | `optimize: restore the listed tests first` |
| F1 | finished, no line lost | 0 | tell-user | | `optimize finished: review tests_archive/ARCHIVE.md` |
| F1b | same, nothing archived | 0 | tell-user | | `optimize finished: nothing archived, review the commits` |
| F2 | finished, no commit since before | 0 | tell-user | | `optimize finished: nothing changed` |
| F3 | finished, lines lost after the round | 0 | tell-user | | `optimize finished: lines still lost, restore the listed tests` |
| F4 | finished, 3 after runs, no clean comparison | 0 | tell-user | | `optimize finished: 3 after runs without a clean comparison` |
| X1 | `--abort` | 0 | tell-user | | `optimize aborted: archive and commits were kept` |
| E1 | a session file is damaged or over its bound | 0 status / 2 action | report | | `optimize: session state is damaged (<file>)` |
| E2 | lock busy / state unreadable | 0 status / 2 action | rerun-once | | `optimize: session state is busy` |

N1: `<n> = max(1, round((2*F + budget_s) / 3600))`. If the reason with the child is longer than 79, the tail
becomes `ask, then start it (see status)`. Order inside a phase: E1/E2, then dirty tree, then the rest.
`--start` checks in this order: R1, R2/R2b/R11, R3, R6, R8, R9, R7.

### 2.2 T1: `src/ptest/archive.py`

```python
ARCHIVE_DIR = "tests_archive"
ARCHIVE_FILE = "ARCHIVE.md"
ARCHIVE_MAX_BYTES = 1024 * 1024
ARCHIVE_MAX_ROWS = 20_000
ARCHIVE_MAX_ENTRIES = 20_000          # files walked below tests_archive/
REASONS = ("duplicate-of", "covers-nothing-unique", "tests-removed-code")

def is_archive_path(rel: object) -> bool          # rel == ARCHIVE_DIR or below it; False for "../x", absolute, non-str
def claimed_by_config(config: C.Config) -> bool   # D8
def is_hidden(config: C.Config, rel: object) -> bool   # is_archive_path and not claimed_by_config
def archived_path(rel: str) -> str                # "tests/a/t.py" -> "tests_archive/tests/a/t.py"
def original_path(archive_rel: str) -> str | None # inverse; None for ARCHIVE.md and non-archive paths
def moved_to_archive(project_root: Path, rel: str) -> bool   # rel is gone and tests_archive/<rel> is a regular file
def archive_exists(project_root: Path) -> bool    # os.path.lexists(project_root / ARCHIVE_DIR)
def ignore_dir(project_root: Path, config: C.Config | None = None) -> str | None
    # str(project_root.resolve() / ARCHIVE_DIR) when tests_archive is a real directory (lstat, no symlink),
    # tests_archive/ARCHIVE.md is a regular file (lstat) and the config does not claim it; else None. Never raises.
def ignore_control(project_root: Path, config: C.Config | None = None) -> tuple[str, ...]
    # ("--ignore=" + ignore_dir,) or ()

@dataclass(frozen=True, slots=True)
class ArchiveRow:   test_id: str; cluster: str; time_s: float; reason: str; duplicate_of: str | None; covering: str | None; line: int
@dataclass(frozen=True, slots=True)
class LeftSlow:     test_id: str; reason: str; line: int
@dataclass(frozen=True, slots=True)
class Archive:      rows: tuple[ArchiveRow, ...]; left_slow: tuple[LeftSlow, ...]
class ArchiveError(Exception):    # .message (ptest-owned text, <= 70 chars), .line: int | None

def parse(raw: bytes) -> Archive                          # pure; ArchiveError
def load(project_root: Path) -> Archive | None            # None when tests_archive/ does not exist; ArchiveError otherwise
def archived_ids(project_root: Path, archive: Archive) -> tuple[str, ...]   # sorted function-level ids, see below
def covers(archive: Archive, test_id: str) -> bool        # a row archives this node id (by function id or by file)
def is_left_slow(archive: Archive, test_id: str) -> bool
def check(project_root: Path, archive: Archive | None, *, failed: Collection[str] = ()) -> tuple[str, ...]
```

**Test id in ARCHIVE.md:** `<file>.py[::Name[::Name[::Name]]]`, `Name = [A-Za-z_][A-Za-z0-9_]*`; the file is a
project-relative POSIX path with no empty, `.` or `..` segment, no leading `/`, no backslash, no whitespace,
none of `|:[]`, not under `tests_archive/`; at most 1024 characters. No parameter part.

**ARCHIVE.md grammar (strict):** UTF-8, at most 1 MiB, no NUL; `\r` before `\n` is dropped.
1. Preamble: any lines that start neither with `|` nor with `## `.
2. Exactly one table. Header cells, trimmed, exactly `id`, `cluster`, `time`, `reason`, `covering test`. Then one
   separator line whose 5 cells match `:?-{3,}:?`. Then rows: every following line that starts with `|`. A row
   has exactly 5 cells (the line starts and ends with `|`; cells are split on `|`, there is no escape).
   `cluster`: 1-200 printable characters. `time`: `\d{1,6}(\.\d{1,3})?` (seconds).
   `reason`: `duplicate-of <test id>`, `covers-nothing-unique` or `tests-removed-code`.
   `covering test`: a test id or empty; required for the first two reasons; for `duplicate-of` it must
   equal the id in the reason. Duplicate row ids and more than 20 000 rows are errors. Zero rows is valid.
3. After the table only blank lines, then optionally the heading `## Left slow`, then blank lines and
   items `- <test id> left-slow: <reason, 1-200 printable characters>`. Anything else is an error.
`load` refuses (ArchiveError) a `tests_archive` that is not a real directory, a missing, symlinked, non-regular
or oversized `ARCHIVE.md`, and everything `parse` refuses.

**Template (exact bytes; T5 puts this block in the recipe under the heading `## ARCHIVE.md template`
inside a ```` ```markdown ```` fence; T1 and T6 each have a test that parses it):**

```markdown
# Archived tests

Archived by `ptest optimize`. Approve: delete `tests_archive/` in one commit. Reject a row: `git mv` the test back and drop the row.

| id | cluster | time | reason | covering test |
|---|---|---|---|---|
| tests/a/test_x.py::test_copy | tests/a | 2.31 | duplicate-of tests/a/test_x.py::test_main | tests/a/test_x.py::test_main |
| tests/b/test_old.py | tests/b | 0.80 | tests-removed-code | |

## Left slow

- tests/c/test_y.py::test_big left-slow: not faster after one rewrite
```

**Archived tests, read statically (no pytest):** an archived test file is a regular file below `tests_archive/`
named `test_*.py` or `*_test.py`; its original path `P` is the path without the `tests_archive/` prefix. Its
tests (via `ast`, file read no-follow, at most 4 MiB): module-level `def`/`async def` named `test*` -> `P::name`;
methods `test*` of module-level classes named `Test*` -> `P::Class::name` (one more level of nested `Test*`
classes). `archived_ids`: for a row with `::` the row id; for a file row the tests of that file, or `P` itself
when none can be read.

**`check` violations (sorted, each one line; O7.5, O14):**
- V1 `row has no archived file: <id>`
- V2 `row names no test in its file: <id>` (only when the archived file parses)
- V3 `archived test has no row: <id>`; for a test file that cannot be parsed or holds no test and has no file row: `archived file has no row: <path>`
- V4 `conftest.py must stay out of the archive: <path>`
- V5 `archived test failed in this session: <id>` (`failed` ids are compared by `C.selection_function_id`; a file row matches every failed id of that file)
- V6 `covering test is not in the suite: <id>` (its file is missing, or is itself below `tests_archive/`)
- V7 `archive entry is not a regular file: <path>` (symlink, device, …); `archive holds too many files` over the entry bound
- `archive is None` -> `()` (archiving nothing is valid). `ArchiveError` is not a violation: the caller prints
  `ARCHIVE.md: <message>` (with `line <n>: ` when known) as the fix-setup reason.

**Invisibility (O10.3), behaviour T1 guarantees in its modules (all through `archive.is_hidden`):**
- `source.snapshot`: hidden paths are in no fingerprint (`files`, digest), not in `untracked`/ignored sets, and a
  change whose every path is hidden is dropped; `clean` ignores them. A move into the archive is delivered as
  `Change(old=<P>, new=<archive path>, kind="renamed")`, also when Git reports delete + add (a `deleted` `P`
  whose `tests_archive/P` is tracked or present). A plain deletion stays `deleted`.
- `selection.choose_plan`: a `renamed` change whose new path is hidden selects nothing and never returns
  `incomplete-inventory`; a hidden path never matches `full_triggers` and never gives `unknown-input`.
- `impact.plan` and its changed-path helpers: hidden paths and paths for which `archive.moved_to_archive` holds
  are dropped before the trigger check (counted like tool output).
- `source_index.iter_python_files` / `build_project_index`, `selection_engine._current_digests`: hidden files are
  not walked, indexed or digested. `selection_planner`: a recorded node whose test file is hidden or moved to
  the archive is never selected and never escalates. `selection_ingest`: hidden paths are dropped from recorded
  dependency sets and hidden node ids are not stored.
- `history._reconcile_full_inventory` is not touched.

### 2.3 T2: readers and worklist

```python
# history.py (add only)
@dataclass(frozen=True, slots=True)
class TestTiming:
    __test__ = False
    test_id: str; file: str; setup_s: float; call_s: float; teardown_s: float
    @property
    def total_s(self) -> float: ...            # setup + call + teardown; a None in the store counts as 0.0

def read_baseline_test_timings(domain: C.DomainPaths, checkout: C.CheckoutIdentity) -> tuple[TestTiming, ...] | None
def read_baseline_head(domain: C.DomainPaths, checkout: C.CheckoutIdentity) -> str | None      # commit of the published baseline
def read_last_full_run_seconds(domain: C.DomainPaths, checkout: C.CheckoutIdentity) -> float | None
```
All three follow `read_baseline_file_weights` exactly: `_open_store_read_only` only, no marker, no set-aside,
never `read_history`/`_history_payload`, `None` on a missing store, a missing baseline, an empty inventory or any
error. `read_last_full_run_seconds`: newest summary (window 200) for which `_comparable_entry` says full, with status
`passed` or `failed`; its execution seconds.

```python
# selection_store.py (add only; no schema change)
@dataclass(frozen=True, slots=True)
class TestDependencies:
    __test__ = False
    nodeid: str; test_file: str
    functions: frozenset[tuple[str, str]]      # (path, qualname)
    modules: frozenset[str]; data: frozenset[str]; opaque: bool

def read_test_dependencies(domain: C.DomainPaths, project_id: str) -> dict[str, TestDependencies] | None   # D11
```
`None` on a missing, unsafe, damaged, oversized or busy store; never raises; never creates a file (no journal).

```python
# optimize_worklist.py (pure, deterministic)
SLOW_FLOOR_S = 2.0; PREFIX_SHARE = 0.8; GROUP_CAP = 200; CLUSTER_CAP = 50; GROUP_MEMBERS_SHOWN = 50
MARKDOWN_MAX_BYTES = 2 * 1024 * 1024
# the 0.5 s floor and the 40 cap come from contracts: C.optimize_reducible_s, C.OPTIMIZE_TARGET_CAP

@dataclass(frozen=True, slots=True)
class SpeedTarget:  test_id: str; file: str; setup_s: float; call_s: float; teardown_s: float; total_s: float; reducible_s: float
@dataclass(frozen=True, slots=True)
class PruneGroup:   file: str; members: tuple[tuple[str, float], ...]; saving_s: float    # (function id, seconds), slowest first
@dataclass(frozen=True, slots=True)
class Cluster:      folder: str; serial_s: float; reducible_s: float; targets: int; groups: int
@dataclass(frozen=True, slots=True)
class Worklist:
    tests: int; serial_s: float; reducible_s: float; deps_available: bool
    groups: tuple[PruneGroup, ...]; targets: tuple[SpeedTarget, ...]; clusters: tuple[Cluster, ...]

def build(timings: Sequence[TestTiming], deps: Mapping[str, TestDependencies] | None) -> Worklist
def render_markdown(worklist: Worklist) -> str
```
Rules: function id = `C.selection_function_id`. (a) per function the union over its parameter cases, opaque if
one case is; own-file entries dropped (D10); a group is >= 2 functions of one file with equal `(functions, modules,
data)`, non-empty, not opaque; function time = sum of its cases; `saving_s = group time - cheapest member`; order
`(-saving_s, file, first member)`; cut 200. `deps is None` -> no groups and `deps_available = False`.
(b) candidates `total_s > 2.0`, order `(-reducible_s, test_id)`; smallest prefix whose reducible sum is
`>= 0.8 * reducible_s of the whole suite` (all candidates when they cannot reach it); at most 40.
(c) folder = directory of the test file; order `(-reducible_s, folder)`; cut 50.
Markdown: sections `## Prune candidates`, `## Speed-up targets`, `## Suggested clusters`; seconds as `%.2f`; no
clock, no path of the machine; ids in backticks, control characters escaped, a group shows at most 50 members
then `+N more`; output never exceeds 2 MiB (rows are dropped with one `truncated` line). Without dependency data
the first section says `no dependency data: run ptest --full once with selection recording`.

### 2.4 T3: coverage lines, adapter, bridge

```python
# optimize_coverage.py (pure: no file, no clock, no environment)
RAW_MAX_BYTES = 64 * 1024 * 1024; REDUCED_MAX_BYTES = 8 * 1024 * 1024; MAX_FILES = 50_000; MAX_LINE = 10_000_000
Lines = dict[str, tuple[tuple[int, int], ...]]       # file -> sorted, disjoint, inclusive ranges
class CoverageDataError(Exception): ...               # .message

def reduce_report(raw: bytes, *, project_root: str, exclude: Sequence[str] = ()) -> Lines
def encode_lines(lines: Lines, *, commit: str) -> bytes        # CoverageDataError over 8 MiB
def decode_lines(raw: bytes) -> tuple[Lines, str]              # strict; CoverageDataError
def lost_lines(before: Lines, after: Lines) -> Lines
def count_lines(lines: Lines) -> int
def format_ranges(lines: Lines, *, limit: int = 50) -> tuple[str, ...]    # "src/a.py:10-12", "+N more"

class ScopeIndex:                                               # built from source text with ast
    def scope_at(self, line: int) -> str | None                 # normalised qualname; None = module level
def scope_index(source: str) -> ScopeIndex | None               # None when the text does not parse

@dataclass(frozen=True, slots=True)
class ArchivedDeps: functions: frozenset[tuple[str, str]]; modules: frozenset[str]; data: frozenset[str]; opaque: bool
def encode_archived_deps(deps: Mapping[str, ArchivedDeps | None]) -> bytes
def decode_archived_deps(raw: bytes) -> dict[str, ArchivedDeps | None]      # strict; CoverageDataError

@dataclass(frozen=True, slots=True)
class Explanation: restore: tuple[str, ...]; unexplained: Lines
def explain_lost(lost: Lines, archived: Mapping[str, ArchivedDeps | None],
                 scopes: Mapping[str, ScopeIndex | None]) -> Explanation
```
`reduce_report`: input is coverage.py's json report (`{"files": {<path>: {"executed_lines": [int, …]}}}`). Over
64 MiB, not UTF-8 JSON, wrong shapes, a line outside `1..MAX_LINE`, more than `MAX_FILES` files, a relative key
with an empty, `.` or `..` segment or a backslash, or an absolute key with a `..` segment: `CoverageDataError`. An
absolute key below `project_root` is made relative; an absolute key outside it is dropped (a dependency, not the
project). Keys equal to or below an `exclude` prefix are dropped (D9). Files without executed lines are dropped.
`decode_lines`/`decode_archived_deps` apply the same path rule and reject unknown keys, a wrong `version` and
unsorted or overlapping ranges. Stored shape: `{"version": 1, "commit": "<hex>", "files": {"<path>": [[a, b], …]}}`
and `{"version": 1, "tests": {"<id>": null | {"f": [[path, qualname], …], "m": [...], "d": [...], "o": bool}}}`.

`scope_at`: the body lines of a function belong to it; decorators and the `def` line belong to the enclosing scope;
the qualname is the chain of enclosing classes up to and including the first function (`C.m`; a nested function or
class inside `f` is `f`); class-body lines outside methods are the class chain; everything else is `None`. This is
`C.selection_normalize_qualname` applied to the code object that holds the line.

`explain_lost` (O9.6): for a lost line `(F, n)` with `q = scopes[F].scope_at(n)` (unknown when there is no index):
1. a test without data (`None` or `opaque`) maps to every lost line;
2. tests with data are candidates when `F` is among their function paths, modules or data;
3. narrowing: `q` is a string and some candidate has `(F, q)` in `functions` -> only those; `q is None` and some
   candidate has `F` in `modules` -> only those; otherwise all candidates stay;
4. the line is explained when 1-3 give at least one test. `restore` is the sorted union; `unexplained` the rest.

```python
# adapters/pytest.py
@dataclass(frozen=True, slots=True)
class GeneratedControls:
    coverage_json: str | None = None     # absolute path; token only on a coverage-measuring full plan
    ignore_dir: str | None = None        # absolute path, a direct child of the resolved project root

GENERATED: contextvars.ContextVar[GeneratedControls | None]     # default None; set by operations for one execute()
ARCHIVE_IGNORE_ENV = "PTEST_PYTEST_ARCHIVE_IGNORE"

def declared_json_report(config: C.Config, plan_execution: str) -> str | None
    # path a json report is declared with in ptest-owned argv (args, requested coverage_args, full_args on a
    # full plan): "--cov-report=json" / "--cov-report json" -> "coverage.json"; "json:PATH" -> PATH; else None
def coverage_json_token(config: C.Config, plan_execution: str) -> tuple[str, ...]
    # ("--cov-report=json:" + path,) iff GENERATED has coverage_json, plan_execution == "full",
    # measures_coverage(config, "full") and declared_json_report(config, "full") is None
def ignore_token(config: C.Config) -> tuple[str, ...]            # ("--ignore=" + ignore_dir,) or ()
```
Placement in `prepare` and `prepare_advanced`: the coverage token directly after `requested_coverage(config)`
(part of the tuple `reject_unowned_controls` checks); the ignore token directly after the
`reject_unowned_controls` call and before `full_args`, the worker controls and every positional (a `selected`
plan keeps its files as the argv tail). `env_updates` gets `(ARCHIVE_IGNORE_ENV, ignore_dir)` when set;
`generated` gets the D20 labels. A `coverage_json` that is not absolute, or an `ignore_dir` that is not a direct
child of `str(_project_root(config).resolve())`, raises `native-config-invalid`. With `GENERATED` unset the argv,
env and summary are byte-identical to today. `requested_coverage`, `measures_coverage`, `coverage_proof`,
`split_coverage_tokens`, `coverage_tokens_valid` and the profile catalog are not changed.

Bridge (`runtime/pytest_bridge.py`; it runs in the project interpreter and cannot import `ptest`):
`_owned_ignore() -> str | None` reads `PTEST_PYTEST_ARCHIVE_IGNORE`; a value that is not an absolute, normalised
direct child of `PTEST_PYTEST_CHECKOUT_ROOT` is a refusal (`archive ignore binding is invalid`). With an owned path:
(a) `run()` drops exactly the token `--ignore=<owned>` from the tuple it hands to `_reject_full_addopts`;
(b) `_validate` (controller and worker side) removes the owned path from the effective `ignore` list and the owned
token from the invocation tokens before the narrowing loop; what is left is judged as today;
(c) `_refresh_runtime_facts` stores `ignore` without the owned path (an emptied list as `None`), so the runtime
identity is the same with and without the archive. Every other `--ignore` keeps today's refusal.

### 2.5 T4: session, advice, decision

```python
# optimize_session.py
SCHEMA_VERSION = 1; DIR_NAME = "optimize"; PHASES = ("before", "prune", "speed", "after", "finished")
DEFAULT_BUDGET_H = 4.0; MIN_BUDGET_H = 0.5; MAX_BUDGET_H = 24.0; PRUNE_CAP_S = 3600
FAILED_CAP = 10_000; AFTER_RUNS_MAX = 3; BEFORE_RED_MAX = 2
BOUNDS: Mapping[str, int]            # D5; the closed set of file names
class SessionError(Exception):       # .kind in {"damaged", "busy", "unavailable"}; .file: str | None

@dataclass(frozen=True, slots=True)
class Target: test_id: str; file: str; baseline_s: float

@dataclass(frozen=True, slots=True)
class Session:
    version: int; phase: str; child: str | None; created_at: float
    budget_s: int; prune_budget_s: int; speed_budget_s: int
    phase_started: Mapping[str, float]
    yardstick: Mapping[str, str]                     # part name -> sha256 hex
    before_commit: str | None; before_serial_s: float | None; before_reducible_s: float | None; before_tests: int | None
    targets: tuple[Target, ...]                      # closed list, at most C.OPTIMIZE_TARGET_CAP
    before_red_runs: int; after_runs: int; after_reused: bool
    restore_round: int; compared_commit: str | None
    problem: str | None                              # None | "no-line-data"
    failed_overflow: bool

def budgets(hours: float) -> tuple[int, int]                    # (prune_s, speed_s); ValueError outside 0.5..24
def directory(domain, checkout, *, create: bool) -> Path | None
def active_phase(domain, checkout) -> str | None                # one bounded read; never raises, never creates
def load(directory: Path) -> Session | None                     # None: no session.json; SessionError("damaged")
def create(directory: Path, *, now: float, budget_h: float, yardstick: Mapping[str, str], child: str | None) -> Session
def save(directory: Path, session: Session) -> None             # atomic
def locked(directory: Path) -> ContextManager[None]             # SessionError("busy") after 2 s
def advance(session: Session, phase: str, *, now: float) -> Session    # forward only, else ValueError
def seconds_left(session: Session, *, now: float) -> float | None      # for prune/speed; negative when over
def write_file(directory: Path, name: str, data: bytes) -> Path # name in BOUNDS; ValueError over the bound
def read_file(directory: Path, name: str) -> bytes | None       # None: absent; SessionError("damaged") otherwise
def remove_file(directory: Path, name: str) -> None
def append_failed(directory: Path, ids: Iterable[str]) -> bool  # True when the cap was hit (ids past it are dropped)
def read_failed(directory: Path) -> frozenset[str]
def record_timings(directory: Path, timings: Mapping[str, float]) -> None    # merges; newest wins
def read_timings(directory: Path) -> dict[str, float]
def read_mark(directory: Path | None) -> float | None           # None: absent; SessionError when unreadable
def write_mark(directory: Path, value: float) -> None
def new_raw_report(directory: Path) -> Path                     # <dir>/cov-<32 hex>.json, not created
def sweep_raw_reports(directory: Path) -> None                  # removes cov-*.json regular files it owns
def finish(directory: Path, session: Session | None, *, outcome: str, summary: Mapping[str, object], now: float) -> None
def read_last(directory: Path) -> dict | None
def yardstick_parts(*, launcher, args, full_args, coverage_args, test_roots, files: Mapping[str, bytes]) -> dict[str, str]
def yardstick_changes(stored: Mapping[str, str], current: Mapping[str, str]) -> tuple[str, ...]   # sorted part names
def declares_json_report(text: str) -> bool                     # plain text: --cov-report[= ]json
```
Yardstick part names: `launcher`, `args`, `full_args`, `coverage_args`, `test_roots`, and each existing file of
`.ptest.toml`, `pyproject.toml`, `pytest.ini`, `tox.ini`, `setup.cfg`, `.coveragerc`. A file that appears or
disappears is a change. `outcome` values: `clean`, `nothing-changed`, `lost-lines`, `after-runs-exhausted`,
`aborted`. `load` rejects unknown keys, wrong types, an unknown phase, more than 40 targets, bad hex, negative
numbers and a wrong `version`. All files via `files.ensure_private_dir`, `files.publish_atomic`,
`files.read_regular(dir, name, bound + 1)`; a symlink or non-regular file is `damaged`.

```python
# optimize_advice.py (pure)
MIN_REDUCIBLE_S = 600.0; MIN_SHARE = 0.30; REGROW_FACTOR = 1.25; REGROW_MIN_S = 300.0
@dataclass(frozen=True, slots=True)
class Facts: reducible_s: float; serial_s: float; half_count: int; tests: int
def measure(times: Sequence[float]) -> Facts | None          # None for no times or non-finite input
def decide(facts: Facts, mark: float | None, *, quiet: bool = False) -> tuple[bool, float | None]   # (print, new mark)
def render_line(facts: Facts, *, child: str | None = None) -> str
```
`decide` (O12): print iff `R >= 600` and `R >= 0.30 * S` and (`mark is None` or (`R >= 1.25 * mark` and
`R - mark >= 300`)) and not `quiet`. New mark: `R` when printing; else `min(mark, R)` when a mark exists; else `None`.
`half_count`: fewest tests, slowest first, whose times sum to `>= S / 2`. Reducible via `C.optimize_reducible_s`.

```python
# optimize.py (pure; imports contracts, render, next_action only; never T1-T3 modules)
@dataclass(frozen=True, slots=True)
class Outcome: lines: tuple[str, ...]; next: C.NextAction; exit_code: int
@dataclass(frozen=True, slots=True)
class TargetRow: test_id: str; baseline_s: float; now_s: float | None; state: str   # open|faster|left-slow|archived|gone
@dataclass(frozen=True, slots=True)
class Summary:
    archived: int; restored: int; faster: int; left_slow: int; not_attempted: int
    serial_before_s: float | None; serial_after_s: float | None
    lost: tuple[str, ...]; restore: tuple[str, ...]

FASTER_SHARE = 0.8
def optimize_command(child: str | None, action: str | None = None) -> str   # action: None|"start"|"done-prune"|"done-speed"
def format_left(seconds: float) -> str
def target_state(baseline_s: float, now_s: float | None, *, left_slow: bool, archived: bool, present: bool) -> str
def no_session(*, full_run_s: float | None, budget_h: float = 4.0, child: str | None = None) -> Outcome
def no_session_abort() -> Outcome
def refuse(code: str, *, child: str | None = None, detail: str = "") -> Outcome
def before(*, child, dirty: bool, red_runs: int, problem: str | None) -> Outcome
def prune(*, child, seconds_left: float, worklist_path: str, groups: int, targets: int) -> Outcome
def check_failed(*, child, phase: str, violations: Sequence[str]) -> Outcome
def speed(*, child, seconds_left: float, rows: Sequence[TargetRow], worklist_path: str) -> Outcome
def after(*, child, dirty: bool, runs: int, reused: bool, problem: str | None,
          restore: Sequence[str] = (), unexplained: Sequence[str] = (), commits: Sequence[str] = ()) -> Outcome
def not_comparable(*, child, changed: Sequence[str]) -> Outcome
def finished(*, outcome: str, summary: Summary) -> Outcome
def aborted(*, before_commit: str | None, archived: Sequence[str], commits: Sequence[str]) -> Outcome
def damaged(*, file: str, action: bool) -> Outcome
def busy(*, action: bool) -> Outcome
```
`refuse` codes (closed): `not-pytest`, `needs-child`, `unknown-child`, `child-not-allowed`, `child-name`,
`session-active`, `wrong-phase`, `no-session`, `unknown-option`, `two-actions`, `bad-budget`,
`budget-without-start`, `bad-done`, `archive-exists`, `addopts-json`, `no-coverage`, `dot-root`,
`path-collision`, `not-initialized`. Every function returns the row of table 2.1 for its situation, never
raises, and builds every `C.NextAction` through one `_decision` helper that cleans and cuts the reason (a
construction error returns `next_action.UNAVAILABLE`). `target_state`: `archived` > `left-slow` > `gone`
(not present) > `faster` (`now_s is not None and now_s < 0.8 * baseline_s`) > `open`. `after(restore=…)` with a
non-empty list is row A4. Status lines carry the facts the spec asks for: N1 the O4 estimate (three lines:
two `ptest --full --cov` runs and `F` or `full-run time unknown`; `estimate about <2F+budget>, worst case
<3F+budget>`; full runs hold every test slot); `before` the O5.2 rule; `prune` the worklist path and "archive
only clear redundancy; when unsure, keep the test; one commit per cluster"; `speed` one `before → now` row per
target and the one-attempt rule; `after` runs used of 3, the O9.3 rule, the tests to restore (`git mv` back, drop
the row) and the commits to revert for unexplained lines; `finished` the O11.1 summary with
`coverage: no covered line lost` or the lost lines; `aborted` the before commit and both undo ways.

### 2.6 T5: guide, help, changelog

- `checklist._RECIPE_FILES` gets the last entry `"optimize": "recipes/optimize.md"`. `GUIDE_RECIPES` stays `("tests",)`.
- `help.py`: topic key `"optimize"` after `"release"` in `_TOPIC_TEXTS`; overview line
  `  ptest optimize                  # guided cleanup of a slow suite; only the user starts it (see ptest help optimize)`
  after the `ptest release` line; the topics line of the overview ends `… update release optimize`.
- `agent_rules._PREVIOUS_GUIDE_SHA256S` gets, as the first entry:
  `# c85be09 (0.8.0-0.9.1): guide before the 0.10.0 slow-tests advice line.` /
  `"e1aa13f84669c02b9fbb47f11352f42fa880137e6527b7c42fadd1a871d0870f",`
- `docs/changelog.md`: new section `## Unreleased` directly under the title (line 3).
- Recipe `src/ptest/resources/recipes/optimize.md` starts `# Optimizing a test suite\n`; headings `## The loop`,
  `## Prune`, `## Speed up`, `## ARCHIVE.md template`, `## Restore`, `## Review`; under 64 KiB.

### 2.7 T6: CLI and run path (T6-internal, pinned for review)

```python
# cli.py: new ParsedArgs fields
optimize_action: str | None = None      # None | "start" | "done-prune" | "done-speed" | "abort"
optimize_budget_h: float | None = None
optimize_child: str | None = None
optimize_error: str | None = None       # a refuse code of 2.5

# optimize_cmd.py
def run(parsed, cwd: Path) -> int                                   # the whole command; never raises
def advance_before(domain, config, directory, session, *, now) -> Session   # idempotent before -> prune step (D12)

# optimize_run.py  (every function is best effort and never raises)
def begin(domain, config, request) -> RunContext | None            # sets pytest_adapter.GENERATED, the D17 note
def end_controls(ctx) -> None                                       # resets the context variable
def finish(ctx, result, evidence: Mapping | None) -> None           # session ingestion, raw file removal, O12 line
```
`operations.execute` calls `begin` before `_execute`, `end_controls` in its `finally`, `finish` after
`_record_repeat`. `_execute` fills a context-variable sink with the run's per-test records
(`native_evidence.inventory.tests`, else the node outcomes of the selection ingest sink).

## 3. Shared-file content (applied to feature/optimize before any task forks)

One file: `src/ptest/contracts.py`. Three exact edits. No test changes are needed for them: every pinned
rejection in `tests/ng/test_next_action.py` still holds.

**Edit A.** Replace

```python
NEXT_FIX_COMMAND = "ptest"
NEXT_RUN_COMMAND_PATTERN = re.compile(
    r"ptest doctor --fix|ptest release [0-9a-f]{32}")
NEXT_REASON_MAX_CHARS = 79
```

with

```python
NEXT_FIX_COMMAND = "ptest"
#: A monorepo child as it may appear inside a generated ``ptest optimize``
#: command (0.10.0): plain path segments only, so the command stays inert.
NEXT_OPTIMIZE_CHILD = (
    r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}"
    r"(?:/[A-Za-z0-9_][A-Za-z0-9._-]{0,63}){0,7}")
NEXT_OPTIMIZE_CHILD_PATTERN = re.compile(NEXT_OPTIMIZE_CHILD)
NEXT_RUN_COMMAND_PATTERN = re.compile(
    r"ptest doctor --fix|ptest release [0-9a-f]{32}"
    r"|ptest --full --cov(?: --again)?"
    r"|ptest optimize(?: " + NEXT_OPTIMIZE_CHILD + r")? --done (?:prune|speed)")
#: ``fix-setup`` inside an optimize session names the optimize call to repeat.
NEXT_OPTIMIZE_FIX_COMMAND_PATTERN = re.compile(
    r"ptest optimize(?: " + NEXT_OPTIMIZE_CHILD + r")?(?: --done (?:prune|speed))?")
NEXT_REASON_MAX_CHARS = 79
```

**Edit B.** In `NextAction.__post_init__` replace

```python
        if action in (NextActionKind.FIX_FAILURES, NextActionKind.FIX_SETUP):
            if self.command != NEXT_FIX_COMMAND:
                raise ValueError("next_action.command must be the fix command")
        elif action is NextActionKind.RUN:
```

with

```python
        if action is NextActionKind.FIX_FAILURES:
            if self.command != NEXT_FIX_COMMAND:
                raise ValueError("next_action.command must be the fix command")
        elif action is NextActionKind.FIX_SETUP:
            if (self.command != NEXT_FIX_COMMAND
                    and not NEXT_OPTIMIZE_FIX_COMMAND_PATTERN.fullmatch(
                        self.command)):
                raise ValueError("next_action.command must be the fix command")
        elif action is NextActionKind.RUN:
```

**Edit C.** Directly after the function

```python
def selection_test_file(nodeid: str) -> str:
    """The test file part of a node id (text before the first ``::``)."""
    return nodeid.split("::", 1)[0]
```

insert (two blank lines before and after, as between the neighbours)

```python
def selection_function_id(nodeid: str) -> str:
    """The test function of a node id: the id without its parameter part.

    ``a/test_x.py::test_y[p-1]`` -> ``a/test_x.py::test_y``. A file id (no
    ``::``) and an id without a parameter part come back unchanged.
    """
    file, sep, rest = nodeid.partition("::")
    if not sep:
        return nodeid
    return file + sep + rest.split("[", 1)[0]


#: ptest optimize (0.10.0): seconds of a test no rewrite is expected to
#: remove (spec O6.3b, O12), and the closed number of speed-up targets of
#: one session (spec O6.3b, O8.6).
OPTIMIZE_REDUCIBLE_FLOOR_S = 0.5
OPTIMIZE_TARGET_CAP = 40


def optimize_reducible_s(total_s: float) -> float:
    """Reducible time of one test: ``max(0, t - 0.5 s)``."""
    return max(0.0, float(total_s) - OPTIMIZE_REDUCIBLE_FLOOR_S)
```

## 4. Negative contracts (tests, not prose)

- O15.1: no code path opens a project file for writing, and no git command outside D19 runs. T6 test: the
  repository tree and `.git` are byte-identical around every `ptest optimize` call, in every phase, also `--abort`.
- O15.2: around every `ptest optimize` call the state domain is byte-identical outside
  `checkouts/<id>/optimize/` (history store, baseline, selection store, `verified`, `lastgreen`, `next-outcome.json`).
- O15.3: with no session and no `tests_archive/ARCHIVE.md`, adapter argv, env and summary are identical with
  `GENERATED` unset (T3), and a run's stderr, exit and `--result-json` are unchanged (T6 pins against a run
  with the hooks patched out).
- O15.4: no socket, no subprocess other than git (D19) in `optimize*`, `archive` modules; no new config key.
- O15.5: a session in checkout A is invisible to checkout B and to a sibling child (T6).
- O5.4: `coverage_proof`, `repr(RunnerConfig)` and `doctor_fix.plan_all(...).change_count` are equal with and
  without a session; a later `ptest --full --cov` at the same tip reuses the after run.
- Doctor TIMING-001, `next_action.decide_next`, the config schema and `history._reconcile_full_inventory`
  are untouched: no task owns `doctor.py`, `next_action.py`, `config.py`.

## 5. Per-task scope, acceptance and tests

Every new test names its spec clause as oracle. Hostile-input tests are one table per trust boundary.

### T1: archive module and invisibility

Owns: `src/ptest/archive.py`, `src/ptest/source.py`, `src/ptest/selection.py`, `src/ptest/impact.py`,
`src/ptest/source_index.py`, `src/ptest/selection_planner.py`, `src/ptest/selection_ingest.py`,
`src/ptest/selection_engine.py`, `tests/ng/test_archive.py`, `tests/ng/test_archive_invisible.py`, and (only if
a pinned behaviour moves) `tests/ng/test_source.py`, `tests/ng/test_selection.py`, `tests/ng/test_impact.py`,
`tests/ng/test_source_index.py`, `tests/ng/test_selection_planner.py`, `tests/ng/test_selection_ingest.py`,
`tests/ng/test_selection_engine.py`.

Acceptance:
1. 2.2 API as written. The template of 2.2 parses to 2 rows and 1 left-slow item.
2. `tests/ng/test_archive.py`: predicate table (`tests_archive`, `tests_archive/x`, `tests_archive2`,
   `a/tests_archive/x`, `../tests_archive/x`, absolute, non-str); D8 table; `ignore_dir` (no dir, dir without
   `ARCHIVE.md`, `ARCHIVE.md` symlink, `tests_archive` symlink, claimed by config, present); one hostile-input
   table for `parse`/`load` (O14.4: empty file, over 1 MiB, not UTF-8, NUL, no table, two tables, wrong header,
   4 and 6 cells, unknown reason, missing covering test, `duplicate-of` with another covering id, duplicate id,
   id with `..`, absolute id, id under `tests_archive/`, id with a parameter part, stray text after the table,
   unknown `## ` heading, bad left-slow item); `check` V1-V7 each with one case just failing and the clean case
   (O17.6 rows: row without file, file without row, test in `failed`); `archive is None` -> `()`.
3. `tests/ng/test_archive_invisible.py` (real tmp git repositories, in-process, no pytest run; O17.9):
   snapshot digest equal before and after adding, editing and deleting tracked files below `tests_archive/`;
   no `unknown-input` and no `policy-changed` for them; `git mv tests/a/test_x.py tests_archive/tests/a/test_x.py`
   gives a plan that is not `full` (static `choose_plan` and `impact.plan`), while deleting the same test
   without an archive copy keeps today's result; deleting `tests_archive/` in one commit selects nothing;
   `iter_python_files`/`build_project_index` skip the directory; ingest drops hidden dependency paths; with
   `tests_archive` named in `input_roots` nothing is hidden.
4. Existing suites of the touched modules stay green through bare `ptest --base feature/optimize`.
Abuse cases: symlinked `tests_archive` or `ARCHIVE.md` (never followed), 1 GiB `ARCHIVE.md` (bounded read),
archive with 1e6 files (entry bound), ids that try to leave the project.

### T2: readers and worklist

Owns: `src/ptest/history.py`, `src/ptest/selection_store.py`, `src/ptest/optimize_worklist.py`,
`tests/ng/test_optimize_readers.py`, `tests/ng/test_optimize_worklist.py`, and (only if needed)
`tests/ng/test_history.py`, `tests/ng/test_selection_store.py`.

Acceptance (O17.5):
1. 2.3 API as written; `history.py` and `selection_store.py` change by additions only.
2. `test_optimize_readers.py`: for each reader, on a store built with the real writers (`history.publish_outcome`
   factories, `SelectionStore.update`): values are right; the store file bytes, its mtime and the directory
   listing (no journal, no marker) are identical before and after; `None` for a missing store, a truncated store,
   random bytes, a store over its size cap, a symlinked store, a foreign project id; the dependency reader joins
   a fixture's context and reports `opaque`.
3. `test_optimize_worklist.py`, one case per rule: same-file identical sets group; another file does not; opaque
   does not; empty after D10 does not; a parameterised function is one member; `t = 2.0` is no target and
   `t = 2.01` is; the 80% prefix stops at the smallest prefix (a case with one test more just below 80%); 41
   candidates give 40 targets; ranking and ties; `deps=None` gives the "no dependency data" section; `build` and
   `render_markdown` twice give equal bytes; input order does not change the bytes; a control character in an id
   never reaches the markdown raw; 100 000 synthetic tests stay under 2 MiB and under 2 s.
Abuse cases: damaged store (None, never an exception), huge id, id with a newline or backtick.

### T3: coverage lines and pytest generated controls

Owns: `src/ptest/optimize_coverage.py`, `src/ptest/adapters/pytest.py`, `src/ptest/runtime/pytest_bridge.py`,
`tests/ng/test_optimize_coverage.py`, `tests/ng/test_pytest_generated_controls.py`, and (only if needed)
`tests/ng/test_pytest_adapter.py`, `tests/ng/test_pytest_bridge_unit.py`, `tests/ng/test_coverage_on_request.py`.

Acceptance:
1. 2.4 API as written.
2. `test_optimize_coverage.py`: reduce a real-shaped report to ranges; exclusion prefixes; absolute path below
   and outside the root; one hostile-input table (O14.4: empty, not JSON, over 64 MiB, `files` not an object,
   `executed_lines` with a string, 0, a negative or a huge number, `../x` key, `a/../b` key, backslash key, 50 001
   files, nesting bomb); encode/decode round trip, over 8 MiB refused, strict decode table; `lost_lines`;
   `scope_at` for module line, function body, decorator line, method, nested function, class body;
   `explain_lost` (O17.8): a lost line maps to the one archived test that holds its function; falls back to the
   file when no candidate has the function; a module-level line uses `modules`; a test without data maps to
   every line; a line nobody holds is `unexplained`.
3. `test_pytest_generated_controls.py`, adapter part (O17.4, in-process): the coverage token is present only for
   plan `full` + measuring coverage + `GENERATED.coverage_json`; absent for `scoped`, `selected`, a full plan
   without `--cov`, and with a json report declared in `args`, `full_args` or `coverage_args` (each spelling);
   `coverage_proof(config)` and `repr(config.runner)` are equal with and without `GENERATED`; the ignore token is
   present on scoped, selected and full plans, sits after the checked controls and before the files, the selected
   files stay the argv tail; a user `--ignore` in `args` is still refused on a full plan; with `GENERATED` unset
   `prepare`/`prepare_advanced` return the same `PreparedRun` as before the change.
4. Same file, bridge part (real pytest through the bridge in a tmp project; boundary documented in the module
   docstring; O17.9 collection): a full run with the owned ignore passes and does not collect a test below
   `tests_archive/`; the same run without the env binding is refused; another `--ignore` path is refused; the
   runtime identity of a run with and without the owned ignore is equal; a wrong binding (outside the root, two
   levels deep, relative) is refused; with two workers the run passes; a coverage full run writes the json file
   at the bound path.
Abuse cases: binding that points outside the checkout, token smuggling through `coverage_json` (must be one argv
element, absolute), hostile `cov.json`.

### T4: session, advice, decision

Owns: `src/ptest/optimize_session.py`, `src/ptest/optimize_advice.py`, `src/ptest/optimize.py`,
`tests/ng/test_optimize_session.py`, `tests/ng/test_optimize_advice.py`, `tests/ng/test_optimize_decision.py`.

Acceptance:
1. 2.5 API as written.
2. `test_optimize_session.py` (fixture domain in `tmp_path`): `budgets` table (0.5, 2, 4, 24; 0.49 and 24.01
   refused); create/load round trip; directory mode 0700, files 0600; `advance` only forward; `seconds_left`
   keeps counting across a reload (O3.5); one hostile-input table per file (O17.3, O14.4: empty, over its bound,
   not JSON, unknown key, wrong version, unknown phase, 41 targets, symlink, directory in place of the file) ->
   `SessionError("damaged")` with the file name, never a fresh session; `active_phase` returns `None` and creates
   nothing on every such row; `append_failed` cap at 10 000; `record_timings` merge; `finish` keeps `mark.json`
   and `last.json`, removes the rest, `session.json` last; `sweep_raw_reports` removes only `cov-*.json` regular
   files; yardstick parts and changes (a changed `coverage_args`, `test_roots`, `pytest.ini`, a new `tox.ini`);
   `declares_json_report` table.
3. `test_optimize_advice.py` (O17.11): `R` = 9 min never prints; 30% just below and at; 1.25 just below and at;
   5 min just below and at; no mark + qualifying `R` prints and sets the mark, the same `R` again is silent; a
   mark set at session end keeps the same `R` silent; the mark only moves down between prints; `quiet` (D18);
   `half_count`; the example line of the spec (`44 of 60 min`, `186 tests`) byte for byte; the child form.
4. `test_optimize_decision.py`: one table over every row of 2.1 (action, command, reason, exit); every reason
   is 1..79 printable characters; `format_left` (59 s, 60 s, 38 min, 60 min, 100 min); commands with and
   without a child are accepted by `C.NextAction`, and hostile children (`a;b`, `a b`, `-x`, `../x`, 9 segments)
   are rejected by `C.NEXT_OPTIMIZE_CHILD_PATTERN`; `target_state` table (O17.7: left-slow is closed; 79% faster,
   80% open); N1 fallback when the child makes the reason too long; a hostile violation text (escape sequence,
   newline) is rendered inert.
Abuse cases: forged session file that claims a later phase with no data (T6 handles the missing data as E1),
oversized files, symlinks.

### T5: guide recipe, agent-guide line, help, changelog

Owns: `src/ptest/resources/recipes/optimize.md`, `src/ptest/checklist.py`, `src/ptest/help.py`,
`src/ptest/agent_rules.py`, `src/ptest/resources/repository-agent-guide.md`, `docs/ptest-agent.md`,
`docs/changelog.md`, `README.md`, `tests/ng/fixtures/previous-guides/c85be09-ptest-agent.md`,
`tests/ng/test_optimize_docs.py`, `tests/ng/test_help.py`, `tests/ng/test_checklist.py`,
`tests/ng/test_agent_rules.py`, `tests/ng/test_resources.py`, `tests/ng/test_writing_tests_guidance.py`,
`tests/ng/test_agent_assessment_contract.py` (golden hashes only if they move; they should not, the version stays),
`tests/ng/test_remote_cli.py` (only the hash literal and its oracle comment in
`test_agent_guidance_is_byte_identical`, acceptance 6; this pin does move: the test hashes `docs/ptest-agent.md`,
and it is the only place in the repository besides 2.6 that holds the old hash).

Acceptance:
1. 2.6 as written. The two guide files stay byte-identical and get exactly the one line of 2.1. Commit the
   guide change once: `test_every_shipped_guide_version_hashes_into_previous_set` walks git history, so an
   intermediate committed version would need its own hash.
2. The fixture `c85be09-ptest-agent.md` is `git show c85be09:src/ptest/resources/repository-agent-guide.md`
   (sha256 `e1aa13f8…870f`). `test_optimize_docs.py` (O17.12): its hash is in `_PREVIOUS_GUIDE_SHA256S`; a
   `difflib` comparison of fixture and current guide is exactly one added line, no removed line, and the added
   line equals 2.1; the guide has at most 60 lines; `ptest guide optimize` prints the recipe; the recipe holds
   the six headings, the template of 2.2 byte for byte, the three reasons, `left-slow:`, `git mv`, "one attempt",
   "when unsure, keep the test", `--done prune`, `--done speed`, `--abort`, and the statement that only the user
   runs `--start`; `ptest help optimize` exits 0 and holds `--start`, `--budget`, `--done prune`, `--done speed`,
   `--abort`; the overview holds `ptest optimize`.
3. `test_help.py`: `"optimize"` joins `VALID_TOPICS` and the banned-terms list of topics.
4. Changelog `## Unreleased`: the command and its phases, the archive and its invisibility, the advice line and
   its thresholds, "ptest never edits or deletes a test", "run `ptest rules --apply` for the new guide line",
   no behaviour change without a session and without `tests_archive/ARCHIVE.md`.
5. README: one short subsection `ptest optimize` (what it does, who starts it, where the recipe is).
6. Guide pin: `tests/ng/test_remote_cli.py::test_agent_guidance_is_byte_identical` pins sha256 of
   `docs/ptest-agent.md` to `e1aa13f8…870f`, the bytes before this change, so the one O13.1 line turns it red.
   Re-pin it in the same commit as the guide change (the single guide commit of acceptance 1) to
   `9d18282f56322d16c4ac8f9afff55ed5849b5c2e73fdf28836b01ab5bf7c5f0b`. That value is computed from the frozen
   text of 2.1 (current guide + the one line at its place, 58 lines), not read off the edited file: if the
   committed guide hashes differently, the guide bytes are wrong, not the pin. Oracle, named in a comment at
   the pin: the test was the 0.9.0 remote spec's "guidance unchanged" contract (M4, acceptance 12:
   `docs/ptest-agent.md` is byte-identical to the 0.8.1 copy); O13.1 now changes the guide deliberately, and
   the pin keeps guarding against any other edit. Change the hash literal and that comment only: the test
   keeps its name and its assertion, nothing else in the file moves, and the test is not deleted, skipped or
   loosened.
The help topic text (syntax block, verbatim):

```
ptest optimize: guided cleanup of a slow test suite. ptest never edits tests; the coding agent does.

Syntax:
  ptest optimize [<child>]                       # status and the next step
  ptest optimize [<child>] --start [--budget H]  # only the user decides this; H = 0.5 to 24 hours, default 4
  ptest optimize [<child>] --done prune          # check the archive, move to phase speed
  ptest optimize [<child>] --done speed          # move to phase after
  ptest optimize [<child>] --abort               # end the session; archive and commits stay
```

### T6: integration

dependsOn: T1, T2, T3, T4, T5.

Owns: `src/ptest/cli.py`, `src/ptest/operations.py`, `src/ptest/monorepo.py`, `src/ptest/contracts.py`,
`src/ptest/optimize_cmd.py`, `src/ptest/optimize_run.py`, `tests/ng/test_optimize_cli.py`,
`tests/ng/test_optimize_run.py`, `tests/ng/test_cli.py`, `tests/ng/test_command_model.py`,
`tests/ng/test_operations.py`, `tests/ng/test_next_action_operations.py`, `tests/ng/test_next_action_cli.py`.
(`contracts.py` and `monorepo.py` are owned in case a field is unavoidable; the plan needs no edit there.)

Scope:
1. `cli.py`: `"optimize"` in `_INSPECTION`; the parse branch beside `guide` (D1; fields of 2.7); the D16 collision
   flag; `_run_optimize(parsed, cwd)` beside `_run_release`, a thin call into `optimize_cmd.run`. A `C.Problem`
   from config resolution prints its normal line and then `fix-command · <code>`.
2. `optimize_cmd.py`: resolves the project (standalone, or the named child through
   `monorepo.preflight_children`), the domain (`platform.domain_paths`, no bootstrap, no `scheduler.initialize`)
   and the checkout; gathers facts (session, git D19, archive, readers, timings); calls the pure functions of
   T4; prints. Steps: `--start` (R-checks of 2.1, `sweep_raw_reports`, `create`); status per phase;
   `advance_before` (D12): needs `before.lines.json` at commit = `HEAD` = `read_baseline_head`, then worklist
   from `read_baseline_test_timings` + `read_test_dependencies`, `write_file("worklist.md")`, session with
   `before_commit`, `before_serial_s`, `before_reducible_s`, `before_tests`, `targets`, phase `prune`;
   `--done prune` (clean tree, `archive.load`/`check` with `read_failed`, then `archived-deps.json` from
   `read_test_dependencies` for `archive.archived_ids` matched by function id or file, `None` for a test without
   data, then phase `speed`); speed status (rows from targets, `read_timings`, `archive.covers`,
   `archive.is_left_slow`, file presence); `--done speed` (clean tree, D14, then phase `after`, or F2 when
   `HEAD == before_commit`); after status (D13: yardstick via `yardstick_parts` over the six files read with
   `files.read_regular` bound 1 MiB, measured files via `git diff --name-only` between `before_commit` and `HEAD`
   intersected with the before lines, `lost_lines`, scope indexes of the files with lost lines read no-follow,
   `explain_lost`); finish (summary, `write_mark` with the reducible time of the after baseline, `finish`);
   `--abort`.
3. `optimize_run.py` + `operations.py` call sites (2.7): `begin` computes `archive.ignore_dir` for every pytest
   run and, when `active_phase` is `before` or `after` and the request is a full-mode run without argv, shadow or
   probe, a `new_raw_report` path; with neither it sets nothing (O15.3). `finish`: (a) in an active session,
   failed and error ids of the run go to `append_failed`; (b) a green non-full run stores the times of the
   session's targets it ran (`record_timings`); (c) a coverage full run in phase before/after follows D12/D13: read
   the raw report (`files.read_regular`, bound 64 MiB + 1) or, when ptest-owned argv declares one, the declared
   path inside the project root (no-follow, read-only, never removed), `reduce_report` with
   `exclude = test_roots + ("tests_archive",)`, `encode_lines(commit=HEAD)`, `write_file`; a missing, oversized or
   refused report sets `problem = "no-line-data"`, a stored one clears it; the raw file is always removed;
   (d) without an active session, after a green real full run with `baseline_published`: O12 through
   `optimize_advice` and `read_mark`/`write_mark`, printed with `progress.emit(..., quiet=request.quiet)` before
   the `next:` line. Any exception in a hook means silence: output, exit status and result document stay as they
   are. One stderr line tells what the hook did (`ptest: optimize: before measurement stored; phase prune started`,
   `… after measurement stored`, `… tracked changes present, measurement not stored`), silenced by `-q`.

Acceptance (`tests/ng/test_optimize_cli.py` end to end through `cli.main` / the subprocess harness of
`tests/ng/support.py` with a fixture domain and real pytest; `tests/ng/test_optimize_run.py` in-process with
fabricated results):
1. O17.1: every R-row of 2.1 gives its exit and line; `--abort` without a session exits 0.
2. O17.2: a status call without a session creates nothing in the domain; the line is N1; `--start` creates the session.
3. O17.3: for each transition (before->prune, prune->speed, speed->after, finish) a failure injected before the
   final `save` leaves the phase and the next line unchanged, and the next call completes the step without a
   new full run; a damaged and an oversized `session.json` give `report`.
4. O17.4: the token is in the pytest argv (read from `-v runner:` or a patched `prepare`) only on `--full --cov`
   in phase before and after; not in prune/speed, not on scoped runs, not without a session; a project json
   report in `coverage_args` is read from its own path and not removed; a red before run ends `fix-failures`
   and the phase stays `before`; `doctor_fix.plan_all` and `coverage_proof` are equal with and without a session.
5. O17.6/7: `--done prune` refuses a dirty tree and each V-case with P3; P2 and S2 after the deadline (clock
   patched); a left-slow target is closed.
6. O17.8: each of changed `coverage_args`, `test_roots`, `pytest.ini`, measured source file gives A3 and prints no
   comparison; a lost line names the right archived test; after the restore and a clean rerun the session
   finishes F1; still lost after the round finishes F3 with the lines listed and no further `run`; F4.
7. O17.9: with `tests_archive/ARCHIVE.md` present a real run does not collect an archived test, also in a
   project with `test_roots = ["."]` (scoped run); a `git mv` into the archive followed by bare `ptest` runs
   no full suite; deleting `tests_archive/` in one commit runs nothing; without `ARCHIVE.md` no `--ignore`.
8. O17.10: `--abort` in each phase leaves the repository byte-identical and prints the before commit and both
   undo ways; the mark is unchanged.
9. O17.11 (wiring): a green full run with fabricated timings prints the line once, the next one is silent, the
   run's `next:` stays `continue`; red, reused, quiet, non-pytest and active-session runs print nothing.
10. O17.12: the O15.2 snapshot around every `ptest optimize` call of the journey; the O15.3 check; O15.5 with
    two checkouts and with two children; the recipe template parses with `archive.parse`.
11. One journey with real pytest from `--start` to F1 (before run, archive one duplicate with `git mv` and a row,
    `--done prune`, `--done speed`, after run) and one with a lost line and a restore. Keep the real-pytest
    tests few (each full run of the tiny project costs seconds); everything else runs in-process.
12. Existing `test_cli.py`, `test_command_model.py`, `test_operations.py`, `test_next_action_*` stay green; an
    existing test moves only if it pins the inspection-command list.
O17.13 (real smoke sessions) is the release step, not a task.

## 6. Risks

| Risk | Mitigation |
|---|---|
| Bridge change breaks full or parallel runs | T3 bridge tests run real pytest, serial and with two workers; behaviour without the env binding is unchanged |
| Runtime identity drifts when the archive appears or goes | D7 (c) with an equality test in T3; O17.9 e2e in T6 |
| Git reports the move into the archive as delete + add | T1 pairs it in `source.py` and `impact.py` (`moved_to_archive`), with a test |
| The selection store is per project: "latest run" may come from another worktree | accepted; the before run of this checkout is normally the newest; candidates are hints |
| A landed T1-T4 signature differs from section 2 | T6 runs after them and adapts; it reports the difference |
| T6 is the largest task | adapter and bridge moved to T3; glue lives in two new modules; the pure rules are done by T4 |
| Real-pytest e2e tests are slow | two journeys only; the rest in-process; module docstrings name the integration boundary |
| The O12 line shows up in ptest's own e2e suites | tiny suites have `R` far below 10 min; T6 asserts silence in one existing-style full run |
