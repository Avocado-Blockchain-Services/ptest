# Remote full runs, stage 1: split, dispatch and merge against a fake queue — design

Status: agreed in conversation with the user on 2026-10-02. Specification only; no implementation yet.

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
  2. PACK    source tree → source.tar (no .env)       ← real
       │
       ▼
  ┌─────────────────────────────────┐
  │ FAKE QUEUE  (pretends to be GCP)│
  │  accept job → wait ~2s →        │
  │  return one result per task:    │
  │    pass | fail | died | hung |  │
  │    garbage                      │
  └────────────────┬────────────────┘
       │
  3. MERGE   per-task results → one verdict           ← real
       │
       ▼
  ptest: simulated passed · 6 tasks · 4,318 tests (not a real green)
```

## Scope

In scope: activation switch, split planner, source pack, queue interface plus the fake implementation,
waiting/progress/timeout/cancel, result merge and verdict, local queue handling for remote runs, output
lines, and the guarantees below that keep a fake result from ever counting as a real green.

Out of scope for stage 1: anything that touches GCP, images, uploads, credentials, running tests remotely,
coverage merging (the fake produces no coverage), per-project remote configuration, and bare/scoped runs
(they stay local, unchanged).

## Behaviour

### 1. Activation
- The fake path runs only when the environment variable `PTEST_REMOTE=fake` is set **and** the request is
  `ptest --full` (including a monorepo `--full`, per child that would run).
- Without the variable, every ptest behaviour is byte-for-byte unchanged. Any other value of
  `PTEST_REMOTE` is a usage error (exit 2) naming the accepted values.
- With the variable set, a fake run always dispatches: the "already verified" and "unchanged since green"
  shortcuts do not apply, so the fake path is actually exercised.

### 2. Plan (split)
- **Units.** Each immediate subfolder of each configured `test_roots` entry is one unit (for example
  `tests/fullon_orm`, `tests/fullon_cache`). Test files directly inside a test root form one extra unit.
- **Weight.** History does not record per-test or per-folder durations today, so stage 1 weighs a unit by its
  static test count, using the same counting rule as `operations.estimate_test_count`. The planner takes
  weights through one function, so a later stage can switch to measured durations without touching the
  packing logic.
- **Number of tasks.** ptest picks N as `ceil(total_weight / TARGET_TASK_WEIGHT)`, clamped to
  `1..MAX_TASKS`. Both are constants in stage 1.
- **Packing.** Heaviest unit first, into the currently lightest bucket. A unit heavier than one bucket's
  target is split by test file before packing.
- **Invariants.** Every test file the local full run would collect lands in exactly one bucket: none
  missing, none duplicated. The plan is deterministic, meaning identical inputs give the identical plan in
  the identical order. A suite with zero test files makes no remote run and reports the same way a local
  empty run does.

### 3. Pack
- The tarball contains the same source tree the local full run would test, identified by ptest's existing
  input digest. That digest is recorded with the job.
- It never contains `.env*` files, ignored files, `.venv`, `node_modules`, the `.git` directory, or
  anything outside the project root. Symlinks that point outside the root are refused, not followed.
- The tarball is written into this run's private directory under the state domain, has a size cap
  (an over-cap tree refuses with a clear message), and is deleted when the run ends, whatever the outcome.

### 4. Queue interface and the fake
One small interface that a later stage implements for real:

```
submit(job) -> job_id      job = plan + tarball path + input digest + deadline
status(job_id) -> per-task states (queued | running | done | failed-to-report)
results(job_id) -> one result per task
cancel(job_id)
```

The fake implements it locally. It reads the tarball's digest to prove it was handed the right job, waits a
configurable delay (default 2 s), and returns one result per task **in the shape a real task will
produce**: task index, the bucket's files, counts, failed test identifiers, and the input digest it ran
against. It never runs a test.

The scenario is chosen with `PTEST_REMOTE_FAKE` (default `pass`). The values can be combined with commas:

| Value | Fake behaviour |
|---|---|
| `pass` | every task reports passed |
| `fail:<i>` | task *i* reports one failed test from its bucket |
| `die:<i>` | task *i* ends without a result |
| `hang:<i>` | task *i* never finishes |
| `garbage:<i>` | task *i* returns a malformed or wrong-digest result |
| `delay:<s>` | change the per-task delay |

### 5. Merge and verdict

| Situation | Verdict | Exit |
|---|---|---|
| every task reported, all passed, counts add up to the plan | simulated passed | 0 |
| every task reported, at least one failed test | failed | 1 |
| any task died, hung past the deadline, or returned garbage/wrong digest | incomplete | 70 |
| the compound deadline expired while waiting | execution-timeout | 124 |
| user pressed Ctrl-C | cancelled; the fake job is cancelled | 130 |

A task result counts only if its digest matches the submitted job and its files match its bucket exactly.
Anything else is "garbage". Failed test identifiers are shown the same way a local failure shows them.

### 6. Local queue handling
- A remote run uses **no local worker slots**. It holds a separate remote admission with its own small
  per-machine cap (a constant in stage 1). A run over the cap waits with the normal waiting line, naming
  remote capacity as the reason.
- A second remote run of the **same project and input digest** started while the first is still running
  attaches to the first and reports its verdict. It never dispatches a second job.
- All run state (tarball, job id, results) lives under that run's own directory. Cleanup touches only
  directories the run owns, and never another run's.

### 7. Output
- Start: `ptest: <project> · remote (simulated) · <N> tasks · <F> test files`.
- While waiting: about every 15 s, `ptest: remote (simulated) · <done>/<N> tasks done · <elapsed>`.
- End: `ptest: simulated passed · <N> tasks · <tests> tests (not a real green)`, or the failed, incomplete
  or timeout line with its reason.
- Every line produced on the fake path includes the word `simulated`.

## Never a real green (negative contracts)

A fake result is invented. It must never be trusted as evidence that code was tested. On the fake path ptest:

- never writes the run to checkout history: no baseline, no timing evidence, no kill evidence. A fake
  2-second "full run" would otherwise shrink future compound deadlines;
- never records to the project `verified.json` ledger (`verified.record_green`);
- never moves a last-green point (`lastgreen.record_pass` / `record_failure`);
- never satisfies the full gate, a monorepo child's "unchanged since green" skip, or "already verified" for
  any later run, simulated or real;
- never reads or uploads `.env*` files, and never contacts the network.

Each contract gets a regression test that runs a fake pass and then proves that the next **real**
`ptest --full` on the same tree still executes.

## Acceptance tests

1. Without `PTEST_REMOTE`, an existing full-run test passes unchanged, and no remote code path is entered.
2. Planner: on fixture trees, every test file appears in exactly one bucket. The same input gives the same
   plan. An oversized folder is split by file. An empty suite makes no remote run.
3. Pack: `.env`, `.venv`, `node_modules`, `.git` and ignored files are absent. An outside-pointing symlink
   is refused. The tarball is gone after pass, fail, incomplete, timeout and cancel.
4. Each scenario in the fake table produces the verdict and exit code in the merge table.
5. A garbage result, a wrong digest, or a result whose files don't match its bucket gives incomplete,
   never passed.
6. Ctrl-C mid-wait gives exit 130, the fake job is cancelled, and nothing is left in the run directory.
7. Two concurrent fake runs of the same digest make one dispatch, and both report the same verdict.
8. A fake run holds no local worker slot: a concurrent local bare run is granted its slots.
9. The never-a-real-green contracts, as above.
10. Unknown `PTEST_REMOTE` value gives exit 2. `PTEST_REMOTE=fake` with a bare or scoped run runs locally
    as today.

## Open points for the implementation plan

- Values of `TARGET_TASK_WEIGHT`, `MAX_TASKS` and the remote admission cap.
- Where the remote admission lives in the scheduler (a new resource kind vs a separate lease file).
- Exact shape of the per-task result document, which stage 3 must produce verbatim.
