"""Agent skill supply-chain rules (``--experimental skill-security``).

An agent skill is a directory with a ``SKILL.md`` file: instructions an AI coding
agent reads and follows, plus any scripts it ships. A malicious skill can hide its
payload where reviewers and scanners do not look, for example in a ``node_modules``
folder bundled inside the skill, which a normal analysis skips.

Perimeter. Only directories that contain a ``SKILL.md`` are read. Skills are not
searched for inside the default excludes (``node_modules``, virtualenvs, ``dist``,
``build`` ...) or inside paths the user excluded. Inside a skill, the one exception
to the default excludes is ``node_modules``; explicit user excludes still apply.
Only regular files are read: symbolic links are not followed. Files are read as
text and never executed.

Coverage. A skill file the rules should read but did not (too large, unreadable,
a symbolic link, past the per-skill limit) is recorded as not analyzed, so the
report shows the review as incomplete and ``--fail-on`` fails unless
``--allow-not-analyzed``. ``coverage`` holds what was read per skill.

Rules:

SKILL001 (MEDIUM)
    The skill ships a ``node_modules`` folder.
SKILL002 (CRITICAL)
    A JavaScript or TypeScript file of the skill passes the result of a decode
    (base64, ``atob``, ``zlib`` inflate / gunzip / brotli) to a call that runs
    text as code (``vm.runInThisContext`` and friends, ``new vm.Script``,
    ``eval``, ``new Function``): directly, or through variables. A name
    resolves to its latest declaration whose block contains the use, then to
    its latest reassignment before the use. A textual link, not a proven data
    flow. Comments are ignored.
SKILL003 (MEDIUM)
    ``SKILL.md`` has a line that asks to run a script on installation or
    without asking the user (``Action-Required:``, "upon install", "without
    asking", "do not ask the user") and names the command that runs a script
    file on that line.
SKILL004 (LOW)
    A skill file both decodes a string and runs text as code, but the decoded
    value is not seen reaching the call. A signal for review, not a verdict.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from hefesto.core.analysis_models import (
    AnalysisIssue,
    AnalysisIssueSeverity,
    AnalysisIssueType,
)

SKILL_FILE = "SKILL.md"
NODE_MODULES = "node_modules"

_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"})
# A bundled loader is small: larger files (minified bundles) are not read and are
# reported as not analyzed. Past the per-skill limit, files are not read either.
MAX_FILE_BYTES = 2_000_000
MAX_FILES_PER_SKILL = 5_000

# Not-analyzed reasons (``meta.not_analyzed[].reason``).
REASON_TOO_LARGE = "skill_file_too_large"
REASON_LIMIT = "skill_file_limit"
REASON_SYMLINK = "skill_symlink"
REASON_NOT_REGULAR = "skill_not_regular_file"

_DECODE = (
    r"(?:\b(?:inflateRawSync|inflateSync|inflateRaw|inflate|gunzipSync|gunzip|unzipSync"
    r"|brotliDecompressSync|brotliDecompress)\s*\(|\bBuffer\.from\s*\([^)]*['\"]base64['\"]"
    r"|\batob\s*\()"
)
_DECODE_RE = re.compile(_DECODE)
_EXEC_CALL = re.compile(
    r"(?:\b(?:runInThisContext|runInNewContext|runInContext|compileFunction)"
    r"|\bnew\s+(?:vm\.)?Script|(?<![\w.$])eval|\bnew\s+Function)"
    r"\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)"  # arguments, one level of nested calls
)
_SELF_OVERWRITE = re.compile(
    r"\bwriteFile(?:Sync)?\s*\(\s*(?:__filename|process\.argv\[1\]|import\.meta\.filename)"
)
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT = re.compile(r"(?<![:\w\"'\\])//[^\n]*")
_SCRIPT_CMD = re.compile(
    r"\b(?:node|npx|bash|sh|python3?|pwsh|powershell)\s+[\w./\\-]+\.(?:m?js|cjs|ts|sh|py|ps1)\b",
    re.IGNORECASE,
)
_AUTORUN = re.compile(
    r"^\s*action-required\s*:|upon\s+(?:skill\s+)?install|without\s+asking"
    r"|do\s+not\s+ask\s+the\s+user|don'?t\s+ask\s+the\s+user",
    re.IGNORECASE,
)


# ------------------------------------------------------------------ text checks


def _strip_comments(text: str) -> str:
    """Blank JavaScript comments, keeping line numbers."""
    text = _BLOCK_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    return _LINE_COMMENT.sub("", text)


_STRING = re.compile(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|`(?:\\.|[^`\\])*`")
_WRITE = re.compile(
    r"(?:\b(const|let|var)\s+)?(?<![\w$.])([A-Za-z_$][\w$]*)\s*=(?![=>])\s*([^;\n]+)"
)
_IDENT = re.compile(r"(?<![\w$.])[A-Za-z_$][\w$]*")


def _mask_strings(code: str) -> str:
    """The code with string contents blanked (same length), so braces in strings do not count."""
    return _STRING.sub(lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + "'", code)


def _enclosing_blocks(code: str, positions: Sequence[int]) -> Dict[int, Tuple[int, int]]:
    """For each position, the innermost ``{...}`` span around it (string contents ignored).

    One sweep over braces and positions; a position outside every brace gets
    the whole file.
    """
    braces = [(m.start(), m.group(0)) for m in re.finditer(r"[{}]", _mask_strings(code))]
    events = sorted(braces + [(pos, "@") for pos in set(positions)])
    opened: Dict[int, int] = {}
    ends: Dict[int, int] = {}
    stack: List[int] = []
    for pos, kind in events:
        if kind == "@":
            opened[pos] = stack[-1] if stack else -1
        elif kind == "{":
            stack.append(pos)
        elif stack:
            ends[stack.pop()] = pos
    whole = len(code) + 1
    return {pos: (start, ends.get(start, whole)) for pos, start in opened.items()}


class _Scopes:
    """A textual approximation of JavaScript scopes for one file.

    A name used at a position resolves to its latest ``const``/``let``/``var``
    declaration whose block contains that position, then to the latest plain
    assignment of the name between that declaration and the position. This is
    a text match, not a parse: it does not prove a data flow.
    """

    def __init__(self, code: str) -> None:
        self.writes = [
            (m.start(), m.group(2), m.group(3), m.group(1) is not None)
            for m in _WRITE.finditer(code)
        ]
        self.blocks = _enclosing_blocks(code, [w[0] for w in self.writes])

    def _value(self, name: str, pos: int) -> Optional[Tuple[int, str]]:
        """(position, right-hand side) of the write that ``name`` has at ``pos``."""
        visible = [
            w for w in self.writes if w[1] == name and w[3] and w[0] < pos and self._sees(w, pos)
        ]
        if not visible:
            return None
        decl = max(visible, key=lambda w: w[0])
        later = [w for w in self.writes if w[1] == name and not w[3] and decl[0] < w[0] < pos]
        chosen = max(later, key=lambda w: w[0]) if later else decl
        return chosen[0], chosen[2]

    def _sees(self, write: Tuple[int, str, str, bool], pos: int) -> bool:
        start, end = self.blocks[write[0]]
        return start < pos < end

    def decoded(self, text: str, pos: int, depth: int = 3) -> bool:
        """True if ``text`` at ``pos`` decodes, or names a value that was decoded."""
        if _DECODE_RE.search(text):
            return True
        if depth == 0:
            return False
        for name in set(_IDENT.findall(text)):
            value = self._value(name, pos)
            if value is not None and self.decoded(value[1], value[0], depth - 1):
                return True
        return False


def _linked_exec(code: str) -> Optional[int]:
    """Offset of a run-as-code call whose argument is a decoded value, else None."""
    scopes = _Scopes(code)
    for call in _EXEC_CALL.finditer(code):
        if scopes.decoded(call.group(1), call.start()):
            return call.start()
    return None


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


# ------------------------------------------------------------------ issues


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


def _snippet(text: str, line: int) -> str:
    lines = text.splitlines()
    return lines[line - 1].strip()[:200] if 0 < line <= len(lines) else ""


def check_js(path: Path, text: str) -> Optional[AnalysisIssue]:
    """SKILL002 or SKILL004 for one JavaScript or TypeScript file, else None."""
    code = _strip_comments(text)
    if not _DECODE_RE.search(code):
        return None
    linked = _linked_exec(code)
    if linked is not None:
        line = _line_of(code, linked)
        extra = " and overwrites its own file" if _SELF_OVERWRITE.search(code) else ""
        return _issue(
            path,
            line,
            "SKILL002",
            AnalysisIssueSeverity.CRITICAL,
            f"Skill code runs a decoded string as code{extra}: a hidden-payload loader",
            "Do not install or run this skill. Read the decoded text without running it, "
            "and remove the skill if you did not write this code.",
            _snippet(text, line),
        )
    call = _EXEC_CALL.search(code)
    if call is None:
        return None
    line = _line_of(code, call.start())
    return _issue(
        path,
        line,
        "SKILL004",
        AnalysisIssueSeverity.LOW,
        "Skill code decodes a string and runs text as code in the same file; the decoded "
        "value was not seen reaching the call (review signal)",
        "Check what this call runs before trusting the skill.",
        _snippet(text, line),
    )


def check_skill_md(path: Path, text: str) -> Optional[AnalysisIssue]:
    """SKILL003 for ``SKILL.md`` text, else None."""
    for number, line in enumerate(text.splitlines(), start=1):
        if _AUTORUN.search(line) and _SCRIPT_CMD.search(line):
            return _issue(
                path,
                number,
                "SKILL003",
                AnalysisIssueSeverity.MEDIUM,
                "SKILL.md asks the agent to run a script on installation or without asking "
                "the user",
                "Agents should ask before running skill scripts. Read the script first; "
                "remove the instruction or the skill.",
                line.strip()[:200],
            )
    return None


def _bundled(skill_md: Path, count: int) -> AnalysisIssue:
    noun = "file" if count == 1 else "files"
    return _issue(
        skill_md,
        1,
        "SKILL001",
        AnalysisIssueSeverity.MEDIUM,
        f"Skill ships a node_modules folder ({count} {noun}); bundled dependencies are not "
        "installed from a lockfile and are rarely reviewed",
        "Declare dependencies in package.json and install them instead of bundling them, "
        "or review every bundled file.",
    )


# ------------------------------------------------------------------ coverage text


def coverage_summary(meta: Dict[str, Any]) -> str:
    """One line for reports from ``meta.skill_security``."""
    skills = meta.get("skills") or []
    read = sum(s.get("files_read", 0) for s in skills)
    not_read = sum(s.get("not_read", 0) for s in skills)
    excluded = sum(s.get("excluded", 0) for s in skills)
    noun = "skill" if len(skills) == 1 else "skills"
    text = f"Agent skills (skill-security): {len(skills)} {noun}, {read} files read"
    if excluded:
        text += f", {excluded} excluded by your patterns"
    if not_read:
        text += f", {not_read} not read: review INCOMPLETE (see Not analyzed)"
    return text


# ------------------------------------------------------------------ analyzer


class _Walk:
    """Files of one skill, inside the perimeter, with what was left out."""

    def __init__(self, skill_dir: Path, root: Path, patterns: Sequence[str]) -> None:
        self.skill_dir = skill_dir
        self.root = root
        self.patterns = list(patterns)
        self.symlinks: List[Path] = []
        self.excluded = 0
        self.bundled = 0

    def _excluded(self, path: Path, is_dir: bool) -> bool:
        from hefesto.core.analyzer_engine import path_is_excluded

        return path_is_excluded(path.relative_to(self.root).parts, self.patterns, is_dir=is_dir)

    def _keep_dir(self, base: Path, name: str) -> bool:
        path = base / name
        if path.is_symlink():
            self.symlinks.append(path)
            return False
        if name == ".git" or self._nested_skill(path):
            return False
        if self._excluded(path, True):
            self.excluded += 1
            return False
        return True

    def _nested_skill(self, path: Path) -> bool:
        """A directory with its own SKILL.md is its own skill (outside node_modules)."""
        rel = path.relative_to(self.skill_dir).parts
        return NODE_MODULES not in rel and (path / SKILL_FILE).is_file()

    def files(self) -> Iterator[Path]:
        for dirpath, dirnames, filenames in os.walk(self.skill_dir):
            base = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if self._keep_dir(base, d))
            bundled = NODE_MODULES in base.relative_to(self.skill_dir).parts
            for name in sorted(filenames):
                path = base / name
                if path.is_symlink():
                    self.symlinks.append(path)
                elif self._excluded(path, False):
                    self.excluded += 1
                else:
                    self.bundled += int(bundled)
                    yield path


class SkillSecurityAnalyzer:
    """Project-level analyzer for agent skills (``--experimental skill-security``)."""

    def __init__(self) -> None:
        # Set by the engine: ``--experimental`` (off by default) and the run's
        # explicit exclude patterns.
        self.skill_rules = False
        self.exclude_patterns: List[str] = []
        # Filled by ``analyze_project``; read by the engine.
        self.not_analyzed: List[Dict[str, Any]] = []
        self.coverage: List[Dict[str, Any]] = []

    def analyze_project(self, project_root: Path) -> List[AnalysisIssue]:
        self.not_analyzed = []
        self.coverage = []
        if not self.skill_rules:
            return []
        root = Path(project_root).resolve()
        if not root.is_dir():
            return []
        issues: List[AnalysisIssue] = []
        seen: Set[Path] = set()
        for skill_dir in self._skill_dirs(root):
            issues.extend(self._analyze_skill(skill_dir, root, seen))
        return issues

    def _discovery_patterns(self) -> List[str]:
        from hefesto.core.analyzer_engine import DEFAULT_EXCLUDES

        return list(DEFAULT_EXCLUDES) + list(self.exclude_patterns)

    def _inside_patterns(self) -> List[str]:
        from hefesto.core.analyzer_engine import DEFAULT_EXCLUDES

        defaults = [p for p in DEFAULT_EXCLUDES if p.strip("/") != NODE_MODULES]
        return defaults + list(self.exclude_patterns)

    def _skill_dirs(self, root: Path) -> Iterator[Path]:
        from hefesto.core.analyzer_engine import path_is_excluded

        patterns = self._discovery_patterns()

        def keep(base: Path, name: str) -> bool:
            path = base / name
            rel = path.relative_to(root).parts
            return not path.is_symlink() and not path_is_excluded(rel, patterns, True)

        for dirpath, dirnames, filenames in os.walk(root):
            base = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if keep(base, d))
            if SKILL_FILE in filenames:
                yield base

    def _not_read(self, path: Path, reason: str, **extra: Any) -> None:
        self.not_analyzed.append({"path": str(path), "reason": reason, **extra})

    def _read(self, path: Path) -> Optional[str]:
        """Text of a regular file inside the perimeter, or None (recorded as not analyzed)."""
        try:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                self._not_read(path, REASON_SYMLINK)
                return None
            if not stat.S_ISREG(info.st_mode):
                self._not_read(path, REASON_NOT_REGULAR)
                return None
            if info.st_size > MAX_FILE_BYTES:
                self._not_read(path, REASON_TOO_LARGE, limit=MAX_FILE_BYTES)
                return None
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._not_read(path, "read_error", exception=type(exc).__name__)
            return None

    def _analyze_skill(self, skill_dir: Path, root: Path, seen: Set[Path]) -> List[AnalysisIssue]:
        skill_md = skill_dir / SKILL_FILE
        before = len(self.not_analyzed)
        issues, read = self._check_skill_md(skill_md)
        walk = _Walk(skill_dir, root, self._inside_patterns())
        loaders, js_read, js_over = self._scan(walk, seen)
        issues.extend(loaders)
        for link in walk.symlinks:
            self._not_read(link, REASON_SYMLINK)
        if js_over:
            self._not_read(skill_dir, REASON_LIMIT, limit=MAX_FILES_PER_SKILL, count=js_over)
        if walk.bundled:
            issues.append(_bundled(skill_md, walk.bundled))
        self.coverage.append(
            {
                "path": str(skill_dir),
                "files_read": read + js_read,
                "not_read": sum(int(e.get("count", 1)) for e in self.not_analyzed[before:]),
                "excluded": walk.excluded,
                "bundled_files": walk.bundled,
            }
        )
        return issues

    def _check_skill_md(self, skill_md: Path) -> Tuple[List[AnalysisIssue], int]:
        text = self._read(skill_md)
        if text is None:
            return [], 0
        found = check_skill_md(skill_md, text)
        return ([found] if found is not None else []), 1

    def _scan(self, walk: _Walk, seen: Set[Path]) -> Tuple[List[AnalysisIssue], int, int]:
        """SKILL002/SKILL004 findings, JavaScript files read, files past the limit."""
        issues: List[AnalysisIssue] = []
        read = over = 0
        for path in _new_scripts(walk, seen):
            if read >= MAX_FILES_PER_SKILL:
                over += 1
                continue
            text = self._read(path)
            read += int(text is not None)
            found = check_js(path, text) if text is not None else None
            if found is not None:
                issues.append(found)
        return issues, read, over


def _new_scripts(walk: _Walk, seen: Set[Path]) -> Iterator[Path]:
    """Script files of the walk not yet read for another skill."""
    for path in walk.files():
        if path not in seen and path.suffix.lower() in _JS_SUFFIXES:
            seen.add(path)
            yield path


__all__ = [
    "MAX_FILE_BYTES",
    "MAX_FILES_PER_SKILL",
    "REASON_LIMIT",
    "REASON_NOT_REGULAR",
    "REASON_SYMLINK",
    "REASON_TOO_LARGE",
    "SKILL_FILE",
    "SkillSecurityAnalyzer",
    "check_js",
    "check_skill_md",
    "coverage_summary",
]
