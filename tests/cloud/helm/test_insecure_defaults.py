"""HELM_I001: insecure defaults in values.yaml, finding for finding.

These tests pin the exact output (rule, severity, confidence, evidence,
remediation and order) so a refactor of the check cannot change it.
"""

from hefesto.analyzers.cloud.helm import ANALYZERS

ALL_CHECKS = """
pod:
  hostPID: true
  hostIPC: true
  hostNetwork: true
  securityContext:
    privileged: true
    allowPrivilegeEscalation: true
    runAsUser: 0
service:
  type: LoadBalancer
  loadBalancerSourceRanges:
    - 10.0.0.0/8
    - 0.0.0.0/0
"""


def _i001(content):
    return [
        (f.rule_id, f.severity, f.confidence, f.evidence, f.remediation)
        for f in ANALYZERS[0].analyze(content, "values.yaml")
        if f.rule_id == "HELM_I001"
    ]


def test_every_insecure_default_in_order():
    assert _i001(ALL_CHECKS) == [
        (
            "HELM_I001",
            "HIGH",
            "HIGH",
            "hostPID: true found at '.pod.hostPID'",
            "Set hostPID to false.",
        ),
        (
            "HELM_I001",
            "HIGH",
            "HIGH",
            "hostIPC: true found at '.pod.hostIPC'",
            "Set hostIPC to false.",
        ),
        (
            "HELM_I001",
            "HIGH",
            "HIGH",
            "hostNetwork: true found at '.pod.hostNetwork'",
            "Set hostNetwork to false.",
        ),
        (
            "HELM_I001",
            "CRITICAL",
            "HIGH",
            "privileged: true found at '.pod.securityContext.privileged'",
            "Remove privileged flag.",
        ),
        (
            "HELM_I001",
            "MEDIUM",
            "MEDIUM",
            "allowPrivilegeEscalation: true found at "
            "'.pod.securityContext.allowPrivilegeEscalation'",
            "Set allowPrivilegeEscalation to false.",
        ),
        (
            "HELM_I001",
            "HIGH",
            "HIGH",
            "runAsUser: 0 (root) found at '.pod.securityContext.runAsUser'",
            "Run as non-root user.",
        ),
        (
            "HELM_I001",
            "HIGH",
            "HIGH",
            "LoadBalancer allows public access: 0.0.0.0/0",
            "Restrict loadBalancerSourceRanges.",
        ),
    ]


def test_safe_values_report_nothing():
    content = """
pod:
  hostPID: false
  hostNetwork: "true"
  securityContext:
    privileged: false
    allowPrivilegeEscalation: false
    runAsUser: 1000
service:
  type: LoadBalancer
  loadBalancerSourceRanges: [10.0.0.0/8]
other:
  type: ClusterIP
  loadBalancerSourceRanges: [0.0.0.0/0]
lb:
  type: LoadBalancer
"""
    assert _i001(content) == []


def test_items_of_a_list_are_checked_with_their_index():
    content = """
containers:
  - name: a
  - name: b
    securityContext:
      privileged: true
"""
    assert [evidence for _, _, _, evidence, _ in _i001(content)] == [
        "privileged: true found at '.containers[1].securityContext.privileged'"
    ]


def test_an_alias_is_reported_once_at_its_anchor():
    content = """
base: &ctx
  privileged: true
first:
  securityContext: *ctx
second:
  securityContext: *ctx
"""
    assert [evidence for _, _, _, evidence, _ in _i001(content)] == [
        "privileged: true found at '.base.privileged'"
    ]
