"""``tests/test_treesitter_parser.py`` must stay in the multilang grammar-test step.

CI runs that file only in the "Unit tests that need the grammars" step of the
multilang smoke jobs: ``lint-and-test`` installs ``[dev,lint]`` without the
language pack, so ``pytest.importorskip`` skips the whole file there. While the
file was missing from that step's list, a broken cold-cache fixture (#232) went
unnoticed. These tests fail if the file drops out of the list in either
workflow.
"""

import shlex
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"
GRAMMAR_STEP = "Unit tests that need the grammars"
GUARDED_FILE = "tests/test_treesitter_parser.py"


def _grammar_step_pytest_args(workflow: str, job: str) -> list[str]:
    """Arguments of the pytest command in the grammar-test step of ``job``."""
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    steps = [s for s in data["jobs"][job]["steps"] if s.get("name") == GRAMMAR_STEP]
    assert len(steps) == 1, f"{workflow}: expected one step named {GRAMMAR_STEP!r}"
    commands = [line for line in steps[0]["run"].splitlines() if "pytest" in line]
    assert len(commands) == 1, f"{workflow}: expected one pytest command in that step"
    return shlex.split(commands[0])


@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        ("multilang-smoke.yml", "multilang-smoke"),
        ("weekly-full-matrix.yml", "multilang-smoke-full"),
    ],
)
def test_grammar_step_runs_treesitter_parser_tests(workflow: str, job: str) -> None:
    assert GUARDED_FILE in _grammar_step_pytest_args(workflow, job)
