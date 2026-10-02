# Remote full runs, stage 1: split, dispatch and merge against a fake queue — design

Status: agreed in conversation with the user on 2026-10-02; revised the same day after an auditor review
(verdict "rework": 7 major, 9 minor, 6 nits, all addressed below). Specification only; no implementation yet.

This spec amends `.pipeline/context.md` ("Remote testing is deferred"): remote full runs are now planned as an
**optional** backend. ptest must still never require a cloud service; without the switch below nothing changes.

## Why

`ptest --full` on large suites is too slow locally. The fullon2 server suite (~7,000 tests) never finished a
full run in any checkout: with 1–2 granted workers it hit the ~58 min deadline three times. The retired
Cloud Run backend (removed in `b5a7d0b`) ran the same suite in 5–7 minutes on one 8-CPU job. The goal is to
bring full runs back to the cloud, but as **many small parallel tasks**, each running part of the suite,
with ptest working out the split itself.

## Stages

This spec covers **stage 1 only**. The later stages are listed as context; each gets its own spec.

1. **Stage 1 — local logic against a fake queue (this spec).** Plan the split, pack the source, dispatch
   to a fake queue that pretends to be GCP, wait, and merge the results. No cloud, no real remote tests.
2. **Stage 2 — GCP infrastructure (Terraform).**
3. **Stage 3 — integration:** replace the fake queue with Cloud Run.

## Workflow

```
  PTEST_REMOTE=fake ptest --full
       │
  1. PLAN    split test folders into N buckets        ← real
  2. PACK    source tree → source.tar + sha256        ← real
       │
       ▼
  ┌─────────────────────────────────┐
  │ FAKE QUEUE  (pretends to be GCP)│
  │  accept job → wait ~2s →        │
  │  return one result per task     │
  │  (scripted outcome)             │
  └────────────────┬────────────────┘
       │
  3. MERGE   per-task results → one verdict           ← real
       │
       ▼
  ptest: simulated passed · 6 tasks · 4,318 tests · not a real green (exit 79)
```

## Scope

In scope: activation switch, split planner, source pack, the queue interface plus the fake implementation,
waiting/progress/deadline/cancel, result merge and verdict, output lines, and the guarantees that keep a
simulated result out of every trusted store.

Out of scope for stage 1:
- anything that touches GCP: images, uploads, credentials, running tests remotely;
- vitest and other runner kinds (only pytest projects and pytest monorepo children are split);
- coverage merging (the fake produces no coverage);
- per-project remote configuration;
- attaching a second run to a running remote run;
- a machine-wide cap on concurrent remote runs;
- splitting a folder below folder level;
- bare and scoped runs (they stay local, unchanged).

## Behaviour

### 1. Activation
- The fake path runs only when `PTEST_REMOTE=fake` is set **and** the command is `ptest --full` with **no
  path arguments**. This means the CLI `--full` flag itself. A bare `ptest` that ptest promotes to a full run
  internally does not count, and neither does `ptest --full <folder>`, which is a scoped request. Both run
  locally, unchanged.
- `PTEST_REMOTE` is validated only by run commands (`ptest`, `ptest --full`, scoped runs); `help`,
  `status`, `doctor`, `release` and the rest ignore it.
  - Unset or empty: today's behaviour, byte-for-byte unchanged.
  - Any value other than `fake`: usage error, exit 2, naming the accepted value.
- On the fake path, `--workers` and `--no-setup` are refused with exit 2. They mean nothing to remote tasks.
  `--timeout` is accepted (see §5). `--again` is accepted and has no extra effect: the fake path always
  dispatches, and never consults the "already verified" or "unchanged since green" shortcuts.
- A pytest project or child that the planner cannot split (for example a non-directory root) refuses the
  fake path with exit 2 and a message naming the reason. It does not fall back to a local run.
- **Monorepo:** every pytest child runs on the fake path. Children of other runner kinds run locally,
  exactly as today. The total line names both kinds (see §6).

### 2. Plan (split)
- **Test roots** are the configured `test_roots`, deduplicated. When one root lies inside another, the inner
  one is dropped.
- **Units.** Each immediate subfolder of a test root is one unit, passed to pytest as a folder path. Test
  files directly inside a root form one extra unit, passed as those file paths. A `"."` root is one unit.
- **Test file** means a file that matches the project's pytest `python_files` patterns (default
  `test_*.py`, `*_test.py`) and lies outside `norecursedirs`. Read these with the existing pytest-config
  reader in `review_context.py`. A unit with zero test files is not dispatched.
- **Weight.** When the checkout has a green baseline, a unit's weight is the sum of its tests'
  `setup_s + call_s + teardown_s` from the baseline inventory (`contracts.TestRecord`). Units the baseline
  doesn't cover, or every unit when there is no baseline, are weighed by a static count of test functions in
  their test files, with a minimum weight of 1 per test file.
- **Number of tasks.** `N = clamp(ceil(total_weight / TARGET_TASK_WEIGHT), 1, MAX_TASKS)`. A bucket's target
  is `total_weight / N`. Both are constants in stage 1, kept separate for measured and counted weights.
- **Packing.** Units are sorted by weight, heaviest first, ties broken by path. Each goes into the lightest
  bucket, ties broken by the lowest bucket index. A unit heavier than the target gets a bucket of its own; it
  is never split.
- **Static invariant.** Every test file under the test roots is in exactly one bucket; none is missing and
  none is duplicated. The plan is deterministic: identical inputs give an identical plan. A truncated walk
  (the existing scan limits) refuses the fake path with exit 2 rather than planning a partial suite.
- Checking that pytest's **real** collection stays inside each bucket is a stage 3 check: each task reports
  the files it collected, and they must be a subset of its bucket.
- A suite with zero test files makes no remote run: `failed`, exit 5, with pytest's own "no tests collected"
  meaning.

### 3. Pack
- **Contents:**
  - files git tracks, plus untracked files that are not ignored, under the project root;
  - for a monorepo child, also the root `.ptest.toml` and the child's `full_triggers` that live outside the
    child, at their repository-relative paths.
- **Never packed:**
  - `.env` and `.env.*` at any depth;
  - ignored files, including declared `ignored_inputs`;
  - `.git` and gitlinks (submodule contents are not packed);
  - `.venv`, `node_modules`;
  - device files, FIFOs and sockets.
- **Links:**
  - Symlinks are stored as links, never dereferenced.
  - A symlink whose target leaves the project root, or points into an excluded path (for example
    `settings.env -> .env`), refuses the pack.
  - Hardlinks are stored as regular files only if they are themselves tracked or untracked-not-ignored.
- **Archive member names** are relative, normalised, with no `..` or absolute paths.
- **Identity:**
  - The job carries a plain SHA-256 of the tarball. Each task echoes it back, and ptest checks it.
  - ptest's keyed input digest is computed locally as today and stays local. It binds the job to the run,
    but is never sent or echoed.
  - ptest never packs or transmits `.env*`. It may still read such files only where today's input digest
    already reads them.
- **Freshness:** after packing, ptest re-snapshots the inputs. If anything changed between the snapshot and
  the pack, the run ends `incomplete`, exit 70, reason `changed-during-run`.
- **Bounds:** the pack uses the existing source bounds (`contracts.py` input limits). A tree over the bound
  refuses with exit 2, reason `scan-limit`.
- **Refusals:** a pack refusal is exit 2, reason `unsafe-path`. Its message names the offending path.
- **Storage and cleanup:**
  - The tarball lives in this run's private directory under the state domain, and is deleted when the run
    ends, whatever the outcome.
  - A run directory left behind by a crash is reclaimed only on proof that its owner is gone (pid plus
    process birth time, as `leases.py` does), never by age, and never one owned by a live run.

### 4. Queue interface and the fake
One small interface that stage 3 implements for real:

```
submit(job) -> job_id       job = buckets + tarball path + tarball sha256 + deadline
status(job_id) -> per-task state: queued | running | done | lost
results(job_id) -> one result document per task
cancel(job_id)
```

**Per-task result document.** Stage 3 must produce this shape exactly:
- the task index;
- the echoed tarball SHA-256;
- the bucket's file list;
- `collected`, `executed`, `passed`, `failed` and `skipped` counts;
- the failed test IDs in pytest node-ID form.

The fake implements the interface locally, with no network access. It waits a configurable delay (default
2 s) and returns one result per task. It never runs a test. Its counts come from the plan's static count.

The scenario is chosen with `PTEST_REMOTE_FAKE` (default `pass`). Values can be combined with commas, at
most one per task index:

| Value | Fake behaviour |
|---|---|
| `pass` | every task reports passed |
| `fail:<i>` | task *i* reports its first test as failed |
| `lost:<i>` | task *i* ends without a result |
| `hang:<i>` | task *i* never finishes |
| `malformed:<i>` | task *i* returns a document that does not parse |
| `wrong-hash:<i>` | task *i* echoes a different tarball SHA-256 |
| `wrong-files:<i>` | task *i* reports a file list different from its bucket |
| `delay:<s>` | per-task delay in seconds (tests use `delay:0`) |

An unparseable `PTEST_REMOTE_FAKE` is a usage error, exit 2.

### 5. Merge and verdict

**Valid task result.** A task result is valid only when:
- it parses;
- its SHA-256 matches the job;
- its file list equals its bucket;
- its counts are consistent: `passed + failed + skipped == executed ≤ collected`, and `collected ≥ 1`.

Anything else is invalid and maps to reason `report-invalid`. A task with no result maps to
`report-invalid` too.

**Deadline.** There is one deadline. `resolve_compound_timeout` resolves it, with its existing precedence
(`--timeout`, config, then default); because the fake path never writes history, only `--timeout`,
`[runner] timeout`/`full_timeout`, the estimate or the 600 s default apply. Tests set it through
`--timeout`.

**Verdicts, in order of precedence:**

| Situation | Status | Exit | Reason |
|---|---|---|---|
| user pressed Ctrl-C | cancelled (the fake job is cancelled) | 130 | — |
| any task invalid, lost, or unfinished at the deadline | incomplete | 70 | `report-invalid` or `execution-timeout` |
| all tasks valid, at least one failed test | failed | 1 | — |
| all tasks valid, all passed | **simulated passed** | **79** | — |

- An incomplete run still lists every failed test ID that the valid tasks reported. This matches local
  runs, where an incomplete run keeps the failures it knows about.
- Exit **79** is reserved for a simulated pass. It is outside pytest's own exit codes and the sysexits range,
  so no script or agent can read it as a green. `docs/ptest-agent.md` gets a row for it: "simulated pass:
  the code was not tested".

### 6. Output
- **Start:** `ptest: <project> · remote (simulated) · <N> tasks · <F> test files`.
- **While waiting,** about every 15 s: `ptest: remote (simulated) · <done>/<N> tasks done · <elapsed>`.
- **End:**
  - pass: `ptest: simulated passed · <N> tasks · <tests> tests · not a real green (exit 79)`;
  - otherwise the failed, incomplete or cancelled line with its reason, prefixed `simulated`;
  - failed test IDs are printed one per line, as `ptest: failed: <node id>`.
- **Monorepo total:** the line counts simulated children separately. It reads "simulated passed" whenever
  any child was simulated, never "passed". The overall exit is the worst child exit, ranked
  130 > 70 > 1 > 79 > 0.
- **Scope of the label:** the start, progress and end lines above always carry `simulated`. Shared preamble
  lines printed before the path is chosen are unchanged.

## Never a real green (negative contracts)

A simulated result is a distinct marked value (for example `RunResult.simulated = True`). Every trusted store
and every consumer checks that mark at these exact points, and the fake path never **creates, changes or
removes** any of this state:

- checkout history (`history.py`): no summary row, no baseline, no timing or kill evidence, no
  `_withdraw_verified`. A fake 2-second "full run" would otherwise shrink future deadlines, and a fake
  failure would delete a real verified record;
- the project ledger (`verified.record_green` and `verified.forget`);
- last-green and last-failed records (`lastgreen.record_pass` / `record_failure`), which are reached through
  `cli._note_run`. The guard lives there, not only in `operations`;
- the full lease (`full-lease.json`): the fake path never claims, reads or joins it, so a real `--full` can
  never adopt a simulated verdict;
- the `--result <path>` export: refused on the fake path with exit 2;
- the monorepo total line, per §6;
- the network: none in stage 1.

**Regression tests.** Snapshot the history database, `verified.json`, the last-green directory and
`full-lease.json` before a fake run, then assert they are byte-identical afterwards. Do this for a pass, a
failure and an incomplete run. Additionally, patch every writer listed above to raise during a fake run.

## Acceptance tests

All run with `delay:0` and an explicit `--timeout`. None may exceed the project's 2 s test budget.

1. Without `PTEST_REMOTE`, the existing full-run tests pass unchanged, and no remote code path is entered.
2. Activation:
   - an empty value means off;
   - an unknown value gives exit 2;
   - bare `ptest`, `ptest --full <folder>` and a promoted full run all stay local;
   - `--workers` and `--no-setup` give exit 2;
   - `help` and `status` ignore the variable.
3. Planner, on fixture trees:
   - every test file is in exactly one bucket;
   - nested roots are deduplicated;
   - `python_files` and `norecursedirs` are honoured;
   - a zero-test folder is not dispatched;
   - the same input gives the same plan;
   - baseline weights are used when present;
   - a truncated walk refuses;
   - an empty suite gives exit 5.
4. Pack:
   - `.env*` at any depth, ignored files, `.venv`, `node_modules`, `.git`, gitlinks and FIFOs are absent;
   - outside-pointing and excluded-target symlinks refuse with `unsafe-path`;
   - member names contain no `..` or absolute paths;
   - a change between snapshot and pack gives `changed-during-run`;
   - the tarball is gone after pass, fail, incomplete, timeout and cancel;
   - a dead owner's directory is reclaimed, and a live run's directory is not.
5. Every fake scenario, including a mixed one such as `fail:0,lost:1`, produces the status, exit code and
   reason in the merge table, and listed failures survive in an incomplete verdict.
6. Ctrl-C mid-wait: exit 130, the fake job is cancelled, the run directory is empty.
7. The never-a-real-green regression tests above, including that a real `ptest --full` run after a simulated
   pass on the same tree still executes.
8. A monorepo with one pytest child and one vitest child runs the first simulated and the second locally, and
   the total line and exit follow §6.

## Open points for the implementation plan

- The values of `TARGET_TASK_WEIGHT` (measured and counted) and `MAX_TASKS`.
- Where the `simulated` mark lives (a `RunResult` field, or a separate type), and how `cli._note_run` and the
  monorepo total receive it.
