"""Local YAML tags are the reading application's business, not syntax errors.

A local tag starts with a single ``!``: CloudFormation short-form
intrinsics (``!Ref``, ``!GetAtt``, ``!Sub``), GitLab CI ``!reference``,
Ansible ``!vault``. YAML allows them; only the application that reads the
file resolves them. Before this change both safe loaders raised
"could not determine a constructor for the tag", which became a HIGH
``YAML_SYNTAX_ERROR``, and a CloudFormation template lost every other
finding because it never parsed.

Standard tags (``!!python/object``) and global tags stay rejected: the safe
loaders never construct arbitrary objects, and such a tag in a file that is
read as data is worth a finding.
"""

import json
import time
from pathlib import Path

import pytest
import yaml

from hefesto.core.analysis_models import AnalysisIssueType
from hefesto.core.analyzer_engine import AnalyzerEngine
from hefesto.core.config_parse import load_yaml, parse_scope

SYNTAX = AnalysisIssueType.YAML_SYNTAX_ERROR

_HAS_C = getattr(yaml, "CSafeLoader", None) is not None

TEMPLATE_YAML = """AWSTemplateFormatVersion: "2010-09-09"
Parameters:
  BucketNameParam:
    Type: String
Resources:
  Bucket:
    Type: AWS::S3::Bucket
    Properties:
      BucketName: !Ref BucketNameParam
      Tags:
        - Key: arn
          Value: !GetAtt Bucket.Arn
  Sg:
    Type: AWS::EC2::SecurityGroup
    Properties:
      GroupDescription: !Sub "sg-${AWS::StackName}"
      SecurityGroupIngress:
        - IpProtocol: tcp
          FromPort: 22
          ToPort: 22
          CidrIp: 0.0.0.0/0
"""

# The same template in the long form JSON allows.
TEMPLATE_JSON = {
    "AWSTemplateFormatVersion": "2010-09-09",
    "Parameters": {"BucketNameParam": {"Type": "String"}},
    "Resources": {
        "Bucket": {
            "Type": "AWS::S3::Bucket",
            "Properties": {
                "BucketName": {"Ref": "BucketNameParam"},
                "Tags": [{"Key": "arn", "Value": {"Fn::GetAtt": ["Bucket", "Arn"]}}],
            },
        },
        "Sg": {
            "Type": "AWS::EC2::SecurityGroup",
            "Properties": {
                "GroupDescription": {"Fn::Sub": "sg-${AWS::StackName}"},
                "SecurityGroupIngress": [
                    {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "CidrIp": "0.0.0.0/0"}
                ],
            },
        },
    },
}


def _load(content):
    with parse_scope():
        return load_yaml(content)


def _engine_issues(root: Path):
    engine = AnalyzerEngine(severity_threshold="LOW", quiet=True)
    report = engine.analyze_path(str(root))
    return [i for fr in report.file_results for i in fr.issues]


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(params=["c", "safe"])
def loader(request, monkeypatch):
    """Run each case with libyaml's loader and with the pure-Python one."""
    if request.param == "c":
        if not _HAS_C:
            pytest.skip("libyaml CSafeLoader is not installed")
        chosen = yaml.CSafeLoader
    else:
        chosen = yaml.SafeLoader
    monkeypatch.setattr("hefesto.core.config_parse.loader_class", lambda: chosen)
    return chosen


class TestCloudFormationShortForms:
    def test_template_parses_to_the_json_long_form(self, loader):
        stream = _load(TEMPLATE_YAML)
        assert stream.error is None
        assert stream.single_document == TEMPLATE_JSON

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("v: !Ref Name\n", {"Ref": "Name"}),
            ("v: !Condition IsProd\n", {"Condition": "IsProd"}),
            ("v: !GetAtt Bucket.Arn\n", {"Fn::GetAtt": ["Bucket", "Arn"]}),
            ("v: !GetAtt Db.Endpoint.Address\n", {"Fn::GetAtt": ["Db", "Endpoint.Address"]}),
            ("v: !GetAtt [Bucket, Arn]\n", {"Fn::GetAtt": ["Bucket", "Arn"]}),
            ("v: !Sub 'arn:${AWS::Partition}'\n", {"Fn::Sub": "arn:${AWS::Partition}"}),
            ("v: !Sub ['${A}', {A: !Ref B}]\n", {"Fn::Sub": ["${A}", {"A": {"Ref": "B"}}]}),
            ("v: !Join ['', [a, !Ref B]]\n", {"Fn::Join": ["", ["a", {"Ref": "B"}]]}),
            ("v: !Select [0, !GetAZs '']\n", {"Fn::Select": [0, {"Fn::GetAZs": ""}]}),
            (
                "v: !Split [',', !ImportValue Out]\n",
                {"Fn::Split": [",", {"Fn::ImportValue": "Out"}]},
            ),
            ("v: !FindInMap [M, K, V]\n", {"Fn::FindInMap": ["M", "K", "V"]}),
            ("v: !Base64 {'Fn::Sub': x}\n", {"Fn::Base64": {"Fn::Sub": "x"}}),
            ("v: !Cidr [10.0.0.0/16, 4, 8]\n", {"Fn::Cidr": ["10.0.0.0/16", 4, 8]}),
            ("v: !If [C, a, b]\n", {"Fn::If": ["C", "a", "b"]}),
            ("v: !Equals [a, b]\n", {"Fn::Equals": ["a", "b"]}),
            ("v: !Not [!Equals [a, b]]\n", {"Fn::Not": [{"Fn::Equals": ["a", "b"]}]}),
            (
                "v: !And [!Condition A, !Condition B]\n",
                {"Fn::And": [{"Condition": "A"}, {"Condition": "B"}]},
            ),
            (
                "v: !Or [!Condition A, !Condition B]\n",
                {"Fn::Or": [{"Condition": "A"}, {"Condition": "B"}]},
            ),
            (
                "v: !Transform {Name: AWS::Include, Parameters: {Location: s3://b/k}}\n",
                {"Fn::Transform": {"Name": "AWS::Include", "Parameters": {"Location": "s3://b/k"}}},
            ),
            ("v: !Length [a, b]\n", {"Fn::Length": ["a", "b"]}),
            ("v: !ToJsonString {a: b}\n", {"Fn::ToJsonString": {"a": "b"}}),
        ],
    )
    def test_short_form_maps_to_long_form(self, loader, text, expected):
        stream = _load(text)
        assert stream.error is None
        assert stream.single_document == {"v": expected}

    def test_yaml_template_reports_what_the_json_template_reports(self, tmp_path, loader):
        _write(tmp_path / "yaml", "stack.yaml", TEMPLATE_YAML)
        _write(tmp_path / "json", "stack.json", json.dumps(TEMPLATE_JSON, indent=2))
        yaml_issues = _engine_issues(tmp_path / "yaml")
        json_issues = _engine_issues(tmp_path / "json")
        assert SYNTAX not in {i.issue_type for i in yaml_issues}
        yaml_rules = sorted(
            (i.rule_id, i.severity.value, i.message)
            for i in yaml_issues
            if (i.rule_id or "").startswith("CFN_")
        )
        json_rules = sorted(
            (i.rule_id, i.severity.value, i.message)
            for i in json_issues
            if (i.rule_id or "").startswith("CFN_")
        )
        assert yaml_rules and yaml_rules == json_rules
        # The open SSH port is reported once the template parses.
        assert any(i.rule_id == "CFN_I001" and "0.0.0.0/0" in i.message for i in yaml_issues)


class TestOtherLocalTags:
    def test_gitlab_reference_is_a_sequence(self, loader):
        text = (
            ".setup:\n  script:\n    - echo setup\n"
            "build:\n  script:\n    - !reference [.setup, script]\n    - echo build\n"
        )
        stream = _load(text)
        assert stream.error is None
        assert stream.single_document["build"]["script"] == [[".setup", "script"], "echo build"]

    def test_ansible_vault_is_the_ciphertext_string(self, loader):
        text = (
            "db_password: !vault |\n"
            "  $ANSIBLE_VAULT;1.1;AES256\n"
            "  66386439653861336634\n"
            "api_url: https://example.com\n"
        )
        stream = _load(text)
        assert stream.error is None
        doc = stream.single_document
        assert doc["db_password"].startswith("$ANSIBLE_VAULT;1.1;AES256")
        assert doc["api_url"] == "https://example.com"

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("v: !secret db_pass\n", {"v": "db_pass"}),
            ("v: !include other.yaml\n", {"v": "other.yaml"}),
            ("v: !custom [1, 2]\n", {"v": [1, 2]}),
            ("v: !custom {a: 1}\n", {"v": {"a": 1}}),
            ("v: !<!custom> x\n", {"v": "x"}),
        ],
    )
    def test_any_local_tag_keeps_its_value(self, loader, text, expected):
        stream = _load(text)
        assert stream.error is None
        assert stream.single_document == expected

    def test_vault_and_reference_files_have_no_syntax_finding(self, tmp_path, loader):
        _write(
            tmp_path,
            ".gitlab-ci.yml",
            "build:\n  script:\n    - !reference [.setup, script]\n",
        )
        _write(
            tmp_path,
            "group_vars/all.yml",
            "db_password: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  6638\n",
        )
        issues = _engine_issues(tmp_path)
        assert SYNTAX not in {i.issue_type for i in issues}


class TestStillRejected:
    @pytest.mark.parametrize(
        "text",
        [
            "v: !!python/object/apply:os.system ['true']\n",
            "v: !!python/name:os.system\n",
            "v: !<tag:example.com,2000:app/foo> x\n",
            "%TAG ! tag:example.com,2000:\n---\nv: !foo x\n",
        ],
        ids=["python-object-apply", "python-name", "global-verbatim", "primary-handle-redefined"],
    )
    def test_non_local_tags_are_still_errors(self, loader, text):
        stream = _load(text)
        assert stream.error is not None
        assert stream.raw is None

    def test_python_tag_is_still_a_high_finding(self, tmp_path, loader):
        _write(tmp_path, "data.yaml", "v: !!python/object/apply:os.system ['true']\n")
        issues = _engine_issues(tmp_path)
        syntax = [i for i in issues if i.issue_type == SYNTAX]
        assert len(syntax) == 1
        assert syntax[0].severity.value == "HIGH"


class TestSharedObjectsWalkedOnce:
    """An alias is the same object as its anchor: its findings are reported once."""

    TEXT = (
        'AWSTemplateFormatVersion: "2010-09-09"\n'
        "Resources:\n"
        "  A:\n"
        "    Type: AWS::Lambda::Function\n"
        "    Properties:\n"
        "      Environment: &env\n"
        "        Variables:\n"
        "          DB_PASSWORD: hunter2-not-a-placeholder\n"
        "  B:\n"
        "    Type: AWS::Lambda::Function\n"
        "    Properties:\n"
        "      Environment: *env\n"
        "  C:\n"
        "    Type: AWS::Lambda::Function\n"
        "    Properties:\n"
        "      Environment:\n"
        "        Variables:\n"
        "          DB_PASSWORD: hunter2-not-a-placeholder\n"
    )

    def test_aliased_secret_once_copied_secret_twice(self, tmp_path, loader):
        _write(tmp_path, "stack.yaml", self.TEXT)
        issues = [i for i in _engine_issues(tmp_path) if (i.rule_id or "") == "CFN_S001"]
        where = sorted(i.message for i in issues)
        # A (the anchor) and C (a separate copy); B is the alias of A's mapping.
        assert any("Resources.A." in m for m in where), where
        assert any("Resources.C." in m for m in where), where
        assert not any("Resources.B." in m for m in where), where


class TestNoChangeWithoutLocalTags:
    def test_files_without_a_bang_use_the_stock_loaders(self, monkeypatch, loader):
        seen = []
        real_load_all = yaml.load_all

        def load_all(stream, Loader=None):
            seen.append(Loader)
            return real_load_all(stream, Loader=Loader)

        monkeypatch.setattr(yaml, "load_all", load_all)
        stream = _load("a: 1\nb: [x, y]\nc: {d: e}\n")
        assert stream.error is None
        assert seen and all(
            cls in (yaml.SafeLoader, getattr(yaml, "CSafeLoader", None)) for cls in seen
        )

    def test_global_safe_loader_is_untouched(self):
        # Registering on the stock classes would change every other user of
        # yaml.safe_load in the process, including the config loader.
        with pytest.raises(yaml.YAMLError):
            yaml.safe_load("v: !Ref Name\n")
        if _HAS_C:
            with pytest.raises(yaml.YAMLError):
                yaml.load("v: !Ref Name\n", Loader=yaml.CSafeLoader)


class TestAliasExpansionStaysCheap:
    """Aliases share one constructed object, so a 9-level alias bomb is not expanded.

    Each case would be 9**9 (387,420,489) leaves if expanded. The bound is
    generous on purpose: on the reference machine each case takes under 0.1 s.
    """

    @staticmethod
    def _chain(prefix, levels=9, width=9):
        out = [f"{prefix}0: &{prefix}0 [" + ", ".join(["x"] * width) + "]"]
        for i in range(1, levels):
            out.append(
                f"{prefix}{i}: &{prefix}{i} [" + ", ".join([f"*{prefix}{i-1}"] * width) + "]"
            )
        return out

    def _cases(self):
        plain = "\n".join(self._chain("a")) + "\n"
        tagged = "\n".join(self._chain("b")) + "\nt: !reference [" + ", ".join(["*b8"] * 9) + "]\n"
        cfn = (
            'AWSTemplateFormatVersion: "2010-09-09"\nMetadata:\n'
            + "\n".join("  " + line for line in self._chain("c"))
            + "\nResources:\n  B:\n    Type: AWS::S3::Bucket\n    Properties:\n"
            + "      Tags: !Join ['', *c8]\n"
        )
        return {"plain.yml": plain, "tagged.yml": tagged, "cfn.yaml": cfn}

    def test_alias_bombs_finish_quickly(self, tmp_path, loader):
        for name, text in self._cases().items():
            root = tmp_path / name.replace(".", "_")
            _write(root, name, text)
            start = time.perf_counter()
            issues = _engine_issues(root)
            elapsed = time.perf_counter() - start
            assert elapsed < 10, (name, elapsed)
            assert SYNTAX not in {i.issue_type for i in issues}, name

    def test_cloudformation_bomb_under_resources_without_tags(self, tmp_path, loader):
        """The 4.22 shape: no local tag at all, the bomb is walked by the resource scan."""
        text = (
            'AWSTemplateFormatVersion: "2010-09-09"\nMetadata:\n'
            + "\n".join("  " + line for line in self._chain("d"))
            + "\nResources:\n  B:\n    Type: AWS::S3::Bucket\n    Properties:\n"
            + "      Tags: *d8\n"
        )
        _write(tmp_path, "stack.yaml", text)
        start = time.perf_counter()
        issues = _engine_issues(tmp_path)
        assert time.perf_counter() - start < 10
        assert SYNTAX not in {i.issue_type for i in issues}

    def test_helm_values_bomb(self, tmp_path, loader):
        _write(tmp_path, "chart/Chart.yaml", "apiVersion: v2\nname: demo\nversion: 0.1.0\n")
        _write(tmp_path, "chart/values.yaml", "\n".join(self._chain("h")) + "\n")
        start = time.perf_counter()
        _engine_issues(tmp_path)
        assert time.perf_counter() - start < 10

    def test_recursive_alias_inside_a_local_tag_does_not_hang(self, loader):
        start = time.perf_counter()
        stream = _load("a: &a !reference [*a]\n")
        assert time.perf_counter() - start < 10
        # A self-referencing tagged node cannot be built deep; it is reported
        # as a loader error like any other unconstructable document.
        assert stream.error is not None or stream.raw is not None


class TestLocalTagValuesAreNotLiterals:
    """A scalar under a local tag is resolved by the reading application.

    ``password: !vault ...``, ``!secret name`` or ``!env VAR`` hold an encrypted
    value or a reference, not a hardcoded secret. Before local tags parsed,
    such a file had no secret findings at all; reading them as plain strings
    must not turn them into HELM_S001 / CFN_S001.
    """

    @pytest.mark.parametrize(
        "value",
        [
            "!vault |\n    $ANSIBLE_VAULT;1.1;AES256\n    61626364656667686970\n",
            "!secret db_password\n",
            "!env DB_PASSWORD\n",
        ],
    )
    def test_helm_tagged_value_is_not_a_hardcoded_secret(self, loader, value):
        from hefesto.analyzers.cloud.helm import HelmAnalyzer

        findings = HelmAnalyzer().analyze("db:\n  password: " + value, "chart/values.yaml")
        assert [f for f in findings if f.rule_id == "HELM_S001"] == []

    def test_helm_untagged_literal_is_still_reported(self, loader):
        from hefesto.analyzers.cloud.helm import HelmAnalyzer

        text = "db:\n  password: hunter2literal\n  note: !secret x\n"
        findings = HelmAnalyzer().analyze(text, "chart/values.yaml")
        assert [f.rule_id for f in findings] == ["HELM_S001"]

    def test_critical_pattern_under_a_local_tag_is_still_reported(self, loader):
        from hefesto.analyzers.cloud.helm import HelmAnalyzer

        text = "aws:\n  access_key: !env AKIAIOSFODNN7EXAMPLE\n"
        findings = HelmAnalyzer().analyze(text, "chart/values.yaml")
        assert [(f.rule_id, f.severity) for f in findings] == [("HELM_S001", "CRITICAL")]

    def test_cloudformation_unknown_tag_is_not_a_hardcoded_secret(self, loader):
        from hefesto.analyzers.cloud.cloudformation import CloudFormationAnalyzer

        text = (
            "Resources:\n  Db:\n    Type: AWS::RDS::DBInstance\n    Properties:\n"
            "      MasterUserPassword: !MacroValue db-password\n"
        )
        findings = CloudFormationAnalyzer().analyze(text, "template.yaml")
        assert [f for f in findings if f.rule_id == "CFN_S001"] == []
