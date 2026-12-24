import subprocess
from pathlib import Path

import pytest

from hefesto.critical_tests.integrity import (
    ENFORCEMENT_LOWERED,
    ENTRY_REMOVED,
    POLICY_INVALID,
    POLICY_MIGRATED,
    POLICY_WEAKENED,
    SECTION_REMOVED,
    TEST_MOVED,
    TEST_REMOVED,
    compare_policies,
    invalid_head,
    load_policy_at,
)
from hefesto.critical_tests.policy import parse_critical_tests


def _policy(*entries, enforcement=None):
    data = {"entries": list(entries)}
    if enforcement is not None:
        data["enforcement"] = enforcement
    return parse_critical_tests(data)


def _entry(entry_id, tests, enforcement=None, requirement="Something must hold."):
    entry = {"id": entry_id, "requirement": requirement, "tests": list(tests)}
    if enforcement is not None:
        entry["enforcement"] = enforcement
    return entry


AUTH = "tests/test_auth.py::test_a"
AUTH_2 = "tests/test_auth.py::TestAdmin::test_b"
BILL = "tests/test_bill.py::test_c"

BASE = _policy(
    _entry("authz", [AUTH, AUTH_2], "block"),
    _entry("billing", [BILL]),
)


def _summary(changes):
    return [(c.rule_id, c.kind, c.entry_id, c.nodeid, c.enforcement) for c in changes]


def test_identical_policies_report_nothing():
    head = _policy(_entry("authz", [AUTH, AUTH_2], "block"), _entry("billing", [BILL]))
    assert compare_policies(BASE, head) == []


def test_additions_and_stricter_enforcement_are_not_reported():
    head = _policy(
        _entry("authz", [AUTH, AUTH_2, "tests/test_auth.py::test_new"], "block"),
        _entry("billing", [BILL], "block"),
        _entry("audit", ["tests/test_audit.py::test_log"]),
    )
    assert compare_policies(BASE, head) == []


def test_changed_requirement_text_is_not_reported():
    head = _policy(
        _entry("authz", [AUTH, AUTH_2], "block", requirement="Reworded."),
        _entry("billing", [BILL]),
    )
    assert compare_policies(BASE, head) == []


def test_removed_entry_is_weakened_with_its_base_enforcement():
    head = _policy(_entry("billing", [BILL]))
    assert _summary(compare_policies(BASE, head)) == [
        (POLICY_WEAKENED, ENTRY_REMOVED, "authz", None, "block")
    ]


def test_renamed_entry_id_counts_as_removed():
    head = _policy(_entry("authorization", [AUTH, AUTH_2], "block"), _entry("billing", [BILL]))
    assert _summary(compare_policies(BASE, head)) == [
        (POLICY_WEAKENED, ENTRY_REMOVED, "authz", None, "block")
    ]


def test_removed_test_is_weakened():
    head = _policy(_entry("authz", [AUTH], "block"), _entry("billing", [BILL]))
    assert _summary(compare_policies(BASE, head)) == [
        (POLICY_WEAKENED, TEST_REMOVED, "authz", AUTH_2, "block")
    ]


def test_block_lowered_to_warn_is_weakened():
    head = _policy(_entry("authz", [AUTH, AUTH_2], "warn"), _entry("billing", [BILL]))
    assert _summary(compare_policies(BASE, head)) == [
        (POLICY_WEAKENED, ENFORCEMENT_LOWERED, "authz", None, "block")
    ]


def test_section_default_lowered_reaches_inheriting_entries_only():
    base = _policy(
        _entry("authz", [AUTH]),
        _entry("billing", [BILL], "block"),
        enforcement="block",
    )
    head = _policy(
        _entry("authz", [AUTH]),
        _entry("billing", [BILL], "block"),
        enforcement="warn",
    )
    assert _summary(compare_policies(base, head)) == [
        (POLICY_WEAKENED, ENFORCEMENT_LOWERED, "authz", None, "block")
    ]


def test_missing_head_section_removes_every_entry():
    assert _summary(compare_policies(BASE, None)) == [
        (POLICY_WEAKENED, SECTION_REMOVED, "authz", None, "block"),
        (POLICY_WEAKENED, SECTION_REMOVED, "billing", None, "warn"),
    ]


def test_test_moved_with_its_file_is_migrated():
    head = _policy(
        _entry("authz", ["tests/test_authz.py::test_a", AUTH_2], "block"),
        _entry("billing", [BILL]),
    )
    renames = {"tests/test_auth.py": "tests/test_authz.py"}
    changes = compare_policies(BASE, head, renames)
    assert _summary(changes) == [(POLICY_MIGRATED, TEST_MOVED, "authz", AUTH, "block")]
    assert "tests/test_authz.py::test_a" in changes[0].detail
    assert not changes[0].blocks


def test_new_path_without_a_git_rename_is_weakened():
    head = _policy(
        _entry("authz", ["tests/test_authz.py::test_a", AUTH_2], "block"),
        _entry("billing", [BILL]),
    )
    assert _summary(compare_policies(BASE, head)) == [
        (POLICY_WEAKENED, TEST_REMOVED, "authz", AUTH, "block")
    ]


def test_rename_to_another_test_name_is_weakened():
    head = _policy(
        _entry("authz", ["tests/test_authz.py::test_other", AUTH_2], "block"),
        _entry("billing", [BILL]),
    )
    renames = {"tests/test_auth.py": "tests/test_authz.py"}
    assert _summary(compare_policies(BASE, head, renames)) == [
        (POLICY_WEAKENED, TEST_REMOVED, "authz", AUTH, "block")
    ]


@pytest.mark.parametrize(
    "rule_id, enforcement, blocks",
    [
        (POLICY_WEAKENED, "block", True),
        (POLICY_WEAKENED, "warn", False),
        (POLICY_INVALID, "block", True),
        (POLICY_INVALID, "warn", False),
        (POLICY_MIGRATED, "block", False),
    ],
)
def test_only_weakened_or_invalid_on_a_block_entry_blocks(rule_id, enforcement, blocks):
    from hefesto.critical_tests.integrity import PolicyChange

    change = PolicyChange(rule_id, "KIND", "e", None, enforcement, "detail")
    assert change.blocks is blocks


def test_invalid_head_takes_the_strictest_base_enforcement():
    (change,) = invalid_head(BASE, "invalid YAML: boom")
    assert (change.rule_id, change.enforcement, change.blocks) == (POLICY_INVALID, "block", True)
    assert "invalid YAML: boom" in change.detail
    (warn_only,) = invalid_head(_policy(_entry("billing", [BILL])), "boom")
    assert (warn_only.enforcement, warn_only.blocks) == ("warn", False)


# ---------------------------------------------------------------- load_policy_at

CONFIG = """\
critical_tests:
  entries:
    - id: authz
      requirement: Users must not access resources they do not own.
      tests:
        - tests/test_auth.py::test_a
      enforcement: block
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    return tmp_path


def test_no_config_file(repo: Path):
    sha = _commit(repo, "empty")
    found = load_policy_at(repo, sha)
    assert (found.path, found.policy, found.error) == (None, None, None)


def test_section_is_parsed_at_the_ref(repo: Path):
    (repo / ".hefesto.yaml").write_text(CONFIG)
    first = _commit(repo, "policy")
    (repo / ".hefesto.yaml").write_text("exclude: []\n")
    second = _commit(repo, "no policy")
    found = load_policy_at(repo, first)
    assert found.path == ".hefesto.yaml"
    assert found.error is None
    assert [e.id for e in found.policy.entries] == ["authz"]
    later = load_policy_at(repo, second)
    assert (later.path, later.policy, later.error) == (".hefesto.yaml", None, None)
    assert later.mentions_section is False


def test_yml_name_is_found(repo: Path):
    (repo / ".hefesto.yml").write_text(CONFIG)
    found = load_policy_at(repo, _commit(repo, "yml"))
    assert found.path == ".hefesto.yml"
    assert found.policy is not None


def test_both_names_are_an_error(repo: Path):
    (repo / ".hefesto.yaml").write_text(CONFIG)
    (repo / ".hefesto.yml").write_text(CONFIG)
    found = load_policy_at(repo, _commit(repo, "both"))
    assert found.policy is None
    assert "keep only one" in found.error
    assert found.mentions_section is True


@pytest.mark.parametrize(
    "text, fragment",
    [
        ("critical_tests: [unclosed\n", "invalid YAML"),
        ("- critical_tests\n", "top level must be a mapping"),
        ("critical_tests:\n  entries: []\n", "at least one entry"),
        ("critical_tests:\n  bogus: 1\n  entries: []\n", "unknown key 'bogus'"),
    ],
)
def test_unreadable_section_is_an_error(repo: Path, text: str, fragment: str):
    (repo / ".hefesto.yaml").write_text(text)
    found = load_policy_at(repo, _commit(repo, "bad"))
    assert found.policy is None
    assert fragment in found.error
    assert found.mentions_section is True


def test_not_utf8_config_is_an_error_not_a_crash(repo: Path):
    (repo / ".hefesto.yaml").write_bytes(CONFIG.encode() + b"# caf\xe9\n")
    found = load_policy_at(repo, _commit(repo, "latin-1"))
    assert found.policy is None
    assert found.error
