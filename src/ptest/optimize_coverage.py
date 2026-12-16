"""Pure coverage-line reduction, comparison and lost-line mapping for ``ptest optimize``.

No file, clock or environment is touched here: callers pass bytes and text in
and get values back. A pytest-cov json report is reduced to ``file -> sorted,
disjoint, inclusive line ranges`` (spec O5.3); two such sets compare as a
set difference (O9.5); lost lines map to the archived tests whose recorded
dependencies hold them (O9.6-7). Paths are checked lexically only, so nothing
here can follow a symlink (O14.4).
"""
from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

RAW_MAX_BYTES = 64 * 1024 * 1024
REDUCED_MAX_BYTES = 8 * 1024 * 1024
MAX_FILES = 50_000
MAX_LINE = 10_000_000
_MAX_TESTS = 100_000
_MAX_ITEMS = 1_000_000
_MAX_TEXT = 4096
_VERSION = 1
_COMMIT = re.compile(r"[0-9a-f]{1,64}")

Lines = dict[str, tuple[tuple[int, int], ...]]


class CoverageDataError(Exception):
    """Coverage input that cannot be trusted; the caller maps it to ``report``."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# -- path and number rules ---------------------------------------------------

def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _relative_key(key: object) -> str:
    """A relative project path, or CoverageDataError."""
    if (not isinstance(key, str) or not key or "\\" in key or "\x00" in key
            or len(key) > _MAX_TEXT or key.startswith("/")):
        raise CoverageDataError("coverage path is not a relative project path")
    if any(part in ("", ".", "..") for part in key.split("/")):
        raise CoverageDataError("coverage path has an empty, '.' or '..' segment")
    return key


def _clean_ranges(ranges: object) -> tuple[tuple[int, int], ...]:
    if not isinstance(ranges, list) or not ranges or len(ranges) > _MAX_ITEMS:
        raise CoverageDataError("coverage ranges are malformed")
    out: list[tuple[int, int]] = []
    previous = 0
    for item in ranges:
        if (not isinstance(item, list) or len(item) != 2
                or not _is_int(item[0]) or not _is_int(item[1])):
            raise CoverageDataError("coverage range is malformed")
        a, b = item
        if not 1 <= a <= b <= MAX_LINE:
            raise CoverageDataError("coverage range is out of bounds")
        if a <= previous:
            raise CoverageDataError("coverage ranges are unsorted or overlap")
        out.append((a, b))
        previous = b
    return tuple(out)


def _merge(numbers: Sequence[int]) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    for n in sorted(set(numbers)):
        if out and out[-1][1] + 1 == n:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return tuple(out)


def _load_json(raw: bytes, limit: int, what: str) -> object:
    if not isinstance(raw, (bytes, bytearray)):
        raise CoverageDataError(f"{what} is not bytes")
    if len(raw) > limit:
        raise CoverageDataError(f"{what} is larger than {limit // (1024 * 1024)} MiB")
    try:
        return json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError):
        raise CoverageDataError(f"{what} is not valid UTF-8 JSON") from None


# -- reduce / encode / decode ------------------------------------------------

def _project_relative(key: object, root: str) -> str | None:
    """Relative path for a report key; None for an absolute key outside the root."""
    if not isinstance(key, str) or not key or "\\" in key or "\x00" in key \
            or len(key) > _MAX_TEXT:
        raise CoverageDataError("coverage path is not a relative project path")
    if not key.startswith("/"):
        return _relative_key(key)
    if ".." in key.split("/"):
        raise CoverageDataError("absolute coverage path has a '..' segment")
    parts = [p for p in key.split("/") if p not in ("", ".")]
    base = [p for p in root.split("/") if p not in ("", ".")]
    if len(parts) <= len(base) or parts[:len(base)] != base:
        return None
    return "/".join(parts[len(base):])


def _excluded(path: str, exclude: Sequence[str]) -> bool:
    for prefix in exclude:
        stem = prefix.strip("/")
        if stem and (path == stem or path.startswith(stem + "/")):
            return True
    return False


def reduce_report(raw: bytes, *, project_root: str, exclude: Sequence[str] = ()) -> Lines:
    """Reduce a pytest-cov json report to covered line ranges per project file."""
    if (not isinstance(project_root, str) or not project_root.startswith("/")
            or ".." in project_root.split("/")):
        raise CoverageDataError("project root is not an absolute path")
    doc = _load_json(raw, RAW_MAX_BYTES, "coverage report")
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, dict):
        raise CoverageDataError("coverage report has no 'files' object")
    if len(files) > MAX_FILES:
        raise CoverageDataError("coverage report names too many files")
    merged: dict[str, list[int]] = {}
    for key, entry in files.items():
        relative = _project_relative(key, project_root)
        if not isinstance(entry, dict) or not isinstance(entry.get("executed_lines"), list):
            raise CoverageDataError("coverage file entry has no executed_lines list")
        executed = entry["executed_lines"]
        for n in executed:
            if not _is_int(n) or not 1 <= n <= MAX_LINE:
                raise CoverageDataError("coverage line is not an integer in range")
        if relative is None or not executed or _excluded(relative, exclude):
            continue
        merged.setdefault(relative, []).extend(executed)
    lines: Lines = {path: _merge(merged[path]) for path in sorted(merged)}
    encode_lines(lines, commit="0")  # the reduced size bound
    return lines


def _check_lines(lines: Mapping[str, Sequence[tuple[int, int]]]) -> None:
    if len(lines) > MAX_FILES:
        raise CoverageDataError("coverage names too many files")
    for path, ranges in lines.items():
        _relative_key(path)
        _clean_ranges([list(r) for r in ranges])


def encode_lines(lines: Lines, *, commit: str) -> bytes:
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise CoverageDataError("commit is not a lowercase hex string")
    _check_lines(lines)
    doc = {"version": _VERSION, "commit": commit,
           "files": {p: [list(r) for r in lines[p]] for p in sorted(lines)}}
    raw = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > REDUCED_MAX_BYTES:
        raise CoverageDataError("reduced coverage is larger than 8 MiB")
    return raw


def decode_lines(raw: bytes) -> tuple[Lines, str]:
    doc = _load_json(raw, REDUCED_MAX_BYTES, "stored coverage")
    if (not isinstance(doc, dict) or set(doc) != {"version", "commit", "files"}
            or not _is_int(doc["version"]) or doc["version"] != _VERSION):
        raise CoverageDataError("stored coverage has the wrong shape or version")
    commit = doc["commit"]
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise CoverageDataError("stored coverage commit is malformed")
    files = doc["files"]
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise CoverageDataError("stored coverage files are malformed")
    lines: Lines = {}
    for path, ranges in files.items():
        lines[_relative_key(path)] = _clean_ranges(ranges)
    return lines, commit


# -- compare -----------------------------------------------------------------

def union_lines(first: Lines, second: Lines) -> Lines:
    """Lines covered in either measurement (O9: after runs add up).

    Sound only while measured source files are unchanged, which O9.5 checks:
    a race or retry branch one run misses and another covers is not lost.
    """
    out: Lines = {}
    for path in sorted(set(first) | set(second)):
        numbers: list[int] = []
        for a, b in tuple(first.get(path, ())) + tuple(second.get(path, ())):
            numbers.extend(range(a, b + 1))
        out[path] = _merge(numbers)
    return out


def lost_lines(before: Lines, after: Lines) -> Lines:
    """Lines covered before and not after."""
    lost: Lines = {}
    for path in sorted(before):
        remaining = _subtract(before[path], after.get(path, ()))
        if remaining:
            lost[path] = remaining
    return lost


def _subtract(ranges: Sequence[tuple[int, int]],
              cut: Sequence[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    j = 0
    for a, b in ranges:
        start = a
        while j < len(cut) and cut[j][1] < start:
            j += 1
        k = j
        while k < len(cut) and cut[k][0] <= b:
            ca, cb = cut[k]
            if ca > start:
                out.append((start, ca - 1))
            start = max(start, cb + 1)
            if start > b:
                break
            k += 1
        if start <= b:
            out.append((start, b))
    return tuple(out)


def count_lines(lines: Lines) -> int:
    return sum(b - a + 1 for ranges in lines.values() for a, b in ranges)


def format_ranges(lines: Lines, *, limit: int = 50) -> tuple[str, ...]:
    entries = [f"{path}:{a}" if a == b else f"{path}:{a}-{b}"
               for path in sorted(lines) for a, b in lines[path]]
    if len(entries) <= limit:
        return tuple(entries)
    return tuple(entries[:limit]) + (f"+{len(entries) - limit} more",)


# -- scopes ------------------------------------------------------------------

class ScopeIndex:
    """Line -> normalised qualname of the code object holding it (None: module level)."""

    def __init__(self, painted: list[str | None]) -> None:
        self._painted = painted  # index = line number

    def scope_at(self, line: int) -> str | None:
        if not _is_int(line) or line < 1 or line >= len(self._painted):
            return None
        return self._painted[line]

    def segments(self, a: int, b: int) -> Iterator[tuple[int, int, str | None]]:
        """Runs of one scope inside ``[a, b]``; the tail past the source is module level."""
        last = len(self._painted) - 1
        n = a
        while n <= min(b, last):
            scope = self._painted[n]
            m = n
            while m + 1 <= min(b, last) and self._painted[m + 1] == scope:
                m += 1
            yield n, m, scope
            n = m + 1
        if b > last:
            yield max(a, last + 1), b, None


def scope_index(source: str) -> ScopeIndex | None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    size = source.count("\n") + 2
    intervals: list[tuple[int, int, str]] = []

    def visit(node: ast.AST, chain: tuple[str, ...], in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if in_function:
                    visit(child, chain, True)
                    continue
                name = chain + (child.name,)
                end = getattr(child, "end_lineno", None) or child.lineno
                first = child.lineno
                if child.body:  # decorators of a first statement run in this scope
                    lead = child.body[0]
                    first = min([lead.lineno, *(d.lineno for d in getattr(lead, "decorator_list", ()))])
                if first > child.lineno:  # a one-line def belongs to the enclosing scope
                    intervals.append((first, end, ".".join(name)))
                visit(child, name, not isinstance(child, ast.ClassDef))
            else:
                visit(child, chain, in_function)

    visit(tree, (), False)
    painted: list[str | None] = [None] * size
    for start, end, name in sorted(intervals, key=lambda i: (i[0], -i[1])):
        for n in range(start, min(end, size - 1) + 1):
            painted[n] = name
    return ScopeIndex(painted)


# -- archived dependencies and the mapping -----------------------------------

@dataclass(frozen=True, slots=True)
class ArchivedDeps:
    functions: frozenset[tuple[str, str]]
    modules: frozenset[str]
    data: frozenset[str]
    opaque: bool


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or len(value) > _MAX_TEXT:
        raise CoverageDataError("archived dependency text is malformed")
    return value


def encode_archived_deps(deps: Mapping[str, ArchivedDeps | None]) -> bytes:
    if len(deps) > _MAX_TESTS:
        raise CoverageDataError("too many archived tests")
    tests: dict[str, object] = {}
    for test_id in sorted(deps):
        _text(test_id)
        entry = deps[test_id]
        if entry is None:
            tests[test_id] = None
            continue
        tests[test_id] = {
            "f": [[_relative_key(p), _text(q)] for p, q in sorted(entry.functions)],
            "m": [_relative_key(m) for m in sorted(entry.modules)],
            "d": [_relative_key(d) for d in sorted(entry.data)],
            "o": bool(entry.opaque)}
    raw = json.dumps({"version": _VERSION, "tests": tests},
                     separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > REDUCED_MAX_BYTES:
        raise CoverageDataError("archived dependencies are larger than 8 MiB")
    return raw


def decode_archived_deps(raw: bytes) -> dict[str, ArchivedDeps | None]:
    doc = _load_json(raw, REDUCED_MAX_BYTES, "archived dependencies")
    if (not isinstance(doc, dict) or set(doc) != {"version", "tests"}
            or not _is_int(doc["version"]) or doc["version"] != _VERSION
            or not isinstance(doc["tests"], dict) or len(doc["tests"]) > _MAX_TESTS):
        raise CoverageDataError("archived dependencies have the wrong shape or version")
    out: dict[str, ArchivedDeps | None] = {}
    for test_id, entry in doc["tests"].items():
        _text(test_id)
        if entry is None:
            out[test_id] = None
            continue
        if (not isinstance(entry, dict) or set(entry) != {"f", "m", "d", "o"}
                or not isinstance(entry["o"], bool)
                or not all(isinstance(entry[k], list) and len(entry[k]) <= _MAX_ITEMS
                           for k in ("f", "m", "d"))):
            raise CoverageDataError("archived dependency entry is malformed")
        functions = []
        for pair in entry["f"]:
            if not isinstance(pair, list) or len(pair) != 2:
                raise CoverageDataError("archived function entry is malformed")
            functions.append((_relative_key(pair[0]), _text(pair[1])))
        out[test_id] = ArchivedDeps(
            frozenset(functions), frozenset(_relative_key(m) for m in entry["m"]),
            frozenset(_relative_key(d) for d in entry["d"]), entry["o"])
    return out


@dataclass(frozen=True, slots=True)
class Explanation:
    restore: tuple[str, ...]
    unexplained: Lines


def explain_lost(lost: Lines, archived: Mapping[str, ArchivedDeps | None],
                 scopes: Mapping[str, ScopeIndex | None]) -> Explanation:
    """Map lost lines to the archived tests to restore (spec O9.6-7)."""
    no_data = {t for t, d in archived.items() if d is None or d.opaque}
    by_function: dict[str, dict[str, set[str]]] = {}
    by_module: dict[str, set[str]] = {}
    by_file: dict[str, set[str]] = {}
    for test_id, deps in archived.items():
        if deps is None or deps.opaque:
            continue
        for path, qualname in deps.functions:
            by_function.setdefault(path, {}).setdefault(qualname, set()).add(test_id)
            by_file.setdefault(path, set()).add(test_id)
        for path in deps.modules:
            by_module.setdefault(path, set()).add(test_id)
            by_file.setdefault(path, set()).add(test_id)
        for path in deps.data:
            by_file.setdefault(path, set()).add(test_id)

    restore: set[str] = set()
    unexplained: dict[str, list[tuple[int, int]]] = {}

    def holders(path: str, known: bool, scope: str | None) -> set[str]:
        candidates = by_file.get(path, set())
        if known and candidates:
            if scope is not None:
                narrowed = by_function.get(path, {}).get(scope)
                if narrowed:
                    candidates = narrowed
            elif by_module.get(path):
                candidates = by_module[path]
        return no_data | candidates

    for path in sorted(lost):
        index = scopes.get(path)
        for a, b in lost[path]:
            runs = (index.segments(a, b) if index is not None
                    else iter(((a, b, None),)))
            for start, end, scope in runs:
                found = holders(path, index is not None, scope)
                if found:
                    restore |= found
                else:
                    pieces = unexplained.setdefault(path, [])
                    if pieces and pieces[-1][1] + 1 == start:
                        pieces[-1] = (pieces[-1][0], end)
                    else:
                        pieces.append((start, end))
    return Explanation(tuple(sorted(restore)),
                       {p: tuple(r) for p, r in sorted(unexplained.items())})
