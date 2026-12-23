"""Read the critical_tests policy at a commit and compare two versions of it.

``load_policy_at`` reads ``.hefesto.yaml`` (or ``.hefesto.yml``) at a commit,
never from the working tree. ``compare_policies`` reports what a pull
request's head removes or lowers in an older policy:

- ``CT_POLICY_WEAKENED``: an entry or one of its tests is gone, an entry went
  from ``block`` to ``warn``, or the section (or the whole file) is gone.
- ``CT_POLICY_MIGRATED``: a test moved with its file (a git rename) and the
  head lists it at the new path. Not a weakening.
- ``CT_POLICY_INVALID`` (``invalid_head``): the head's config cannot be read.

Adding entries, tests or ``block`` is never reported. A changed
``requirement`` text is not reported either. Which policy decides a pull
request is up to the caller (``hefesto.critical_tests.review``).

Copyright 2026 Narapa LLC, Miami, Florida
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from hefesto.config.project_config import (
    CONFIG_FILENAMES,
    ConfigError,
    parse_critical_tests_section,
)
from hefesto.critical_tests.git_diff import PathLike, read_bytes_at
from hefesto.critical_tests.policy import CriticalTestEntry, CriticalTestsPolicy, TestRef

POLICY_WEAKENED = "CT_POLICY_WEAKENED"
POLICY_MIGRATED = "CT_POLICY_MIGRATED"
POLICY_INVALID = "CT_POLICY_INVALID"

SECTION_REMOVED = "SECTION_REMOVED"
ENTRY_REMOVED = "ENTRY_REMOVED"
TEST_REMOVED = "TEST_REMOVED"
ENFORCEMENT_LOWERED = "ENFORCEMENT_LOWERED"
TEST_MOVED = "TEST_MOVED"
UNREADABLE = "UNREADABLE"

SECTION_KEY = "critical_tests"


@dataclass(frozen=True)
class PolicyChange:
    rule_id: str
    kind: str
    entry_id: Optional[str]
    nodeid: Optional[str]
    enforcement: str  # the base enforcement of the entry it affects
    detail: str

    @property
    def blocks(self) -> bool:
        """True for a weakening or an unreadable head that touches a ``block`` entry."""
        return self.rule_id in (POLICY_WEAKENED, POLICY_INVALID) and self.enforcement == "block"


@dataclass(frozen=True)
class PolicyAtRef:
    """The config file found at a commit, its policy, or why it could not be read."""

    path: Optional[str]
    policy: Optional[CriticalTestsPolicy]
    error: Optional[str]
    mentions_section: bool = False


def _first_line(exc: Exception) -> str:
    return str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__


def _parse_policy(raw: bytes) -> Optional[CriticalTestsPolicy]:
    """The validated section of one config file (raises ConfigError).

    UTF-8 only, as ``hefesto analyze`` reads the file.
    """
    import yaml

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"not valid UTF-8 ({exc.reason} at byte {exc.start})") from exc
    try:
        data: Any = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML: {_first_line(exc)}") from exc
    if data is not None and not isinstance(data, dict):
        raise ConfigError("top level must be a mapping of key: value pairs")
    return parse_critical_tests_section(data)


def load_policy_at(repo: PathLike, ref: str) -> PolicyAtRef:
    """Read ``.hefesto.yaml`` (or ``.hefesto.yml``) at ``ref`` and parse its section."""
    found = [
        (name, raw)
        for name in CONFIG_FILENAMES
        for raw in [read_bytes_at(repo, ref, name)]
        if raw is not None
    ]
    if not found:
        return PolicyAtRef(path=None, policy=None, error=None)
    mentions = any(SECTION_KEY.encode() in raw for _, raw in found)
    if len(found) > 1:
        error = f"both {found[0][0]} and {found[1][0]} exist; keep only one"
        return PolicyAtRef(path=found[0][0], policy=None, error=error, mentions_section=mentions)
    name, raw = found[0]
    try:
        policy = _parse_policy(raw)
    except ConfigError as exc:
        return PolicyAtRef(path=name, policy=None, error=str(exc), mentions_section=mentions)
    return PolicyAtRef(path=name, policy=policy, error=None, mentions_section=mentions)


def _removed_test(entry: CriticalTestEntry, ref: TestRef, head_refs: set, renames: Dict[str, str]):
    """MIGRATED when the head lists the test at its file's new path, else WEAKENED."""
    moved_path = renames.get(ref.path)
    if moved_path is not None and TestRef(moved_path, ref.qualname) in head_refs:
        return PolicyChange(
            POLICY_MIGRATED,
            TEST_MOVED,
            entry.id,
            ref.nodeid,
            entry.enforcement,
            f"moved with its file to {moved_path}::{ref.qualname}",
        )
    return PolicyChange(
        POLICY_WEAKENED,
        TEST_REMOVED,
        entry.id,
        ref.nodeid,
        entry.enforcement,
        f"{ref.nodeid} is no longer listed in entry '{entry.id}'",
    )


def _entry_changes(
    entry: CriticalTestEntry, head_entry: CriticalTestEntry, renames: Dict[str, str]
) -> List[PolicyChange]:
    changes: List[PolicyChange] = []
    if entry.enforcement == "block" and head_entry.enforcement != "block":
        changes.append(
            PolicyChange(
                POLICY_WEAKENED,
                ENFORCEMENT_LOWERED,
                entry.id,
                None,
                entry.enforcement,
                f"entry '{entry.id}' goes from block to {head_entry.enforcement}",
            )
        )
    head_refs = set(head_entry.tests)
    for ref in entry.tests:
        if ref not in head_refs:
            changes.append(_removed_test(entry, ref, head_refs, renames))
    return changes


def compare_policies(
    base: CriticalTestsPolicy,
    head: Optional[CriticalTestsPolicy],
    renames: Optional[Dict[str, str]] = None,
) -> List[PolicyChange]:
    """What the head policy removes or lowers, entry by entry, in base order.

    ``renames`` maps a base test file path to its head path (git renames).
    """
    renames = renames or {}
    if head is None:
        return [
            PolicyChange(
                POLICY_WEAKENED,
                SECTION_REMOVED,
                entry.id,
                None,
                entry.enforcement,
                "the head has no critical_tests section",
            )
            for entry in base.entries
        ]
    head_entries = {entry.id: entry for entry in head.entries}
    changes: List[PolicyChange] = []
    for entry in base.entries:
        head_entry = head_entries.get(entry.id)
        if head_entry is None:
            changes.append(
                PolicyChange(
                    POLICY_WEAKENED,
                    ENTRY_REMOVED,
                    entry.id,
                    None,
                    entry.enforcement,
                    f"entry '{entry.id}' is not in the head policy",
                )
            )
        else:
            changes.extend(_entry_changes(entry, head_entry, renames))
    return changes


def invalid_head(base: CriticalTestsPolicy, error: str) -> List[PolicyChange]:
    """One ``CT_POLICY_INVALID`` change, as strict as the strictest base entry."""
    strictest = "block" if any(e.enforcement == "block" for e in base.entries) else "warn"
    return [
        PolicyChange(
            POLICY_INVALID,
            UNREADABLE,
            None,
            None,
            strictest,
            f"the head config cannot be read ({error}); the base policy applies",
        )
    ]


__all__ = [
    "ENFORCEMENT_LOWERED",
    "ENTRY_REMOVED",
    "POLICY_INVALID",
    "POLICY_MIGRATED",
    "POLICY_WEAKENED",
    "SECTION_REMOVED",
    "TEST_MOVED",
    "TEST_REMOVED",
    "UNREADABLE",
    "PolicyAtRef",
    "PolicyChange",
    "compare_policies",
    "invalid_head",
    "load_policy_at",
]
