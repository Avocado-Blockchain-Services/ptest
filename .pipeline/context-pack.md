# Context pack — ptest 0.9.0 remote fake queue (stage 1)

Worktree: /home/ingmar/worktrees/ptest/cc-remote-fake-queue/ptest  (branch feature/remote-fake-queue, off local main 8bb7145)
.pipeline/progress.md and this file are working state: NEVER stage or commit them (.pipeline/ is partly tracked; add files by name).

## Specs (read both; amendment wins)
- docs/superpowers/specs/2026-10-02-remote-fake-queue-design.md   (base: §1 activation, §2 plan, §3 pack, §4 queue+fake, §5 merge, §6 output, negative contracts, acceptance 1-8)
- docs/specs/2026-12-14-ptest-0.9.0-remote-fake-queue.md          (M1-M10: separate RemoteOutcome type, no RunResult; extra refused flags; extra untouched stores; fixed next: line; constants; run dir; help/changelog; acceptance 9-13)
Keep it simple: development mode only. No network, no GCP, no coordinator slot, no [setup].

## Runner and test commands (ptest repo: root has .ptest.toml)
- runner: ptest. Read docs/ptest-agent.md before touching tests. Never pytest directly.
- after each edit, from the worktree root: `ptest`  (bare; runs the tests the change reaches)
- one file / folder:                          `ptest tests/ng/test_remote_plan.py`
- the ONE integrated gate, Verify phase only, once at the end: `ptest --full`  (never per task)
- never add --workers/--timeout/--queue-timeout; never pipe ptest output; follow the final `ptest: next:` line.
- coverage command / coverage gate / install command: none (ptest owns setup).
- localOnlyPaths: [] . No DB migrations (no migration head).
- after source changes: `graphify update .` in the worktree.

## Precedent to imitate
- src/ptest/next_action.py + tests/ng/test_next_action.py : small pure module, C.NextAction, `_cut` reason bound (C.NEXT_REASON_MAX_CHARS = 79), table-driven tests with named oracles. New remote_* modules follow this style (small, pure where possible, frozen dataclasses, `from . import contracts as C`).

## Files this feature touches (and owner task)
New modules (src/ptest/):
- remote_plan.py      T1  planner: test roots dedupe, units, python_files/norecursedirs via review_context.py's pytest-config reader (_pytest_config_options ~L1301, default patterns ~L1370), weights, N = clamp(ceil(W/T),1,MAX_TASKS), greedy LPT packing, scan-limit refusal, empty suite. Constants TARGET_TASK_WEIGHT_MEASURED_S=240, TARGET_TASK_WEIGHT_COUNTED=400, MAX_TASKS=32.
- history.py (edit)   T1  add ONLY `read_baseline_file_weights(domain, checkout) -> dict[str, float] | None` using `_open_store_read_only` (~L814) and `_inventory_from_dict` (~L1193); never writes; None on any error. Do NOT use read_history.
- remote_pack.py      T2  source.tar build (git tracked + untracked-not-ignored; exclusions .env*/.venv/node_modules/.git/gitlinks/devices/FIFOs/sockets; symlink rules; member-name normalisation; sha256; freshness re-snapshot -> changed-during-run; bounds via contracts input limits / source.py _MAX_FILES -> scan-limit; unsafe-path refusal), run dir `<state domain>/remote/<run id>/` mode 0700, deletion at end, dead-owner reclaim reusing the existing pid+birth proof (leases.py / scheduler.py owner_pid+owner_birth) — do not write a second one.
- remote_queue.py     T3  Queue protocol (submit/status/results/cancel), Job (buckets as `tuple[tuple[str, ...], ...]` file lists + per-bucket static test counts + tar path + sha256 + deadline), per-task result document, FakeQueue, PTEST_REMOTE_FAKE scenario parser (pass, fail:i, lost:i, hang:i, malformed:i, wrong-hash:i, wrong-files:i, delay:s).
- remote_merge.py     T3  task-result validation, verdict precedence table (130 > 70 > 1 > 79), frozen `RemoteOutcome` (status, exit_code, reason, task counts, failed ids; no serializer), and the fixed next: decision as C.NextAction (dispatched: `report · simulated <verdict>: the code was not tested`; empty suite: `report · simulated: no test files found`).
- remote.py           T4  orchestration: activation check (PTEST_REMOTE, CLI --full with no paths), refused flags (--workers, --no-setup, --cov, --result-json, --shadow, --queue-timeout -> exit 2 naming the flag), plan->pack->submit->wait (progress ~15 s, deadline via operations.resolve_compound_timeout ~L166, Ctrl-C -> cancel, 130)->merge->output lines (base §6), run-dir cleanup.
- cli.py (edit)       T4  enter remote path in `_main` (~L4576) after config load, before the local full-run paths (standalone and monorepo `if parsed.full:` ~L4641); make `_end`/_Ledger (~L3621) print the remote next: line and NOT read/write next-outcome.json; no _note_run, no _execute for simulated children; monorepo total per base §6 + M7 (monorepo.execute_full, _emit_monorepo_total, next_action.aggregate).
New tests (tests/ng/): test_remote_plan.py (T1), test_remote_pack.py (T2), test_remote_queue.py + test_remote_merge.py (T3), test_remote_cli.py (T4: activation, refusals, every scenario e2e, Ctrl-C, never-a-real-green byte snapshots of history db, verified.json, lastgreen dir, full-lease.json, selection.db, next-outcome.json + writers patched to raise, monorepo pytest+vitest, unset-PTEST_REMOTE unchanged).
Version/docs (T5): pyproject.toml, src/ptest/contracts.py (PTEST_VERSION line only), uv.lock, tests/ng/test_contracts.py, tests/ng/test_acceptance.py, tests/ng/test_next_action.py (version pins), tests/ng/test_agent_assessment_contract.py (DOCTOR_GOLDEN_SHA256 / DOCTOR_ERROR_GOLDEN_SHA256 re-recorded: only the version changed), docs/changelog.md (0.9.0 entry), src/ptest/help.py (one env entry, near PTEST_STATE_DIR ~L38). Precedent: commit 6303cb3 (0.8.1 bump).
MUST NOT change: docs/ptest-agent.md, src/ptest/resources/repository-agent-guide.md, next-outcome/selection/history writers' behaviour when PTEST_REMOTE is unset.

## Ownership notes (settled at setup)
- Problem codes unsafe-path, scan-limit, changed-during-run, report-invalid, execution-timeout already exist in contracts.py: reuse them via C.Problem / cli._problem. No task except T5 edits contracts.py (T5: the PTEST_VERSION line only). RemoteOutcome lives in remote_merge.py, not contracts.py.
- No other 0.8.1 pins exist outside the T5 file list (comments in operations/progress/selection_engine/source mention 0.8.1 historically; leave them).
- T5 runs `uv lock` in its own worktree; never copy the parent checkout's modified uv.lock.
- Order: T1, T2, T3, T5 start at once; T4 forks after T1-T3 are merged into the chain branch.
