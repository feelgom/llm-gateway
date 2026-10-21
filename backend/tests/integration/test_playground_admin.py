"""Real HTTP and DynamoDB Local admin contracts, without provider calls."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest
from pydantic import SecretStr

from llm_gateway.admin_seed import seed_playground, verified_model
from llm_gateway.auth import Identity
from llm_gateway.budget import BalanceChange, Budgets, billing_month, bucket_key
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.entities import AccessDeniedError, Membership, UserSub
from llm_gateway.events import attempt_put
from llm_gateway.providers import provider_call
from tests.integration import playground_admin_fixture, test_providers
from tests.integration.playground_admin_fixture import API, ROOT, Fixture, issue
from tests.model_receipt import model_config
from tests.unit import test_ledger
from tests.unit.test_usage_settlement import gemini_call

playground = playground_admin_fixture.playground
dispatched = test_ledger.dispatched
wire = test_providers.wire


def test_seed_key_lifecycle_configured_model_cross_org_stale(
    playground: Fixture,
) -> None:
    state = playground
    member = state.store.authority.read(("ORG#org", "MEMBER#owner"), Membership)
    assert member.version == 2
    assert len(member.team_memberships) == 1
    assert state.request("GET", API + "/balance")["limit"] == 0
    models = state.request("GET", API + "/models")
    assert models["items"][0]["alias"] == "gemini-default"
    assert "verification" not in models["items"][0]
    state.request("GET", "/admin/organizations/other/models", 403)
    key = issue(state)
    context = state.store.authority.virtual_key(key.secret, datetime.now(UTC))
    assert context.key.key_id == key.key_id
    listed = state.request("GET", API + "/keys")
    assert listed["items"] == [
        key.model_dump(mode="json", by_alias=True, exclude={"secret"})
    ]
    assert state.request("GET", API + "/keys", subject="member")["items"] == []
    body = key.model_dump(
        mode="json",
        by_alias=True,
        exclude={"key_id", "org_id", "enabled", "version", "secret"},
    ) | {"expectedVersion": 2}
    state.request("POST", API + "/keys", 409, json=body | {"expectedVersion": 1})
    state.request("POST", API + "/keys", 403, subject="member", json=body)
    state.request(
        "POST", API + "/keys", 400, json=body | {"expiresAt": "2000-01-01T00:00:00Z"}
    )
    state.request("POST", API + "/keys", 400, json=body | {"verification": {}})
    path = API + "/keys/" + key.key_id
    state.request("DELETE", path + "?expectedVersion=99", 409)
    state.request("DELETE", path + "?expectedVersion=1", 204)
    with pytest.raises(AccessDeniedError) as revoked:
        state.store.authority.virtual_key(key.secret, datetime.now(UTC))
    assert revoked.value.status == 401


def test_policy_preserves_used_reserved_and_key_version(playground: Fixture) -> None:
    state = playground
    policy = {
        "scope": "organization",
        "subjectId": "org",
        "monthlyBudgetMicrodollars": 100,
        "rpm": 60,
        "expectedVersion": 1,
    }
    state.request("PATCH", API + "/policies", 403, subject="member", json=policy)
    state.request("PATCH", API + "/policies", json=policy)
    state.request("PATCH", API + "/policies", 409, json=policy)
    budgets = Budgets(state.client, "ledger")
    month = billing_month(datetime.now(UTC))
    state.client.transact_write_items(
        TransactItems=[
            budgets.change(
                "ORG#org",
                bucket_key("organization", "org", month),
                BalanceChange(30, 20),
            )
        ]
    )
    state.request(
        "PATCH",
        API + "/policies",
        json=policy | {"expectedVersion": 2, "monthlyBudgetMicrodollars": 10},
    )
    balance = state.request("GET", API + "/balance")
    assert (balance["used"], balance["reserved"], balance["available"]) == (20, 30, -40)
    state.request(
        "PATCH",
        API + "/policies",
        json=policy
        | {"scope": "team", "subjectId": "playground", "monthlyBudgetMicrodollars": 75},
    )
    seed_playground(
        state.store,
        Identity(UserSub("owner")),
        model_config(state.evidence / "seed"),
        org_id="org",
    )
    policies = state.request("GET", API + "/policies")["items"]
    assert {p["scope"]: p["monthlyBudgetMicrodollars"] for p in policies} == {
        "organization": 10,
        "team": 75,
    }
    key = issue(state)
    key_policy = policy | {
        "scope": "key",
        "subjectId": key.key_id,
        "monthlyBudgetMicrodollars": 50,
    }
    key_bucket = bucket_key("key", key.key_id, month)
    state.client.transact_write_items(
        TransactItems=[budgets.change("ORG#org", key_bucket, BalanceChange(12, 7))]
    )
    state.request("PATCH", API + "/policies", json=key_policy)
    key_balance = budgets.read("ORG#org", key_bucket, None)
    assert (key_balance.used, key_balance.reserved, key_balance.limit) == (7, 12, 50)
    refreshed = state.store.authority.virtual_key(key.secret, datetime.now(UTC))
    assert refreshed.key.policy_version == 2
    assert refreshed.key.version == 2
    state.request("DELETE", API + "/keys/" + key.key_id + "?expectedVersion=1", 409)
    state.request("DELETE", API + "/keys/" + key.key_id + "?expectedVersion=2", 204)
    state.request(
        "PATCH", API + "/policies", 403, json=key_policy | {"expectedVersion": 2}
    )
    (state.evidence / "balance.json").write_text(json.dumps(balance, indent=2))


def test_old_unresolved_owner_resolve_denied_and_stale(
    playground: Fixture, dispatched: UsageEvent
) -> None:
    state = playground
    state.client.update_table(
        TableName="ledger",
        AttributeDefinitions=[
            {"AttributeName": "unfinishedPk", "AttributeType": "S"},
            {"AttributeName": "unfinishedSk", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexUpdates=[
            {
                "Create": {
                    "IndexName": "unfinished-attempts",
                    "KeySchema": [
                        {"AttributeName": "unfinishedPk", "KeyType": "HASH"},
                        {"AttributeName": "unfinishedSk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            }
        ],
    )
    old = datetime.now(UTC) - timedelta(days=120)
    unknown = dispatched.model_copy(
        update={
            "status": "unknown",
            "revision": 3,
            "created_at": old,
            "updated_at": old,
            "billing_month": billing_month(old),
        }
    )
    budgets = Budgets(state.client, "ledger")
    writes = [attempt_put("ledger", unknown, 0)]
    writes.extend(
        budgets.change(
            "ORG#org",
            bucket_key(scope, subject, unknown.billing_month),
            BalanceChange(100, 0),
        )
        for scope, subject in (
            ("organization", "org"),
            ("team", "team"),
            ("key", "key"),
        )
    )
    state.client.transact_write_items(TransactItems=writes)
    pending = state.request("GET", API + "/attempts/unresolved")
    assert [a["attemptId"] for a in pending["items"]] == ["attempt"]
    state.initialize("other")
    assert (
        state.request("GET", "/admin/organizations/other/attempts/unresolved")["items"]
        == []
    )
    state.request("GET", API + "/attempts/unresolved", 403, subject="member")
    resolution = {
        "expectedRevision": 3,
        "knownCost": 7,
        "reason": "provider-receipt",
        "evidenceReference": "receipt-synthetic-1",
    }
    path = API + "/attempts/attempt/resolve"
    state.request(
        "POST",
        "/admin/organizations/other/attempts/attempt/resolve",
        404,
        json=resolution,
    )
    state.request("POST", path, 403, subject="member", json=resolution)
    state.request("POST", path, 400, json=resolution | {"evidenceReference": ""})
    state.request("POST", path, 409, json=resolution | {"expectedRevision": 2})
    result = state.request("POST", path, json=resolution)
    assert result["knownCost"] == 7
    assert result["confidence"] == "admin_adjusted"
    assert result["billingMonth"] == unknown.billing_month
    state.request("POST", path, 409, json=resolution)
    (state.evidence / "resolution.json").write_text(json.dumps(result, indent=2))


def test_unverified_and_expired_seed(tmp_path: Path) -> None:
    config = json.loads((ROOT / "config/models.playground.json").read_text())
    path = tmp_path / "config" / "models.playground.json"
    path.parent.mkdir()
    for update in ({"artifacts": {}}, {"validUntil": "2000-01-01T00:00:00Z"}):
        path.write_text(json.dumps(config | update))
        with pytest.raises(AccessDeniedError, match="verification_unavailable"):
            verified_model(path, "org")


def test_native_output_limit_and_tools(wire: test_providers.ProviderAPIStub) -> None:
    call = gemini_call()
    request = call.request.model_copy(
        update={"tools": test_providers.prepared("gemini", tools=True).request.tools}
    )
    call = replace(call, request=request)

    async def scenario() -> None:
        async with provider_call(call, SecretStr("fixture-key")) as result:
            async for _ in result.chunks:
                pass
            body = wire.requests[0].body
            assert body["generationConfig"]["max_output_tokens"] == call.output_limit
            assert body["tools"][0]["function_declarations"][0]["name"] == "weather"
            assert result.usage.complete

    anyio.run(scenario)
