"""Remote source pack and run directory (base spec section 3, M6, acceptance 4).

Oracles: base spec section 3 (what is packed, what is never packed, symlink
rules, freshness, bounds), amendment M6 (run directory, dead-owner reclaim on
pid + birth proof only), and invariants (determinism, member-name shape).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import remote_pack as RP
from ptest import source
from support import git, init_git_repo, write_file


def _config(case, root, **selection):
    checkout = C.CheckoutIdentity(project_id="ab" * 16, checkout_id="cd" * 16, root=root)
    config = case.config(checkout=checkout)
    if selection:
        policy = C.SelectionPolicy(
            enabled=False, closed_inputs=False, input_roots=("src", "tests"),
            full_triggers=selection.get("full_triggers", ()),
            ignored_inputs=selection.get("ignored_inputs", ()))
        config = case.config(checkout=checkout, selection=policy)
    return config


def _commit(root, message="update"):
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path):
    root = init_git_repo(tmp_path / "repo", files={
        "src/a.py": "one\n",
        "tests/test_a.py": "def test_a():\n    pass\n",
        ".gitignore": "ignored.txt\nbuild/\n",
        "run.sh": "#!/bin/sh\n",
    })
    os.chmod(root / "run.sh", 0o755)
    git(root, "update-index", "--chmod=+x", "run.sh")
    git(root, "commit", "-q", "-m", "exec")
    return root


def _members(tar_path):
    with tarfile.open(tar_path) as archive:
        return {m.name: m for m in archive.getmembers()}


def _pack(case, root, domain=None, **selection):
    domain = domain or case.domain()
    config = _config(case, root, **selection)
    listing = RP.list_sources(config)
    run_dir = RP.create_run_dir(domain)
    return config, listing, run_dir, RP.write_pack(listing, run_dir)


def _refusal(call):
    with pytest.raises(C.Problem) as raised:
        call()
    return raised.value


# --- what is packed -------------------------------------------------------

def test_packs_tracked_and_untracked_not_ignored(case, repo):
    write_file(repo / "src/new.py", "two\n")
    write_file(repo / "ignored.txt", "x")
    write_file(repo / "build/out.o", "x")
    _, listing, run_dir, pack = _pack(case, repo)
    names = set(_members(pack.tar_path))
    assert {"src/a.py", "src/new.py", "tests/test_a.py", ".gitignore", "run.sh"} <= names
    assert "ignored.txt" not in names and "build/out.o" not in names
    assert pack.members == len(names) == len(listing.entries)
    assert listing.files == tuple(sorted(names))


def test_ignored_inputs_declared_are_never_packed(case, repo):
    # base section 3: ignored files including ignored_inputs are never packed.
    write_file(repo / ".gitignore", "secret.cfg\n")
    _commit(repo)
    write_file(repo / "secret.cfg", "x")
    _, _, _, pack = _pack(case, repo, ignored_inputs=("secret.cfg",))
    assert "secret.cfg" not in _members(pack.tar_path)


@pytest.mark.parametrize("path", [
    ".env", ".env.local", "pkg/.env", "pkg/deep/.env.production",
])
def test_env_files_never_packed_tracked_or_untracked(case, repo, path):
    # base section 3: .env and .env.* at any depth, tracked or not.
    write_file(repo / path, "TOKEN=1")
    _commit(repo)
    write_file(repo / "untracked" / path, "TOKEN=2")
    _, _, _, pack = _pack(case, repo)
    names = _members(pack.tar_path)
    assert not any(n.rsplit("/", 1)[-1] == ".env" or n.rsplit("/", 1)[-1].startswith(".env.")
                   for n in names)


@pytest.mark.parametrize("path", [
    ".venv/lib/x.py", "node_modules/pkg/index.js", "pkg/node_modules/x.js",
    "pkg/.venv/y.py", ".git/hooks/pre-commit",
])
def test_dependency_trees_and_git_never_packed(case, repo, path):
    write_file(repo / path, "x")
    if not path.startswith(".git/"):
        _commit(repo)  # tracked content under these names is still never packed
    write_file(repo / "other" / path, "y")
    _, _, _, pack = _pack(case, repo)
    names = _members(pack.tar_path)
    for name in names:
        assert not {".git", ".venv", "node_modules"} & set(name.split("/")), name


def test_fifo_is_never_packed(case, repo):
    os.mkfifo(repo / "pipe")
    _, _, _, pack = _pack(case, repo)
    assert "pipe" not in _members(pack.tar_path)


def test_gitlink_and_nested_repo_never_packed(case, repo, tmp_path):
    inner = init_git_repo(tmp_path / "inner", files={"x.py": "x"})
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "vendor/sub")
    git(repo, "commit", "-q", "-m", "gitlink")
    nested = repo / "nested"
    init_git_repo(nested, files={"y.py": "y"})  # untracked nested repo
    _, _, _, pack = _pack(case, repo)
    names = set(_members(pack.tar_path))
    assert not any(n.startswith(("vendor/sub", "nested")) for n in names), names


def test_tracked_file_missing_from_worktree_is_skipped(case, repo):
    (repo / "src/a.py").unlink()
    _, listing, _, pack = _pack(case, repo)
    assert "src/a.py" not in _members(pack.tar_path)
    assert "src/a.py" not in listing.files


def test_exec_bit_kept_as_normalised_mode(case, repo):
    _, _, _, pack = _pack(case, repo)
    members = _members(pack.tar_path)
    assert members["run.sh"].mode == 0o755 and members["src/a.py"].mode == 0o644


def test_hardlink_stored_as_regular_file(case, repo):
    os.link(repo / "src/a.py", repo / "src/alias.py")
    _, _, _, pack = _pack(case, repo)
    members = _members(pack.tar_path)
    assert members["src/alias.py"].isreg() and not members["src/alias.py"].islnk()


# --- member names and determinism ----------------------------------------

def test_member_names_are_relative_normalised(case, repo):
    write_file(repo / "a b/ü.py", "x")
    _, _, _, pack = _pack(case, repo)
    for name in _members(pack.tar_path):
        assert name and not name.startswith("/")
        assert all(part not in ("", ".", "..") for part in name.split("/")), name


def test_archive_is_deterministic_and_sha_matches_bytes(case, repo):
    config, listing, _, first = _pack(case, repo)
    second_dir = RP.create_run_dir(case.domain())
    second = RP.write_pack(listing, second_dir)
    assert first.sha256 == second.sha256
    assert first.sha256 == hashlib.sha256(first.tar_path.read_bytes()).hexdigest()
    assert len(first.sha256) == 64
    members = _members(first.tar_path)
    assert all(m.mtime == 0 and m.uid == 0 and m.gid == 0 and m.uname == "" and m.gname == ""
               for m in members.values())
    assert list(members) == sorted(members)


# --- symlinks ---------------------------------------------------------

def test_safe_in_tree_symlink_stored_as_link(case, repo):
    os.symlink("a.py", repo / "src/link.py")
    _, _, _, pack = _pack(case, repo)
    member = _members(pack.tar_path)["src/link.py"]
    assert member.issym() and member.linkname == "a.py"


@pytest.mark.parametrize("name,target", [
    ("outside", "../../elsewhere/file"),   # escapes the project root
    ("absolute", "/etc/passwd"),           # absolute target
    ("settings.env", ".env"),              # into an env file
    ("dep", "../node_modules/x"),          # into excluded dependency tree
    ("src/up", "../../x"),                 # escapes from a subdirectory
    ("venv-link", ".venv/bin/python"),
    ("gitdir", ".git/config"),
])
def test_unsafe_symlink_refuses_naming_path(case, repo, name, target):
    write_file(repo / ".env", "x")
    os.symlink(target, repo / name)
    problem = _refusal(lambda: RP.list_sources(_config(case, repo)))
    assert (problem.code, problem.phase) == ("unsafe-path", "remote")
    assert name in str(problem)


def test_symlink_to_sibling_dir_within_tree_is_safe(case, repo):
    os.symlink("../tests/test_a.py", repo / "src/t.py")
    _, _, _, pack = _pack(case, repo)
    assert _members(pack.tar_path)["src/t.py"].linkname == "../tests/test_a.py"


# --- monorepo child ------------------------------------------------------

def _monorepo(tmp_path):
    root = init_git_repo(tmp_path / "mono", files={
        ".ptest.toml": "version = 2\n",
        "shared/conf.toml": "k = 1\n",
        "api/.ptest.toml": "version = 1\n",
        "api/src/a.py": "a\n",
        "api/tests/test_a.py": "def test_a():\n    pass\n",
        "web/src/w.js": "w\n",
    })
    return root


def test_monorepo_child_members_are_git_root_relative(case, tmp_path):
    root = _monorepo(tmp_path)
    write_file(root / "api/src/new.py", "n\n")
    write_file(root / "web/src/extra.js", "z\n")
    config = _config(case, root / "api", full_triggers=("shared/conf.toml",))
    listing = RP.list_sources(config)
    run_dir = RP.create_run_dir(case.domain())
    pack = RP.write_pack(listing, run_dir)
    names = set(_members(pack.tar_path))
    assert names == {".ptest.toml", "shared/conf.toml", "api/.ptest.toml", "api/src/a.py",
                     "api/src/new.py", "api/tests/test_a.py"}
    # Listing.files stays child-relative; root inputs are not planner files.
    assert listing.files == (".ptest.toml", "src/a.py", "src/new.py", "tests/test_a.py")
    by_member = {e.member: e.path for e in listing.entries}
    assert by_member[".ptest.toml"] == "../.ptest.toml"
    assert by_member["shared/conf.toml"] == "../shared/conf.toml"


def test_monorepo_root_input_symlink_is_unsafe(case, tmp_path):
    root = _monorepo(tmp_path)
    os.symlink("conf.toml", root / "shared/link.toml")
    config = _config(case, root / "api", full_triggers=("shared/link.toml",))
    problem = _refusal(lambda: RP.list_sources(config))
    assert problem.code == "unsafe-path" and "link.toml" in str(problem)


# --- freshness ------------------------------------------------------------

def test_unchanged_tree_is_fresh(case, repo):
    config = _config(case, repo)
    listing = RP.list_sources(config)
    assert RP.fresh(config, listing) is True


@pytest.mark.parametrize("mutate", [
    lambda r: write_file(r / "src/a.py", "changed!\n"),
    lambda r: write_file(r / "src/brand_new.py", "x"),
    lambda r: (r / "src/a.py").unlink(),
    lambda r: os.chmod(r / "src/a.py", 0o755),
])
def test_any_change_after_listing_is_not_fresh(case, repo, mutate):
    config = _config(case, repo)
    listing = RP.list_sources(config)
    mutate(repo)
    assert RP.fresh(config, listing) is False


def test_fresh_is_false_when_listing_fails(case, repo, monkeypatch):
    config = _config(case, repo)
    listing = RP.list_sources(config)
    monkeypatch.setattr(source, "_MAX_FILES", 1)
    assert RP.fresh(config, listing) is False


@pytest.mark.parametrize("swap", ["rewrite", "replace-inode", "to-symlink"])
def test_change_between_listing_and_pack_raises(case, repo, swap):
    config = _config(case, repo)
    listing = RP.list_sources(config)
    target = repo / "src/a.py"
    if swap == "rewrite":
        write_file(target, "other content entirely\n")
    elif swap == "replace-inode":
        target.unlink()
        write_file(target, "one\n")
    else:
        target.unlink()
        os.symlink("../tests/test_a.py", target)
    run_dir = RP.create_run_dir(case.domain())
    with pytest.raises(RP.ChangedDuringRun):
        RP.write_pack(listing, run_dir)
    assert not (run_dir.path / RP.TAR_NAME).exists()


def test_truncated_while_reading_raises_changed_during_run(case, repo, monkeypatch):
    # Oracle: any change between listing and packing is ChangedDuringRun (D7/D8), never a refusal.
    listing = RP.list_sources(_config(case, repo))
    real = tarfile.TarFile.addfile

    def truncating(self, info, fileobj=None):
        if info.name.endswith("src/a.py"):
            os.truncate(repo / "src/a.py", 0)
        return real(self, info, fileobj)

    monkeypatch.setattr(tarfile.TarFile, "addfile", truncating)
    with pytest.raises(RP.ChangedDuringRun):
        RP.write_pack(listing, RP.create_run_dir(case.domain()))


def test_symlink_parent_swapped_raises_changed_during_run(case, repo):
    # Oracle: same invariant for symlink entries; a swapped parent dir is a change, not unsafe-path.
    os.makedirs(repo / "lnk")
    os.symlink("../src/a.py", repo / "lnk/l.py")
    listing = RP.list_sources(_config(case, repo))
    shutil.copytree(repo / "lnk", repo / "lnk-copy", symlinks=True)
    shutil.rmtree(repo / "lnk")
    os.symlink("lnk-copy", repo / "lnk")
    with pytest.raises(RP.ChangedDuringRun):
        RP.write_pack(listing, RP.create_run_dir(case.domain()))


def test_vanished_file_between_listing_and_pack_raises(case, repo):
    config = _config(case, repo)
    listing = RP.list_sources(config)
    (repo / "src/a.py").unlink()
    with pytest.raises(RP.ChangedDuringRun):
        RP.write_pack(listing, RP.create_run_dir(case.domain()))


def test_changed_during_run_is_not_a_problem():
    assert not issubclass(RP.ChangedDuringRun, C.Problem)


# --- bounds ---------------------------------------------------------------

def test_too_many_files_refuses_scan_limit(case, repo, monkeypatch):
    monkeypatch.setattr(source, "_MAX_FILES", 2)
    problem = _refusal(lambda: RP.list_sources(_config(case, repo)))
    assert (problem.code, problem.phase) == ("scan-limit", "remote")


def test_oversized_file_refuses_scan_limit(case, repo, monkeypatch):
    monkeypatch.setattr(source, "_MAX_FILE_BYTES", 3)
    assert _refusal(lambda: RP.list_sources(_config(case, repo))).code == "scan-limit"


def test_total_bytes_refuses_scan_limit(case, repo, monkeypatch):
    monkeypatch.setattr(source, "_MAX_TOTAL_BYTES", 10)
    assert _refusal(lambda: RP.list_sources(_config(case, repo))).code == "scan-limit"


def test_non_git_checkout_refuses_invalid_config(case, tmp_path):
    plain = tmp_path / "plain"
    write_file(plain / "a.py", "x")
    problem = _refusal(lambda: RP.list_sources(_config(case, plain)))
    assert (problem.code, problem.phase) == ("invalid-config", "remote")


# --- run directory ---------------------------------------------------------

def _owner(run_dir):
    return json.loads((run_dir.path / RP.OWNER_NAME).read_text())


def test_run_dir_is_private_and_records_owner(case):
    domain = case.domain()
    run_dir = RP.create_run_dir(domain)
    assert run_dir.path.parent == domain.root / "remote"
    assert len(run_dir.run_id) == 32 and run_dir.path.name == run_dir.run_id
    assert stat.S_IMODE(run_dir.path.stat().st_mode) == 0o700
    assert stat.S_IMODE(run_dir.path.parent.stat().st_mode) == 0o700
    owner = _owner(run_dir)
    assert set(owner) == {"version", "pid", "birth"}
    assert owner["version"] == 1 and owner["pid"] == os.getpid()
    assert run_dir.path != RP.create_run_dir(domain).path


def test_run_dir_holds_only_owner_and_tar(case, repo):
    _, _, run_dir, _ = _pack(case, repo)
    assert {p.name for p in run_dir.path.iterdir()} == {RP.OWNER_NAME, RP.TAR_NAME}


def test_remove_run_dir_is_complete_and_idempotent(case, repo):
    _, _, run_dir, _ = _pack(case, repo)
    RP.remove_run_dir(run_dir)
    assert not run_dir.path.exists()
    RP.remove_run_dir(run_dir)  # never raises


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _plant(domain, name, owner=None, *, raw=None):
    directory = domain.root / "remote" / name
    directory.mkdir(parents=True, mode=0o700)
    write_file(directory / RP.TAR_NAME, "tar")
    if owner is not None:
        write_file(directory / RP.OWNER_NAME, json.dumps(owner))
    if raw is not None:
        write_file(directory / RP.OWNER_NAME, raw)
    return directory


def test_reclaim_removes_dead_owner_and_keeps_live_owner(case):
    domain = case.domain()
    live = RP.create_run_dir(domain)  # this process: alive
    from ptest import platform
    me = platform.process_identity(os.getpid())
    dead = _plant(domain, "a" * 32, {"version": 1, "pid": _dead_pid(), "birth": 1.0})
    assert RP.reclaim_dead(domain) == 1
    assert not dead.exists() and live.path.exists()
    assert me is None or _owner(live)["birth"] == me.birth


def test_reclaim_proves_pid_reuse_by_birth_mismatch(case):
    domain = case.domain()
    # A live pid (this process) recorded with a different birth: recycled pid.
    reused = _plant(domain, "b" * 32, {"version": 1, "pid": os.getpid(), "birth": 1.0})
    from ptest import platform
    if platform.process_identity(os.getpid()) is None:
        pytest.skip("no process identity on this platform")
    assert RP.reclaim_dead(domain) == 1 and not reused.exists()


def test_reclaim_null_birth_requires_absence(case):
    domain = case.domain()
    alive = _plant(domain, "c" * 32, {"version": 1, "pid": os.getpid(), "birth": None})
    dead = _plant(domain, "d" * 32, {"version": 1, "pid": _dead_pid(), "birth": None})
    assert RP.reclaim_dead(domain) == 1
    assert alive.exists() and not dead.exists()


@pytest.mark.parametrize("raw", [None, "", "not json", "[]", '{"version":1}',
                                 '{"version":1,"pid":"x","birth":null}',
                                 '{"version":1,"pid":-3,"birth":null}',
                                 '{"version":2,"pid":1,"birth":null}'])
def test_reclaim_keeps_dirs_without_valid_owner(case, raw):
    domain = case.domain()
    directory = _plant(domain, "e" * 32, None if raw is None else None, raw=raw)
    if raw is None:
        (directory / RP.OWNER_NAME).unlink(missing_ok=True)
    assert RP.reclaim_dead(domain) == 0
    assert directory.exists()


def test_reclaim_never_follows_symlinks_or_touches_other_files(case, tmp_path):
    domain = case.domain()
    remote = domain.root / "remote"
    RP.create_run_dir(domain)  # makes remote/
    victim = tmp_path / "victim"
    write_file(victim / RP.OWNER_NAME, json.dumps({"version": 1, "pid": _dead_pid(), "birth": 1.0}))
    write_file(victim / "precious", "keep")
    os.symlink(victim, remote / ("f" * 32))
    write_file(remote / "stray.txt", "keep")
    assert RP.reclaim_dead(domain) == 0
    assert (victim / "precious").read_text() == "keep"
    assert (remote / "stray.txt").exists() and os.path.islink(remote / ("f" * 32))


def test_create_run_dir_reclaims_dead_first(case):
    domain = case.domain()
    RP.create_run_dir(domain)
    dead = _plant(domain, "9" * 32, {"version": 1, "pid": _dead_pid(), "birth": 1.0})
    RP.create_run_dir(domain)
    assert not dead.exists()


def test_reclaim_never_raises_without_remote_dir(case):
    assert RP.reclaim_dead(case.domain()) == 0
