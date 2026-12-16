# ptest 0.9.2 `exclusive` + persea_ai `scripts/check` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `ptest exclusive -- <command>` runs an outside command while holding the whole ptest machine queue, and persea_ai runs its gate through it with a new `scripts/check`, leaving `make check` and CI ptest-free.

**Architecture:** A new `src/ptest/exclusive.py` admits one exclusive lease through the existing scheduler, runs the literal argv through the existing guard, finalizes, and returns the command's exit code. The scheduler marks these leases with a reserved resource name and, for them only, tolerates live descendants outside the guard's process group while the command runs. persea_ai gets a host-side wrapper that traps stop signals and forwards SIGTERM to its own in-container `ptest exclusive`.

**Tech Stack:** Python 3.12+ / pytest (ptest repo, run through its own `./ptest`), bash, persea_ai `ci/` pytest project.

**Spec:** `docs/specs/2026-12-15-ptest-0.9.2-exclusive-command.md` (ptest repo). Every task's implementer reads it.

## Global Constraints

- Two repositories and two worktrees:
  - ptest: `/home/marco-tamayo/worktrees/ptest/cc-exclusive-command`, branch `cc/exclusive-command` from `origin/main` (e5a2925, 0.9.1). Tasks 1–6.
  - persea_ai: create `/home/marco-tamayo/worktrees/persea_ai/cc-check-wrapper/persea_ai`, branch `cc/check-wrapper` from `origin/dev`, symlink `.env` from the main checkout. Tasks 7–10.
- **ptest tests run only through the repo's own launcher**, from the ptest worktree root, with the state directory outside home:
  `env PTEST_STATE_DIR=/tmp/claude-1000/s/124684165077/scratchpad/ptest-state uv run --locked --extra test ./ptest <test file>`
  (below: `PT <test file>`). Never raw pytest, never `ptest update`.
- **persea_ai tests** run with `scripts/dev ptest <test file>` from the persea_ai worktree root.
- **Implementers run only the test files they touched**, one file per run. No folder scopes, no `--full`, no bare `ptest`. The full gates (ptest `--full`, persea_ai `scripts/check`) run once, by the orchestrator, in Tasks 6 and 10.
- **No wall-clock tests.** Synchronize on files, pipes or FIFOs (`support.PipeBarrier`, a FIFO the fake blocks on), never `sleep` + assert. Bounded waits for an event are fine.
- **No wait loops that outlive you:** no `pgrep -f`/`until [ -f … ]` background loops; every process a test starts is killed and reaped in a `finally`.
- **Unchanged contracts (spec N1, section 3):** run-command output bytes, exit codes, result documents, `next:` lines, admission/FIFO order, coordinator schema (`SCHEMA_VERSION = 1`).
- **Values from the spec:** queue timeout default 14400 s, range 1..86400; execution deadline default `C.MAX_COMPOUND_TIMEOUT_S` (86400 s), `--timeout S` lowers it; argv limits are `_check_argv_tokens` (256 tokens, 16 KiB each, 128 KiB total, UTF-8, no NUL) → exit 2 before queueing; signal exits 130 (SIGINT), 143 (SIGTERM), 129 (SIGHUP); killed command → 128 + signal.
- **Reserved resource name:** `EXCLUSIVE_RESOURCE = "ptest:exclusive"` in `src/ptest/contracts.py`. User `[resources] locks` may not start with `ptest:`.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Skip `graphify update .` in the ptest worktree: it has no `graphify-out/`, and building one may send source to a provider (ptest AGENTS.md forbids that without approval).

## Review Focus

1. **A step of the gate leaves its own session** (persea-check `start_new_session=True`) while another run polls the queue: the lease must stay RUNNING and the exit code must be the command's. Pinned in Task 2 (scheduler) and Task 4 (end to end).
2. **The caller is killed with SIGKILL** while the command runs: the machine must come free once the command ends, without `ptest release`. Pinned in Task 5 (A3).
3. **A command that floods output and exits non-zero** (`make check` prints thousands of lines): every byte arrives, in order, before ptest exits, and the code is preserved. Pinned in Task 4 (N4 with 1 MiB of output).
4. **A directory named `exclusive`** where the user types `ptest exclusive`: same ambiguity `release` already handles. Pinned in Task 1.
5. **Two `scripts/check` running at once in different worktrees, one stopped:** only the stopped one's in-container process gets SIGTERM. Pinned in Task 7.

---

## Part A: ptest 0.9.2 (ptest worktree)

### Task 1: `exclusive` grammar, dispatch, help

**Files:**
- Modify: `src/ptest/cli.py` (`_INSPECTION`, `_UPDATE_CHECK_EXEMPT`, `ParsedArgs`, the per-command parse block next to `release` at ~591, `_static_dispatch` next to `release` at ~2834, `_inspection_json_requested`)
- Modify: `src/ptest/help.py` (overview line, topic list line 48, new `_EXCLUSIVE` topic, topic map at ~507)
- Modify: `README.md` (one short section next to `ptest release`)
- Create: `src/ptest/exclusive.py` (only the entry point signature in this task)
- Test: `tests/ng/test_exclusive_cli.py`

**Interfaces:**
- Produces: `ptest.exclusive.run_exclusive(domain: C.DomainPaths, argv: tuple[str, ...], cwd: Path, *, queue_timeout_s: float, timeout_s: float | None, quiet: bool, verbose: bool) -> int`. In this task its body raises `NotImplementedError`; Task 3 implements it.
- Produces: `ParsedArgs` fields `exclusive_argv: tuple[str, ...] = ()`; it reuses the existing `queue_timeout_s`, `timeout_s`, `quiet`, `verbose` and `fixture_domain` fields.

- [ ] **Step 1: Write the failing tests** in `tests/ng/test_exclusive_cli.py`, in the style of `tests/ng/test_release_cli.py`: monkeypatch `ptest.exclusive.run_exclusive` with a recording fake (`raising=False`), and make `ptest.update.startup_check` fail the test if called.
  - `test_parse_exclusive_argv_after_double_dash`: `parse_argv(["exclusive", "--", "make", "check", "ALL=1"]).exclusive_argv == ("make", "check", "ALL=1")`.
  - `test_options_before_double_dash`: `exclusive --queue-timeout 60 --timeout 30 -q -v -- true` → `queue_timeout_s == 60`, `timeout_s == 30`, `quiet` and `verbose` true.
  - `test_argv_is_literal_after_double_dash`: `exclusive -- ptest --full -q --queue-timeout 5` gives exactly that argv and leaves the parsed `quiet`/`queue_timeout_s` at their defaults (14400).
  - `test_missing_double_dash_or_empty_command_exits_two_without_call`: for `["exclusive"]`, `["exclusive", "make"]`, `["exclusive", "--"]`, `main` returns 2, the fake is never called, and stderr has one `ptest:` line.
  - `test_unknown_or_repeated_option_exits_two`: `--full`, `--bogus`, `-q -q` → 2, no call.
  - `test_queue_timeout_out_of_range_exits_two`: `0` and `86401` → 2.
  - `test_argv_over_limits_exits_two_before_queue`: 257 tokens; one token of 16 KiB + 1; a token with `\x00` → 2, no call.
  - `test_dispatch_passes_fixture_domain_cwd_and_options`: `main(["--fixture-domain", str(d), "exclusive", "--", "true"])` calls the fake with `domain.root == d`, `cwd == Path.cwd()`, `timeout_s is None`, `queue_timeout_s == 14400`, and returns the fake's int unchanged (try 0, 3, 70).
  - `test_no_next_line_and_no_update_check`: after a dispatched call, stderr contains no `ptest: next:` line and `startup_check` was not called.
  - `test_bare_exclusive_beside_exclusive_dir_names_both`: with a directory `exclusive` in cwd, `["exclusive"]` exits 2 and the message names both `ptest ./exclusive` and `ptest exclusive -- <command>` (mirror `test_bare_release_beside_release_dir_names_both`).
  - `test_help_topic_and_overview`: `ptest help exclusive` and `ptest exclusive --help` print the `_EXCLUSIVE` topic. Exit 0. `ptest --help` contains the line `  ptest exclusive -- <command>      # run a command holding the whole machine (see ptest help exclusive)`, and the topic list line names `exclusive`.

- [ ] **Step 2: Run them to see them fail**
  Run: `PT tests/ng/test_exclusive_cli.py`. Expected: failures (unknown command / missing module).

- [ ] **Step 3: Implement the grammar.** Add `"exclusive"` to `_INSPECTION` and `_UPDATE_CHECK_EXEMPT`, and exclude it in `_inspection_json_requested` like `release` (`--json` after it is the command's). Parse options strictly up to the first `--`. Validate the argv with `C._check_argv_tokens` (or build a throwaway `C.PreparedRun`) so the limits are the guard's own. Map violations to `invalid-config`, exit 2. `_static_dispatch` calls `exclusive.run_exclusive(platform.domain_paths(parsed.fixture_domain), parsed.exclusive_argv, cwd, …)` and returns its value. ptest's own `C.Problem` goes through `_emit_error(problem, kind="exclusive", json_output=False, domain=domain)`. The help topic text states the section 4 contract in five to eight lines: whole machine, FIFO, literal argv, exit code passthrough, no records, nested refusal, signals.

- [ ] **Step 4: Run them to see them pass**
  Run: `PT tests/ng/test_exclusive_cli.py`. Expected: all pass. Then `PT tests/ng/test_help.py` and `PT tests/ng/test_release_cli.py` (touched neighbours): still green. If `test_help.py` pins the exact overview text, update that expectation and nothing else.

- [ ] **Step 5: Commit**
  `git add src/ptest/cli.py src/ptest/help.py src/ptest/exclusive.py README.md tests/ng/test_exclusive_cli.py && git commit -m "exclusive: grammar, dispatch and help"`

### Task 2: Scheduler tolerates session-leaving descendants for exclusive leases only

**Files:**
- Modify: `src/ptest/contracts.py` (add `EXCLUSIVE_RESOURCE = "ptest:exclusive"`; `ResourceConfig.__post_init__` at ~526 refuses user locks starting with `ptest:`)
- Modify: `src/ptest/scheduler.py` (`_recovery_view` at ~1240, where `cause == "escape"` is decided)
- Test: `tests/ng/test_exclusive_scheduler.py`; follow the existing escape tests in `tests/ng/test_scheduler.py` (search `unsupported-detached-descendant`) for how a fixture domain, a registered guard and live descendants are set up.

**Interfaces:**
- Produces: `C.EXCLUSIVE_RESOURCE: str`. Task 3 puts it in `AdmissionRequest.locks`.
- Rule: in `_recovery_view`, when `row["state"] in {"RUNNING", "CANCELLING"}` and `EXCLUSIVE_RESOURCE in _row_resources(conn, row["run_id"])`, an observation whose only fault is `pgid != row["guard_pgid"]` is not an escape. A uid mismatch, an uncertain observation, or any state from DRAINING onward keeps today's verdict.

- [ ] **Step 1: Write the failing tests**
  - `test_exclusive_lease_with_setsid_descendant_stays_running`: admit with `locks=(C.EXCLUSIVE_RESOURCE,)`, register a guard whose child runs `setsid` on a grandchild that blocks on a `PipeBarrier`. Then `scheduler.reconcile(domain)` (persisting path: `enqueue` another request or call the reconcile the tests already use). The row is `RUNNING` with `reason_code is None`.
  - `test_ordinary_lease_with_setsid_descendant_is_uncertain` (N1): the same setup without the resource ends `UNCERTAIN`, `unsupported-detached-descendant`, exactly as today.
  - `test_exclusive_lease_after_draining_keeps_escape_rule`: with the setsid grandchild still alive after `mark_draining`, recovery gives today's escape verdict.
  - `test_user_lock_with_ptest_prefix_refused`: `C.ResourceConfig(locks=("ptest:exclusive",), …)` raises `ValueError` whose message contains `reserved`. `locks=("db",)` is still accepted.
  - `test_admission_request_accepts_reserved_resource`: `C.AdmissionRequest(..., locks=(C.EXCLUSIVE_RESOURCE,))` constructs.

- [ ] **Step 2: Run to see them fail.** `PT tests/ng/test_exclusive_scheduler.py`

- [ ] **Step 3: Implement** the constant, the `ptest:` refusal in `ResourceConfig` (message: `lock name 'ptest:…' is reserved for ptest`), and the rule above. Pass the "exclusive and running" fact into `_observation_cause` as a keyword (`allow_other_group: bool = False`) so its default behavior is byte-identical.

- [ ] **Step 4: Run to see them pass**, then the neighbours: `PT tests/ng/test_exclusive_scheduler.py`, `PT tests/ng/test_scheduler.py`, `PT tests/ng/test_config.py`, `PT tests/ng/test_contracts.py`.

- [ ] **Step 5: Commit** `exclusive: scheduler tolerates session-leaving descendants of an exclusive lease while it runs`

### Task 3: `run_exclusive`: admit, run through the guard, finalize

**Files:**
- Modify: `src/ptest/exclusive.py`
- Modify: `src/ptest/operations.py`: extract what both callers need from `_execute`'s admission loop (~3930–3995) and its command-runner launch/finalization. Keep the run command's behavior and output byte-identical (N1).
- Test: `tests/ng/test_exclusive_run.py`

**Interfaces:**
- Consumes: `C.EXCLUSIVE_RESOURCE` (Task 2); `run_exclusive` signature (Task 1).
- Produces: `operations.wait_for_grant(domain: C.DomainPaths, admission: C.AdmissionRequest, *, queue_timeout_s: float, quiet: bool, verbose: bool, signals: _Signals) -> C.Grant | None`. It returns `None` when a signal cancelled the queued request (after `cancel_pending` confirmed). It raises `C.Problem` for queue timeout and admission problems, and prints the waiting line exactly as today. `_execute` calls it in place of its inline loop.
- Admission for exclusive: `slots = effective_limits(domain).max_slots`, `exclusive=True`, `locks=(C.EXCLUSIVE_RESOURCE,)`, `memory_mb=None`, `owner = platform.process_identity(os.getpid())`. Checkout identity:
  - `root` = `git rev-parse --show-toplevel` of `cwd`; outside a git checkout → `invalid-config`, exit 2.
  - `checkout_id = sha256(realpath(root))[:32]`, the same formula as `operations._checkout`, so same-checkout serialization matches runs.
  - `project_id = sha256(b"ptest:exclusive:" + realpath(root))[:32]`.
- Launch: one `C.PreparedRun(argv=argv, cwd=cwd, report_path=None)`, through `_run_guard`, with `_COMPOUND_TIMEOUT_S` set to `timeout_s or C.MAX_COMPOUND_TIMEOUT_S` and `_STALL_TIMEOUT_S` left at `None`. Finalize with `begin_finalization` / `finish` as the command-runner path does.
- Writes nothing else: no history, verified, last-green, selection, baseline, report, `--result-json` or next-action marker (N2). No `.ptest.toml` is resolved (N3).

- [ ] **Step 1: Write the failing tests**, in-process against a `case.domain(slots=2)` fixture domain and a `support.init_git_repo` checkout:
  - `test_exit_code_passthrough` (N5): for each of `0, 1, 2, 70, 255`, `run_exclusive(domain, ("sh", "-c", f"exit {n}"), repo, …) == n`.
  - `test_killed_command_maps_to_128_plus_signal`: `("sh", "-c", "kill -TERM $$")` → 143.
  - `test_grants_whole_machine_and_frees_it`: during the run (the command signals a barrier and waits on a second one), `scheduler.reconcile(domain)` shows one lease with `slots == 2`. After it returns, no non-terminal lease remains.
  - `test_writes_no_records` (N2): snapshot the state directory and the checkout before and after. The only differences are coordinator/lease bookkeeping; no history/verified/last-green/selection files and no new file in the checkout.
  - `test_works_without_ptest_toml` (N3): the checkout has no `.ptest.toml` and the run returns 0.
  - `test_outside_git_checkout_is_invalid`: a plain temp dir → `C.Problem` with code `invalid-config` (or exit 2 through the CLI).
  - `test_timeout_lowers_deadline`: `timeout_s=1` with a command blocked on a FIFO that is never written returns ptest's incomplete code (70) and prints the `execution-timeout` error. This is the one test that waits for a deadline; keep the deadline at 1 s.
  - `test_run_command_waiting_line_unchanged` (N1): the existing waiting-line tests pass untouched (run them in Step 4).

- [ ] **Step 2: Run to see them fail.** `PT tests/ng/test_exclusive_run.py`

- [ ] **Step 3: Implement** `wait_for_grant` (extracted), then `run_exclusive` from those pieces. Install SIGINT/SIGTERM/SIGHUP handlers through `_Signals` for the call (SIGHUP is new to `_Signals`; add it only for `exclusive`). A queued cancel returns `128 + signum`. Print nothing after the command ends unless ptest itself failed.

- [ ] **Step 4: Run to see them pass**, then the neighbours whose code moved: `PT tests/ng/test_exclusive_run.py`, `PT tests/ng/test_operations.py`, `PT tests/ng/test_load_contention.py`, `PT tests/ng/test_next_action_operations.py`.

- [ ] **Step 5: Commit** `exclusive: admit the whole machine, run through the guard, finalize`

### Task 4: End-to-end behavior through the real CLI

**Files:**
- Test: `tests/ng/test_exclusive_e2e.py` (subprocess `[sys.executable, "-m", "ptest", "--fixture-domain", str(domain.root), "exclusive", "--", …]` in a git checkout. `case.invoke` can't be used, because it inserts `--result-json` before the command word.)
- Modify: `src/ptest/exclusive.py` only if a test exposes a gap.

**Interfaces:** consumes the `ptest exclusive` CLI (Tasks 1–3).

- [ ] **Step 1: Write the tests**
  - `test_output_streams_byte_identical` (N4): the command writes 1 MiB to stdout and 64 KiB to stderr in interleaved chunks, then `exit 3`. The captured stdout and stderr equal the expected bytes, and the exit code is 3. A second case: the command writes `ready` to stdout and then blocks on a FIFO. The test reads `ready` from the pipe before writing the FIFO, which proves the output isn't buffered until exit.
  - `test_persea_check_pattern_setsid_child` (Review Focus 1): the command runs `setsid sh -c 'wait-on-fifo' & wait; exit 4`. While it's blocked, a second `ptest exclusive -- true` is started (so the queue is polled). `ptest status --json` shows the first lease, not UNCERTAIN. After the FIFO is written, the first exits 4 and the second exits 0.
  - `test_nested_invocation_refused`: `exclusive -- python -m ptest --fixture-domain D exclusive -- true` exits with the nested-invocation code at once, and its stderr names `nested`.
  - `test_hostile_argv_not_echoed` (A1, A2): argv `(";rm -rf ~", "$(touch marker)", "a\nb", "\x1b[31m", "x" * 10240)` goes to a script that writes its argv NUL-separated to a file. The file equals the argv byte for byte, `marker` does not exist, and none of the hostile strings appear in ptest's stderr, `ptest status --json`, `coordinator.sqlite3` bytes or any lease sidecar.
  - `test_status_during_and_after` (acceptance 6).

- [ ] **Step 2: Run** `PT tests/ng/test_exclusive_e2e.py`. Fix gaps in `exclusive.py` until green.

- [ ] **Step 3: Commit** `exclusive: end-to-end output, nesting, argv and status contracts`

### Task 5: Queue order, signals and lease recovery

**Files:**
- Test: `tests/ng/test_exclusive_queue.py` (same subprocess style as Task 4)
- Modify: `src/ptest/exclusive.py` only if a test exposes a gap.

- [ ] **Step 1: Write the tests**
  - `test_fifo_behind_exclusive` (acceptance 1, A5): exclusive A blocks on a FIFO. Start in order B = `ptest exclusive -- record B` and C = a `ptest` run of `case.project(domain)` in another checkout. Both print today's waiting line (`waiting for … slots (0 of 2 free)`). After A's FIFO is written, B is granted before C (compare the record file's order with C's start marker).
  - `test_exclusive_waits_for_running_test_run` (acceptance 2): a `ptest` run blocks first; `exclusive -- true` waits, then exits 0.
  - `test_sigint_while_queued_cancels` (acceptance 4): queued behind A, send SIGINT to B. B exits 130, its command never ran (no marker), and `status` has no row for B.
  - `test_sigterm_while_running_stops_group_and_frees`: B is running a command that blocks on a FIFO and has a child in its process group. Send SIGTERM to B's ptest. B exits 143, both processes are gone, and the next `exclusive -- true` is granted without `ptest release`.
  - `test_caller_sigkill_frees_machine_after_command_ends` (A3, Review Focus 2): SIGKILL B's ptest while its command blocks on a FIFO. Write the FIFO. The next `exclusive -- true` is granted with no `ptest release`, within a bounded wait.

- [ ] **Step 2: Run** `PT tests/ng/test_exclusive_queue.py`. Fix gaps until green.

- [ ] **Step 3: Commit** `exclusive: FIFO, signal and lease-recovery contracts`

### Task 6: Release 0.9.2 (orchestrator)

**Files:** `pyproject.toml` (version `0.9.2`), `uv.lock` (regenerated with `uv lock`), `docs/changelog.md` (new `## 0.9.2` at the top), `docs/specs/2026-12-15-ptest-0.9.2-exclusive-command.md` (Status → `released 0.9.2`).

- [ ] **Step 1:** Changelog entry, three to five bullets in the existing voice: what `ptest exclusive` does; that it records nothing; that `ptest:` lock names are now reserved; that exclusive leases tolerate session-leaving descendants while running.
- [ ] **Step 2:** Bump the version and run `uv lock`. Run `PT tests/ng/test_install.py` and any test that pins the version string (`grep -rln "0.9.1" tests/`).
- [ ] **Step 3: Full gate, once.** `env PTEST_STATE_DIR=… uv run --locked --extra test ./ptest --full`. Expected: passed. On a failure, fix it and rerun once; report a repeat.
- [ ] **Step 4:** Final whole-branch review (fresh reviewer) of `origin/main..cc/exclusive-command` against the spec.
- [ ] **Step 5: Land.** `git checkout main && git merge --ff-only cc/exclusive-command` (rebase on `origin/main` first if it moved, then rerun Step 3). Then `git tag -a v0.9.2 -m "ptest 0.9.2"` and `git push origin main v0.9.2`. Marco decided we merge and tag ourselves.
- [ ] **Step 6:** Draft a short note to Ingmar (what shipped, why, the spec path). Show it to Marco; send only on his yes.

## Part B: persea_ai (persea_ai worktree, after v0.9.2 is tagged)

### Task 7: `scripts/check` wrapper

**Files:**
- Create: `scripts/check` (bash, executable, `set -euo pipefail`, shellcheck-clean; `make check` lints it)
- Test: `ci/tests/test_check_script.py`

**Behavior (spec section 9):**
- It runs `"$here/dev" sh -c '<write own pid to "${TMPDIR:-/tmp}/persea-check-<token>.pid", then exec ptest exclusive -- make check "$@">' …`. `<token>` is a per-call random hex. The pid file lives in the container's `/tmp`, never in the repository or `ci/out/`.
- It traps INT, TERM and HUP. On a trap it delivers SIGTERM to the pid in its own pid file through `"$here/dev"`, waits for the child, removes the pid file, and exits 130 / 143 / 129.
- Without a signal it exits with the child's exit code and removes the pid file.

- [ ] **Step 1: Write the failing tests.** Each test copies `scripts/check` into `tmp_path/scripts/`. A fake `scripts/dev` there runs its arguments locally (`exec "$@"`), with `TMPDIR=tmp_path` and a fake `ptest` first on `PATH`. The fake `ptest` writes its argv and pid to files, signals readiness by creating a file, then blocks reading a FIFO. On SIGTERM it records `TERM` and exits 143.
  - `test_passes_make_args_and_exit_code`: `scripts/check ALL=1 JOBS=3`. The fake saw `exclusive -- make check ALL=1 JOBS=3`. The FIFO receives `exit 5`, and the wrapper exits 5. The pid file is gone afterwards.
  - `test_trapped_signal_terminates_own_process` (parametrized INT/TERM/HUP → 130/143/129): once the fake is ready, signal the wrapper. The fake records `TERM`, the wrapper exits with the mapped code, and the pid file is gone.
  - `test_only_own_process_is_stopped` (Review Focus 5): two wrappers run with separate fakes. Signal one. Only its fake records `TERM`, and the other exits normally after its FIFO is written.
  - Every test kills and reaps every process it started in a `finally`. Waits are bounded waits on files, never sleeps. Each test stays under 1 s.

- [ ] **Step 2: Run to see them fail.** `scripts/dev ptest ci/tests/test_check_script.py`

- [ ] **Step 3: Write `scripts/check`.** The header comment says what it is for and that `make check` itself stays ptest-free. Keep the in-container part a single `sh -c` with positional arguments (no string-built commands).

- [ ] **Step 4: Run to see them pass.** Same command.

- [ ] **Step 5: Commit** `feat(scripts): scripts/check runs make check under ptest's machine queue`

### Task 8: Gate hook text and instructions point to `scripts/check`

**Files:**
- Modify: `ci/src/persea_ci/pr_gate.py` (the five refusal texts at lines ~141–159: `scripts/dev make check` → `scripts/check`)
- Modify: `ci/tests/test_pr_gate.py` (lines ~73, 96, 97 follow the new text)
- Modify: `CLAUDE.md` (rule 1, rule 15, the "Pre-PR gate" row, the gotcha at ~191), `.claude/skills/ptest/SKILL.md` line 15, `Makefile` comment line 11

- [ ] **Step 1:** Update the `test_pr_gate.py` assertions to `scripts/check`. Run `scripts/dev ptest ci/tests/test_pr_gate.py` and watch it fail.
- [ ] **Step 2:** Change the refusal texts. Run the same file and watch it pass.
- [ ] **Step 3:** Instructions:
  - Rule 15 and the table row say: run the gate with `scripts/check` (same arguments as `make check`). It waits in ptest's machine queue so only one gate or test run holds the machine, and it stops its run if you stop it.
  - Rule 1 says the only other thing allowed to call pytest or vitest is `make check`, run through `scripts/check`.
  - The gotcha adds: `scripts/dev make check` still works but is unqueued, so never use it while other sessions may be testing; Cloud Build calls `persea-check` directly and never needs ptest.
  - The `Makefile` comment names `scripts/check`.
- [ ] **Step 4: Commit** `docs(agents): run the gate through scripts/check`

### Task 9: Upgrade the dev container to ptest v0.9.2 (orchestrator, needs Marco's go)

**Files:** `dev/Dockerfile` (`PTEST_VERSION=v0.9.2`), `docker-compose.yml` (the 0.7.1 `machine.toml` workaround, lines ~64–76), `docs/ptest-agent.md` and the ptest sections of `CLAUDE.md` / `.claude/skills/ptest/SKILL.md` (regenerated), `CLAUDE.md` gotcha from #659.

- [ ] **Step 1:** Ask Marco for a quiet moment. Rebuilding the shared `dev` container stops every worktree's tests. Before rebuilding, `scripts/dev ptest status` must show nothing active or queued.
- [ ] **Step 2:** Bump `PTEST_VERSION`, then `docker compose -p persea-dev build dev && docker compose -p persea-dev up -d dev`. Check `scripts/dev ptest --version` prints 0.9.2 and `scripts/dev ptest status` reads the existing state.
- [ ] **Step 3: The `machine.toml` workaround.** Try 0.9.2 on a fresh, empty state directory inside the container, leaving the shared one alone: `scripts/dev sh -c 'install -d -m 700 /tmp/ptest-fresh && PTEST_STATE_DIR=/tmp/ptest-fresh ptest status; rm -rf /tmp/ptest-fresh'`. If it creates its limits without the 0.7.1 `TypeError`, remove the compose workaround and its comment. Otherwise keep it and change the comment from "0.7.1" to "0.9.2".
- [ ] **Step 4: Regenerate the guidance.** Run `scripts/dev ptest rules`, then review the preview, then `scripts/dev ptest rules --apply`. Check that the hand-edited `.claude/skills/ptest/SKILL.md` keeps its #659 lines; restore them if `--apply` touched them.
- [ ] **Step 5: Reword the #659 override** in `CLAUDE.md` (Gotchas, "This file overrides `docs/ptest-agent.md`…"). It must quote the 0.9.2 guide's actual lines, not 0.7.1's. Read the new `docs/ptest-agent.md` for its spec-end `--full` rule and the `next:` action that suggests a full gate. The rule stays: finish on a green bare `ptest`, never `ptest --full` before the gate, with the `libs/` exception.
- [ ] **Step 6:** Smoke checks: `scripts/dev ptest ci/tests/test_check_script.py` passes. Start `scripts/check`, stop it with Ctrl-C after its first output line, and confirm it exits 130 and `scripts/dev ptest status` is empty right after.
- [ ] **Step 7: Commit** `chore(dev): ptest v0.9.2 in the dev container, regenerated agent guide`

### Task 10: STATE.md, gate, PR, merge (orchestrator)

- [ ] **Step 1:** Add a `STATE.md` Recent entry (title + at most three bullets): `scripts/check`, the ptest v0.9.2 container upgrade, and that `make check`/CI are unchanged. Commit.
- [ ] **Step 2:** Push the branch and open a draft PR into `dev` (`gh pr create --draft --base dev`). Body: why, what changes, the ptest release link, and the remaining gap (direct `scripts/dev make check` is unqueued). End with the Claude Code attribution line.
- [ ] **Step 3:** Ask Marco to agree to merge. Only then run `scripts/check` on the committed head and wait for PASS. This is the first real use of the wrapper: confirm the waiting line appears when another session is testing.
- [ ] **Step 4:** `gh pr ready`, then `gh pr merge --merge`. Remove the worktree and the local branch. Update the memory note `subagent-tests-focused-only` to name `scripts/check`.
