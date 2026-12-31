"""Run the critical_tests guard for one pull request (``hefesto pr-review``).

Which policy decides: the one at the base commit as given (``--base``, or
``origin/<base branch>`` on GitHub Actions), read with git, never from the
working tree or the head. A branch that started before the policy, or one of
its entries, was added is still checked against it. Tests are compared from
the merge-base to the head (``check_critical_tests``); a test file that the
base renamed after the merge-base is followed back to its old path.

Policy integrity: what the head changes in the policy, compared with the
merge-base policy, and kept only where the head is weaker than the deciding
policy (``integrity``). A config the head did not change is never reported.

What blocks (``blocking``), only when the base has a valid policy:

- a test finding of a ``block`` entry that is not warn-only;
- ``CT_POLICY_WEAKENED`` or ``CT_POLICY_INVALID`` on a ``block`` entry;
- a test file of a ``block`` entry that the head side cannot parse.

Nothing here sets an exit code or prints.

Copyright 2026 Narapa LLC, Miami, Florida
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

from hefesto.config.project_config import CONFIG_FILENAMES
from hefesto.critical_tests.check import CriticalTestFinding, ParseFailure, check_critical_tests
from hefesto.critical_tests.git_diff import (
    RENAMED,
    FileChange,
    PathLike,
    changed_files,
    merge_base,
    resolve_commit,
)
from hefesto.critical_tests.integrity import (
    ENFORCEMENT_LOWERED,
    PolicyAtRef,
    PolicyChange,
    compare_policies,
    invalid_head,
    load_policy_at,
)
from hefesto.critical_tests.policy import CriticalTestsPolicy, TestRef

CT_REVIEW_VERSION = 1


@dataclass(frozen=True)
class EntryRef:
    id: str
    requirement: str
    enforcement: str


@dataclass(frozen=True)
class ReviewFinding:
    """One test change, with every entry that lists the test."""

    nodeid: str
    rule_id: str
    kind: str
    detail: str
    warn_only: bool
    enforcement: str  # the strictest of ``entries``
    blocks: bool
    entries: Tuple[EntryRef, ...]
    base_path: str
    head_path: Optional[str]
    dedup_key: str


@dataclass(frozen=True)
class ReviewError:
    path: Optional[str]
    side: str  # "base" or "head"
    message: str
    blocks: bool


@dataclass
class CriticalTestsReview:
    enforced: bool  # the base has a valid policy
    policy_ref: str  # the base commit the policy was read from
    policy_path: Optional[str]
    merge_base: str
    findings: List[ReviewFinding] = field(default_factory=list)
    policy_changes: List[PolicyChange] = field(default_factory=list)
    errors: List[ReviewError] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def blocking(self) -> bool:
        return (
            any(f.blocks for f in self.findings)
            or any(c.blocks for c in self.policy_changes)
            or any(e.blocks for e in self.errors)
        )

    def to_dict(self, advisory: bool = False) -> Dict[str, Any]:
        return {
            "version": CT_REVIEW_VERSION,
            "enforced": self.enforced,
            "policy_ref": self.policy_ref,
            "policy_path": self.policy_path,
            "merge_base": self.merge_base,
            "blocking": self.blocking,
            "advisory": advisory,
            "findings": [_finding_dict(f) for f in self.findings],
            "policy_changes": [_change_dict(c) for c in self.policy_changes],
            "errors": [asdict(e) for e in self.errors],
            "notes": list(self.notes),
        }


def _dedup_key(*parts: Optional[str]) -> str:
    payload = "|".join(["critical_tests", *(part or "" for part in parts)])
    digest = hashlib.sha256(payload.encode("utf-8", errors="surrogateescape")).hexdigest()
    return f"sha256:{digest}"


def _finding_dict(finding: ReviewFinding) -> Dict[str, Any]:
    data = asdict(finding)
    data["entries"] = [asdict(entry) for entry in finding.entries]
    return data


def _change_dict(change: PolicyChange) -> Dict[str, Any]:
    data = asdict(change)
    data["blocks"] = change.blocks
    data["dedup_key"] = _dedup_key(change.rule_id, change.kind, change.entry_id, change.nodeid)
    return data


# ---------------------------------------------------------------- helpers


def _has_section(found: PolicyAtRef) -> bool:
    return found.policy is not None or (found.error is not None and found.mentions_section)


def _with_paths(policy: CriticalTestsPolicy, paths: Dict[str, str]) -> CriticalTestsPolicy:
    """``policy`` with each test path replaced through ``paths``."""
    if not paths:
        return policy
    entries = tuple(
        replace(
            entry,
            tests=tuple(
                TestRef(paths.get(ref.path, ref.path), ref.qualname) for ref in entry.tests
            ),
        )
        for entry in policy.entries
    )
    return replace(policy, entries=entries)


def _renames(changes: List[FileChange]) -> Dict[str, str]:
    return {
        c.old_path: c.new_path
        for c in changes
        if c.status == RENAMED and c.old_path is not None and c.new_path is not None
    }


def _touches_config(changes: List[FileChange]) -> bool:
    return any(
        path in CONFIG_FILENAMES
        for change in changes
        for path in (change.old_path, change.new_path)
    )


def _aggregate(findings: List[CriticalTestFinding]) -> List[ReviewFinding]:
    """One finding per (test, rule), listing every entry that names the test."""
    grouped: Dict[Tuple[str, str], List[CriticalTestFinding]] = {}
    for finding in findings:
        grouped.setdefault((finding.nodeid, finding.rule_id), []).append(finding)
    out: List[ReviewFinding] = []
    for (nodeid, rule_id), group in grouped.items():
        first = group[0]
        entries = tuple(
            {f.entry_id: EntryRef(f.entry_id, f.requirement, f.enforcement) for f in group}.values()
        )
        enforcement = "block" if any(e.enforcement == "block" for e in entries) else "warn"
        out.append(
            ReviewFinding(
                nodeid=nodeid,
                rule_id=rule_id,
                kind=first.kind,
                detail=first.detail,
                warn_only=first.warn_only,
                enforcement=enforcement,
                blocks=enforcement == "block" and not first.warn_only,
                entries=entries,
                base_path=first.base_path,
                head_path=first.head_path,
                dedup_key=_dedup_key(rule_id, nodeid),
            )
        )
    return out


def _parse_errors(failures: List[ParseFailure], policy: CriticalTestsPolicy) -> List[ReviewError]:
    block_ids = {entry.id for entry in policy.entries if entry.enforcement == "block"}
    return [
        ReviewError(
            path=failure.head_path if failure.side == "head" else failure.base_path,
            side=failure.side,
            message=f"{failure.message}; its mapped tests were not compared",
            blocks=failure.side == "head" and any(i in block_ids for i in failure.entry_ids),
        )
        for failure in failures
    ]


def _weaker_than(changes: List[PolicyChange], deciding: CriticalTestsPolicy) -> List[PolicyChange]:
    """Keep the changes that leave the head weaker than ``deciding``.

    A change to an entry or test the deciding policy no longer has, or a lower
    enforcement the deciding policy already has, came from the base branch.
    """
    entries = {entry.id: entry for entry in deciding.entries}
    kept: List[PolicyChange] = []
    for change in changes:
        entry = entries.get(change.entry_id or "")
        if entry is None:
            continue
        if change.kind == ENFORCEMENT_LOWERED and entry.enforcement != "block":
            continue
        if change.nodeid is not None and change.nodeid not in {r.nodeid for r in entry.tests}:
            continue
        kept.append(replace(change, enforcement=entry.enforcement))
    return kept


def _not_enforced(
    review: CriticalTestsReview, at_base: PolicyAtRef, at_mb: PolicyAtRef, at_head: PolicyAtRef
) -> None:
    if at_base.error is not None:
        review.errors.append(
            ReviewError(
                at_base.path,
                "base",
                f"the base config cannot be read ({at_base.error}); "
                "critical tests were not checked",
                blocks=False,
            )
        )
    elif at_head.error is not None and at_head.mentions_section:
        review.errors.append(
            ReviewError(
                at_head.path,
                "head",
                f"the head config cannot be read ({at_head.error})",
                blocks=False,
            )
        )
    elif at_head.policy is not None and at_mb.policy is None:
        review.notes.append(
            "the head adds a critical_tests section; it is enforced on the next pull requests, "
            "once this one merges"
        )
    else:
        review.notes.append("the base has no critical_tests section, so nothing is enforced")


# ---------------------------------------------------------------- entry point


def review_critical_tests(
    repo: PathLike, base: str, head: str = "HEAD"
) -> Optional[CriticalTestsReview]:
    """Check one pull request range; None when no config has a critical_tests section."""
    base_sha = resolve_commit(repo, base)
    mb = merge_base(repo, base_sha, head)
    at_base = load_policy_at(repo, base_sha)
    at_mb = at_base if mb == base_sha else load_policy_at(repo, mb)
    at_head = load_policy_at(repo, head)
    if not any(_has_section(found) for found in (at_base, at_mb, at_head)):
        return None
    review = CriticalTestsReview(
        enforced=at_base.policy is not None,
        policy_ref=base_sha,
        policy_path=at_base.path,
        merge_base=mb,
    )
    if at_base.policy is None:
        _not_enforced(review, at_base, at_mb, at_head)
        return review

    # The deciding policy names paths at the base; compare at merge-base paths.
    base_to_mb = {} if mb == base_sha else _renames(changed_files(repo, mb, base_sha))
    deciding = _with_paths(at_base.policy, {new: old for old, new in base_to_mb.items()})
    check = check_critical_tests(repo, deciding, base_sha, head)
    review.findings = _aggregate(check.findings)
    review.errors = _parse_errors(check.parse_failures, deciding)
    review.policy_changes = _policy_changes(changed_files(repo, mb, head), at_mb, at_head, deciding)
    return review


def _policy_changes(
    pr_changes: List[FileChange],
    at_mb: PolicyAtRef,
    at_head: PolicyAtRef,
    deciding: CriticalTestsPolicy,
) -> List[PolicyChange]:
    """What the pull request changes in the policy, where the head is weaker."""
    if not _touches_config(pr_changes):
        return []
    if at_head.error is not None:
        return invalid_head(deciding, at_head.error)
    if at_mb.policy is None:
        return []
    changes = compare_policies(at_mb.policy, at_head.policy, _renames(pr_changes))
    return _weaker_than(changes, deciding)


__all__ = [
    "CT_REVIEW_VERSION",
    "CriticalTestsReview",
    "EntryRef",
    "ReviewError",
    "ReviewFinding",
    "review_critical_tests",
]
