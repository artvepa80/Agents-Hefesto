"""Tests for Resource Safety Pack v1 (EPIC 4 — Reliability Drift Gates)."""

import textwrap
from pathlib import Path

import pytest

from hefesto.core.analysis_models import AnalysisIssueSeverity, AnalysisIssueType
from hefesto.security.packs.resource_safety_v1 import ResourceSafetyAnalyzer

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "reliability_drift"


def _run(fixture_name: str):
    """Helper: run analyzer on a fixture file and return issues."""
    fixture = FIXTURES_DIR / fixture_name
    assert fixture.exists(), f"Fixture missing: {fixture}"
    code = fixture.read_text()
    analyzer = ResourceSafetyAnalyzer()
    return analyzer.analyze(None, str(fixture), code)


# ── R1: Unbounded Global ─────────────────────────────────────────────


def test_r1_unbounded_global_detected():
    issues = _run("r1_unbounded_global.py")
    r1 = [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_UNBOUNDED_GLOBAL]
    assert len(r1) >= 1
    assert all(i.severity == AnalysisIssueSeverity.MEDIUM for i in r1)
    assert all(i.rule_id == "R1" for i in r1)
    assert all(i.engine == "internal:resource_safety_v1" for i in r1)


def _r1_findings(code: str):
    """Run the pack on inline module source and return only its R1 findings."""
    issues = ResourceSafetyAnalyzer().analyze(None, "mod.py", textwrap.dedent(code))
    return [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_UNBOUNDED_GLOBAL]


_MUTATED_IN_FUNCTION = """

def remember(item: str) -> None:
    {mutation}
"""


@pytest.mark.parametrize(
    "annotated, plain, mutation",
    [
        ("_STORE: list[str] = []", "_STORE = []", "_STORE.append(item)"),
        ("_STORE: dict[str, int] = {}", "_STORE = {}", "_STORE[item] = 1"),
        ("_STORE: set[str] = set()", "_STORE = set()", "_STORE.add(item)"),
        ('_STORE: set[str] = {"seed"}', '_STORE = {"seed"}', "_STORE.add(item)"),
    ],
    ids=["list", "dict", "set-call", "set-literal"],
)
def test_r1_annotated_module_mutable_reported_like_plain_assignment(annotated, plain, mutation):
    """``_STORE: list[str] = []`` binds the same module-level mutable as ``_STORE = []``.

    mypy rejects the unannotated empty literal at module level (``var-annotated``),
    so typed code uses the annotated form: R1 must report it with the same finding.
    """
    body = _MUTATED_IN_FUNCTION.format(mutation=mutation)
    plain_r1 = _r1_findings(plain + body)
    annotated_r1 = _r1_findings(annotated + body)

    assert len(plain_r1) == 1
    assert len(annotated_r1) == 1
    finding = annotated_r1[0]
    assert finding.line == 1
    assert finding.rule_id == "R1"
    assert finding.severity == AnalysisIssueSeverity.MEDIUM
    assert finding.metadata == {"variable": "_STORE"}
    assert finding.to_dict() == plain_r1[0].to_dict()


def test_r1_annotation_without_value_is_not_a_module_mutable():
    """A bare declaration (``_STORE: list[str]``) binds nothing, so it alone is no finding."""
    code = "_STORE: list[str]" + _MUTATED_IN_FUNCTION.format(mutation="_STORE.append(item)")
    assert _r1_findings(code) == []


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(
            """
            class Settings:
                tags: list[str] = []


            def add_tag(tags: list[str], tag: str) -> None:
                tags.append(tag)
            """,
            id="class-level-annotated",
        ),
        pytest.param(
            """
            class Settings:
                tags = []


            def add_tag(tags: list[str], tag: str) -> None:
                tags.append(tag)
            """,
            id="class-level-plain",
        ),
        pytest.param(
            """
            def collect(items: list[str]) -> list[str]:
                seen: list[str] = []
                for item in items:
                    seen.append(item)
                return seen
            """,
            id="function-level-annotated",
        ),
        pytest.param(
            """
            def collect(items: list[str]) -> list[str]:
                seen = []
                for item in items:
                    seen.append(item)
                return seen
            """,
            id="function-level-plain",
        ),
    ],
)
def test_r1_ignores_assignments_outside_module_scope(code):
    """Class-level and function-level names are not module mutables, annotated or not."""
    assert _r1_findings(code) == []


# ── R2: Unbounded Cache ──────────────────────────────────────────────


def test_r2_unbounded_cache_detected():
    issues = _run("r2_unbounded_cache.py")
    r2 = [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_UNBOUNDED_CACHE]
    assert len(r2) == 1
    assert r2[0].severity == AnalysisIssueSeverity.MEDIUM
    assert r2[0].rule_id == "R2"
    assert "maxsize" in r2[0].suggestion.lower()


# ── R3: Session Lifecycle ─────────────────────────────────────────────


def test_r3_session_lifecycle_detected():
    issues = _run("r3_unclosed_session.py")
    r3 = [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_SESSION_LIFECYCLE]
    assert len(r3) == 1
    assert r3[0].severity == AnalysisIssueSeverity.MEDIUM
    assert r3[0].rule_id == "R3"
    assert "close" in r3[0].suggestion.lower() or "with" in r3[0].suggestion.lower()


def test_r3_self_attribute_with_close_method_no_finding():
    """Lazy-getter cache pattern: self._conn = connect() + class-level close().

    Mirrors swarm/storage/sqlite_store.py (PRO repo) FP-1 from EPIC 4 Phase D
    warn soak (2026-05-08). The class manages connection lifecycle via an
    explicit close() method that calls self._conn.close(); R3 must recognize
    this pattern and NOT emit a finding.
    """
    issues = _run("r3_self_attr_managed.py")
    r3 = [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_SESSION_LIFECYCLE]
    assert r3 == [], (
        "Lazy-getter cache + class-level close() should not trigger R3, "
        f"got {len(r3)} finding(s): {[(i.line, i.message) for i in r3]}"
    )


def _r3_findings(code: str):
    """Run the pack on inline module source and return only its R3 findings."""
    issues = ResourceSafetyAnalyzer().analyze(None, "mod.py", textwrap.dedent(code))
    return [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_SESSION_LIFECYCLE]


@pytest.mark.parametrize(
    "code, annotation, line, assigned_to",
    [
        pytest.param(
            """\
            import sqlite3


            def query(path: str) -> list:
                conn: sqlite3.Connection = sqlite3.connect(path)
                return conn.execute("select 1").fetchall()
            """,
            ": sqlite3.Connection",
            5,
            "conn",
            id="local",
        ),
        pytest.param(
            """\
            import aiohttp


            class Client:
                def __init__(self) -> None:
                    self._session: aiohttp.ClientSession = aiohttp.ClientSession()
            """,
            ": aiohttp.ClientSession",
            6,
            "self._session",
            id="self-attribute",
        ),
    ],
)
def test_r3_annotated_assignment_reported_like_plain_assignment(
    code, annotation, line, assigned_to
):
    """``conn: Connection = connect()`` leaks exactly like ``conn = connect()``."""
    plain_r3 = _r3_findings(code.replace(annotation, "", 1))
    annotated_r3 = _r3_findings(code)

    assert len(plain_r3) == 1
    assert len(annotated_r3) == 1
    finding = annotated_r3[0]
    assert finding.line == line
    assert finding.severity == AnalysisIssueSeverity.MEDIUM
    assert f"assigned to '{assigned_to}'" in finding.message
    assert finding.to_dict() == plain_r3[0].to_dict()


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(
            """
            import sqlite3


            def query(path: str) -> list:
                conn: sqlite3.Connection = sqlite3.connect(path)
                try:
                    return conn.execute("select 1").fetchall()
                finally:
                    conn.close()
            """,
            id="local-closed",
        ),
        pytest.param(
            """
            import aiohttp


            class Client:
                def __init__(self) -> None:
                    self._session: aiohttp.ClientSession = aiohttp.ClientSession()

                async def close(self) -> None:
                    await self._session.close()
            """,
            id="self-attribute-closed-by-sibling-method",
        ),
    ],
)
def test_r3_annotated_assignment_with_cleanup_not_reported(code):
    """The cleanup checks apply to annotated assignments as they do to plain ones."""
    assert _r3_findings(code) == []


def test_r3_declaration_without_value_is_not_reported():
    """``conn: Connection`` alone opens nothing; only the later assignment is reported."""
    code = """
    import sqlite3


    def query(path: str) -> list:
        conn: sqlite3.Connection
        conn = sqlite3.connect(path)
        return conn.execute("select 1").fetchall()
    """
    assert [(f.line, f.rule_id) for f in _r3_findings(code)] == [(7, "R3")]


def test_r3_message_never_contains_assigned_to_none():
    """R3 messages must never contain the literal "'None'" as the assigned
    variable. Prior bug: ast.Attribute targets (e.g., self._conn) fell through
    to var_name=None and produced messages like
    "'connect()' assigned to 'None' without ...".

    This regression guard scans every R3 emission across every reliability
    fixture in the repo, including fixtures that intentionally use
    self-attribute targets.
    """
    fixtures = sorted(FIXTURES_DIR.glob("*.py"))
    assert fixtures, "no reliability fixtures discovered"

    for fixture in fixtures:
        issues = _run(fixture.name)
        for i in issues:
            if i.issue_type != AnalysisIssueType.RELIABILITY_SESSION_LIFECYCLE:
                continue
            assert "'None'" not in i.message, (
                f"R3 emitted message with 'None' literal in {fixture.name}: " f"{i.message!r}"
            )


# ── R4: Logging Handler Duplication ───────────────────────────────────


def test_r4_handler_duplication_detected():
    issues = _run("r4_handler_duplication.py")
    r4 = [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_LOGGING_HANDLER_DUP]
    assert len(r4) == 1
    assert r4[0].severity == AnalysisIssueSeverity.MEDIUM
    assert r4[0].rule_id == "R4"
    assert r4[0].function_name == "setup_logging"


# ── R5: Thread in Request ─────────────────────────────────────────────


def test_r5_thread_in_request_detected():
    issues = _run("r5_thread_in_request.py")
    r5 = [i for i in issues if i.issue_type == AnalysisIssueType.RELIABILITY_THREAD_IN_REQUEST]
    assert len(r5) == 1
    assert r5[0].severity == AnalysisIssueSeverity.MEDIUM
    assert r5[0].rule_id == "R5"
    assert r5[0].function_name == "handle_request"


# ── Clean fixture (negative test) ─────────────────────────────────────


def test_clean_no_issues():
    issues = _run("clean_no_issues.py")
    reliability_issues = [i for i in issues if i.issue_type.value.startswith("RELIABILITY_")]
    assert (
        len(reliability_issues) == 0
    ), f"Clean fixture should produce 0 reliability issues, got {len(reliability_issues)}"


# ── Non-Python file skipped ───────────────────────────────────────────


def test_non_python_file_skipped():
    analyzer = ResourceSafetyAnalyzer()
    issues = analyzer.analyze(None, "config.yaml", "key: value")
    assert issues == []


# ── Enterprise fields present ─────────────────────────────────────────


def test_enterprise_fields():
    issues = _run("r1_unbounded_global.py")
    assert len(issues) >= 1
    issue = issues[0]
    assert issue.engine == "internal:resource_safety_v1"
    assert issue.confidence == 0.85
    assert issue.rule_id in ("R1", "R2", "R3", "R4", "R5")
