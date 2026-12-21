"""Parse a YAML or JSON document once and reuse it.

``yaml.safe_load`` always uses the pure-Python ``SafeLoader``, even when
libyaml is installed. ``CSafeLoader`` is that library's safe loader: it does
not construct arbitrary objects. ``Loader``, ``FullLoader`` and
``unsafe_load`` are never used here.

A file is parsed once inside :func:`parse_scope`. Format detection and the
analyzer share that result. A parser error from the depth scan is loaded
only with the pure-Python loader. A C loader exception after that scan
accepted the document is parsed again with it. That loader is the source
of the mark and the message, because the two loaders word the same failure
differently and can point at different marks.

libyaml's ``CSafeLoader`` segfaults between 20,000 and 30,000 levels,
including flow documents whose brackets are not consecutive. It also
accepts depths the pure-Python loader rejects. ``SafeLoader`` raises
``RecursionError`` from depth 486-489, because the default recursion limit
is 1000 and each level uses about two frames. Nesting deeper than
:data:`C_LOADER_MAX_DEPTH` is parsed with the pure-Python loader. Depth is
always measured with ``yaml.parse`` (iterative events). A count of ``[``
and ``{`` plus the longest line is not enough: block YAML can nest two
collections in one indent column.

A tab, a line that starts with ``%``, a U+FEFF byte-order mark, a
block-scalar header glued to ``#`` (``[|>][0-9+-]*#``, yaml-test-suite
X4QW ``block: ># comment``), or an empty ``?`` key in a flow collection
(``[?]]``, ``[ ?, , b]``) is also parsed with the pure-Python loader.
Libyaml skips U+FEFF at the start of any line and drops an empty flow
``?`` key together with the next comma or bracket; ``SafeLoader``
rejects both. A file that contains ``?`` or ``!`` and also ``[`` or
``{`` uses ``SafeLoader`` as well. That keeps the syntax finding
identical to 4.20.1 for JR7V, WZ62, and invalid documents libyaml
accepts. Aligning those findings with the yaml-test-suite is planned
for 4.21.0. Any exception from a loader becomes that pure-Python error,
which is what 4.20.1 reported while still returning the file's other
findings.

A local tag (one leading ``!``: ``!Ref``, ``!reference``, ``!vault``) is
resolved by the application that reads the file, so it is not an error
here. When the text contains ``!``, the chosen loader is replaced by a
subclass that builds such a node as its plain value, and a CloudFormation
short form as the long form a JSON template uses (``!Ref X`` is
``{"Ref": "X"}``). Standard tags (``!!python/object``) and global tags still
raise. The stock ``SafeLoader`` and ``CSafeLoader`` are not modified.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, List, Optional, cast

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - PyYAML is a required dependency
    yaml = None  # type: ignore


_CACHE: ContextVar[Optional[dict]] = ContextVar("hefesto_config_parse_cache", default=None)

# Deeper than this uses SafeLoader. SafeLoader rejects from depth 486-489
# (recursion limit 1000, about 2 frames per level) on every supported
# Python. 256 is below that. It is not taken from the C loader's crash
# (20,000 to 30,000).
C_LOADER_MAX_DEPTH = 256

_COLLECTION_START = frozenset({"SequenceStartEvent", "MappingStartEvent"})
_COLLECTION_END = frozenset({"SequenceEndEvent", "MappingEndEvent"})

# ``>#``, ``|+2#``, ``|-#``: a block scalar indicator, optional chomp or
# indent digits, then ``#`` with no space. X4QW is ``block: ># comment``.
_BLOCK_SCALAR_HASH = re.compile(r"[|>][0-9+-]*#")

# An empty ``?`` key eats the next comma or bracket: ``[?]]``, ``[ ?, , b]``.
# A ``?`` inside a value (``a?``, ``/?a=1``) does not match.
_EMPTY_FLOW_KEY = re.compile(r"(?:^|[\s\[{,])\?\s*[,\]}]")


def yaml_installed() -> bool:
    """True when PyYAML imported."""
    return yaml is not None


# CloudFormation short-form intrinsics and the long form JSON templates use.
# https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/intrinsic-function-reference.html
_CFN_SHORT_FORMS = {
    "Ref": "Ref",
    "Condition": "Condition",
    "And": "Fn::And",
    "Base64": "Fn::Base64",
    "Cidr": "Fn::Cidr",
    "Equals": "Fn::Equals",
    "FindInMap": "Fn::FindInMap",
    "GetAtt": "Fn::GetAtt",
    "GetAZs": "Fn::GetAZs",
    "If": "Fn::If",
    "ImportValue": "Fn::ImportValue",
    "Join": "Fn::Join",
    "Length": "Fn::Length",
    "Not": "Fn::Not",
    "Or": "Fn::Or",
    "Select": "Fn::Select",
    "Split": "Fn::Split",
    "Sub": "Fn::Sub",
    "ToJsonString": "Fn::ToJsonString",
    "Transform": "Fn::Transform",
}


class LocalTagScalar(str):
    """A scalar under a local tag that is not a CloudFormation short form.

    ``!vault``, ``!secret``, ``!env``: the application that reads the file
    resolves the value (decrypts it, looks it up), so it is not a literal.
    It compares and prints as the plain string; secret checks use the type
    to tell it from a value written in the file.
    """

    __slots__ = ()


def _construct_local_tag(loader: Any, suffix: str, node: Any) -> Any:
    """Value of a node with a local tag (``!Ref``, ``!reference``, ``!vault``).

    A local tag is resolved by the application that reads the file, so the
    node keeps its plain value. A CloudFormation short form becomes the long
    form a JSON template uses (``!Ref X`` is ``{"Ref": "X"}``), which is what
    the CloudFormation checks read. ``!GetAtt A.B`` splits at the first dot,
    as CloudFormation does.
    """
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    key = _CFN_SHORT_FORMS.get(suffix)
    if key is None:
        return LocalTagScalar(value) if isinstance(value, str) else value
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {key: value}


def _local_tag_loaders() -> dict:
    """Subclasses of the safe loaders that accept local tags.

    Only tags that start with a single ``!`` are accepted. Standard tags
    (``!!python/object``) and global tags still raise, and the stock
    ``SafeLoader`` / ``CSafeLoader`` are not changed, so ``yaml.safe_load``
    elsewhere in the process keeps rejecting local tags.
    """
    if yaml is None:
        return {}
    loaders = {}
    bases = [yaml.SafeLoader]
    c_loader = getattr(yaml, "CSafeLoader", None)
    if c_loader is not None:
        bases.append(c_loader)
    for base in bases:
        tagged: Any = type("LocalTags" + base.__name__, (base,), {})
        tagged.add_multi_constructor("!", _construct_local_tag)
        loaders[base] = tagged
    return loaders


_LOCAL_TAG_LOADERS = _local_tag_loaders()


def _with_local_tags(loader: type, content: str) -> type:
    """``loader``, or its local-tag subclass when ``content`` can hold a tag.

    A local tag always contains ``!``, so a document without one parses
    with the stock loader exactly as before.
    """
    if "!" not in content:
        return loader
    return cast(type, _LOCAL_TAG_LOADERS.get(loader, loader))


def loader_class() -> type:
    """``CSafeLoader`` when libyaml is installed, otherwise ``SafeLoader``.

    ``HEFESTO_YAML_LOADER=safe`` forces ``SafeLoader``. Tests use it so a
    subprocess can compare the default loader with the pure-Python one
    from the same call stack.
    """
    if yaml is None:
        raise RuntimeError("PyYAML is not installed")
    if os.environ.get("HEFESTO_YAML_LOADER") == "safe":
        return yaml.SafeLoader
    c_loader = getattr(yaml, "CSafeLoader", None)
    if c_loader is not None:
        return cast(type, c_loader)
    return yaml.SafeLoader


def yaml_nesting_exceeds(content: str, limit: int = C_LOADER_MAX_DEPTH) -> bool:
    """True when collection nesting is deeper than ``limit``.

    Every document is measured with :func:`yaml.parse`. The events are
    iterative and do not build the objects that crash libyaml. A count of
    brackets plus the longest line is not used: ``a:`` and ``-`` can share
    one indent column, so that sum understates the depth by about half.
    """
    if yaml is None:
        return False
    return _event_depth_exceeds(content, limit)


def _event_loader() -> type:
    """``CSafeLoader`` for the event scan. Its parser does not recurse in Python."""
    c_loader = getattr(yaml, "CSafeLoader", None)
    if c_loader is not None:
        return cast(type, c_loader)
    return yaml.SafeLoader


def _event_depth_exceeds(content: str, limit: int) -> bool:
    """True when ``yaml.parse`` sees more than ``limit`` open collections.

    A parser error, or ``RecursionError`` from the pure-Python parser, is
    treated as too deep: the C loader is not given a document this bound
    could not clear.
    """
    try:
        events = yaml.parse(content, Loader=_event_loader())
    except RecursionError:
        return True
    except yaml.YAMLError:
        return True
    depth = 0
    try:
        for event in events:
            kind = type(event).__name__
            if kind in _COLLECTION_START:
                depth += 1
                if depth > limit:
                    return True
            elif kind in _COLLECTION_END and depth:
                depth -= 1
    except RecursionError:
        return True
    except yaml.YAMLError:
        return True
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()
    return False


def _question_or_tag_in_flow(content: str) -> bool:
    """True when ``?`` or ``!`` shares the file with ``[`` or ``{``.

    4.20.1 parsed every file with ``SafeLoader``. This route keeps that
    syntax finding, including documents libyaml accepts. The characters
    do not have to be the same token.
    """
    if "?" not in content and "!" not in content:
        return False
    return "[" in content or "{" in content


def _libyaml_markers(content: str) -> bool:
    """True when this text carries a known libyaml / SafeLoader split.

    A tab, U+FEFF anywhere (libyaml skips it at the start of every line,
    and a leading mark hides a ``%`` directive), a line starting with
    ``%``, :data:`_BLOCK_SCALAR_HASH`, :data:`_EMPTY_FLOW_KEY`, or
    :func:`_question_or_tag_in_flow`.
    """
    if "\t" in content or "\ufeff" in content:
        return True
    for line in content.splitlines():
        if line.startswith("%"):
            return True
    if _BLOCK_SCALAR_HASH.search(content) is not None:
        return True
    return _EMPTY_FLOW_KEY.search(content) is not None or _question_or_tag_in_flow(content)


def _loader_for(content: str) -> type:
    loader = loader_class()
    if yaml is None or loader is yaml.SafeLoader:
        return loader
    if _libyaml_markers(content) or yaml_nesting_exceeds(content):
        return yaml.SafeLoader
    return loader


@contextmanager
def parse_scope() -> Iterator[None]:
    """Reuse a parse of the same string object for the rest of this block.

    An outer scope is left in place, so a nested call does not drop results
    the caller still needs.
    """
    if _CACHE.get() is not None:
        yield
        return
    token = _CACHE.set({})
    try:
        yield
    finally:
        _CACHE.reset(token)


def _cached(kind: str, content: str) -> Any:
    cache = _CACHE.get()
    if not cache:
        return None
    hit = cache.get((kind, id(content)))
    if hit is None or hit[0] is not content:
        return None
    return hit[1]


def _store(kind: str, content: str, value: Any) -> None:
    cache = _CACHE.get()
    if cache is not None:
        cache[(kind, id(content))] = (content, value)


@dataclass
class YamlStream:
    """Documents from one YAML stream.

    ``raw`` is every document, including ``None`` for an empty document.
    ``raw is None`` means the stream did not parse. ``error`` is that failure.
    """

    raw: Optional[List[Any]]
    error: Optional[BaseException]

    @property
    def documents(self) -> Optional[List[Any]]:
        """Non-empty documents, or ``None`` when the stream did not parse."""
        if self.raw is None:
            return None
        return [doc for doc in self.raw if doc is not None]

    @property
    def is_single(self) -> bool:
        """True when ``yaml.safe_load`` would return instead of raising."""
        return self.error is None and self.raw is not None and len(self.raw) <= 1

    @property
    def single_document(self) -> Any:
        """The value ``yaml.safe_load`` would return for a single document."""
        if not self.is_single or not self.raw:
            return None
        return self.raw[0]


def yaml_error_line(exc: BaseException) -> int:
    """1-based line from a loader mark, or 1 when the error has no mark."""
    mark = getattr(exc, "problem_mark", None)
    line = getattr(mark, "line", None) if mark is not None else None
    if isinstance(line, int) and line >= 0:
        return line + 1
    return 1


def load_yaml(content: str) -> YamlStream:
    """Parse every document in ``content`` with the safe loader.

    The same string object is parsed once inside :func:`parse_scope`.
    """
    if yaml is None:
        return YamlStream(raw=None, error=None)
    cached = _cached("yaml", content)
    if isinstance(cached, YamlStream):
        return cached
    loaded = _load_yaml(content)
    _store("yaml", content, loaded)
    return loaded


def _load_yaml(content: str) -> YamlStream:
    loader = _loader_for(content)
    try:
        raw = list(yaml.load_all(content, Loader=_with_local_tags(loader, content)))
    except Exception as exc:
        # 4.20.1 caught every loader exception, recorded a syntax finding,
        # and still ran the other checks. ValueError from a timestamp is
        # one of those: it is not a yaml.YAMLError.
        return _yaml_failure(content, loader, exc)
    return YamlStream(raw=raw, error=None)


def _yaml_failure(content: str, loader: type, exc: BaseException) -> YamlStream:
    """Keep the pure-Python loader's mark and message when the C loader failed.

    A successful pure-Python parse wins, so a document only the C loader
    rejects is still analyzed the way ``SafeLoader`` analyzes it.
    """
    if yaml is None or loader is yaml.SafeLoader:
        return YamlStream(raw=None, error=exc)
    try:
        raw = list(yaml.load_all(content, Loader=_with_local_tags(yaml.SafeLoader, content)))
    except Exception as pure:
        return YamlStream(raw=None, error=pure)
    return YamlStream(raw=raw, error=None)


@dataclass
class JsonDocument:
    """A JSON value, or the error ``json.loads`` raised."""

    value: Any = None
    error: Optional[BaseException] = None


def load_json(content: str) -> JsonDocument:
    """Parse ``content`` once inside :func:`parse_scope`."""
    cached = _cached("json", content)
    if isinstance(cached, JsonDocument):
        return cached
    try:
        value = json.loads(content)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        document = JsonDocument(error=exc)
    else:
        document = JsonDocument(value=value)
    _store("json", content, document)
    return document
