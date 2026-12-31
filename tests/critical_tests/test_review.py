"""Tests for hefesto.critical_tests.review (the pr-review side of the guard)."""

import hashlib
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from hefesto.critical_tests.review import (
    CT_REVIEW_VERSION,
    CriticalTestsReview,
    review_critical_tests,
)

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

TEST_A = "def test_a():\n    assert 1 == 1\n    assert 2 == 2\n"
TEST_B = "def test_b():\n    assert 3 == 3\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def _init(tmp_path: Path, policy: Optional[str] = POLICY) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _write(tmp_path, "tests/test_auth.py", TEST_A)
    _write(tmp_path, "tests/test_bill.py", TEST_B)
    _write(tmp_path, "app.py", "x = 1\n")
    if policy is not None:
        _write(tmp_path, ".hefesto.yaml", policy)
    _commit(tmp_path, "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    return tmp_path


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    return _init(tmp_path)


def _review(repo: Path, base: str = "main", head: str = "feature") -> CriticalTestsReview:
    review = review_critical_tests(repo, base, head)
    assert review is not None
    return review


def _findings(review: CriticalTestsReview):
    return [(f.nodeid, f.rule_id, f.enforcement, f.blocks) for f in review.findings]


def _changes(review: CriticalTestsReview):
    return [(c.rule_id, c.kind, c.entry_id, c.nodeid, c.blocks) for c in review.policy_changes]


# ---------------------------------------------------------------- off by default


def test_no_section_anywhere_returns_none(tmp_path: Path) -> None:
    repo = _init(tmp_path, policy=None)
    _write(repo, "tests/test_auth.py", "def test_a():\n    pass\n")
    _commit(repo, "weaken without a policy")
    assert review_critical_tests(repo, "main", "feature") is None


def test_config_without_the_section_returns_none(tmp_path: Path) -> None:
    repo = _init(tmp_path, policy="exclude: []\n")
    _write(repo, "tests/test_auth.py", "def test_a():\n    pass\n")
    _commit(repo, "weaken")
    assert review_critical_tests(repo, "main", "feature") is None


# ---------------------------------------------------------------- the test check


def test_untouched_tests_report_nothing(repo: Path) -> None:
    _write(repo, "app.py", "x = 2\n")
    _commit(repo, "unrelated")
    review = _review(repo)
    assert review.enforced is True
    assert review.policy_path == ".hefesto.yaml"
    assert review.policy_ref == _git(repo, "rev-parse", "main")
    assert (review.findings, review.policy_changes, review.errors) == ([], [], [])
    assert review.blocking is False


def test_deleted_block_test_blocks(repo: Path) -> None:
    _write(repo, "tests/test_auth.py", "def test_other():\n    assert 1\n")
    _commit(repo, "delete test_a")
    review = _review(repo)
    assert _findings(review) == [("tests/test_auth.py::test_a", "CT_DELETED", "block", True)]
    (finding,) = review.findings
    assert [(e.id, e.enforcement) for e in finding.entries] == [("authz", "block")]
    assert finding.entries[0].requirement.startswith("Users must not")
    assert review.blocking is True


def test_warn_entry_is_reported_without_blocking(repo: Path) -> None:
    _write(repo, "tests/test_bill.py", "def test_b():\n    pass\n")
    _commit(repo, "trivialize test_b")
    review = _review(repo)
    assert _findings(review) == [("tests/test_bill.py::test_b", "CT_TRIVIALIZED", "warn", False)]
    assert review.blocking is False


def test_fewer_assertions_never_block(repo: Path) -> None:
    _write(repo, "tests/test_auth.py", "def test_a():\n    assert 1 == 1\n")
    _commit(repo, "one assert less")
    review = _review(repo)
    assert _findings(review) == [
        ("tests/test_auth.py::test_a", "CT_ASSERTS_REDUCED", "block", False)
    ]
    assert review.findings[0].warn_only is True
    assert review.blocking is False


def test_test_in_two_entries_is_one_finding(tmp_path: Path) -> None:
    policy = POLICY + (
        "    - id: audit\n"
        "      requirement: Access is logged.\n"
        "      tests:\n"
        "        - tests/test_auth.py::test_a\n"
    )
    repo = _init(tmp_path, policy=policy)
    (repo / "tests" / "test_auth.py").unlink()
    _commit(repo, "delete the file")
    review = _review(repo)
    (finding,) = review.findings
    assert [e.id for e in finding.entries] == ["authz", "audit"]
    assert (finding.enforcement, finding.blocks, finding.head_path) == ("block", True, None)
    expected = hashlib.sha256(b"critical_tests|CT_DELETED|tests/test_auth.py::test_a")
    assert finding.dedup_key == "sha256:" + expected.hexdigest()


def test_head_parse_failure_on_a_block_file_blocks(repo: Path) -> None:
    _write(repo, "tests/test_auth.py", "def test_a(:\n")
    _commit(repo, "broken")
    review = _review(repo)
    (error,) = review.errors
    assert (error.path, error.side, error.blocks) == ("tests/test_auth.py", "head", True)
    assert review.blocking is True


def test_head_parse_failure_on_a_warn_file_does_not_block(repo: Path) -> None:
    _write(repo, "tests/test_bill.py", "def test_b(:\n")
    _commit(repo, "broken")
    review = _review(repo)
    assert [(e.side, e.blocks) for e in review.errors] == [("head", False)]
    assert review.blocking is False


def test_base_parse_failure_does_not_block(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    _git(repo, "checkout", "-q", "main")
    _write(repo, "tests/test_auth.py", "def test_a(:\n")
    _commit(repo, "main has a file this Python cannot parse")
    _git(repo, "checkout", "-q", "-B", "feature")
    _write(repo, "tests/test_auth.py", "def test_a():\n    pass\n")
    _commit(repo, "touch it")
    review = _review(repo)
    assert [(e.side, e.blocks) for e in review.errors] == [("base", False)]
    assert review.blocking is False


# ---------------------------------------------------------------- policy from the base


def test_policy_comes_from_the_base_not_the_head(repo: Path) -> None:
    _write(repo, ".hefesto.yaml", POLICY.replace("enforcement: block", "enforcement: warn"))
    _write(repo, "tests/test_auth.py", "def test_a():\n    pass\n")
    _commit(repo, "lower the entry and empty its test")
    review = _review(repo)
    assert _findings(review) == [("tests/test_auth.py::test_a", "CT_TRIVIALIZED", "block", True)]
    assert _changes(review) == [("CT_POLICY_WEAKENED", "ENFORCEMENT_LOWERED", "authz", None, True)]


def test_stale_branch_cannot_skip_a_policy_added_on_main(tmp_path: Path) -> None:
    repo = _init(tmp_path, policy=None)
    _write(repo, "tests/test_auth.py", "def test_other():\n    assert 1\n")
    _commit(repo, "delete test_a on an old branch")
    _git(repo, "checkout", "-q", "main")
    _write(repo, ".hefesto.yaml", POLICY)
    _commit(repo, "main adds the policy after the branch point")
    review = _review(repo)
    assert review.enforced is True
    assert review.merge_base != review.policy_ref
    assert _findings(review) == [("tests/test_auth.py::test_a", "CT_DELETED", "block", True)]
    assert review.policy_changes == []


def test_stale_branch_does_not_see_entries_added_on_main_as_removed(repo: Path) -> None:
    _write(repo, "app.py", "x = 3\n")
    _commit(repo, "unrelated change on the branch")
    _git(repo, "checkout", "-q", "main")
    _write(
        repo,
        ".hefesto.yaml",
        POLICY
        + "    - id: audit\n"
        + "      requirement: Access is logged.\n"
        + "      tests:\n"
        + "        - tests/test_bill.py::test_b\n"
        + "      enforcement: block\n",
    )
    _commit(repo, "main adds an entry")
    review = _review(repo)
    assert review.policy_changes == []
    assert review.blocking is False


def test_entry_lowered_on_main_is_not_a_weakening_of_the_branch(repo: Path) -> None:
    lowered = POLICY.replace("enforcement: block", "enforcement: warn")
    _write(repo, ".hefesto.yaml", lowered)
    _commit(repo, "branch lowers authz")
    _git(repo, "checkout", "-q", "main")
    _write(repo, ".hefesto.yaml", lowered)
    _commit(repo, "main lowers authz too")
    review = _review(repo)
    assert review.policy_changes == []


def test_file_renamed_on_main_after_the_branch_point_is_still_compared(repo: Path) -> None:
    _write(repo, "tests/test_auth.py", "def test_other():\n    assert 1\n")
    _commit(repo, "branch deletes test_a at the old path")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "mv", "tests/test_auth.py", "tests/test_authz.py")
    _write(repo, ".hefesto.yaml", POLICY.replace("test_auth.py", "test_authz.py"))
    _commit(repo, "main renames the file and updates the policy")
    review = _review(repo)
    assert _findings(review) == [("tests/test_auth.py::test_a", "CT_DELETED", "block", True)]


# ---------------------------------------------------------------- policy integrity


def test_removing_a_block_entry_blocks(repo: Path) -> None:
    _write(repo, ".hefesto.yaml", POLICY.split("    - id: authz")[0] + POLICY.split("block\n")[1])
    _commit(repo, "drop authz")
    review = _review(repo)
    assert review.findings == []
    assert _changes(review) == [("CT_POLICY_WEAKENED", "ENTRY_REMOVED", "authz", None, True)]
    assert review.blocking is True


def test_deleting_the_config_file_blocks(repo: Path) -> None:
    (repo / ".hefesto.yaml").unlink()
    _commit(repo, "drop the config")
    review = _review(repo)
    assert _changes(review) == [
        ("CT_POLICY_WEAKENED", "SECTION_REMOVED", "authz", None, True),
        ("CT_POLICY_WEAKENED", "SECTION_REMOVED", "billing", None, False),
    ]
    assert review.blocking is True


def test_renaming_yaml_to_yml_is_not_a_change(repo: Path) -> None:
    _git(repo, "mv", ".hefesto.yaml", ".hefesto.yml")
    _commit(repo, "rename the config")
    review = _review(repo)
    assert review.policy_changes == []


def test_unreadable_head_config_blocks(repo: Path) -> None:
    _write(repo, ".hefesto.yaml", "critical_tests: [unclosed\n")
    _commit(repo, "break the config")
    review = _review(repo)
    assert _changes(review) == [("CT_POLICY_INVALID", "UNREADABLE", None, None, True)]
    assert "invalid YAML" in review.policy_changes[0].detail
    assert review.findings == []
    assert review.blocking is True


def test_config_broken_at_the_branch_point_and_fixed_on_main_does_not_block(
    tmp_path: Path,
) -> None:
    repo = _init(tmp_path, policy=POLICY + "  bogus: 1\n")
    _write(repo, "app.py", "x = 4\n")
    _commit(repo, "branch does not touch the config")
    _git(repo, "checkout", "-q", "main")
    _write(repo, ".hefesto.yaml", POLICY)
    _commit(repo, "main fixes the config")
    review = _review(repo)
    assert review.enforced is True
    assert review.policy_changes == []
    assert review.blocking is False


def test_rename_with_the_policy_updated_is_migrated(repo: Path) -> None:
    _git(repo, "mv", "tests/test_auth.py", "tests/test_authz.py")
    _write(repo, ".hefesto.yaml", POLICY.replace("test_auth.py", "test_authz.py"))
    _commit(repo, "rename and migrate")
    review = _review(repo)
    assert review.findings == []
    assert _changes(review) == [
        ("CT_POLICY_MIGRATED", "TEST_MOVED", "authz", "tests/test_auth.py::test_a", False)
    ]
    assert review.blocking is False


def test_rename_without_a_policy_update_is_compared_by_content(repo: Path) -> None:
    _git(repo, "mv", "tests/test_auth.py", "tests/test_authz.py")
    _commit(repo, "rename only")
    review = _review(repo)
    assert (review.findings, review.policy_changes) == ([], [])


# ---------------------------------------------------------------- not enforced


def test_section_added_by_the_head_is_not_enforced_yet(tmp_path: Path) -> None:
    repo = _init(tmp_path, policy=None)
    _write(repo, ".hefesto.yaml", POLICY)
    _write(repo, "tests/test_auth.py", "def test_a():\n    pass\n")
    _commit(repo, "add a policy and weaken")
    review = _review(repo)
    assert review.enforced is False
    assert review.findings == []
    assert review.notes and "next" in review.notes[0]
    assert review.blocking is False


def test_unreadable_base_config_is_reported_and_not_enforced(tmp_path: Path) -> None:
    repo = _init(tmp_path, policy="critical_tests:\n  entries: oops\n")
    _write(repo, "tests/test_auth.py", "def test_a():\n    pass\n")
    _commit(repo, "weaken")
    review = _review(repo)
    assert review.enforced is False
    assert [(e.path, e.side, e.blocks) for e in review.errors] == [(".hefesto.yaml", "base", False)]
    assert review.blocking is False


# ---------------------------------------------------------------- serialization


def test_to_dict_shape(repo: Path) -> None:
    _write(repo, "tests/test_auth.py", "def test_other():\n    assert 1\n")
    _commit(repo, "delete test_a")
    data = _review(repo).to_dict(advisory=True)
    assert list(data) == [
        "version",
        "enforced",
        "policy_ref",
        "policy_path",
        "merge_base",
        "blocking",
        "advisory",
        "findings",
        "policy_changes",
        "errors",
        "notes",
    ]
    assert data["version"] == CT_REVIEW_VERSION == 1
    assert (data["blocking"], data["advisory"]) == (True, True)
    assert set(data["findings"][0]) == {
        "nodeid",
        "rule_id",
        "kind",
        "detail",
        "warn_only",
        "enforcement",
        "blocks",
        "entries",
        "base_path",
        "head_path",
        "dedup_key",
    }
    assert data["findings"][0]["entries"] == [
        {
            "id": "authz",
            "requirement": "Users must not access resources they do not own.",
            "enforcement": "block",
        }
    ]
