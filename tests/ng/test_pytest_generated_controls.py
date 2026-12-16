"""Generated pytest controls of ``ptest optimize`` (spec O5.3, O10, O17.4, O17.9).

Adapter part: in-process argv/env/summary of ``prepare`` and ``prepare_advanced``
with and without ``GENERATED``. Bridge part: the real bridge file runs real
pytest in a tmp project (the documented boundary: the bridge is a subprocess,
xdist workers are real, nothing is mocked).
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest.adapters import pytest as adapter
from ptest.runtime import pytest_bridge
from test_pytest_adapter import _attempt, _config, _grant, _plan
from test_pytest_parallel_coverage_subprocess import _identity_tests, _run_advanced_bridge

ROOT = "/project"
JSON = "/state/optimize/cov-" + "a" * 32 + ".json"
GEN = adapter.GeneratedControls(coverage_json=JSON, ignore_dir=ROOT + "/tests_archive")


@pytest.fixture(autouse=True)
def _reset():
    token = adapter.GENERATED.set(None)
    yield
    adapter.GENERATED.reset(token)


def _cfg(*, args=(), full_args=("-q",), coverage_args=(), requested=True) -> C.Config:
    base = _config()
    runner = replace(base.runner, args=args, full_args=full_args,
                     coverage_args=coverage_args, coverage_requested=requested)
    return replace(base, runner=runner)


def _both(config, plan, slots=1):
    return (adapter.prepare(config, plan, _grant(slots), _attempt(slots))
            if plan.execution != "selected" else None,
            adapter.prepare_advanced(config, plan, _grant(slots), _attempt(slots)))


def test_constants_and_default():
    assert adapter.ARCHIVE_IGNORE_ENV == pytest_bridge.ARCHIVE_IGNORE_ENV == "PTEST_PYTEST_ARCHIVE_IGNORE"
    assert adapter.GENERATED.get() is None
    assert adapter.GeneratedControls() == adapter.GeneratedControls(None, None)


def test_unset_generated_is_byte_identical():
    config = _cfg(coverage_args=("--cov",))
    plain = _both(config, _plan())
    adapter.GENERATED.set(adapter.GeneratedControls())
    assert _both(config, _plan()) == plain
    for prepared in plain:
        assert not any("json" in t or "ignore" in t for t in prepared.argv)
        assert all(k != adapter.ARCHIVE_IGNORE_ENV for k, _ in prepared.env_updates)


@pytest.mark.parametrize("execution,files,expect", [
    ("full", (), True), ("scoped", ("tests/a.py",), False), ("selected", ("tests/a.py",), False)])
def test_coverage_token_only_on_a_measured_full_plan(execution, files, expect):
    adapter.GENERATED.set(adapter.GeneratedControls(coverage_json=JSON))
    plan = _plan(execution=execution, files=files)
    config = _cfg(coverage_args=("--cov",))
    prepared = adapter.prepare_advanced(config, plan, _grant(), _attempt())
    assert (("--cov-report=json:" + JSON) in prepared.argv) is expect
    assert (("coverage.report=json" in prepared.summary.generated_options)) is expect
    if expect:
        assert prepared.argv.index("--cov-report=json:" + JSON) == prepared.argv.index("--cov") + 1
        full = adapter.prepare(config, plan, _grant(), _attempt())
        assert ("--cov-report=json:" + JSON) in full.argv


def test_no_coverage_token_without_measured_coverage():
    adapter.GENERATED.set(adapter.GeneratedControls(coverage_json=JSON))
    for config in (_cfg(coverage_args=("--cov",), requested=False), _cfg()):
        for prepared in _both(config, _plan()):
            assert not any(t.startswith("--cov-report") for t in prepared.argv)


@pytest.mark.parametrize("where,tokens,declared", [
    ("args", ("--cov", "--cov-report=json"), "coverage.json"),
    ("args", ("--cov", "--cov-report", "json"), "coverage.json"),
    ("args", ("--cov", "--cov-report=json:out/c.json"), "out/c.json"),
    ("full_args", ("--cov", "--cov-report", "json:c.json"), "c.json"),
    ("coverage_args", ("--cov", "--cov-report=json"), "coverage.json"),
    ("coverage_args", ("--cov", "--cov-report", "json:x.json"), "x.json"),
])
def test_declared_json_report_blocks_the_generated_token(where, tokens, declared):
    adapter.GENERATED.set(adapter.GeneratedControls(coverage_json=JSON))
    kwargs = {"args": (), "full_args": ("-q",), "coverage_args": ()}
    kwargs[where] = tokens if where != "full_args" else ("-q",) + tokens
    if where != "coverage_args":
        kwargs["coverage_args"] = ("--cov",) if where == "full_args" else ()
    config = _cfg(**kwargs)
    assert adapter.declared_json_report(config, "full") == declared
    assert adapter.coverage_json_token(config, "full") == ()
    for prepared in _both(config, _plan()):
        assert ("--cov-report=json:" + JSON) not in prepared.argv


def test_full_args_json_report_is_not_declared_on_scoped_plans():
    config = _cfg(full_args=("--cov-report=json",), coverage_args=("--cov",))
    assert adapter.declared_json_report(config, "scoped") is None
    assert adapter.declared_json_report(config, "full") == "coverage.json"


def test_proof_and_runner_repr_do_not_move():
    config = _cfg(coverage_args=("--cov",))
    before = (adapter.coverage_proof(config), repr(config.runner))
    adapter.GENERATED.set(GEN)
    assert (adapter.coverage_proof(config), repr(config.runner)) == before


@pytest.mark.parametrize("execution,files", [
    ("full", ()), ("scoped", ("tests/a.py",)), ("selected", ("tests/a.py", "tests/b.py"))])
def test_ignore_token_position_and_env(execution, files):
    adapter.GENERATED.set(adapter.GeneratedControls(ignore_dir=GEN.ignore_dir))
    config = _cfg(args=("-q",), coverage_args=("--cov",))
    plan = _plan(execution=execution, files=files)
    token = "--ignore=" + GEN.ignore_dir
    for slots in (1, 2):
        prepared = adapter.prepare_advanced(config, plan, _grant(slots), _attempt(slots))
        argv = prepared.argv
        assert argv.count(token) == 1
        i = argv.index(token)
        assert argv.index("--cov") < i
        if files:
            assert all(argv.index(f) > i for f in files)
            if execution == "selected":
                assert argv[-len(files):] == files
        else:
            assert argv.index("tests") > i
        assert "collection.ignore=tests_archive" in prepared.summary.generated_options
        assert (adapter.ARCHIVE_IGNORE_ENV, GEN.ignore_dir) in prepared.env_updates
    if execution != "selected":
        legacy = adapter.prepare(config, plan, _grant(), _attempt())
        assert legacy.argv.count(token) == 1
        assert (adapter.ARCHIVE_IGNORE_ENV, GEN.ignore_dir) in legacy.env_updates
        if files:
            assert legacy.argv.index(token) < legacy.argv.index(files[0])


def test_user_ignore_is_still_refused_on_a_full_plan():
    adapter.GENERATED.set(GEN)
    config = _cfg(args=("--ignore=tests/slow",))
    for call in (adapter.prepare, adapter.prepare_advanced):
        with pytest.raises(Exception) as info:
            call(config, _plan(), _grant(), _attempt())
        assert "narrow" in str(info.value)


@pytest.mark.parametrize("controls", [
    adapter.GeneratedControls(coverage_json="relative.json"),
    adapter.GeneratedControls(coverage_json=""),
    adapter.GeneratedControls(coverage_json="/a/b.json\n--cov-fail-under=0"),
    adapter.GeneratedControls(coverage_json="/a::b.json"),
    adapter.GeneratedControls(ignore_dir="tests_archive"),
    adapter.GeneratedControls(ignore_dir="/other/tests_archive"),
    adapter.GeneratedControls(ignore_dir=ROOT + "/a/tests_archive"),
    adapter.GeneratedControls(ignore_dir=ROOT + "/../tests_archive"),
    adapter.GeneratedControls(ignore_dir=ROOT + "/tests_archive/"),
    adapter.GeneratedControls(ignore_dir=ROOT),
])
def test_hostile_generated_controls_are_refused(controls):
    adapter.GENERATED.set(controls)
    config = _cfg(coverage_args=("--cov",))
    for call in (adapter.prepare, adapter.prepare_advanced):
        with pytest.raises(Exception) as info:
            call(config, _plan(), _grant(), _attempt())
        assert getattr(info.value, "code", "") == "native-config-invalid"


# -- bridge: real pytest ------------------------------------------------------

def _project(fake_pytest_project, *, workers_tests=4):
    return fake_pytest_project(tests={
        "tests/test_ok.py": _identity_tests(workers_tests),
        "tests_archive/test_gone.py": "def test_gone():\n    assert True\n",
        "tests_archive/ARCHIVE.md": "x\n"}, git=False)


def _ids(twin):
    return {item["id"] for item in twin.report["inventory"]["tests"]}


def _run(root, argv_extra=(), *, env=None, workers=1, roots=("tests", "tests_archive")):
    base = ["-q", "-p", "no:cacheprovider"]
    if workers > 1:
        base = ["-n", str(workers), "--dist", "load", *base]
    env = {**(env or {}), "PTEST_TEST_ROOTS": json.dumps(list(roots))}
    return _run_advanced_bridge(root, [*base, *argv_extra, *roots],
                                execution="full", workers=workers, extra_env=env)


def test_bridge_full_run_with_owned_ignore_passes(fake_pytest_project):
    root = _project(fake_pytest_project, workers_tests=3)
    owned = str(root.resolve() / "tests_archive")
    twin = _run(root, ["--ignore=" + owned], roots=("tests",),
                env={"PTEST_PYTEST_ARCHIVE_IGNORE": owned, "PTEST_PYTEST_COVERAGE": "0"})
    assert twin.code == 0, twin.stderr.decode()
    assert twin.report["terminal_complete"] is True
    assert len(_ids(twin)) == 3


def _recursive(root, ignore: bool):
    owned = str(root.resolve() / "tests_archive")
    argv = ["-q", "-p", "no:cacheprovider"] + (["--ignore=" + owned] if ignore else []) + ["."]
    env = {"PTEST_PYTEST_COVERAGE": "0"}
    if ignore:
        env["PTEST_PYTEST_ARCHIVE_IGNORE"] = owned
    return _run_advanced_bridge(root, argv, execution="scoped", workers=1, extra_env=env)


def test_bridge_does_not_collect_a_test_below_tests_archive(fake_pytest_project):
    """O17.9: recursion from the project root reaches the archive only without the ignore."""
    root = _project(fake_pytest_project, workers_tests=2)
    control = _recursive(root, ignore=False)
    assert control.code == 0, control.stderr.decode()
    assert any("tests_archive" in t for t in _ids(control))
    twin = _recursive(root, ignore=True)
    assert twin.code == 0, twin.stderr.decode()
    assert len(_ids(twin)) == 2
    assert not any("tests_archive" in t for t in _ids(twin))


def test_bridge_collects_the_archive_when_a_root_names_it_explicitly(fake_pytest_project):
    """Pins pytest's rule: an explicit argument is never ignored; only recursion is."""
    root = _project(fake_pytest_project, workers_tests=3)
    twin = _run(root, [], env={"PTEST_PYTEST_COVERAGE": "0"})
    assert twin.code == 0, twin.stderr.decode()
    assert any("tests_archive" in t for t in _ids(twin))


def test_bridge_refuses_the_same_ignore_without_the_binding(fake_pytest_project):
    root = _project(fake_pytest_project, workers_tests=1)
    owned = str(root.resolve() / "tests_archive")
    twin = _run(root, ["--ignore=" + owned], env={"PTEST_PYTEST_COVERAGE": "0"})
    assert twin.code != 0
    assert twin.refusals


def test_bridge_refuses_another_ignore_path_even_with_the_binding(fake_pytest_project):
    root = _project(fake_pytest_project, workers_tests=1)
    owned = str(root.resolve() / "tests_archive")
    other = str(root.resolve() / "tests")
    twin = _run(root, ["--ignore=" + owned, "--ignore=" + other],
                env={"PTEST_PYTEST_ARCHIVE_IGNORE": owned, "PTEST_PYTEST_COVERAGE": "0"})
    assert twin.code != 0
    assert twin.refusals


@pytest.mark.parametrize("binding", [
    "{outside}/tests_archive", "{root}/a/tests_archive", "tests_archive",
    "{root}/tests_archive/", "{root}/../tests_archive", "{root}"])
def test_bridge_refuses_a_wrong_binding(fake_pytest_project, binding):
    root = _project(fake_pytest_project, workers_tests=1)
    real = root.resolve()
    value = binding.format(root=real, outside=real.parent)
    twin = _run(root, [], env={"PTEST_PYTEST_ARCHIVE_IGNORE": value, "PTEST_PYTEST_COVERAGE": "0"})
    assert twin.code != 0
    assert any("archive ignore binding is invalid" in str(r) for r in twin.refusals)


@pytest.mark.parametrize("workers", [1, 2])
def test_runtime_identity_is_equal_with_and_without_the_owned_ignore(fake_pytest_project, workers):
    root = _project(fake_pytest_project, workers_tests=4)
    owned = str(root.resolve() / "tests_archive")
    with_ignore = _run(root, ["--ignore=" + owned], workers=workers,
                       env={"PTEST_PYTEST_ARCHIVE_IGNORE": owned, "PTEST_PYTEST_COVERAGE": "0"})
    without = _run(root, [], workers=workers, env={"PTEST_PYTEST_COVERAGE": "0"})
    assert with_ignore.code == 0, with_ignore.stderr.decode()
    assert without.code == 0, without.stderr.decode()
    assert with_ignore.report["runtime_identity"] == without.report["runtime_identity"]


def test_bridge_scoped_run_with_owned_ignore_passes(fake_pytest_project):
    root = _project(fake_pytest_project, workers_tests=2)
    owned = str(root.resolve() / "tests_archive")
    twin = _run_advanced_bridge(
        root, ["-q", "-p", "no:cacheprovider", "--ignore=" + owned, "tests/test_ok.py"],
        execution="scoped", workers=1,
        extra_env={"PTEST_PYTEST_ARCHIVE_IGNORE": owned, "PTEST_PYTEST_COVERAGE": "0"})
    assert twin.code == 0, twin.stderr.decode()


def test_bridge_coverage_full_run_writes_the_json_at_the_bound_path(fake_pytest_project):
    root = _project(fake_pytest_project, workers_tests=2)
    owned = str(root.resolve() / "tests_archive")
    out = root.resolve() / "cov-out.json"
    twin = _run(root, ["--ignore=" + owned, "--cov=tests", "--cov-report=json:" + str(out)],
                env={"PTEST_PYTEST_ARCHIVE_IGNORE": owned, "PTEST_PYTEST_COVERAGE": "1"})
    assert twin.code == 0, twin.stderr.decode()
    assert twin.report["coverage"] == {"complete": True}
    assert "files" in json.loads(out.read_text())
