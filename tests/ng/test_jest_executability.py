"""Jest executability: test-file/candidate rules and launcher/entry checks (T3, J12).

Covers J12.1 (the ``optimize_ids.is_jest_test_path`` rule table: Jest 29
``[jt]sx?`` forms, Jest 30 ``m``/``c`` forms, ``__tests__``) and J12.2/J12.4
(executability candidates and the launcher/entry checks). Static only: no
subprocess, no project import.
"""
from __future__ import annotations

import pytest

from ptest import contracts as C
from ptest import executability as E
from ptest import optimize_ids as I
from support import write_file


def _config(tmp_path, *, launcher=("node",), args=(), full_args=(),
            test_roots=("tests",), setup=None, name=".ptest.toml"):
    return C.Config(
        runner=C.RunnerConfig(
            kind=C.RunnerKind.JEST, launcher=launcher, args=args,
            full_args=full_args, test_roots=test_roots, workers=1,
        ),
        setup=setup,
        resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16,
        config_path=tmp_path / name,
    )


# ---- J12.1: the test-file rule table -------------------------------------

@pytest.mark.parametrize("rel,expected", [
    # Jest 29 testMatch: [jt]sx?
    ("src/a.test.js", True),
    ("src/a.spec.js", True),
    ("src/a.test.jsx", True),
    ("src/a.spec.jsx", True),
    ("src/a.test.ts", True),
    ("src/a.spec.ts", True),
    ("src/a.test.tsx", True),
    ("src/a.spec.tsx", True),
    # Jest 30 adds the m/c forms
    ("src/a.test.mjs", True),
    ("src/a.test.cjs", True),
    ("src/a.test.mts", True),
    ("src/a.test.cts", True),
    ("src/a.spec.mjs", True),
    ("src/a.spec.cts", True),
    # __tests__/ with a test extension needs no name pattern
    ("src/__tests__/a.js", True),
    ("__tests__/helper.ts", True),
    ("src/__tests__/helper.mjs", True),
    ("src/__tests__/a.test.ts", True),
    # not tests
    ("src/a.js", False),
    ("src/helper.ts", False),
    ("src/__tests__/helper.py", False),
    ("src/__tests__/data.json", False),
    ("src/a.test.py", False),
    ("src/a.test.css", False),
    ("src/a.test.d.ts", False),
    ("", False),
])
def test_jest_test_file_rule_table(rel, expected):
    assert I.is_jest_test_path(rel) is expected


# ---- J12.2: candidates ----------------------------------------------------

def _candidates(tmp_path, files, *, test_roots=("tests",)):
    for rel, text in files.items():
        write_file(tmp_path / rel, text)
    config = _config(tmp_path, test_roots=test_roots)
    return sorted(E.iter_candidates(
        tmp_path, test_roots[0], C.RunnerKind.JEST, [2000], config=config))


def test_jest_candidates_use_name_pattern_only(tmp_path):
    found = _candidates(tmp_path, {
        "tests/a.test.ts": "test('a', () => {});\n",
        "tests/b.spec.jsx": "it('b', () => {});\n",
        # 30-form names are test files but not smoke/example candidates
        "tests/c.test.mjs": "test('c', () => {});\n",
        # __tests__ helpers without the name pattern are not candidates
        "tests/__tests__/helper.js": "export {};\n",
        "tests/__tests__/d.test.ts": "test('d', () => {});\n",
        "tests/helper.js": "export {};\n",
        "tests/e.test.py": "def test_e():\n    assert True\n",
    })
    assert found == ["tests/__tests__/d.test.ts", "tests/a.test.ts",
                     "tests/b.spec.jsx"]


def test_jest_candidates_skip_node_modules(tmp_path):
    found = _candidates(tmp_path, {
        "node_modules/pkg/a.test.js": "test('a', () => {});\n",
        "src/a.test.js": "test('a', () => {});\n",
    }, test_roots=(".",))
    assert found == ["src/a.test.js"]


def test_jest_candidates_skip_hidden_archive(tmp_path):
    found = _candidates(tmp_path, {
        "tests_archive/ARCHIVE.md": "# Archived tests\n",
        "tests_archive/old.test.ts": "test('old', () => {});\n",
        "src/new.test.ts": "test('new', () => {});\n",
    }, test_roots=(".",))
    assert found == ["src/new.test.ts"]


def test_jest_candidates_keep_archive_without_marker(tmp_path):
    found = _candidates(tmp_path, {
        "tests_archive/old.test.ts": "test('old', () => {});\n",
    }, test_roots=(".",))
    assert found == ["tests_archive/old.test.ts"]


# ---- J12.4: launcher and entry checks -------------------------------------

def test_jest_bad_launcher_is_not_executable(tmp_path):
    result = E.check_config(
        _config(tmp_path, launcher=("python",)), project=".")

    assert result.status == E.STATUS_NOT_EXECUTABLE
    assert result.runner == "jest"
    assert result.reason == "jest launcher must be node"
    assert result.fix == 'set [runner] launcher = ["node"] in .ptest.toml'


def test_jest_missing_entry_without_setup_is_not_executable(tmp_path):
    result = E.check_config(_config(tmp_path), project=".")

    assert result.status == E.STATUS_NOT_EXECUTABLE
    assert result.reason == "node_modules/jest/bin/jest.js is missing"
    assert result.fix == (
        'run npm install, or declare [setup] argv = ["npm", "install"]'
        " in .ptest.toml")


def test_jest_is_executable_with_inside_workers(tmp_path):
    entry = tmp_path / "node_modules" / "jest" / "bin" / "jest.js"
    write_file(entry, "module.exports = {};\n")
    write_file(tmp_path / "tests" / "a.test.ts",
               "test('a', () => {});\n")

    result = E.check_config(_config(tmp_path), project=".")

    assert result.status == E.STATUS_CAVEAT
    assert result.runner == "jest"
    assert result.parallel == "inside jest (its own workers)"
    assert result.parallel_short == "inside jest"
    assert result.caveats == (
        "parallel: inside jest (its own workers)",)
    assert result.full is True
    assert result.example == "tests/a.test.ts"


def test_jest_absolute_node_launcher_is_executable(tmp_path):
    entry = tmp_path / "node_modules" / "jest" / "bin" / "jest.js"
    write_file(entry, "module.exports = {};\n")
    launcher = ("/usr/local/bin/node",)

    result = E.check_config(
        _config(tmp_path, launcher=launcher), project=".")

    assert result.status == E.STATUS_CAVEAT
    assert result.parallel_short == "inside jest"


def test_jest_missing_entry_with_setup_is_caveat(tmp_path):
    setup = C.SetupConfig(argv=("npm", "ci"),
                          required_paths=("node_modules",),
                          network=True, lifecycle_scripts=True)

    result = E.check_config(_config(tmp_path, setup=setup), project=".")

    assert result.status == E.STATUS_CAVEAT
    assert result.caveats == (
        "parallel: inside jest (its own workers)",
        "setup: npm ci (ptest runs it when needed)")


def test_init_smoke_chooses_jest_candidate(tmp_path):
    from ptest import init_smoke

    write_file(tmp_path / "tests" / "big.test.ts",
               "test('big', () => {});\n" + "// padding\n" * 40)
    write_file(tmp_path / "tests" / "small.test.ts",
               "test('small', () => {});\n")
    write_file(tmp_path / "tests" / "net.test.ts",
               "import requests\n\ndef test_net():\n    requests.get('http://x')\n")

    assert init_smoke.choose_candidate(
        tmp_path, C.RunnerKind.JEST, ("tests",)) == "tests/small.test.ts"
