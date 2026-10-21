"""Synthetic owner and secrets-redacted real HTTP fixture for minimum admin QA."""

import importlib
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from botocore.stub import Stubber
from jsonschema import Draft202012Validator

from llm_gateway.admin_models import KeyCreated
from llm_gateway.admin_seed import seed_playground
from llm_gateway.auth import Identity
from llm_gateway.budget import BalanceChange, Budgets, bucket_key
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.entities import UserSub
from llm_gateway.events import attempt_put
from tests.model_receipt import model_config

ROOT = Path(__file__).resolve().parents[3]
API = "/admin/organizations/org"
sys.path.insert(0, str(ROOT))
admin_fixture = importlib.import_module("qa.admin_fixture")
Fixture = admin_fixture.Fixture


def persist_unknown(state: Fixture, event: UsageEvent) -> None:
    budgets = Budgets(state.client, "ledger")
    writes = [attempt_put("ledger", event, 0)]
    writes.extend(
        budgets.change(
            "ORG#org",
            bucket_key(scope, subject, event.billing_month),
            BalanceChange(100, 0),
        )
        for scope, subject in (
            ("organization", "org"),
            ("team", "team"),
            ("key", "key"),
        )
    )
    state.client.transact_write_items(TransactItems=writes)


@pytest.fixture
def playground(tmp_path: Path) -> Iterator[Fixture]:
    with admin_fixture.fixture(tmp_path) as state:
        state.initialize()
        for _ in range(2):
            seed_playground(
                state.store,
                Identity(UserSub("owner")),
                model_config(tmp_path / "seed"),
                org_id="org",
            )
        state.request(
            "POST",
            API + "/members",
            201,
            json={
                "userSub": "member",
                "role": "member",
                "teamMemberships": [{"teamId": "playground", "isAdmin": False}],
            },
        )
        yield state


def issue(state: Fixture) -> KeyCreated:
    body = {
        "teamId": "playground",
        "ownerUserSub": "owner",
        "name": "Synthetic key",
        "allowedModels": ["gemini-default"],
        "expiresAt": (datetime.now(UTC) + timedelta(days=1))
        .isoformat()
        .replace("+00:00", "Z"),
        "policyVersion": 1,
        "expectedVersion": 2,
    }
    response = state.http.post(
        API + "/keys",
        json=body,
        headers={"Authorization": f"Bearer {state.token('owner')}"},
    )
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    created = response.json()
    errors = Draft202012Validator(
        state.contract | {"$ref": "#/components/schemas/KeyCreated"}
    ).iter_errors(created)
    assert [list(error.path) for error in errors] == []
    key = KeyCreated.model_validate(created)
    state.requests.append(
        {
            "method": "POST",
            "path": API + "/keys",
            "status": 201,
            "body": key.model_dump(mode="json", by_alias=True, exclude={"secret"}),
            "secret": "omitted",
        }
    )
    assert key.secret not in json.dumps(state.client.scan(TableName="control")["Items"])
    assert key.secret not in json.dumps(state.client.scan(TableName="ledger")["Items"])
    return key


def operator_cli(state: Fixture, arguments: list[str]) -> None:
    """Stub only AWS identity metadata; operator domain writes use real local DDB."""
    setup = importlib.import_module("bootstrap")
    session = boto3.Session(
        aws_access_key_id="synthetic",
        aws_secret_access_key="synthetic",  # noqa: S106
        region_name="ap-northeast-1",
    )
    sts = session.client("sts")
    cognito = session.client("cognito-idp")
    with Stubber(sts) as identity, Stubber(cognito) as directory:
        identity.add_response(
            "get_caller_identity",
            {
                "Account": "111122223333",
                "Arn": "arn:aws:iam::111122223333:user/synthetic",
                "UserId": "synthetic",
            },
        )
        directory.add_response(
            "list_users",
            {
                "Users": [
                    {"Enabled": True, "Attributes": [{"Name": "sub", "Value": "owner"}]}
                ]
            },
            {
                "UserPoolId": "ap-northeast-1_synthetic",
                "Filter": 'sub = "owner"',
                "Limit": 2,
            },
        )
        with (
            patch.object(setup.boto3, "Session", return_value=session),
            patch.object(
                session,
                "client",
                side_effect={
                    "sts": sts,
                    "cognito-idp": cognito,
                    "dynamodb": state.client,
                }.__getitem__,
            ),
            patch.object(session, "resource", return_value=state.resource),
        ):
            setup.main(
                [
                    *arguments,
                    "--org-id",
                    "org",
                    "--owner-sub",
                    "owner",
                    "--user-pool-id",
                    "ap-northeast-1_synthetic",
                    "--control-table",
                    "control",
                    "--ledger-table",
                    "ledger",
                ]
            )
        identity.assert_no_pending_responses()
        directory.assert_no_pending_responses()
