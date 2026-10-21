"""Real transaction races and authority changes between read and commit."""

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest
from mypy_boto3_dynamodb.type_defs import (
    TransactWriteItemsOutputTypeDef,
    TransactWriteItemTypeDef,
)

from llm_gateway.admin_store import AdminStore, Mutation
from llm_gateway.catalog import CatalogModel
from llm_gateway.dsql_models import UsageEvent
from tests.integration import playground_admin_fixture
from tests.integration.playground_admin_fixture import (
    API,
    Fixture,
    issue,
    operator_cli,
    persist_unknown,
)
from tests.unit import test_ledger

playground = playground_admin_fixture.playground
dispatched = test_ledger.dispatched


def test_operator_cli_uses_real_policy_and_resolution(
    playground: Fixture,
    dispatched: UsageEvent,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = playground
    operator_cli(
        state,
        [
            "policy",
            "--scope",
            "organization",
            "--subject-id",
            "org",
            "--monthly-budget-microdollars",
            "5000000",
            "--rpm",
            "10",
            "--expected-version",
            "1",
        ],
    )
    policy = json.loads(capsys.readouterr().out)
    assert policy["monthlyBudgetMicrodollars"] == 5000000
    assert state.request("GET", API + "/balance")["limit"] == 5000000
    unknown = dispatched.model_copy(update={"status": "unknown", "revision": 3})
    persist_unknown(state, unknown)
    operator_cli(
        state,
        [
            "resolve",
            "--attempt-id",
            "attempt",
            "--expected-revision",
            "3",
            "--known-cost",
            "9",
            "--reason",
            "receipt",
            "--evidence-reference",
            "synthetic-cli-receipt",
        ],
    )
    resolution = json.loads(capsys.readouterr().out)
    assert resolution["knownCost"] == 9
    assert resolution["confidence"] == "admin_adjusted"
    (state.evidence / "operator-cli.json").write_text(
        json.dumps(
            {
                "policy": policy,
                "resolution": resolution,
                "identity_fixture": "stubbed STS and Cognito; real DDB",
            },
            indent=2,
        )
    )


@pytest.mark.parametrize("defect", ["missing", "expired", "fingerprint"])
def test_unverified_catalog_cannot_issue_key(playground: Fixture, defect: str) -> None:
    state = playground
    model = state.store.authority.read(
        ("ORG#org", "MODEL#gemini-default"), CatalogModel
    )
    assert model.verification is not None
    match defect:
        case "missing":
            model = model.model_copy(update={"verification": None})
        case "expired":
            model = model.model_copy(
                update={
                    "verification": model.verification.model_copy(
                        update={"valid_until": datetime(2000, 1, 1, tzinfo=UTC)}
                    )
                }
            )
        case "fingerprint":
            model = model.model_copy(update={"price_version": 2})
        case _:
            raise AssertionError(defect)
    state.store.table.put_item(
        Item={
            "pk": "ORG#org",
            "sk": "MODEL#gemini-default",
            **model.model_dump(mode="json", by_alias=True),
        }
    )
    response = state.request(
        "POST",
        API + "/keys",
        503,
        json={
            "teamId": "playground",
            "ownerUserSub": "owner",
            "name": "must-not-exist",
            "allowedModels": ["gemini-default"],
            "expiresAt": "2099-01-01T00:00:00Z",
            "policyVersion": 1,
            "expectedVersion": 2,
        },
    )
    assert response["error"]["code"] == "verification_unavailable"


def test_revoked_member_before_key_commit_is_atomic(
    playground: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = playground
    original = AdminStore.commit
    before = state.client.scan(TableName="ledger")["Count"]

    def revoke_then_commit(store: AdminStore, mutation: Mutation) -> None:
        if mutation.audit.action == "key_created":
            state.store.table.update_item(
                Key={"pk": "ORG#org", "sk": "MEMBER#owner"},
                UpdateExpression="SET enabled = :disabled, #v = :next",
                ExpressionAttributeNames={"#v": "version"},
                ExpressionAttributeValues={":disabled": False, ":next": 3},
            )
        original(store, mutation)

    monkeypatch.setattr(AdminStore, "commit", revoke_then_commit)
    state.request(
        "POST",
        API + "/keys",
        409,
        json={
            "teamId": "playground",
            "ownerUserSub": "owner",
            "name": "must-not-exist",
            "allowedModels": ["gemini-default"],
            "expiresAt": "2099-01-01T00:00:00Z",
            "policyVersion": 1,
            "expectedVersion": 2,
        },
    )
    items = state.client.scan(TableName="control")["Items"]
    assert not any(
        row["pk"]["S"].startswith("KEY#") or row["sk"]["S"].startswith("POLICY#key#")
        for row in items
    )
    assert state.client.scan(TableName="ledger")["Count"] == before
    (state.evidence / "race.json").write_text(
        json.dumps({"revoked_membership_rejected": True, "key_policy_audit_writes": 0})
    )


@pytest.mark.parametrize("operation", ["revoke", "policy", "resolve"])
def test_concurrent_mutations_one_version_wins(
    playground: Fixture,
    dispatched: UsageEvent,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    state = playground
    key = issue(state)
    unknown = dispatched.model_copy(update={"status": "unknown", "revision": 3})
    persist_unknown(state, unknown)
    barrier = Barrier(2, timeout=10)
    original = state.client.transact_write_items

    def synchronized(
        *,
        TransactItems: Sequence[TransactWriteItemTypeDef],  # noqa: N803
    ) -> TransactWriteItemsOutputTypeDef:
        barrier.wait()
        return original(TransactItems=TransactItems)

    monkeypatch.setattr(state.client, "transact_write_items", synchronized)

    def mutate() -> int:
        headers = {"Authorization": f"Bearer {state.token('owner')}"}
        match operation:
            case "revoke":
                response = state.http.delete(
                    API + "/keys/" + key.key_id + "?expectedVersion=1", headers=headers
                )
            case "policy":
                response = state.http.patch(
                    API + "/policies",
                    headers=headers,
                    json={
                        "scope": "key",
                        "subjectId": key.key_id,
                        "monthlyBudgetMicrodollars": 123,
                        "rpm": 10,
                        "expectedVersion": 1,
                    },
                )
            case "resolve":
                response = state.http.post(
                    API + "/attempts/attempt/resolve",
                    headers=headers,
                    json={
                        "expectedRevision": 3,
                        "knownCost": 10,
                        "reason": "receipt",
                        "evidenceReference": "synthetic-receipt",
                    },
                )
            case _:
                raise AssertionError(operation)
        return response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(lambda _: mutate(), range(2)))
    assert results == ([204, 409] if operation == "revoke" else [200, 409])
    (state.evidence / "race.json").write_text(
        json.dumps(
            {
                "operation": operation,
                "http_statuses": results,
                "actual_transaction_barrier": True,
                "observed_at": datetime.now(UTC).isoformat(),
            },
            indent=2,
        )
    )
