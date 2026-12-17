"""The ``ptest optimize`` command (0.10.0, spec O1-O11).

Glue between the CLI and the pure parts: it resolves the project, gathers
facts (session files, five read-only git commands, the archive, the strictly
read-only history and selection readers), calls the pure decisions of
``optimize`` and prints the result. It takes no worker slot, no lease and no
ledger, never writes a project file and writes state only below
``<checkout>/optimize/``. ``run`` never raises.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

from . import archive, config as config_api, files, history, monorepo
from . import contracts as C
from . import next_action, optimize, optimize_coverage as cov
from . import optimize_facts as F
from . import optimize_session as S
from . import optimize_worklist, platform, render, selection_store

K = C.NextActionKind
_GIT_TIMEOUT_S = 10
_HEX = re.compile(r"[0-9a-f]{7,64}")
_SOURCE_MAX_BYTES = 4 * 1024 * 1024
_COVERS_NOTHING_UNIQUE_REASON = "covers-nothing-unique"
_NO_DEPS_REASON = "row reason needs dependency data"


@dataclass(frozen=True, slots=True)
class _Project:
    config: C.Config
    root: Path
    child: str | None
    domain: C.DomainPaths
    checkout: C.CheckoutIdentity
    run_seconds: tuple[float | None, ...]


class _Stop(Exception):
    """Carries a finished ``Outcome`` out of a helper."""

    def __init__(self, outcome: optimize.Outcome) -> None:
        super().__init__("outcome")
        self.outcome = outcome


# ------------------------------------------------------------------- output

def _emit(outcome: optimize.Outcome) -> int:
    try:
        for line in outcome.lines:
            sys.stderr.write(line + "\n")
        sys.stderr.write(next_action.render_line(
            outcome.next, color=sys.stderr.isatty()) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    return outcome.exit_code


def run(parsed, cwd: Path) -> int:
    """The whole command. Prints the status lines and the one ``next:`` line."""
    try:
        outcome = _run(parsed, Path(cwd))
    except _Stop as stop:
        outcome = stop.outcome
    except S.SessionError as error:
        action = parsed.optimize_action is not None
        outcome = (optimize.damaged(file=error.file or "session", action=action)
                   if error.kind == "damaged" else optimize.busy(action=action))
    except Exception:
        outcome = optimize.Outcome(
            lines=(optimize.PREFIX + "status unavailable",),
            next=next_action.UNAVAILABLE, exit_code=2)
    return _emit(outcome)


# --------------------------------------------------------------------- git

def _git(root: Path, *argv: str) -> bytes | None:
    """One read-only git command (design D19); None on any failure."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") or key in {"GIT_CONFIG_GLOBAL",
                                                    "GIT_CONFIG_SYSTEM",
                                                    "GIT_CONFIG_NOSYSTEM"}}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), *argv],
            stdin=subprocess.DEVNULL, capture_output=True,
            timeout=_GIT_TIMEOUT_S, env=env, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return done.stdout if done.returncode == 0 else None


def head_commit(root: Path) -> str | None:
    raw = _git(root, "rev-parse", "HEAD")
    text = None if raw is None else raw.decode("ascii", "replace").strip()
    return text if text and _HEX.fullmatch(text) else None


def tracked_dirty(root: Path) -> bool:
    """True when tracked files differ from HEAD; git trouble counts as dirty."""
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no",
               "--", ".")
    return raw is None or bool(raw)


def _commits_since(root: Path, base: str | None) -> tuple[str, ...]:
    if base is None or not _HEX.fullmatch(base):
        return ()
    raw = _git(root, "log", "--format=%h%x09%s", "-n", "200", f"{base}..HEAD")
    if raw is None:
        return ()
    return tuple(line.replace("\t", " ") for line in
                 raw.decode("utf-8", "replace").splitlines() if line)


def _speed_commits(root: Path, base: str | None) -> tuple[str, ...]:
    """Session commits that leave the archive alone: the speed rewrites.

    A prune commit always touches ``tests_archive/`` (the archived file or its
    row), and archiving after ``--done prune`` is refused, so dropping those
    leaves the commits an unexplained lost line can come from.
    """
    every = _commits_since(root, base)
    if not every:
        return ()
    raw = _git(root, "log", "--format=%h", "-n", "200", f"{base}..HEAD",
               "--", archive.ARCHIVE_DIR)
    if raw is None:
        return every
    pruned = {line.strip() for line in raw.decode("utf-8", "replace").splitlines()
              if line.strip()}
    return tuple(item for item in every if item.split(" ", 1)[0] not in pruned)


def _changed_between(root: Path, base: str, head: str) -> frozenset[str] | None:
    # --no-renames: a measured file renamed in a speed commit must show its old
    # path too, or the O9.5 check misses it and reports every line as lost.
    raw = _git(root, "diff", "--relative", "--no-renames", "--name-only", "-z",
               base, head)
    if raw is None:
        return None
    return frozenset(item.decode("utf-8", "replace")
                     for item in raw.split(b"\0") if item)


# ----------------------------------------------------------------- project

def _problem_outcome(problem: C.Problem) -> optimize.Outcome:
    reason = render.terminal_text(problem.code)
    action = K.TELL_USER if problem.code == "config-uncommitted" else K.FIX_COMMAND
    return optimize.Outcome(
        lines=(optimize.PREFIX + render.terminal_text(problem),),
        next=C.NextAction(action=action, command=None, reason=reason[:79]),
        exit_code=2)


def _resolve(parsed, cwd: Path) -> _Project:
    resolution = config_api.resolve_config(cwd)
    domain = platform.domain_paths(parsed.fixture_domain)
    child_name = parsed.optimize_child
    run_seconds: tuple[float | None, ...] = ()
    if resolution.monorepo is not None:
        children = monorepo.preflight_children(resolution.root, resolution.monorepo)
        if child_name is None:
            raise _Stop(optimize.refuse(
                "needs-child", detail=" ".join(c.declaration for c in children)))
        match = next((c for c in children if c.declaration == child_name), None)
        if match is None:
            raise _Stop(optimize.refuse("unknown-child"))
        if not C.NEXT_OPTIMIZE_CHILD_PATTERN.fullmatch(match.declaration):
            raise _Stop(optimize.refuse("child-name"))
        config = match.config
        run_seconds = tuple(_last_full_seconds(domain, c.config) for c in children)
    else:
        if resolution.problem is not None:
            if resolution.problem.code == "initialization-required":
                raise _Stop(optimize.refuse("not-initialized"))
            raise _Stop(_problem_outcome(resolution.problem))
        config = resolution.config
        if config is None:
            raise _Stop(optimize.refuse("not-initialized"))
        if F.facts_for(config.runner.kind) is None:
            raise _Stop(optimize.refuse(
                "not-pytest", detail=config.runner.kind.value))
        if child_name is not None:
            raise _Stop(optimize.refuse("child-not-allowed"))
        child_name = None
        run_seconds = (_last_full_seconds(domain, config),)
    if F.facts_for(config.runner.kind) is None:
        raise _Stop(optimize.refuse(
            "not-pytest", detail=config.runner.kind.value))
    checkout = _checkout(config)
    return _Project(config=config, root=Path(checkout.root), child=child_name,
                    domain=domain, checkout=checkout, run_seconds=run_seconds)


def _checkout(config: C.Config) -> C.CheckoutIdentity:
    from . import operations
    return operations._checkout(config)


def _facts(project: _Project) -> F.RunnerFacts:
    """The runner facts of this project; None is refused in ``_resolve``."""
    facts = F.facts_for(project.config.runner.kind)
    if facts is None:  # pragma: no cover - refused before any use
        raise _Stop(optimize.refuse(
            "not-pytest", detail=project.config.runner.kind.value))
    return facts


def _last_full_seconds(domain: C.DomainPaths, config: C.Config) -> float | None:
    try:
        return history.read_last_full_run_seconds(domain, _checkout(config))
    except Exception:
        return None


def _full_run_seconds(project: _Project) -> float | None:
    """The estimate ``F``: one child, or the sum of every child at a root."""
    values = project.run_seconds
    if not values or any(v is None for v in values):
        return None
    return math.fsum(v for v in values if v is not None)


# ------------------------------------------------------------------- state

def _directory(project: _Project, *, create: bool) -> Path | None:
    return S.directory(project.domain, project.checkout, create=create)


def _run(parsed, cwd: Path) -> optimize.Outcome:
    error = parsed.optimize_error
    action = parsed.optimize_action
    if error is not None and error != "path-collision":
        return optimize.refuse(error)
    project = _resolve(parsed, cwd)
    directory = _directory(project, create=False)
    session = None
    if directory is not None:
        try:
            session = S.load(directory)
        except S.SessionError as problem:
            if action == "abort":
                return _abort(project, directory, None)
            raise problem
    if error == "path-collision" and session is None:
        return optimize.refuse("path-collision")
    if session is not None and session.runner != project.config.runner.kind.value:
        return optimize.runner_mismatch(
            stored=session.runner, current=project.config.runner.kind.value,
            action=action is not None)
    if session is None:
        return _no_session(parsed, project, directory)
    if action == "start":
        return optimize.refuse("session-active", detail=session.phase)
    if action == "abort":
        return _abort(project, directory, session)
    return _with_session(parsed, project, directory, session)


# -------------------------------------------------------------- no session

def _no_session(parsed, project: _Project, directory: Path | None) -> optimize.Outcome:
    action = parsed.optimize_action
    if action is None:
        return optimize.no_session(full_run_s=_full_run_seconds(project),
                                   child=project.child)
    if action == "abort":
        return optimize.no_session_abort()
    if action in ("done-prune", "done-speed"):
        return optimize.refuse("no-session")
    return _start(parsed, project)


def _start(parsed, project: _Project) -> optimize.Outcome:
    facts = _facts(project)
    root = project.root
    if archive.archive_exists(root):
        return optimize.refuse("archive-exists")
    refusal = facts.start_refusal(project.config, root)
    if refusal is not None:
        return optimize.refuse(refusal)
    budget = (parsed.optimize_budget_h if parsed.optimize_budget_h is not None
              else S.DEFAULT_BUDGET_H)
    directory = _directory(project, create=True)
    S.sweep_raw_reports(directory)
    S.create(directory, now=time.time(), budget_h=budget,
             yardstick=facts.yardstick(project.config, root), child=project.child,
             runner=project.config.runner.kind.value,
             deps=facts.capabilities.deps)
    session = S.load(directory)
    outcome = _before_status(project, directory, session)
    if facts.start_notes:
        notes = tuple(optimize.PREFIX + note for note in facts.start_notes)
        outcome = replace(outcome, lines=outcome.lines + notes)
    return outcome


# -------------------------------------------------------------- with session

def _with_session(parsed, project: _Project, directory: Path,
                  session: S.Session) -> optimize.Outcome:
    action = parsed.optimize_action
    phase = session.phase
    if action in ("done-prune", "done-speed"):
        wanted = action.split("-", 1)[1]
        if phase != wanted:
            return optimize.refuse("wrong-phase", detail=f"{wanted} {phase}")
        return (_done_prune if wanted == "prune" else _done_speed)(
            project, directory, session)
    if phase == "before":
        return _before_status(project, directory, session)
    if phase == "prune":
        return _prune_status(project, directory, session)
    if phase == "speed":
        return _speed_status(project, directory, session)
    if phase == "after":
        return _after_status(project, directory, session)
    raise S.SessionError("damaged", "session.json")


# ------------------------------------------------------------------- before

def _lines_file(directory: Path, name: str):
    raw = S.read_file(directory, name)
    if raw is None:
        return None
    try:
        return cov.decode_lines(raw)
    except cov.CoverageDataError:
        raise S.SessionError("damaged", name) from None


def advance_before(domain: C.DomainPaths, config: C.Config, directory: Path,
                   session: S.Session, *, now: float) -> S.Session:
    """The before -> prune step. Idempotent: a kill before ``save`` repeats it.

    Needs ``before.lines.json`` at the commit the baseline was published at,
    which must be ``HEAD``. Returns the session unchanged otherwise.
    """
    with S.locked(directory):
        current = S.load(directory)
        if current is None or current.phase != "before":
            return current if current is not None else session
        facts = F.facts_for(config.runner.kind)
        if facts is None:  # pragma: no cover - refused before any use
            return current
        stored = _lines_file(directory, "before.lines.json")
        if stored is None:
            return current
        _lines, commit = stored
        times = facts.read_times(domain, _checkout(config), directory, "before")
        if times is None:
            return current
        checkout = _checkout(config)
        root = Path(checkout.root)
        if commit != times.commit or commit != head_commit(root):
            return current
        if (not facts.capabilities.scoped_reference
                and history.read_baseline_head(domain, checkout) != commit):
            # Pytest times are the published baseline itself; a vitest
            # session carries its own times files and has no baseline.
            return current
        deps = facts.read_deps(domain, config)
        worklist = optimize_worklist.build(
            times.tests, deps, files=times.files,
            deps_capable=facts.capabilities.deps)
        text = optimize_worklist.render_markdown(worklist).encode("utf-8")
        S.write_file(directory, "worklist.md", text)
        targets = tuple(S.Target(t.test_id, t.file, t.total_s)
                        for t in worklist.targets[:C.OPTIMIZE_TARGET_CAP])
        moved = replace(
            S.advance(current, "prune", now=now), before_commit=commit,
            before_serial_s=worklist.serial_s,
            before_reducible_s=worklist.reducible_s,
            before_tests=worklist.tests, targets=targets, problem=None)
        S.save(directory, moved)
        return moved


def _before_status(project: _Project, directory: Path,
                   session: S.Session) -> optimize.Outcome:
    if tracked_dirty(project.root):
        return optimize.before(child=session.child, dirty=True,
                               red_runs=session.before_red_runs,
                               problem=session.problem)
    moved = advance_before(project.domain, project.config, directory, session,
                           now=time.time())
    if moved.phase == "prune":
        return _prune_status(project, directory, moved)
    return optimize.before(child=session.child, dirty=False,
                           red_runs=moved.before_red_runs, problem=moved.problem)


# -------------------------------------------------------------------- prune

def _worklist_groups(directory: Path) -> int:
    raw = S.read_file(directory, "worklist.md")
    if raw is None:
        return 0
    return sum(1 for line in raw.decode("utf-8", "replace").splitlines()
               if line.startswith("### Group "))


def _prune_status(project: _Project, directory: Path,
                  session: S.Session) -> optimize.Outcome:
    facts = _facts(project)
    left = S.seconds_left(session, now=time.time())
    scope_files: int | None = None
    if facts.scope_caveat:
        before = _lines_file(directory, "before.lines.json")
        if before is not None:
            scope_files = len(before[0])
    return optimize.prune(
        child=session.child, seconds_left=0.0 if left is None else left,
        worklist_path=str(directory / "worklist.md"),
        groups=_worklist_groups(directory), targets=len(session.targets),
        scope_files=scope_files)


def _archive_violations(project: _Project, directory: Path) -> tuple[
        archive.Archive | None, tuple[str, ...]]:
    facts = _facts(project)
    try:
        loaded = archive.load(project.root, rules=facts.ids)
    except archive.ArchiveError as problem:
        where = f"line {problem.line}: " if problem.line else ""
        return None, (f"ARCHIVE.md: {where}{problem.message}",)
    violations = archive.check(project.root, loaded, failed=S.read_failed(directory),
                               rules=facts.ids)
    if not facts.capabilities.deps and loaded is not None and any(
            row.reason == _COVERS_NOTHING_UNIQUE_REASON for row in loaded.rows):
        # Without dependency data nothing can show covers-nothing-unique (R8.3).
        violations = tuple(sorted((*violations, _NO_DEPS_REASON)))
    return loaded, violations


def _archived_deps(project: _Project, loaded: archive.Archive | None
                   ) -> dict[str, cov.ArchivedDeps | None]:
    facts = _facts(project)
    if loaded is None:
        return {}
    ids = archive.archived_ids(project.root, loaded, rules=facts.ids)
    if not facts.capabilities.deps:
        # Without dependency data every archived file is recorded with no
        # data; the after check cannot attribute a lost line to one (R8.4).
        return {row_id: None for row_id in ids}
    deps = selection_store.read_test_dependencies(
        project.domain, project.config.project_id)
    out: dict[str, cov.ArchivedDeps | None] = {}
    for row_id in ids:
        found = [item for node, item in (deps or {}).items()
                 if facts.ids.claims(row_id, facts.ids.function_id(node))]
        if not found:
            out[row_id] = None
            continue
        out[row_id] = cov.ArchivedDeps(
            functions=frozenset().union(*(i.functions for i in found)),
            modules=frozenset().union(*(i.modules for i in found)),
            data=frozenset().union(*(i.data for i in found)),
            opaque=any(i.opaque for i in found))
    return out


def _refused(session: S.Session, phase: str, violations) -> optimize.Outcome:
    return optimize.check_failed(child=session.child, phase=phase,
                                 violations=tuple(violations))


def _done_prune(project: _Project, directory: Path,
                session: S.Session) -> optimize.Outcome:
    if tracked_dirty(project.root):
        return _refused(session, "prune", ())
    loaded, violations = _archive_violations(project, directory)
    if violations:
        return _refused(session, "prune", violations)
    with S.locked(directory):
        session = S.load(directory) or session
        if session.phase != "prune":
            return _speed_status(project, directory, session)
        S.write_file(directory, "archived-deps.json",
                     cov.encode_archived_deps(_archived_deps(project, loaded)))
        moved = S.advance(session, "speed", now=time.time())
        S.save(directory, moved)
    return _speed_status(project, directory, moved)


# -------------------------------------------------------------------- speed

def _vitest_display_id(test_id: str) -> str:
    """A file target shows ``<file> (file overhead)`` in the speed table (R11.4)."""
    if " > " in test_id:
        return test_id
    return f"{test_id} (file overhead)"


def _target_rows(project: _Project, directory: Path, session: S.Session):
    facts = _facts(project)
    try:
        loaded = archive.load(project.root, rules=facts.ids)
    except archive.ArchiveError:
        loaded = None
    if facts.capabilities.scoped_reference:
        return _reference_rows(project, directory, session, loaded, facts)
    timings = S.read_timings(directory)
    measured = S.read_measured(directory)
    rows = []
    for target in session.targets:
        archived = loaded is not None and archive.covers(
            loaded, target.test_id, rules=facts.ids)
        left_slow = loaded is not None and archive.is_left_slow(
            loaded, target.test_id, rules=facts.ids)
        present = os.path.lexists(project.root / target.file)
        now_s = timings.get(target.test_id)
        if S.measured_is_stale(measured, target.test_id, project.root / target.file):
            now_s = None    # measured on bytes the file no longer has (0.12.2)
        rows.append(optimize.TargetRow(
            target.test_id, target.baseline_s, now_s,
            optimize.target_state(target.baseline_s, now_s, left_slow=left_slow,
                                  archived=archived, present=present)))
    return rows


def _reference_rows(project: _Project, directory: Path, session: S.Session,
                    loaded: archive.Archive | None, facts: F.RunnerFacts):
    """Speed rows from the scoped reference times (spec R11)."""
    references = S.read_references(directory)
    measured = S.read_measured(directory)
    rows = []
    for target in session.targets:
        archived = loaded is not None and archive.covers(
            loaded, target.test_id, rules=facts.ids)
        left_slow = loaded is not None and archive.is_left_slow(
            loaded, target.test_id, rules=facts.ids)
        present = os.path.lexists(project.root / target.file)
        reference = references.get(target.test_id)
        # The latest time was measured on bytes the file no longer has (a
        # reverted speed commit, an unmeasured edit): not proof (0.12.2).
        stale = reference is not None and S.measured_is_stale(
            measured, target.test_id, project.root / target.file)
        if archived:
            state = "archived"
        elif left_slow:
            state = "left-slow"
        elif not present:
            state = "gone"
        elif reference is None:
            state = "needs reference"
        elif stale:
            state = "open"
        elif reference.now_s < optimize.FASTER_SHARE * reference.reference_s:
            state = "faster"
        else:
            state = "open"
        rows.append(optimize.TargetRow(
            _vitest_display_id(target.test_id), target.baseline_s,
            None if reference is None or stale else reference.now_s, state,
            reference_s=None if reference is None else reference.reference_s))
    return rows


def _speed_status(project: _Project, directory: Path,
                  session: S.Session) -> optimize.Outcome:
    facts = _facts(project)
    try:
        archive.load(project.root, rules=facts.ids)
    except archive.ArchiveError as problem:
        # A damaged ARCHIVE.md hides every left-slow mark; say so instead of
        # showing all targets open (an agent would loop to the deadline).
        where = f"line {problem.line}: " if problem.line else ""
        return optimize.archive_damaged(
            child=session.child, problem=f"ARCHIVE.md: {where}{problem.message}")
    left = S.seconds_left(session, now=time.time())
    return optimize.speed(
        child=session.child, seconds_left=0.0 if left is None else left,
        rows=_target_rows(project, directory, session),
        worklist_path=str(directory / "worklist.md"),
        scoped_reference=facts.capabilities.scoped_reference)


def _archived_after_prune(directory: Path, loaded: archive.Archive | None,
                          project: _Project) -> tuple[str, ...]:
    if loaded is None:
        return ()
    raw = S.read_file(directory, "archived-deps.json")
    try:
        known = set(cov.decode_archived_deps(raw)) if raw is not None else set()
    except cov.CoverageDataError:
        raise S.SessionError("damaged", "archived-deps.json") from None
    facts = _facts(project)
    return tuple(f"archived after --done prune: {item}"
                 for item in archive.archived_ids(project.root, loaded,
                                                 rules=facts.ids)
                 if item not in known)


def _done_speed(project: _Project, directory: Path,
                session: S.Session) -> optimize.Outcome:
    if tracked_dirty(project.root):
        return _refused(session, "speed", ())
    loaded, violations = _archive_violations(project, directory)
    violations = violations or _archived_after_prune(directory, loaded, project)
    if violations:
        return _refused(session, "speed", violations)
    head = head_commit(project.root)
    if head is not None and head == session.before_commit:
        return _finish(project, directory, session, "nothing-changed", ())
    with S.locked(directory):
        session = S.load(directory) or session
        if session.phase != "speed":
            return _after_status(project, directory, session)
        moved = S.advance(session, "after", now=time.time())
        S.save(directory, moved)
    return _after_status(project, directory, moved)


# -------------------------------------------------------------------- after

def _read_source(root: Path, rel: str) -> str | None:
    try:
        raw = files.read_regular(root, rel, _SOURCE_MAX_BYTES + 1)
    except (OSError, C.Problem, ValueError):
        return None
    if len(raw) > _SOURCE_MAX_BYTES:
        return None
    return raw.decode("utf-8", "replace")


def _not_comparable(project: _Project, session: S.Session,
                    before_lines) -> tuple[str, ...]:
    facts = _facts(project)
    changed = list(S.yardstick_changes(
        session.yardstick, facts.yardstick(project.config, project.root)))
    head = head_commit(project.root)
    if session.before_commit and head and before_lines is not None:
        names = _changed_between(project.root, session.before_commit, head)
        if names is None:
            changed.append("git diff unavailable")
        else:
            changed += sorted(names & set(before_lines))
    return tuple(changed)


def _after_status(project: _Project, directory: Path,
                  session: S.Session) -> optimize.Outcome:
    child = session.child
    if tracked_dirty(project.root):
        return optimize.after(child=child, dirty=True, runs=session.after_runs,
                              reused=session.after_reused, problem=session.problem)
    before = _lines_file(directory, "before.lines.json")
    before_lines = None if before is None else before[0]
    changed = _not_comparable(project, session, before_lines)
    if changed:
        return optimize.not_comparable(child=child, changed=changed)
    if session.problem:
        return optimize.after(child=child, dirty=False, runs=session.after_runs,
                              reused=session.after_reused, problem=session.problem)
    head = head_commit(project.root)
    stored = _lines_file(directory, "after.lines.json")
    measured = stored is not None and head is not None and stored[1] == head
    if not measured:
        if session.after_runs >= S.AFTER_RUNS_MAX:
            return _finish(project, directory, session, "after-runs-exhausted", ())
        return optimize.after(child=child, dirty=False, runs=session.after_runs,
                              reused=session.after_reused, problem=None)
    lost = cov.lost_lines(before_lines or {}, stored[0])
    if not lost:
        return _finish(project, directory, session, "clean", ())
    return _lost(project, directory, session, lost, head)


def _lost(project: _Project, directory: Path, session: S.Session, lost,
          head: str) -> optimize.Outcome:
    facts = _facts(project)
    try:
        loaded = archive.load(project.root, rules=facts.ids)
    except archive.ArchiveError:
        loaded = None
    if not facts.capabilities.deps:
        return _lost_without_deps(project, directory, session, lost, head,
                                  loaded, facts)
    raw = S.read_file(directory, "archived-deps.json")
    try:
        archived = cov.decode_archived_deps(raw) if raw is not None else {}
    except cov.CoverageDataError:
        raise S.SessionError("damaged", "archived-deps.json") from None
    scopes = {}
    for rel in lost:
        text = _read_source(project.root, rel)
        scopes[rel] = None if text is None else cov.scope_index(text)
    explained = cov.explain_lost(lost, archived, scopes)
    still = tuple(item for item in explained.restore
                  if loaded is not None and archive.covers(
                      loaded, item, rules=facts.ids))
    unexplained = cov.format_ranges(explained.unexplained)
    if not still and not unexplained:
        unexplained = cov.format_ranges(lost)  # never answer "measure" for lost lines
    first = session.restore_round == 0
    if session.after_runs >= S.AFTER_RUNS_MAX:
        # The run cap ends the session in every round (O9.9): never another run.
        return _finish(project, directory, session, "lost-lines", cov.format_ranges(lost),
                       restore=still)
    if not first and session.compared_commit != head:
        return _finish(project, directory, session, "lost-lines", cov.format_ranges(lost),
                       restore=still)
    if first:
        with S.locked(directory):
            current = S.load(directory) or session
            S.save(directory, replace(current, restore_round=1, compared_commit=head))
    commits = _speed_commits(project.root, session.before_commit) if unexplained else ()
    return optimize.after(child=session.child, dirty=False, runs=session.after_runs,
                          reused=session.after_reused, problem=None, restore=still,
                          unexplained=unexplained, commits=commits)


def _lost_without_deps(project: _Project, directory: Path, session: S.Session,
                       lost, head: str, loaded: archive.Archive | None,
                       facts: F.RunnerFacts) -> optimize.Outcome:
    """Lost lines without dependency data (spec R8.5): no attribution, so the
    first after run measures again, the next lists every archived file for
    restore, and the run after that (or the third after run) finishes."""
    first = session.restore_round == 0
    if session.after_runs >= S.AFTER_RUNS_MAX:
        # The run cap ends the session in every round (O9.9): never another run.
        return _finish(project, directory, session, "lost-lines",
                       cov.format_ranges(lost),
                       restore=_every_archived(project, loaded, facts))
    if not first and session.compared_commit != head:
        return _finish(project, directory, session, "lost-lines",
                       cov.format_ranges(lost),
                       restore=_every_archived(project, loaded, facts))
    if first:
        with S.locked(directory):
            current = S.load(directory) or session
            S.save(directory, replace(current, restore_round=1, compared_commit=head))
        return optimize.after(child=session.child, dirty=False,
                              runs=session.after_runs,
                              reused=session.after_reused, problem=None,
                              restore=(), unexplained=cov.format_ranges(lost),
                              commits=())
    archived = _every_archived(project, loaded, facts)
    commits = () if archived else _speed_commits(project.root,
                                                session.before_commit)
    return optimize.after(child=session.child, dirty=False,
                          runs=session.after_runs,
                          reused=session.after_reused, problem=None,
                          restore=archived, unexplained=cov.format_ranges(lost),
                          commits=commits)


def _every_archived(project: _Project, loaded: archive.Archive | None,
                    facts: F.RunnerFacts) -> tuple[str, ...]:
    if loaded is None:
        return ()
    return tuple(archive.archived_ids(project.root, loaded, rules=facts.ids))


# ------------------------------------------------------------------- finish

def _serial_after(project: _Project) -> tuple[float | None, float | None]:
    facts = _facts(project)
    directory = _directory(project, create=False)
    times = (None if directory is None else
             facts.read_times(project.domain, project.checkout, directory, "after"))
    if times is None or not times.tests:
        return None, None
    return (math.fsum(t.total_s for t in times.tests),
            math.fsum(C.optimize_reducible_s(t.total_s) for t in times.tests))


def _finish(project: _Project, directory: Path, session: S.Session, outcome: str,
            lost, *, restore=()) -> optimize.Outcome:
    facts = _facts(project)
    try:
        loaded = archive.load(project.root, rules=facts.ids)
    except archive.ArchiveError:
        loaded = None
    rows = _target_rows(project, directory, session)
    states = [r.state for r in rows]
    raw = S.read_file(directory, "archived-deps.json")
    try:
        was = set(cov.decode_archived_deps(raw)) if raw is not None else set()
    except cov.CoverageDataError:
        was = set()
    now_archived = (set(archive.archived_ids(project.root, loaded, rules=facts.ids))
                    if loaded is not None else set())
    summary = optimize.Summary(
        archived=0 if loaded is None else len(loaded.rows),
        restored=len(was - now_archived),
        faster=states.count("faster"), left_slow=states.count("left-slow"),
        # R11.3: "needs reference" (a scoped-reference target nobody ran) is open.
        not_attempted=states.count("open") + states.count("needs reference"),
        serial_before_s=session.before_serial_s,
        serial_after_s=None if outcome == "nothing-changed" else _serial_after(project)[0],
        lost=tuple(lost), restore=tuple(restore))
    reducible = (session.before_reducible_s if outcome == "nothing-changed"
                 else _serial_after(project)[1])
    plain = {"archived": summary.archived, "restored": summary.restored,
             "faster": summary.faster, "left_slow": summary.left_slow,
             "not_attempted": summary.not_attempted,
             "serial_before_s": summary.serial_before_s,
             "serial_after_s": summary.serial_after_s,
             "lost": list(summary.lost)[:50]}
    with S.locked(directory):
        if reducible is not None and facts.capabilities.advice:
            # No advice for runners without it, and no mark either (R12).
            S.write_mark(directory, reducible)
        S.finish(directory, session, outcome=outcome, summary=plain,
                 now=time.time())
    return optimize.finished(outcome=outcome, summary=summary)


# -------------------------------------------------------------------- abort

def _abort(project: _Project, directory: Path,
           session: S.Session | None) -> optimize.Outcome:
    before = None if session is None else session.before_commit
    facts = _facts(project)
    try:
        loaded = archive.load(project.root, rules=facts.ids)
        ids = () if loaded is None else archive.archived_ids(
            project.root, loaded, rules=facts.ids)
    except archive.ArchiveError:
        ids = ()
    commits = _commits_since(project.root, before)
    with S.locked(directory):
        S.finish(directory, session, outcome="aborted",
                 summary={"archived": len(ids)}, now=time.time())
    return optimize.aborted(before_commit=before, archived=ids, commits=commits)
