"""``hefesto pr-review`` with a critical_tests section: JSON key, exit code, stderr."""

import json
import subprocess
from pathlib import Path
from typing import List, Optional
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from hefesto.cli.main import cli
from hefesto.pr_review.orchestrator import run_pr_review

POLICY = """\
critical_tests:
  entries:
    - id: authz
      requirement: Users must not access resources they do not own.
      tests:
        - tests/test_auth.py::test_a
      enforcement: block
    - id: billing
      requirement: Charges are per user.
      tests:
        - tests/test_bill.py::test_b
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path, policy: Optional[str] = POLICY) -> str:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_auth.py").write_text("def test_a():\n    assert 1 == 1\n")
    (tmp_path / "tests" / "test_bill.py").write_text("def test_b():\n    assert 2 == 2\n")
    if policy is not None:
        (tmp_path / ".hefesto.yaml").write_text(policy)
    return _commit(tmp_path, "base")


def _runner() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)  # type: ignore[call-arg]  # click < 8.2
    except TypeError:
        return CliRunner()  # click >= 8.2 keeps stdout and stderr apart


def _invoke(repo: Path, base: str, head: str, *extra: str):
    args: List[str] = ["pr-review", "--project-root", str(repo), "--base", base, "--head", head]
    return _runner().invoke(cli, [*args, *extra])


def test_without_a_section_the_output_has_no_critical_tests_key(tmp_path: Path) -> None:
    base = _repo(tmp_path, policy=None)
    (tmp_path / "tests" / "test_auth.py").write_text("def test_a():\n    pass\n")
    head = _commit(tmp_path, "weaken")
    result = _invoke(tmp_path, base, head)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "critical_tests" not in payload
    assert list(payload) == [
        "pr_review_version",
        "base_sha",
        "head_sha",
        "changed_files",
        "findings",
        "strict",
        "diagnostics",
        "new_suppressions",
    ]
    assert "Critical tests" not in result.stderr


def test_deleted_block_test_exits_1(tmp_path: Path) -> None:
    base = _repo(tmp_path)
    (tmp_path / "tests" / "test_auth.py").write_text("def test_other():\n    assert 1\n")
    head = _commit(tmp_path, "delete test_a")
    result = _invoke(tmp_path, base, head)
    assert result.exit_code == 1, result.output
    section = json.loads(result.stdout)["critical_tests"]
    assert (section["enforced"], section["blocking"], section["advisory"]) == (True, True, False)
    assert [f["rule_id"] for f in section["findings"]] == ["CT_DELETED"]
    assert "BLOCK tests/test_auth.py::test_a CT_DELETED [authz]" in result.stderr
    assert "Critical tests: blocking (exit 1)" in result.stderr


def test_advisory_flag_reports_and_exits_0(tmp_path: Path) -> None:
    base = _repo(tmp_path)
    (tmp_path / "tests" / "test_auth.py").write_text("def test_other():\n    assert 1\n")
    head = _commit(tmp_path, "delete test_a")
    result = _invoke(tmp_path, base, head, "--critical-tests-advisory")
    assert result.exit_code == 0, result.output
    section = json.loads(result.stdout)["critical_tests"]
    assert (section["blocking"], section["advisory"]) == (True, True)
    assert "would block" in result.stderr


def test_warn_entry_change_exits_0(tmp_path: Path) -> None:
    base = _repo(tmp_path)
    (tmp_path / "tests" / "test_bill.py").write_text("def test_b():\n    pass\n")
    head = _commit(tmp_path, "trivialize test_b")
    result = _invoke(tmp_path, base, head)
    assert result.exit_code == 0, result.output
    section = json.loads(result.stdout)["critical_tests"]
    assert section["blocking"] is False
    assert "warn  tests/test_bill.py::test_b CT_TRIVIALIZED [billing]" in result.stderr


def test_weakened_policy_exits_1(tmp_path: Path) -> None:
    base = _repo(tmp_path)
    (tmp_path / ".hefesto.yaml").write_text(
        POLICY.replace("enforcement: block", "enforcement: warn")
    )
    head = _commit(tmp_path, "lower authz")
    result = _invoke(tmp_path, base, head)
    assert result.exit_code == 1, result.output
    changes = json.loads(result.stdout)["critical_tests"]["policy_changes"]
    assert [(c["rule_id"], c["kind"], c["blocks"]) for c in changes] == [
        ("CT_POLICY_WEAKENED", "ENFORCEMENT_LOWERED", True)
    ]
    assert "BLOCK CT_POLICY_WEAKENED ENFORCEMENT_LOWERED [authz]" in result.stderr


def test_unchanged_tests_print_one_summary_line(tmp_path: Path) -> None:
    base = _repo(tmp_path)
    (tmp_path / "app.py").write_text("x = 1\n")
    head = _commit(tmp_path, "unrelated")
    result = _invoke(tmp_path, base, head)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["critical_tests"]["findings"] == []
    lines = [line for line in result.stderr.splitlines() if line.startswith("Critical tests")]
    assert lines == [f"Critical tests (.hefesto.yaml at {base[:12]}): no changes"]


def test_post_mode_exits_1_when_critical_tests_block(tmp_path: Path) -> None:
    base = _repo(tmp_path)
    (tmp_path / "tests" / "test_auth.py").write_text("def test_other():\n    assert 1\n")
    head = _commit(tmp_path, "delete test_a")
    counters = {"posted": 0, "failed": 0, "skipped_no_hunk": 0}
    with patch("hefesto.pr_review.post.post_findings", return_value=counters):
        result = _invoke(tmp_path, base, head, "--post", "--repo", "o/r", "--pr", "7")
    assert result.exit_code == 1, result.output
    assert "Critical tests: blocking (exit 1)" in result.stderr


@pytest.mark.parametrize("advisory", [False, True])
def test_run_pr_review_records_the_advisory_flag(tmp_path: Path, advisory: bool) -> None:
    base = _repo(tmp_path)
    (tmp_path / "tests" / "test_auth.py").write_text("def test_other():\n    assert 1\n")
    head = _commit(tmp_path, "delete test_a")
    result = run_pr_review(tmp_path, base=base, head=head, critical_tests_advisory=advisory)
    assert result.critical_tests is not None
    assert result.critical_tests["advisory"] is advisory
    assert result.critical_tests_block is (not advisory)
    assert result.to_dict()["critical_tests"] == result.critical_tests
