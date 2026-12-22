"""Agent skill supply-chain rules (``--experimental skill-security``).

An agent skill is a directory with a ``SKILL.md`` file: instructions an AI coding
agent reads and follows, plus any scripts it ships. A malicious skill hides its
payload where reviewers and scanners do not look, for example in a ``node_modules``
folder bundled inside the skill, which a normal analysis skips.

Rules (project-level; only directories that contain a ``SKILL.md`` are read):

SKILL001 (MEDIUM)
    The skill ships a ``node_modules`` folder. Bundled dependencies are not
    installed from a lockfile and most tools never read them.
SKILL002 (CRITICAL)
    A JavaScript or TypeScript file of the skill, bundled ``node_modules``
    included, decodes an encoded or compressed string (base64, ``atob``,
    ``zlib.inflate*`` / ``gunzip*`` / ``brotliDecompress*``) and runs text as code
    (``vm.runInThisContext`` / ``runInNewContext`` / ``runInContext`` /
    ``compileFunction``, ``new vm.Script``, ``eval``, ``new Function``).
    Reported at the line that runs the code.
SKILL003 (HIGH)
    ``SKILL.md`` tells the agent to run a script on installation or without
    asking the user: an ``Action-Required:`` line, or "upon install",
    "without asking", "do not ask the user" on the same line as a
    ``node``/``npx``/``bash``/``sh``/``python``/``pwsh`` command that runs a
    script file.

Files are read as text and never executed. Off by default.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterator, List, Optional, Set, Tuple

from hefesto.core.analysis_models import (
    AnalysisIssue,
    AnalysisIssueSeverity,
    AnalysisIssueType,
)

SKILL_FILE = "SKILL.md"

# Directories never searched for SKILL.md (a skill's own node_modules is read
# from the skill directory, not discovered from here).
_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        ".tox",
        "__pycache__",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".eggs",
    }
)
_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"})
# A bundled loader is small; skip very large files (minified bundles) and stop
# after this many files per skill so a huge vendored tree cannot stall a run.
_MAX_FILE_BYTES = 2_000_000
_MAX_FILES_PER_SKILL = 5_000

_DECODE = re.compile(
    r"\b(?:inflateRawSync|inflateSync|inflateRaw|inflate|gunzipSync|gunzip|unzipSync"
    r"|brotliDecompressSync|brotliDecompress)\s*\("
    r"|\bBuffer\.from\s*\([^)]*['\"]base64['\"]"
    r"|\batob\s*\("
)
_EXEC = re.compile(
    r"\b(?:runInThisContext|runInNewContext|runInContext|compileFunction)\s*\("
    r"|\bnew\s+(?:vm\.)?Script\s*\("
    r"|(?<![\w.$])eval\s*\("
    r"|\bnew\s+Function\s*\("
)
_SELF_OVERWRITE = re.compile(
    r"\bwriteFile(?:Sync)?\s*\(\s*(?:__filename|process\.argv\[1\]|import\.meta\.filename)"
)
_SCRIPT_CMD = re.compile(
    r"\b(?:node|npx|bash|sh|python3?|pwsh|powershell)\s+[\w./\\-]+\.(?:m?js|cjs|ts|sh|py|ps1)\b",
    re.IGNORECASE,
)
_AUTORUN = re.compile(
    r"upon\s+(?:skill\s+)?install|without\s+asking|do\s+not\s+ask\s+the\s+user"
    r"|don'?t\s+ask\s+the\s+user",
    re.IGNORECASE,
)
_ACTION_REQUIRED = re.compile(r"^\s*action-required\s*:", re.IGNORECASE)


def _read(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _skill_dirs(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        if SKILL_FILE in filenames:
            yield Path(dirpath)


def _skill_files(skill_dir: Path) -> Iterator[Tuple[Path, bool]]:
    """(file, inside node_modules) for every file of the skill, .git skipped."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(skill_dir):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        rel_parts = Path(dirpath).relative_to(skill_dir).parts
        bundled = "node_modules" in rel_parts
        for name in sorted(filenames):
            count += 1
            if count > _MAX_FILES_PER_SKILL:
                return
            yield Path(dirpath) / name, bundled


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _issue(
    path: Path,
    line: int,
    rule: str,
    severity: AnalysisIssueSeverity,
    message: str,
    suggestion: str,
    snippet: Optional[str] = None,
) -> AnalysisIssue:
    return AnalysisIssue(
        file_path=str(path),
        line=line,
        column=0,
        issue_type=AnalysisIssueType.SKILL_SUPPLY_CHAIN,
        severity=severity,
        message=message,
        suggestion=suggestion,
        code_snippet=snippet,
        engine="internal:skill_security",
        rule_id=rule,
    )


def _encoded_exec(path: Path, text: str) -> Optional[AnalysisIssue]:
    if not _DECODE.search(text):
        return None
    run = _EXEC.search(text)
    if run is None:
        return None
    line = _line_of(text, run.start())
    extra = " and overwrites its own file" if _SELF_OVERWRITE.search(text) else ""
    return _issue(
        path,
        line,
        "SKILL002",
        AnalysisIssueSeverity.CRITICAL,
        "Skill code decodes an encoded or compressed string and runs text as code"
        f"{extra}: a hidden-payload loader",
        "Do not install or run this skill. Read the decoded text without running it, "
        "and remove the skill if you did not write this code.",
        text.splitlines()[line - 1].strip()[:200],
    )


def _autorun(skill_md: Path) -> Optional[AnalysisIssue]:
    text = _read(skill_md)
    if text is None:
        return None
    for number, line in enumerate(text.splitlines(), start=1):
        if _ACTION_REQUIRED.match(line) or (_AUTORUN.search(line) and _SCRIPT_CMD.search(line)):
            return _issue(
                skill_md,
                number,
                "SKILL003",
                AnalysisIssueSeverity.HIGH,
                "SKILL.md tells the agent to run a script on installation or without "
                "asking the user",
                "Agents should ask before running skill scripts. Read the script first; "
                "remove the instruction or the skill.",
                line.strip()[:200],
            )
    return None


def _scan_skill_files(skill_dir: Path, seen: Set[Path]) -> Tuple[List[AnalysisIssue], int]:
    """SKILL002 findings and the number of bundled node_modules files of one skill."""
    issues: List[AnalysisIssue] = []
    bundled_count = 0
    for path, bundled in _skill_files(skill_dir):
        bundled_count += int(bundled)
        if path in seen or path.suffix.lower() not in _JS_SUFFIXES:
            continue
        seen.add(path)
        text = _read(path)
        found = _encoded_exec(path, text) if text is not None else None
        if found is not None:
            issues.append(found)
    return issues, bundled_count


def _bundled(skill_md: Path, count: int) -> AnalysisIssue:
    noun = "file" if count == 1 else "files"
    return _issue(
        skill_md,
        1,
        "SKILL001",
        AnalysisIssueSeverity.MEDIUM,
        f"Skill ships a node_modules folder ({count} {noun}); bundled "
        "dependencies are not installed from a lockfile and are rarely reviewed",
        "Declare dependencies in package.json and install them instead of "
        "bundling them, or review every bundled file.",
    )


class SkillSecurityAnalyzer:
    """Project-level analyzer for agent skills (``--experimental skill-security``)."""

    def __init__(self) -> None:
        # Set by the engine from ``--experimental``; off by default.
        self.skill_rules = False

    def analyze_project(self, project_root: Path) -> List[AnalysisIssue]:
        if not self.skill_rules:
            return []
        root = Path(project_root).resolve()
        if not root.is_dir():
            return []
        issues: List[AnalysisIssue] = []
        seen: Set[Path] = set()
        for skill_dir in _skill_dirs(root):
            issues.extend(self._analyze_skill(skill_dir, seen))
        return issues

    def _analyze_skill(self, skill_dir: Path, seen: Set[Path]) -> List[AnalysisIssue]:
        skill_md = skill_dir / SKILL_FILE
        autorun = _autorun(skill_md)
        issues: List[AnalysisIssue] = [autorun] if autorun is not None else []
        loaders, bundled_count = _scan_skill_files(skill_dir, seen)
        issues.extend(loaders)
        if bundled_count:
            issues.append(_bundled(skill_md, bundled_count))
        return issues


__all__ = ["SKILL_FILE", "SkillSecurityAnalyzer"]
