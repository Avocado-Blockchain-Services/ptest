# Optimizing a test suite

Read this only inside a `ptest optimize` session. By design only the user runs `ptest optimize --start`:
a session can take all night. If `ptest: slow tests: ...` advice shows up, tell the user and stop. Never start a
session yourself. In a session, follow the `ptest: next:` line each command prints, and nothing else.

Aim: the same covered lines in less time. ptest measures, checks and reports; you edit the tests.
ptest never edits or deletes a test, and a person reviews everything at the end.

## The loop

1. `ptest optimize` prints the status and the next step. Run the command its `next:` line shows.
2. Phase before: ptest measures the suite with `ptest --full --cov`. Follow the line; make no change yet.
3. Phase prune: read `worklist.md` (named in the status), archive clear duplicates by cluster, commit
   each cluster with a message that names it. Then `ptest optimize --done prune`.
4. Phase speed: take the targets in the order given and speed each up. Commit each. Then
   `ptest optimize --done speed`.
5. Phase after: ptest measures again with `ptest --full --cov` and compares covered lines. Lost lines
   are listed. Restore the named tests and `git revert` the speed commits the status names for lines no
   archived test explains (see Restore), then run the command shown.
6. Finished: review `tests_archive/ARCHIVE.md` with the user. `ptest optimize --abort` ends a session
   early; the archive and your commits stay.

Never run `ptest --full` outside these lines during a session. Never change the test command, its
arguments, coverage settings and config files in a session (no new test dependency either):
ptest compares before and after, and a changed yardstick makes them not comparable.

## Prune

Archive a test only when it is clearly redundant; when unsure, keep the test. Archive only in phase
prune; after `--done prune` nothing more may be archived.

- Reasons are closed: `duplicate-of <test id>`, `covers-nothing-unique`, `tests-removed-code`.
- `duplicate-of`: another test runs the same code paths with the same checks. Name that test as the
  covering test; it must stay in the suite.
- `covers-nothing-unique`: every line it covers is covered by a named test that stays.
- `tests-removed-code`: the code the test checked no longer exists.
- Never archive a test that failed in this session. Never archive to get a failure out of the way.
- Never archive `conftest.py` (pytest example), fixtures or helpers. Archive tests only.
- Move with `git mv tests/a/test_x.py tests_archive/tests/a/test_x.py` (pytest example); the path under
  `tests_archive/` repeats the original path. Add one row per archived test (a file row archives
  every test in it).
- To archive one test of a file that stays, cut the function out and paste it, with the imports it needs,
  into the file at the same path under `tests_archive/`; its row names the function id (pytest example;
  vitest rows are whole files, see `## vitest`).
- Parameter variants are not rows: ids carry no `[...]` part (pytest example).
- Keep `tests_archive/ARCHIVE.md` in the exact shape of the template below. ptest refuses a row with no
  archived file, an archived test with no row, and a covering test that is not in the suite.
- Archived tests are invisible to ptest: they are never run, selected or indexed.

## Speed up

Edit test files only. A change to measured source code makes before and after not comparable, so a test
that needs a source hook to get faster is left slow with that reason.

Take the speed targets in the order given. For each target make one attempt: remove needless setup, share
expensive read-only setup once per run or worker, replace sleeps and live waits with fakes, narrow what the
test builds. Keep the assertions; never weaken a check to gain time.

- One attempt per target. Faster means under 80% of its baseline time. If one rewrite does not get
  there, revert it and leave the test slow.
- Record it under `## Left slow` as `- <test id> left-slow: <reason>`. Do not try again.
- Run the single test through ptest to check it still passes (pytest example: `ptest <file>::<test>`;
  for vitest pass the file).
- A target that is faster, archived with a row, or listed as left slow counts as handled.

## ARCHIVE.md template

Create `tests_archive/ARCHIVE.md` in this shape. Rows and the `## Left slow` items are examples.
The ids below are pytest examples; vitest rows are whole files (see `## vitest`).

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

The table has exactly the five columns shown, one row per line, and no `|` inside a cell. Time is the
test's measured seconds from `worklist.md`. `covering test` is required for `duplicate-of` and
`covers-nothing-unique`, and for `duplicate-of` it equals the test id in the reason. `## Left slow` is
optional. Zero rows is valid.

## Restore

When the comparison names lost lines, ptest lists the archived tests that cover them.

1. `git mv` each listed test back to its original path and drop its row from `ARCHIVE.md`.
2. Lost lines that no archived test explains are often race or retry branches that one run missed. The
   next after run adds its covered lines, so do not revert on first sight: rerun. If the status names them
   again, `git revert` the speed commit (from the listed speed commits) that lost them before the last run.
3. Commit, then run the command the `next:` line shows. Rounds are bounded: after the last allowed
   after-run ptest ends the session and reports; do not loop beyond it. Lost lines that remain then are
   not yours to hide; report them to the user.

## Review

At the end ptest says to review `tests_archive/ARCHIVE.md`. Give the user the row list, the
`## Left slow` items and the before and after times. The user approves by deleting `tests_archive/` in one
commit, or rejects a row by `git mv` of that test back. Do not delete the archive yourself.

## jest

As vitest: rows are whole files, moved with their `__snapshots__/…snap`. The user's `--start` needs
`"<rootDir>/tests_archive/"` in `testPathIgnorePatterns` in the jest config. Reasons: `duplicate-of <file>`
or `tests-removed-code`. Run a target's file through ptest **before** editing it (the reference), then
after. A test's time includes its `beforeEach`/`afterEach`. Speed-ups: fake timers
(`jest.useFakeTimers`) instead of real waits; build read-only setup once in `beforeAll`;
`/** @jest-environment node */` in a file that needs no DOM; `jest.mock` a heavy module the test does
not exercise; render the smallest tree. Edit test files only. Never raise a timeout to pass.

## vitest

Rows are whole files: `git mv src/a/x.test.tsx tests_archive/src/a/x.test.tsx`, and move
its `__snapshots__/x.test.tsx.snap` the same way. Reasons: `duplicate-of <file>` or
`tests-removed-code`. There are no same-code groups: read before you archive; when unsure, keep the file.
Run a target's file through ptest **before** editing it (the reference), then after. Speed-ups:
fake timers instead of real waits and sleeps; build expensive read-only setup once (`beforeAll`,
module scope) instead of per test; render the smallest tree that shows the behaviour; mock the network
at the boundary, never call a real one; drop needless `waitFor` timeouts. Edit test files only: a
shared setup file or helper that coverage measures is source. Never raise a timeout to pass.
