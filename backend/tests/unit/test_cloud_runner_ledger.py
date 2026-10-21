"""Installed SDK request validation and real domain parsing reject stale metadata."""

import sys
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import boto3
import pytest
from botocore.stub import Stubber

from llm_gateway.auth import key_digest
from llm_gateway.dsql_models import Tokens, UsageEvent

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa.cloud_http import CallMetadata  # noqa: E402
from qa.cloud_ledger import LedgerCheck  # noqa: E402
from qa.paid_guard import GuardError  # noqa: E402

KEY = "sk-gw-" + "a" * 43


def event_for(metadata: CallMetadata, attempt: str, mode: str) -> UsageEvent:
    return UsageEvent(
        schema_version=1,
        event_id=uuid4().hex,
        attempt_id=attempt,
        request_id=str(uuid4() if mode == "stale" else metadata.request_id),
        revision=3,
        org_id="qa",
        team_id="qa",
        key_id="key",
        user_id="qa",
        provider="gemini",
        model="gemini-default",
        price_version=1,
        tokens=Tokens(input=12, output=3, cache_read=0, cache_write=0, reasoning=0),
        known_cost=None if mode == "unknown" else 12,
        reserved_cost=568536,
        confidence="unknown" if mode == "unknown" else "confirmed",
        status="unknown" if mode == "unknown" else "settled",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        billing_month="2026-10",
        latency_ms=5,
        ttft_ms=None,
        error_code=None,
    )


@pytest.mark.parametrize("mode", ["settled", "stale", "unknown", "missing"])
def test_ledger_correlates_request_and_attempt_with_native_settlement(
    mode: str,
) -> None:
    # Given: installed SDK validates request/response shapes without AWS access.
    client = boto3.Session(
        region_name="ap-northeast-1",
        aws_access_key_id="fixture",
        aws_secret_access_key="fixture",  # noqa: S106 - SDK never contacts AWS
    ).client("dynamodb")
    metadata = CallMetadata(uuid4(), uuid4(), stream=False, tool_call=False)
    attempt = str(uuid4())
    event = event_for(metadata, attempt, mode)
    identity = sha256(f"{key_digest(KEY)}:{metadata.call_id}".encode()).hexdigest()
    with Stubber(client) as stub:
        stub.add_response(
            "get_item",
            {} if mode == "missing" else {"Item": {"attemptId": {"S": attempt}}},
            {
                "TableName": "ledger",
                "Key": {"pk": {"S": f"IDEMPOTENCY#{identity}"}, "sk": {"S": "META"}},
                "ConsistentRead": True,
            },
        )
        if mode != "missing":
            stub.add_response(
                "get_item",
                {"Item": {"payload": {"S": event.model_dump_json()}}},
                {
                    "TableName": "ledger",
                    "Key": {"pk": {"S": f"ATTEMPT#{attempt}"}, "sk": {"S": "META"}},
                    "ConsistentRead": True,
                },
            )
        # When / Then
        if mode == "settled":
            assert LedgerCheck(client, "ledger", KEY).read(metadata) == event
        else:
            with pytest.raises(GuardError):
                LedgerCheck(client, "ledger", KEY).read(metadata)
        stub.assert_no_pending_responses()
