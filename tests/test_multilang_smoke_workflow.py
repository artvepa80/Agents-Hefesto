"""The multilang grammar-test step must run the ``tests/test_treesitter_parser.py`` guards.

CI runs that file only in the "Unit tests that need the grammars" step of the
multilang smoke jobs: ``lint-and-test`` installs ``[dev,lint]`` without the
language pack, so ``pytest.importorskip`` skips the whole file there. While the
file was missing from that step's list, a broken cold-cache fixture (#232) went
unnoticed.

Being in the list is not enough: ``-m``, ``-k`` or ``--deselect`` in the step's
command, or options in ``pyproject.toml`` ``addopts``, can still deselect the
cold-cache tests. So these tests also collect the step's exact pytest command
in a subprocess and check that both guarded tests are among the collected
items, and they check that ``PYTEST_ADDOPTS`` is not set for that step, since
the subprocess does not see the workflow's environment.

The same gap exists for every test file that skips without the language pack
(``pytest.importorskip`` or a ``skipif`` on ``find_spec``): ``lint-and-test``
skips it, so it runs only if the grammar step lists it. A check below fails when
such a file is missing from that step's list.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
GRAMMAR_STEP = "Unit tests that need the grammars"
GUARDED_FILE = "tests/test_treesitter_parser.py"
GUARDED_TESTS = (
    f"{GUARDED_FILE}::test_isolated_pack_cache_restores_cache_dir",
    f"{GUARDED_FILE}::test_csharp_parses_with_cold_cache",
)

# A test file that skips some or all of its tests when the language pack is
# missing: ``pytest.importorskip`` of the pack, or a ``skipif`` on its ``find_spec``.
_PACK_SKIP = re.compile(
    r"importorskip\(\s*[\"']tree_sitter_language_pack[\"']"
    r"|find_spec\(\s*[\"']tree_sitter_language_pack[\"']\s*\)\s*is\s+None"
)

PER_WORKFLOW = pytest.mark.parametrize(
    ("workflow", "job"),
    [
        ("multilang-smoke.yml", "multilang-smoke"),
        ("weekly-full-matrix.yml", "multilang-smoke-full"),
    ],
)

# Run in a subprocess as ``python -c _COLLECT <json-out> <pytest args...>``: collects
# with those arguments and writes the node ids pytest would run (after -m, -k,
# --deselect and addopts) to <json-out>. Stdout is not parsed: its format depends
# on the verbosity options.
_COLLECT = """
import json
import sys

import pytest


class _Recorder:
    nodeids = []

    def pytest_collection_finish(self, session):
        self.nodeids = [item.nodeid for item in session.items]


recorder = _Recorder()
code = pytest.main(sys.argv[2:], plugins=[recorder])
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(recorder.nodeids, fh)
sys.exit(int(code))
"""


def _grammar_step(workflow: str, job: str) -> tuple[dict, dict, dict]:
    """The parsed workflow, the job and its grammar-test step."""
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    job_data = data["jobs"][job]
    steps = [s for s in job_data["steps"] if s.get("name") == GRAMMAR_STEP]
    assert len(steps) == 1, f"{workflow}: expected one step named {GRAMMAR_STEP!r}"
    return data, job_data, steps[0]


def _grammar_step_pytest_args(workflow: str, job: str) -> list[str]:
    """Arguments of the pytest command in the grammar-test step of ``job``."""
    _, _, step = _grammar_step(workflow, job)
    commands = [line for line in step["run"].splitlines() if "pytest" in line]
    assert len(commands) == 1, f"{workflow}: expected one pytest command in that step"
    return shlex.split(commands[0])


@PER_WORKFLOW
def test_grammar_step_runs_treesitter_parser_tests(workflow: str, job: str) -> None:
    assert GUARDED_FILE in _grammar_step_pytest_args(workflow, job)


@PER_WORKFLOW
def test_grammar_step_collects_the_guarded_tests(workflow: str, job: str, tmp_path: Path) -> None:
    tokens = _grammar_step_pytest_args(workflow, job)
    args = tokens[tokens.index("pytest") + 1 :]
    out = tmp_path / "nodeids.json"
    # The outer run's PYTEST_ADDOPTS and pytest-cov subprocess settings must not leak in.
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "PYTEST_ADDOPTS" and not key.startswith("COV_CORE_")
    }
    proc = subprocess.run(
        [sys.executable, "-c", _COLLECT, str(out), *args, "--collect-only"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, (
        f"{workflow} ({job}): collecting the grammar step's pytest command exited "
        f"{proc.returncode}:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
    )
    collected = set(json.loads(out.read_text(encoding="utf-8")))
    missing = [nodeid for nodeid in GUARDED_TESTS if nodeid not in collected]
    assert not missing, (
        f"{workflow} ({job}): the grammar step would not run {', '.join(missing)} "
        "(check -m, -k and --deselect in its command and addopts in pyproject.toml)"
    )


@PER_WORKFLOW
def test_grammar_step_has_no_pytest_addopts(workflow: str, job: str) -> None:
    data, job_data, step = _grammar_step(workflow, job)
    levels = {
        "workflow": data.get("env"),
        "job": job_data.get("env"),
        "step": step.get("env"),
    }
    for level, env in levels.items():
        assert "PYTEST_ADDOPTS" not in (env or {}), (
            f"{workflow} ({job}): PYTEST_ADDOPTS is set in the {level} env. It changes "
            "which tests the grammar step runs, and the collection check above cannot "
            "see it: remove it, or update this guard."
        )
    # An `export` in a run script, or a line written to $GITHUB_ENV by an earlier
    # step, would set it too.
    for other in job_data["steps"]:
        assert "PYTEST_ADDOPTS" not in other.get("run", ""), (
            f"{workflow} ({job}): step {other.get('name')!r} sets PYTEST_ADDOPTS in its "
            "run script: remove it, or update this guard."
        )


def _pack_dependent_test_files() -> list[str]:
    """Test files under ``tests/`` that skip tests when the language pack is missing."""
    here = Path(__file__).resolve()
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests").rglob("test_*.py")
        if path.resolve() != here and _PACK_SKIP.search(path.read_text(encoding="utf-8"))
    )


def test_pack_dependent_scan_finds_known_files() -> None:
    # A scan that finds nothing must not let the check below pass silently.
    found = _pack_dependent_test_files()
    assert GUARDED_FILE in found
    assert "tests/test_default_exclude_vendored_js.py" in found


@PER_WORKFLOW
def test_grammar_step_runs_every_pack_dependent_test_file(workflow: str, job: str) -> None:
    args = set(_grammar_step_pytest_args(workflow, job))
    missing = [path for path in _pack_dependent_test_files() if path not in args]
    assert not missing, (
        f"{workflow} ({job}): these test files skip without the language pack, and "
        "lint-and-test does not install it, so they run in CI only if the grammar step "
        f"lists them: {', '.join(missing)}"
    )
