"""AwsClient: a failed AWS call returns no groups and says why in the log."""

import logging
from unittest.mock import MagicMock

import pytest

from hefesto.analyzers.cloud.drift import aws_client


class _FakeClientError(Exception):
    pass


@pytest.fixture
def client(monkeypatch):
    # boto3 is optional; stand in for it so the call path runs.
    monkeypatch.setattr(aws_client, "boto3", object())
    monkeypatch.setattr(aws_client, "ClientError", _FakeClientError)
    session = MagicMock()
    return aws_client.AwsClient(region="us-east-1", credentials=session), session


@pytest.mark.parametrize(
    "error, text",
    [
        (_FakeClientError("AccessDenied"), "AccessDenied"),
        (RuntimeError("endpoint unreachable"), "endpoint unreachable"),
    ],
)
def test_failed_call_returns_no_groups_and_logs_a_warning(client, caplog, error, text):
    aws, session = client
    session.client.return_value.describe_security_groups.side_effect = error
    with caplog.at_level(logging.WARNING, logger=aws_client.__name__):
        assert aws.get_security_groups(group_ids=["sg-1"]) == []
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert text in caplog.records[0].getMessage()


def test_successful_call_logs_nothing(client, caplog):
    aws, session = client
    session.client.return_value.describe_security_groups.return_value = {
        "SecurityGroups": [{"GroupId": "sg-1"}]
    }
    with caplog.at_level(logging.WARNING, logger=aws_client.__name__):
        assert aws.get_security_groups(group_ids=["sg-1"]) == [{"GroupId": "sg-1"}]
    assert caplog.records == []
