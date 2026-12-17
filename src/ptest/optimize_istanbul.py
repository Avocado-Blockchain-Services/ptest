"""Shared istanbul coverage reducer of ``ptest optimize`` (spec J19.2).

``coverage-final.json`` from either Jest provider (and from vitest) holds the
istanbul shape: absolute source paths as keys, each with a ``statementMap``
and per-statement counts in ``s``. The reducer keeps the covered line of
every non-test source file inside the project, dropping test files, the
archive, ``node_modules`` and outside keys (R7.2).

The test-file rule is a parameter: vitest passes ``VITEST_RULES.is_test_file``
over the base name, jest passes ``is_jest_test_path`` over the relative path.
No adapter import, no subprocess.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from . import optimize_coverage as cov
from .optimize_ids import ARCHIVE_DIR

MAX_RAW_BYTES = 64 * 1024 * 1024


def _refuse_constant(_constant: str) -> object:
    raise ValueError("non-finite number")


def relative_source(key: object, root: str, *, is_test: Callable[[str], bool]) -> str | None:
    """Project-relative path for a coverage key, or None to leave it out.

    Drops non-string, empty, backslash, NUL and over-4096 keys, ``..``
    segments, keys outside ``root``, and first segments naming the archive
    or ``node_modules``; ``is_test`` gets the project-relative path.
    """
    if (not isinstance(key, str) or not key or "\\" in key or "\x00" in key
            or len(key) > 4096):
        return None
    if key.startswith("/"):
        if ".." in key.split("/"):
            return None
        if key == root or not key.startswith(root + "/"):
            return None
        rel = key[len(root) + 1:]
    else:
        if ".." in key.split("/"):
            return None
        rel = key
    if not rel:
        return None
    first = rel.split("/", 1)[0]
    if first in (ARCHIVE_DIR, "node_modules"):
        return None
    if is_test(rel):
        return None
    return rel


def merge_lines(numbers: list[int]) -> tuple[tuple[int, int], ...]:
    """Merge covered line numbers into sorted, disjoint ``(start, end)`` runs."""
    out: list[tuple[int, int]] = []
    for number in sorted(set(numbers)):
        if out and out[-1][1] + 1 == number:
            out[-1] = (out[-1][0], number)
        else:
            out.append((number, number))
    return tuple(out)


def reduce_lines(raw: bytes, root: Path, *, is_test: Callable[[str], bool]) -> cov.Lines:
    """Covered lines of the non-test sources under ``root``.

    Raises ``optimize_coverage.CoverageDataError`` (or ValueError) on bad
    input, with the same messages as the 0.11 vitest reducer.
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise cov.CoverageDataError("coverage report is not bytes")
    if len(raw) > MAX_RAW_BYTES:
        raise cov.CoverageDataError("coverage report is larger than 64 MiB")
    try:
        doc = json.loads(bytes(raw).decode("utf-8"),
                         parse_constant=_refuse_constant)
    except (UnicodeError, ValueError, RecursionError, MemoryError):
        raise cov.CoverageDataError("coverage report is not valid UTF-8 JSON") from None
    if not isinstance(doc, dict):
        raise cov.CoverageDataError("coverage report has no per-file object")
    root_text = str(Path(root))
    if (not root_text.startswith("/") or ".." in root_text.split("/")):
        raise cov.CoverageDataError("project root is not an absolute path")
    merged: dict[str, list[int]] = {}
    for key, entry in doc.items():
        rel = relative_source(key, root_text, is_test=is_test)
        if rel is None:
            continue
        if not isinstance(entry, dict):
            raise cov.CoverageDataError("coverage file entry is malformed")
        statement_map = entry.get("statementMap")
        counts = entry.get("s")
        if not isinstance(statement_map, dict) or not isinstance(counts, dict):
            raise cov.CoverageDataError("coverage file entry is malformed")
        for sid, count in counts.items():
            if isinstance(count, bool) or not isinstance(count, int):
                raise cov.CoverageDataError("coverage count is malformed")
            if count <= 0:
                continue
            claim = statement_map.get(sid)
            if not isinstance(claim, dict):
                raise cov.CoverageDataError("coverage statement is malformed")
            start = claim.get("start")
            if not isinstance(start, dict):
                raise cov.CoverageDataError("coverage statement is malformed")
            line = start.get("line")
            if (isinstance(line, bool) or not isinstance(line, int)
                    or not 1 <= line <= cov.MAX_LINE):
                raise cov.CoverageDataError("coverage line is out of bounds")
            merged.setdefault(rel, []).append(line)
    lines: cov.Lines = {path: merge_lines(merged[path]) for path in sorted(merged)}
    cov.encode_lines(lines, commit="0" * 40)
    return lines
