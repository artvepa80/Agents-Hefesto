import os
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from hefesto.core.config_parse import load_yaml, yaml_installed

from ..detectors import SecretDetector
from ..finding_schema import CloudFinding, CloudLocation
from ..visit import first_visit


class HelmAnalyzer:
    def __init__(self):
        self.name = "HelmAnalyzer"  # type: ignore
        self.description = "Analyzes Helm charts for secrets and best practices."

    def analyze(self, file_content: str, file_path: str) -> List[CloudFinding]:
        findings: List[Any] = []
        filename = os.path.basename(file_path)

        # Target values.yaml and variants (yml/yaml)
        if not (
            filename == "values.yaml"
            or filename == "values.yml"
            or (
                filename.startswith("values-")
                and (filename.endswith(".yaml") or filename.endswith(".yml"))
            )
        ):
            return []

        if not yaml_installed():
            return []
        stream = load_yaml(file_content)
        if stream.error is not None or not stream.is_single:
            return []
        values = stream.single_document

        if not isinstance(values, dict):
            return []

        self._scan_recursive(values, file_path, findings)
        self._check_insecure_defaults(values, file_path, findings)
        return findings

    def _scan_recursive(
        self,
        data: Any,
        file_path: str,
        findings: List[CloudFinding],
        prefix: str = "",
        seen: Optional[Set[int]] = None,
    ):
        # A YAML alias is the same object as its anchor: walk each mapping and
        # list once, or an alias bomb in values.yaml expands exponentially.
        if seen is None:
            seen = set()
        if not first_visit(data, seen):
            return
        if isinstance(data, dict):
            for key, value in data.items():
                current_path = f"{prefix}.{key}" if prefix else key
                # Check Key + Value (HIGH) vs Value Pattern (CRITICAL)
                if isinstance(value, str):
                    self._check_value(key, value, current_path, file_path, findings)
                else:
                    self._scan_recursive(value, file_path, findings, current_path, seen)

        elif isinstance(data, list):
            for i, item in enumerate(data):
                current_path = f"{prefix}[{i}]"
                self._scan_recursive(item, file_path, findings, current_path, seen)

    def _check_value(
        self, key: str, value: str, path_str: str, file_path: str, findings: List[CloudFinding]
    ):
        # Strategy: CRITICAL overrides HIGH
        # If value matches critical pattern -> CRITICAL finding only.
        # Else if key is suspicious -> HIGH finding.

        critical_matches = SecretDetector.check_value(value)
        if critical_matches:
            for match in critical_matches:
                findings.append(
                    CloudFinding(
                        format="helm",
                        rule_id="HELM_S001",
                        severity="CRITICAL",
                        evidence=f"Critical secret pattern found in '{path_str}': {match}",
                        location=CloudLocation(path=file_path),
                        confidence="HIGH",
                        remediation="Revoke and rotate secret immediately.",
                    )
                )
            # Stop here to avoid double finding for the same value
            return

        if SecretDetector.is_suspicious_key(key):
            if SecretDetector.is_hardcoded_value(value) and len(value) > 0:
                findings.append(
                    CloudFinding(
                        format="helm",
                        rule_id="HELM_S001",
                        severity="HIGH",
                        evidence=f"Possible hardcoded secret in '{path_str}' (key: {key}).",
                        location=CloudLocation(path=file_path),
                        confidence="MEDIUM",
                        remediation=(
                            "Use secrets management (e.g. external-secrets) or value references."
                        ),
                    )
                )

    def _check_insecure_defaults(
        self,
        data: Any,
        file_path: str,
        findings: List[CloudFinding],
        current_path: str = "",
        seen: Optional[Set[int]] = None,
    ):
        # Same rule as _scan_recursive: each mapping and list once, so an alias
        # is not walked again under every path that refers to it.
        if seen is None:
            seen = set()
        if not first_visit(data, seen):
            return
        if isinstance(data, dict):
            findings.extend(_insecure_defaults_here(data, file_path, current_path))
        for path, value in _children(data, current_path):
            self._check_insecure_defaults(value, file_path, findings, path, seen)


def _children(data: Any, current_path: str) -> List[Tuple[str, Any]]:
    """(path, value) of each item of a mapping or list; nothing for a scalar."""
    if isinstance(data, dict):
        return [(f"{current_path}.{key}", value) for key, value in data.items()]
    if isinstance(data, list):
        return [(f"{current_path}[{i}]", item) for i, item in enumerate(data)]
    return []


# Keys that are insecure when set to true: (key, severity, confidence, remediation).
# Order is the order of the findings for one mapping.
_INSECURE_WHEN_TRUE = (
    ("hostPID", "HIGH", "HIGH", "Set hostPID to false."),
    ("hostIPC", "HIGH", "HIGH", "Set hostIPC to false."),
    ("hostNetwork", "HIGH", "HIGH", "Set hostNetwork to false."),
    ("privileged", "CRITICAL", "HIGH", "Remove privileged flag."),
    ("allowPrivilegeEscalation", "MEDIUM", "MEDIUM", "Set allowPrivilegeEscalation to false."),
)


def _insecure_default(
    file_path: str, severity: str, confidence: str, evidence: str, remediation: str
) -> CloudFinding:
    return CloudFinding(
        format="helm",
        rule_id="HELM_I001",
        severity=severity,
        evidence=evidence,
        location=CloudLocation(path=file_path),
        confidence=confidence,
        remediation=remediation,
    )


def _insecure_defaults_here(
    data: Dict[Any, Any], file_path: str, current_path: str
) -> Iterator[CloudFinding]:
    """HELM_I001 findings for the keys of one mapping, not its children."""
    for key, severity, confidence, remediation in _INSECURE_WHEN_TRUE:
        # Only a YAML boolean counts: the string "true" is not reported.
        if data.get(key) is True:
            evidence = f"{key}: true found at '{current_path}.{key}'"
            yield _insecure_default(file_path, severity, confidence, evidence, remediation)

    run_as_user = data.get("runAsUser")
    if isinstance(run_as_user, int) and run_as_user == 0:
        evidence = f"runAsUser: 0 (root) found at '{current_path}.runAsUser'"
        yield _insecure_default(file_path, "HIGH", "HIGH", evidence, "Run as non-root user.")

    if data.get("type") == "LoadBalancer":
        yield from _public_load_balancer_ranges(data, file_path)


def _public_load_balancer_ranges(service: Dict[Any, Any], file_path: str) -> Iterator[CloudFinding]:
    from ..detectors_insecure_defaults import InsecureDefaultsDetector

    for cidr in service.get("loadBalancerSourceRanges") or []:
        if InsecureDefaultsDetector.is_public_cidr(cidr):
            yield _insecure_default(
                file_path,
                "HIGH",
                "HIGH",
                f"LoadBalancer allows public access: {cidr}",
                "Restrict loadBalancerSourceRanges.",
            )


ANALYZERS = [HelmAnalyzer()]
