"""JCL reader for COBOL lineage (``--lineage`` only).

Reads ``.jcl``, ``.prc`` and ``.proc`` files into jobs and steps. PROC calls
are expanded with the PROCs found in the scanned tree (in-stream first, then
cataloged members by PROC label or file name), the calling step's DDs are
applied to the PROC's steps as z/OS applies them (see :func:`_add_override`
and :func:`_override_dd`), and ``INCLUDE MEMBER=`` is spliced in when the
member is in the tree. Names are taken literally: symbols (``&X``) are never
substituted.

This module only reads JCL. The graph (nodes, edges, classes) is built in
:mod:`hefesto.analyzers.devops.cobol_lineage`. JCL is not a registered
language, so without ``--lineage`` these files are never read.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

JCL_SUFFIXES = (".jcl", ".prc", ".proc")

# Programs supplied by the system (z/OS, DB2, IMS, CICS, compilers, sort).
UTILITIES = frozenset(
    {
        "ADRDSSU",
        "ASMA90",
        "BPXBATCH",
        "CCNDRVR",
        "DFHCSDUP",
        "DFHECP1$",
        "DFHSIP",
        "DFSORT",
        "DFSRRC00",
        "DFSUDMP0",
        "DFSUOCU0",
        "DFSUPNT0",
        "DFSURGL0",
        "DFSURGU0",
        "DFSURUL0",
        "DSNHPC",
        "DSNTEP2",
        "DSNTEP4",
        "DSNTIAD",
        "DSNTIAUL",
        "DSNUTILB",
        "EZACFSM1",
        "FTP",
        "HEWL",
        "ICEGENER",
        "ICEMAN",
        "ICETOOL",
        "IDCAMS",
        "IEBCOPY",
        "IEBGENER",
        "IEBUPDTE",
        "IEFBR14",
        "IEHLIST",
        "IEWBLINK",
        "IEWL",
        "IGYCRCTL",
        "IKJEFT01",
        "IKJEFT1A",
        "IKJEFT1B",
        "IRXJCL",
        "SDSF",
        "SORT",
        "SYNCSORT",
    }
)
TSO_BATCH = frozenset({"IKJEFT01", "IKJEFT1A", "IKJEFT1B"})
IMS_REGION = "DFSRRC00"

_RUN_PROGRAM = re.compile(r"\bRUN\s+PROGRAM\s*\(\s*([^)\s]+)\s*\)", re.I)
_KEYWORD = re.compile(r"^([A-Z0-9@#$.]+)=(.*)$", re.I | re.S)


@dataclass
class Stmt:
    """One JCL statement (continuations joined), with in-stream data after a DD."""

    line: int
    name: str
    op: str
    operands: List[str]
    file: str
    data: List[Tuple[int, str]] = field(default_factory=list)

    def keyword(self, key: str) -> Optional[str]:
        for operand in self.operands:
            match = _KEYWORD.match(operand)
            if match and match.group(1).upper() == key:
                return match.group(2)
        return None

    def positional(self) -> Optional[str]:
        if self.operands and not _KEYWORD.match(self.operands[0]):
            return self.operands[0]
        return None


@dataclass
class DD:
    name: str
    line: int
    file: str
    dsn: Optional[str]
    data: List[Tuple[int, str]]
    # Whether the statement codes where its data comes from (see _codes_source).
    codes_source: bool = True


class ProcOverride(NamedTuple):
    """DDs a PROC call codes for one PROC step: a named DD and the unnamed ones after it."""

    step: Optional[str]  # the PROC step; None: the first one
    dds: List[DD]
    add: bool  # coded with no procedure step name: added, never an override


@dataclass
class Step:
    name: str
    line: int
    file: str
    pgm: Optional[str]
    proc: Optional[str]
    parm: Optional[str]
    dds: List[DD] = field(default_factory=list)
    # For a PROC call: its DDs, in the order coded, as they apply to the PROC's steps
    overrides: List[ProcOverride] = field(default_factory=list)


@dataclass
class Job:
    name: str
    line: int
    file: str
    steps: List[Step] = field(default_factory=list)


@dataclass
class Unresolved:
    kind: str
    owner: str  # "job" id part or step path ("" for the job itself)
    expression: str
    reason: str
    file: str
    line: int


@dataclass
class ResolvedStep:
    """A step after PROC expansion; ``path`` is ``JOB.STEP[.PROCSTEP...]``."""

    job: Job
    path: str
    step: Step


@dataclass
class JclModel:
    jobs: List[Job]
    steps: List[ResolvedStep]
    unresolved: List[Tuple[Job, str, Unresolved]]  # (job, step path or "", entry)

    def __bool__(self) -> bool:
        return bool(self.jobs)


# ------------------------------------------------------------------ statements


# A quoted string (with '' escapes; may run to the end), a parenthesis or comma,
# a run of other characters, or the blank that ends the operand field.
_OPERAND_TOKEN = re.compile(r"'(?:[^']|'')*(?:'|$)|[(),]|[^'(), ]+| ")


def _paren_depth(depth: int, token: str) -> int:
    if token == "(":
        return depth + 1
    if token == ")":
        return max(0, depth - 1)
    return depth


def _split_operands(text: str) -> Tuple[List[str], bool]:
    """Operands up to the first blank outside quotes; True when it ends with a comma."""
    out: List[str] = []
    current: List[str] = []
    depth = 0
    end = len(text)
    for match in _OPERAND_TOKEN.finditer(text):
        token = match.group(0)
        if token == " ":
            end = match.start()
            break
        if token == "," and depth == 0:
            out.append("".join(current))
            current = []
            continue
        depth = _paren_depth(depth, token)
        current.append(token)
    return _close_operands(out, "".join(current), text[:end])


def _close_operands(out: List[str], tail: str, field: str) -> Tuple[List[str], bool]:
    continued = tail == "" and bool(out) and field.endswith(",")
    if tail:
        out.append(tail)
    return out, continued


def _fields(rest: str) -> Tuple[str, str, str]:
    """(name, operation, operand text) of the part after ``//``."""
    name = ""
    if rest and rest[0] != " ":
        name, _, rest = rest.partition(" ")
    rest = rest.lstrip()
    op, _, operands = rest.partition(" ")
    return name.upper(), op.upper(), operands.lstrip()


def statements(text: str, file: str) -> List[Stmt]:
    """JCL statements of ``text``; comments, delimiters and in-stream data are skipped."""
    lines = text.splitlines()
    out: List[Stmt] = []
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i][:72]
        number = i + 1
        i += 1
        if not raw.startswith("//") or raw.startswith("//*"):
            continue
        name, op, operand_text = _fields(raw[2:])
        if not op:
            continue  # null statement
        operands, continued = _split_operands(operand_text)
        while continued and i < n:
            nxt = lines[i][:72]
            if not nxt.startswith("//") or nxt.startswith("//*"):
                if nxt.startswith("//*"):
                    i += 1
                    continue
                break
            more, continued = _split_operands(nxt[2:].lstrip())
            operands.extend(more)
            i += 1
        stmt = Stmt(number, name, op, operands, file)
        out.append(stmt)
        if op == "DD":
            first = (stmt.positional() or "").upper()
            if first in ("*", "DATA"):
                dlm = (stmt.keyword("DLM") or "").strip("'")
                i = _read_data(lines, i, stmt, first, dlm)
    return out


def _read_data(lines: List[str], i: int, stmt: Stmt, kind: str, dlm: str) -> int:
    """Collect in-stream data after ``stmt``; returns the index after it."""
    n = len(lines)
    while i < n:
        raw = lines[i]
        if dlm:
            if raw.startswith(dlm):
                return i + 1
        elif raw.startswith("/*"):
            return i + 1
        elif kind == "*" and raw.startswith("//"):
            return i
        stmt.data.append((i + 1, raw[:72]))
        i += 1
    return i


# ------------------------------------------------------------------ library


@dataclass
class _Source:
    path: str
    stmts: List[Stmt]
    has_job: bool


class JclLibrary:
    """Every JCL file of the scan, with members and PROCs indexed by name."""

    def __init__(self, sources: Sequence[Tuple[str, str]]):
        self.sources: List[_Source] = []
        self.members: Dict[str, Set[str]] = {}
        self.procs: Dict[str, Set[str]] = {}
        for path, text in sorted(sources):
            stmts = statements(text, path)
            has_job = any(s.op == "JOB" for s in stmts)
            source = _Source(path, stmts, has_job)
            self.sources.append(source)
            if has_job:
                continue
            # A cataloged PROC or INCLUDE member is called by its member (file)
            # name; the label on its PROC statement is not used.
            stem = Path(path).stem.upper()
            self.members.setdefault(stem, set()).add(path)
            self.procs.setdefault(stem, set()).add(path)
        self._by_path = {s.path: s for s in self.sources}

    def stmts(self, path: str) -> List[Stmt]:
        return self._by_path[path].stmts


def _spliced(
    lib: JclLibrary, stmts: List[Stmt], misses: List[Stmt], seen: Tuple[str, ...] = ()
) -> List[Stmt]:
    """``stmts`` with ``INCLUDE MEMBER=`` replaced by the member's statements."""
    out: List[Stmt] = []
    for stmt in stmts:
        if stmt.op != "INCLUDE":
            out.append(stmt)
            continue
        member = (stmt.keyword("MEMBER") or "").upper()
        paths = lib.members.get(member, set())
        if len(paths) != 1 or member in seen:
            misses.append(stmt)
            continue
        out.extend(_spliced(lib, lib.stmts(next(iter(paths))), misses, seen + (member,)))
    return out


def _steps(stmts: Iterable[Stmt]) -> List[Step]:
    """Steps of a statement list (no JOB/PROC handling); DDs attach to the last step."""
    steps: List[Step] = []
    last_dd = ""
    for stmt in stmts:
        if stmt.op == "EXEC":
            pgm = stmt.keyword("PGM")
            proc = stmt.keyword("PROC") or (None if pgm else stmt.positional())
            steps.append(
                Step(
                    name=stmt.name,
                    line=stmt.line,
                    file=stmt.file,
                    pgm=pgm.upper() if pgm else None,
                    proc=proc.upper() if proc else None,
                    parm=stmt.keyword("PARM"),
                )
            )
            last_dd = ""
        elif stmt.op == "DD" and steps:
            name = stmt.name or last_dd  # unnamed DD: concatenation
            last_dd = name
            dsn = stmt.keyword("DSN") or stmt.keyword("DSNAME")
            dd = DD(name, stmt.line, stmt.file, dsn.upper() if dsn else None, stmt.data)
            step = steps[-1]
            if step.proc and name:
                _add_override(step, stmt, dd)
            else:
                step.dds.append(dd)
    return steps


def _add_override(step: Step, stmt: Stmt, dd: DD) -> None:
    """File a DD of a PROC call under the step's overrides.

    A named DD starts a group; the unnamed DDs after it join that group, as the
    rest of its concatenation. ``PROCSTEP.DDNAME`` overrides (or adds) that DD
    of the PROC step. As in z/OS, a DD with no procedure step name is added to
    the step named by the previous DD that named one, else to the first step,
    even when that step has a DD of that name (z/OS then refers to the first).
    It is also kept on the calling step, for a PROC that is not expanded.
    """
    target, dot, dd_name = dd.name.partition(".")
    if not dot:
        step.dds.append(dd)
        dd_name = dd.name
    if stmt.name:
        named = target if dot else (step.overrides[-1].step if step.overrides else None)
        step.overrides.append(ProcOverride(named, [], add=not dot))
    step.overrides[-1].dds.append(replace(dd, name=dd_name, codes_source=_codes_source(stmt)))


# Where a DD's data comes from: a data set name, in-stream data, DUMMY, SYSOUT,
# a z/OS UNIX file or a later DD (DDNAME=).
_SOURCE_KEYWORDS = ("DSN", "DSNAME", "SYSOUT", "PATH", "DDNAME")
_SOURCE_POSITIONALS = ("*", "DATA", "DUMMY")


def _codes_source(stmt: Stmt) -> bool:
    """Whether a DD statement codes where its data comes from (read for overrides only)."""
    if (stmt.positional() or "").upper() in _SOURCE_POSITIONALS:
        return True
    return any(stmt.keyword(key) is not None for key in _SOURCE_KEYWORDS)


def _proc_bodies(stmts: List[Stmt]) -> Tuple[Dict[str, List[Stmt]], List[Stmt]]:
    """In-stream PROCs (name -> body) and the statements outside them."""
    procs: Dict[str, List[Stmt]] = {}
    rest: List[Stmt] = []
    current: Optional[str] = None
    for stmt in stmts:
        if stmt.op == "PROC" and stmt.name:
            current = stmt.name
            procs[current] = []
        elif stmt.op == "PEND":
            current = None
        elif current is not None:
            procs[current].append(stmt)
        else:
            rest.append(stmt)
    return procs, rest


def _cataloged_body(stmts: List[Stmt]) -> List[Stmt]:
    return [s for s in stmts if s.op not in ("PROC", "PEND")]


def _apply_overrides(proc_steps: List[Step], overrides: List[ProcOverride]) -> None:
    """Apply a calling step's DDs to the PROC's steps, in the order they were coded."""
    for index, proc_step in enumerate(proc_steps):
        for override in overrides:
            if override.step == proc_step.name or (override.step is None and index == 0):
                _override_dd(proc_step, override)


def _override_dd(proc_step: Step, override: ProcOverride) -> None:
    """Apply one group of a PROC call's DDs (a named DD and its concatenation) to the step.

    As in z/OS, the n-th DD of the group overrides the n-th DD of that name in
    the step. An override merges its parameters with the PROC's, so it replaces
    the DD only when it codes where the data comes from (``DSN``/``DSNAME``,
    ``*``, ``DATA``, ``DUMMY``, ``SYSOUT``, ``PATH`` or ``DDNAME``); one that
    codes none of them (``DISP``, ``UNIT``, a blank operand, ...) leaves the
    DD's data set as it is. DDs past the end of the concatenation are added to
    it, and a name the step does not have is added at the end of the step, as
    is every DD of a group coded with no procedure step name.
    """
    group = override.dds
    name = group[0].name
    places = [] if override.add else [i for i, d in enumerate(proc_step.dds) if d.name == name]
    for place, dd in zip(places, group):
        if dd.codes_source:
            proc_step.dds[place] = dd
    end = places[-1] + 1 if places else len(proc_step.dds)
    proc_step.dds[end:end] = group[len(places) :]


_MAX_DEPTH = 15  # JCL allows 15 levels of nested PROCs


class _Expander:
    def __init__(self, lib: JclLibrary):
        self.lib = lib
        self.steps: List[ResolvedStep] = []
        self.unresolved: List[Tuple[Job, str, Unresolved]] = []

    def expand(
        self,
        job: Job,
        steps: List[Step],
        prefix: str,
        local: Dict[str, List[Stmt]],
        stack: Tuple[str, ...],
    ) -> None:
        for step in steps:
            path = f"{prefix}.{step.name or f'#{step.line}'}"
            if not step.proc:
                self.steps.append(ResolvedStep(job, path, step))
                continue
            body = self._proc(job, step, path, local, stack)
            if body is None:
                # Not expanded: the step stays a node so its unresolved entry has an owner.
                self.steps.append(ResolvedStep(job, path, step))
                continue
            inner = _steps(body)
            _apply_overrides(inner, step.overrides)
            self.expand(job, inner, path, local, stack + (step.proc,))

    def _proc(
        self,
        job: Job,
        step: Step,
        path: str,
        local: Dict[str, List[Stmt]],
        stack: Tuple[str, ...],
    ) -> Optional[List[Stmt]]:
        name = step.proc or ""

        def miss(reason: str) -> None:
            entry = Unresolved("EXEC_PROC", path, name, reason, step.file, step.line)
            self.unresolved.append((job, path, entry))

        if name in stack or len(stack) >= _MAX_DEPTH:
            miss("proc_recursion")
            return None
        if name in local:
            return _spliced(self.lib, local[name], [])
        paths = self.lib.procs.get(name, set())
        if not paths:
            miss("proc_not_found")
            return None
        if len(paths) > 1:
            miss("ambiguous")
            return None
        misses: List[Stmt] = []
        body = _spliced(self.lib, _cataloged_body(self.lib.stmts(next(iter(paths)))), misses)
        for stmt in misses:
            member = (stmt.keyword("MEMBER") or "").upper()
            entry = Unresolved("INCLUDE", path, member, "include_not_found", stmt.file, stmt.line)
            self.unresolved.append((job, path, entry))
        return body


def _job_chunks(stmts: List[Stmt], path: str) -> List[Tuple[Job, List[Stmt]]]:
    """Cut a file's statements at its JOB cards: each job with the statements after its card.

    A JOB card with no name takes the file's name; statements before the first
    card belong to no job.
    """
    chunks: List[Tuple[Job, List[Stmt]]] = []
    for stmt in stmts:
        if stmt.op == "JOB":
            chunks.append((Job(stmt.name or Path(path).stem.upper(), stmt.line, path), []))
        elif chunks:
            chunks[-1][1].append(stmt)
    return chunks


def _report_include_misses(
    expander: _Expander, jobs: List[Job], path: str, misses: List[Stmt]
) -> None:
    """Report the file's ``INCLUDE`` members that are not in the scan, under its last job."""
    owner = next((j for j in reversed(jobs) if j.file == path), None)
    if owner is None:
        return
    for stmt in misses:
        member = (stmt.keyword("MEMBER") or "").upper()
        entry = Unresolved("INCLUDE", "", member, "include_not_found", stmt.file, stmt.line)
        expander.unresolved.append((owner, "", entry))


def build_model(sources: Sequence[Tuple[str, str]]) -> JclModel:
    """Jobs, expanded steps and unresolved entries of the JCL ``sources``."""
    lib = JclLibrary(sources)
    expander = _Expander(lib)
    jobs: List[Job] = []
    for source in lib.sources:
        if not source.has_job:
            continue
        misses: List[Stmt] = []
        local, rest = _proc_bodies(_spliced(lib, source.stmts, misses))
        chunks = _job_chunks(rest, source.path)
        jobs.extend(job for job, _ in chunks)
        _report_include_misses(expander, jobs, source.path, misses)
        for job, body in chunks:
            job.steps = _steps(body)
            expander.expand(job, job.steps, job.name, local, ())
    return JclModel(jobs, expander.steps, expander.unresolved)


def jcl_files(roots: Sequence[Path], exclude_patterns: Sequence[str]) -> List[Path]:
    """``.jcl``, ``.prc`` and ``.proc`` files under ``roots`` (default + user excludes)."""
    from hefesto.core.analyzer_engine import (
        DEFAULT_EXCLUDES,
        _relative_parts,
        path_is_excluded,
    )

    excludes = list(DEFAULT_EXCLUDES) + list(exclude_patterns)
    found: List[Path] = []
    for root in roots:
        if root.is_file():
            if root.suffix.lower() in JCL_SUFFIXES:
                found.append(root)
            continue
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = _relative_parts(Path(dirpath), root)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not d.startswith(".")
                and not path_is_excluded(rel_dir + (d,), excludes, is_dir=True)
            )
            for name in sorted(filenames):
                if Path(name).suffix.lower() in JCL_SUFFIXES and not path_is_excluded(
                    rel_dir + (name,), excludes
                ):
                    found.append(Path(dirpath) / name)
    return sorted(set(found))


def read_model(roots: Sequence[Path], exclude_patterns: Sequence[str]) -> JclModel:
    sources = []
    for path in jcl_files(roots, exclude_patterns):
        try:
            sources.append((str(path), path.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return build_model(sources)


def parm_operands(parm: str) -> List[str]:
    """Operands of a PARM value: ``'A,B'`` or ``(A,B)``."""
    value = parm.strip()
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1]
    value = value.strip("'")
    return [part.strip().strip("'") for part in value.split(",")]


def run_programs(dd: DD) -> List[Tuple[int, str]]:
    """``RUN PROGRAM(X)`` names in the in-stream data of a SYSTSIN DD."""
    out = []
    for number, text in dd.data:
        for match in _RUN_PROGRAM.finditer(text):
            out.append((number, match.group(1).strip("'").upper()))
    return out
