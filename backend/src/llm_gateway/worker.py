"""Project validated outbox metadata into SQL and a replayable S3 archive."""
# ruff: noqa: N803 -- AWS SDK keyword names are part of its wire API.

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Literal,
    NotRequired,
    Protocol,
    TypedDict,
    assert_never,
    overload,
)

import psycopg
from boto3.session import Session
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
)

from llm_gateway.dsql import StorageConflictError, UsageStore, iam_connection
from llm_gateway.dsql_models import AuditEvent, UsageEvent

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from mypy_boto3_dynamodb.client import DynamoDBClient

    from llm_gateway.dsql import Connection
    from llm_gateway.relay import BatchFailure, BatchResult


class ArchiveObject(TypedDict):
    """Listed S3 object identity."""

    Key: str


class ArchivePage(TypedDict):
    """One bounded S3 listing page."""

    Contents: NotRequired[list[ArchiveObject]]
    NextContinuationToken: NotRequired[str]


class Archive(Protocol):
    """The SDK wire surface required for deterministic immutable archives."""

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str
    ) -> JsonValue:
        """Write metadata bytes."""
        ...

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, **kwargs: str
    ) -> ArchivePage:
        """List unresolved objects for one attempt."""
        ...

    def copy_object(
        self, *, Bucket: str, Key: str, CopySource: dict[str, str]
    ) -> JsonValue:
        """Copy metadata before permitting expiration."""
        ...

    def delete_object(self, *, Bucket: str, Key: str) -> JsonValue:
        """Remove an already archived unresolved object."""
        ...


class Signer(Protocol):
    """Short-lived IAM database token signer."""

    def generate_db_connect_auth_token(self, *, Hostname: str) -> str:
        """Sign a fresh non-admin connection."""
        ...


class WorkerSession(Protocol):
    """Only projection AWS services are available to composition."""

    @overload
    def client(self, service_name: Literal["dynamodb"]) -> DynamoDBClient: ...
    @overload
    def client(self, service_name: Literal["s3"]) -> Archive: ...
    @overload
    def client(self, service_name: Literal["dsql"]) -> Signer: ...


class QueueRecord(BaseModel):
    """One SQS delivery."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    message_id: str = Field(alias="messageId")
    body: str


class QueueBatch(BaseModel):
    """SQS Lambda invocation envelope."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    Records: list[QueueRecord]


@dataclass(frozen=True, slots=True)
class Projection:
    """A batch-scoped SQL connection and fresh AWS clients."""

    store: UsageStore
    client: DynamoDBClient
    archive: Archive
    table: str
    bucket: str

    def read_attempt(self, attempt_id: str) -> UsageEvent | None:
        """Strongly read the sole authoritative financial state."""
        item = self.client.get_item(
            TableName=self.table,
            ConsistentRead=True,
            Key={"pk": {"S": f"ATTEMPT#{attempt_id}"}, "sk": {"S": "META"}},
        ).get("Item", {})
        return (
            UsageEvent.model_validate_json(item["payload"].get("S", ""))
            if "payload" in item
            else None
        )

    def write(self, payload: str) -> None:
        """Reject forged outbox payloads before projecting either sink."""
        event = TypeAdapter(UsageEvent | AuditEvent).validate_json(payload)
        item = self.client.get_item(
            TableName=self.table,
            ConsistentRead=True,
            Key={"pk": {"S": f"OUTBOX#{event.event_id}"}, "sk": {"S": "META"}},
        ).get("Item", {})
        original = item.get("payload", {}).get("S", "")
        if (
            not original
            or TypeAdapter(UsageEvent | AuditEvent).validate_json(original) != event
        ):
            message = "outbox payload conflict"
            raise StorageConflictError(message)
        body = event.model_dump_json(by_alias=True, exclude_unset=True).encode()
        match event:
            case UsageEvent():
                current = self.read_attempt(event.attempt_id)
                if current is not None:
                    if current.status in {
                        "settled",
                        "released",
                    } and current.updated_at <= datetime.now(UTC) - timedelta(days=90):
                        message = "terminal retention elapsed; investigate delivery"
                        raise StorageConflictError(message)
                    # Historical deliveries cannot resurrect obsolete financial state.
                    _ = self.store.put_usage(current)
                prefix = f"{event.org_id}/{event.attempt_id}/"
                key = f"unresolved/{prefix}{event.revision}/{event.event_id}.json"
                _ = self.archive.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=body,
                    ContentType="application/json",
                )
                # Read after Put: a concurrent terminal mover cannot miss a late write.
                current = self.read_attempt(event.attempt_id)
                if current is None:
                    message = "attempt expired or missing; archive remains unresolved"
                    raise StorageConflictError(message)
                if current.status in {"settled", "released"}:
                    self.resolve_archive(prefix)
            case AuditEvent():
                _ = self.store.put_audit(event)
                _ = self.archive.put_object(
                    Bucket=self.bucket,
                    Key=f"audit/{event.org_id}/{event.event_id}.json",
                    Body=body,
                    ContentType="application/json",
                )
                self.expire_outbox(event.event_id)
            case _:
                assert_never(event)

    def resolve_archive(self, prefix: str) -> None:
        """Copy before delete; replay recovers either operation independently."""
        continuation: dict[str, str] = {}
        while True:
            page = self.archive.list_objects_v2(
                Bucket=self.bucket, Prefix=f"unresolved/{prefix}", **continuation
            )
            for item in page.get("Contents", []):
                key = item["Key"]
                try:
                    _ = self.archive.copy_object(
                        Bucket=self.bucket,
                        Key=key.replace("unresolved/", "terminal/", 1),
                        CopySource={"Bucket": self.bucket, "Key": key},
                    )
                except ClientError as error:
                    if error.response.get("Error", {}).get("Code") != "NoSuchKey":
                        raise
                    # Another successful mover already copied and deleted this key.
                else:
                    _ = self.archive.delete_object(Bucket=self.bucket, Key=key)
                self.expire_outbox(key.rsplit("/", 1)[1].removesuffix(".json"))
            token = page.get("NextContinuationToken")
            if token is None:
                return
            continuation = {"ContinuationToken": token}

    def expire_outbox(self, event_id: str) -> None:
        """Only sink-complete delivered records acquire retention TTL."""
        try:
            _ = self.client.update_item(
                TableName=self.table,
                Key={"pk": {"S": f"OUTBOX#{event_id}"}, "sk": {"S": "META"}},
                UpdateExpression="SET ttlEpochSeconds=:ttl",
                ConditionExpression="#status=:sent",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":sent": {"S": "DELIVERED"},
                    ":ttl": {
                        "N": str(
                            int((datetime.now(UTC) + timedelta(days=90)).timestamp())
                        )
                    },
                },
            )
        except self.client.exceptions.ConditionalCheckFailedException as error:
            message = "outbox delivery mark pending; retry after relay completes"
            raise StorageConflictError(message) from error


def database(session: WorkerSession) -> AbstractContextManager[Connection]:
    """Share the fixed worker role and fresh IAM signer with scheduled retention."""
    endpoint = os.environ["DSQL_ENDPOINT"]
    signer = session.client("dsql")
    return iam_connection(
        endpoint,
        "gateway_worker",
        lambda: signer.generate_db_connect_auth_token(Hostname=endpoint),
    )


def process(batch: QueueBatch, session: WorkerSession) -> BatchResult:
    """Process independent deliveries with one short-lived SQL connection."""
    failures: list[BatchFailure] = []
    try:
        with database(session) as connection:
            projection = Projection(
                UsageStore(connection),
                session.client("dynamodb"),
                session.client("s3"),
                os.environ["LEDGER_TABLE"],
                os.environ["ARCHIVE_BUCKET"],
            )
            for record in batch.Records:
                try:
                    projection.write(record.body)
                except (
                    BotoCoreError,
                    ClientError,
                    psycopg.Error,
                    StorageConflictError,
                    ValidationError,
                ):
                    failures.append({"itemIdentifier": record.message_id})
    except (BotoCoreError, ClientError, psycopg.Error):
        return {
            "batchItemFailures": [
                {"itemIdentifier": r.message_id} for r in batch.Records
            ]
        }
    return {"batchItemFailures": failures}


def handler(event: JsonValue, _context: JsonValue) -> BatchResult:
    """Acknowledge only records whose SQL and archive writes both completed."""
    return process(QueueBatch.model_validate(event), Session())
