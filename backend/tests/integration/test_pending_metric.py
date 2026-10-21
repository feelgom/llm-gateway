"""Real DynamoDB pending age with the installed CloudWatch SDK wire contract."""

import json
import os
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from typing import TypedDict

import boto3
import pytest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber
from mypy_boto3_dynamodb.type_defs import QueryInputTypeDef
from pydantic import JsonValue

from llm_gateway import reconcile
from llm_gateway.dsql import StorageConflictError, UsageStore
from llm_gateway.relay import Relay
from tests.integration import dsql_fixture, gateway_fixture, pipeline_fixture
from tests.integration.pipeline_fixture import Pipeline
from tests.integration.test_dsql import usage

database_url = dsql_fixture.database_url
connection = dsql_fixture.connection
database_endpoint = gateway_fixture.database_endpoint
pipeline = pipeline_fixture.pipeline


class MetricRequest(TypedDict):
    Namespace: str
    MetricData: list[reconcile.PendingMetric]


type MetricsResult = tuple[Stubber, list[MetricRequest]]


@pytest.fixture
def metrics(
    pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Generator[MetricsResult]:
    session = boto3.Session()
    cloudwatch = session.client("cloudwatch")
    original = session.client
    payloads = []
    pending_queries: list[str] = []

    def paginate(params: QueryInputTypeDef, **_kwargs: JsonValue) -> None:
        if params.get("IndexName") == "pending-outbox":
            params["Limit"] = 1
            pending_queries.append("pending-outbox")

    def client(service_name: str, **kwargs: str | bool | Config | None) -> BaseClient:
        result = (
            cloudwatch
            if service_name == "cloudwatch"
            else original(service_name, **kwargs)
        )
        if service_name == "dynamodb":
            result.meta.events.register(
                "before-parameter-build.dynamodb.Query", paginate
            )
        return result

    def capture(params: MetricRequest, **_kwargs: JsonValue) -> None:
        payloads.append(params)

    cloudwatch.meta.events.register(
        "before-parameter-build.cloudwatch.PutMetricData", capture
    )
    monkeypatch.setattr(session, "client", client)
    monkeypatch.setattr(reconcile, "Session", lambda: session)
    with Stubber(cloudwatch) as stubber:
        yield stubber, payloads
        stubber.assert_no_pending_responses()
    cloudwatch.close()
    if directory := os.environ.get("PIPELINE_TEST_EVIDENCE"):
        (Path(directory) / (request.node.name + "-metric.json")).write_text(
            json.dumps(
                {"metricRequests": payloads, "pendingQueryPages": len(pending_queries)},
                indent=2,
            )
        )


def expected() -> MetricRequest:
    return {
        "Namespace": "LLMGateway",
        "MetricData": [
            {
                "MetricName": "PendingOutboxAgeSeconds",
                "Unit": "Seconds",
                "Value": ANY,
                "Dimensions": [{"Name": "Project", "Value": "llm-gateway"}],
            }
        ],
    }


@pytest.mark.parametrize("poison", [False, True])
def test_pending_older_than_day_is_reported(
    pipeline: Pipeline, metrics: MetricsResult, *, poison: bool
) -> None:
    # Given: a day-old pending event cannot be delivered, including invalid payload.
    fixture, _, wire, _, reserve, _, now = pipeline
    for days in (3, 2):
        event = reserve(f"age{days}")
        fixture.ledger.update_item(
            Key={"pk": "OUTBOX#" + event.event_id, "sk": "META"},
            UpdateExpression="SET pendingSk=:age"
            + (", payload=:bad" if poison else ""),
            ExpressionAttributeValues={
                ":age": (now - timedelta(days=days)).isoformat() + "#" + event.event_id
            }
            | ({":bad": "{}"} if poison else {}),
        )
    wire.fail = "send"
    stubber, payloads = metrics
    stubber.add_response("put_metric_data", {}, expected())
    # When: recovery reports its actual remaining backlog then fails for retry.
    with pytest.raises(StorageConflictError, match="retry"):
        reconcile.handler({}, None)
    # Then: metadata-only dimensions and a real >24h age survive poison/send failures.
    assert 259200 <= payloads[0]["MetricData"][0]["Value"] < 259260


@pytest.mark.parametrize("pending", [False, True])
def test_successful_relay_reports_zero(
    pipeline: Pipeline, metrics: MetricsResult, *, pending: bool
) -> None:
    # Given: a valid pending event can be delivered normally.
    _, _, wire, _, reserve, _, _ = pipeline
    if pending:
        reserve()
    stubber, payloads = metrics
    stubber.add_response("put_metric_data", {}, expected())
    # When: the public recovery invocation completes.
    reconcile.handler({}, None)
    # Then: delivered candidates do not leave a stale positive pending metric.
    assert len(wire.messages) == int(pending)
    assert payloads[0]["MetricData"][0]["Value"] == 0


def test_query_failure_never_reports_false_zero(
    pipeline: Pipeline, metrics: MetricsResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: the pending GSI query itself fails against real DynamoDB Local.
    original = reconcile.composition

    def missing_index(params: QueryInputTypeDef, **_kwargs: JsonValue) -> None:
        if params.get("IndexName") == "pending-outbox":
            params["IndexName"] = "missing-index"

    def composition(session: reconcile.RecoverySession) -> Relay:
        relay = original(session)
        relay.client.meta.events.register(
            "before-parameter-build.dynamodb.Query", missing_index
        )
        return relay

    monkeypatch.setattr(reconcile, "composition", composition)
    _, payloads = metrics
    # When: DynamoDB rejects the scheduled query.
    with pytest.raises(ClientError):
        reconcile.handler({}, None)
    # Then: no successful metric request claims an empty backlog.
    assert not payloads


def test_metric_publish_failure_is_invocation_failure(
    pipeline: Pipeline, metrics: MetricsResult
) -> None:
    # Given: the installed CloudWatch SDK receives a service error.
    stubber, _ = metrics
    stubber.add_client_error(
        "put_metric_data",
        service_error_code="InternalServiceError",
        expected_params=expected(),
    )
    # When: even an empty backlog cannot publish its metric.
    with pytest.raises(ClientError):
        reconcile.handler({}, None)
    # Then: the exception escapes to Lambda's error/retry boundary.


def test_http_metric_preserves_scheduled_retention(pipeline: Pipeline) -> None:
    # Given: an expired SQL terminal row and the actual local CloudWatch HTTP sink.
    _, _, wire, connection, _, _, now = pipeline
    old = (now - timedelta(days=91)).isoformat()
    UsageStore(connection).put_usage(usage(createdAt=old, updatedAt=old))
    # When: scheduled reconciliation publishes over SDK HTTP then prunes SQL.
    reconcile.handler({}, None)
    # Then: telemetry does not prevent retention and the wire receives safe metadata.
    assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (0,)
    assert wire.metrics == [
        {
            "Namespace": "LLMGateway",
            "MetricData": [
                {
                    "MetricName": "PendingOutboxAgeSeconds",
                    "Unit": "Seconds",
                    "Value": 0.0,
                    "Dimensions": [{"Name": "Project", "Value": "llm-gateway"}],
                }
            ],
        }
    ]
