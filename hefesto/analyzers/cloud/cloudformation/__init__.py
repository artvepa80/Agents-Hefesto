from typing import Any, Dict, List, Optional, Set

from hefesto.core.config_parse import load_json, load_yaml, yaml_installed

from ..detectors import SecretDetector
from ..finding_schema import CloudFinding, CloudLocation
from ..visit import first_visit
from .inline_code import INLINE_CODE_KEYS, inline_code_secrets, inline_code_text
from .sensitive_names import (
    is_hardcoded_secret,
    is_placeholder,
    is_secret_default,
    is_secret_name,
)


class CloudFormationAnalyzer:
    def __init__(self):
        self.name = "CloudFormationAnalyzer"  # type: ignore
        self.description = "Analyzes CloudFormation templates for secrets and misconfigurations."

    def analyze(self, file_content: str, file_path: str) -> List[CloudFinding]:
        findings = []
        # Parsed once and shared with format detection.
        if file_path.endswith(".json"):
            loaded = load_json(file_content)
            if loaded.error is not None:
                return []
            template = loaded.value
        elif yaml_installed():
            stream = load_yaml(file_content)
            if stream.error is not None or not stream.is_single:
                return []
            template = stream.single_document
        else:
            return []

        if not isinstance(template, dict):
            return []

        findings.extend(self._check_secrets(template, file_path))
        findings.extend(self._check_insecure_defaults(template, file_path))
        return findings

    def _check_secrets(self, template: Dict[str, Any], file_path: str) -> List[CloudFinding]:
        findings = []

        # 1. Check Parameters
        parameters = template.get("Parameters", {})
        if isinstance(parameters, dict):
            for param_name, config in parameters.items():
                if not isinstance(config, dict):
                    continue

                # Check for sensitive defaults
                default_val = config.get("Default")
                if default_val and isinstance(default_val, str):
                    if is_secret_default(param_name, default_val) and is_placeholder(default_val):
                        findings.append(
                            CloudFinding(
                                format="cloudformation",
                                rule_id="CFN_S001",
                                severity="MEDIUM",
                                evidence=(
                                    f"Parameter '{param_name}' has a placeholder default value."
                                ),
                                location=CloudLocation(path=file_path),
                                confidence="HIGH",
                                remediation="Replace the placeholder or remove the default value.",
                            )
                        )
                    elif is_secret_default(param_name, default_val):
                        findings.append(
                            CloudFinding(
                                format="cloudformation",
                                rule_id="CFN_S001",
                                severity="HIGH",
                                evidence=f"Parameter '{param_name}' has hardcoded default value.",
                                location=CloudLocation(path=file_path),
                                confidence="HIGH",
                                remediation=(
                                    "Remove default value or use NoEcho: true."
                                ),  # noqa: E501
                            )
                        )

                # Check NoEcho usage
                # Only signal if suspicious AND (has default OR is explicitly typed as String/sensitive)  # noqa: E501
                # User guidance: "param is suspicious and (it has a Default or Type indicates it’s secret-like)"  # noqa: E501
                is_no_echo = config.get("NoEcho")
                if str(is_no_echo).lower() == "true":
                    continue

                if is_secret_name(param_name):
                    # refine: ensure we don't flag harmless params unless they really look like secrets  # noqa: E501
                    # For CFN, Type: String is common. We rely on the name + context.
                    # If it has a Default, it's definitely risky if it's a password.
                    # If it doesn't have a default, but is named "DBPassword", it should be NoEcho.

                    findings.append(
                        CloudFinding(
                            format="cloudformation",
                            rule_id="CFN_S001",
                            severity="MEDIUM",
                            evidence=f"Sensitive parameter '{param_name}' missing NoEcho: true.",
                            location=CloudLocation(path=file_path),
                            confidence="MEDIUM",
                            remediation="Add 'NoEcho: true' to parameter definition.",
                        )
                    )

        # 2. Check Resources (recursive)
        resources = template.get("Resources", {})
        if isinstance(resources, dict):
            # A YAML alias is the same object as its anchor, so each mapping
            # and list is walked once per template. Walking every alias
            # expanded a 9-level alias bomb to 9**9 nodes (about a minute).
            seen: Set[int] = set()
            for res_name, res_def in resources.items():
                if not isinstance(res_def, dict):
                    continue

                # Recursive walk of the resource definition
                self._scan_resource_recursive(
                    res_def, file_path, findings, f"Resources.{res_name}", seen
                )

        return findings

    def _scan_resource_recursive(
        self,
        data: Any,
        file_path: str,
        findings: List[CloudFinding],
        current_path: str,
        seen: Optional[Set[int]] = None,
    ):
        if seen is None:
            seen = set()
        if not first_visit(data, seen):
            return
        if isinstance(data, dict):
            for key, value in data.items():
                new_path = f"{current_path}.{key}"
                if key in INLINE_CODE_KEYS:
                    self._check_inline_code(value, new_path, file_path, findings)
                if isinstance(value, str):
                    self._check_resource_value(key, value, new_path, file_path, findings)
                else:
                    self._scan_resource_recursive(value, file_path, findings, new_path, seen)

        elif isinstance(data, list):
            for i, item in enumerate(data):
                self._scan_resource_recursive(
                    item, file_path, findings, f"{current_path}[{i}]", seen
                )

    @staticmethod
    def _check_inline_code(
        value: Any, new_path: str, file_path: str, findings: List[CloudFinding]
    ) -> None:
        """A secret assigned in Lambda inline code (``Code.ZipFile``, SAM ``InlineCode``)."""
        code = inline_code_text(value)
        if code is None:
            return
        for line_no, kind in inline_code_secrets(code):
            findings.append(
                CloudFinding(
                    format="cloudformation",
                    rule_id="CFN_S001",
                    severity="HIGH",
                    evidence=(
                        f"Hardcoded {kind} in inline code at '{new_path}', line {line_no}."
                    ),
                    location=CloudLocation(path=file_path),
                    confidence="MEDIUM",
                    remediation=(
                        "Read the secret at runtime from Secrets Manager or SSM Parameter "
                        "Store, or pass it in an environment variable from a NoEcho parameter."
                    ),
                )
            )

    @staticmethod
    def _check_resource_value(
        key: Any, value: str, new_path: str, file_path: str, findings: List[CloudFinding]
    ) -> None:
        """Secret checks for one string property of a resource."""
        if is_hardcoded_secret(key, value) and is_placeholder(value):
            # Deployed as the password if nobody replaces it, so still reported,
            # but a marker is not a leaked credential: it does not block a gate.
            findings.append(
                CloudFinding(
                    format="cloudformation",
                    rule_id="CFN_S001",
                    severity="MEDIUM",
                    evidence=(
                        f"Resource property '{new_path}' has a placeholder credential; "
                        "replace it before deploying."
                    ),
                    location=CloudLocation(path=file_path),
                    confidence="HIGH",
                    remediation=(
                        "Replace the placeholder with a dynamic reference "
                        "({{resolve:secretsmanager:...}}) or a Ref to a NoEcho parameter."
                    ),
                )
            )
        elif is_hardcoded_secret(key, value):
            findings.append(
                CloudFinding(
                    format="cloudformation",
                    rule_id="CFN_S001",
                    severity="CRITICAL",
                    evidence=f"Resource property '{new_path}' has hardcoded value.",
                    location=CloudLocation(path=file_path),
                    confidence="HIGH",
                    remediation=(
                        "Use dynamic reference ({{resolve:secretsmanager:...}}) "
                        "or Ref to parameter."
                    ),
                )
            )

        # Also check for critical patterns in value regardless of key
        for match in SecretDetector.check_value(value) or []:
            findings.append(
                CloudFinding(
                    format="cloudformation",
                    rule_id="CFN_S001",
                    severity="CRITICAL",
                    evidence=f"Critical secret pattern found in '{new_path}': {match}",
                    location=CloudLocation(path=file_path),
                    confidence="HIGH",
                    remediation="Revoke and rotate secret immediately.",
                )
            )

    def _check_insecure_defaults(
        self, template: Dict[str, Any], file_path: str
    ) -> List[CloudFinding]:
        findings: List[CloudFinding] = []

        resources = template.get("Resources", {})
        if not isinstance(resources, dict):
            return findings

        from ..detectors_insecure_defaults import InsecureDefaultsDetector

        for res_name, res_def in resources.items():
            if not isinstance(res_def, dict):
                continue

            res_type = res_def.get("Type")
            props = res_def.get("Properties", {})
            if not isinstance(props, dict):
                continue

            if res_type == "AWS::EC2::SecurityGroup":
                self._check_security_group(
                    res_name, props, file_path, findings, InsecureDefaultsDetector
                )
            elif res_type == "AWS::EC2::SecurityGroupIngress":
                self._check_security_group_ingress(
                    res_name, props, file_path, findings, InsecureDefaultsDetector
                )
            elif res_type == "AWS::S3::Bucket":
                self._check_s3_bucket(res_name, props, file_path, findings)
            elif res_type in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
                self._check_iam_policy(res_name, props, file_path, findings)

        return findings

    def _check_security_group(
        self,
        res_name: str,
        props: Dict[str, Any],
        file_path: str,
        findings: List[CloudFinding],
        detector,
    ):
        ingress = props.get("SecurityGroupIngress", [])
        if isinstance(ingress, list):
            for idx, rule in enumerate(ingress):
                if not isinstance(rule, dict):
                    continue
                self._check_ingress_rule(
                    rule,
                    file_path,
                    findings,
                    detector,
                    f"Resources.{res_name}.Properties.SecurityGroupIngress[{idx}]",
                )

    def _check_security_group_ingress(
        self,
        res_name: str,
        props: Dict[str, Any],
        file_path: str,
        findings: List[CloudFinding],
        detector,
    ):
        # Standalone ingress rule is a flat dictionary of properties
        self._check_ingress_rule(
            props, file_path, findings, detector, f"Resources.{res_name}.Properties"
        )

    def _check_ingress_rule(
        self,
        rule: Dict[str, Any],
        file_path: str,
        findings: List[CloudFinding],
        detector,
        location_desc: str,
    ):
        cidr = rule.get("CidrIp") or rule.get("CidrIpv6")
        ip_protocol = rule.get("IpProtocol")
        from_port = rule.get("FromPort")
        to_port = rule.get("ToPort")

        if isinstance(cidr, str) and detector.is_public_cidr(cidr):
            sensitive = False
            # "-1" means all protocols
            if str(ip_protocol) == "-1":
                sensitive = True
            else:
                if detector.is_sensitive_port(from_port) or detector.is_sensitive_port(to_port):
                    sensitive = True

            if sensitive:
                findings.append(
                    CloudFinding(
                        format="cloudformation",
                        rule_id="CFN_I001",
                        severity="CRITICAL",
                        evidence=(
                            f"Public SG ingress on sensitive port(s) at {location_desc} ({cidr})."
                        ),
                        location=CloudLocation(path=file_path),
                        confidence="HIGH",
                        remediation=(
                            "Restrict CIDR ranges and avoid exposing sensitive "
                            "ports to the internet."
                        ),
                    )
                )

    def _check_s3_bucket(
        self, res_name: str, props: Dict[str, Any], file_path: str, findings: List[CloudFinding]
    ):
        pab = props.get("PublicAccessBlockConfiguration")
        # If missing, or any required block is false -> risky
        if not isinstance(pab, dict):
            findings.append(
                CloudFinding(
                    format="cloudformation",
                    rule_id="CFN_I001",
                    severity="HIGH",
                    evidence=(
                        f"S3 Bucket missing PublicAccessBlockConfiguration at Resources.{res_name}.Properties."  # noqa: E501
                    ),
                    location=CloudLocation(path=file_path),
                    confidence="MEDIUM",
                    remediation=(
                        "Add PublicAccessBlockConfiguration and ensure "
                        "public ACLs/policies are blocked."
                    ),  # noqa: E501
                )
            )
        else:
            required = [
                "BlockPublicAcls",
                "IgnorePublicAcls",
                "BlockPublicPolicy",
                "RestrictPublicBuckets",
            ]
            for k in required:
                v = pab.get(k)
                if str(v).lower() != "true":
                    findings.append(
                        CloudFinding(
                            format="cloudformation",
                            rule_id="CFN_I001",
                            severity="HIGH",
                            evidence=(
                                f"S3 PublicAccessBlockConfiguration '{k}' is not true at "
                                f"Resources.{res_name}.Properties.PublicAccessBlockConfiguration."
                            ),
                            location=CloudLocation(path=file_path),
                            confidence="MEDIUM",
                            remediation=("Set all PublicAccessBlockConfiguration flags to true."),
                        )
                    )
                    break

    def _check_iam_policy(
        self, res_name: str, props: Dict[str, Any], file_path: str, findings: List[CloudFinding]
    ):
        policy_doc = props.get("PolicyDocument")
        if isinstance(policy_doc, dict):
            stmts = policy_doc.get("Statement", [])
            if isinstance(stmts, dict):
                stmts = [stmts]
            if isinstance(stmts, list):
                for idx, st in enumerate(stmts):
                    if not isinstance(st, dict):
                        continue
                    actions = st.get("Action")
                    resources_ = st.get("Resource")

                    if self._has_star(actions) and self._has_star(resources_):
                        findings.append(
                            CloudFinding(
                                format="cloudformation",
                                rule_id="CFN_I001",
                                severity="CRITICAL",
                                evidence=(
                                    f"IAM policy allows Action:* and Resource:* at "
                                    f"Resources.{res_name}.Properties.PolicyDocument."
                                    f"Statement[{idx}]."
                                ),
                                location=CloudLocation(path=file_path),
                                confidence="HIGH",
                                remediation=(
                                    "Scope IAM permissions to least privilege "
                                    "(specific actions/resources)."
                                ),
                            )
                        )

    def _has_star(self, x: Any) -> bool:
        if x == "*" or x == ["*"]:
            return True
        if isinstance(x, list):
            return any(a == "*" for a in x)
        return False


ANALYZERS = [CloudFormationAnalyzer()]
