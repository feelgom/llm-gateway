"""Synthetic authority and policy records for real gateway HTTP scenarios."""

import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import boto3

if TYPE_CHECKING:
    import httpx

from llm_gateway.auth import issue_key
from llm_gateway.entities import Key
from llm_gateway.lifecycle import Lifecycle
from tests.unit.test_usage_settlement import gemini_call


class GatewayFixture:
    """Mutable synthetic policies and permit identities for real surface scenarios."""

    def __init__(self, endpoint: str) -> None:
        self.session = boto3.Session(
            aws_access_key_id="synthetic",
            aws_secret_access_key="synthetic",  # noqa: S106 - DynamoDB Local only
            region_name="ap-northeast-1",
        )
        self.database = self.session.resource("dynamodb", endpoint_url=endpoint)
        self.tables = {}
        for kind in ("control", "ledger", "pool"):
            self.tables[kind] = self.database.create_table(
                TableName=kind + uuid4().hex,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[
                    {"AttributeName": "pk", "KeyType": "HASH"},
                    {"AttributeName": "sk", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "pk", "AttributeType": "S"},
                    {"AttributeName": "sk", "AttributeType": "S"},
                ],
            )
        self.control, self.ledger, self.pool = (
            self.tables[k] for k in ("control", "ledger", "pool")
        )
        self.lifecycle = Lifecycle()
        self.generation = str(uuid4())
        self.pool.put_item(
            Item={
                "pk": "SLOT#0",
                "sk": "META",
                "generation": self.generation,
                "status": "provisioning",
                "expiresAt": int(time.time()) + 28800,
            }
        )
        self.control.put_item(
            Item={
                "pk": "ORG#fixture",
                "sk": "META",
                "orgId": "fixture",
                "name": "Fixture",
                "enabled": True,
                "version": 1,
                "ownerCount": 1,
            }
        )
        self.control.put_item(
            Item={
                "pk": "ORG#fixture",
                "sk": "TEAM#team",
                "orgId": "fixture",
                "teamId": "team",
                "name": "Fixture",
                "enabled": True,
                "version": 1,
            }
        )
        self.control.put_item(
            Item={
                "pk": "ORG#fixture",
                "sk": "MEMBER#user",
                "orgId": "fixture",
                "userSub": "user",
                "role": "owner",
                "enabled": True,
                "version": 1,
                "teamMemberships": [
                    {"teamId": "team", "enabled": True, "isAdmin": False, "version": 1}
                ],
            }
        )
        issued = issue_key(
            Key.model_validate(
                {
                    "keyId": "key",
                    "orgId": "fixture",
                    "teamId": "team",
                    "ownerUserSub": "user",
                    "name": "Fixture",
                    "allowedModels": ["fixture"],
                    "expiresAt": "2099-01-01T00:00:00Z",
                    "enabled": True,
                    "policyVersion": 1,
                    "version": 1,
                }
            )
        )
        self.key = issued.secret
        self.control.put_item(
            Item={
                "pk": f"KEY#{issued.record.digest}",
                "sk": "META",
                **issued.record.model_dump(mode="json", by_alias=True),
            }
        )
        model = gemini_call().model_snapshot
        assert model is not None
        assert model.verification is not None
        model = model.model_copy(update={"org_id": "fixture"})
        model = model.model_copy(
            update={
                "verification": model.verification.model_copy(
                    update={
                        "verified_at": datetime.now(UTC) - timedelta(days=1),
                        "valid_until": datetime.now(UTC) + timedelta(days=1),
                    }
                )
            }
        )
        model = model.model_copy(
            update={
                "verification": model.verification.model_copy(
                    update={"fingerprint": model.fingerprint()}
                )
            }
        )
        self.control.put_item(
            Item={
                "pk": "ORG#fixture",
                "sk": "MODEL#fixture",
                **model.model_dump(mode="json", by_alias=True),
            }
        )
        self.model = model
        for scope, subject in (
            ("organization", "fixture"),
            ("team", "team"),
            ("key", "key"),
        ):
            self.control.put_item(
                Item={
                    "pk": "ORG#fixture",
                    "sk": f"POLICY#{scope}#{subject}",
                    "orgId": "fixture",
                    "scope": scope,
                    "subjectId": subject,
                    "monthlyBudgetMicrodollars": 10000000,
                    "rpm": 1000,
                    "version": 1,
                }
            )
        self.attempt_id = ""
        self.http: httpx.Client
        self.hooks_url: str

    def headers(self) -> dict[str, str]:
        self.attempt_id = str(uuid4())
        request_id = str(uuid4())
        self.pool.put_item(
            Item={
                "pk": "SLOT#0",
                "sk": "PERMIT#0",
                "generation": self.generation,
                "requestId": request_id,
                "attemptId": self.attempt_id,
                "expiresAt": int(time.time()) + 960,
            }
        )
        return {
            "authorization": "Bearer " + self.key.get_secret_value(),
            "x-gateway-slot": "0",
            "x-gateway-permit": "0",
            "x-gateway-generation": self.generation,
            "x-gateway-request-id": request_id,
            "x-gateway-attempt-id": self.attempt_id,
        }

    def attempt(self) -> dict[str, str | int | None]:
        item = self.ledger.get_item(
            Key={"pk": "ATTEMPT#" + self.attempt_id, "sk": "META"}, ConsistentRead=True
        ).get("Item")
        return json.loads(item["payload"]) if item else {}
