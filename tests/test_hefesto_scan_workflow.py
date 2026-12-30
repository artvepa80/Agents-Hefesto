"""The full-repository scan in .github/workflows/hefesto.yml is a blocking gate.

The scan step fails the job when the Action reports a finding at
``fail_on`` or above. The Action uploads the SARIF file in a step that runs
even when the analysis fails, so findings still reach code scanning when the
gate fails.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "hefesto.yml"
ACTION = REPO_ROOT / "action.yml"


def _scan_step() -> dict:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["hefesto-scan"]["steps"]
    (step,) = [s for s in steps if s.get("name") == "HefestoAI full scan"]
    return step


def test_scan_step_fails_the_job_on_critical() -> None:
    step = _scan_step()
    assert step["uses"].startswith("artvepa80/Agents-Hefesto@")
    assert step["with"]["fail_on"] == "CRITICAL"
    assert step["with"]["sarif"] is True
    assert "continue-on-error" not in step


def test_workflow_header_describes_a_blocking_gate() -> None:
    header = WORKFLOW.read_text().split("\nname:", 1)[0]
    assert "Non-blocking" not in header
    assert "continue-on-error" not in header
    assert "fails the job" in header


def test_action_uploads_sarif_even_when_the_analysis_fails() -> None:
    action = yaml.safe_load(ACTION.read_text())
    (upload,) = [
        s
        for s in action["runs"]["steps"]
        if s.get("name") == "Upload SARIF to GitHub code scanning"
    ]
    assert upload["uses"].startswith("github/codeql-action/upload-sarif@")
    assert "always()" in upload["if"]
