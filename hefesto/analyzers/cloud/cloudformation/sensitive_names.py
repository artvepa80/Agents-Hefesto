"""Which CloudFormation names and values can hold a secret (CFN_S001).

The shared key-name heuristic (``SecretDetector.is_suspicious_key``) matches a
substring such as ``token``, ``secret`` or ``apikey``. On CloudFormation
templates that also matches names that only point to, name or configure a
secret: ``ApiKeySourceType: HEADER``, ``ServiceToken`` (the custom resource
provider's ARN), ``HttpTokens: required`` (IMDSv2), ``SecretArn``,
``SecretName``, ``TokenTtlMinutes``. These helpers keep the heuristic and drop
those shapes; values that match a critical secret pattern (an AWS access key,
a private key, ...) are still reported whatever the key.
"""

import json
import re
from typing import Any, List

from ..detectors import SecretDetector

# A last word that makes the name point to, name or configure a secret.
_REFERENCE_WORDS = frozenset(
    {
        "name",
        "names",
        "arn",
        "arns",
        "id",
        "ids",
        "type",
        "types",
        "template",
        "expression",
        "port",
        "ttl",
        "seconds",
        "minutes",
        "hours",
        "days",
    }
)

# CloudFormation properties whose name contains "token" but never hold one.
_NON_SECRET_PROPERTIES = frozenset(
    {
        "ServiceToken",  # custom resource provider: a Lambda function or SNS topic ARN
        "HttpTokens",  # EC2 instance metadata: "required" (IMDSv2) or "optional"
    }
)

_TIME_UNITS = frozenset({"seconds", "minutes", "hours", "days"})

# A marker that someone is meant to replace: <PASSWORD_UPDATE_ME>, <>,
# "Bearer <<Enter your key>>", "ENTER YOUR TOKEN HERE", CHANGE_ME.
_PLACEHOLDER_SPAN = re.compile(r"<[^<>]*>")
_PLACEHOLDER_PHRASE = re.compile(
    r"\benter\s+your\b|\byour[\s_-]*(?:password|passwd|secret|token|api[\s_-]*key|key)\b",
    re.IGNORECASE,
)
_PLACEHOLDER_WORDS = frozenset(
    {"changeme", "updateme", "replaceme", "placeholder", "fixme", "todo", "redacted"}
)

_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")

# A trailing number does not change what a name is: SecretName2, SecretArn_1.
_TRAILING_NUMBER = re.compile(r"[^A-Za-z0-9]*[0-9]+$")


def name_words(name: str) -> List[str]:
    """Lower-case words of a name: ``MQSecretARN`` -> ``["mq", "secret", "arn"]``."""
    words: List[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", name):
        words.extend(word.lower() for word in _WORD.findall(part))
    return words


def is_secret_name(name: Any) -> bool:
    """True when a property or parameter name says that its value is a secret."""
    if not isinstance(name, str) or not SecretDetector.is_suspicious_key(name):
        return False
    # A ":" marks an IAM condition key (aws:SourceArn, token.actions.githubusercontent.com:aud).
    if name in _NON_SECRET_PROPERTIES or ":" in name:
        return False
    return not _names_a_reference(name_words(_TRAILING_NUMBER.sub("", name)))


def _names_a_reference(words: List[str]) -> bool:
    """True when the words name, point to or configure a secret instead of holding one."""
    return (
        not words
        or words[-1] in _REFERENCE_WORDS
        # SecretsManager...: the ARN, name or KMS key of a Secrets Manager secret.
        or words[:2] == ["secrets", "manager"]
        or words[-2:] == ["kms", "key"]
    )


def is_reference_value(value: str) -> bool:
    """True for a value that cannot be a secret: an ARN, a boolean, a time unit or a JSONPath."""
    text = value.strip()
    lowered = text.lower()
    return (
        lowered.startswith("arn:")
        or lowered in ("true", "false")
        or lowered in _TIME_UNITS
        or text == "$"
        or text.startswith(("$.", "$$."))
    )


def is_secret_default(name: Any, default: str) -> bool:
    """A parameter Default that is a hardcoded secret."""
    return is_secret_name(name) and not is_reference_value(default)


def is_hardcoded_secret(key: Any, value: str) -> bool:
    """A resource property whose literal string value is a secret."""
    if not is_secret_name(key):
        return _template_holds_secret(key, value)
    return _is_literal(value)


def _template_holds_secret(key: Any, value: str) -> bool:
    """A JSON template (``SecretStringTemplate``) with a literal secret written inside.

    The template's name is not a secret name, but ``{"password": "hunter2"}``
    in its value is still a hardcoded secret.
    """
    if not isinstance(key, str) or not SecretDetector.is_suspicious_key(key):
        return False
    words = name_words(key)
    if not words or words[-1] != "template":
        return False
    try:
        data = json.loads(value)
    except (ValueError, RecursionError):
        return False
    if not isinstance(data, dict):
        return False
    return any(
        isinstance(inner, str) and is_secret_name(name) and _is_literal(inner)
        for name, inner in data.items()
    )


def _is_literal(value: str) -> bool:
    """A value written in the template, not a reference, a parameter or a setting."""
    return SecretDetector.is_hardcoded_value(value) and not is_reference_value(value)


def is_placeholder(value: str) -> bool:
    """True for a marker to replace (``<PASSWORD_UPDATE_ME>``, ``CHANGE_ME``), not a credential.

    Only exact markers count: ``ChangeMe123!`` is a real (weak) password.
    """
    text = value.strip()
    if _PLACEHOLDER_SPAN.search(text) or _PLACEHOLDER_PHRASE.search(text):
        return True
    compact = re.sub(r"[^a-z0-9]", "", text.lower())
    return compact in _PLACEHOLDER_WORDS or re.fullmatch(r"x{3,}", compact) is not None
