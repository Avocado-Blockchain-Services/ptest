# Context pack — fixture rows paired with the chosen record's run

Worktree: /home/ingmar/worktrees/ptest/cc-fixture-run-pairing/ptest
Branch: feature/fixture-run-pairing (off LOCAL feature/lazy-edge-inflation @ 1a717f5)
Full brief: .pipeline/progress.md (first line). Read AGENTS.md and docs/ptest-agent.md.

## Files this feature touches

- `src/ptest/contracts.py` — `DependencySnapshot` (~line 1774). Add a per-run fixture
  mapping with a default that keeps every existing constructor valid, e.g.
  `fixture_runs: Mapping[tuple[int, str], FixtureRecord] = field(default_factory=dict)`
  keyed (dense fixture id, run_id). Keep `fixtures` (the N1 union) unchanged.
  Empty mapping => planner behaves exactly as today (union for every fixture).
- `src/ptest/selection_store.py` — `SelectionStore.snapshot()`, N1 block (~lines 947-990).
  While building the union, also record each row as `fixture_runs[(dense, run_id)]`
  (raw per-run record, no merging). Schema already has
  `fixture_deps PRIMARY KEY(fixture_id, run_id)` (~line 172): no schema change, no
  `SELECTION_PROTOCOL` bump ("ptest-selection-v1", contracts.py ~1373).
- `src/ptest/selection_planner.py` — node loop (~lines 690-730):
  - R22 `distance(rec)`: `_context_paths(vocabulary, deps.fixtures, rec.deps, ...)`
    must use a fixture map paired to `rec.run_id`.
  - chosen record: `missing_fixture`, `own`, `lenient`, `fixture_opaque` must read the
    map paired to `node.run_id`.
  - Pairing rule per fixture id fid and run R: `deps.fixture_runs.get((fid, R))`, else
    `deps.fixtures.get(fid)` (union fallback), else missing (today's
    `_FIXTURE_REASON`). Opaque comes from whichever record was picked.
  - `_context_paths(vocabulary, fixture_map, ...)` (~line 430) takes any mapping; a small
    helper building `{fid: record}` per (node fids, run) is enough. Nested calls pass
    `fids=()`, so no recursion concern.
  - Other readers of `snapshot.fixtures`: none in selection_engine / status / report
    (grep `\.fixtures` in src/ptest confirmed only planner lines 700-728 read the
    snapshot union). Store lines ~1158-1464 read `RunDependencies.fixtures` (ingest
    side), not the snapshot — leave them alone.
- `tests/ng/test_selection_planner.py` — new regression tests (helper `SNAP` at ~line 151
  builds `fixtures={f.fixture: f for f in fixtures}`; extend it with an optional
  per-run argument WITHOUT changing existing calls' behaviour). Section "Fixtures (N1)"
  ~line 912; "R22 / R23 chosen record" ~line 2715 (`_two_record_case` pattern).
- `tests/ng/test_selection_store.py` — `test_snapshot_unions_fixture_rows_across_runs`
  (~line 1150) stays as is (union kept); add a sibling asserting `fixture_runs` carries
  each run's own row (RUN_A has funcs [0,1], RUN_B has [0]).

Required tests (each names its oracle in its docstring):
1. stickiness regression (fails before fix): old run r-old fixture row holds X; newer
   r-new row lacks X; node's chosen record is r-new; change X => node NOT selected via
   fixture.
2. fallback: chosen run has no row for a referenced fixture => union used.
3. N1: older run's node (chosen record r-old) still selected by X after narrowed r-new.
4. opaque: opaque row in run R makes R's nodes opaque; a non-opaque row in R for a node
   of R is not made opaque by another run's opaque row.
5. R22 distance uses the paired rows (a stale path only in another run's fixture row
   must not move the chosen record).
Plus one store-level test that the snapshot exposes per-run rows.

## Precedent file to imitate

`tests/ng/test_selection_planner.py` (VB/NODE/RUN/FIX/SNAP/INP helpers, `_plan`,
`_two_record_case`); source style follows the existing N1 block in
`src/ptest/selection_store.py`.

## Runner and exact commands (ptest repo)

- runner: ptest (root `.ptest.toml` committed on the base branch)
- after each edit, from the worktree root: `ptest --base feature/lazy-edge-inflation`
  (bare `ptest` semantics, scoped to this branch's changes)
- one file: `ptest tests/ng/test_selection_planner.py`
- never `--cov`, never `--full` inside a task, never a raw pytest; never add
  `--workers/--timeout`. Do not pipe output through grep/tail/head.
- the ONE integrated gate, at chain end by Verify: `ptest --full`
- after source changes: `graphify update .`

## Validation (planning only, after tests are green)

`uv run --project /home/ingmar/worktrees/ptest/cc-fixture-run-pairing/ptest python
/tmp/claude-1000/s/950455282759/scratchpad/probe.py
/tmp/claude-1000/s/950455282759/scratchpad/selprobe
/home/ingmar/worktrees/persea/cc-approval-ambiguous/persea
/tmp/claude-1000/s/950455282759/scratchpad/selprobe/changed.txt`
— must not crash; report the selected count. Store copy is read-only; existing node
records are still inflated, so a large count is expected. Never run persea tests or
ptest against persea.

## localOnlyPaths

`.pipeline/progress.md`, `.pipeline/context-pack.md` — tracked historical files
overwritten as working state and marked skip-worktree in this worktree. Never stage or
commit them (no `git add -A`, no `git add .pipeline`).

## Migrations

None (SQLite selection store schema unchanged; no DB migrations in this repo).
