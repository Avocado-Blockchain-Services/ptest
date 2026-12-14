# Design: ptest 0.9.0, remote full runs stage 1 (fake queue)

Created: 2026-12-14 · Author: architect-agent · Branch: feature/remote-fake-queue
(off local main 8bb7145) · Tasks T1-T5.

Specs:
- base: `docs/superpowers/specs/2026-10-02-remote-fake-queue-design.md`
- amendment: `docs/specs/2026-12-14-ptest-0.9.0-remote-fake-queue.md` (M1-M10).

The amendment wins wherever the two disagree. This document only decides what
the specs leave open. It also freezes every name that crosses a task boundary.

Keep it simple. Stage 1 is a development mode. It has no network, no GCP, no
coordinator slot, no `[setup]`, and no serializer for the simulated outcome.

## 0. Task graph and ordering

```
T1 remote_plan + history reader ─┐
T2 remote_pack ──────────────────┼──> T4 remote.py + cli.py wiring (dependsOn T1,T2,T3)
T3 remote_queue + remote_merge ──┘
T5 version 0.9.0 / changelog / help   (independent)
```

- T1, T2, T3 and T5 fork at the same base commit and never import each other.
- T4 forks only after T1, T2 and T3 are merged into the chain branch.
- No existing file is shared, so `sharedFileContent` is empty:
  - `history.py` belongs to T1;
  - `cli.py` belongs to T4;
  - `contracts.py` belongs to T5 (its PTEST_VERSION line only);
  - `help.py` belongs to T5.
- No task edits `contracts.py` other than T5. `next_action.py` is not edited
  at all.

Data flow (T4 owns the orchestration):

```
cli._main ──(PTEST_REMOTE=fake, CLI --full, no paths, pytest project/child)──> remote.run_project
  remote_queue.parse_scenario(env)                          T3  (Problem -> exit 2)
  history.read_baseline_file_weights(domain, checkout)      T1  (read-only, None on anything)
  remote_pack.list_sources(config)                          T2  (Problem unsafe-path/scan-limit/invalid-config)
  remote_plan.build_plan(root, test_roots, listing.files, weights=...)  T1
  empty plan -> RemoteOutcome(FAILED, 5)                    T3 type
  remote_pack.create_run_dir(domain)                        T2  (reclaims dead owners first)
    remote_pack.write_pack(listing, run_dir)                T2  (ChangedDuringRun -> 70)
    remote_pack.fresh(config, listing)                      T2  (False -> 70 changed-during-run)
    operations.resolve_compound_timeout(...)                existing
    FakeQueue.submit/status/results/cancel                  T3
    remote_merge.merge(job, states, documents, ...)         T3
  finally remote_pack.remove_run_dir(run_dir)               T2
  remote_merge.decide_next(outcome) -> ledger entry         T3 -> T4
```

## 1. Decisions

| # | Decision | Why |
|---|---|---|
| D1 | The simulated mark is a separate type, `remote_merge.RemoteOutcome` (M1). It has no `to_dict`, no JSON, and no RunResult field. | Construction alone keeps it out of every store; the regression tests still prove no writer runs. |
| D2 | The planner splits the **pack listing** (`Listing.files`, git tracked + untracked-not-ignored), not a separate filesystem walk. | Every bucket file is then guaranteed to be inside the tarball, and there is only one walk with one bound. |
| D3 | The scan limit is enforced in two places. `remote_pack.list_sources` enforces the existing source bounds (`source._MAX_FILES`, `_MAX_FILE_BYTES`, `_MAX_TOTAL_BYTES`, Git record limits), which is the "truncated walk" case. `remote_plan.build_plan` also refuses when `len(files) > source._MAX_FILES`. Both read the constants **at call time** (`source._MAX_FILES`, not a copied import) so tests can monkeypatch them. | Base §2/§3 and acceptance 3/4. |
| D4 | Measured and counted weights are mixed per **file**. With a baseline (`weights` is not None and at least one listed test file is a key), the run is measured. A file's weight is then `weights[file]` when present, else `static_count(file) * (240/400)` s. N uses `TARGET_TASK_WEIGHT_MEASURED_S`. Without a baseline, a file's weight is `static_count(file)` and N uses `TARGET_TASK_WEIGHT_COUNTED`. | Base §2 ("units the baseline doesn't cover are weighed by a static count") in one coherent unit. The two targets define one task's worth, so their ratio converts counts to seconds. |
| D5 | Static count per test file = `max(1, number of lines matching ^[ \t]*(async[ \t]+)?def[ \t]+test)`, decoded `utf-8` with `errors="replace"`. A file that cannot be read as a regular file (for example a symlink) counts 1. The fake's `collected/executed/passed` come from these counts. | Base §2 minimum 1 per file, and base §4 "counts come from the plan's static count". `collected >= 1` always holds. |
| D6 | A pytest config that `review_context._pytest_config_options` reports as dynamic refuses with exit 2: `invalid-config`, "cannot split: pytest collection settings are not literal (<config name>)". | Base §1: a project the planner cannot split refuses and never falls back to a local run. |
| D7 | Freshness is key-free. `remote_pack.fresh(config, listing)` re-runs `list_sources(config)` and compares the result for equality, including the per-entry lstat stamps `(st_dev, st_ino, st_mode, st_size, st_mtime_ns, st_ctime_ns)`. `write_pack` also raises `ChangedDuringRun` when an opened entry's fstat or kind differs from its listing stamp. The keyed input digest (`source.snapshot`) is **not** computed on the fake path. | Two `source.snapshot(domain=None)` calls draw different random keys, so their digests never match. With a real domain and no key file the digest is None, and `ensure_fingerprint_key` would write state. Nothing on the fake path consumes the digest. Stage 3 may add it. |
| D8 | `changed-during-run` is not a refusal. It is an undispatched `RemoteOutcome(INCOMPLETE, 70, reason="changed-during-run")` and ends `ptest: next: report · simulated incomplete: the code was not tested`. | Base §3 says exit 70. M4 only names dispatched outcomes. No fake-path outcome may end `rerun-once` or `continue`. |
| D9 | Refusals are `C.Problem`, raised and handled through the existing `_main` path (`_emit_error`, then `_record_exit`), giving exit 2 and `next: fix-command · <code>`. Codes: `invalid-config` (usage, flags, `PTEST_REMOTE`, `PTEST_REMOTE_FAKE`, unsplittable), `unsafe-path`, `scan-limit`. Problem `phase="remote"`. | M4 ("existing exit-2 decision"). No new problem code is needed, and contracts.py stays untouched. |
| D10 | Flag refusals are checked on parsed fields after `_parse_args`: `--workers` (`workers is not None`), `--no-setup`, `--cov`, `--result-json` (`result_path is not None`), and `--queue-timeout` through a new `ParsedArgs.queue_timeout_set` field (`field(default=False, compare=False)`, set by `_parse_execution`). `--shadow` and `--base` together with `--full` are already refused by the existing parser before any remote code runs (exit 2, "shadow execution requires automatic mode" / "--base is unavailable with --full"). The parser stays unchanged. | Acceptance 13 forbids changing unset behaviour. The `--shadow` test asserts exit 2, fix-command and the substring `shadow`. |
| D11 | `PTEST_REMOTE` is validated in `_main` only for run commands (`_LEDGER is not None`), right after `_parse_args` and the inspection/help early return. It is checked for every run command (bare, scoped, `--full`); unknown values give exit 2. `help`, `version`, `status`, `doctor`, `release` and the rest never read it. The check is an inline `os.environ.get("PTEST_REMOTE")` in `cli.py`. `ptest.remote` and the other `remote_*` modules are imported lazily, through a seam `cli._remote_api()` in the style of `_impact_api()`, and **only** when that value is non-empty. With the variable unset, no remote module is imported. | Base §1. Base acceptance 1 says no remote code path is entered. |
| D12 | The fake path covers **pytest** projects only. A standalone non-pytest project, and every non-pytest monorepo child, runs locally, unchanged. | Base §1 monorepo rule, applied the same way to standalone projects. |
| D13 | Each simulated child's ledger entry is recorded with label `""`, never its declaration. `next_action.aggregate` then adds no `child: ` prefix, so the line reads exactly `report · simulated …`. A worse local decision still wins by `C.NEXT_ACTION_PRECEDENCE`. With two or more simulated children tied on REPORT, `aggregate` appends ` +N more`, for example `report · simulated passed: the code was not tested +1 more`. Tests assert the `report · simulated ` prefix, or that exact suffixed text. | M7 and acceptance 11 give the literal text. |
| D14 | The monorepo exit with any simulated child is `remote_merge.worst_exit(codes)`, ranked 130 > 70 > 1 > any other non-zero (first seen) > 79 > 0. Without simulated children, the existing `monorepo.execute_full` first-failure code is unchanged. | Base §6. A local failure code (2, 5, 75, 124…) must never be hidden by 79. |
| D15 | Run dir: `<domain.root>/remote/<run_id>/`, mode 0700, holding `owner.json` and `source.tar`. Dead-owner reclaim reuses `scheduler._observe_process(pid)` and `scheduler._proven_gone(observed, absent, birth)`. When the recorded birth is null, only an ESRCH absence proves death. A dir with no readable `owner.json` is never reclaimed. Age is never used. | M6, base §3. |
| D16 | Time is injectable through the module-level seams `remote._monotonic = time.monotonic` and `remote._sleep = time.sleep`, which are looked up **at call time**. The queue comes from the factory seam `remote._make_queue(scenario) -> FakeQueue`, which returns `remote_queue.FakeQueue(scenario, clock=lambda: remote._monotonic())`. Queue and orchestrator therefore share one clock, and tests can patch `_make_queue` to keep the instance and read `.cancelled`. Hang, timeout and Ctrl-C then need no wall-clock waits. | Test budget below 2 s. `--timeout` has a floor of 1 s. |
| D17 | The deadline is `operations.resolve_compound_timeout(config.runner, C.RunRequest(mode=C.Mode.FULL, timeout_s=timeout_s), (None, None), estimate=sum(plan.test_counts))[0]`. History evidence is never read for it. | Base §5. |
| D18 | `docs/ptest-agent.md` and `src/ptest/resources/repository-agent-guide.md` are byte-identical: sha256 `e1aa13f84669c02b9fbb47f11352f42fa880137e6527b7c42fadd1a871d0870f` (both). | M4, acceptance 12. |

## 2. Frozen interfaces (exact; tasks must not invent alternatives)

### 2.1 T1: `src/ptest/history.py` (one added public function)

```python
def read_baseline_file_weights(domain: C.DomainPaths,
                               checkout: C.CheckoutIdentity) -> dict[str, float] | None:
    """Summed setup_s+call_s+teardown_s (None counts 0.0) per TestRecord.file of the
    published green baseline. Keys are checkout-root-relative POSIX paths exactly as
    TestRecord.file stores them (e.g. "tests/api/test_x.py"). Strictly read-only:
    _history_directory(create=False) -> path = dir / _STORE_NAME -> skip if absent or
    zero-byte -> _open_store_read_only(path, checkout) -> SELECT inventory FROM baselines
    WHERE singleton = 1 -> _inventory_from_dict(_decode_json(...)). Never writes a marker,
    never sets a store aside, never calls read_history/_open_store. Returns None on a
    missing dir/store, no baseline row, an empty inventory, or ANY exception."""
```

The planner's file paths (`Listing.files`) use the same form, project-relative
POSIX with no `./` prefix. Measured weights only match when the two agree.

### 2.2 T1: `src/ptest/remote_plan.py`

```python
TARGET_TASK_WEIGHT_MEASURED_S: float = 240.0
TARGET_TASK_WEIGHT_COUNTED: int = 400
MAX_TASKS: int = 32
DEFAULT_PYTHON_FILES: tuple[str, ...] = ("test_*.py", "*_test.py")
DEFAULT_NORECURSEDIRS: tuple[str, ...] = (
    "*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")

@dataclass(frozen=True, kw_only=True)
class Plan:
    buckets: tuple[tuple[str, ...], ...]  # per task: sorted test files; () == empty suite
    units: tuple[tuple[str, ...], ...]    # per task: sorted pytest path args (unit folders / loose files)
    test_counts: tuple[int, ...]          # per task static test count, each >= 1
    weights: tuple[float, ...]            # per task summed weight
    test_files: int                       # == sum(len(b) for b in buckets)
    measured: bool                        # True when baseline weights were used (D4)

def static_test_count(text: str) -> int: ...      # D5, >= 1

def build_plan(root: Path, test_roots: Sequence[str], files: Sequence[str], *,
               weights: Mapping[str, float] | None) -> Plan:
    """Pure apart from bounded no-follow reads under root (pytest config + test files).
    Raises C.Problem(phase="remote"):
      scan-limit      len(files) > source._MAX_FILES (read at call time)
      invalid-config  "cannot split: test root <r> is not a directory" / is outside the
                      project / dynamic pytest config (D6)
    Returns Plan(buckets=(), units=(), test_counts=(), weights=(), test_files=0,
    measured=False) when no listed file is a test file (empty suite)."""
```

Rules:
- Roots are normalised with `posixpath.normpath`; `"."` stays `"."`. Duplicates
  are dropped, and a root inside another root is dropped.
- A test file is a listed path under a kept root. Its basename must match
  `python_files` (`fnmatch.fnmatchcase`). No directory component *below the
  root* may match `norecursedirs`.
- Config: `executability._pytest_config_with_addopts(root)` picks the file.
  `files.read_regular` reads it, and `review_context._pytest_config_options`
  parses it. An absent option uses the defaults above.
- Units:
  - a subfolder unit is `<root>/<first component>`;
  - loose files directly in a root form one unit, whose args are those file
    paths;
  - a `"."` root is one unit.
  A unit with zero test files does not exist.
- `N = clamp(ceil(total_weight / target), 1, MAX_TASKS)`, then
  `N = min(N, len(units))`.
- Packing: sort units by `(-weight, unit key)`, where the unit key is the
  folder path or the first loose file. Put each unit into the bucket with the
  lowest `(weight, index)`. Never split a unit.
- Invariant: every test file appears in exactly one bucket. The plan is
  deterministic.

### 2.3 T2: `src/ptest/remote_pack.py`

```python
REMOTE_DIRNAME = "remote"
TAR_NAME = "source.tar"
OWNER_NAME = "owner.json"          # {"version": 1, "pid": int, "birth": float | null}

class ChangedDuringRun(Exception):
    """An entry changed between listing and packing (maps to exit 70, never exit 2)."""

@dataclass(frozen=True, kw_only=True)
class Entry:
    member: str          # archive member name: repository-relative POSIX, no "..", not absolute
    path: str            # checkout-scope path: project-relative, or "../x" for monorepo root inputs
    kind: str            # "regular" | "symlink"
    stamp: tuple         # (st_dev, st_ino, st_mode, st_size, st_mtime_ns, st_ctime_ns) from lstat

@dataclass(frozen=True, kw_only=True)
class Listing:
    root: Path                     # project (checkout) root
    files: tuple[str, ...]         # sorted project-relative paths of every Entry whose path
                                   # does not start with "../" (planner input, D2)
    entries: tuple[Entry, ...]     # sorted by member

@dataclass(frozen=True, kw_only=True)
class RunDir:
    run_id: str                    # 32 lowercase hex
    path: Path                     # <domain.root>/remote/<run_id>, mode 0700

@dataclass(frozen=True, kw_only=True)
class Pack:
    tar_path: Path                 # run_dir.path / TAR_NAME
    sha256: str                    # 64 lowercase hex of the tarball bytes
    members: int

def list_sources(config: C.Config) -> Listing          # Problem: unsafe-path | scan-limit | invalid-config
def write_pack(listing: Listing, run_dir: RunDir) -> Pack   # Problem unsafe-path; raises ChangedDuringRun
def fresh(config: C.Config, listing: Listing) -> bool  # list_sources(config) == listing; False on any error
def create_run_dir(domain: C.DomainPaths) -> RunDir    # reclaim_dead first, then a new dir + owner.json
def reclaim_dead(domain: C.DomainPaths) -> int         # number of reclaimed dirs; never raises
def remove_run_dir(run_dir: RunDir) -> None            # never raises; idempotent
```

Rules:
- Reuse the existing Git runner `source._git`, plus `source._Scan(time.monotonic()
  + source._TIMEOUT_S)`, `source._records`, `source._path`, `source._index`
  and `source._child_scope`. Do not write a second Git runner.
  - Tracked entries come from `ls-files --stage -v -z`. Mode 160000 (gitlinks)
    is excluded. A tracked path missing in the worktree is skipped.
  - Untracked entries come from `ls-files --others --exclude-standard -z`.
    Records ending in `/` (nested repositories) are dropped **before**
    `_path`.
  - A monorepo child, or a project below its Git root, lists from the Git root
    with `_child_scope`'s pathspec. Members are Git-root-relative. `path` is
    child-relative, or `../`-prefixed for the root `.ptest.toml` and the
    child's `full_triggers`.
  - Standalone at the Git root: `member == path`.
- Never packed, silently skipped:
  - `.env` / `.env.*` at any depth (`source.is_env_style`);
  - any component equal to `.git`, `.venv` or `node_modules`;
  - ignored files (never listed);
  - directories, devices, FIFOs and sockets (lstat kind other than regular or
    symlink).
- Symlinks are stored as `SYMTYPE` with their literal target and are never
  followed. `unsafe-path` (message names the path) is raised when:
  - the target is absolute;
  - `normpath(join(dirname(path), target))` is `..` or starts with `../`;
  - any component of the normalised target is `.git`, `.venv` or
    `node_modules`, or the target's basename is env-style.
  A `../` root-input entry that is a symlink is also `unsafe-path`.
- Regular files (hardlinks included) are stored as `REGTYPE`, read through one
  no-follow fd, mode 0o755 if any exec bit else 0o644.
- The tar is deterministic: PAX format, members in `member` order, mtime 0,
  uid/gid 0, empty uname/gname.
- Bounds, read at call time:
  - more than `source._MAX_FILES` entries gives `scan-limit`;
  - a regular file over `source._MAX_FILE_BYTES` gives `scan-limit`;
  - a summed size over `source._MAX_TOTAL_BYTES` gives `scan-limit`.
  A `source._Unavailable` whose `reason.code == "scan-limit"` also gives
  `scan-limit`. Other Git failures give `invalid-config` ("remote runs need a
  readable local Git checkout"), and an unsafe Git path gives `unsafe-path`.
- Run dir:
  - `files.ensure_private_dir(domain.root, REMOTE_DIRNAME)`, then a new
    `secrets.token_hex(16)` dir via `files.ensure_private_dir`;
  - `owner.json` via `files.create_exclusive`, with
    `platform.process_identity(os.getpid())` (birth null if None).
  - Reclaim follows D15. Delete only after `os.lstat` shows a real directory,
    never a symlink, using `shutil.rmtree`.
  - Never touch other files under `remote/`.

### 2.4 T3: `src/ptest/remote_queue.py`

```python
FAKE_ENV = "PTEST_REMOTE_FAKE"
DEFAULT_DELAY_S = 2.0
MAX_DELAY_S = 3600.0
MAX_RESULT_BYTES = 1_048_576
RESULT_VERSION = 1
FAKE_FAILED_TEST = "fake-failure"   # fail:i reports f"{bucket[0]}::fake-failure"
WRONG_HASH = "0" * 64               # wrong-hash:i echoes this ("1"*64 if the job's sha256 is all zeros)
WRONG_FILE = "fake_wrong_file.py"   # wrong-files:i reports bucket + (WRONG_FILE,)

class TaskState(str, Enum):
    QUEUED = "queued"; RUNNING = "running"; DONE = "done"; LOST = "lost"

@dataclass(frozen=True, kw_only=True)
class Job:
    buckets: tuple[tuple[str, ...], ...]   # >= 1 task; each bucket non-empty, sorted
    tests: tuple[int, ...]                 # len == len(buckets); each >= 1
    tar_path: Path
    sha256: str                            # 64 lowercase hex
    deadline_s: float                      # > 0, seconds from submit (informational in stage 1)

class Queue(Protocol):
    def submit(self, job: Job) -> str: ...
    def status(self, job_id: str) -> tuple[TaskState, ...]: ...
    def results(self, job_id: str) -> tuple[bytes | None, ...]: ...   # one raw document per task
    def cancel(self, job_id: str) -> None: ...

@dataclass(frozen=True, kw_only=True)
class Scenario:
    delay_s: float = DEFAULT_DELAY_S
    tasks: tuple[tuple[int, str], ...] = ()  # sorted (index, kind); kind in
                                             # {"fail","lost","hang","malformed","wrong-hash","wrong-files"}

def parse_scenario(text: str | None) -> Scenario
    # None/"" -> Scenario(); comma list; "pass" is a no-op; "delay:<s>" float 0..MAX_DELAY_S
    # at most once; "<kind>:<i>" i a non-negative int, at most one kind per index.
    # Anything else -> C.Problem(code="invalid-config", phase="remote",
    #   message names PTEST_REMOTE_FAKE). "delay:0" alone == every task passes.

def result_document(*, task: int, sha256: str, files: Sequence[str], collected: int,
                    executed: int, passed: int, failed: int, skipped: int,
                    failed_ids: Sequence[str]) -> bytes
    # canonical JSON (sort_keys, compact) with exactly the keys
    # {"version","task","sha256","files","collected","executed","passed","failed",
    #  "skipped","failed_ids"}; version == RESULT_VERSION. Stage 3 produces this shape.

class FakeQueue:   # implements Queue; no network, no subprocess, never runs a test
    def __init__(self, scenario: Scenario, *, clock: Callable[[], float] = time.monotonic): ...
    cancelled: list[str]      # job ids passed to cancel(), in order (tests read it)
```

FakeQueue behaviour:
- `submit` raises `C.Problem(invalid-config)` when the scenario names an
  index `>= len(job.buckets)`. It returns `uuid.uuid4().hex`.
- A task is `RUNNING` until `clock() - submitted >= delay_s`. It then becomes
  `DONE`, or `LOST` for `lost:i`. A `hang:i` task stays `RUNNING`. After
  `cancel`, every task that is not `DONE` reports `LOST`. Those post-cancel
  states are for cleanup only: `merge()` never receives them (frozen rule in
  §2.5).
- `results`: a `DONE` task returns its document. Every other task returns
  `None`.
  - pass: `collected = executed = passed = tests[i]`, with `failed = skipped =
    0`.
  - `fail:i`: `passed = tests[i] - 1`, `failed = 1`, `failed_ids =
    (f"{bucket[0]}::{FAKE_FAILED_TEST}",)`.
  - `malformed:i`: `b"{malformed"`.
  - `wrong-hash:i` / `wrong-files:i`: as the constants above say.

### 2.5 T3: `src/ptest/remote_merge.py`

```python
EXIT_SIMULATED_PASS = 79
EXIT_NO_TESTS = 5
NOT_TESTED = "the code was not tested"
NO_TEST_FILES_REASON = "simulated: no test files found"
REASONS = frozenset({"report-invalid", "execution-timeout", "changed-during-run"})

@dataclass(frozen=True, kw_only=True)
class TaskResult:
    task: int; sha256: str; files: tuple[str, ...]
    collected: int; executed: int; passed: int; failed: int; skipped: int
    failed_ids: tuple[str, ...]

@dataclass(frozen=True, kw_only=True)
class RemoteOutcome:          # in-process only; NO serializer of any kind (M1)
    status: C.Status          # PASSED | FAILED | INCOMPLETE | CANCELLED
    exit_code: int            # (PASSED,79) (FAILED,1) (FAILED,5) (INCOMPLETE,70) (CANCELLED,130) only
    reason: str | None        # in REASONS iff status is INCOMPLETE, else None
    tasks: int                # dispatched (planned) tasks; 0 only for the empty suite
    tasks_done: int           # tasks with a valid result, 0 <= tasks_done <= tasks
    tests: int                # sum of executed over valid results
    failed_ids: tuple[str, ...]   # every failed id from valid results, task order
    # __post_init__ raises ValueError/TypeError on any other combination

def parse_task_result(raw: bytes | None, *, task: int, sha256: str,
                      files: tuple[str, ...]) -> TaskResult | None
    # None unless: raw is bytes <= MAX_RESULT_BYTES; UTF-8 JSON object with exactly the
    # result_document keys; version == 1; task matches; sha256 matches; tuple(files) == files
    # (exact order); all counts int (not bool) >= 0; passed+failed+skipped == executed
    # <= collected; collected >= 1; failed_ids list of str, each 1..4096 chars,
    # len(failed_ids) == failed.

def merge(job: remote_queue.Job, states: Sequence[remote_queue.TaskState],
          documents: Sequence[bytes | None], *, timed_out: bool,
          cancelled: bool) -> RemoteOutcome
    # precedence (base §5): cancelled -> CANCELLED 130 reason None;
    # any task not valid -> INCOMPLETE 70, reason "execution-timeout" if timed_out and any
    #   state in (QUEUED, RUNNING), else "report-invalid";
    # any valid failed > 0 -> FAILED 1; else PASSED 79.
    # failed_ids/tests/tasks_done are always filled from the valid results (also for
    # INCOMPLETE and CANCELLED).
    # FROZEN T3/T4 RULE: `states` and `documents` are the last queue.status(job_id) and
    # queue.results(job_id) snapshots taken BEFORE any queue.cancel(job_id). The caller
    # never passes post-cancel states. merge() reads LOST literally (a lost task, never
    # "unfinished"), so with timed_out=True: (RUNNING,) -> "execution-timeout",
    # (LOST,) -> "report-invalid", (LOST, RUNNING) -> "execution-timeout".

def decide_next(outcome: RemoteOutcome) -> C.NextAction
    # exit 5  -> NextAction(REPORT, None, "simulated: no test files found")
    # else    -> NextAction(REPORT, None, f"simulated {verdict}: {NOT_TESTED}")
    #            verdict: PASSED "passed", FAILED "failed", INCOMPLETE "incomplete",
    #            CANCELLED "cancelled". Never CONTINUE, never RERUN_ONCE, never FIX_*.

def worst_exit(codes: Iterable[int]) -> int
    # 130 > 70 > 1 > any other non-zero (first seen) > 79 > 0; empty -> 0   (D14)
```

### 2.6 T4: `src/ptest/remote.py` and the `cli.py` wiring (T4-internal, pinned for review)

```python
ENV = "PTEST_REMOTE"
ACCEPTED = "fake"
PROGRESS_INTERVAL_S = 15.0
POLL_INTERVAL_S = 0.1
_monotonic = time.monotonic      # test seam (D16), looked up at call time
_sleep = time.sleep              # test seam (D16), looked up at call time

def _make_queue(scenario: remote_queue.Scenario) -> remote_queue.FakeQueue
    # FakeQueue(scenario, clock=lambda: _monotonic())   (D16 factory seam)
def requested(value: str) -> bool
    # called only with a non-empty PTEST_REMOTE value: "fake" -> True; anything else ->
    #   C.Problem(invalid-config, 'PTEST_REMOTE must be "fake" or unset')
def refused_flag(parsed) -> str | None
    # first of "--workers","--no-setup","--cov","--result-json","--queue-timeout" set on parsed
def run_project(config: C.Config, domain: C.DomainPaths, *, label: str,
                timeout_s: float | None, quiet: bool,
                environ: Mapping[str, str] | None = None) -> remote_merge.RemoteOutcome
    # refusals raise C.Problem; the run dir is removed in finally whatever the outcome;
    # KeyboardInterrupt anywhere after create_run_dir -> cancel (if submitted) ->
    # CANCELLED 130. A deadline reached, in this order:
    #   states = queue.status(job_id); documents = queue.results(job_id);
    #   queue.cancel(job_id);
    #   merge(job, states, documents, timed_out=True, cancelled=False)
    # i.e. merge() gets the pre-cancel snapshot (frozen rule, §2.5), never a
    # status() read after cancel().
def format_total(codes_simulated: int, codes_local: int, code: int, duration_s: float) -> str
```

Output lines go through `progress.emit(..., quiet=quiet)`. Every untrusted
string goes through `render.terminal_text`. `<label>` is the child declaration
in a monorepo, else the project root's basename.

```
ptest: <label> · remote (simulated) · <N> tasks · <F> test files
ptest: remote (simulated) · <done>/<N> tasks done · <format_duration(elapsed)>      (every ~15 s)
ptest: simulated passed · <N> tasks · <tests> tests · not a real green (exit 79)
ptest: simulated failed · <N> tasks · <tests> tests · <k> failed (exit 1)
ptest: simulated incomplete · <reason> · <done>/<N> tasks (exit 70)
ptest: simulated cancelled · <done>/<N> tasks (exit 130)
ptest: simulated failed · no test files found (exit 5)
ptest: failed: <node id>                                                            (one per failed id)
ptest: total · simulated <verdict> · <S> simulated · <L> local · <duration> (exit <code>)
```

In the total line, `<verdict>` comes from the ranked code: 130 cancelled, 70
incomplete, 79 passed, anything else failed.

`cli.py` changes:
1. `ParsedArgs.queue_timeout_set: bool = field(default=False, compare=False)`,
   set to True in `_parse_execution` when `--queue-timeout` is seen. Nothing
   else in the parser changes.
2. In `_main`, after the inspection/help early return:
   - `remote_full = False`;
   - `value = os.environ.get("PTEST_REMOTE", "")` (inline, with no import);
   - when `_LEDGER is not None and value`:
     - `remote = _remote_api()` (lazy import seam, D11);
     - `remote.requested(value)` (raises on an unknown value);
     - `remote_full = parsed.full and not parsed.runner_argv`;
     - when `remote_full` holds and `flag := remote.refused_flag(parsed)`,
       raise `_problem("invalid-config", f"{flag} is not available with
       PTEST_REMOTE=fake")`.
   This is computed **before** `_reroute_nearest`. With `PTEST_REMOTE` unset
   or empty, no remote module is imported (base acceptance 1).
3. Standalone: after the `resolution.config is None` block and before `if
   parsed.full and parsed.runner_argv:`. When `remote_full` holds and
   `resolution.config.runner.kind is C.RunnerKind.PYTEST`:
   - `domain = platform.domain_paths(parsed.fixture_domain)`;
   - `platform.validate_state_outside_checkout(domain, <anchor as operations
     uses>)`;
   - `outcome = remote.run_project(...)`;
   - `_LEDGER.entries.append(("", remote_merge.decide_next(outcome)))`;
   - `return outcome.exit_code`.
4. Monorepo `if parsed.full:`. Inside `run_full(child)`, when `remote_full`
   holds and the child is pytest:
   - run `remote.run_project(child.config, domain, label=child.declaration,
     ...)`;
   - append `("", decide_next(outcome))` to the ledger (D13);
   - no `_execute`, no `_note_run`, no `_emit_reasons`;
   - on CANCELLED, append to `cancelled`;
   - record the code in `simulated_codes`.
   Other children follow today's path unchanged, and each code also goes into
   `local_codes`. After `execute_full`, if `simulated_codes` is non-empty:
   - `code = remote_merge.worst_exit(all codes in child order)`;
   - unless cancelled, emit `remote.format_total(...)` instead of
     `_emit_monorepo_total`.
5. `_end`, `_Ledger`, `_record_exit`, `_execute`, `_note_run` and
   `next_action.py` are not edited. `_end` already never reads or writes
   `next-outcome.json`. That marker is written only inside `operations`, which
   the fake path never calls.

## 3. Negative contracts (what the fake path never does)

The fake path never calls:
- `operations.execute`, `cli._execute` or `cli._note_run`;
- any `history` writer (publish, `claim_full_lease`, `record_next_outcome`,
  `_withdraw_verified`), `history.read_history` or `history.read_full_lease`;
- `verified.record_green` or `verified.forget`;
- `lastgreen.record_pass` or `record_failure`;
- any `selection_store` writer;
- the scheduler, or any coordinator lease or slot acquisition;
- `source.snapshot` or `source.ensure_fingerprint_key`;
- `[setup]`;
- the network.

It never builds a `C.RunResult`. Its only state is
`<domain>/remote/<run_id>/`, and that is gone when `run_project` returns.

## 4. Per-task scope, acceptance and tests

All tests:
- name their oracle (spec clause);
- use `delay:0` or the injected clock;
- finish well under 2 s;
- use no fixed paths or ports and no sleeps.

Run tests only through `ptest` from the worktree root. Use
`ptest --base feature/remote-fake-queue`, or `ptest <file>` for one file.
Never run `ptest --full` inside a task. After source edits, run
`graphify update .`. Stage explicit paths only, and never stage `.pipeline/`.

### T1: planner + baseline weight reader
Files: `src/ptest/remote_plan.py` (new), `src/ptest/history.py` (add §2.1 only),
`tests/ng/test_remote_plan.py` (new).

The function added to `history.py` must not add any import.
`tests/ng/test_history.py::test_history_imports_no_platform_or_domain_resolver`
forbids `platform`, `config` and domain imports there. To build a real
baseline in tests, use `history.publish_outcome(...)` with
`case.inventory(...)`, as `test_history.py` does.

Acceptance (base acceptance 3, M5):
- [ ] Every listed test file is in exactly one bucket. Nested and duplicate
  roots are deduplicated.
- [ ] `python_files` and `norecursedirs` from `pytest.ini` / `pyproject.toml`
  are honoured, and the defaults apply when they are absent. A dynamic config
  refuses with exit-2 `invalid-config` (D6).
- [ ] A zero-test folder is not a unit. Loose root files form one unit. A
  `"."` root is one unit.
- [ ] The same input gives an equal Plan, and so does shuffled `files` order.
- [ ] N and packing:
  - N follows the constants (40 counted files of 20 tests → `ceil(800/400) = 2`);
  - N is capped at MAX_TASKS and at the number of units;
  - a heavy unit gets its own bucket;
  - ties break by path, then by bucket index.
- [ ] Measured weights are used when the reader returns them (D4), shown by a
  different packing than the counted packing.
- [ ] `len(files) > source._MAX_FILES` (monkeypatched) gives `scan-limit`. A
  missing or non-directory root gives `invalid-config`.
- [ ] An empty suite gives the empty Plan.
- [ ] `read_baseline_file_weights`:
  - against a store with a **real published baseline** (built through
    history's real publish path, as `tests/ng/test_history.py` does), it
    returns per-file sums;
  - the bytes of every file in the history directory are unchanged
    afterwards, and no file is added;
  - it returns None for a missing domain dir, a missing store, no baseline,
    and a corrupt or garbage store (never raises, never writes a marker).

### T2: pack + run dir
Files: `src/ptest/remote_pack.py` (new), `tests/ng/test_remote_pack.py` (new).

Acceptance (base acceptance 4, M6):
- [ ] The tar contains tracked and untracked-not-ignored files. It does **not**
  contain:
  - `.env` or `.env.local` at the root and nested;
  - ignored files;
  - `.venv/…` or `node_modules/…`;
  - `.git`;
  - a gitlink or nested repo;
  - a FIFO (`os.mkfifo`).
- [ ] Unsafe symlinks refuse with `unsafe-path` and the message names the
  path. This covers an outside-pointing symlink, an absolute symlink and
  `settings.env -> .env`. A safe in-tree symlink is stored as `SYMTYPE`.
- [ ] Member names have no `..`, no leading `/` and no empty parts.
- [ ] A monorepo child's tar holds Git-root-relative members, including the
  root `.ptest.toml`, while `Listing.files` stays child-relative.
- [ ] Two packs of an unchanged tree give the same `sha256` (deterministic).
- [ ] Freshness:
  - modifying a listed file after `list_sources` makes `fresh(...)` False;
  - replacing a file between listing and `write_pack` raises
    `ChangedDuringRun`;
  - an unchanged tree is `fresh`.
- [ ] Over-bound trees (monkeypatched `source._MAX_FILES` /
  `_MAX_FILE_BYTES`) refuse with `scan-limit`.
- [ ] `create_run_dir` gives mode 0700 and writes `owner.json`.
  `remove_run_dir` leaves nothing behind and is idempotent.
- [ ] `reclaim_dead`:
  - it removes a dir whose owner pid is gone (a finished subprocess's pid);
  - it keeps a dir owned by this live process;
  - it keeps a dir with no `owner.json`;
  - it never follows a symlinked entry under `remote/`.

### T3: queue, fake, merge, decision
Files: `src/ptest/remote_queue.py`, `src/ptest/remote_merge.py`,
`tests/ng/test_remote_queue.py`, `tests/ng/test_remote_merge.py` (all new).

Acceptance (base §4, §5, acceptance 5, M4, acceptance 11):
- [ ] `parse_scenario` uses one table-driven test:
  - valid: `pass`, `delay:0`, `fail:0,lost:1`, `delay:0,hang:2`;
  - invalid (exit-2 Problem): `bogus`, `fail:x`, `fail:-1`, `delay:-1`,
    `delay:nan`, `fail:0,lost:0` (duplicate index), two `delay` entries,
    an empty item, and an oversized value.
- [ ] FakeQueue with an injected clock:
  - tasks become DONE at the delay;
  - `hang` never finishes;
  - `lost` becomes LOST;
  - cancel turns unfinished tasks LOST and is recorded in `cancelled`;
  - an out-of-range index refuses at submit;
  - documents match `result_document`.
- [ ] The merge table covers every scenario and the mixed scenario
  `fail:0,lost:1`. Status, exit and reason must match base §5 precedence, and
  the failed ids reported by valid tasks survive an INCOMPLETE verdict. It
  pins the frozen pre-cancel rule (§2.5) with `timed_out=True` rows:
  `(RUNNING,)` gives INCOMPLETE 70 `execution-timeout`; `(LOST,)` gives
  INCOMPLETE 70 `report-invalid`; `(LOST, RUNNING)` gives INCOMPLETE 70
  `execution-timeout`.
- [ ] `parse_task_result` uses one hostile-input table that returns None for:
  - None;
  - oversized input;
  - non-JSON input;
  - extra or missing keys;
  - a bool count;
  - `passed + failed + skipped != executed`;
  - `executed > collected`;
  - `collected == 0`;
  - a wrong task, sha256 or file order;
  - `failed_ids` count mismatch;
  - a non-str id.
- [ ] `RemoteOutcome` rejects disallowed (status, exit) and reason
  combinations. It has no `to_dict`, `as_dict` or `__json__`.
- [ ] `decide_next` gives exactly `report` with no command for every dispatched
  status, using the M4 reason text, plus the empty-suite reason. Every reason
  is ≤ 79 characters.
- [ ] `worst_exit` ranks per D14.

### T4: orchestration + CLI wiring + never-a-real-green
Files: `src/ptest/remote.py` (new), `src/ptest/cli.py`,
`tests/ng/test_remote_cli.py` (new). **dependsOn T1, T2, T3.**

Acceptance (base acceptance 1, 2, 5-8; M2/M3/M7; acceptance 9-13), all through
`cli.main(...)` on small pytest fixture projects with `delay:0`, an explicit
`--timeout`, and a fixture domain:
- [ ] Activation:
  - `PTEST_REMOTE=""` is off;
  - `PTEST_REMOTE=cloud` gives exit 2 + fix-command on bare, scoped and
    `--full` runs;
  - `ptest help` and `ptest status` ignore it;
  - bare `ptest`, `ptest --full tests`, and a promoted full run stay local:
    `remote.run_project` is not called (monkeypatched to raise).
- [ ] Refusals:
  - each of `--workers 2`, `--no-setup`, `--cov`, `--result-json <p>` and
    `--queue-timeout 5` gives exit 2, a message naming the flag, and
    `next: fix-command`;
  - `--shadow` gives exit 2, fix-command and a message containing `shadow`
    (D10);
  - `--again`, `-q`, `-v` and `--timeout` are accepted;
  - an invalid `PTEST_REMOTE_FAKE` gives exit 2.
- [ ] Every scenario end to end (`pass`, `fail:0`, `lost:0`, `hang:0`,
  `malformed:0`, `wrong-hash:0`, `wrong-files:0`, `fail:0,lost:1`): the exit
  code, the end line and the final line must match
  `ptest: next: report · simulated <verdict>: the code was not tested`. Hang
  and timeout use the `remote._monotonic` / `remote._sleep` seams.
- [ ] Deadline (frozen pre-cancel rule, §2.5/§2.6): `PTEST_REMOTE_FAKE=hang:0`
  on a one-task fixture with `--timeout 1`, the fake clock advanced past the
  deadline through `remote._monotonic` / `remote._sleep`, and
  `remote._make_queue` wrapped to keep the instance. The run exits 70, the end
  line is `ptest: simulated incomplete · execution-timeout · 0/1 tasks (exit
  70)` (never `report-invalid`), the final line is `ptest: next: report ·
  simulated incomplete: the code was not tested`, and the fake job id is in
  `FakeQueue.cancelled`.
- [ ] Ctrl-C: `remote._sleep` is patched to raise `KeyboardInterrupt` on its
  first call, and `remote._make_queue` is wrapped to keep the instance. The run
  exits 130, the fake job id is in `FakeQueue.cancelled`, and
  `<domain>/remote/` holds no run dir.
- [ ] After pass, fail, incomplete, timeout, cancel and changed-during-run,
  `<domain>/remote/` holds no run dir.
- [ ] An empty suite gives exit 5, `simulated failed · no test files found`,
  and `next: report · simulated: no test files found`.
- [ ] Never a real green, for each of pass, fail and incomplete:
  - the bytes of the history db, `verified.json`, the lastgreen dir,
    `full-lease.json`, `selection.db` and `next-outcome.json` are identical
    before and after, or still absent;
  - every writer in §3 is monkeypatched to raise, plus `operations.execute`
    and the scheduler's lease acquisition, and the run still ends with its
    expected exit.
- [ ] Base acceptance 7: a real `ptest --full` after a simulated pass still
  executes.
  - **Oracle:** the byte-identical snapshots in the bullet above, taken for
    the simulated pass. Every input the full-gate skip decision reads from
    state (the history db, `verified.json`, the lastgreen dir,
    `full-lease.json`, `selection.db`, `next-outcome.json`) is unchanged, so a
    later real `ptest --full` decides exactly as it would have without the
    simulated run. The test does not call `operations._full_skip_inputs` or
    `operations._full_pre_admission`: the latter calls `history.read_history`
    and can claim the full lease, and a `_full_skip_inputs` verdict reflects
    earlier real greens, not the fake run, so neither is an oracle here.
  - Optionally add one real unset-`PTEST_REMOTE` `ptest --full` on a 1-test
    pytest project. It must follow the existing
    `tests/ng/test_pytest_full_subprocess.py` pattern, be marked as a
    documented integration boundary, and is not required.
- [ ] Base acceptance 1: with `PTEST_REMOTE` unset, a bare run and a `--full`
  run on a fixture project never import `ptest.remote`, `ptest.remote_plan`,
  `ptest.remote_pack`, `ptest.remote_queue` or `ptest.remote_merge`. The
  oracle is a fresh `sys.executable -c` subprocess that calls `cli.main` with
  stubbed execution and then prints the matching `sys.modules` keys. It must
  stay fast: use a command-kind fixture, as `test_next_action_cli.py` does.
- [ ] Monorepo with one pytest child and one vitest child, the vitest child
  stubbed through `ptest.operations.execute` as existing monorepo tests do:
  - the pytest child is simulated and the vitest child runs locally;
  - the total line reads `simulated passed`, never plain `passed`;
  - the exit is `worst_exit`;
  - the final line is `report · simulated …`, unless the local child failed,
    in which case `fix-failures` wins.
- [ ] `sha256(docs/ptest-agent.md) == e1aa13f8…870f` (D18). Unset
  `PTEST_REMOTE` leaves stderr and the exit code of an existing full-run path
  unchanged (A13); the existing suite is the main evidence.

### T5: version 0.9.0, changelog, help
Files: `pyproject.toml`, `src/ptest/contracts.py` (PTEST_VERSION line only),
`uv.lock` (run `uv lock` in the task worktree and verify the diff is the one
`version = "0.9.0"` line of the ptest-ng package; never copy the parent
checkout's modified uv.lock), `tests/ng/test_contracts.py`,
`tests/ng/test_acceptance.py`, `tests/ng/test_next_action.py`,
`tests/ng/test_agent_assessment_contract.py`, `docs/changelog.md`,
`src/ptest/help.py`, `tests/ng/test_help.py`.

Precedent: commit 6303cb3 (0.8.1).

Acceptance:
- [ ] Every `0.8.1` pin in those test files moves to `0.9.0`. Leave historical
  comments in other modules alone.
- [ ] `DOCTOR_GOLDEN_SHA256` / `DOCTOR_ERROR_GOLDEN_SHA256` are re-recorded,
  with the comment updated to "re-recorded for 0.9.0 (only the version
  changed)". Confirm that the only byte difference is the version string.
- [ ] `help.py` `_OVERVIEW`, "Local state:" section, gets these two lines
  inserted directly after the `Use one value across projects…` line,
  verbatim:
  ```
    PTEST_REMOTE=fake               # development only: simulated remote ptest --full; exit 79, never a real green
    PTEST_REMOTE_FAKE=pass          # its scripted outcome: pass, fail:<i>, lost:<i>, hang:<i>, delay:<s>
  ```
  `tests/ng/test_help.py` gains one test asserting both entries and the
  phrase `never a real green`. The banned-terms test must still pass.
- [ ] `docs/changelog.md` gets a new top section, `## 0.9.0`. Its bullets say:
  - New, development only: `PTEST_REMOTE=fake ptest --full` plans the split of
    a pytest suite into tasks, packs the source, dispatches to a fake queue
    (`PTEST_REMOTE_FAKE` scenarios) and merges the results;
  - a simulated pass exits 79 and every simulated outcome ends `ptest: next:
    report · simulated …: the code was not tested`;
  - nothing is recorded: no history, verified, last-green, full lease,
    selection or `next:` marker, and no coordinator slot;
  - refused flags: `--workers`, `--no-setup`, `--cov`, `--result-json`,
    `--shadow`, `--queue-timeout`;
  - no network or cloud;
  - without `PTEST_REMOTE` nothing changes;
  - no guide or skill change, so `ptest rules --apply` is not needed for
    0.9.0.
- [ ] `docs/ptest-agent.md` and `src/ptest/resources/repository-agent-guide.md`
  are not touched.

## 5. Risks

| Risk | Mitigation |
|---|---|
| Measured weights never match because the path forms differ | §2.1 freezes the key form. T1 tests a baseline whose `file` values equal listing paths. |
| A hang or timeout test waits on the wall clock | D16 seams. `--timeout 1` plus the fake clock means zero real waiting. |
| A fake run leaks into trusted state through a shared preamble | M3 snapshots and patched writers in T4. `_notice_config_upgrade` and the update check are shared preamble and may write `seen-versions`. Snapshots cover only the named stores. |
| `ParsedArgs` equality tests break | The new field is `compare=False`. |
| A nested repo record `dir/` crashes `source._path` | T2 drops `/`-terminated records first. |
| The fake path breaks unset behaviour | Every branch is guarded by `remote_full` / `remote_on`, computed only when `PTEST_REMOTE` is non-empty. The existing suite is the A13 evidence. |
