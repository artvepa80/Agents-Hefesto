#!/usr/bin/env python3
"""
HEFESTO CLI - Command Line Interface

Provides commands for running Hefesto API server and analyzing code.

Copyright © 2025 Narapa LLC, Miami, Florida
"""

import functools
import os
import re
import sys
from pathlib import Path
from typing import Optional, Tuple

import click

from hefesto.__version__ import __version__

PRICING_URL = "https://hefestoai.narapallc.com/#pricing"
PRO_REQUIRED_MESSAGE = (
    "This feature requires Hefesto PRO ($8/mo) or OMEGA ($19/mo).\n"
    f"Plans and checkout: {PRICING_URL}\n"
    "Already licensed? Install the Pro package from your HefestoAI download email\n"
    "and set HEFESTO_LICENSE_KEY (see `hefesto activate --help`)."
)
LICENSE_KEY_ENV = "HEFESTO_LICENSE_KEY"
_LICENSE_KEY_RE = re.compile(r"^HFST(-[A-Z0-9]{4}){5}$")


def _pro_installed() -> bool:
    """True when the private hefesto_pro package is importable."""
    from hefesto import pro_optional

    return any(
        getattr(pro_optional, flag, False)
        for flag in ("HAS_SCOPE_GATING", "HAS_MULTILANG", "HAS_ENRICHMENT", "HAS_API_HARDENING")
    )


# Outputs that are a document on stdout (everything else goes to stderr)
MACHINE_OUTPUTS = ("json", "sarif")


def _exit(code: int) -> None:
    raise SystemExit(code)


@click.group()
@click.version_option(version=__version__)
@click.pass_context
def cli(ctx: click.Context) -> None:
    """
    HEFESTO - Release truth engine for AI-generated code

    Autonomous code analysis, refactoring, and quality assurance.
    """
    # The console script and ``python -m hefesto`` call cli() directly.
    # main() is not that path, so telemetry has to start here.
    from hefesto.telemetry.client import prepare_cli

    prepare_cli(ctx.invoked_subcommand)


@cli.command()
@click.option("--host", default=None, help="Host to bind (default: 0.0.0.0)")
@click.option("--port", default=None, type=int, help="Port to bind (default: 8080)")
@click.option("--reload", is_flag=True, help="Auto-reload on code changes")
def serve(host: Optional[str], port: Optional[int], reload: bool):
    """
    Start Hefesto API server.

    Example:
        hefesto serve
        hefesto serve --port 9000
        hefesto serve --reload  # Development mode
    """
    from hefesto.pro_optional import HAS_API_HARDENING

    if not HAS_API_HARDENING:
        click.echo(
            PRO_REQUIRED_MESSAGE,
            err=True,
        )
        from hefesto.cli.growth import GATED_SERVE_LINE, show_notice

        show_notice("gated_serve", GATED_SERVE_LINE)
        _exit(1)

    try:
        from hefesto.server import create_app
    except ImportError as e:
        click.echo(f"Server dependencies missing: {e}", err=True)
        click.echo("Install with: pip install hefesto-ai[server]", err=True)
        _exit(1)

    from hefesto.pro_optional import HardeningSettings, apply_hardening

    settings = HardeningSettings()
    resolved_host = host or settings.bind_host
    resolved_port = port or 8080

    app = create_app()
    apply_hardening(app, settings=settings)

    # Mount IRIS ingest endpoints if available (PRO + IRIS installed)
    _mount_iris_ingest(app)

    click.echo(f"Starting Hefesto API server on {resolved_host}:{resolved_port}")
    if HAS_API_HARDENING:
        click.echo("  Hardening: ACTIVE (CORS, auth, rate-limit, request-id)")
    if _iris_requested_but_missing():
        from hefesto.cli.growth import GATED_IRIS_LINE, show_notice

        show_notice("gated_iris", GATED_IRIS_LINE)

    import uvicorn

    uvicorn.run(
        app,
        host=resolved_host,
        port=resolved_port,
        reload=reload,
        log_level="info",
    )


def _with_project_config(command):
    """Apply .hefesto.yaml/.hefesto.yml values to ``hefesto analyze`` options.

    Precedence: explicit CLI flag > config file > built-in default. Consumes
    the ``--config`` / ``--no-config`` options. Only keys naming a parameter
    of the command are accepted, and a value is applied only when click
    reports that parameter as not given on the command line, so this works
    for any option the command has without per-option wiring.
    """

    @functools.wraps(command)
    def wrapper(**kwargs):
        config_path = kwargs.pop("config_path", None)
        no_config = kwargs.pop("no_config", False)
        project_config = _resolve_project_config(kwargs["paths"], config_path, no_config)
        kwargs.update(project_config.values)
        if project_config.path is not None and not kwargs.get("quiet"):
            click.echo(
                f"Config: {project_config.path}", err=kwargs.get("output") in MACHINE_OUTPUTS
            )
        return command(**kwargs)

    return wrapper


def _resolve_project_config(paths, config_path, no_config):
    """Load the project config, keeping only keys not given explicitly on the CLI.

    Returns a ProjectConfig whose ``path`` is None when no config applies.
    Invalid or ambiguous config is a usage error (exit 2).
    """
    from click.core import ParameterSource

    from hefesto.config.project_config import ProjectConfig

    if config_path and no_config:
        click.echo("Error: --config and --no-config cannot be used together", err=True)
        _exit(2)
    if no_config:
        return ProjectConfig()

    ctx = click.get_current_context()
    option_names = {param.name for param in ctx.command.params if param.name}
    loaded = _load_project_config(paths, config_path, option_names)
    implicit = (ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP, None)
    loaded.values = {
        key: value
        for key, value in loaded.values.items()
        if ctx.get_parameter_source(key) in implicit
    }
    return loaded


def _load_project_config(paths, config_path, option_names):
    from pathlib import Path

    from hefesto.config.project_config import (
        ConfigError,
        ProjectConfig,
        discover_config,
        load_config,
    )

    source = None
    try:
        if config_path:
            source = Path(config_path)
        else:
            source, warnings = discover_config(paths)
            for warning in warnings:
                click.echo(f"Warning: {warning}", err=True)
        if source is None:
            return ProjectConfig()
        return load_config(source, allowed_keys=option_names)
    except ConfigError as e:
        where = f" in {source}" if source else ""
        click.echo(f"Error: invalid Hefesto config{where}: {e}", err=True)
        _exit(2)
        return ProjectConfig()  # unreachable; _exit raises


@cli.command()
@click.argument("paths", nargs=-1, type=click.Path(exists=True), required=True)
@click.option(
    "--severity",
    default="MEDIUM",
    type=click.Choice(["LOW", "MEDIUM", "HIGH", "CRITICAL"], case_sensitive=False),
    help="Minimum severity filter (default: MEDIUM)",
)
@click.option(
    "--output",
    "--format",
    "output",
    type=click.Choice(["text", "json", "html", "sarif"]),
    default="text",
    help="Output format (default: text). sarif: SARIF 2.1.0 for GitHub code scanning",
)
@click.option(
    "--sarif-file",
    type=click.Path(dir_okay=False, writable=True),
    default=None,
    help="Also write a SARIF 2.1.0 log to this file (any --output)",
)
@click.option(
    "--exclude",
    default="",
    help="Comma-separated patterns to exclude (e.g., tests/,docs/)",
)
@click.option("--save-html", help="Save HTML report to file")
@click.option(
    "--fail-on",
    type=click.Choice(["LOW", "MEDIUM", "HIGH", "CRITICAL"], case_sensitive=False),
    default=None,
    help="Exit with code 1 if issues at this severity or higher are found",
)
@click.option(
    "--allow-no-files",
    is_flag=True,
    help=(
        "With --fail-on, keep exit 0 when no file was analyzed (an intentionally"
        " empty run); the 'no files were analyzed' warning is still printed"
    ),
)
@click.option(
    "--allow-not-analyzed",
    is_flag=True,
    help=(
        "With --fail-on, do not fail the gate because a found file could not be"
        " analyzed (read error or analyzer failure); the file is still listed as"
        " 'Not analyzed' and warned about on stderr"
    ),
)
@click.option(
    "--quiet",
    is_flag=True,
    help="Minimal output (summary only, no pipeline details)",
)
@click.option(
    "--max-issues",
    type=int,
    default=None,
    help="Maximum number of issues to display (default: all)",
)
@click.option(
    "--exclude-types",
    default="",
    help=(
        "Comma-separated issue types to exclude from gate"
        " (e.g., VERY_HIGH_COMPLEXITY,LONG_FUNCTION)"
    ),
)
@click.option(
    "--copybook-path",
    "copybook_paths",
    multiple=True,
    type=click.Path(exists=True, file_okay=False),
    help=(
        "COBOL: directory with copybooks outside the analyzed paths (repeatable). "
        "COPY names found there are not reported as missing (COBOL015)."
    ),
)
@click.option(
    "--lineage",
    is_flag=True,
    help=(
        "COBOL: add a program lineage section (CALL/LINK/XCTL/SQL/COPY graph) "
        "to the JSON report. JSON output only; other formats ignore it with a warning."
    ),
)
@click.option(
    "--experimental",
    default=None,
    metavar="NAMES",
    help=(
        "Comma-separated experimental features to turn on "
        "(known: c-cpp, js-security, lang-security, skill-security). "
        "Off by default; their results are not measured yet."
    ),
)
@click.option(
    "--include-vendored",
    is_flag=True,
    help=(
        "Also analyze vendored and minified JavaScript (*.min.js, vendor/,"
        " static/**/libs/ ...), which is skipped by default"
    ),
)
# -- Project config file (.hefesto.yaml) --
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        "Config file to use instead of the nearest .hefesto.yaml/.hefesto.yml"
        " (searched from the first PATH up to the repo root)"
    ),
)
@click.option("--no-config", is_flag=True, help="Ignore .hefesto.yaml/.hefesto.yml files")
# -- Scope gating flags (PRO EPIC 1) --
@click.option("--include-third-party", is_flag=True, help="Include third-party files in analysis")
@click.option("--include-generated", is_flag=True, help="Include generated files in analysis")
@click.option("--include-fixtures", is_flag=True, help="Include test fixture files in analysis")
@click.option("--scope-allow", multiple=True, help="Extra path patterns to include (repeatable)")
@click.option("--scope-deny", multiple=True, help="Extra path patterns to exclude (repeatable)")
# -- Reliability drift flags (EPIC 4) --
@click.option(
    "--enable-memory-budget-gate",
    is_flag=True,
    help="Enable opt-in memory budget gate (EPIC 4). Threshold via env var.",
)
# -- Formatting drift (opt-in) --
@click.option(
    "--format-check",
    is_flag=True,
    help=(
        "Also run Black in check mode on analyzed Python files and report each file"
        " Black would reformat as a LOW FORMAT_DRIFT finding (needs: pip install"
        ' "hefesto-ai[format]")'
    ),
)
# -- Enrichment flags (PRO EPIC 3) --
@click.option(
    "--enrich",
    type=click.Choice(["off", "local", "remote"], case_sensitive=False),
    default="off",
    help="Enrichment mode: off (default), local, or remote (requires PRO)",
)
@click.option("--enrich-provider", multiple=True, help="Enrichment provider allowlist (repeatable)")
@click.option(
    "--enrich-timeout", type=int, default=30, help="Enrichment timeout in seconds (default: 30)"
)
@click.option("--enrich-cache-ttl", type=int, default=300, help="Enrichment cache TTL in seconds")
@click.option("--enrich-cache-max", type=int, default=500, help="Enrichment cache max entries")
@click.option(
    "--enrich-min-severity",
    type=click.Choice(["LOW", "MEDIUM", "HIGH", "CRITICAL"], case_sensitive=False),
    default="MEDIUM",
    help="Only enrich findings at or above this severity (default: MEDIUM)",
)
@click.option(
    "--enrich-max-findings",
    type=click.IntRange(min=0),
    default=50,
    help="Enrich at most this many findings per run, highest severity first (default: 50)",
)
@_with_project_config
def analyze(
    paths: Tuple[str, ...],
    severity: str,
    output: str,
    sarif_file: Optional[str],
    exclude: str,
    save_html: Optional[str],
    fail_on: Optional[str],
    allow_no_files: bool,
    allow_not_analyzed: bool,
    quiet: bool,
    max_issues: Optional[int],
    exclude_types: str,
    copybook_paths: Tuple[str, ...],
    lineage: bool,
    include_vendored: bool,
    experimental: Optional[str],
    enable_memory_budget_gate: bool,
    include_third_party: bool,
    include_generated: bool,
    include_fixtures: bool,
    scope_allow: Tuple[str, ...],
    scope_deny: Tuple[str, ...],
    format_check: bool,
    enrich: str,
    enrich_provider: Tuple[str, ...],
    enrich_timeout: int,
    enrich_cache_ttl: int,
    enrich_cache_max: int,
    enrich_min_severity: str,
    enrich_max_findings: int,
):
    """
    Analyze code files or directories.

    Supports multiple paths in a single command.

    Examples:
        hefesto analyze mycode.py
        hefesto analyze src/ lib/ types/
        hefesto analyze . --severity HIGH
        hefesto analyze . --output json
        hefesto analyze . --fail-on HIGH  # CI gate
        hefesto analyze . --quiet  # Summary only
        hefesto analyze . --format-check  # also report Black formatting drift
        hefesto analyze . --config ci/hefesto.yaml  # explicit config file
        hefesto analyze src/ --copybook-path ../copylib  # COBOL copybooks elsewhere

    Options can also be set in a .hefesto.yaml/.hefesto.yml file (nearest one
    from the first PATH up to the repo root); explicit flags win.
    """
    # With --output json/sarif, all other text goes to stderr so stdout is pure JSON.
    json_mode = output in MACHINE_OUTPUTS

    paths_list = list(paths)
    _echo_analysis_config(paths_list, severity, exclude, quiet, json_mode)

    # Parse exclude patterns
    exclude_patterns = [p.strip() for p in exclude.split(",") if p.strip()]

    # Build scope gating config (PRO EPIC 1)
    scope_config = _build_scope_config(
        include_third_party,
        include_generated,
        include_fixtures,
        scope_allow,
        scope_deny,
    )

    # Build enrichment config (PRO EPIC 3)
    enrich_config = _build_enrich_config(
        enrich,
        enrich_provider,
        enrich_timeout,
        enrich_cache_ttl,
        enrich_cache_max,
    )

    try:
        engine = _setup_analyzer_engine(
            severity,
            quiet,
            json_mode,
            scope_config,
            enrich_config,
            enrich_min_severity=enrich_min_severity.upper(),
            enrich_max_findings=enrich_max_findings,
        )
        if not engine:
            _exit(1)
        if copybook_paths and hasattr(engine, "set_copybook_paths"):
            engine.set_copybook_paths(list(copybook_paths))
        _enable_lineage(engine, lineage, output)
        _enable_experimental(engine, experimental)
        if include_vendored and hasattr(engine, "set_include_vendored"):
            engine.set_include_vendored(True)

        # Memory budget gate (EPIC 4, opt-in)
        budget_result = None
        if enable_memory_budget_gate:
            from hefesto.core.memory_budget_gate import MemoryBudgetGate

            gate = MemoryBudgetGate()
            (all_file_results, total_loc, total_duration, source_cache), budget_result = (
                gate.measure(lambda: _run_analysis_loop(engine, paths_list, exclude_patterns))
            )
            if not quiet and not json_mode:
                click.echo(f"  Memory gate: {budget_result.message}", err=json_mode)
        else:
            all_file_results, total_loc, total_duration, source_cache = _run_analysis_loop(
                engine, paths_list, exclude_patterns
            )

        _run_ml_analysis(all_file_results, source_cache, quiet, json_mode)
        _run_format_check(format_check, all_file_results, source_cache, quiet, json_mode)
        suppression_warnings = _apply_line_suppressions(all_file_results, source_cache)

        meta = engine._build_meta() if hasattr(engine, "_build_meta") else {}
        if suppression_warnings:
            meta["suppression_warnings"] = suppression_warnings
        if budget_result is not None:
            meta["dynamic_budget_results"] = budget_result.to_dict()

        combined_report = _generate_report(
            all_file_results,
            total_loc,
            total_duration,
            output,
            save_html,
            meta=meta,
        )
        combined_report.lineage = _lineage_section(engine)

        _print_report(combined_report, output, save_html, quiet, max_issues)
        if sarif_file:
            _write_sarif(combined_report, sarif_file, quiet, json_mode)

        exit_code = _determine_exit_code(
            combined_report,
            fail_on,
            exclude_types,
            quiet,
            json_mode,
            allow_no_files,
            allow_not_analyzed,
        )

        from hefesto.telemetry.client import (
            capture,
            get_upgrade_notice,
            refresh_latest_version,
            resolve_source,
        )

        refresh_latest_version()
        capture(
            "analyze",
            files=combined_report.summary.files_analyzed,
            issues=combined_report.summary.total_issues,
            duration_ms=int(combined_report.summary.duration_seconds * 1000),
            exit_code=exit_code,
        )
        upgrade_msg = get_upgrade_notice(__version__)
        if upgrade_msg and not quiet:
            click.echo(upgrade_msg, err=json_mode)
        from hefesto.cli.growth import (
            GATED_ENRICH_LINE,
            GATED_SCOPE_LINE,
            note_finished_analysis,
            show_milestone,
            show_notice,
            show_upgrade_cta,
        )

        finished = note_finished_analysis()
        machine = output in MACHINE_OUTPUTS
        if (
            exit_code == 1
            and fail_on
            and combined_report.summary.files_analyzed > 0
            and resolve_source() == "hook"
        ):
            capture("hook_blocked")
            show_upgrade_cta(quiet=quiet, machine=machine)
        elif _enrich_refused(enrich):
            show_notice("gated_enrich", GATED_ENRICH_LINE, quiet=quiet, machine=machine)
        elif _scope_refused(
            include_third_party,
            include_generated,
            include_fixtures,
            scope_allow,
            scope_deny,
        ):
            show_notice("gated_scope", GATED_SCOPE_LINE, quiet=quiet, machine=machine)
        else:
            show_milestone(finished, quiet=quiet, machine=machine)

        _exit(exit_code)

    except Exception as e:
        click.echo(f"Analysis failed: {e}", err=True)
        _exit(1)


def _echo_analysis_config(paths_list, severity, exclude, quiet, json_mode=False):
    use_stderr = json_mode
    if not quiet:
        click.echo(f"Analyzing: {', '.join(paths_list)}", err=use_stderr)
        click.echo(f"Minimum severity: {severity.upper()}", err=use_stderr)

    exclude_patterns = [p.strip() for p in exclude.split(",") if p.strip()]
    if exclude_patterns and not quiet:
        click.echo(f"Excluding: {', '.join(exclude_patterns)}", err=use_stderr)


@cli.command()
def info():
    """Show Hefesto configuration and license info."""
    from hefesto.cli.growth import GATED_INFO_LINE, show_notice

    show_notice("gated_info", GATED_INFO_LINE)
    _exit(1)


@cli.command()
def check():
    """Check Hefesto installation and dependencies."""
    import importlib.util

    click.echo("Checking Hefesto installation...")
    click.echo("")

    # Check Python version
    py_version = sys.version_info
    click.echo(f"Python: {py_version.major}.{py_version.minor}.{py_version.micro}")
    if py_version < (3, 11):
        click.echo("   [ERROR] Python 3.11+ required", err=True)
    else:
        click.echo("   [OK] Version OK")

    click.echo("")
    click.echo("Core Dependencies:")

    deps = {
        "click": "Click (CLI framework)",
        "pydantic": "Pydantic (data validation)",
        "radon": "Radon (complexity metrics)",
        "bandit": "Bandit (security scanning)",
        "vulture": "Vulture (dead code detection)",
        "pylint": "Pylint (linting)",
        "jinja2": "Jinja2 (report templates)",
    }

    for module_name, description in deps.items():
        spec = importlib.util.find_spec(module_name)
        if spec:
            click.echo(f"   [OK] {description}")
        else:
            click.echo(f"   [MISSING] {description}")

    click.echo("")
    click.echo("Installation check complete!")


@cli.command()
@click.argument("license_key")
def activate(license_key: str):
    """
    Show how to activate a PRO/OMEGA license.

    The license is read from the HEFESTO_LICENSE_KEY environment variable;
    this command stores nothing. It checks the key format and prints the
    export line to use (shell profile and CI secret).

    Usage:
        hefesto activate HFST-XXXX-XXXX-XXXX-XXXX-XXXX
    """
    key = license_key.strip().upper()
    if not _LICENSE_KEY_RE.match(key):
        click.echo("Invalid license key format. Expected HFST-XXXX-XXXX-XXXX-XXXX-XXXX.", err=True)
        _exit(1)
    click.echo("HefestoAI reads the license from an environment variable; nothing is stored.")
    click.echo("Run this (and add it to your shell profile and as a CI secret):")
    click.echo("")
    click.echo(f"  export {LICENSE_KEY_ENV}={key}")
    click.echo("")
    if _pro_installed():
        click.echo("Pro package: installed.")
    else:
        click.echo("Pro package: NOT installed. Install it from the link in your HefestoAI")
        click.echo("download email (pip install ./hefesto_pro-<version>-py3-none-any.whl).")


@cli.command()
def deactivate():
    """
    Show how to deactivate the PRO/OMEGA license (unset the environment variable).
    """
    click.echo(f"Remove {LICENSE_KEY_ENV} from your environment, shell profile and CI secrets:")
    click.echo("")
    click.echo(f"  unset {LICENSE_KEY_ENV}")


@cli.command()
def status():
    """
    Show whether the Pro package is installed and a license key is set.
    """
    key = os.environ.get(LICENSE_KEY_ENV, "").strip().upper()
    pro = _pro_installed()
    click.echo(f"Pro package:  {'installed' if pro else 'not installed'}")
    if not key:
        click.echo(f"License key:  not set ({LICENSE_KEY_ENV})")
    elif _LICENSE_KEY_RE.match(key):
        click.echo(f"License key:  set ({key[:9]}-...)")
    else:
        click.echo("License key:  set, but not in HFST-XXXX-XXXX-XXXX-XXXX-XXXX format")
    if not (pro and key):
        click.echo("")
        click.echo(PRO_REQUIRED_MESSAGE)


@cli.command()
@click.option(
    "--project-root", type=click.Path(exists=True), default=".", help="Project root directory"
)  # noqa: E501
def check_ci_parity(project_root: str):
    """
    Check for discrepancies between local and CI environments.

    This validator compares:
    - Tool versions (flake8, black, isort, pytest)
    - Flake8 configuration (max-line-length, ignore rules)
    - Python version compatibility

    Example:
        hefesto check-ci-parity
        hefesto check-ci-parity --project-root /path/to/project
    """
    from pathlib import Path

    from hefesto.validators.ci_parity import CIParityChecker

    click.echo("Checking CI parity...")
    click.echo("")

    checker = CIParityChecker(Path(project_root))
    issues = checker.check_all()
    checker.print_report(issues)

    # Exit with error if HIGH priority issues found
    high_priority = [i for i in issues if i.severity.value == "HIGH"]
    if high_priority:
        _exit(1)


@cli.command()
@click.argument("test_directory", type=click.Path(exists=True), default="tests")
def check_test_contradictions(test_directory: str):
    """
    Detect contradictory assertions in test suite.

    Finds tests that call the same function with the same inputs
    but expect different outputs - a sign of logical inconsistency.

    Example:
        hefesto check-test-contradictions tests/
        hefesto check-test-contradictions .
    """
    from hefesto.validators.test_contradictions import TestContradictionDetector

    click.echo(f"Checking test contradictions in: {test_directory}")
    click.echo("")

    detector = TestContradictionDetector(test_directory)
    try:
        contradictions = detector.find_contradictions()
    except Exception as exc:  # internal error: never report PASS
        click.echo(
            f"Test Contradiction Check: internal error: {type(exc).__name__}: {exc}", err=True
        )
        _exit(2)
        return
    detector.print_report(contradictions)

    # Nothing checked is never a PASS (empty directory, or every file skipped)
    if detector.checked_files == 0:
        _exit(2)
        return
    # Exit with error if contradictions found
    if contradictions:
        _exit(1)


@cli.command(name="pr-review")
@click.option(
    "--project-root",
    type=click.Path(exists=True, file_okay=False),
    default=".",
    help="Project root containing the git repo (default: .)",
)
@click.option(
    "--base",
    default=None,
    help="Base ref/SHA for the diff (default: auto-detect via merge-base or GITHUB_BASE_REF)",
)
@click.option(
    "--head",
    default=None,
    help="Head ref/SHA for the diff (default: auto-detect via HEAD or GITHUB_SHA)",
)
@click.option(
    "--strict",
    is_flag=True,
    help="Include findings anywhere in touched files, not just in diff hunks",
)
@click.option(
    "--post",
    is_flag=True,
    help="Post inline review comments via gh CLI (non-idempotent — use workflow for dedup)",
)
@click.option(
    "--repo",
    default=None,
    help="GitHub repo slug (owner/name) when --post is used; auto-detected via gh if omitted",
)
@click.option(
    "--pr",
    type=int,
    default=None,
    help="PR number to post to when --post is used; auto-detected via gh if omitted",
)
@click.option(
    "--fail-on-new-suppressions",
    is_flag=True,
    help="Exit 1 when the diff adds a `# hefesto: ignore[TYPE] reason` comment",
)
@click.option(
    "--critical-tests-advisory",
    is_flag=True,
    help=(
        "Report critical_tests results without failing the run, even when a"
        " `block` entry is affected"
    ),
)
def pr_review(
    project_root,
    base,
    head,
    strict,
    post,
    repo,
    pr,
    fail_on_new_suppressions,
    critical_tests_advisory,
):
    """Generate a Hefesto PR review for the current diff.

    Default output is JSON on stdout, suitable for piping into the
    deduped workflow template under examples/github-actions/. Use
    ``--post`` to shell out to ``gh`` for a naïve non-idempotent post
    (convenience mode for small repos; use the workflow template in
    production so reruns don't duplicate comments).

    With a `critical_tests` section in `.hefesto.yaml` (read from the base
    commit), the JSON gains a `critical_tests` key and the run exits 1 when a
    `block` entry's test is deleted, skipped or emptied, or the policy is
    weakened; `--critical-tests-advisory` reports without failing.

    Examples:
        hefesto pr-review                                  # JSON to stdout
        hefesto pr-review --strict                         # file-level findings too
        hefesto pr-review --base main --head HEAD          # explicit refs
        hefesto pr-review --post --pr 42 --repo owner/name # convenience post
    """
    import json

    result = _run_pr_review(project_root, base, head, strict, critical_tests_advisory)
    if result is None:
        _exit(1)
        return

    _echo_new_suppressions(result.new_suppressions)
    _echo_critical_tests(result.critical_tests)
    if not post:
        click.echo(json.dumps(result.to_dict(), indent=2))
    elif not _post_pr_review(result, project_root, repo, pr):
        _exit(1)
        return
    if _pr_review_gate_failed(result, fail_on_new_suppressions):
        _exit(1)


def _run_pr_review(project_root, base, head, strict, critical_tests_advisory):
    """Run the review; None, with git's error on stderr, when a git step fails."""
    from pathlib import Path

    from hefesto.pr_review.orchestrator import run_pr_review

    try:
        return run_pr_review(
            Path(project_root),
            base=base,
            head=head,
            strict=strict,
            critical_tests_advisory=critical_tests_advisory,
        )
    except RuntimeError as exc:
        click.echo(f"hefesto pr-review: {exc}", err=True)
        return None


def _post_pr_review(result, project_root, repo, pr):
    """Post the findings through ``gh`` (``--post``); False when the run must exit 1."""
    from hefesto.pr_review.post import detect_repo_and_pr, post_findings

    if repo is None or pr is None:
        detected_repo, detected_pr = detect_repo_and_pr(cwd=project_root)
        repo = repo or detected_repo
        pr = pr or detected_pr

    if not repo or not pr:
        click.echo(
            "hefesto pr-review --post: --repo and --pr are required "
            "(or must be detectable via gh)",
            err=True,
        )
        return False

    if not result.head_sha:
        click.echo(
            "hefesto pr-review --post: could not resolve head SHA for commit_id",
            err=True,
        )
        return False

    counters = post_findings(
        repo=repo,
        pr_number=pr,
        commit_id=result.head_sha,
        findings=result.findings,
    )
    click.echo(
        f"Posted {counters['posted']} comment(s) "
        f"({counters['failed']} failed, {counters['skipped_no_hunk']} skipped)"
    )
    return counters["failed"] == 0


def _pr_review_gate_failed(result, fail_on_new_suppressions):
    """True when new suppressions (with the flag) or the critical_tests guard fail the run."""
    if fail_on_new_suppressions and result.new_suppressions:
        return True
    return result.critical_tests_block


@cli.command()
@click.option("--force", is_flag=True, help="Overwrite existing hooks")
def install_hooks(force: bool):
    """
    Install/update Hefesto git hooks (pre-commit + pre-push).

    In your own project this installs the hooks shipped with the package:
    pre-commit analyzes the staged files (--fail-on HIGH), pre-push analyzes the
    repository (--fail-on CRITICAL). In a clone of Agents-Hefesto, the
    contributor hooks in scripts/git-hooks/ are used instead.
    Exits 1 when no hook was installed or already up to date.

    Example:
        hefesto install-hooks
        hefesto install-hooks --force
    """
    repo_root = _find_repo_root()
    if not repo_root:
        _exit(1)

    hooks_path = _git_out(repo_root, ["config", "--get", "core.hooksPath"])
    if hooks_path:
        click.echo(
            f"core.hooksPath is set ({hooks_path}); hooks are managed elsewhere, nothing written.",
            err=True,
        )
        click.echo(
            "Call `python -m hefesto analyze <files> --fail-on HIGH` from that hook manager, "
            "or use the hefesto-analyze hook of the pre-commit framework "
            "(.pre-commit-config.yaml).",
            err=True,
        )
        _exit(1)

    use_repo_templates = _is_hefesto_repo(repo_root)
    if use_repo_templates:
        click.echo("Using the Agents-Hefesto contributor hooks from scripts/git-hooks/.")
    else:
        click.echo("Using the hooks shipped with hefesto-ai.")

    git_hooks = _git_out(repo_root, ["rev-parse", "--git-path", "hooks"])
    if git_hooks:
        hooks_dir = Path(git_hooks)
        if not hooks_dir.is_absolute():
            hooks_dir = repo_root / hooks_dir
    else:
        hooks_dir = repo_root / ".git" / "hooks"

    ok = 0
    installed = 0
    for hook_name in ("pre-commit", "pre-push"):
        result = _install_hook(repo_root, hook_name, force, use_repo_templates, hooks_dir)
        if result in ("installed", "current"):
            ok += 1
        if result == "installed":
            installed += 1

    if ok == 0:
        click.echo(
            "No hooks were installed. Use --force to overwrite existing hooks.",
            err=True,
        )
        _exit(1)

    if installed:
        from hefesto.telemetry.client import capture

        capture("hooks_installed")


@cli.command("init")
@click.pass_context
def init_cmd(ctx: click.Context) -> None:
    """Install the git hooks and print the plans link.

    Uses the same installer as ``install-hooks``. Running it again leaves
    hooks that already match in place.
    """
    ctx.invoke(install_hooks)
    from hefesto.cli.growth import INIT_LINE, show_notice

    show_notice("init", INIT_LINE)


def _git_out(repo_root, args):
    """Return stripped stdout of a git command in repo_root, or None on failure."""
    import subprocess

    try:
        res = subprocess.run(
            ["git", *args], cwd=repo_root, capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        return None
    out = res.stdout.strip()
    return out if res.returncode == 0 and out else None


def _is_hefesto_repo(repo_root) -> bool:
    """True only for a clone of Agents-Hefesto (root pyproject name hefesto-ai)."""
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    import tomllib

    try:
        return bool(tomllib.loads(text).get("project", {}).get("name") == "hefesto-ai")
    except Exception:
        return False


@cli.group()
def telemetry_cmd() -> None:
    """Pseudonymous usage telemetry (on by default)."""


@telemetry_cmd.command("disable")
def telemetry_disable() -> None:
    """Stop pseudonymous usage telemetry on this machine."""
    from hefesto.telemetry.client import disable

    disable()
    click.echo(
        "Pseudonymous telemetry is off on this machine. "
        "Turn it back on by deleting ~/.hefesto/telemetry_disabled."
    )


# Register the group
cli.add_command(telemetry_cmd, name="telemetry")


def main() -> None:
    """Used by ``python -m hefesto.cli.main``. The console script calls ``cli``."""
    try:
        cli.main(prog_name="hefesto", standalone_mode=False)
    except click.ClickException as exc:
        exc.show()
        sys.exit(exc.exit_code)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            code = 0
        elif not isinstance(code, int):
            code = 1
        sys.exit(code)
    except Exception as exc:
        click.echo(f"Unexpected error: {exc}", err=True)
        sys.exit(1)


def _find_repo_root():
    import subprocess
    from pathlib import Path

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
        )
        return Path(result.stdout.strip())
    except (subprocess.CalledProcessError, FileNotFoundError):
        current = Path.cwd()
        for parent in [current] + list(current.parents):
            if (parent / ".git").exists():
                return parent

    click.echo("Error: Not a git repository!", err=True)
    click.echo("   Run this command from within a git repository.")
    return None


def _install_hook(repo_root, hook_name, force, use_repo_templates, hooks_dir) -> str:
    """Install one hook. Return installed, current, or skipped."""
    import os
    import stat

    from hefesto.cli.hook_templates import render

    if use_repo_templates:
        source_hook = repo_root / "scripts" / "git-hooks" / hook_name
        if not source_hook.exists():
            click.echo(f"Skipping {hook_name}: template not found at {source_hook}", err=True)
            return "skipped"
        content = source_hook.read_bytes().replace(b"\r\n", b"\n")
    else:
        content = render(hook_name, sys.executable).encode("utf-8")

    hooks_dir.mkdir(parents=True, exist_ok=True)
    dest_hook = hooks_dir / hook_name

    if dest_hook.exists() and not force:
        try:
            if dest_hook.read_bytes() == content:
                click.echo(f"{hook_name}: already up to date.")
                return "current"
        except OSError:
            pass
        click.echo(f"{hook_name}: already exists at {dest_hook}. Use --force to overwrite.")
        return "skipped"

    try:
        dest_hook.write_bytes(content)
        st = os.stat(dest_hook)
        os.chmod(dest_hook, st.st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        click.echo(f"{hook_name}: installed to {dest_hook}")
        return "installed"
    except Exception as e:
        click.echo(f"Error installing {hook_name}: {e}", err=True)
        _exit(1)
        return "skipped"


def _mount_iris_ingest(app):
    """Mount IRIS Learning Risk Engine ingest endpoints if iris is installed.

    Uses the same optional-import pattern as other PRO features.
    Store selection: BigQueryStore when IRIS_BQ_PROJECT is set, else InMemoryStore.
    """
    try:
        import os

        from iris.core.ingest import create_ingest_router

        if os.environ.get("IRIS_BQ_PROJECT"):
            from iris.core.ingest import BigQueryStore

            store = BigQueryStore(
                project_id=os.environ["IRIS_BQ_PROJECT"],
                dataset=os.environ.get("IRIS_BQ_DATASET", "omega_audit"),
            )
        else:
            from iris.core.ingest import InMemoryStore

            store = InMemoryStore()

        router = create_ingest_router(store)
        if router is not None:
            app.include_router(router)
            click.echo("  IRIS: ingest endpoints mounted (/v1/ingest/)")
    except ImportError:
        pass  # IRIS not installed — skip silently


def _enable_experimental(engine, experimental: Optional[str]) -> None:
    """``--experimental``: unknown names exit 2; graduated names only warn."""
    from hefesto.core.experimental import ExperimentalError, parse

    try:
        enabled, warnings = parse(experimental)
    except ExperimentalError as exc:
        click.echo(f"Error: --experimental: {exc}", err=True)
        _exit(2)
        return
    for text in warnings:
        click.echo(f"Warning: --experimental: {text}", err=True)
    engine.experimental = enabled


def _enable_lineage(engine, lineage: bool, output: str) -> None:
    """``--lineage``: JSON only; with another --output it warns and is ignored."""
    if not lineage:
        return
    if output != "json":
        click.echo(
            f"Warning: --lineage is JSON-only; ignored with --output {output}.",
            err=True,
        )
        return
    engine.collect_lineage = True


def _lineage_section(engine):
    """The ``lineage`` JSON section; None unless ``--lineage`` enabled it on the engine."""
    if not getattr(engine, "collect_lineage", False):
        return None
    return engine.cobol_lineage()


def _setup_analyzer_engine(
    severity,
    quiet,
    json_mode=False,
    scope_config=None,
    enrich_config=None,
    enrich_min_severity="MEDIUM",
    enrich_max_findings=50,
):
    from hefesto.analyzers import (
        BestPracticesAnalyzer,
        CodeSmellAnalyzer,
        ComplexityAnalyzer,
        JsSecurityAnalyzer,
        NarrowSemanticAnalyzer,
        SecurityAnalyzer,
    )
    from hefesto.core.analyzer_engine import AnalyzerEngine

    # When json_mode, suppress verbose output so stdout stays clean
    verbose = not quiet and not json_mode

    if verbose:
        import click

        click.echo("")

    try:
        engine = AnalyzerEngine(
            severity_threshold=severity,
            verbose=verbose,
            scope_config=scope_config,
            enrich_config=enrich_config,
            quiet=quiet,
            enrich_min_severity=enrich_min_severity,
            enrich_max_findings=enrich_max_findings,
        )

        # Register all analyzers
        engine.register_analyzer(ComplexityAnalyzer())
        engine.register_analyzer(CodeSmellAnalyzer())
        engine.register_analyzer(SecurityAnalyzer())
        engine.register_analyzer(BestPracticesAnalyzer())

        # EPIC 4: Resource Safety Pack v1
        from hefesto.security.packs.resource_safety_v1 import ResourceSafetyAnalyzer

        engine.register_analyzer(ResourceSafetyAnalyzer())

        # Phase 4: Narrow Semantic checks (Python-only)
        engine.register_analyzer(NarrowSemanticAnalyzer())

        # Experimental JavaScript and TypeScript rules (off unless js-security).
        engine.register_analyzer(JsSecurityAnalyzer())

        # Phase 1a: Operational Truth (project-level analyzers)
        # Phase 1b: CiParityAnalyzer adapts validators/ci_parity into the pipeline
        from hefesto.analyzers.operational_truth import (
            CiParityAnalyzer,
            DocsVsEntrypointsAnalyzer,
            ImportsVsDepsAnalyzer,
            InstallArtifactParityAnalyzer,
            PackagingParityAnalyzer,
        )

        engine.register_project_analyzer(ImportsVsDepsAnalyzer())
        engine.register_project_analyzer(DocsVsEntrypointsAnalyzer())
        engine.register_project_analyzer(PackagingParityAnalyzer())
        engine.register_project_analyzer(InstallArtifactParityAnalyzer())
        engine.register_project_analyzer(CiParityAnalyzer())

        # Experimental agent skill rules (off unless skill-security).
        from hefesto.analyzers.skill_security import SkillSecurityAnalyzer

        engine.register_project_analyzer(SkillSecurityAnalyzer())

        return engine
    except Exception as e:
        import click

        click.echo(f"Analysis failed: {e}", err=True)
        return None


def _vendored_skipped_count(engine) -> int:
    """Files the engine has left out as vendored JavaScript so far (0 if unsupported)."""
    if not hasattr(engine, "_build_meta"):
        return 0
    skipped = engine._build_meta().get("vendored_skipped") or {}
    return int(skipped.get("count", 0))


def _not_analyzed_hint(engine, before: int) -> str:
    """'; N file(s) could not be analyzed' for files the last path left out."""
    failed = len(getattr(engine, "_not_analyzed", [])) - before
    return f"; {failed} file(s) could not be analyzed" if failed > 0 else ""


def _zero_files_cause(engine, before: int) -> str:
    """Why the last path analyzed nothing: a missing grammar, else the generic cause."""
    entries = getattr(engine, "_not_analyzed", [])[before:]
    grammars = sorted(
        {e.get("grammar") for e in entries if e.get("reason") == "grammar_unavailable"}
    )
    if grammars:
        return (
            f"tree-sitter grammar could not be loaded for {', '.join(grammars)};"
            " offline, or an empty or damaged grammar cache?"
        )
    return "no supported source files, or every file was excluded"


def _missing_parser_hint(engine, before: int) -> str:
    """'; parser unavailable for X (pip install ...)' when the last path hit one."""
    failures = getattr(engine, "_parser_failures", [])[before:]
    langs = sorted({f["language"] for f in failures if f.get("category") == "parser_unavailable"})
    if not langs:
        return ""
    return f'; parser unavailable for {", ".join(langs)} (pip install "hefesto-ai[multilang]")'


def _run_analysis_loop(engine, paths_list, exclude_patterns):
    all_file_results = []
    total_loc = 0
    total_duration = 0.0

    # One COPY index for all paths, so `analyze a.cbl b.cpy` sees both (COBOL007/015).
    if len(paths_list) > 1 and hasattr(engine, "prepare_cobol_index"):
        engine.prepare_cobol_index(list(paths_list), exclude_patterns or [])

    for path in paths_list:
        vendored_before = _vendored_skipped_count(engine)
        failed_before = len(getattr(engine, "_not_analyzed", []))
        parser_before = len(getattr(engine, "_parser_failures", []))
        report = engine.analyze_path(path, exclude_patterns)
        if not report.file_results:
            # Always on stderr, even with --quiet: an empty run is never a pass.
            hint = ""
            vendored = _vendored_skipped_count(engine) - vendored_before
            if vendored > 0:
                noun = "file" if vendored == 1 else "files"
                hint = f"; {vendored} {noun} skipped as vendored (use --include-vendored)"
            hint += _not_analyzed_hint(engine, failed_before)
            hint += _missing_parser_hint(engine, parser_before)
            click.echo(
                f"Warning: no files were analyzed in {path} "
                f"({_zero_files_cause(engine, failed_before)}){hint}",
                err=True,
            )
        all_file_results.extend(report.file_results)
        total_loc += report.summary.total_loc
        total_duration += report.summary.duration_seconds

    source_cache = getattr(engine, "source_cache", {})
    return all_file_results, total_loc, total_duration, source_cache


def _echo_new_suppressions(new_suppressions):
    """List suppression comments a diff adds, on stderr (stdout stays JSON)."""
    if not new_suppressions:
        return
    click.echo(f"New line suppressions ({len(new_suppressions)}):", err=True)
    for item in new_suppressions:
        types = ", ".join(item.get("types") or [])
        problem = f" (malformed: {item['problem']})" if item.get("problem") else ""
        click.echo(f"  {item['file']}:{item['line']} [{types}] {item['reason']}{problem}", err=True)


def _critical_tests_lines(section):
    """One stderr line per critical_tests finding, policy change and error."""
    lines = []
    for item in section["findings"]:
        tag = "BLOCK" if item["blocks"] else "warn"
        entries = ", ".join(entry["id"] for entry in item["entries"])
        lines.append(f"  {tag:<5} {item['nodeid']} {item['rule_id']} [{entries}]: {item['detail']}")
    for item in section["policy_changes"]:
        tag = (
            "BLOCK"
            if item["blocks"]
            else ("info" if item["rule_id"].endswith("MIGRATED") else "warn")
        )
        entry = item["entry_id"] or "-"
        lines.append(f"  {tag:<5} {item['rule_id']} {item['kind']} [{entry}]: {item['detail']}")
    for item in section["errors"]:
        tag = "BLOCK" if item["blocks"] else "error"
        lines.append(f"  {tag:<5} {item['path'] or '-'} ({item['side']}): {item['message']}")
    return lines


_CRITICAL_TESTS_COUNTS = (
    ("findings", "finding"),
    ("policy_changes", "policy change"),
    ("errors", "error"),
)


def _critical_tests_header(section):
    if not section["enforced"]:
        reason = section["notes"][0] if section["notes"] else "the base policy cannot be read"
        return f"Critical tests: not enforced ({reason})"
    parts = [
        f"{len(section[key])} {word}" + ("" if len(section[key]) == 1 else "s")
        for key, word in _CRITICAL_TESTS_COUNTS
        if section[key]
    ]
    where = f"{section['policy_path']} at {section['policy_ref'][:12]}"
    return f"Critical tests ({where}): {', '.join(parts) or 'no changes'}"


def _critical_tests_footer(section):
    if not section["blocking"]:
        return None
    if section["advisory"]:
        return "Critical tests: would block; --critical-tests-advisory keeps the exit code"
    return "Critical tests: blocking (exit 1)"


def _one_line(text):
    """``text`` with control characters escaped, so a value cannot start a log line.

    A head config's error text reaches stderr; a raw newline there could start
    a line that CI reads as a command (``::error::`` on GitHub Actions).
    """
    if text.isprintable():
        return text
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape", "backslashreplace").decode("ascii")
        for ch in text
    )


def _echo_critical_tests(section):
    """Summarize the critical_tests guard on stderr (stdout stays JSON)."""
    if section is None:
        return
    footer = _critical_tests_footer(section)
    lines = [_critical_tests_header(section), *_critical_tests_lines(section)]
    for line in lines + ([footer] if footer else []):
        click.echo(_one_line(line), err=True)


def _apply_line_suppressions(all_file_results, source_cache):
    """Apply ``# hefesto: ignore[TYPE] reason`` (Python files) after analysis.

    Warnings for ignored directives always go to stderr, even with --quiet.
    """
    from hefesto.core.suppressions import apply_suppressions

    warnings = apply_suppressions(all_file_results, source_cache)
    for item in warnings:
        click.echo(f"Warning: {item['file']}:{item['line']}: {item['message']}", err=True)
    return warnings


def _run_ml_analysis(all_file_results, source_cache, quiet, json_mode):
    """Run ML-powered semantic duplication analysis (OMEGA/PRO only)."""
    import os

    tier = os.environ.get("HEFESTO_TIER", "")
    if tier not in ("professional", "omega"):
        return
    try:
        from hefesto.analyzers.semantic_duplication import find_semantic_duplicates

        if not quiet and not json_mode:
            import click

            click.echo("Running ML semantic analysis...", err=json_mode)
        ml_issues, stats = find_semantic_duplicates(all_file_results, source_cache)
        if ml_issues:
            file_map = {fr.file_path: fr for fr in all_file_results}
            for issue in ml_issues:
                fr = file_map.get(issue.file_path)
                if fr:
                    fr.issues.append(issue)
            if not quiet and not json_mode:
                import click

                click.echo(
                    "   ML: {} functions, {} duplicates ({:.0f}ms)".format(
                        stats["functions"], stats["pairs"], stats["duration_ms"]
                    ),
                    err=json_mode,
                )
        elif not quiet and not json_mode:
            import click

            click.echo("   ML: No semantic duplicates found", err=json_mode)
    except Exception as e:
        import logging

        logging.getLogger(__name__).debug("ML analysis skipped: %s", e)


def _run_format_check(enabled, all_file_results, source_cache, quiet, json_mode):
    """Opt-in Black check (--format-check). A missing Black never fails the run.

    Like the ML pass above, findings are appended after the engine's
    ``--severity`` filter: the user explicitly asked for them, so they are
    shown even though they are LOW. ``--fail-on`` / ``--exclude-types``
    still apply to them as to any other finding.
    """
    if not enabled:
        return
    stats = _collect_format_drift(all_file_results, source_cache)
    if stats is not None and not (quiet or json_mode):
        click.echo(stats.summary_line())


def _collect_format_drift(all_file_results, source_cache):
    """Run Black in check mode; warnings go to stderr. Returns stats, or None if skipped."""
    from hefesto.analyzers import format_drift

    if not format_drift.is_black_available():
        click.echo(format_drift.BLACK_MISSING_WARNING, err=True)
        return None

    try:
        _, stats = format_drift.run_format_check(all_file_results, source_cache)
    except Exception as e:
        click.echo(f"Warning: --format-check failed and was skipped: {e}", err=True)
        return None

    for warning in stats.warnings:
        click.echo(f"Warning: {warning}", err=True)
    return stats


def _generate_report(all_file_results, total_loc, total_duration, output, save_html, meta=None):
    from hefesto.core.analysis_models import AnalysisReport, AnalysisSummary

    # Get all issues from combined file results
    all_issues = []
    for file_result in all_file_results:
        all_issues.extend(file_result.issues)

    # Create combined report
    combined_summary = AnalysisSummary(
        files_analyzed=len(all_file_results),
        total_issues=len(all_issues),
        critical_issues=sum(1 for i in all_issues if i.severity.value == "CRITICAL"),
        high_issues=sum(1 for i in all_issues if i.severity.value == "HIGH"),
        medium_issues=sum(1 for i in all_issues if i.severity.value == "MEDIUM"),
        low_issues=sum(1 for i in all_issues if i.severity.value == "LOW"),
        total_loc=total_loc,
        duration_seconds=total_duration,
        suppressed_issues=sum(len(r.suppressed_issues) for r in all_file_results),
    )

    combined_report = AnalysisReport(
        summary=combined_summary,
        file_results=all_file_results,
        meta=meta or {},
    )
    return combined_report


def _print_report(combined_report, output, save_html, quiet, max_issues):
    import click

    from hefesto.reports import HTMLReporter, JSONReporter, SARIFReporter, TextReporter

    json_mode = output in MACHINE_OUTPUTS

    # Apply max_issues limit if specified (affects display only)
    display_issues = combined_report.get_all_issues()
    if max_issues and len(display_issues) > max_issues:
        if not quiet:
            click.echo(
                f"(Showing first {max_issues} of {len(display_issues)} issues)",
                err=json_mode,
            )

    # Generate output
    reporters = {
        "text": TextReporter,
        "json": JSONReporter,
        "sarif": SARIFReporter,
        "html": HTMLReporter,
    }
    result = reporters[output]().generate(combined_report)
    if output == "html" and save_html:
        with open(save_html, "w", encoding="utf-8") as f:
            f.write(result)
        click.echo(f"HTML report saved to: {save_html}")
    else:
        click.echo(result)


def _write_sarif(combined_report, sarif_file, quiet, json_mode):
    """--sarif-file: write the SARIF log next to the normal output."""
    from hefesto.reports.sarif_reporter import SARIFReporter

    Path(sarif_file).parent.mkdir(parents=True, exist_ok=True)
    Path(sarif_file).write_text(SARIFReporter().generate(combined_report), encoding="utf-8")
    if not quiet:
        click.echo(f"SARIF report saved to: {sarif_file}", err=json_mode)


def _not_analyzed_gate_fails(
    fail_on, combined_report, quiet, json_mode, allow_not_analyzed
) -> bool:
    """Under --fail-on, a found file that could not be analyzed fails the gate.

    Checked before the zero-files rule, so --allow-no-files never turns a file
    that failed into a pass. --allow-not-analyzed opts out (the file is still
    listed in the report and warned about on stderr).
    """
    not_analyzed = (combined_report.meta or {}).get("not_analyzed") or []
    if not fail_on or not not_analyzed:
        return False
    if allow_not_analyzed:
        if not quiet:
            click.echo(
                f"\nGate: {len(not_analyzed)} file(s) not analyzed, not counted"
                " (--allow-not-analyzed)",
                err=json_mode,
            )
        return False
    if not quiet:
        click.echo(
            f"\nGate failure: {len(not_analyzed)} file(s) could not be analyzed (exit 1)",
            err=json_mode,
        )
    return True


def _determine_exit_code(
    combined_report,
    fail_on,
    exclude_types,
    quiet,
    json_mode=False,
    allow_no_files=False,
    allow_not_analyzed=False,
):
    if _not_analyzed_gate_fails(fail_on, combined_report, quiet, json_mode, allow_not_analyzed):
        return 1
    if fail_on and combined_report.summary.files_analyzed == 0:
        if allow_no_files:
            # Opted out (--allow-no-files): an intentionally empty run keeps exit 0.
            # The "no files were analyzed" warning has already been printed.
            if not quiet:
                click.echo(
                    "\nGate skipped: no files were analyzed (--allow-no-files)", err=json_mode
                )
            return 0
        # A gate that checked nothing must not pass.
        if not quiet:
            click.echo("\nGate failure: no files were analyzed (exit 1)", err=json_mode)
        return 1
    return _severity_gate_exit_code(combined_report, fail_on, exclude_types, quiet, json_mode)


def _severity_gate_exit_code(combined_report, fail_on, exclude_types, quiet, json_mode):
    import click

    use_stderr = json_mode
    exit_code = 0

    if fail_on:
        severity_order = ["LOW", "MEDIUM", "HIGH", "CRITICAL"]
        fail_on_idx = severity_order.index(fail_on.upper())

        # Parse exclude_types for gate filtering
        excluded_types = set()
        if exclude_types:
            excluded_types = {t.strip().upper() for t in exclude_types.split(",") if t.strip()}

        # Filter issues for gate evaluation (exclude specified types)
        gate_issues = [
            issue
            for issue in combined_report.get_all_issues()
            if issue.issue_type.value not in excluded_types
        ]

        for issue in gate_issues:
            issue_idx = severity_order.index(issue.severity.value)
            if issue_idx >= fail_on_idx:
                exit_code = 1
                break

        if exit_code == 1 and not quiet:
            click.echo(
                f"\nGate failure: {fail_on.upper()} or higher issues found (exit 1)",
                err=use_stderr,
            )
        elif not quiet:
            if excluded_types:
                click.echo(
                    f"\nGate passed: no {fail_on.upper()}+ issues"
                    f" after excluding {len(excluded_types)} type(s))",
                    err=use_stderr,
                )
            else:
                click.echo(
                    f"\nGate passed: no {fail_on.upper()}+ issues",
                    err=use_stderr,
                )
    # Without --fail-on: always exit 0 (findings reported in output, not via exit code)

    return exit_code


@cli.command()
@click.argument("template_file", type=click.Path(exists=True))
@click.option("--region", required=True, help="AWS Region")
@click.option("--stack-name", help="CloudFormation Stack Name")
@click.option("--tags", help="Tags to resolve (key=value,key2=value2)")
@click.option(
    "--fail-on",
    type=click.Choice(["LOW", "MEDIUM", "HIGH", "CRITICAL"]),
    help="Fail if severity >= level",
)
def drift(template_file, region, stack_name, tags, fail_on):
    """Detect configuration drift in IaC."""
    from hefesto.core.drift_runner import DriftRunner

    # Parse tags
    tag_dict = {}
    if tags:
        try:
            for item in tags.split(","):
                k, v = item.split("=")
                tag_dict[k.strip()] = v.strip()
        except ValueError:
            click.echo("Error: Invalid tags format. Use key=value,key2=value2", err=True)
            sys.exit(1)

    runner = DriftRunner()
    result = runner.run(
        template_path=template_file,
        region=region,
        stack_name=stack_name,
        tags=tag_dict,
    )

    # Print Report
    click.echo("\nDrift Analysis Report")
    click.echo("---------------------")
    click.echo(f"Region: {result.summary['region']}")
    if result.summary.get("stack_name"):
        click.echo(f"Stack: {result.summary['stack_name']}")

    click.echo(f"\nFindings: {len(result.findings)}")
    for finding in result.findings:
        click.echo(f"- [{finding.severity}] {finding.evidence}")

    # Exit Code Logic
    exit_code = 0
    severity_map = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}

    # Determine threshold (default to HIGH if not specified)
    threshold_level = fail_on if fail_on else "HIGH"
    threshold = severity_map[threshold_level]

    for finding in result.findings:
        if severity_map.get(finding.severity, 0) >= threshold:
            exit_code = 2
            break

    sys.exit(exit_code)


def _enrich_refused(enrich: str) -> bool:
    """True when the user asked for enrichment and the PRO package is absent."""
    if enrich == "off":
        return False
    from hefesto.pro_optional import HAS_ENRICHMENT

    return not HAS_ENRICHMENT


def _scope_refused(
    include_third_party: bool,
    include_generated: bool,
    include_fixtures: bool,
    scope_allow: Tuple[str, ...],
    scope_deny: Tuple[str, ...],
) -> bool:
    """True when a scope flag was passed and scope gating is not installed."""
    requested = bool(
        include_third_party or include_generated or include_fixtures or scope_allow or scope_deny
    )
    if not requested:
        return False
    from hefesto.pro_optional import HAS_SCOPE_GATING

    return not HAS_SCOPE_GATING


def _iris_requested_but_missing() -> bool:
    """True when ``IRIS_BQ_PROJECT`` is set and the IRIS package is not installed.

    ``_mount_iris_ingest`` is the OMEGA gate: it reads that variable and skips
    the mount on ``ImportError``.
    """
    if not os.environ.get("IRIS_BQ_PROJECT", "").strip():
        return False
    import importlib

    try:
        importlib.import_module("iris.core.ingest")
    except ImportError:
        return True
    return False


def _build_scope_config(
    include_third_party, include_generated, include_fixtures, scope_allow, scope_deny
):
    """Build ScopeGatingConfig from CLI flags, or None if PRO unavailable."""
    from hefesto.pro_optional import HAS_SCOPE_GATING, ScopeGatingConfig

    if not HAS_SCOPE_GATING:
        return None

    return ScopeGatingConfig(
        include_third_party=include_third_party,
        include_generated=include_generated,
        include_fixtures=include_fixtures,
        allow_patterns=list(scope_allow),
        deny_patterns=list(scope_deny),
    )


def _build_enrich_config(
    enrich, enrich_provider, enrich_timeout, enrich_cache_ttl, enrich_cache_max
):
    """Build EnrichmentConfig from CLI flags, or None if off/unavailable."""
    if enrich == "off":
        return None

    from hefesto.pro_optional import HAS_ENRICHMENT, EnrichmentConfig

    if not HAS_ENRICHMENT or EnrichmentConfig is None:
        click.echo("Warning: --enrich requires Hefesto PRO; enrichment will be skipped.", err=True)
        return None

    if not enrich_provider:
        click.echo(
            "Warning: enrichment enabled but no providers configured; will be skipped.", err=True
        )

    return EnrichmentConfig(
        enabled=True,
        local_only=(enrich == "local"),
        timeout_seconds=float(enrich_timeout),
        cache_ttl_seconds=enrich_cache_ttl,
        cache_max_size=enrich_cache_max,
        providers=list(enrich_provider),
    )


if __name__ == "__main__":
    main()
