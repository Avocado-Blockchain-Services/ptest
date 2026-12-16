"""Generated vitest controls of ``ptest optimize`` (spec R4, R20 rows 3/4/17).

Adapter part only: in-process argv/env/summary of ``prepare`` with and
without ``GENERATED``. Mirrors the adapter half of
``test_pytest_generated_controls.py``.
"""
from __future__ import annotations

import os

import pytest

from ptest import contracts as C
from ptest.adapters import vitest as adapter
from ptest import vitest_full
from test_vitest_adapter import _attempt, _config, _grant


def _plan(execution="scoped"):
    mode = C.Mode.FULL if execution == "full" else C.Mode.SCOPED
    return C.Plan(mode=mode, execution=execution, files=())


def _session(case):
    session = case.base / "S"
    session.mkdir(exist_ok=True)
    return str(session)


def _reporter_pair(session):
    return (session + "/ptest-vitest-reporter.mjs",
            session + "/times-" + "ab" * 16 + ".json")


def _full_controls(session):
    reporter_path, report_path = _reporter_pair(session)
    return adapter.GeneratedControls(
        session_dir=session, exclude_archive=True,
        reporter_path=reporter_path, report_path=report_path,
        coverage_dir=session + "/vcov-" + "cd" * 16, provider="v8")


COVERAGE_TOKENS = (
    "--coverage.enabled=true", "--coverage.provider=v8",
    "--coverage.reporter=json",
    "--coverage.reportsDirectory={cov}",
    "--coverage.thresholds.lines=0", "--coverage.thresholds.functions=0",
    "--coverage.thresholds.branches=0",
    "--coverage.thresholds.statements=0",
    "--coverage.thresholds.perFile=false", "--coverage.thresholds.100=false",
    "--coverage.thresholds.autoUpdate=false",
)


@pytest.fixture(autouse=True)
def _reset():
    token = adapter.GENERATED.set(None)
    yield
    adapter.GENERATED.reset(token)


def test_constants_and_default():
    assert adapter.REPORT_ENV == "PTEST_VITEST_REPORT"
    assert adapter.ARCHIVE_EXCLUDE_TOKEN == "--exclude=tests_archive/**"
    assert adapter.GENERATED.get() is None
    assert adapter.GeneratedControls() == adapter.GeneratedControls(
        None, False, None, None, None, None)


def test_unset_generated_is_byte_identical(case):
    config = _config(case, args=("--reporter", "verbose"), full_args=("--coverage",))
    plain = {execution: adapter.prepare(config, _plan(execution), _grant(), _attempt())
             for execution in ("scoped", "full")}
    adapter.GENERATED.set(adapter.GeneratedControls())
    for execution, prepared in plain.items():
        twin = adapter.prepare(config, _plan(execution), _grant(), _attempt())
        assert twin == prepared
        assert not any("tests_archive" in t or "ptest-vitest" in t
                       or t.startswith("--coverage.") for t in twin.argv)
        assert all(k != adapter.REPORT_ENV for k, _ in twin.env_updates)


def test_golden_argv_env_and_output_with_no_controls(case):
    """R20.17: a vitest run with no controls equals 0.10.0."""
    scoped = _config(case, args=("src/a.test.ts",))
    prepared = adapter.prepare(scoped, _plan("scoped"), _grant(), _attempt())
    assert prepared.argv == ("node", adapter.VITEST_ENTRY, "run", "src/a.test.ts")
    assert prepared.cwd == case.base
    assert prepared.env_updates == ()
    assert prepared.capability.execution is C.ExecutionTier.EXCLUSIVE_COMMAND

    full = _config(case, args=("--reporter", "verbose"), full_args=("--coverage",))
    prepared = adapter.prepare(full, _plan("full"), _grant(), _attempt())
    assert prepared.argv == ("node", adapter.VITEST_ENTRY, "run",
                             "--reporter", "verbose", "--coverage")
    assert prepared.env_updates == ()


def test_no_session_no_archive_yields_no_tokens(case):
    session = _session(case)
    assert adapter.generated_tokens(_config(case), "full") == ()
    assert adapter.generated_tokens(_config(case), "scoped") == ()
    adapter.GENERATED.set(adapter.GeneratedControls(session_dir=session))
    assert adapter.generated_tokens(_config(case), "full") == ()
    assert adapter.generated_env(_config(case)) == ()


def test_archive_only_yields_exclude_only(case):
    session = _session(case)
    adapter.GENERATED.set(adapter.GeneratedControls(
        session_dir=session, exclude_archive=True))
    assert adapter.generated_tokens(_config(case), "scoped") == (
        "--exclude=tests_archive/**",)
    assert adapter.generated_tokens(_config(case), "full") == (
        "--exclude=tests_archive/**",)
    assert adapter.generated_env(_config(case)) == ()


def test_session_scoped_yields_reporter_tokens_only(case):
    session = _session(case)
    controls = _full_controls(session)
    adapter.GENERATED.set(controls)
    reporter_path, report_path = _reporter_pair(session)
    assert adapter.generated_tokens(_config(case), "scoped") == (
        "--exclude=tests_archive/**",
        "--reporter=default", "--reporter=" + reporter_path)
    assert adapter.generated_env(_config(case)) == (
        (adapter.REPORT_ENV, report_path),)


def test_session_full_with_cov_yields_all_tokens_in_order(case):
    session = _session(case)
    controls = _full_controls(session)
    adapter.GENERATED.set(controls)
    reporter_path, _ = _reporter_pair(session)
    expected = (("--exclude=tests_archive/**",
                 "--reporter=default", "--reporter=" + reporter_path)
                + tuple(t.format(cov=controls.coverage_dir) for t in COVERAGE_TOKENS))
    assert adapter.generated_tokens(_config(case), "full") == expected


def test_coverage_tokens_use_the_configured_provider(case):
    session = _session(case)
    reporter_path, report_path = _reporter_pair(session)
    adapter.GENERATED.set(adapter.GeneratedControls(
        session_dir=session, reporter_path=reporter_path,
        report_path=report_path, coverage_dir=session + "/vcov-" + "ef" * 16,
        provider="istanbul"))
    tokens = adapter.generated_tokens(_config(case), "full")
    assert "--coverage.provider=istanbul" in tokens
    assert not any(t.startswith("--coverage.provider=v8") for t in tokens)


def test_tokens_sit_between_run_and_configured_args(case):
    session = _session(case)
    adapter.GENERATED.set(_full_controls(session))
    scoped = _config(case, args=("src/a.test.ts",))
    prepared = adapter.prepare(scoped, _plan("scoped"), _grant(), _attempt())
    assert prepared.argv[:3] == ("node", adapter.VITEST_ENTRY, "run")
    assert prepared.argv[3] == "--exclude=tests_archive/**"
    assert prepared.argv[4] == "--reporter=default"
    assert prepared.argv[-1] == "src/a.test.ts"

    full = _config(case, args=("--reporter", "verbose"), full_args=("--coverage",))
    prepared = adapter.prepare(full, _plan("full"), _grant(), _attempt())
    run_at = prepared.argv.index("run")
    first_arg_at = prepared.argv.index("--reporter")
    assert prepared.argv[run_at + 1] == "--exclude=tests_archive/**"
    assert prepared.argv[first_arg_at:first_arg_at + 2] == ("--reporter", "verbose")
    assert prepared.argv[-1] == "--coverage"
    report_path = session + "/times-" + "ab" * 16 + ".json"
    assert (adapter.REPORT_ENV, report_path) in prepared.env_updates


def test_tokens_never_enter_config_or_qualification(case):
    config = _config(case, args=("--reporter", "verbose"), full_args=("--coverage",))
    request = C.RunRequest(mode=C.Mode.FULL)
    plain = adapter.prepare(config, _plan("full"), _grant(), _attempt())
    before = (repr(config.runner),
              vitest_full.full_command_qualified(config, request))
    adapter.GENERATED.set(_full_controls(_session(case)))
    prepared = adapter.prepare(config, _plan("full"), _grant(), _attempt())
    assert repr(config.runner) == before[0]
    assert vitest_full.full_command_qualified(config, request) == before[1]
    assert prepared.summary.argument_count == len(prepared.argv)
    assert prepared.summary.argument_count > plain.summary.argument_count


def test_measures_session_coverage(case):
    config = _config(case)
    assert adapter.measures_session_coverage(config, "full") is False
    assert adapter.measures_session_coverage(config, "scoped") is False
    session = _session(case)
    reporter_path, report_path = _reporter_pair(session)
    adapter.GENERATED.set(adapter.GeneratedControls(
        session_dir=session, reporter_path=reporter_path, report_path=report_path))
    assert adapter.measures_session_coverage(config, "full") is False
    adapter.GENERATED.set(_full_controls(session))
    assert adapter.measures_session_coverage(config, "full") is True
    assert adapter.measures_session_coverage(config, "scoped") is False


def test_measures_session_coverage_never_raises(case):
    config = _config(case)
    adapter.GENERATED.set(adapter.GeneratedControls(coverage_dir="/nope"))
    assert adapter.measures_session_coverage(config, "full") is False


@pytest.mark.parametrize("make", [
    lambda s: {"session_dir": s, "coverage_dir": s},
    lambda s: {"session_dir": s, "coverage_dir": "/elsewhere/vcov-x"},
    lambda s: {"session_dir": s, "coverage_dir": "vcov-x"},
    lambda s: {"session_dir": s, "coverage_dir": s + "/../vcov-x"},
    lambda s: {"session_dir": s, "coverage_dir": s + "/vcov-\x00x"},
    lambda s: {"session_dir": s, "coverage_dir": s + "/vcov-\nx"},
    lambda s: {"session_dir": s, "coverage_dir": s + "/vcov-\rx"},
    lambda s: {"session_dir": s, "coverage_dir": s + "/vcov-x/"},
    lambda s: {"session_dir": "relative/S", "coverage_dir": "relative/S/vcov-x"},
    lambda s: {"coverage_dir": s + "/vcov-x"},
    lambda s: {"session_dir": s, "report_path": s + "/times-x.json"},
    lambda s: {"session_dir": s, "reporter_path": s + "/ptest-vitest-reporter.mjs"},
    lambda s: {"session_dir": s, "reporter_path": s + "/r.mjs",
               "report_path": s + "/t.json", "coverage_dir": s + "/vcov-x"},
    lambda s: {"session_dir": s, "reporter_path": s + "/r.mjs",
               "report_path": s + "/t.json", "coverage_dir": s + "/vcov-x",
               "provider": "nyc"},
    lambda s: {"session_dir": s, "reporter_path": s + "/r.mjs",
               "report_path": s + "/t.json", "provider": "v8"},
    lambda s: {"session_dir": s, "exclude_archive": "yes"},
])
def test_hostile_generated_controls_are_refused(case, make):
    session = _session(case)
    adapter.GENERATED.set(adapter.GeneratedControls(**make(session)))
    config = _config(case)
    with pytest.raises(C.Problem) as info:
        adapter.prepare(config, _plan("full"), _grant(), _attempt())
    assert info.value.code == "native-config-invalid"


def test_package_version_reads_the_manifest(case):
    root = case.base
    package_dir = root / "node_modules" / "vitest"
    package_dir.mkdir(parents=True, exist_ok=True)
    assert adapter.package_version(root, "vitest") is None
    (package_dir / "package.json").write_text(
        '{"name": "vitest", "version": "3.2.7"}', encoding="utf-8")
    assert adapter.package_version(root, "vitest") == "3.2.7"
    assert adapter._installed_major(root) == 3


def test_installed_major_stays_a_thin_wrapper(case):
    root = case.base
    package_dir = root / "node_modules" / "vitest"
    package_dir.mkdir(parents=True, exist_ok=True)
    for version, major in [("3.2.7", 3), ("4.1.12", 4), ("5.1.2", 5),
                           ("2.1.9", 2), ("not-a-version", None), ("3", None)]:
        (package_dir / "package.json").write_text(
            '{"name": "vitest", "version": "%s"}' % version, encoding="utf-8")
        assert adapter._installed_major(root) == major


def test_package_version_reads_a_scoped_package(case):
    root = case.base
    package_dir = root / "node_modules" / "@vitest" / "coverage-v8"
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "package.json").write_text(
        '{"name": "@vitest/coverage-v8", "version": "3.2.7"}', encoding="utf-8")
    assert adapter.package_version(root, "@vitest/coverage-v8") == "3.2.7"


def test_package_version_refuses_a_symlinked_manifest(case):
    root = case.base
    real_dir = root / "real-pkg"
    real_dir.mkdir(parents=True, exist_ok=True)
    real_manifest = real_dir / "package.json"
    real_manifest.write_text(
        '{"name": "vitest", "version": "3.2.7"}', encoding="utf-8")
    package_dir = root / "node_modules" / "vitest"
    package_dir.mkdir(parents=True, exist_ok=True)
    link = package_dir / "package.json"
    if link.exists() or os.path.lexists(link):
        link.unlink()
    os.symlink(real_manifest, link)
    assert adapter.package_version(root, "vitest") is None


@pytest.mark.parametrize("name", [
    "../x", "..", ".", "a/b/c", "a//b", "@vitest/coverage/v8",
    "@vitest", "vitest\x00x", "",
])
def test_package_version_rejects_traversal_and_malformed_names(case, name):
    assert adapter.package_version(case.base, name) is None
