"""Commands that install or run a package without a fixed version (SKILL005).

Text checks for ``npx``, ``uvx`` (and ``uv tool run``), ``pip install`` (and
``uv pip install``) and ``git clone``, in a shell command, in the commands of a
Markdown file, and in the servers of a ``.mcp.json``. Nothing is run, installed
or looked up: whether a name exists, or which version it resolves to, is unknown.

Fixed means an exact version (``pkg@1.2.3`` for npm, ``pkg==1.2.3`` for Python) or,
for a git source, a commit or a ``1.2.3``-like tag. A range, ``latest``, a branch or
no version at all is not fixed. Local paths, placeholders (``<pkg>``, ``$PKG``) and
versions kept in another file (``-r``, ``-c``) are not reported.
"""

from __future__ import annotations

import json
import re
import shlex
from bisect import bisect_left
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Tuple,
)


class Unpinned(NamedTuple):
    """A package or repository that a command takes without a fixed version."""

    tool: str
    package: str


class _Args(NamedTuple):
    """Arguments of one command: positionals, and options with their value ("" if none)."""

    words: List[str]
    options: List[Tuple[str, str]]

    def values(self, *names: str) -> List[str]:
        return [value for name, value in self.options if name in names]


# A longer command or argument is cut here: the text is untrusted, and the checks
# below are not linear in the length of one word.
_MAX_COMMAND = 4_000
_MAX_NESTING = 3  # ``bash -c "bash -c ..."``

# ------------------------------------------------------------------ versions

_NPM_EXACT = re.compile(r"[=v]?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?")
_PY_EXACT = re.compile(r"[^=<>!~;]+={2,3}\s*[\w.+!-]+\s*(?:;.*)?")
_UVX_EXACT = re.compile(r"[^@\s]+@\d[\w.+!-]*")
_GIT_REF = re.compile(r"[0-9a-f]{7,40}|(?:.*[-_/@])?v?\d+\.\d+\.\d+(?:[-+.]?[\w.+-]+)?")
_FILE_VERSION = re.compile(r"\d+\.\d+")
_GITHUB_SHORTHAND = re.compile(r"[\w.-]+/[\w.-]+(?:#.*)?")
_PLACEHOLDER = re.compile(
    r"^<|>$|[{}$`]|<[^<>=]*>|\.\.\.|\u2026|^\[|^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$"
)
_LOCAL = re.compile(r"^(?:\.|/|~|file:|[A-Za-z]:\\)")


def _names_nothing(spec: str) -> bool:
    """A local path or a placeholder: there is no published package to fix."""
    return not spec or bool(_LOCAL.search(spec) or _PLACEHOLDER.search(spec))


def _url_path(url: str) -> str:
    """The path of a URL, without the host, so ``git@host`` is not read as a ref."""
    return url.partition("://")[2].partition("/")[2]


def _npm_fixed(spec: str) -> bool:
    if "://" in spec or ":" in spec or _GITHUB_SHORTHAND.fullmatch(spec):
        if not spec.startswith("@"):
            return _GIT_REF.fullmatch(spec.partition("#")[2]) is not None
    name, _, version = spec.rpartition("@")
    return bool(name) and _NPM_EXACT.fullmatch(version) is not None


def _python_url_fixed(url: str) -> bool:
    if url.startswith("git+"):
        ref = _url_path(url).partition("#")[0].rpartition("@")
        return bool(ref[0]) and _GIT_REF.fullmatch(ref[2]) is not None
    return "#sha256=" in url or _FILE_VERSION.search(url.rpartition("/")[2]) is not None


def _pip_fixed(spec: str) -> bool:
    if "://" in spec:
        return _python_url_fixed(spec.rpartition(" @ ")[2].strip())
    if "/" in spec:  # a relative path (dist/pkg.whl)
        return True
    return _PY_EXACT.fullmatch(spec) is not None


def _uvx_fixed(spec: str) -> bool:
    return _pip_fixed(spec) or _UVX_EXACT.fullmatch(spec) is not None


def _floating(tool: str, specs: List[str], fixed: Callable[[str], bool]) -> List[Unpinned]:
    return [Unpinned(tool, s) for s in specs if not _names_nothing(s) and not fixed(s)]


# ------------------------------------------------------------------ the four commands

_NPX_VALUES = frozenset(
    "-p --package -c --call -w --workspace --registry --cache --userconfig --prefix".split()
)
_UVX_VALUES = frozenset(
    "--from --with --with-editable --with-requirements -p --python -i --index --index-url"
    " --default-index --extra-index-url -f --find-links --refresh-package -P --upgrade-package"
    " --exclude-newer --directory --project --env-file --cache-dir --config-file -c --constraints"
    " --overrides --index-strategy --resolution --prerelease --link-mode --color".split()
)
_PIP_VALUES = frozenset(
    "-r --requirement --requirements -c --constraint --constraints -e --editable -t --target"
    " -i --index-url --extra-index-url --index --default-index -f --find-links --platform"
    " --python-version --implementation --abi --root --prefix --src -b --build --cache-dir"
    " --log --proxy --retries --timeout --trusted-host --cert --client-cert --progress-bar"
    " --upgrade-strategy --no-binary --only-binary --report --config-settings --python -p"
    " --exclude-newer".split()
)
_CLONE_VALUES = frozenset(
    "-b --branch --revision --depth -o --origin -c --config --reference --reference-if-able"
    " --separate-git-dir -j --jobs --filter --template -u --upload-pack --shallow-since"
    " --shallow-exclude --bundle-uri --server-option".split()
)


def _option(token: str, rest: Iterator[str], with_value: FrozenSet[str]) -> Tuple[str, str]:
    name, equals, value = token.partition("=")
    if not equals and name in with_value:
        value = next(rest, "")
    return name, value


def _parse(tokens: List[str], with_value: FrozenSet[str], first_only: bool) -> _Args:
    """Split arguments; with ``first_only``, what follows the first positional is not ours."""
    args = _Args([], [])
    rest = iter(tokens)
    for token in rest:
        if token.startswith("-") and token != "-":
            args.options.append(_option(token, rest, with_value))
            continue
        args.words.append(token)
        if first_only:
            break
    return args


def _npx(tokens: List[str]) -> List[Unpinned]:
    args = _parse(tokens, _NPX_VALUES, first_only=True)
    if args.values("--no-install", "--no"):
        return []
    return _floating("npx", args.values("-p", "--package") or args.words, _npm_fixed)


def _uvx(tokens: List[str]) -> List[Unpinned]:
    args = _parse(tokens, _UVX_VALUES, first_only=True)
    extra = [s.strip() for value in args.values("--with") for s in value.split(",")]
    return _floating("uvx", (args.values("--from") or args.words) + extra, _uvx_fixed)


def _pip(tokens: List[str]) -> List[Unpinned]:
    args = _parse(tokens, _PIP_VALUES, first_only=False)
    if args.values("-c", "--constraint", "--constraints"):
        return []
    return _floating("pip install", args.words + args.values("-e", "--editable"), _pip_fixed)


def _git_clone(tokens: List[str]) -> List[Unpinned]:
    args = _parse(tokens, _CLONE_VALUES, first_only=False)
    if any(_GIT_REF.fullmatch(r) for r in args.values("-b", "--branch", "--revision")):
        return []
    return _floating("git clone", args.words[:1], lambda _url: False)


# Words that start each command, longest first where one contains another.
_COMMANDS: List[Tuple[Tuple[str, ...], Callable[[List[str]], List[Unpinned]]]] = [
    (("npx",), _npx),
    (("uvx",), _uvx),
    (("uv", "tool", "run"), _uvx),
    (("uv", "pip", "install"), _pip),
    (("pip", "install"), _pip),
    (("git", "clone"), _git_clone),
]


# ------------------------------------------------------------------ shell text

_OPERATOR = re.compile(r"[;&|()]+")
_REDIRECT = re.compile(r"\d*>>?(?!=).*|<<?", re.DOTALL)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=.*", re.DOTALL)
_COMMENT = re.compile(r"(?:^|(?<=\s))#.*$")
_PROGRAM = re.compile(r"(?:.*[/\\])?([^/\\]+?)(?:\.(?:exe|cmd))?", re.IGNORECASE)
_PIP = re.compile(r"pip[\d.]*")
_PREFIXES = frozenset({"$", "%", ">", "!", "sudo", "env", "exec", "time", "then", "do", "else"})
_SHELLS = frozenset({"sh", "bash", "zsh"})
_CHECKOUT = frozenset({"checkout", "switch", "reset"})


def _tokens(line: str) -> List[str]:
    line = _COMMENT.sub("", line).strip()[:_MAX_COMMAND]
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:  # an unbalanced quote
        return line.split()


def _simple_commands(tokens: List[str]) -> Iterator[List[str]]:
    """Commands between shell operators, each cut at its first redirection."""
    command: List[str] = []
    redirected = False
    for token in tokens + [";"]:
        if _OPERATOR.fullmatch(token):
            if command:
                yield command
            command, redirected = [], False
        elif redirected or _REDIRECT.fullmatch(token):
            redirected = True
        else:
            command.append(token)


def _program(token: str) -> str:
    match = _PROGRAM.fullmatch(token)
    return match.group(1).lower() if match else token


def _strip_prefixes(command: List[str]) -> List[str]:
    """Drop prompts, ``sudo`` and assignments before the program."""
    start = 0
    while start < len(command) and (
        command[start] in _PREFIXES or _ASSIGNMENT.fullmatch(command[start])
    ):
        start += 1
    return command[start:]


def _normalize(command: List[str]) -> List[str]:
    """The command with its program name bare and ``python -m pip`` written as ``pip``."""
    command = _strip_prefixes(command)
    if not command:
        return []
    words = [_program(command[0].lstrip("!%"))] + command[1:]
    if words[1:2] == ["-m"]:  # any interpreter: python3, <python>, "$PY"
        words = words[2:]
    if words and _PIP.fullmatch(words[0]):
        words[0] = "pip"
    return words


def _wrapped(words: List[str]) -> Optional[List[List[str]]]:
    """Commands inside ``bash -c "..."`` or ``cmd /c ...``, else None."""
    if words[0] == "cmd" and words[1:2] and words[1].lower() == "/c":
        return [words[2:]]
    if words[0] in _SHELLS and len(words) > 2 and re.fullmatch(r"-\w*c", words[1]):
        return list(_simple_commands(_tokens(words[2])))
    return None


def _match(command: List[str], depth: int = _MAX_NESTING) -> List[Unpinned]:
    words = _normalize(command)
    if not words:
        return []
    for start, check in _COMMANDS:
        if tuple(words[: len(start)]) == start:
            return check(words[len(start) :])
    inner = (_wrapped(words) if depth else None) or []
    return [found for part in inner for found in _match(part, depth - 1)]


def _fixes_checkout(command: List[str]) -> bool:
    """``git checkout <commit or version tag>``: fixes the clone before it."""
    words = _normalize(command)
    if words[:1] != ["git"] or not _CHECKOUT & set(words):
        return False
    return any(_GIT_REF.fullmatch(word) for word in words[2:])


def unpinned_in_command(line: str) -> List[Unpinned]:
    """Packages and repositories that a shell command line takes without a fixed version."""
    commands = list(_simple_commands(_tokens(line)))
    found = [item for command in commands for item in _match(command)]
    if any(_fixes_checkout(command) for command in commands):
        found = [item for item in found if item.tool != "git clone"]
    return found


# ------------------------------------------------------------------ Markdown

_FENCE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s*)*(`{3,}|~{3,})(.*)$")
_CODE_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_NEGATED = re.compile(
    r"\b(?:do\s+not|don['\u2019]t|never|avoid|instead\s+of|rather\s+than)\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE,
)


def _spans(number: int, line: str) -> Iterator[Tuple[int, str]]:
    for span in _CODE_SPAN.finditer(line):
        if not _NEGATED.search(line[max(0, span.start() - 80) : span.start()]):
            yield number, span.group(1)


def _closes(line: str, fence: str) -> bool:
    match = _FENCE.match(line)
    return match is not None and match.group(1).startswith(fence) and not match.group(2).strip()


def _join_lines(block: Iterator[Tuple[int, str]]) -> List[Tuple[int, str]]:
    """Lines of a code block, with backslash continuations joined to their first line."""
    joined: List[Tuple[int, List[str]]] = []
    open_line = False
    for number, line in block:
        text = line.rstrip()
        more = text.endswith("\\")
        text = text[:-1] if more else text
        if open_line:
            joined[-1][1].append(text)
        else:
            joined.append((number, [text]))
        open_line = more
    return [(number, " ".join(parts)) for number, parts in joined]


def _until_close(lines: Iterator[Tuple[int, str]], fence: str) -> Iterator[Tuple[int, str]]:
    for number, line in lines:
        if _closes(line, fence):
            return
        yield number, line


def _blocks(text: str) -> Iterator[List[Tuple[int, str]]]:
    """Commands of a Markdown text: one list per code block, and one per code span."""
    lines = iter(enumerate(text.splitlines(), start=1))
    for number, line in lines:
        opening = _FENCE.match(line)
        if opening:
            yield _join_lines(_until_close(lines, opening.group(1)))
        else:
            yield from ([span] for span in _spans(number, line))


def _block_findings(block: List[Tuple[int, str]]) -> Iterator[Tuple[int, List[Unpinned]]]:
    fixed_from = max(
        (n for n, line in block if any(map(_fixes_checkout, _simple_commands(_tokens(line))))),
        default=0,
    )
    for number, line in block:
        found = unpinned_in_command(line)
        yield number, [f for f in found if f.tool != "git clone" or number > fixed_from]


def unpinned_in_markdown(text: str) -> List[Tuple[int, List[Unpinned]]]:
    """(line, packages) per command in code blocks and code spans; each package once."""
    seen = set()
    result = []
    for block in _blocks(text):
        for number, found in _block_findings(block):
            new = [item for item in dict.fromkeys(found) if item not in seen]
            seen.update(new)
            if new:
                result.append((number, new))
    return result


# ------------------------------------------------------------------ .mcp.json


def _servers(data: Any) -> Dict[str, Dict[str, Any]]:
    """Server name -> entry, from ``mcpServers`` or from the top level (plugins)."""
    if not isinstance(data, dict):
        return {}
    servers = data.get("mcpServers", data)
    if not isinstance(servers, dict):
        return {}
    return {name: entry for name, entry in servers.items() if isinstance(entry, dict)}


def _server_command(entry: Dict[str, Any]) -> List[str]:
    command, args = entry.get("command"), entry.get("args")
    if not isinstance(command, str):
        return []
    words = command.split()
    head = words if words and _program(words[0]) in {"npx", "uvx", "uv"} else [command]
    words = head + [a for a in args if isinstance(a, str)] if isinstance(args, list) else head
    return [word[:_MAX_COMMAND] for word in words]


# A string, or a line break: JSON has none inside a string.
_JSON_TOKEN = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"|\n')

_Place = Tuple[int, int]  # offset in the text, line


def _places(text: str, wanted: AbstractSet[str]) -> Dict[str, List[_Place]]:
    """Where each wanted string is written in a valid JSON text, in order; one pass."""
    places: Dict[str, List[_Place]] = {}
    line = 1
    for token in _JSON_TOKEN.finditer(text):
        value = token.group(1)
        if value is None:
            line += 1
            continue
        if "\\" in value:
            value = json.loads(token.group(0))
        if value in wanted:
            places.setdefault(value, []).append((token.start(), line))
    return places


def _first_from(places: List[_Place], start: _Place) -> _Place:
    """The first place at or after ``start``, else ``start``."""
    index = bisect_left(places, start)
    return places[index] if index < len(places) else start


def unpinned_in_mcp(text: str) -> List[Tuple[str, Unpinned, int]]:
    """(server, package, line) for each server that starts an unpinned package.

    Raises ``ValueError`` or ``RecursionError`` when the text is not JSON that can be read.
    """
    text = text.lstrip("\ufeff")
    servers = _servers(json.loads(text))
    found = {name: _match(_server_command(entry)) for name, entry in servers.items()}
    packages = {item.package for items in found.values() for item in items}
    if not packages:
        return []
    places = _places(text, packages | found.keys())
    result = []
    position = (0, 1)
    for name, items in found.items():
        position = _first_from(places.get(name, []), position)
        for item in items:
            _, line = _first_from(places.get(item.package, []), position)
            result.append((name, item, line))
    return result


__all__ = ["Unpinned", "unpinned_in_command", "unpinned_in_markdown", "unpinned_in_mcp"]
