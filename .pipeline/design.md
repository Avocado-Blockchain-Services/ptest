# Design: fixture rows paired with the chosen record's run

Authoritative copy:
/home/ingmar/worktrees/ptest/cc-fixture-run-pairing/ptest/.pipeline/design.md
(the uncommitted chain-worktree file). A `.pipeline/design.md` in a task
worktree is a stale historical file.

Created: 2026-12-11 · Author: architect-agent · Branch: feature/fixture-run-pairing
(off local feature/lazy-edge-inflation @ 1a717f5) · One task: T1.

## 1. Problem (verified in source)

- `SelectionStore.snapshot()` (src/ptest/selection_store.py, N1 block ~L947-975)
  folds the `fixture_deps` row of every retained run into one `FixtureRecord`
  per dense fixture id (functions/modules/data unioned, opaque sticky, `run_id`
  = newest contributing run).
- `fixture_deps` rows leave only when their run is deleted (ON DELETE CASCADE).
  A run is deleted only once it has no node rows left. So an inflated row from
  an old run stays in the union while any node of that run is retained.
- The planner (src/ptest/selection_planner.py ~L697-729) reads that union in
  two places:
  - R22 `distance(rec)`, which uses `deps.fixtures` for every candidate record;
  - the chosen record's `missing_fixture`, `own`, `lenient` and
    `fixture_opaque`.

  A node whose chosen record is a fresh, slim run R therefore still inherits
  every function that any older run's row recorded for the same fixture.
  Node records heal through R22. Fixture records never heal.

## 2. Decisions

D1. **Pairing rule.** A node record `rec` of run R that references fixture id
    `fid` gets its fixture context from:
    1. `snapshot.fixture_runs[(fid, R)]` if that key exists. This is R's own
       raw row, not merged.
    2. Otherwise `snapshot.fixtures[fid]`, which is today's N1 union. This is
       the fallback for a run with no row for that fixture.
    3. Otherwise nothing. The fid is absent, which is today's "fixture record
       missing" (`_FIXTURE_REASON`, opaque, corrupt in strict mode).

    The rule applies to the R22 distance of every candidate record (with
    `rec.run_id`) and to all four chosen-record reads (with `node.run_id`).

D2. **N1 protection is preserved by construction.** An older run's nodes pair
    with that older run's own row. A narrowed newer re-record cannot drop deps
    those nodes rely on. The union stays in the snapshot unchanged, so the
    fallback and any other reader keep today's semantics.

D3. **Opaque comes from the record that was picked.** If R's row is opaque,
    R's nodes are opaque. If R's row is not opaque, R's nodes are not made
    opaque by another run's opaque row. A union fallback stays sticky-opaque,
    as today.

D4. **No schema change and no protocol bump (verified).**
    - Schema L172 already has
      `fixture_deps(fixture_id, run_id, deps, PRIMARY KEY(fixture_id, run_id))`.
    - `_store_fixtures` (L1459-1470) rewrites exactly the rows of
      `planned.run_id`. `_store_nodes` (L1440-1456) rewrites the same run's
      node rows, so within one run node rows and fixture rows always come from
      the same update.
    - `SELECTION_PROTOCOL` ("ptest-selection-v1", contracts.py ~L1373) is
      untouched. The store already holds everything needed; only the
      in-memory snapshot gains a view.

D5. **Empty `fixture_runs` means exactly today's behaviour.** Every
    hand-built snapshot (tests, engine fakes) and any older caller then
    behaves byte-identically. Every lookup falls through to the union.

D6. **Other readers of `snapshot.fixtures` (grep verified).**
    - The planner's L700-728 are the only readers of the snapshot union in
      src/ptest.
    - `selection_engine.py:1444` (`_run_data_paths`) and `selection_store.py`
      L1158-1464 read `RunDependencies.fixtures`. That is the ingest-side
      type, not the snapshot, so they are unchanged.
    - `doctor_fix`/`deterministic_items` call `listing.as_snapshot()`, an
      unrelated type.
    - The engine's `store.snapshot()` at L820 and L1657 passes the snapshot
      to the planner (plan, `audit_classify`). Neither reads `.fixtures`
      directly. `audit_classify` gets pairing for free through the planner's
      decision.
    - Status, report and meta read nothing from fixtures. No other reader
      changes behaviour.

D7. **Not in scope.**
    - Cutting lazy edges into test-defined code. The prototype gave only a
      marginal gain.
    - Evicting old fixture rows.
    - Any store write-path change.
    - Any migration.

## 3. Frozen interfaces (exact final shape)

F1. `src/ptest/contracts.py`, `DependencySnapshot`. Append ONE field as the
    LAST field, after `inventory`. The class is
    `@dataclass(frozen=True, slots=True, eq=False)`, so a defaulted field must
    come last.

```python
    # Each retained run's own fixture_deps row, unmerged: (dense fixture id,
    # run_id) -> that run's record (record.run_id == run_id). The planner
    # pairs a node record of run R with (fid, R) and falls back to the N1
    # union in ``fixtures`` only when R has no row. Empty = union only.
    fixture_runs: Mapping[tuple[int, str], FixtureRecord] = field(
        default_factory=dict)
```

`fixtures: Mapping[int, FixtureRecord]` stays as is: the same union, the same
`run_id` (newest contributor) and the same sticky opaque.

F2. `src/ptest/selection_store.py`, `SelectionStore.snapshot()` N1 loop.
    - Keep the union exactly as today.
    - In the same loop, under the same `if fixture_id in fixture_key_of:`
      guard, store the already-built per-row `record` (do not call `remap`
      again): `fixture_runs[(dense, run_id)] = record`.
    - Pass `fixture_runs=fixture_runs` to `DependencySnapshot(...)`.
    - Rewrite the N1 comment and the module docstring line ~22
      ("``fixture_deps``: per-(fixture, run) dep sets.") to say that the
      snapshot exposes both the per-run rows (paired by the planner) and the
      union (fallback).

F3. `src/ptest/selection_planner.py`. Add one private helper next to
    `_context_paths`, with exactly this name and signature:

```python
def _paired_fixtures(deps, fids, run_id):
    """Fixture records a node record of run ``run_id`` is judged with.

    Per fixture id: that run's own row (``deps.fixture_runs[(fid, run_id)]``),
    else the N1 union (``deps.fixtures[fid]``), else omitted (= fixture record
    missing). Returns {fid: FixtureRecord}.
    """
    runs = getattr(deps, "fixture_runs", None) or {}
    union = deps.fixtures
    paired = {}
    for fid in fids:
        record = runs.get((fid, run_id))
        if record is None:
            record = union.get(fid)
        if record is not None:
            paired[fid] = record
    return paired
```

Call sites (no other planner change):

- R22 `distance(rec)`:
  `fids = list(rec.fixtures)`;
  `_context_paths(vocabulary, _paired_fixtures(deps, fids, rec.run_id), rec.deps, fids, lenient=True)`.
- Chosen record: `node_fids = list(node.fixtures)`;
  `paired = _paired_fixtures(deps, node_fids, rid)`;
  `missing_fixture = any(fid not in paired for fid in node_fids)`.
  `own` and the lenient retry call `_context_paths(vocabulary, paired, ...)`.
  `fixture_opaque` reads `paired[fid].deps.opaque`.
- `_context_paths` keeps its signature. Its nested call already passes
  `fids=()`, so the paired map is never consulted recursively.

No other module may define or import a pairing helper.

## 4. Task T1 (the only task; dependsOn: [])

Pair each node's chosen record, and every R22 candidate, with its own run's
`fixture_deps` rows. Tests come first.

**Owned files:**
- src/ptest/contracts.py
- src/ptest/selection_store.py
- src/ptest/selection_planner.py
- tests/ng/test_selection_planner.py
- tests/ng/test_selection_store.py
- tests/ng/test_contracts.py

Ownership check (grep, recorded here):
- tests/ng/test_selection_engine.py builds `DependencySnapshot` only with
  `fixtures={}`.
- test_selection_e2e.py, test_selection.py, test_tiered_smoke.py and
  test_tiered_smoke_xdist.py have no multi-run fixture-dep scenario. The
  tiered fixture repo's conftest declares no `scope=`, so it records no
  higher-scope fixture rows.
- test_selection_ingest.py and test_selection_recorder.py test the ingest
  side only.

None of these need edits. If one of them goes red, that is a defect in T1's
change to fix in owned source, not a test to edit.

### Order of work (tests first)

1. Write the new planner tests (section 5). Run
   `ptest tests/ng/test_selection_planner.py` and confirm that test P1
   (stickiness) and test P5 (R22) FAIL against the unchanged planner. The
   tests need `fixture_runs` on the snapshot, so first add F1 (contracts
   field only), then the tests. They must fail on the unchanged planner.
   Record the failing end line in the task report.
2. Implement F3 in the planner. P1 to P6 go green.
3. Add the store test S1 (it fails while the snapshot lacks the map), then
   implement F2.
4. Add C1 to tests/ng/test_contracts.py.
5. Iterate with `ptest --base feature/fixture-run-pairing` (bare-ptest
   semantics scoped to the chain branch) from the worktree root, plus
   `ptest <file>` for single files. Never `--full`, never `--cov`, never
   `--workers`/`--timeout`, never a raw runner, never piped output.
6. Run `graphify update .` after the source changes. Commit explicit paths
   only.

### Acceptance

- [ ] F1/F2/F3 implemented exactly as frozen. `fixtures` (the union) is
      unchanged in content and `run_id`.
- [ ] P1 to P6, S1 and C1 pass. P1 and P5 were shown failing before the
      planner change.
- [ ] Every existing test is still green, with no assertion weakened, skipped
      or deleted. This covers test_selection.py, test_selection_store.py
      (including `test_snapshot_unions_fixture_rows_across_runs`, which stays
      as is), test_selection_engine.py, test_selection_planner.py,
      test_selection_recorder.py, test_selection_ingest.py and
      test_tiered_smoke*.py.
- [ ] No schema SQL change. No `SELECTION_PROTOCOL` change. No store
      write-path change.
- [ ] Planning-only validation (section 6) ran without a crash. Its selection
      count is reported in the task report.
- [ ] `graphify update .` run. Only owned files committed. `.pipeline/*` and
      `graphify-out` are never staged.

## 5. Tests (each docstring names its oracle)

Shared changes in tests/ng/test_selection_planner.py:

- Extend the `SNAP` helper with a trailing keyword `fixture_runs=()`, an
  iterable of `FIX` records, mapped as
  `{(f.fixture, f.run_id): f for f in fixture_runs}`.
- Every existing `SNAP(...)` call stays unchanged and produces an empty
  `fixture_runs`, which by D5 is today's behaviour.
- Put the new tests in the "Fixtures (N1)" section, or in a new sub-section
  "Fixture rows paired with the chosen run" right after it. Imitate
  `test_session_fixture_change_selects_all_users` and `_two_record_case`
  (VB/NODE/RUN/FIX/IDX/PF/FI/SC/INP/`_plan`/`tier`).

Realism rule for every planner test:
- The snapshot must look like what `store.snapshot()` really yields:
  `fixtures` = the union of every `fixture_runs` row for that fid (functions
  unioned, opaque OR-ed, `run_id` = newest), and `fixture_runs` = the raw
  rows.
- The node must not reach the changed function any other way. Its own
  `funcs`/`mods` must not include X or X's path, and the test file must not
  import X's module, so static reach cannot select it.
- Only the fixture path can select it. Assert on `tier(d, NID)` and
  `PL.is_selected`, not only one of them.
- `_records_of` (planner L494) returns `deps.records` verbatim when it is
  set; it has no fallback to `nodes`. So when a test passes `records=`, it
  must list EVERY node, single-record ones included (e.g.
  `records={NID: [n_new, n_old], "n_keep": [n_keep]}`). Otherwise the
  missing node is never planned.
- Test P3's "B not selected" also fails before the fix, because the union
  carries X.

**P1 (stickiness regression; fails before the fix).**
Oracle: the brief's REQUIRED BEHAVIOUR ("fixture contexts come from run R's
fixture_deps rows"), and the persea `_module_app` stickiness bug report.

Setup:
- Session fixture `fx`.
- r-old (recorded_at=1) row deps = funcs [(LIBX, "x"), (LIBC, "c")].
- r-new (recorded_at=2) row deps = funcs [(LIBC, "c")].
- The node NID has a record in each run, and both reference `fx`.
- `records={NID: [n_new, n_old]}`.
- LIBX's function `x` changed (the LIBX digest differs from the tree in BOTH
  runs). R22 then picks r-new either way: under the union both distances are
  1 and the newest wins; with pairing r-new's distance is 0.
- Add a second node `n_keep` whose only record is from r-old and references
  `fx`, so r-old is retained through other nodes, as in persea.

Assert:
- `d.chosen[NID] == "r-new"`;
- NID is not selected, and `tier(d, NID)` is not `(T1, "d")`;
- no fallback reason for NID.

Also assert that `n_keep` (r-old) IS selected via `fx`. That
covers D2 in the same scenario.

**P2 (fallback to the union).**
Oracle: D1.2 and the brief ("only when R has no row for a referenced fixture
fall back to today's behaviour").

Setup: the chosen run r-new has NO `(fx, "r-new")` key. `fixtures[fx]` (the
union, from r-old) holds X.

Assert: the change to X selects NID with tier `(T1, "d")`, and NID has no
"fixture record missing" fallback.

**P3 (N1 kept).**
Oracle: N1 (selection_store.py comment and
`test_snapshot_unions_fixture_rows_across_runs`): "a narrowed re-record must
not drop deps other retained runs' nodes still rely on".

Setup:
- Node A's only record is from r-old, whose row has X.
- Node B's only record is from r-new, whose narrowed row lacks X.

Assert: changing X selects A (T1 "d") and does not select B.

**P4 (opaque from the picked row), two parts.**
Oracle: D3 and the brief ("opaque fixture rows stay opaque for nodes of that
run").

- (a) R's row is opaque, so R's node gets fallback reason `_OPAQUE_REASON`
  ("opaque: spawned a process or overflowed"; use `PL._OPAQUE_REASON` or
  the literal, as the existing opaque tests do).
- (b) r-old's row is opaque and r-new's row is not. The union is opaque
  (sticky). A node chosen from r-new has NO opaque fallback, and an unrelated
  change does not select it.

**P5 (R22 distance uses paired rows; fails before the fix).**
Oracle: spec R22 ("the record nearest the tree decides, then the newest") and
the brief ("apply the same pairing in the R22 distance computation").

Setup:
- r1 (recorded_at=1) and r2 (recorded_at=2), each with a record of NID, both
  referencing `fx`.
- `fixture_runs`: (fx, r1) has a function in path P; (fx, r2) does not.
  The union has P.
- P's digest in r2 differs from the current tree (stale for r2 only). In r1,
  P is current.
- No other stale path.

Without pairing, r2's distance counts P (=1) and r1 wins. With pairing both
distances are 0 and the newest wins.

Assert `d.chosen == {NID: "r2"}`.

**P6 (empty `fixture_runs` = union).**
Oracle: D5 and invariant "existing snapshots behave as before". This is a
P1-shaped setup with `fixture_runs` empty. Assert the node is still selected
via the union, as today. This pins that the fallback path is the old code path.

**S1 (tests/ng/test_selection_store.py).**
Oracle: F2 and D4 ("fixture_deps already stores one row per (fixture, run)").

Add a sibling next to `test_snapshot_unions_fixture_rows_across_runs`, using
the same two updates and the same function vocabulary
`funcs = ((1, "setup_sqlite"), (1, "setup_pg"))`: RUN_A full records the
fixture with both functions, RUN_B scoped records it with `setup_sqlite` only.

`SelectionStore.snapshot()` assigns new dense function ids by sorting
`(path_index, qualname)`, so the snapshot ids differ from the ids passed to
`update` (in the snapshot `setup_pg` sorts before `setup_sqlite`). The
assertions must therefore resolve ids to names through the snapshot's own
vocabulary, never compare raw id literals. Use a local helper
`def names(ids): return {snap.vocabulary.functions[f][1] for f in ids}` (the
same pattern the file already uses at the `snap.vocabulary.functions[f][1]`
lookup). Assert:
- `sorted(snap.fixture_runs) == sorted([(0, RUN_A), (0, RUN_B)])` (one
  fixture in the snapshot, so its id is 0);
- `names(snap.fixture_runs[(0, RUN_A)].deps.functions) == {"setup_pg", "setup_sqlite"}`;
- `names(snap.fixture_runs[(0, RUN_B)].deps.functions) == {"setup_sqlite"}`
  (the narrowed row RUN_B actually stored; this is the F2/D4 oracle);
- each record's `run_id` equals its key's run;
- `names(snap.fixtures[0].deps.functions) == {"setup_pg", "setup_sqlite"}`
  (the union is unchanged) and `snap.fixtures[0].run_id == RUN_B`.

Optionally add a third update that rewrites RUN_B and assert its key now
reflects the rewrite (`_store_fixtures` deletes the run's rows first);
assert it via `names(...)` as above, never with raw id literals.

**C1 (tests/ng/test_contracts.py).**
Oracle: F1 default. In
`test_dependency_snapshot_and_inputs_new_fields_default_empty`, add
`assert snapshot.fixture_runs == {}`. Optionally also add a construction with
an explicit mapping, to prove the field round-trips.

## 6. Validation beyond tests (planning only; T1 runs it after green)

```
uv run --project <T1 task worktree> \
  python /tmp/claude-1000/s/950455282759/scratchpad/probe.py \
  /tmp/claude-1000/s/950455282759/scratchpad/selprobe \
  /home/ingmar/worktrees/persea/cc-approval-ambiguous/persea \
  /tmp/claude-1000/s/950455282759/scratchpad/selprobe/changed.txt
```

- Use the task's own worktree as `--project`, so the changed source is the one
  imported.
- The run must not crash. Report the `selected`/`reached`/`recorded` line and
  the fallback counter.
- Do this ONLY against the read-only store copy. Never run persea tests or
  ptest against a persea checkout.
- Existing node records in that store are still inflated, so a large count is
  expected. It is not an acceptance threshold.
- Optional, as a diagnostic: in the report, compare the number of nodes whose
  paired `_module_app` row is smaller than the union, e.g. via
  `len(snapshot.fixture_runs)` versus `len(snapshot.fixtures)`.

## 7. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| A node's run lacks a row for a fixture it references (partial xdist worker file) | wrong "missing" | D1.2 falls back to the union, as today; P2 pins it |
| A slim fresh row hides a dep the test truly has | missed test | the row is that run's real recording of the same node; the N1 concern (per-consumer behaviour) is covered because each node pairs with its own run; the audit/self-audit still learns misses |
| Snapshot memory grows (per-run records retained) | small | the records were already built per row; now they are kept; bounded by runs × fixtures |
| Hand-built snapshots or fakes lack the attribute | AttributeError | `getattr(deps, "fixture_runs", None) or {}` in `_paired_fixtures`; D5 |
| Smoke/engine test turns red | gate fails | grep shows no multi-run fixture scenarios; if one turns red, fix the source, never the assertion |

## 8. Chain end

The orchestrator brings feature/lazy-edge-inflation in. It then runs one
`ptest --full` (no `--cov`) at the chain tip. No push, merge, tag, release or
CLI replacement.
