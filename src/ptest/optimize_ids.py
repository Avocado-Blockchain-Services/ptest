"""Test-id grammars of ``ptest optimize``, one rule set per runner (spec 0.11.0, R10, R18).

A leaf module: only the standard library and ``contracts``. ``archive.py``
and ``executability.py`` import from here; nothing here imports them, so no
import cycle is possible (design D1).

The pytest rules give the same result as 0.10.0's ``archive.py`` for every
input (design D2); the two copies exist side by side until the archive port
deletes its private copies.
"""
from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from dataclasses import replace as dataclasses_replace

from . import contracts as C

ARCHIVE_DIR = "tests_archive"
ID_MAX_CHARS = 1024
VITEST_SEPARATOR = " > "
VITEST_TEST_FILE_RE = re.compile(r"\.(test|spec)\.(ts|tsx|js|jsx|mts|cts|mjs|cjs)$")

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SEGMENT_BAD = re.compile(r"[\s|:\[\]\\/\x00-\x1f\x7f]")
_LEFT_SLOW_PYTEST = re.compile(r"- (\S+) left-slow: (.*)")
_VITEST_LEFT_SLOW_SEP = " left-slow: "


@dataclass(frozen=True, slots=True)
class IdRules:
    runner: str                                              # "pytest" | "vitest" | "jest"
    rows_are_files: bool                                     # vitest True (R10.1)
    file_of: Callable[[str], str]                            # test id -> project-relative file
    function_id: Callable[[str], str]                        # pytest: strip params; vitest: identity
    claims: Callable[[str, str], bool]                       # (row or left-slow id, function id) -> covered
    row_id_problem: Callable[[str], str | None]              # ARCHIVE.md row id -> error text or None
    valid_ref_id: Callable[[str], bool]                      # duplicate-of / covering test id
    split_left_slow: Callable[[str], tuple[str, str] | None]  # rstripped line -> (id, reason)
    is_test_file: Callable[[str], bool]                      # base name -> test file
    entry_violation: Callable[[str, frozenset[str]], str | None]
    tests_in_file: Callable[[bytes, str], tuple[str, ...] | None]
    # duplicate-of / covering id -> what is wrong past "unsafe", or None
    ref_id_detail: Callable[[str], str | None] = lambda _text: None


# ------------------------------------------------------------------ pytest


def _pytest_is_archive_path(rel: str) -> bool:
    return rel == ARCHIVE_DIR or rel.startswith(ARCHIVE_DIR + "/")


def _pytest_valid_id(text: str) -> bool:
    if not text or len(text) > ID_MAX_CHARS:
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
    return not _pytest_is_archive_path(file)


def _pytest_row_id_problem(test_id: str) -> str | None:
    if _pytest_valid_id(test_id):
        return None
    return "row id is not a safe test id"


_PARAM = re.compile(r"\[[^\s\x00-\x1f\x7f]{1,512}\]")


def _pytest_left_slow_id_ok(text: str) -> bool:
    """A function id, or one parametrized node id as the speed table prints it
    (``a/test_x.py::test_y[p-1]``): the agent copies the id it was shown."""
    if _pytest_valid_id(text):
        return True
    base = C.selection_function_id(text)
    return (base != text and "::" in base and _pytest_valid_id(base)
            and len(text) <= ID_MAX_CHARS
            and _PARAM.fullmatch(text[len(base):]) is not None)


def _pytest_split_left_slow(line: str) -> tuple[str, str] | None:
    found = _LEFT_SLOW_PYTEST.fullmatch(line.rstrip())
    if found is None or not _pytest_left_slow_id_ok(found.group(1)):
        return None
    return found.group(1), found.group(2)


def _pytest_is_test_file(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _pytest_entry_violation(rel: str, _test_files: frozenset[str]) -> str | None:
    if rel.rsplit("/", 1)[-1] == "conftest.py":
        return f"conftest.py must stay out of the archive: {rel}"
    return None


def _pytest_tests_in_file(raw: bytes, original: str) -> tuple[str, ...] | None:
    try:
        tree = ast.parse(raw, filename=original)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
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


PYTEST_RULES = IdRules(
    runner="pytest",
    rows_are_files=False,
    file_of=lambda test_id: test_id.split("::", 1)[0],
    function_id=C.selection_function_id,
    claims=lambda row_id, function_id: (
        function_id == row_id or function_id.startswith(row_id + "::")),
    row_id_problem=_pytest_row_id_problem,
    valid_ref_id=_pytest_valid_id,
    split_left_slow=_pytest_split_left_slow,
    is_test_file=_pytest_is_test_file,
    entry_violation=_pytest_entry_violation,
    tests_in_file=_pytest_tests_in_file,
)


# ------------------------------------------------------------------ vitest


def _vitest_valid_file_id(text: object) -> bool:
    if not isinstance(text, str) or not 1 <= len(text) <= ID_MAX_CHARS:
        return False
    if text.startswith("/") or "\\" in text:
        return False
    segments = text.split("/")
    if any(not part or part in (".", "..") or _SEGMENT_BAD.search(part)
           for part in segments):
        return False
    if segments[0] in (ARCHIVE_DIR, "node_modules"):
        return False
    return bool(VITEST_TEST_FILE_RE.search(segments[-1]))


def _vitest_row_id_problem(test_id: str) -> str | None:
    if _vitest_valid_file_id(test_id):
        return None
    if VITEST_SEPARATOR in test_id and _vitest_valid_file_id(
            test_id.split(VITEST_SEPARATOR, 1)[0]):
        return "row must be a test file for this runner"
    return "row id is not a safe test id"


def _vitest_ref_id_detail(text: str) -> str | None:
    """Why a duplicate-of / covering id is refused, when the path itself is safe."""
    if VITEST_SEPARATOR in text and _vitest_valid_file_id(
            text.split(VITEST_SEPARATOR, 1)[0]):
        return "must be a test file for this runner"
    if isinstance(text, str) and _vitest_valid_file_id(text + ".test.ts"):
        return "must be a *.test.* or *.spec.* file"
    return None


def _vitest_split_left_slow(line: str) -> tuple[str, str] | None:
    if not line.startswith("- "):
        return None
    rest = line[2:]
    head, sep, reason = rest.partition(_VITEST_LEFT_SLOW_SEP)
    if not sep or not head:
        return None
    file_part, file_sep, titles = head.partition(VITEST_SEPARATOR)
    if not file_sep:
        if not _vitest_valid_file_id(head):
            return None
        return head, reason
    if not _vitest_valid_file_id(file_part):
        return None
    if not 1 <= len(titles) <= ID_MAX_CHARS or not titles.isprintable():
        return None
    return head, reason


def _vitest_is_test_file(name: str) -> bool:
    return bool(VITEST_TEST_FILE_RE.search(name))


def _vitest_entry_violation(rel: str, test_files: frozenset[str]) -> str | None:
    base = rel.rsplit("/", 1)[-1]
    if _vitest_is_test_file(base):
        return None
    directory, sep, _ = rel.rpartition("/")
    if sep and (directory == "__snapshots__" or directory.endswith("/__snapshots__")):
        parent = "" if directory == "__snapshots__" else directory[: -len("/__snapshots__")]
        stem = base[:-len(".snap")] if base.endswith(".snap") else None
        if stem is not None:
            wanted = f"{parent}/{stem}" if parent else stem
            if wanted in test_files:
                return None
    elif not sep and base.endswith(".snap"):
        stem = base[:-len(".snap")]
        if stem in test_files:
            return None
    return f"archive entry is not a test file: {rel}"


def _vitest_tests_in_file(_raw: bytes, _original: str) -> tuple[str, ...] | None:
    return None


VITEST_RULES = IdRules(
    runner="vitest",
    rows_are_files=True,
    file_of=lambda test_id: test_id.split(VITEST_SEPARATOR, 1)[0],
    function_id=lambda test_id: test_id,
    claims=lambda row_id, function_id: (
        function_id == row_id or function_id.startswith(row_id + VITEST_SEPARATOR)),
    row_id_problem=_vitest_row_id_problem,
    valid_ref_id=_vitest_valid_file_id,
    split_left_slow=_vitest_split_left_slow,
    is_test_file=_vitest_is_test_file,
    entry_violation=_vitest_entry_violation,
    tests_in_file=_vitest_tests_in_file,
    ref_id_detail=_vitest_ref_id_detail,
)


def vitest_test_id(file: str, titles: Sequence[str]) -> str:
    """R6.2: file, then every title with each run of whitespace folded to one
    space, joined with ``' > '``, cut to ``ID_MAX_CHARS`` characters."""
    folded = [re.sub(r"\s+", " ", title) for title in titles]
    return VITEST_SEPARATOR.join([file, *folded])[:ID_MAX_CHARS]


# ------------------------------------------------------------------ jest (J12.1, J18.3, J21.1)

JEST_TEST_FILE_RE = VITEST_TEST_FILE_RE          # the same compiled object (J12.1 name pattern)
JEST_TEST_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")


def is_jest_test_path(rel: str) -> bool:
    """J12.1: the name pattern on the base name, or a test extension file with a
    ``__tests__`` directory segment above it. Pure string check, no filesystem."""
    if not isinstance(rel, str) or not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    if bool(JEST_TEST_FILE_RE.search(base)):
        return True
    if not any(base.endswith(ext) for ext in JEST_TEST_EXTENSIONS):
        return False
    segments = rel.split("/")[:-1]
    return "__tests__" in segments


JEST_RULES = dataclasses_replace(VITEST_RULES, runner="jest")   # rows = files matching the NAME pattern only (J21.1)


def jest_test_id(file: str, titles: Sequence[str]) -> str:
    return vitest_test_id(file, titles)          # J18.3
