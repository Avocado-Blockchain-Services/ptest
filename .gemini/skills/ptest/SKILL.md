---
name: ptest
description: Run repository tests through ptest whenever you run, add, change, or verify tests or code; pytest, vitest, jest, and npm test intents go through ptest from the repository root.
---

# ptest skill

After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.
| Command | Runs |
|---|---|
| `ptest` | changed tests, whole repo |
| `ptest <folder>` | changed tests under that folder |
| `ptest <file>` | that file, always |
| `ptest --full <folder>` | all tests under that folder |
| `ptest --full` | integrated gate, once at the end of the spec or chain before a local merge, by the orchestrator |
| `ptest --full --cov` | once more before pushing to origin |
Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, jest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun the same `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.
Read ptest's whole output: never pipe it through grep, tail or head. Never edit, stash, check out or reset files in the checkout while a run is going.
Until `ptest: next:` prints, the run is not over: wait, then do what that line says.
Read `docs/ptest-agent.md` (relative to the repository root) for what each `ptest: next:` action means.
