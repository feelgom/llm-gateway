"""Resolve a smoke request through the existing idempotency and ledger contracts."""
# ruff: noqa: INP001 - existing QA namespace

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING

from qa.paid_guard import GuardError

from llm_gateway.auth import key_digest
from llm_gateway.dsql_models import UsageEvent

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from qa.cloud_http import CallMetadata


@dataclass(frozen=True, slots=True)
class LedgerCheck:
    """Strong reads prove identity and native settlement without another dispatch."""

    client: DynamoDBClient
    table: str
    key: str = field(repr=False)

    def read(self, metadata: CallMetadata) -> UsageEvent:
        """Reject absent, stale or unconfirmed metadata from strongly read rows."""
        identity = sha256(
            f"{key_digest(self.key)}:{metadata.call_id}".encode()
        ).hexdigest()
        pointer = self.client.get_item(
            TableName=self.table,
            Key={"pk": {"S": f"IDEMPOTENCY#{identity}"}, "sk": {"S": "META"}},
            ConsistentRead=True,
        ).get("Item", {})
        attempt_id = pointer.get("attemptId", {}).get("S", "")
        if not attempt_id:
            raise GuardError(code="missing_attempt_metadata")
        row = self.client.get_item(
            TableName=self.table,
            Key={"pk": {"S": f"ATTEMPT#{attempt_id}"}, "sk": {"S": "META"}},
            ConsistentRead=True,
        ).get("Item", {})
        event = UsageEvent.model_validate_json(row.get("payload", {}).get("S", ""))
        if (
            event.request_id != str(metadata.request_id)
            or event.attempt_id != attempt_id
        ):
            raise GuardError(code="request_attempt_mismatch")
        if (
            event.status != "settled"
            or event.confidence != "confirmed"
            or event.known_cost is None
            or event.tokens.input is None
            or event.tokens.output is None
        ):
            raise GuardError(code="native_settlement_unconfirmed")
        if event.provider != "gemini" or event.model != "gemini-default":
            raise GuardError(code="ledger_model_mismatch")
        return event
