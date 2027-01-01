"""SKILL005: a skill or a ``.mcp.json`` asks to install or run something without a fixed version.

The commands here are only read as text. Nothing is installed, run or looked up.
"""

from __future__ import annotations

import inspect
import json
import socket
import sys
import time
from pathlib import Path
from typing import Dict, List

import pytest
from click.testing import CliRunner

from hefesto.analyzers import skill_security
from hefesto.analyzers.skill_security import (
    SkillSecurityAnalyzer,
    check_unpinned_mcp,
    check_unpinned_skill,
)
from hefesto.analyzers.unpinned_commands import unpinned_in_command, unpinned_in_mcp
from hefesto.cli.main import cli

SHA = "0123456789abcdef0123456789abcdef01234567"
FLAG = ("--experimental", "skill-security")


def _tree(root: Path, files: Dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _skill(body: str) -> str:
    return f"---\nname: s\ndescription: d\n---\n{body}\n"


def _mcp(command: str, *args: str, key: str = "mcpServers") -> str:
    return json.dumps({key: {"srv": {"command": command, "args": list(args)}}}, indent=2)


def _analyzer(root: Path, excludes=(), enabled: bool = True):
    analyzer = SkillSecurityAnalyzer()
    analyzer.skill_rules = enabled
    analyzer.exclude_patterns = list(excludes)
    return analyzer, analyzer.analyze_project(root)


def _found(root: Path, excludes=()) -> List[tuple]:
    return [(i.rule_id, i.line) for i in _analyzer(root, excludes)[1]]


def _run(path: Path, *args: str, output: str = "json"):
    mix = "mix_stderr" in inspect.signature(CliRunner.__init__).parameters
    runner = CliRunner(mix_stderr=False) if mix else CliRunner()
    return runner.invoke(
        cli,
        ["analyze", str(path), "--output", output, "--no-config", *args],
        catch_exceptions=False,
    )


# ----------------------------------------------------------------- commands


@pytest.mark.parametrize(
    "command, names",
    [
        ("npx foo", ["foo"]),
        ("npx -y @scope/pkg run", ["@scope/pkg"]),
        ("npx foo@latest", ["foo@latest"]),
        ("npx foo@^1.2.3", ["foo@^1.2.3"]),
        ("npx foo@1", ["foo@1"]),
        ("npx --yes --package bar foo", ["bar"]),
        ("npx --package=bar foo", ["bar"]),
        ("npx github:o/r", ["github:o/r"]),
        ("npx o/r#main", ["o/r#main"]),
        ("uvx tool --flag", ["tool"]),
        ("uvx tool@latest", ["tool@latest"]),
        ("uvx --from 'pkg>=1' tool", ["pkg>=1"]),
        ("uvx --from git+https://github.com/o/r tool", ["git+https://github.com/o/r"]),
        ("uvx --with extra tool==1.0", ["extra"]),
        ("uv tool run tool", ["tool"]),
        ("pip install foo", ["foo"]),
        ("pip3 install -U foo bar==1.0 baz", ["foo", "baz"]),
        ("python -m pip install 'foo[x]>=1,<2'", ["foo[x]>=1,<2"]),
        ("<python> -m pip install foo", ["foo"]),
        ('"$PY" -m pip install foo', ["foo"]),
        ("uv pip install foo~=1.4", ["foo~=1.4"]),
        ("pip install foo==1.*", ["foo==1.*"]),
        (
            "pip install git+https://github.com/o/r.git@main",
            ["git+https://github.com/o/r.git@main"],
        ),
        ("pip install -e git+ssh://git@github.com/o/r", ["git+ssh://git@github.com/o/r"]),
        ("git clone https://github.com/o/r", ["https://github.com/o/r"]),
        ("git clone --depth 1 -b main https://github.com/o/r d", ["https://github.com/o/r"]),
        ("git clone git@github.com:o/r.git", ["git@github.com:o/r.git"]),
        # the command is found behind prompts, assignments, wrappers and operators
        ("$ npx foo", ["foo"]),
        ("sudo FOO=1 pip install foo", ["foo"]),
        ("cd x && npx foo | tee log", ["foo"]),
        ("(npx foo)", ["foo"]),
        ("bash -c 'npx foo'", ["foo"]),
        ("npx foo > out.txt 2>&1", ["foo"]),
        ("npx foo >out.txt", ["foo"]),
        ("!pip install foo", ["foo"]),  # notebook cell
        ("/usr/local/bin/npx foo", ["foo"]),
    ],
)
def test_unpinned_commands(command: str, names: List[str]) -> None:
    assert [u.package for u in unpinned_in_command(command)] == names


@pytest.mark.parametrize(
    "command",
    [
        "npx foo@1.2.3",
        "npx -y @scope/pkg@1.2.3-beta.1 --port 80",
        "npx -p typescript@5.4.2 tsc",
        f"npx github:o/r#{SHA}",
        "npx --no-install tsc",  # never downloads
        "npx ./local-tool",
        "uvx tool@1.2.3",
        "uvx tool==1.2.3",
        "uvx --from pkg==1.2 tool",
        "uvx --python 3.12 tool==1.0",
        "uvx --from ./pkg tool",
        f"uvx --from git+https://github.com/o/r@{SHA} tool",
        "pip install foo==1.2.3 'bar[x]==2.0'",
        "pip install -r requirements.txt",
        "pip install -c constraints.txt foo",  # versions live in the file
        "pip install .",
        "pip install -e '.[dev]'",
        "pip install ./dist/foo.whl",
        "pip install dist/*.whl",
        "pip install 'foo @ git+https://github.com/o/r@v1.2.3'",
        "pip install https://example.invalid/foo-1.2.3-py3-none-any.whl",
        "pip install --target lib --index-url https://example.invalid/simple foo==1.0",
        "git clone --branch v1.2.3 https://github.com/o/r",
        f"git clone --revision={SHA} https://github.com/o/r",
        "git clone ../other",
        # a placeholder names nothing
        "npx <package>",
        "pip install PACKAGE_NAME",
        "pip install $PKG",
        "git clone https://github.com/<you>/repo",
        "npx {{tool}}",
        # not one of the four commands
        "npx",
        "npx --version",
        "pip install",
        "pip list",
        "git status",
        "npm install foo",
        "echo npx foo",
        "",
        "npx 'unbalanced",
    ],
)
def test_pinned_local_or_unknown_commands_are_quiet(command: str) -> None:
    if command.endswith("'unbalanced"):
        unpinned_in_command(command)  # must not raise
        return
    assert unpinned_in_command(command) == []


# ----------------------------------------------------------------- SKILL.md


def test_inline_and_fenced_commands_are_reported_with_their_line(tmp_path: Path) -> None:
    body = "Run `uvx tool` first.\n\n```bash\n# setup\npip install \\\n  foo\n```"
    root = _tree(tmp_path, {"s/SKILL.md": _skill(body)})
    issues = _analyzer(root)[1]
    assert [(i.rule_id, i.line, i.severity.value) for i in issues] == [
        ("SKILL005", 5, "MEDIUM"),
        ("SKILL005", 9, "MEDIUM"),
    ]
    assert "uvx" in issues[0].message and "tool" in issues[0].message


@pytest.mark.parametrize(
    "body",
    [
        "This skill uses npx and pip install to work.",  # prose, no command
        "`npx` must be on PATH.",
        "Do not run `npx foo`.",
        "Never use `pip install foo`; use the lockfile.",
        "```bash\n# npx foo\n```",
        "```bash\ngit clone https://github.com/o/r\ncd r\ngit checkout v1.2.3\n```",
        "`git clone https://github.com/o/r && cd r && git checkout " + SHA + "`",
    ],
)
def test_text_that_does_not_ask_for_an_unpinned_install(tmp_path: Path, body: str) -> None:
    assert _found(_tree(tmp_path, {"s/SKILL.md": _skill(body)})) == []


@pytest.mark.parametrize(
    "body",
    [
        "Do not worry, run `npx foo`.",
        "```bash\ngit clone https://github.com/o/r\ngit checkout main\n```",
    ],
)
def test_near_misses_are_still_reported(tmp_path: Path, body: str) -> None:
    found = _found(_tree(tmp_path, {"s/SKILL.md": _skill(body)}))
    assert [rule for rule, _ in found] == ["SKILL005"]


def test_same_package_is_reported_once_per_file(tmp_path: Path) -> None:
    body = "```bash\nnpx foo a\nnpx foo b\nnpx bar\n```\nThen `npx foo c`."
    assert _found(_tree(tmp_path, {"s/SKILL.md": _skill(body)})) == [
        ("SKILL005", 6),
        ("SKILL005", 8),
    ]


def test_markdown_outside_a_skill_is_not_read(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"README.md": "```\nnpx foo\n```\n", "s/SKILL.md": _skill("ok")})
    assert _found(root) == []


# ----------------------------------------------------------------- .mcp.json


def test_root_mcp_json_is_read_without_any_skill(tmp_path: Path) -> None:
    root = _tree(tmp_path, {".mcp.json": _mcp("npx", "-y", "@scope/server", "/data")})
    analyzer, issues = _analyzer(root)
    assert [(i.rule_id, i.line, i.severity.value) for i in issues] == [("SKILL005", 7, "MEDIUM")]
    assert "srv" in issues[0].message and "@scope/server" in issues[0].message
    assert analyzer.coverage == []
    assert analyzer.mcp_coverage == [{"path": str((root / ".mcp.json").resolve()), "read": True}]


@pytest.mark.parametrize(
    "text",
    [
        _mcp("npx", "-y", "server@1.2.3"),
        _mcp("uvx", "server==1.2.3"),
        _mcp("node", "server.js"),
        json.dumps({"mcpServers": {"r": {"url": "https://example.invalid/mcp"}}}),
        json.dumps({"mcpServers": {}}),
        json.dumps({"mcpServers": ["npx", "foo"]}),
        json.dumps(["npx", "foo"]),
        json.dumps({"mcpServers": {"r": {"command": 3, "args": "npx foo"}}}),
    ],
)
def test_pinned_remote_or_odd_mcp_configs_are_quiet(tmp_path: Path, text: str) -> None:
    analyzer, issues = _analyzer(_tree(tmp_path, {".mcp.json": text}))
    assert issues == [] and analyzer.not_analyzed == []


@pytest.mark.parametrize(
    "text",
    [
        _mcp("uvx", "server"),
        _mcp("cmd", "/c", "npx", "-y", "server"),
        _mcp("sh", "-c", "npx -y server"),
        _mcp("npx -y server"),
        _mcp("npx.cmd", "server"),
        # a plugin's .mcp.json may list the servers at the top level
        json.dumps({"srv": {"command": "npx", "args": ["server"]}}),
    ],
)
def test_mcp_command_shapes(text: str) -> None:
    ((server, unpinned, _line),) = unpinned_in_mcp(text)
    assert (server, unpinned.package) == ("srv", "server")


def test_mcp_line_belongs_to_the_right_server() -> None:
    text = json.dumps(
        {
            "mcpServers": {
                "a": {"command": "uvx", "args": ["tool==1.0"]},
                "b": {"command": "uvx", "args": ["tool"]},
            }
        },
        indent=1,
    )
    ((server, _, line),) = unpinned_in_mcp(text)
    assert server == "b"
    assert text.splitlines()[line - 1].strip() == '"tool"'


def test_mcp_json_respects_the_perimeter(tmp_path: Path) -> None:
    bad = _mcp("npx", "server")
    root = _tree(
        tmp_path,
        {
            "node_modules/x/.mcp.json": bad,
            "vendor/x/.mcp.json": bad,
            "mcp.json": bad,  # another name: not read
            "plugins/p/.mcp.json": bad,
            "s/SKILL.md": _skill("ok"),
            "s/.mcp.json": bad,
        },
    )
    issues = _analyzer(root, excludes=["vendor/"])[1]
    assert sorted(Path(i.file_path).parent.name for i in issues) == ["p", "s"]
    assert _analyzer(root, excludes=[".mcp.json"])[1] == []


def test_invalid_mcp_json_makes_the_review_incomplete(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"app.py": "X = 1\n", ".mcp.json": '{"mcpServers": '})
    result = _run(root, "--fail-on", "critical", *FLAG)
    meta = json.loads(result.stdout)["meta"]
    assert [e["reason"] for e in meta["not_analyzed"]] == ["mcp_config_invalid"]
    assert meta["skill_security"]["complete"] is False
    assert result.exit_code == 1
    text = _run(root, *FLAG, output="text").output
    assert "review INCOMPLETE" in text and "not valid JSON" in text


def test_deeply_nested_mcp_json_does_not_stop_the_other_rules(tmp_path: Path) -> None:
    root = _tree(tmp_path, {".mcp.json": "[" * 200_000, "s/SKILL.md": _skill("Run `npx foo`.")})
    analyzer, issues = _analyzer(root)
    assert [i.rule_id for i in issues] == ["SKILL005"]
    assert [e["reason"] for e in analyzer.not_analyzed] == ["mcp_config_invalid"]


def test_symlinked_or_large_mcp_json_is_not_followed(tmp_path: Path, monkeypatch) -> None:
    outside = _tree(tmp_path / "o", {"m.json": _mcp("npx", "server")})
    root = _tree(tmp_path / "r", {"s/SKILL.md": _skill("ok"), "p/.mcp.json": " " * 500 + "{}"})
    (root / ".mcp.json").symlink_to(outside / "m.json")
    (root / "s" / ".mcp.json").symlink_to(outside / "m.json")
    monkeypatch.setattr(skill_security, "MAX_FILE_BYTES", 200)
    analyzer, issues = _analyzer(root)
    assert issues == []
    rel = sorted(
        (Path(e["path"]).relative_to(root.resolve()).as_posix(), e["reason"])
        for e in analyzer.not_analyzed
    )
    assert rel == [  # each file once, also the one inside a skill
        (".mcp.json", "skill_symlink"),
        ("p/.mcp.json", "skill_file_too_large"),
        ("s/.mcp.json", "skill_symlink"),
    ]


def test_bundled_symlink_named_mcp_json_is_not_lost(tmp_path: Path) -> None:
    outside = _tree(tmp_path / "o", {"m.json": "{}"})
    root = _tree(tmp_path / "r", {"s/SKILL.md": _skill("ok"), "s/node_modules/x/a.js": "1;\n"})
    (root / "s/node_modules/x/.mcp.json").symlink_to(outside / "m.json")
    analyzer, _ = _analyzer(root)
    assert [e["reason"] for e in analyzer.not_analyzed] == ["skill_symlink"]


def test_mcp_json_with_a_bom_is_valid(tmp_path: Path) -> None:
    root = _tree(tmp_path, {".mcp.json": "\ufeff" + _mcp("npx", "server")})
    assert [rule for rule, _ in _found(root)] == ["SKILL005"]


# ----------------------------------------------------------------- hostile input


def test_nested_wrappers_do_not_stop_the_other_rules(tmp_path: Path) -> None:
    nested = "cmd /c " * 3000 + "npx foo"
    mcp = _mcp("cmd", *(["/c", "cmd"] * 3000), "/c", "npx", "foo")
    body = f"```\n{nested}\n```\nRun `npx bar`."
    root = _tree(tmp_path, {"s/SKILL.md": _skill(body), ".mcp.json": mcp})
    analyzer, issues = _analyzer(root)
    assert [i.rule_id for i in issues] == ["SKILL005"]
    assert "bar" in issues[0].message and analyzer.not_analyzed == []


@pytest.mark.parametrize(
    "body",
    [
        "do not `a` " * 60_000,
        "```\ngit clone -b " + "1.1.1-" * 100_000 + "! https://github.com/o/r\n```",
        "`" * 300_000,
        "> " * 150_000,
        "```\n" + "npx foo;" * 40_000 + "\n```",
    ],
    ids=["spans", "one-word", "backticks", "quotes", "commands"],
)
def test_long_lines_take_seconds_not_minutes(tmp_path: Path, body: str) -> None:
    start = time.perf_counter()
    _found(_tree(tmp_path, {"s/SKILL.md": _skill(body)}))
    assert time.perf_counter() - start < 10


def _config(servers: int, command: str = "npx", escaped: bool = False) -> str:
    entries = {f"srv{i}": {"command": command, "args": [f"pkg{i}"]} for i in range(servers)}
    text = json.dumps({"mcpServers": entries}, indent=1)
    return text.replace('"srv', '"\\u0073rv') if escaped else text


def _passes_over_the_file(check, text: str) -> int:
    """How many string methods ``check`` calls on a text about as long as the file.

    Each one can read the whole file, so a number that grows with the findings or the
    servers means quadratic time. Unlike a time limit, it is the same on any machine.
    """
    calls = []

    def count(_frame, event, function) -> None:
        owner = getattr(function, "__self__", None)
        if event == "c_call" and isinstance(owner, str) and len(owner) > len(text) // 2:
            calls.append(function.__name__)

    previous = sys.getprofile()
    sys.setprofile(count)
    try:
        check(Path("x"), text)
    finally:
        sys.setprofile(previous)
    return len(calls)


@pytest.mark.parametrize(
    "check, build",
    [
        (check_unpinned_mcp, _config),
        (check_unpinned_mcp, lambda n: _config(n, escaped=True)),
        (check_unpinned_mcp, lambda n: _config(n, command="node", escaped=True)),  # no finding
        (check_unpinned_mcp, lambda n: _mcp("pip", "install", *(f"pkg{i}" for i in range(n)))),
        (check_unpinned_skill, lambda n: "".join(f"`npx pkg{i}`\n" for i in range(n))),
    ],
    ids=["servers", "escaped-names", "no-findings", "one-server", "skill-md"],
)
def test_the_file_is_not_read_again_for_each_finding(check, build) -> None:
    assert _passes_over_the_file(check, build(200)) == _passes_over_the_file(check, build(50))


@pytest.mark.parametrize("escape", ["name", "package"])
def test_mcp_line_is_right_when_the_file_escapes_the_text(escape: str) -> None:
    text = _config(3)
    written = {"name": '"srv2"', "package": '"pkg2"'}[escape]
    text = text.replace(written, '"\\u00' + f"{ord(written[1]):02x}" + written[2:])
    lines = [line for _, _, line in unpinned_in_mcp(text)]
    assert [json.loads(text.splitlines()[n - 1]) for n in lines] == ["pkg0", "pkg1", "pkg2"]


def test_mcp_line_is_not_taken_from_the_end_of_another_string() -> None:
    entry = {"env": {"MOTTO": 'say "server'}, "command": "npx", "args": ["server"]}
    text = json.dumps({"mcpServers": {"srv": entry}}, indent=1)
    ((_, _, line),) = unpinned_in_mcp(text)
    assert text.splitlines()[line - 1].strip() == '"server"'


_PACKAGES = [f"p{i}" for i in range(50_000)]


@pytest.mark.parametrize(
    "name, body",
    [
        (".mcp.json", _config(18_000, escaped=True)),
        (".mcp.json", _mcp("pip", "install", *_PACKAGES)),
        (".mcp.json", _mcp("pip", "install", *_PACKAGES).replace("srv", "n" * 500_000)),
        ("s/SKILL.md", _skill("```\nnpx " + "\nnpx ".join(_PACKAGES[:25_000]) + "\n```")),
        ("s/SKILL.md", _skill("```\n" + "a\\\n" * 600_000 + "```")),
    ],
    ids=["escaped-names", "one-server", "long-name", "skill-md", "continuations"],
)
def test_many_findings_take_seconds_not_minutes(tmp_path: Path, name: str, body: str) -> None:
    root = _tree(tmp_path, {name: body})
    start = time.perf_counter()
    analyzer, _ = _analyzer(root)
    assert time.perf_counter() - start < 10
    assert analyzer.not_analyzed == []


def test_control_characters_do_not_reach_the_message(tmp_path: Path) -> None:
    text = json.dumps({"mcpServers": {"a\n::error::\x1b[31m\ud800": {"command": "npx foo"}}})
    ((issue),) = _analyzer(_tree(tmp_path, {".mcp.json": text}))[1]
    assert issue.message.isprintable()
    assert _run(tmp_path, *FLAG, output="text").exit_code == 0


# ----------------------------------------------------------------- CLI: gate, reports, network


def _both(root: Path) -> Path:
    return _tree(
        root,
        {
            "app.py": "X = 1\n",
            ".mcp.json": _mcp("npx", "-y", "server"),
            "s/SKILL.md": _skill("Run `uvx tool`."),
        },
    )


def test_off_by_default(tmp_path: Path) -> None:
    root = _both(tmp_path)
    data = json.loads(_run(root).stdout)
    assert "SKILL005" not in json.dumps(data)
    assert "skill_security" not in data.get("meta", {})
    assert _analyzer(root, enabled=False)[1] == []


def test_visible_by_default_severity_and_not_a_high_gate(tmp_path: Path) -> None:
    root = _both(tmp_path)
    result = _run(root, "--fail-on", "high", *FLAG)
    data = json.loads(result.stdout)
    rules = [i["rule_id"] for f in data["files"] for i in f["issues"]]
    assert rules.count("SKILL005") == 2 and result.exit_code == 0
    # the .mcp.json already analyzed as JSON is one entry, not two
    assert sum(f["file"].endswith(".mcp.json") for f in data["files"]) == 1
    assert _run(root, "--fail-on", "medium", *FLAG).exit_code == 1


def test_reports_say_what_was_read(tmp_path: Path) -> None:
    root = _both(tmp_path)
    meta = json.loads(_run(root, *FLAG).stdout)["meta"]["skill_security"]
    assert meta["complete"] is True
    assert [m["read"] for m in meta["mcp_configs"]] == [True]
    assert "1 skill, 1 files read, 1 .mcp.json read" in _run(root, *FLAG, output="text").output
    sarif = json.loads(_run(root, *FLAG, output="sarif").stdout)["runs"][0]
    assert "SKILL005" in {r["id"] for r in sarif["tool"]["driver"]["rules"]}


def test_no_network(tmp_path: Path, monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("SKILL005 must not open a socket")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    assert len(_analyzer(_both(tmp_path))[1]) == 2


# ----------------------------------------------------------------- this repository


def test_this_repository() -> None:
    root = Path(__file__).resolve().parents[1]
    mcp = (root / ".mcp.json").read_text(encoding="utf-8")
    assert unpinned_in_mcp(mcp) == []  # a remote server: nothing is installed
