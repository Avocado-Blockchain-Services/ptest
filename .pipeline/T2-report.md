# T2 report (remote_pack)
Branch feature/remote-fake-queue-T2, worktree ptest-T2. Files: src/ptest/remote_pack.py, tests/ng/test_remote_pack.py.
Verification: `ptest --base feature/remote-fake-queue` -> 105 passed, next: continue (exit 0). RED seen first (ImportError). Mutation checks: removing exclusions / null-birth rule fails 9 tests.
Integration note: Listing carries one extra field `git_root: Path | None = field(default=None, compare=False)` (not in frozen interface; needed to open `../x` root inputs and Git-root-relative members for monorepo children). Constructing Listing(root, files, entries) still works (standalone case).
Other notes: unsafe Git path detected by _Unavailable message "unsafe Git path" (source._path has no code). ChangedDuringRun is not a C.Problem. Packing writes tar via a plain fd (0600) in the run dir; run dir holds owner.json + source.tar.
Not verified: no ptest --full (forbidden). Deferred: none.

## Fix pass 2: changes during packing now raise ChangedDuringRun

- `_add_regular`: bare `OSError` with errno None (tarfile "unexpected end of data") -> `ChangedDuringRun`; also fstat after `addfile` and compare to `entry.stamp`.
- `_add_symlink`: new `_lstat_changed` maps `C.Problem` from `_lstat` to `ChangedDuringRun` (both lstat calls).
- Tests added: `test_truncated_while_reading_raises_changed_during_run`, `test_symlink_parent_swapped_raises_changed_during_run`. Both fail without the src change (2 failed, 61 passed), pass with it.
- `ptest --base feature/remote-fake-queue`: 109 passed; `ptest: next: continue`.
