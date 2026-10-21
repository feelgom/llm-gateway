"""Atomic management writes and strongly consistent partition queries."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from typing import TYPE_CHECKING

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from pydantic import JsonValue, TypeAdapter, ValidationError

from llm_gateway.admin_models import Page
from llm_gateway.auth import Authority
from llm_gateway.entities import AccessDeniedError, Record, VersionStamp
from llm_gateway.events import outbox_put

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_dynamodb.type_defs import (
        PutTypeDef,
        QueryInputTableQueryTypeDef,
        TransactWriteItemTypeDef,
    )

    from llm_gateway.dsql_models import AuditEvent


@dataclass(frozen=True, slots=True)
class Write:
    """A record replacement with its expected prior version (zero means absent)."""

    stamp: VersionStamp
    record: Record


class Cursor(Record):
    """Bind continuation to its queried partition and prefix."""

    pk: str
    prefix: str
    sk: str


@dataclass(frozen=True, slots=True)
class Query:
    """Bounded key-range read."""

    pk: str
    prefix: str
    limit: int = 50
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class Mutation:
    """One atomic state change plus its authority and audit trail."""

    writes: tuple[Write, ...]
    fences: tuple[VersionStamp, ...]
    audit: AuditEvent


@dataclass(frozen=True, slots=True)
class AdminStore:
    """The resource table reads; a separate low-level client serializes transactions."""

    table: Table
    client: DynamoDBClient
    ledger_table: str

    def commit(self, mutation: Mutation) -> None:
        """Fence each changed item once; audit failure rolls back all state writes."""
        serializer = TypeSerializer()
        operations: list[TransactWriteItemTypeDef] = []
        changed = {(w.stamp.pk, w.stamp.sk) for w in mutation.writes}
        fences = {(s.pk, s.sk): s for s in mutation.fences}
        for write in mutation.writes:
            stamp = write.stamp
            fence = fences.get((stamp.pk, stamp.sk))
            if fence is not None and fence.version != stamp.version:
                msg = "version_conflict"
                raise AccessDeniedError(msg, 409)
            item = TypeAdapter(dict[str, JsonValue]).validate_json(
                write.record.model_dump_json(by_alias=True)
            )
            item.update(pk=stamp.pk, sk=stamp.sk)
            put: PutTypeDef = {
                "TableName": self.table.name,
                "Item": {k: serializer.serialize(v) for k, v in item.items()},
                "ConditionExpression": "attribute_not_exists(pk)",
            }
            if stamp.version:
                put.update(
                    ConditionExpression="#v = :v",
                    ExpressionAttributeNames={"#v": "version"},
                    ExpressionAttributeValues={":v": {"N": str(stamp.version)}},
                )
            operations.append({"Put": put})
        operations.extend(
            {"ConditionCheck": stamp.condition(self.table.name)}
            for key, stamp in fences.items()
            if key not in changed
        )
        operations.append(outbox_put(self.ledger_table, mutation.audit))
        try:
            _ = self.client.transact_write_items(TransactItems=operations)
        except ClientError as error:
            if (
                error.response.get("Error", {}).get("Code")
                == "TransactionCanceledException"
            ):
                msg = "version_conflict"
                raise AccessDeniedError(msg, 409) from error
            raise

    def page[T: Record](self, query: Query, schema: type[T]) -> Page[T]:
        """Read only a known partition; never scan tenant data."""
        arguments: QueryInputTableQueryTypeDef = {
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
            "ExpressionAttributeValues": {":pk": query.pk, ":prefix": query.prefix},
            "ConsistentRead": True,
            "Limit": query.limit,
        }
        if query.cursor is not None:
            try:
                cursor = Cursor.model_validate_json(
                    base64.urlsafe_b64decode(query.cursor)
                )
            except (ValueError, binascii.Error, ValidationError) as error:
                msg = "invalid_cursor"
                raise AccessDeniedError(msg, 400) from error
            if cursor.pk != query.pk or cursor.prefix != query.prefix:
                msg = "invalid_cursor"
                raise AccessDeniedError(msg, 400)
            arguments["ExclusiveStartKey"] = {"pk": cursor.pk, "sk": cursor.sk}
        response = self.table.query(**arguments)
        records = tuple(
            schema.model_validate(
                {k: v for k, v in row.items() if k not in {"pk", "sk"}}
            )
            for row in response.get("Items", [])
        )
        last = response.get("LastEvaluatedKey")
        cursor = None
        if last:
            cursor = base64.urlsafe_b64encode(
                Cursor(pk=query.pk, prefix=query.prefix, sk=str(last["sk"]))
                .model_dump_json()
                .encode()
            ).decode()
        return Page(items=records, next_cursor=cursor)

    @property
    def authority(self) -> Authority:
        """Reuse the established current-authority reader."""
        return Authority(self.table)
