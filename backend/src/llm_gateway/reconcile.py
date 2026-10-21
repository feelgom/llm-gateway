"""Recover pending deliveries and stale leases without inferring unknown charges."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, assert_never, overload

from boto3.session import Session
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import TypeAdapter, ValidationError

from llm_gateway.auth import Authority
from llm_gateway.dsql import StorageConflictError, UsageStore
from llm_gateway.dsql_models import UsageEvent, UTCDateTime
from llm_gateway.entities import AccessDeniedError
from llm_gateway.events import Transition
from llm_gateway.ledger import Ledger
from llm_gateway.relay import PipelineSession, composition
from llm_gateway.worker import database

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from pydantic import JsonValue

    from llm_gateway.relay import Queue


class MetricDimension(TypedDict):
    """Fixed project dimension; no tenant or request identities."""

    Name: Literal["Project"]
    Value: Literal["llm-gateway"]


class PendingMetric(TypedDict):
    """CloudWatch's seconds-valued remaining outbox age."""

    MetricName: Literal["PendingOutboxAgeSeconds"]
    Unit: Literal["Seconds"]
    Value: float
    Dimensions: list[MetricDimension]


class Metrics(Protocol):
    """Narrow the installed CloudWatch SDK operation without another dependency."""

    def put_metric_data(
        self,
        *,
        Namespace: str,  # noqa: N803 - SDK names
        MetricData: list[PendingMetric],  # noqa: N803 - SDK names
    ) -> JsonValue:
        """Publish the observed backlog, propagating service failures."""
        ...


class RecoverySession(PipelineSession, Protocol):
    """Recovery additionally publishes one fixed project metric."""

    @overload
    def client(self, service_name: Literal["dynamodb"]) -> DynamoDBClient: ...
    @overload
    def client(self, service_name: Literal["sqs"]) -> Queue: ...
    @overload
    def client(self, service_name: Literal["cloudwatch"]) -> Metrics: ...


def recover_attempt(ledger: Ledger, candidate: UsageEvent, now: datetime) -> None:
    """Fence stale observations with the shared atomic financial transition."""
    if now - candidate.created_at < timedelta(seconds=960):
        return
    match candidate.status:
        case "reserved":
            change = Transition(status="released")
        case "dispatched":
            change = Transition(status="unknown")
        case "unknown" | "settled" | "released":
            return
        case _:
            assert_never(candidate.status)
    try:
        _ = ledger.transition(
            candidate.attempt_id, change, now, expected_revision=candidate.revision
        )
    except AccessDeniedError as error:
        if error.status != HTTPStatus.CONFLICT:
            raise
        # A concurrent dispatch/settlement won; the next scan reads its new state.


def reclaim_permits(client: DynamoDBClient, table: str, now: datetime) -> None:
    """Expired leases can only be removed for the exact observed owner."""
    for slot in range(3):
        for page in client.get_paginator("query").paginate(
            TableName=table,
            ConsistentRead=True,
            KeyConditionExpression="pk=:pk AND begins_with(sk,:permit)",
            ExpressionAttributeValues={
                ":pk": {"S": f"SLOT#{slot}"},
                ":permit": {"S": "PERMIT#"},
            },
        ):
            for item in page.get("Items", []):
                if int(item["expiresAt"].get("N", "0")) > int(now.timestamp()):
                    continue
                try:
                    _ = client.delete_item(
                        TableName=table,
                        Key={"pk": item["pk"], "sk": item["sk"]},
                        ConditionExpression=(
                            "generation=:g AND requestId=:r "
                            "AND attemptId=:a AND expiresAt=:e"
                        ),
                        ExpressionAttributeValues={
                            ":g": item["generation"],
                            ":r": item["requestId"],
                            ":a": item["attemptId"],
                            ":e": item["expiresAt"],
                        },
                    )
                except client.exceptions.ConditionalCheckFailedException:
                    continue


def recover(session: RecoverySession) -> bool:
    """Recover DynamoDB state using invocation-scoped clients."""
    relay = composition(session)
    client = relay.client
    ledger = Ledger(
        client,
        Authority(session.resource("dynamodb").Table(os.environ["CONTROL_TABLE"])),
        relay.table,
    )
    now = datetime.now(UTC)
    for page in client.get_paginator("query").paginate(
        TableName=relay.table,
        IndexName="unfinished-attempts",
        KeyConditionExpression="unfinishedPk=:unfinished",
        ExpressionAttributeValues={":unfinished": {"S": "UNFINISHED"}},
    ):
        for item in page.get("Items", []):
            recover_attempt(
                ledger,
                UsageEvent.model_validate_json(item["payload"].get("S", "")),
                now,
            )
    reclaim_permits(client, os.environ["POOL_TABLE"], now)
    delivered = True
    oldest_age = 0.0
    for page in client.get_paginator("query").paginate(
        TableName=relay.table,
        IndexName="pending-outbox",
        KeyConditionExpression="pendingPk=:pending",
        ExpressionAttributeValues={":pending": {"S": "PENDING"}},
    ):
        for item in page.get("Items", []):
            try:
                relay.deliver(item["pk"].get("S", ""))
            except (BotoCoreError, ClientError, ValidationError, ValueError):
                delivered = False
            # GSI may lag delivery; only authoritative remaining PENDING contributes.
            current = client.get_item(
                TableName=relay.table,
                ConsistentRead=True,
                Key={"pk": item["pk"], "sk": item["sk"]},
            ).get("Item", {})
            if current.get("status", {}).get("S") == "PENDING":
                created_at = TypeAdapter(UTCDateTime).validate_python(
                    current["pendingSk"].get("S", "").split("#", 1)[0]
                )
                oldest_age = max(oldest_age, (now - created_at).total_seconds())
    _ = session.client("cloudwatch").put_metric_data(
        Namespace="LLMGateway",
        MetricData=[
            {
                "MetricName": "PendingOutboxAgeSeconds",
                "Unit": "Seconds",
                "Dimensions": [{"Name": "Project", "Value": "llm-gateway"}],
                "Value": oldest_age,
            }
        ],
    )
    return delivered


def handler(_event: JsonValue, _context: JsonValue) -> None:
    """EventBridge invokes every five minutes; failures stay durable for retry."""
    delivered = recover(Session())
    with database(Session()) as connection:
        UsageStore(connection).prune(datetime.now(UTC))
    if not delivered:
        message = "pending delivery failures require retry"
        raise StorageConflictError(message)
