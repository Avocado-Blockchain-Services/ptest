"""The pure worklist of ``ptest optimize`` (spec O6).

``build`` turns the baseline timings and the recorded test dependencies into
prune candidates, speed-up targets and suggested clusters; ``render_markdown``
writes them as the one file the agent reads. Pure and deterministic: no
clock, no file, no environment, no machine path; the same inputs in any
order give the same bytes.
"""
from __future__ import annotations

import math
import posixpath
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import contracts as C

if TYPE_CHECKING:  # the inputs are plain values; no store module is needed to run
    from .history import TestTiming
    from .selection_store import TestDependencies

SLOW_FLOOR_S = 2.0
PREFIX_SHARE = 0.8
GROUP_CAP = 200
CLUSTER_CAP = 50
GROUP_MEMBERS_SHOWN = 50
MARKDOWN_MAX_BYTES = 2 * 1024 * 1024

NO_DEPENDENCY_DATA = "no dependency data: run ptest --full once with selection recording"
NO_SAME_CODE_GROUPS = "no same-code groups for this runner: archive only by reading"
_TRUNCATED = "truncated: the output limit was reached, later rows are left out"
FILE_OVERHEAD_FLOOR_S = 2.0


@dataclass(frozen=True, slots=True)
class SpeedTarget:
    test_id: str
    file: str
    setup_s: float
    call_s: float
    teardown_s: float
    total_s: float
    reducible_s: float


@dataclass(frozen=True, slots=True)
class PruneGroup:
    file: str
    members: tuple[tuple[str, float], ...]
    saving_s: float


@dataclass(frozen=True, slots=True)
class Cluster:
    folder: str
    serial_s: float
    reducible_s: float
    targets: int
    groups: int


@dataclass(frozen=True, slots=True)
class Worklist:
    tests: int
    serial_s: float
    reducible_s: float
    deps_available: bool
    groups: tuple[PruneGroup, ...]
    targets: tuple[SpeedTarget, ...]
    clusters: tuple[Cluster, ...]
    deps_capable: bool = True


def _file_of(nodeid: str) -> str:
    return nodeid.partition("::")[0]


def _folder_of(file: str) -> str:
    return posixpath.dirname(file) or "."


def build(
    timings: Sequence[TestTiming],
    deps: Mapping[str, TestDependencies] | None,
    *,
    files: Sequence = (),
    deps_capable: bool = True,
) -> Worklist:
    ordered = sorted(timings, key=lambda t: (t.test_id, t.file))
    serial_s = math.fsum(t.total_s for t in ordered)
    reducible_s = math.fsum(C.optimize_reducible_s(t.total_s) for t in ordered)
    groups = _groups(ordered, deps) if deps is not None else ()
    targets = _targets(ordered, reducible_s, files=files)
    return Worklist(
        tests=len(ordered), serial_s=serial_s, reducible_s=reducible_s,
        deps_available=deps is not None, groups=groups, targets=targets,
        clusters=_clusters(ordered, groups, targets),
        deps_capable=deps_capable)


def _groups(
    timings: Sequence[TestTiming], deps: Mapping[str, TestDependencies],
) -> tuple[PruneGroup, ...]:
    cases: dict[str, list[TestTiming]] = defaultdict(list)
    for timing in timings:
        cases[C.selection_function_id(timing.test_id)].append(timing)
    by_signature: dict[tuple, list[tuple[str, float]]] = defaultdict(list)
    for function_id, items in cases.items():
        file = _file_of(function_id)
        functions: set[tuple[str, str]] = set()
        modules: set[str] = set()
        data: set[str] = set()
        usable = True
        for item in items:
            found = deps.get(item.test_id)
            if found is None or found.opaque:
                usable = False
                break
            functions.update(f for f in found.functions if f[0] != file)
            modules.update(m for m in found.modules if m != file)
            data.update(found.data)
        if not usable or not (functions or modules or data):
            continue
        signature = (file, tuple(sorted(functions)), tuple(sorted(modules)),
                     tuple(sorted(data)))
        seconds = math.fsum(t.total_s for t in items)
        by_signature[signature].append((function_id, seconds))
    found_groups = []
    for signature, members in by_signature.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda m: (-m[1], m[0]))
        saving = math.fsum(m[1] for m in members) - min(m[1] for m in members)
        found_groups.append(PruneGroup(
            file=signature[0], members=tuple(members), saving_s=saving))
    found_groups.sort(key=lambda g: (-g.saving_s, g.file, g.members[0][0]))
    return tuple(found_groups[:GROUP_CAP])


def _file_targets(files: Sequence) -> list[SpeedTarget]:
    """One target per slow file: the id is the file, the time its wall time.

    Its reducible time is its overhead's only (R6.7 as decided 2026-12-17):
    the file's tests are targets of their own, so ranking a file by its wall
    time counted their time twice and pushed single slow tests off the list."""
    found: list[SpeedTarget] = []
    for overhead in files:
        try:
            wall_s = float(overhead.overhead_s) + float(overhead.tests_s)
        except (TypeError, ValueError, AttributeError):
            continue
        if overhead.overhead_s < FILE_OVERHEAD_FLOOR_S:
            continue
        found.append(SpeedTarget(
            test_id=overhead.file, file=overhead.file,
            setup_s=overhead.overhead_s, call_s=overhead.tests_s,
            teardown_s=0.0, total_s=wall_s,
            reducible_s=C.optimize_reducible_s(overhead.overhead_s)))
    return found


def _targets(
    timings: Sequence[TestTiming], suite_reducible_s: float,
    *, files: Sequence = (),
) -> tuple[SpeedTarget, ...]:
    slow = sorted(
        (SpeedTarget(
            test_id=t.test_id, file=t.file, setup_s=t.setup_s, call_s=t.call_s,
            teardown_s=t.teardown_s, total_s=t.total_s,
            reducible_s=C.optimize_reducible_s(t.total_s))
         for t in timings if t.total_s > SLOW_FLOOR_S),
        key=lambda s: (-s.reducible_s, s.test_id))
    wanted = PREFIX_SHARE * suite_reducible_s
    chosen: list[SpeedTarget] = []
    held = 0.0
    for target in slow:
        if held >= wanted and chosen:
            break
        chosen.append(target)
        held += target.reducible_s
    if files:
        merged = sorted((*chosen, *_file_targets(files)),
                        key=lambda s: (-s.reducible_s, s.test_id))
        return tuple(merged[:C.OPTIMIZE_TARGET_CAP])
    return tuple(chosen[:C.OPTIMIZE_TARGET_CAP])


def _cluster_key(timings: Sequence[TestTiming]):
    """Folder clusters, except a folder holding at least half of the reducible
    time across more than one file is split into its files.

    Smoke finding: ptest keeps every test in ``tests/ng``, so one folder
    cluster told the agent nothing.
    """
    reducible: dict[str, float] = defaultdict(float)
    files: dict[str, set[str]] = defaultdict(set)
    for timing in timings:
        folder = _folder_of(timing.file)
        reducible[folder] += C.optimize_reducible_s(timing.total_s)
        files[folder].add(timing.file)
    total = math.fsum(reducible.values())
    split = {folder for folder, value in reducible.items()
             if total > 0 and value * 2 >= total and len(files[folder]) > 1}
    return lambda file: file if _folder_of(file) in split else _folder_of(file)


def _clusters(
    timings: Sequence[TestTiming], groups: Sequence[PruneGroup],
    targets: Sequence[SpeedTarget],
) -> tuple[Cluster, ...]:
    key = _cluster_key(timings)
    serial: dict[str, list[float]] = defaultdict(list)
    reducible: dict[str, list[float]] = defaultdict(list)
    for timing in timings:
        folder = key(timing.file)
        serial[folder].append(timing.total_s)
        reducible[folder].append(C.optimize_reducible_s(timing.total_s))
    target_count: dict[str, int] = defaultdict(int)
    for target in targets:
        target_count[key(target.file)] += 1
    group_count: dict[str, int] = defaultdict(int)
    for group in groups:
        group_count[key(group.file)] += 1
    clusters = [
        Cluster(folder=folder, serial_s=math.fsum(serial[folder]),
                reducible_s=math.fsum(reducible[folder]),
                targets=target_count[folder], groups=group_count[folder])
        for folder in serial]
    clusters.sort(key=lambda c: (-c.reducible_s, c.folder))
    return tuple(clusters[:CLUSTER_CAP])


def _safe(text: str) -> str:
    """An id or path that cannot break out of its markdown cell or code span."""
    out = []
    for char in text:
        if char in "`|\\" or not char.isprintable():
            out.append(f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF
                       else f"\\U{ord(char):08x}")
        else:
            out.append(char)
    return "".join(out)


def _code(text: str) -> str:
    return f"`{_safe(text)}`"


def _s(value: float) -> str:
    return f"{value:.2f}"


class _Budget:
    """Collects lines while the encoded size stays under the output limit."""

    def __init__(self, limit: int) -> None:
        self.lines: list[str] = []
        self._size = 0
        self._limit = limit - len(_TRUNCATED) - 8
        self.truncated = False

    def add(self, line: str) -> bool:
        cost = len(line.encode("utf-8")) + 1
        if self.truncated or self._size + cost > self._limit:
            self.truncated = True
            return False
        self.lines.append(line)
        self._size += cost
        return True


def render_markdown(worklist: Worklist) -> str:
    out = _Budget(MARKDOWN_MAX_BYTES)
    add = out.add
    add("# Optimize worklist")
    add("")
    add(f"- tests: {worklist.tests}")
    add(f"- serial time: {_s(worklist.serial_s)} s")
    add(f"- reducible time: {_s(worklist.reducible_s)} s")
    add("")
    add("## Prune candidates")
    add("")
    if not worklist.deps_available:
        add(NO_SAME_CODE_GROUPS if not worklist.deps_capable
            else NO_DEPENDENCY_DATA)
    elif not worklist.groups:
        add("no group of tests with identical dependencies was found")
    else:
        add("Tests of one file that exercise exactly the same code. Same code is not the same "
            "check: read both tests. Candidates only: keep a test when unsure.")
        for number, group in enumerate(worklist.groups, 1):
            add("")
            add(f"### Group {number}: {_code(group.file)}, "
                f"up to {_s(group.saving_s)} s if the slower tests are true duplicates")
            add("")
            for member, seconds in group.members[:GROUP_MEMBERS_SHOWN]:
                add(f"- {_code(member)}: {_s(seconds)} s")
            if len(group.members) > GROUP_MEMBERS_SHOWN:
                add(f"- +{len(group.members) - GROUP_MEMBERS_SHOWN} more")
    add("")
    add("## Speed-up targets")
    add("")
    if not worklist.targets:
        add(f"no test takes longer than {_s(SLOW_FLOOR_S)} s")
    else:
        add("| test | setup s | call s | teardown s | total s | reducible s |")
        add("|---|---|---|---|---|---|")
        for t in worklist.targets:
            add(f"| {_code(t.test_id)} | {_s(t.setup_s)} | {_s(t.call_s)} | "
                f"{_s(t.teardown_s)} | {_s(t.total_s)} | {_s(t.reducible_s)} |")
    add("")
    add("## Suggested clusters")
    add("")
    if not worklist.clusters:
        add("no clusters")
    else:
        add("| cluster (folder or file) | serial s | reducible s | targets | groups |")
        add("|---|---|---|---|---|")
        for c in worklist.clusters:
            add(f"| {_code(c.folder)} | {_s(c.serial_s)} | {_s(c.reducible_s)} | "
                f"{c.targets} | {c.groups} |")
    if out.truncated:
        out.lines.append("")
        out.lines.append(_TRUNCATED)
    return "\n".join(out.lines) + "\n"
