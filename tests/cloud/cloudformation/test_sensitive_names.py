"""CFN_S001: which CloudFormation names and values can hold a secret.

The shapes below come from public templates (AWS samples, SAM, cfn-lint
fixtures) where the shared key-name heuristic reported a "hardcoded secret"
on a value that only names, points to or configures one.
"""

import json

import pytest

from hefesto.analyzers.cloud.cloudformation import ANALYZERS
from hefesto.analyzers.cloud.cloudformation.sensitive_names import (
    is_placeholder,
    is_reference_value,
    is_secret_name,
    name_words,
)


@pytest.mark.parametrize(
    "name, words",
    [
        ("MQSecretARN", ["mq", "secret", "arn"]),
        ("SSHPrivateKey", ["ssh", "private", "key"]),
        ("OAuth2Token", ["o", "auth", "2", "token"]),
        ("DB_PASSWORD", ["db", "password"]),
        (
            "PARAMETERS_SECRETS_EXTENSION_HTTP_PORT",
            ["parameters", "secrets", "extension", "http", "port"],
        ),
        (
            "token.actions.githubusercontent.com:aud",
            ["token", "actions", "githubusercontent", "com", "aud"],
        ),
        ("", []),
    ],
)
def test_name_words(name, words):
    assert name_words(name) == words


@pytest.mark.parametrize(
    "name",
    [
        "DB_PASSWORD",
        "DBPassword",
        "MasterUserPassword",
        "Password",
        "password",
        "OAuthToken",
        "GatewayToken",
        "MySlackToken",
        "WorkableAccessToken",
        "SecretString",
        "ApiKeyValue",
        "StripeAPIKeyValue",
        "AppSyncApiKey",
        "SSHPrivateKey",
        "ClientSecret",
        "SalesforceOauthClientSecret",
        "SecretAccessKey",
        "Password2",
        "DBPassword01",
    ],
)
def test_names_that_hold_a_secret(name):
    assert is_secret_name(name)


@pytest.mark.parametrize(
    "name",
    [
        # Point to or name a secret.
        "SecretArn",
        "SecretARN",
        "MQSecretARN",
        "KiroSecretArn",
        "SecretName",
        "MQBrokerUserSecretName",
        "MQBrokerUserSecretName2",
        "SecretArn_1",
        "SecretUserName",
        "ApiKeyName",
        "StripeAPIKeyName",
        "ApiKeyParameterName",
        "SecretsManagerKmsKeyId",
        "SecretsManagerSecretForMQ",
        "SecretsManagerDomainCredentialsSecretsKMSKey",
        # Configure a secret.
        "ApiKeySourceType",
        "ApiKeySelectionExpression",
        "SecretStringTemplate",
        "TokenTtlMinutes",
        "PARAMETERS_SECRETS_EXTENSION_HTTP_PORT",
        # CloudFormation properties that never hold a token.
        "ServiceToken",
        "HttpTokens",
        # IAM condition key.
        "token.actions.githubusercontent.com:aud",
        # Not suspicious at all, or not a string.
        "KeyName",
        "BucketName",
        123,
        None,
    ],
)
def test_names_that_do_not_hold_a_secret(name):
    assert not is_secret_name(name)


@pytest.mark.parametrize(
    "value",
    [
        "arn:aws:sns:us-east-1:123456789012:topic",
        "true",
        "False",
        "hours",
        "days",
        "$.token",
        "$$.Task.Token",
        "$",
    ],
)
def test_reference_values(value):
    assert is_reference_value(value)


@pytest.mark.parametrize(
    "value",
    [
        "password123",
        "<PASSWORD_UPDATE_ME>",
        "secret-token",
        "xoxb-not-a-real-token",
        "1234",
        "Bearer abc",
    ],
)
def test_values_that_can_be_secrets(value):
    assert not is_reference_value(value)


NOT_SECRETS = {
    "Parameters": {
        "SecretName": {"Type": "String", "Default": "vscode-password"},
        "SecretArn": {"Type": "String"},
        "SecretsManagerSecretForMQ": {"Type": "String", "Default": "RABBITMQ_SECRET_ARN"},
        "TokenTtlMinutes": {"Type": "String", "Default": "30"},
        "ApiKeyName": {"Type": "String", "Default": "email-apikey"},
    },
    "Resources": {
        "Api": {"Type": "AWS::ApiGateway::RestApi", "Properties": {"ApiKeySourceType": "HEADER"}},
        "Custom": {
            "Type": "Custom::Thing",
            "Properties": {"ServiceToken": "arn:aws:lambda:us-east-1:1:function:f"},
        },
        "Instance": {
            "Type": "AWS::EC2::LaunchTemplate",
            "Properties": {"LaunchTemplateData": {"MetadataOptions": {"HttpTokens": "required"}}},
        },
        "Secret": {
            "Type": "AWS::SecretsManager::Secret",
            "Properties": {
                "GenerateSecretString": {
                    "SecretStringTemplate": '{"username": "admin"}',
                    "GenerateStringKey": "password",
                }
            },
        },
        "Client": {
            "Type": "AWS::Cognito::UserPoolClient",
            "Properties": {
                "TokenValidityUnits": {
                    "AccessToken": "hours",
                    "IdToken": "hours",
                    "RefreshToken": "days",
                }
            },
        },
        "Connection": {
            "Type": "AWS::Events::Connection",
            "Properties": {
                "AuthParameters": {
                    "InvocationHttpParameters": {
                        "HeaderParameters": [{"Key": "x", "Value": "y", "IsValueSecret": "true"}]
                    }
                }
            },
        },
        "Role": {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "AssumeRolePolicyDocument": {
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Condition": {
                                "StringEquals": {
                                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com"
                                }
                            },
                        }
                    ]
                }
            },
        },
        "Machine": {
            "Type": "AWS::StepFunctions::StateMachine",
            "Properties": {
                "Definition": {"States": {"Invoke": {"Parameters": {"token.$": "$$.Task.Token"}}}}
            },
        },
        "Function": {
            "Type": "AWS::Lambda::Function",
            "Properties": {
                "Environment": {"Variables": {"PARAMETERS_SECRETS_EXTENSION_HTTP_PORT": "2773"}}
            },
        },
    },
}

SECRETS = {
    "Parameters": {
        "DBPassword": {"Type": "String", "Default": "changeme123"},
        "AppSyncApiKey": {"Type": "String"},
    },
    "Resources": {
        "Db": {"Type": "AWS::RDS::DBInstance", "Properties": {"MasterUserPassword": "password123"}},
        "Pipeline": {
            "Type": "AWS::CodePipeline::Pipeline",
            "Properties": {
                "Stages": [{"Actions": [{"Configuration": {"OAuthToken": "secret-token"}}]}]
            },
        },
        "Secret": {
            "Type": "AWS::SecretsManager::Secret",
            "Properties": {"SecretString": '{"username": "u", "password": "p4ss"}'},
        },
        "Function": {
            "Type": "AWS::Lambda::Function",
            "Properties": {"Environment": {"Variables": {"DB_PASSWORD": "MySecretPassword123"}}},
        },
    },
}


def _cfn_s001(template, path):
    findings = ANALYZERS[0].analyze(json.dumps(template), path)
    return sorted((f.severity, f.evidence) for f in findings if f.rule_id == "CFN_S001")


@pytest.mark.parametrize("path", ["template.json", "template.yaml"])
def test_names_and_settings_of_secrets_are_not_reported(path):
    # JSON is valid YAML, so the same text exercises both loaders.
    assert _cfn_s001(NOT_SECRETS, path) == []


def _hardcoded(path):
    return ("CRITICAL", f"Resource property '{path}' has hardcoded value.")


@pytest.mark.parametrize("path", ["template.json", "template.yaml"])
def test_hardcoded_secrets_are_still_reported(path):
    assert _cfn_s001(SECRETS, path) == [
        _hardcoded("Resources.Db.Properties.MasterUserPassword"),
        _hardcoded("Resources.Function.Properties.Environment.Variables.DB_PASSWORD"),
        _hardcoded("Resources.Pipeline.Properties.Stages[0].Actions[0].Configuration.OAuthToken"),
        _hardcoded("Resources.Secret.Properties.SecretString"),
        ("HIGH", "Parameter 'DBPassword' has hardcoded default value."),
        ("MEDIUM", "Sensitive parameter 'AppSyncApiKey' missing NoEcho: true."),
        ("MEDIUM", "Sensitive parameter 'DBPassword' missing NoEcho: true."),
    ]


def test_a_critical_pattern_is_reported_whatever_the_name():
    template = {
        "Resources": {
            "Custom": {
                "Type": "Custom::Thing",
                "Properties": {
                    "SecretArn": "AKIAIOSFODNN7EXAMPLE",
                    "ServiceToken": "arn:aws:lambda:x",
                },
            }
        }
    }
    assert _cfn_s001(template, "t.json") == [
        (
            "CRITICAL",
            "Critical secret pattern found in 'Resources.Custom.Properties.SecretArn': "
            "AWS Access Key ID",
        )
    ]


def test_integer_keys_do_not_stop_the_analysis():
    # YAML reads "123:" as an int key; it used to raise AttributeError and drop the file.
    content = (
        "Parameters:\n"
        "  1:\n"
        "    Type: String\n"
        "    Default: x\n"
        "Resources:\n"
        "  Bucket:\n"
        "    Type: AWS::S3::Bucket\n"
        "    Properties:\n"
        "      123: v\n"
        "      Environment:\n"
        "        DB_PASSWORD: hunter2hunter2\n"
    )
    findings = ANALYZERS[0].analyze(content, "t.yaml")
    rules = sorted((f.rule_id, f.severity) for f in findings)
    assert ("CFN_I001", "HIGH") in rules  # the bucket check still runs
    assert ("CFN_S001", "CRITICAL") in rules


@pytest.mark.parametrize("path", ["template.json", "template.yaml"])
def test_a_secret_written_inside_a_secret_string_template_is_reported(path):
    # The template's own name is not a secret name, but a literal password
    # inside its JSON is one: dropping the name must not hide it.
    template = {
        "Resources": {
            "Secret": {
                "Type": "AWS::SecretsManager::Secret",
                "Properties": {
                    "GenerateSecretString": {
                        "SecretStringTemplate": '{"username": "admin", "password": "hunter2pass"}',
                        "GenerateStringKey": "token",
                    }
                },
            }
        }
    }
    assert _cfn_s001(template, path) == [
        _hardcoded("Resources.Secret.Properties.GenerateSecretString.SecretStringTemplate")
    ]


@pytest.mark.parametrize(
    "inner",
    [
        '{"username": "admin"}',
        '{"username": "admin", "password": "${Password}"}',
        '{"username": "admin", "passwordArn": "arn:aws:x"}',
        '["password", "hunter2pass"]',
        "not json",
        "{",
    ],
)
def test_a_secret_string_template_without_a_literal_secret_is_not_reported(inner):
    template = {
        "Resources": {
            "Secret": {
                "Type": "AWS::SecretsManager::Secret",
                "Properties": {"GenerateSecretString": {"SecretStringTemplate": inner}},
            }
        }
    }
    assert _cfn_s001(template, "t.json") == []


# Placeholders: a value that is a marker to replace, not a credential. It is
# still reported, because CloudFormation deploys the marker as the password if
# nobody replaces it, but as MEDIUM so it does not block a HIGH or CRITICAL gate.


@pytest.mark.parametrize(
    "value",
    [
        "<PASSWORD_UPDATE_ME>",
        "<>",
        "<your-password>",
        "Bearer <<Enter your APIKeyValue>>",
        "xoxb-ENTER YOUR BOT'S ACCESS TOKEN HERE",
        "CHANGE_ME",
        "changeme",
        "REPLACE-ME",
        "update_me",
        "PLACEHOLDER",
        "YOUR_PASSWORD",
        "your-api-key",
        "xxxxxxxx",
    ],
)
def test_placeholders(value):
    assert is_placeholder(value)


@pytest.mark.parametrize(
    "value",
    [
        "password123",
        "ChangeMe123!",
        "Sup3rS3cret<x",
        "secret-token",
        "b@dP@$sW0rD",
        "MySecretPassword123",
        "xxxxxxx1",
        "dummy-value",
    ],
)
def test_values_that_are_not_placeholders(value):
    assert not is_placeholder(value)


def _placeholder(path):
    return (
        "MEDIUM",
        f"Resource property '{path}' has a placeholder credential; "
        "replace it before deploying.",
    )


@pytest.mark.parametrize("path", ["template.json", "template.yaml"])
def test_a_placeholder_credential_is_medium_and_a_real_one_stays_critical(path):
    template = {
        "Parameters": {
            "AdminPassword": {"Type": "String", "Default": "<CHANGE_ME>", "NoEcho": "true"},
            "DBPassword": {"Type": "String", "Default": "changeme123", "NoEcho": "true"},
        },
        "Resources": {
            "Placeholder": {
                "Type": "AWS::RDS::DBInstance",
                "Properties": {"MasterUserPassword": "<PASSWORD_UPDATE_ME>"},
            },
            "Real": {
                "Type": "AWS::RDS::DBInstance",
                "Properties": {"MasterUserPassword": "ChangeMe123!"},
            },
        },
    }
    assert _cfn_s001(template, path) == [
        _hardcoded("Resources.Real.Properties.MasterUserPassword"),
        ("HIGH", "Parameter 'DBPassword' has hardcoded default value."),
        ("MEDIUM", "Parameter 'AdminPassword' has a placeholder default value."),
        _placeholder("Resources.Placeholder.Properties.MasterUserPassword"),
    ]


def test_a_critical_pattern_next_to_a_placeholder_is_still_critical():
    template = {
        "Resources": {
            "Fn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {
                    "Environment": {"Variables": {"API_TOKEN": "<AKIAIOSFODNN7EXAMPLE>"}},
                },
            }
        }
    }
    severities = sorted(severity for severity, _ in _cfn_s001(template, "t.json"))
    assert severities == ["CRITICAL", "MEDIUM"]
