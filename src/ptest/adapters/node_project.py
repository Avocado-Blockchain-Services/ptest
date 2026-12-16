"""Shared Node project readers for the vitest and jest adapters (J21.3).

Moved verbatim from ``adapters/vitest.py``. Behaviour is identical; only the
messages lose the word "Vitest" through the ``runner`` parameter.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from ptest import contracts as C

CONFIG_MAX_BYTES = 256 * 1024
_VERSION_MAX_BYTES = 65536
_VERSION_RE = re.compile(r"^(\d+)\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]*)?$")
_PACKAGE_RE = re.compile(r"^(@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+$")


class Unknown(Exception):
    """A setting ptest cannot read statically."""


_Unknown = Unknown


def _problem(code: str, message: str) -> C.Problem:
    return C.Problem(code=code, message=message, phase="execution")


def package_version(root: Path, package: str) -> str | None:
    """Version string of the project-local ``package``, or None when unknown.

    The package manifest itself must be a regular file (never a symlink) of
    bounded size; a symlinked package directory (pnpm) is fine.
    """
    if (not isinstance(package, str) or not package or "\x00" in package
            or _PACKAGE_RE.fullmatch(package) is None):
        return None
    if any(part in (".", "..") for part in package.split("/")):
        return None
    path = root / "node_modules" / package / "package.json"
    try:
        stamp = os.lstat(path)
        if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > _VERSION_MAX_BYTES:
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            data = json.loads(stream.read(_VERSION_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def major_of(version: str | None) -> int | None:
    """Major version of a version string, or None when unknown."""
    match = _VERSION_RE.match(version) if isinstance(version, str) else None
    return int(match.group(1)) if match else None


def _require_node_launcher(launcher: tuple[str, ...], *, runner: str = "Vitest") -> None:
    """Accept a direct ``node`` PATH lookup or exactly one absolute node path."""
    if len(launcher) != 1:
        raise _problem("native-config-invalid", f"{runner} execution requires one direct Node launcher")
    executable = launcher[0]
    candidate = Path(executable)
    if executable != "node" and not (candidate.is_absolute() and candidate.name in {"node", "node.exe"}):
        raise _problem("native-config-invalid", f"{runner} execution requires a direct Node launcher")


def _read_config(root: Path, name: str) -> str | None:
    path = root / name
    try:
        stamp = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Unknown(name) from exc
    if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > CONFIG_MAX_BYTES:
        raise Unknown(name)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            return stream.read(CONFIG_MAX_BYTES + 1).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Unknown(name) from exc


def _strip_comments(text: str) -> str:
    """Drop JS comments outside string and template literals.

    Globs such as ``'tests/*.test.js'`` hold ``/*`` and ``*/`` inside
    strings; a comment regex would pair them and delete real settings in
    between. Unterminated strings or comments (e.g. a regex literal holding
    a quote) are unknown, never guessed.
    """
    out: list[str] = []
    index, length = 0, len(text)
    while index < length:
        char = text[index]
        if char in "'\"`":
            end = index + 1
            while end < length and text[end] != char:
                end += 2 if text[end] == "\\" else 1
            if end >= length:
                raise Unknown("unterminated string")
            out.append(text[index:end + 1])
            index = end + 1
        elif text.startswith("//", index) and not (index and text[index - 1] == "\\"):
            # A "//" right after a backslash ends a regex literal such as
            # /^https?:\/\//; it is code, not a comment.
            end = text.find("\n", index)
            index = length if end < 0 else end
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                raise Unknown("unterminated comment")
            out.append(" ")
            index = end + 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _project_root(config: C.Config, *, runner: str = "Vitest") -> Path:
    if config.checkout is not None:
        return config.checkout.root
    if config.config_path is not None:
        return config.config_path.parent
    raise _problem("native-config-invalid", f"{runner} configuration has no project root")
