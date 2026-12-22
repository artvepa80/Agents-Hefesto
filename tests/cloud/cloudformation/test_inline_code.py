"""CFN_S001 in Lambda inline code (Code.ZipFile, SAM InlineCode).

A template written with short-form tags used to fail to parse, so the YAML
line scan reported a password assignment in its inline code. Once such
templates parse as CloudFormation, the CloudFormation analyzer has to read
the inline code itself, and only with the high-precision assignment
patterns (a literal of 8+ characters for a password, 16+ for an API or
secret key).
"""

import json

import pytest

from hefesto.analyzers.cloud.cloudformation import ANALYZERS

CODE = (
    "import os\n"
    'db_password = "Sup3rS3cretPassw0rd!"\n'
    "def handler(event, context):\n"
    "    return 1\n"
)


def _lambda(code):
    return {
        "Resources": {
            "Fn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {"Runtime": "python3.12", "Code": {"ZipFile": code}},
            }
        }
    }


def _cfn_s001(template, path="template.json"):
    findings = ANALYZERS[0].analyze(json.dumps(template), path)
    return [(f.severity, f.evidence) for f in findings if f.rule_id == "CFN_S001"]


INLINE = (
    "HIGH",
    "Hardcoded password in inline code at 'Resources.Fn.Properties.Code.ZipFile', line 2.",
)


@pytest.mark.parametrize("path", ["template.json", "template.yaml"])
def test_password_in_zipfile_is_reported(path):
    assert _cfn_s001(_lambda(CODE), path) == [INLINE]


def test_password_in_short_form_tagged_template_is_reported():
    text = (
        "Resources:\n  Fn:\n    Type: AWS::Lambda::Function\n    Properties:\n"
        "      Role: !GetAtt Role.Arn\n      Code:\n        ZipFile: |\n"
        + "".join("          " + line + "\n" for line in CODE.splitlines())
    )
    assert _cfn_s001_text(text) == [INLINE]


def _cfn_s001_text(text):
    findings = ANALYZERS[0].analyze(text, "template.yaml")
    return [(f.severity, f.evidence) for f in findings if f.rule_id == "CFN_S001"]


def test_zipfile_built_with_fn_join_is_reported():
    code = {"Fn::Join": ["\n", ["import os", 'db_password = "Sup3rS3cretPassw0rd!"', "x = 1"]]}
    assert _cfn_s001(_lambda(code)) == [INLINE]


def test_sam_inline_code_is_reported():
    template = {
        "Resources": {
            "Fn": {
                "Type": "AWS::Serverless::Function",
                "Properties": {"InlineCode": 'API_KEY = "abcdef0123456789abcd"\n'},
            }
        }
    }
    assert _cfn_s001(template) == [
        (
            "HIGH",
            "Hardcoded api_key in inline code at 'Resources.Fn.Properties.InlineCode', line 1.",
        )
    ]


@pytest.mark.parametrize(
    "code",
    [
        "token = 'No token found.'\n",  # a message, not a secret (cfn-lint fixture)
        'password = os.environ["DB_PASSWORD"]\n',
        'password = "short"\n',
        'password = "${DbPassword}"\n',
        'password = "<PASSWORD_UPDATE_ME>"\n',
        "def handler(event, context):\n    return event['password']\n",
    ],
)
def test_inline_code_without_a_hardcoded_secret_is_not_reported(code):
    assert _cfn_s001(_lambda(code)) == []
