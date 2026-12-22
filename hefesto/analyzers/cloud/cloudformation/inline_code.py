"""Hardcoded secrets in Lambda inline code (``Code.ZipFile``, SAM ``InlineCode``).

``AWS::Lambda::Function`` takes Node.js or Python source inline in
``Code.ZipFile``, and ``AWS::Serverless::Function`` in ``InlineCode``. The
property checks see only the property name (``ZipFile``), so a password
assigned inside the code is invisible to them. These helpers read the code
with the YAML analyzer's high-precision assignment patterns: a password
literal of 8+ characters, an API or secret key of 16+, an
``aws_secret_access_key``. The looser ``token =`` / ``secret =`` patterns are
not used: on public templates they matched messages such as
``token = 'No token found.'``.
"""

import re
from typing import Any, Iterator, Optional, Tuple

from hefesto.analyzers.devops.yaml_analyzer import YamlAnalyzer

from .sensitive_names import is_placeholder

INLINE_CODE_KEYS = frozenset({"ZipFile", "InlineCode"})

_PATTERNS = [(re.compile(p, re.IGNORECASE), name) for p, name in YamlAnalyzer.SECRET_PATTERNS_HIGH]
_QUOTED = re.compile(r"['\"]([^'\"]*)['\"]")


def inline_code_text(value: Any) -> Optional[str]:
    """The source text of a ``ZipFile`` / ``InlineCode`` value, or None.

    Accepts a string, ``Fn::Sub`` (string or ``[string, variables]``) and
    ``Fn::Join`` with a separator and a list; non-string parts of a join
    (a ``Ref``, a nested function) are left out.
    """
    if isinstance(value, str):
        return value
    if not isinstance(value, dict) or len(value) != 1:
        return None
    if "Fn::Sub" in value:
        return _sub_text(value["Fn::Sub"])
    return _join_text(value.get("Fn::Join"))


def _sub_text(sub: Any) -> Optional[str]:
    if isinstance(sub, list) and sub:
        sub = sub[0]
    return sub if isinstance(sub, str) else None


def _join_text(join: Any) -> Optional[str]:
    if not (isinstance(join, list) and len(join) == 2 and isinstance(join[1], list)):
        return None
    separator = join[0] if isinstance(join[0], str) else ""
    return separator.join(part for part in join[1] if isinstance(part, str))


def inline_code_secrets(code: str) -> Iterator[Tuple[int, str]]:
    """``(line, kind)`` for each line that assigns a hardcoded secret literal."""
    for line_no, line in enumerate(code.splitlines(), start=1):
        for pattern, kind in _PATTERNS:
            match = pattern.search(line)
            if match and _is_literal(match.group(0)):
                yield line_no, kind
                break


def _is_literal(assignment: str) -> bool:
    quoted = _QUOTED.search(assignment)
    if quoted is None:
        return False
    value = quoted.group(1)
    return "${" not in value and "{{" not in value and not is_placeholder(value)
