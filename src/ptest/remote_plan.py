"""Remote split planner (0.9.0 stage 1): test files -> weighted task buckets.

Pure apart from bounded no-follow reads under the project root (the pytest
config and the test files). Imitates the small-module style of next_action.py.
"""
from __future__ import annotations

import fnmatch
import math
import os
import posixpath
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import contracts as C
from . import source
from .executability import _pytest_config_with_addopts
from .files import read_regular
from .review_context import _pytest_config_options

TARGET_TASK_WEIGHT_MEASURED_S: float = 240.0
TARGET_TASK_WEIGHT_COUNTED: int = 400
MAX_TASKS: int = 32
DEFAULT_PYTHON_FILES: tuple[str, ...] = ("test_*.py", "*_test.py")
DEFAULT_NORECURSEDIRS: tuple[str, ...] = (
    "*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv",
    "{arch}")

_PHASE = "remote"
_READ_LIMIT = 8 * 1024 * 1024
_CONFIG_LIMIT = 1024 * 1024
_TEST_DEF = re.compile(r"^[ \t]*(async[ \t]+)?def[ \t]+test", re.MULTILINE)
# Ceiling for one measured file weight (seconds, ~31 years): finite values from
# a damaged store could otherwise sum to infinity and crash the task count.
_MAX_FILE_WEIGHT_S = 1e9
_COUNT_TO_SECONDS = TARGET_TASK_WEIGHT_MEASURED_S / TARGET_TASK_WEIGHT_COUNTED


@dataclass(frozen=True, kw_only=True)
class Plan:
    buckets: tuple[tuple[str, ...], ...]
    units: tuple[tuple[str, ...], ...]
    test_counts: tuple[int, ...]
    weights: tuple[float, ...]
    test_files: int
    measured: bool


_EMPTY = Plan(buckets=(), units=(), test_counts=(), weights=(),
              test_files=0, measured=False)


def static_test_count(text: str) -> int:
    return max(1, len(_TEST_DEF.findall(text)))


def _problem(code: str, message: str) -> C.Problem:
    return C.Problem(code=code, message=message, phase=_PHASE)


def _normal_roots(root: Path, test_roots: Sequence[str]) -> list[str]:
    kept: list[str] = []
    for raw in test_roots:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise _problem("invalid-config",
                           "cannot split: test root is not a path")
        if raw.startswith("/") or raw.split("/")[0] == "..":
            raise _problem(
                "invalid-config",
                f"cannot split: test root {raw} is outside the project")
        name = posixpath.normpath(raw)
        if name == ".." or name.startswith("../"):
            raise _problem(
                "invalid-config",
                f"cannot split: test root {raw} is outside the project")
        try:
            mode = os.lstat(root / name).st_mode
        except OSError:
            mode = 0
        if not stat.S_ISDIR(mode):
            raise _problem(
                "invalid-config",
                f"cannot split: test root {raw} is not a directory")
        if name not in kept:
            kept.append(name)
    return sorted(
        name for name in kept
        if not any(other != name and (other == "." or
                                      name.startswith(other + "/"))
                   for other in kept))


def _collection_options(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    name, _tokens = _pytest_config_with_addopts(root)
    options: dict[str, tuple[str, ...]] = {}
    if name is not None:
        try:
            text = read_regular(root, name, _CONFIG_LIMIT).decode("utf-8")
            options, dynamic = _pytest_config_options(text, name)
        except (C.Problem, UnicodeDecodeError):
            dynamic = True
        if dynamic:
            raise _problem(
                "invalid-config",
                f"cannot split: pytest collection settings are not literal "
                f"({name})")
    return (options.get("python_files", DEFAULT_PYTHON_FILES),
            options.get("norecursedirs", DEFAULT_NORECURSEDIRS))


def _file_count(root: Path, path: str) -> int:
    try:
        text = read_regular(root, path, _READ_LIMIT).decode(
            "utf-8", errors="replace")
    except Exception:
        return 1
    return static_test_count(text)


def _usable(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def build_plan(root: Path, test_roots: Sequence[str], files: Sequence[str], *,
               weights: Mapping[str, float] | None) -> Plan:
    root = Path(root)
    if len(files) > source._MAX_FILES:
        raise _problem("scan-limit",
                       "cannot split: the project has too many files")
    roots = _normal_roots(root, test_roots)
    python_files, norecurse = _collection_options(root)

    # unit key -> (args, [files]); loose files of one root share one unit.
    units: dict[str, tuple[tuple[str, ...], list[str]]] = {}
    loose: dict[str, list[str]] = {}
    for path in sorted(set(files)):
        owner = next((r for r in roots
                      if r == "." or path.startswith(r + "/")), None)
        if owner is None:
            continue
        relative = path if owner == "." else path[len(owner) + 1:]
        parts = relative.split("/")
        if not any(fnmatch.fnmatchcase(parts[-1], pattern)
                   for pattern in python_files):
            continue
        if any(fnmatch.fnmatchcase(directory, pattern)
               for directory in parts[:-1] for pattern in norecurse):
            continue
        if owner == ".":
            units.setdefault(".", ((".",), []))[1].append(path)
        elif len(parts) == 1:
            loose.setdefault(owner, []).append(path)
        else:
            unit = f"{owner}/{parts[0]}"
            units.setdefault(unit, ((unit,), []))[1].append(path)
    for owner, members in loose.items():
        units[members[0]] = (tuple(members), members)
    if not units:
        return _EMPTY

    counts = {path: _file_count(root, path)
              for _args, members in units.values() for path in members}
    usable = {path: min(float(value), _MAX_FILE_WEIGHT_S) for path, value in (weights or {}).items()
              if path in counts and _usable(value)}
    measured = bool(usable)
    file_weight = {
        path: (usable[path] if path in usable else counts[path] * _COUNT_TO_SECONDS)
        if measured else float(counts[path])
        for path in counts}
    target = (TARGET_TASK_WEIGHT_MEASURED_S if measured
              else float(TARGET_TASK_WEIGHT_COUNTED))
    unit_weight = {key: sum(file_weight[p] for p in members)
                   for key, (_a, members) in units.items()}
    # 0.9.1 (amendment M11): a unit heavier than one task's target is split
    # into one unit per test file, passed to pytest as that file. A file is
    # never split. Without this a suite in one folder plans to one task.
    for key in [k for k in units
                if len(units[k][1]) > 1 and unit_weight[k] > target]:
        _args, members = units.pop(key)
        del unit_weight[key]
        for path in members:
            units[path] = ((path,), [path])
            unit_weight[path] = file_weight[path]
    total = sum(unit_weight.values())
    wanted = min(max(1, min(MAX_TASKS, math.ceil(total / target))), len(units))

    sums = [0.0] * wanted
    taken: list[list[str]] = [[] for _ in range(wanted)]
    for key in sorted(units, key=lambda k: (-unit_weight[k], k)):
        index = min(range(wanted), key=lambda i: (sums[i], i))
        sums[index] += unit_weight[key]
        taken[index].append(key)

    buckets, unit_args, task_counts, task_weights = [], [], [], []
    for index, keys in enumerate(taken):
        if not keys:
            continue
        members = sorted(p for k in keys for p in units[k][1])
        buckets.append(tuple(members))
        unit_args.append(tuple(sorted(a for k in keys for a in units[k][0])))
        task_counts.append(sum(counts[p] for p in members))
        task_weights.append(sums[index])
    return Plan(buckets=tuple(buckets), units=tuple(unit_args),
                test_counts=tuple(task_counts), weights=tuple(task_weights),
                test_files=sum(len(b) for b in buckets), measured=measured)
