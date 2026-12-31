"""Critical-test regression guard (opt-in ``critical_tests`` in .hefesto.yaml).

``policy`` parses and validates the config section. ``comparator`` compares a
test file's base and head sources and reports deleted, skipped, trivialized or
weakened tests. Both are pure: no git, no file system, no network.
``git_diff`` computes the merge-base and the changed files (with renames) and
reads file contents at a commit. ``check`` runs both for a base...head range
and attributes each change to its config entry. ``integrity`` reads the policy
at a commit and reports what a head removes or lowers in it. ``review`` runs
everything for ``hefesto pr-review``: the policy at the base commit decides.

Copyright 2026 Narapa LLC, Miami, Florida
"""

from hefesto.critical_tests.check import (
    CheckResult,
    CriticalTestFinding,
    ParseFailure,
    check_critical_tests,
)
from hefesto.critical_tests.comparator import (
    ASSERTS_REDUCED,
    DELETED,
    SKIPPED,
    TRIVIALIZED,
    SourceParseError,
    TestChange,
    compare_tests,
    count_assertions,
)
from hefesto.critical_tests.git_diff import (
    FileChange,
    GitError,
    changed_files,
    merge_base,
    pair_test_files,
    read_file_at,
    resolve_commit,
)
from hefesto.critical_tests.integrity import (
    POLICY_INVALID,
    POLICY_MIGRATED,
    POLICY_WEAKENED,
    PolicyAtRef,
    PolicyChange,
    compare_policies,
    load_policy_at,
)
from hefesto.critical_tests.policy import (
    ENFORCEMENTS,
    CriticalTestEntry,
    CriticalTestsPolicy,
    TestRef,
    parse_critical_tests,
    parse_nodeid,
)
from hefesto.critical_tests.review import (
    CriticalTestsReview,
    ReviewError,
    ReviewFinding,
    review_critical_tests,
)

__all__ = [
    "ASSERTS_REDUCED",
    "DELETED",
    "ENFORCEMENTS",
    "POLICY_INVALID",
    "POLICY_MIGRATED",
    "POLICY_WEAKENED",
    "SKIPPED",
    "TRIVIALIZED",
    "CheckResult",
    "CriticalTestEntry",
    "CriticalTestFinding",
    "CriticalTestsPolicy",
    "CriticalTestsReview",
    "FileChange",
    "GitError",
    "ParseFailure",
    "PolicyAtRef",
    "PolicyChange",
    "ReviewError",
    "ReviewFinding",
    "SourceParseError",
    "TestChange",
    "TestRef",
    "changed_files",
    "check_critical_tests",
    "compare_policies",
    "compare_tests",
    "count_assertions",
    "load_policy_at",
    "merge_base",
    "pair_test_files",
    "parse_critical_tests",
    "parse_nodeid",
    "read_file_at",
    "resolve_commit",
    "review_critical_tests",
]
