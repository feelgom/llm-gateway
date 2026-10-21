"""Deliver immutable outbox records before removing their pending index entry."""
# ruff: noqa: N803 -- AWS SDK keyword names are part of its wire API.

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Literal,
    Protocol,
    TypedDict,
    assert_never,
    overload,
)

from boto3.session import Session
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from llm_gateway.dsql_models import AuditEvent, UsageEvent

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef


class Queue(Protocol):
    """The only queue operation used by the outbox relay."""

    def send_message(self, *, QueueUrl: str, MessageBody: str) -> JsonValue:
        """Send the immutable event body."""
        ...


class PipelineSession(Protocol):
    """Keep the installed DynamoDB typing and narrow the untyped queue SDK."""

    @overload
    def client(self, service_name: Literal["dynamodb"]) -> DynamoDBClient: ...
    @overload
    def client(self, service_name: Literal["sqs"]) -> Queue: ...
    def resource(self, service_name: Literal["dynamodb"]) -> DynamoDBServiceResource:
        """Create the control-table resource."""
        ...


class BatchFailure(TypedDict):
    """Lambda partial-batch item identifier."""

    itemIdentifier: str


class BatchResult(TypedDict):
    """Lambda partial-batch acknowledgement."""

    batchItemFailures: list[BatchFailure]


class StreamData(BaseModel):
    """Only the stream key and sequence number enter the relay."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    Keys: dict[str, dict[str, str]]
    SequenceNumber: str


class StreamRecord(BaseModel):
    """One DynamoDB stream envelope."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    dynamodb: StreamData


class StreamBatch(BaseModel):
    """DynamoDB Lambda batch envelope."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    Records: list[StreamRecord]


@dataclass(frozen=True, slots=True)
class Relay:
    """Send-before-mark permits duplicates, never a lost pending record."""

    client: DynamoDBClient
    queue: Queue
    table: str
    queue_url: str

    def deliver(self, outbox_id: str) -> None:
        """Read authoritative payload, send it, then conditionally mark delivery."""
        key: dict[str, AttributeValueTypeDef] = {
            "pk": {"S": outbox_id},
            "sk": {"S": "META"},
        }
        item = self.client.get_item(
            TableName=self.table, Key=key, ConsistentRead=True
        ).get("Item")
        if item is None or item.get("status", {}).get("S") != "PENDING":
            return
        payload = item["payload"].get("S", "")
        kind = TypeAdapter(Literal["usage", "audit"]).validate_python(
            item["kind"].get("S")
        )
        match kind:
            case "usage":
                event = UsageEvent.model_validate_json(payload)
            case "audit":
                event = AuditEvent.model_validate_json(payload)
            case _:
                assert_never(kind)
        if key["pk"].get("S") != f"OUTBOX#{event.event_id}":
            message = "outbox identity mismatch"
            raise ValueError(message)
        _ = self.queue.send_message(QueueUrl=self.queue_url, MessageBody=payload)
        try:
            _ = self.client.update_item(
                TableName=self.table,
                Key=key,
                UpdateExpression="SET #status=:sent REMOVE pendingPk, pendingSk",
                ConditionExpression="#status=:pending AND payload=:payload",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":sent": {"S": "DELIVERED"},
                    ":pending": {"S": "PENDING"},
                    ":payload": {"S": payload},
                },
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            # Another relay already sent this immutable record.
            return


def composition(session: PipelineSession) -> Relay:
    """Create fresh clients per invocation; deployment controls all endpoints."""
    return Relay(
        session.client("dynamodb"),
        session.client("sqs"),
        os.environ["LEDGER_TABLE"],
        os.environ["USAGE_QUEUE_URL"],
    )


def handler(event: JsonValue, _context: JsonValue) -> BatchResult:
    """Return DynamoDB sequence numbers for independently failed deliveries."""
    batch = StreamBatch.model_validate(event)
    relay = composition(Session())
    failures: list[BatchFailure] = []
    for record in batch.Records:
        try:
            pk = record.dynamodb.Keys["pk"]["S"]
            if pk.startswith("OUTBOX#"):
                relay.deliver(pk)
        except (BotoCoreError, ClientError, ValidationError, ValueError, KeyError):
            failures.append({"itemIdentifier": record.dynamodb.SequenceNumber})
    return {"batchItemFailures": failures}
