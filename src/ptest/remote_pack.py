"""Source pack and run directory for a remote full run (base spec section 3).

``list_sources`` snapshots which files a remote task may see: git-tracked plus
untracked-not-ignored files under the project root (a monorepo child also
gets the root ``.ptest.toml`` and its out-of-child ``full_triggers``). It
never lists ``.env`` files, ignored files, ``.git``, gitlinks, ``.venv``,
``node_modules``, devices, FIFOs or sockets. ``write_pack`` writes one
deterministic PAX tar of that listing; ``fresh`` proves the tree did not
change meanwhile. The run directory holds only ``source.tar`` (and the owner
record) and is removed at run end; a crashed owner's directory is reclaimed
only on the scheduler's pid + birth-time proof, never by age.

Git, path validation and bounds are the existing ``source`` helpers; the
process-liveness proof is ``scheduler._observe_process``/``_proven_gone``.
"""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import posixpath
import secrets
import shutil
import stat
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import contracts as C
from . import files as safe_files
from . import platform, scheduler, source

REMOTE_DIRNAME = "remote"
TAR_NAME = "source.tar"
OWNER_NAME = "owner.json"

_PHASE = "remote"
_EXCLUDED_PARTS = frozenset({".git", ".venv", "node_modules"})
_GIT_FAILURE = "remote runs need a readable local Git checkout"
_UNSAFE_GIT_PATH = "unsafe Git path"


class ChangedDuringRun(Exception):
    """An entry changed between listing and packing (exit 70, never exit 2)."""


@dataclass(frozen=True, kw_only=True)
class Entry:
    member: str   # archive member: Git-root-relative POSIX
    path: str     # project-relative, or "../x" for a monorepo root input
    kind: str     # "regular" | "symlink"
    stamp: tuple  # (st_dev, st_ino, st_mode, st_size, st_mtime_ns, st_ctime_ns)


@dataclass(frozen=True, kw_only=True)
class Listing:
    root: Path
    files: tuple[str, ...]
    entries: tuple[Entry, ...]
    #: Where members live on disk. None means ``root`` (single repository);
    #: a monorepo child lists from its enclosing Git root. Not part of
    #: equality: ``root`` plus the entries already identify the listing.
    git_root: Path | None = field(default=None, compare=False)


@dataclass(frozen=True, kw_only=True)
class RunDir:
    run_id: str
    path: Path


@dataclass(frozen=True, kw_only=True)
class Pack:
    tar_path: Path
    sha256: str
    members: int


def _problem(code: str, message: str) -> C.Problem:
    return C.Problem(code=code, message=message, phase=_PHASE, retryable=False)


def _stamp(info: os.stat_result) -> tuple:
    return source._stamp(info)


def _excluded(git_path: str) -> bool:
    return bool(_EXCLUDED_PARTS & set(git_path.split("/"))) or source.is_env_style(git_path)


def _lstat(base: Path, rel: str) -> os.stat_result | None:
    """Lstat one path under ``base`` without following any link; None if gone."""
    root_fd = parent_fd = None
    try:
        parts = safe_files._split_relative(rel)
        root_fd = safe_files._open_dir(base)
        parent_fd = safe_files._walk_to_parent(root_fd, parts)
        return os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except C.Problem as exc:
        if exc.code == "state-unavailable":   # a parent component vanished
            return None
        raise _problem("unsafe-path", f"{rel} is not reachable without following a link") from None
    finally:
        if parent_fd is not None and parent_fd != root_fd:
            safe_files._close_quietly(parent_fd)
        safe_files._close_quietly(root_fd)


def _link_target(path: str, target: str) -> None:
    """Refuse a link that leaves the project or reaches an excluded path."""
    if path.startswith("../"):
        raise _problem("unsafe-path", f"{path} is a symlink outside the project root")
    try:
        target.encode("utf-8")
    except UnicodeError:
        raise _problem("unsafe-path", f"{path} has a symlink target that is not valid UTF-8") from None
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    if (target.startswith("/") or resolved == ".." or resolved.startswith("../")
            or _EXCLUDED_PARTS & set(resolved.split("/")) or source.is_env_style(resolved)):
        raise _problem("unsafe-path", f"{path} is a symlink to a path that is not packed ({target})")


def _scope(root: Path, config: C.Config, scan: source._Scan):
    top = source._git(root, scan, "rev-parse", "--show-toplevel").rstrip(b"\n")
    git_root = Path(os.fsdecode(top))
    if os.path.realpath(git_root) == os.path.realpath(root):
        return root, None, (), ()
    scoped = source._child_scope(root, top, config.selection)
    if scoped is None:
        raise source._Unavailable("Git root does not match checkout")
    return scoped


def list_sources(config: C.Config) -> Listing:
    root = (config.checkout.root if config.checkout
            else (config.config_path.parent if config.config_path else None))
    if root is None:
        raise _problem("invalid-config", _GIT_FAILURE)
    root = Path(root)
    try:
        return _list(config, root)
    except source._Unavailable as exc:
        if exc.reason.code == "scan-limit":
            raise _problem("scan-limit", "the source tree is over the input bounds") from None
        if str(exc.reason.message) == _UNSAFE_GIT_PATH:
            raise _problem("unsafe-path", "Git lists a path ptest refuses to pack") from None
        raise _problem("invalid-config", _GIT_FAILURE) from None
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        raise _problem("invalid-config", _GIT_FAILURE) from None


def _list(config: C.Config, root: Path) -> Listing:
    scan = source._Scan(time.monotonic() + source._TIMEOUT_S)
    git_root, prefix, pathspec, triggers = _scope(root, config, scan)
    spec = ("--", *pathspec) if pathspec else ()
    staged = source._index(source._git(git_root, scan, "ls-files", "--stage", "-v", "-z", *spec))
    untracked = []
    for record in source._records(source._git(
            git_root, scan, "ls-files", "--others", "--exclude-standard", "-z", *spec)):
        if not record.endswith(b"/"):          # a nested repository is listed as "dir/"
            untracked.append(source._path(record))
    candidates = sorted({path for path, (mode, _) in staged.items() if mode != 0o160000}
                        | set(untracked))
    if len(candidates) > source._MAX_FILES:
        raise source._Unavailable("input file count limit exceeded", "scan-limit")
    entries, total = [], 0
    for git_path in candidates:
        scan.remaining()
        if _excluded(git_path):
            continue
        path = source._scope_path(prefix, triggers, git_path)
        if path is None:
            continue
        info = _lstat(git_root, git_path)
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode):
            kind = "symlink"
            _link_target(path, _read_link(git_root, git_path))
        elif stat.S_ISREG(info.st_mode):
            kind = "regular"
            if info.st_size > source._MAX_FILE_BYTES:
                raise source._Unavailable("input file size limit exceeded", "scan-limit")
            total += info.st_size
            if total > source._MAX_TOTAL_BYTES:
                raise source._Unavailable("input byte limit exceeded", "scan-limit")
        else:
            continue                            # directory, device, FIFO, socket
        entries.append(Entry(member=git_path, path=path, kind=kind, stamp=_stamp(info)))
    entries.sort(key=lambda entry: entry.member)
    files = tuple(sorted(entry.path for entry in entries if not entry.path.startswith("../")))
    return Listing(root=root, files=files, entries=tuple(entries),
                   git_root=None if git_root == root else git_root)


def _read_link(base: Path, member: str) -> str:
    try:
        return os.fsdecode(source._readlink_target(base, member))
    except (C.Problem, OSError):
        raise _problem("unsafe-path", f"{member} is not reachable without following a link") from None


def fresh(config: C.Config, listing: Listing) -> bool:
    try:
        return list_sources(config) == listing
    except Exception:  # noqa: BLE001 - any failure to re-list means "not proven fresh"
        return False


def _info(entry: Entry, *, kind: bytes) -> tarfile.TarInfo:
    info = tarfile.TarInfo(entry.member)
    info.type, info.mtime, info.uid, info.gid, info.uname, info.gname = kind, 0, 0, 0, "", ""
    return info


def _check_member(member: str) -> None:
    parts = member.split("/")
    if (not member or member.startswith("/") or any(part in ("", ".", "..") for part in parts)
            or "\0" in member):
        raise _problem("unsafe-path", f"refusing archive member name {member!r}")


def _add_regular(archive: tarfile.TarFile, base: Path, entry: Entry) -> None:
    try:
        with source._opened(base, entry.member) as (fd, info):
            if _stamp(info) != entry.stamp:
                raise ChangedDuringRun(entry.member)
            tar_info = _info(entry, kind=tarfile.REGTYPE)
            tar_info.size = info.st_size
            tar_info.mode = 0o755 if info.st_mode & 0o111 else 0o644
            with io.FileIO(fd, "rb", closefd=False) as handle:
                archive.addfile(tar_info, handle)
            if _stamp(os.fstat(fd)) != entry.stamp:
                raise ChangedDuringRun(entry.member)
    except ChangedDuringRun:
        raise
    except (source._Unavailable, FileNotFoundError, NotADirectoryError, tarfile.TarError) as exc:
        raise ChangedDuringRun(entry.member) from exc
    except C.Problem as exc:
        raise ChangedDuringRun(entry.member) from exc
    except OSError as exc:
        if exc.errno is None:   # tarfile: "unexpected end of data" (file truncated while read)
            raise ChangedDuringRun(entry.member) from exc
        if exc.errno in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
            raise ChangedDuringRun(entry.member) from exc
        raise _problem("unsafe-path", f"cannot read {entry.path}") from exc


def _lstat_changed(base: Path, entry: Entry) -> os.stat_result | None:
    """``_lstat`` for an entry already listed: a refusal now means the tree changed."""
    try:
        return _lstat(base, entry.member)
    except C.Problem as exc:
        raise ChangedDuringRun(entry.member) from exc


def _add_symlink(archive: tarfile.TarFile, base: Path, entry: Entry) -> None:
    info = _lstat_changed(base, entry)
    if info is None or _stamp(info) != entry.stamp:
        raise ChangedDuringRun(entry.member)
    try:
        target = _read_link(base, entry.member)
    except C.Problem:
        raise ChangedDuringRun(entry.member) from None
    _link_target(entry.path, target)
    tar_info = _info(entry, kind=tarfile.SYMTYPE)
    tar_info.linkname, tar_info.mode = target, 0o777
    archive.addfile(tar_info)
    again = _lstat_changed(base, entry)
    if again is None or _stamp(again) != entry.stamp:
        raise ChangedDuringRun(entry.member)


def write_pack(listing: Listing, run_dir: RunDir) -> Pack:
    base = listing.git_root or listing.root
    tar_path = run_dir.path / TAR_NAME
    for entry in listing.entries:
        _check_member(entry.member)
        if entry.path.startswith("../") and entry.kind != "regular":
            raise _problem("unsafe-path", f"{entry.path} is a symlink outside the project root")
    try:
        tar_path.unlink()
    except FileNotFoundError:
        pass
    done = False
    try:
        fd = os.open(tar_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            with tarfile.open(fileobj=handle, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for entry in listing.entries:
                    if entry.kind == "symlink":
                        _add_symlink(archive, base, entry)
                    else:
                        _add_regular(archive, base, entry)
        digest = hashlib.sha256()
        with open(tar_path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        done = True
        return Pack(tar_path=tar_path, sha256=digest.hexdigest(), members=len(listing.entries))
    finally:
        if not done:
            try:
                tar_path.unlink()
            except OSError:
                pass


def _remote_root(domain: C.DomainPaths) -> Path:
    return safe_files.ensure_private_dir(domain.root, REMOTE_DIRNAME)


def create_run_dir(domain: C.DomainPaths) -> RunDir:
    remote = _remote_root(domain)
    reclaim_dead(domain)
    run_id = secrets.token_hex(16)
    path = safe_files.ensure_private_dir(remote, run_id)
    identity = platform.process_identity(os.getpid())
    owner = {"version": 1, "pid": os.getpid(), "birth": identity.birth if identity else None}
    try:
        safe_files.create_exclusive(path, OWNER_NAME, json.dumps(owner).encode("utf-8"))
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return RunDir(run_id=run_id, path=path)


def _owner_is_dead(directory: Path) -> bool:
    try:
        raw = safe_files.read_regular(directory, OWNER_NAME, 4096)
        owner = json.loads(raw)
    except (C.Problem, OSError, ValueError):
        return False
    if (not isinstance(owner, dict) or owner.get("version") != 1
            or set(owner) != {"version", "pid", "birth"}):
        return False
    pid, birth = owner["pid"], owner["birth"]
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if birth is not None and (isinstance(birth, bool) or not isinstance(birth, (int, float))):
        return False
    observed, absent = scheduler._observe_process(pid)
    if birth is None:
        return absent          # no birth recorded: only an ESRCH absence proves death
    return scheduler._proven_gone(observed, absent, float(birth))


def reclaim_dead(domain: C.DomainPaths) -> int:
    reclaimed = 0
    try:
        remote = domain.root / REMOTE_DIRNAME
        names = sorted(os.listdir(remote))
    except OSError:
        return 0
    for name in names:
        try:
            directory = remote / name
            if not stat.S_ISDIR(os.lstat(directory).st_mode):   # never a link or stray file
                continue
            if _owner_is_dead(directory):
                shutil.rmtree(directory)
                reclaimed += 1
        except Exception:  # noqa: BLE001 - reclaim is best effort and never raises
            continue
    return reclaimed


def remove_run_dir(run_dir: RunDir) -> None:
    try:
        if stat.S_ISDIR(os.lstat(run_dir.path).st_mode):
            shutil.rmtree(run_dir.path, ignore_errors=True)
    except Exception:  # noqa: BLE001 - idempotent and never raises
        pass
