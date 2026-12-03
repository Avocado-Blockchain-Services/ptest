"""Is a project's own `.ptest.toml` change only a `full_triggers` edit? (0.7.6 G1)

A change to `.ptest.toml` forces the full suite because it can change how
tests run. `[selection] full_triggers` cannot: it only names paths that
force a full suite. When the working-tree file and the same file at the
reference commit are equal after removing that one key, the planner may drop
the file from the changed set and match the remaining paths against the old
and the new triggers together.

Fail closed: anything this module cannot prove returns None, and the caller
keeps the byte-level trigger (spec N1-N4). Never raises.
"""
from __future__ import annotations

import copy
import os
import stat
import tomllib
from pathlib import Path

from . import monorepo

CONFIG_NAME = ".ptest.toml"
MAX_CONFIG_BYTES = 1024 * 1024
_HEX = frozenset("0123456789abcdef")


def _valid_sha(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 40
            and all(char in _HEX for char in value))


def config_relpath(top: Path, project_root: Path) -> str | None:
    """Git-top-relative path of the project's own config, or None."""
    try:
        prefix = Path(project_root).resolve().relative_to(
            Path(top).resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    return CONFIG_NAME if prefix in ("", ".") else f"{prefix}/{CONFIG_NAME}"


def _read_working(path: Path) -> bytes | None:
    """Bytes of a regular, non-symlink file of at most MAX_CONFIG_BYTES."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            piece = os.read(fd, 65536)
            if not piece:
                break
            total += len(piece)
            if total > MAX_CONFIG_BYTES:
                return None
            chunks.append(piece)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _read_committed(top: Path, sha: str, rel: str) -> bytes | None:
    """The blob of ``rel`` at ``sha``; None when absent, not a blob or large."""
    kind = monorepo._git_blob(top, "cat-file", "-t", f"{sha}:{rel}")
    if kind is None or kind.strip() != b"blob":
        return None
    size = monorepo._git_blob(top, "cat-file", "-s", f"{sha}:{rel}")
    try:
        if size is None or int(size.strip()) > MAX_CONFIG_BYTES:
            return None
    except ValueError:
        return None
    return monorepo._git_blob(top, "cat-file", "blob", f"{sha}:{rel}")


def _parse(raw: bytes) -> dict | None:
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _same(left: object, right: object) -> bool:
    """Type-strict equality: ``true`` is not ``1`` and ``1`` is not ``1.0``."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return (left.keys() == right.keys()
                and all(_same(left[key], right[key]) for key in left))
    if isinstance(left, list):
        return (len(left) == len(right)
                and all(_same(a, b) for a, b in zip(left, right)))
    return left == right


def _without_triggers(data: dict) -> tuple[dict, object]:
    """(table without selection.full_triggers, the removed value or None)."""
    stripped = copy.deepcopy(data)
    removed = None
    selection = stripped.get("selection")
    if isinstance(selection, dict):
        removed = selection.pop("full_triggers", None)
        if not selection:
            del stripped["selection"]
    return stripped, removed


def prior_triggers(top, project_root, reference_sha: str | None, *,
                   dirty_at_reference: frozenset = frozenset()
                   ) -> tuple[str, ...] | None:
    """The reference commit's ``full_triggers`` when the project's own config
    differs from it at most in that key (comments and layout included).

    ``dirty_at_reference`` holds Git-top-relative paths that were dirty at a
    last-green point: such a file's content at that point is not the
    committed blob, so it cannot be compared. Returns None (keep the full
    trigger) for anything that cannot be proven.
    """
    try:
        return _prior_triggers(Path(top), Path(project_root), reference_sha,
                               frozenset(dirty_at_reference))
    except Exception:
        return None


def _prior_triggers(top: Path, project_root: Path, sha: str | None,
                    dirty: frozenset) -> tuple[str, ...] | None:
    if not _valid_sha(sha):
        return None
    rel = config_relpath(top, project_root)
    if rel is None or rel in dirty:
        return None
    new_raw = _read_working(project_root / CONFIG_NAME)
    old_raw = _read_committed(top, sha, rel)
    if new_raw is None or old_raw is None:
        return None
    new, old = _parse(new_raw), _parse(old_raw)
    if new is None or old is None:
        return None
    new_rest, _ = _without_triggers(new)
    old_rest, old_value = _without_triggers(old)
    if not _same(new_rest, old_rest):
        return None
    if old_value is None:
        return ()
    from . import config as _config
    try:
        return tuple(_config._path_sequence(old_value, project_root))
    except Exception:
        return None
