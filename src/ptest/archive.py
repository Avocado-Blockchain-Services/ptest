"""The ``tests_archive/`` directory of ``ptest optimize`` (0.10.0, spec O7, O10.3, O14).

One source of truth for what the archive is: the path predicate every
selection module asks (``is_hidden``), the strict bounded reader of
``tests_archive/ARCHIVE.md`` and the consistency check between that file and
the archived test files. Reading only: nothing here writes a project file,
follows a link, runs pytest or spawns a process.
"""
from __future__ import annotations

import ast
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from . import contracts as C
from . import files as safe_files

ARCHIVE_DIR = "tests_archive"
ARCHIVE_FILE = "ARCHIVE.md"
ARCHIVE_MAX_BYTES = 1024 * 1024
ARCHIVE_MAX_ROWS = 20_000
ARCHIVE_MAX_ENTRIES = 20_000
REASONS = ("duplicate-of", "covers-nothing-unique", "tests-removed-code")

_TEST_FILE_MAX_BYTES = 4 * 1024 * 1024
_ID_MAX_CHARS = 1024
_TEXT_MAX_CHARS = 200
_HEADER = ("id", "cluster", "time", "reason", "covering test")
_SEPARATOR = re.compile(r":?-{3,}:?")
_TIME = re.compile(r"\d{1,6}(?:\.\d{1,3})?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SEGMENT_BAD = re.compile(r"[\s|:\[\]\\/\x00-\x1f\x7f]")
_LEFT_SLOW = re.compile(r"- (\S+) left-slow: (.*)")
_LEFT_SLOW_HEADING = "## Left slow"


# -- path predicates -------------------------------------------------------

def is_archive_path(rel: object) -> bool:
    """``rel`` is the archive directory or lies below it (textual, no I/O)."""
    return isinstance(rel, str) and (
        rel == ARCHIVE_DIR or rel.startswith(ARCHIVE_DIR + "/"))


def _claims(entry: object) -> bool:
    return isinstance(entry, str) and is_archive_path(entry)


def claimed_by_config(config: C.Config | None) -> bool:
    """The config names ``tests_archive`` itself (design D8): then it is the
    user's own directory and nothing is hidden. A bare ``.`` does not claim it."""
    if config is None:
        return False
    policy = config.selection
    entries = (policy.input_roots + policy.full_triggers + policy.always
               + policy.ignored_inputs + policy.no_tests + policy.non_input_outputs
               + tuple(config.runner.test_roots)
               + tuple(path for group in policy.groups
                       for path in group.sources + group.tests))
    return any(_claims(entry) for entry in entries)


def is_hidden(config: C.Config | None, rel: object) -> bool:
    """The path is archive content that no selection input may see (O10.3)."""
    return is_archive_path(rel) and not claimed_by_config(config)


def archived_path(rel: str) -> str:
    """``tests/a/t.py`` -> ``tests_archive/tests/a/t.py``."""
    return f"{ARCHIVE_DIR}/{rel}"


def original_path(archive_rel: str) -> str | None:
    """Inverse of ``archived_path``; None for ``ARCHIVE.md`` and other paths."""
    if not isinstance(archive_rel, str) or not archive_rel.startswith(ARCHIVE_DIR + "/"):
        return None
    rest = archive_rel[len(ARCHIVE_DIR) + 1:]
    if not rest or rest == ARCHIVE_FILE:
        return None
    return rest


def _safe_rel(rel: object) -> bool:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return False
    return not any(part in ("", ".", "..") for part in rel.split("/"))


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return False


def moved_to_archive(project_root: Path, rel: str) -> bool:
    """``rel`` is gone and ``tests_archive/<rel>`` is a regular file."""
    if not _safe_rel(rel) or is_archive_path(rel):
        return False
    root = Path(project_root)
    try:
        if os.path.lexists(root / rel):
            return False
    except (OSError, ValueError):
        return False
    return _is_regular(root / ARCHIVE_DIR / rel)


def archive_exists(project_root: Path) -> bool:
    """``tests_archive/`` holds something: any entry but empty directories.

    A restore by ``git mv`` leaves empty directories behind (git tracks no
    directories); those are no archive. A link or anything odd counts.
    """
    try:
        path = Path(project_root) / ARCHIVE_DIR
        if not os.path.lexists(path):
            return False
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return True
        regular, bad, too_many = _walk(project_root)
        return bool(regular or bad or too_many)
    except (OSError, ValueError):
        return True


def ignore_dir(project_root: Path, config: C.Config | None = None) -> str | None:
    """The directory pytest must ignore, or None. Never raises, never follows a link."""
    try:
        root = Path(project_root)
        info = os.lstat(root / ARCHIVE_DIR)
        if not stat.S_ISDIR(info.st_mode):
            return None
        if not _is_regular(root / ARCHIVE_DIR / ARCHIVE_FILE):
            return None
        if claimed_by_config(config):
            return None
        return str(root.resolve() / ARCHIVE_DIR)
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def ignore_control(project_root: Path, config: C.Config | None = None) -> tuple[str, ...]:
    target = ignore_dir(project_root, config)
    return () if target is None else ("--ignore=" + target,)


# -- ARCHIVE.md ------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ArchiveRow:
    test_id: str
    cluster: str
    time_s: float
    reason: str
    duplicate_of: str | None
    covering: str | None
    line: int


@dataclass(frozen=True, slots=True)
class LeftSlow:
    test_id: str
    reason: str
    line: int


@dataclass(frozen=True, slots=True)
class Archive:
    rows: tuple[ArchiveRow, ...]
    left_slow: tuple[LeftSlow, ...]


class ArchiveError(Exception):
    """``ARCHIVE.md`` cannot be trusted; ``message`` is ptest-owned text."""

    def __init__(self, message: str, line: int | None = None) -> None:
        super().__init__(message)
        self.message = message[:70]
        self.line = line


def _valid_id(text: str) -> bool:
    if not text or len(text) > _ID_MAX_CHARS:
        return False
    file, *names = text.split("::")
    if len(names) > 3 or not all(_NAME.fullmatch(name) for name in names):
        return False
    if not file.endswith(".py") or file.startswith("/"):
        return False
    segments = file.split("/")
    if any(not part or part in (".", "..") or _SEGMENT_BAD.search(part)
           for part in segments):
        return False
    return not is_archive_path(file)


def _printable(text: str) -> bool:
    return 1 <= len(text) <= _TEXT_MAX_CHARS and text.isprintable()


def _cells(line: str) -> list[str] | None:
    stripped = line.strip()
    if len(stripped) < 2 or not stripped.startswith("|") or not stripped.endswith("|"):
        return None
    return [cell.strip() for cell in stripped[1:-1].split("|")]


def _row(cells: list[str], number: int) -> ArchiveRow:
    test_id, cluster, time, reason, covering = cells
    if not _valid_id(test_id):
        raise ArchiveError("row id is not a safe test id", number)
    if not _printable(cluster):
        raise ArchiveError("row cluster must be 1-200 printable characters", number)
    if not _TIME.fullmatch(time):
        raise ArchiveError("row time must be seconds like 2.31", number)
    duplicate_of = None
    if reason.startswith("duplicate-of "):
        duplicate_of = reason[len("duplicate-of "):]
        if not _valid_id(duplicate_of):
            raise ArchiveError("duplicate-of names an unsafe test id", number)
    elif reason not in REASONS[1:]:
        raise ArchiveError("row reason is not one of the three known reasons", number)
    if covering and not _valid_id(covering):
        raise ArchiveError("covering test is not a safe test id", number)
    if reason != "tests-removed-code" and not covering:
        raise ArchiveError("row needs a covering test", number)
    if duplicate_of is not None and covering != duplicate_of:
        raise ArchiveError("duplicate-of must name the covering test", number)
    return ArchiveRow(test_id=test_id, cluster=cluster, time_s=float(time),
                      reason=reason, duplicate_of=duplicate_of,
                      covering=covering or None, line=number)


def parse(raw: bytes) -> Archive:
    """The strict grammar of design 2.2; every refusal is an ``ArchiveError``."""
    if not isinstance(raw, (bytes, bytearray)):
        raise ArchiveError("ARCHIVE.md is not bytes")
    if len(raw) > ARCHIVE_MAX_BYTES:
        raise ArchiveError("ARCHIVE.md is larger than 1 MiB")
    if b"\0" in raw:
        raise ArchiveError("ARCHIVE.md holds a NUL byte")
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        raise ArchiveError("ARCHIVE.md is not UTF-8") from None
    lines = text.replace("\r\n", "\n").split("\n")
    count = len(lines)
    index = 0
    while index < count and not lines[index].startswith("|"):
        if lines[index].startswith("## "):
            raise ArchiveError("a heading before the table", index + 1)
        index += 1
    if index >= count:
        raise ArchiveError("ARCHIVE.md has no table")
    header = _cells(lines[index])
    if header is None or tuple(header) != _HEADER:
        raise ArchiveError("header must be: id | cluster | time | reason | covering test",
                           index + 1)
    index += 1
    separator = _cells(lines[index]) if index < count else None
    if (separator is None or len(separator) != 5
            or not all(_SEPARATOR.fullmatch(cell) for cell in separator)):
        raise ArchiveError("the header needs a separator line", index + 1)
    index += 1
    rows: list[ArchiveRow] = []
    seen: set[str] = set()
    while index < count and lines[index].startswith("|"):
        cells = _cells(lines[index])
        if cells is None or len(cells) != 5:
            raise ArchiveError("a row needs exactly 5 cells", index + 1)
        row = _row(cells, index + 1)
        if row.test_id in seen:
            raise ArchiveError("a test id appears twice", index + 1)
        if len(rows) >= ARCHIVE_MAX_ROWS:
            raise ArchiveError("too many rows", index + 1)
        seen.add(row.test_id)
        rows.append(row)
        index += 1
    while index < count and not lines[index].strip():
        index += 1
    left_slow: list[LeftSlow] = []
    if index < count and lines[index].strip() == _LEFT_SLOW_HEADING:
        index += 1
        slow_seen: set[str] = set()
        while index < count:
            line = lines[index]
            if line.strip():
                found = _LEFT_SLOW.fullmatch(line.rstrip())
                if found is None or not _valid_id(found.group(1)):
                    raise ArchiveError("a left-slow item is not '- <id> left-slow: <why>'",
                                       index + 1)
                if not _printable(found.group(2)):
                    raise ArchiveError("a left-slow reason must be 1-200 printable characters",
                                       index + 1)
                if found.group(1) in slow_seen:
                    raise ArchiveError("a left-slow id appears twice", index + 1)
                slow_seen.add(found.group(1))
                left_slow.append(LeftSlow(found.group(1), found.group(2), index + 1))
            index += 1
    elif index < count:
        raise ArchiveError("only '## Left slow' may follow the table", index + 1)
    return Archive(rows=tuple(rows), left_slow=tuple(left_slow))


def load(project_root: Path) -> Archive | None:
    """None when ``tests_archive/`` does not exist; ``ArchiveError`` when it is unsafe."""
    root = Path(project_root)
    try:
        info = os.lstat(root / ARCHIVE_DIR)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ArchiveError("tests_archive cannot be read") from None
    if not stat.S_ISDIR(info.st_mode):
        raise ArchiveError("tests_archive is not a real directory")
    if (not os.path.lexists(root / ARCHIVE_DIR / ARCHIVE_FILE)
            and not archive_exists(root)):
        return None  # only empty directories, left behind by a git mv restore
    try:
        raw = safe_files.read_regular(root, f"{ARCHIVE_DIR}/{ARCHIVE_FILE}",
                                      ARCHIVE_MAX_BYTES + 1)
    except (C.Problem, OSError, ValueError):
        raise ArchiveError("ARCHIVE.md is missing or not a regular file") from None
    return parse(raw)


# -- ids -------------------------------------------------------------------

def _file_of(test_id: str) -> str:
    return test_id.split("::", 1)[0]


def _claims_id(row_id: str, function_id: str) -> bool:
    return function_id == row_id or function_id.startswith(row_id + "::")


def covers(archive: Archive, test_id: str) -> bool:
    """A row archives this node id (by function id, class or whole file)."""
    function_id = C.selection_function_id(test_id)
    return any(_claims_id(row.test_id, function_id) for row in archive.rows)


def is_left_slow(archive: Archive, test_id: str) -> bool:
    function_id = C.selection_function_id(test_id)
    return any(_claims_id(item.test_id, function_id) for item in archive.left_slow)


def _is_test_file(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _tests_of(project_root: Path, original: str) -> tuple[str, ...] | None:
    """Test ids of one archived file read with ``ast``; None when unreadable."""
    try:
        raw = safe_files.read_regular(Path(project_root), archived_path(original),
                                      _TEST_FILE_MAX_BYTES + 1)
        if len(raw) > _TEST_FILE_MAX_BYTES:
            return None
        tree = ast.parse(raw, filename=original)
    except (C.Problem, OSError, ValueError, SyntaxError, RecursionError, MemoryError):
        return None
    found: list[str] = []

    def walk_class(node: ast.ClassDef, prefix: str, depth: int) -> None:
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and item.name.startswith("test"):
                found.append(f"{prefix}::{item.name}")
            elif isinstance(item, ast.ClassDef) and item.name.startswith("Test") and depth < 2:
                walk_class(item, f"{prefix}::{item.name}", depth + 1)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name.startswith("test"):
            found.append(f"{original}::{node.name}")
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            walk_class(node, f"{original}::{node.name}", 1)
    return tuple(found)


def archived_ids(project_root: Path, archive: Archive) -> tuple[str, ...]:
    """Sorted function-level ids the rows archive (statically, no pytest)."""
    ids: set[str] = set()
    for row in archive.rows:
        if "::" in row.test_id:
            ids.add(row.test_id)
            continue
        tests = _tests_of(project_root, row.test_id)
        ids.update(tests if tests else (row.test_id,))
    return tuple(sorted(ids))


# -- check -----------------------------------------------------------------

def _walk(project_root: Path) -> tuple[set[str], list[str], bool]:
    """Entries below ``tests_archive/``: (regular files, bad entries, too many).

    Paths are archive-relative (original paths). Links are never followed.
    """
    base = Path(project_root) / ARCHIVE_DIR
    regular: set[str] = set()
    bad: list[str] = []
    seen = 0
    stack = [""]
    while stack:
        prefix = stack.pop()
        try:
            with os.scandir(base / prefix if prefix else base) as handle:
                entries = sorted(handle, key=lambda entry: entry.name)
        except OSError:
            if prefix:
                bad.append(prefix)  # a directory that cannot be listed is not trusted
            continue
        for entry in entries:
            seen += 1
            if seen > ARCHIVE_MAX_ENTRIES:
                return regular, bad, True
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError:
                bad.append(rel)
                continue
            if stat.S_ISDIR(mode):
                stack.append(rel)
            elif stat.S_ISREG(mode):
                regular.add(rel)
            else:
                bad.append(rel)
    return regular, bad, False


def check(project_root: Path, archive: Archive | None, *,
          failed: Collection[str] = ()) -> tuple[str, ...]:
    """Violations V1-V7 of design 2.2, sorted. ``None`` archive is valid."""
    if archive is None:
        return ()
    root = Path(project_root)
    regular, bad, too_many = _walk(root)
    violations: set[str] = set()
    for rel in bad:
        violations.add(f"archive entry is not a regular file: {rel}")
    if too_many:
        violations.add("archive holds too many files")
    tests_by_file: dict[str, tuple[str, ...] | None] = {}
    for rel in regular:
        name = rel.rsplit("/", 1)[-1]
        if rel == ARCHIVE_FILE:
            continue
        if name == "conftest.py":
            violations.add(f"conftest.py must stay out of the archive: {rel}")
        elif _is_test_file(name):
            tests_by_file[rel] = _tests_of(root, rel)
    row_ids = tuple(row.test_id for row in archive.rows)
    file_rows = {row_id for row_id in row_ids if "::" not in row_id}
    for row_id in row_ids:
        path = _file_of(row_id)
        if path not in regular:
            violations.add(f"row has no archived file: {row_id}")
            continue
        tests = tests_by_file.get(path)
        if "::" in row_id and tests is not None \
                and not any(_claims_id(row_id, test) for test in tests):
            violations.add(f"row names no test in its file: {row_id}")
    for path, tests in tests_by_file.items():
        if not tests:
            if path not in file_rows:
                violations.add(f"archived file has no row: {path}")
            continue
        if path in file_rows:
            continue
        for test in tests:
            if not any(_claims_id(row_id, test) for row_id in row_ids):
                violations.add(f"archived test has no row: {test}")
    for item in failed:
        if not isinstance(item, str):
            continue
        function_id = C.selection_function_id(item)
        if any(_claims_id(row_id, function_id) for row_id in row_ids):
            violations.add(f"archived test failed in this session: {function_id}")
    for row in archive.rows:
        if row.covering is None:
            continue
        path = _file_of(row.covering)
        if is_archive_path(path) or not _is_regular(root / path):
            violations.add(f"covering test is not in the suite: {row.covering}")
    return tuple(sorted(violations))
