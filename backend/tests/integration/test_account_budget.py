"""Account accounting against real DynamoDB transactions and admin HTTP."""

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from mypy_boto3_dynamodb.type_defs import (
    TransactWriteItemsOutputTypeDef,
    TransactWriteItemTypeDef,
)

from llm_gateway.admin_models import KeyCreated
from llm_gateway.auth import Identity
from llm_gateway.budget import BalanceChange, Budgets, billing_month, bucket_key
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.entities import (
    AccessDeniedError,
    OrgId,
    ResourceScope,
    UserSub,
    VersionStamp,
)
from llm_gateway.events import Admission, Transition
from llm_gateway.ledger import Ledger
from tests.integration import playground_admin_fixture
from tests.integration.playground_admin_fixture import API, Fixture, issue
from tests.unit.test_usage_settlement import gemini_call

playground = playground_admin_fixture.playground


def reserve(state: Fixture, secret: str, now: datetime | None = None) -> UsageEvent:
    now = now or datetime.now(UTC)
    context = state.store.authority.virtual_key(secret, now)
    prepared = replace(
        gemini_call(),
        reservation_microdollars=60,
        model_stamp=VersionStamp("ORG#org", "MODEL#gemini-default", 1),
    )
    return Ledger(state.client, state.store.authority, "ledger").reserve(
        context,
        prepared,
        Admission(attempt_id=uuid4().hex, request_id=uuid4().hex, body_hash="a" * 64),
        now,
    )


def policy(limit: int | None, version: int = 0) -> dict:
    return {
        "scope": "account",
        "subjectId": "owner",
        "monthlyBudgetMicrodollars": limit,
        "rpm": None,
        "expectedVersion": version,
    }


def enable_org(state: Fixture) -> None:
    state.request(
        "PATCH",
        API + "/policies",
        json=policy(10000, 1) | {"scope": "organization", "subjectId": "org"},
    )

    state.request(
        "PATCH",
        API + "/policies",
        json=policy(None, 1) | {"scope": "team", "subjectId": "playground"},
    )


def snapshot(state: Fixture, name: str) -> None:
    (state.evidence / (name + ".json")).write_text(
        json.dumps(
            state.client.scan(TableName="ledger", ConsistentRead=True)["Items"],
            indent=2,
        )
    )


def test_combined_keys_lowering_and_legacy(playground: Fixture) -> None:
    state = playground
    enable_org(state)
    first, second = issue(state), issue(state)
    event = reserve(state, first.secret)
    assert event.account_budget_applied
    balance = state.request("GET", API + "/balance?scope=account&subjectId=owner")
    assert (balance["limit"], balance["reserved"]) == (None, 60)
    assert not any(
        p["scope"] == "account"
        for p in state.request("GET", API + "/policies")["items"]
    )
    state.request("PATCH", API + "/policies", json=policy(120))
    second_event = reserve(state, second.secret)
    with pytest.raises(AccessDeniedError, match="budget_exceeded"):
        reserve(state, first.secret)
    ledger = Ledger(state.client, state.store.authority, "ledger")
    ledger.transition(
        event.attempt_id, Transition(status="dispatched"), datetime.now(UTC)
    )
    settled = ledger.transition(
        event.attempt_id, Transition(status="settled", known_cost=20), datetime.now(UTC)
    )
    assert settled.account_budget_applied
    state.request("PATCH", API + "/policies", json=policy(10, 1))
    balance = state.request("GET", API + "/balance?scope=account&subjectId=owner")
    assert (balance["used"], balance["reserved"], balance["available"]) == (20, 60, -70)
    # A pre-rollout attempt has no marker and must leave the account bucket alone.
    row = state.client.get_item(
        TableName="ledger",
        Key={"pk": {"S": "ATTEMPT#" + second_event.attempt_id}, "sk": {"S": "META"}},
    )["Item"]
    payload = json.loads(row["payload"]["S"])
    payload.pop("accountBudgetApplied")
    payload["status"] = "unknown"
    row["payload"] = {"S": json.dumps(payload)}
    state.client.put_item(TableName="ledger", Item=row)
    assert not ledger.read(second_event.attempt_id).account_budget_applied
    owner = state.store.authority.current(
        Identity(UserSub("owner")), ResourceScope(org_id=OrgId("org"))
    )
    ledger.transition(
        second_event.attempt_id,
        Transition(
            status="settled",
            known_cost=5,
            reason="legacy",
            evidence_reference="synthetic",
        ),
        datetime.now(UTC),
        owner=owner,
    )
    assert (
        state.request("GET", API + "/balance?scope=account&subjectId=owner") == balance
    )
    snapshot(state, "combined-and-legacy")


def test_concurrent_final_budget(
    playground: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = playground
    enable_org(state)
    keys = [issue(state), issue(state)]
    state.request("PATCH", API + "/policies", json=policy(60))
    barrier = Barrier(2, timeout=10)
    original = Budgets.change

    def synchronized(
        self: Budgets, pk: str, sk: str, change: BalanceChange
    ) -> TransactWriteItemTypeDef:
        write = original(self, pk, sk, change)
        if sk.startswith("BUDGET#account#") and self.read(pk, sk, None).reserved == 0:
            barrier.wait()
        return write

    monkeypatch.setattr(Budgets, "change", synchronized)

    def run(key: KeyCreated) -> str:
        try:
            reserve(state, key.secret)
        except AccessDeniedError as error:
            return error.code
        else:
            return "reserved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(run, keys))
    assert results == ["budget_exceeded", "reserved"]
    assert (
        state.request("GET", API + "/balance?scope=account&subjectId=owner")["reserved"]
        == 60
    )
    snapshot(state, "concurrent-final-budget")


def test_activation_fence(playground: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    state = playground
    enable_org(state)
    key = issue(state)
    original = state.client.transact_write_items
    activated = False

    def activate(
        *,
        TransactItems: Sequence[TransactWriteItemTypeDef],  # noqa: N803
    ) -> TransactWriteItemsOutputTypeDef:
        nonlocal activated
        if not activated:
            activated = True
            state.request("PATCH", API + "/policies", json=policy(0))
        return original(TransactItems=TransactItems)

    monkeypatch.setattr(state.client, "transact_write_items", activate)
    with pytest.raises(AccessDeniedError, match="admission_state_changed"):
        reserve(state, key.secret)
    assert (
        state.request("GET", API + "/balance?scope=account&subjectId=owner")["reserved"]
        == 0
    )
    snapshot(state, "activation-race")


def test_subject_permissions_and_utc(playground: Fixture) -> None:
    state = playground
    state.request("PATCH", API + "/policies", 403, subject="member", json=policy(10))
    state.request(
        "GET", API + "/balance?scope=account&subjectId=owner", 403, subject="member"
    )
    state.request("GET", API + "/balance?scope=account", 400)
    state.request("GET", API + "/balance?scope=account&subjectId=outsider", 403)
    state.request(
        "PATCH", API + "/policies", 403, json=policy(10) | {"subjectId": "outsider"}
    )
    enable_org(state)
    key = issue(state)
    event = reserve(state, key.secret, datetime(2026, 9, 30, 23, 59, tzinfo=UTC))
    Ledger(state.client, state.store.authority, "ledger").transition(
        event.attempt_id,
        Transition(status="released"),
        datetime(2026, 11, 1, tzinfo=UTC),
    )
    assert event.billing_month == "2026-09"
    assert (
        billing_month(datetime(2026, 11, 1, 1, tzinfo=timezone(timedelta(hours=9))))
        == "2026-10"
    )
    assert (
        Budgets(state.client, "ledger")
        .read("ORG#org", bucket_key("account", "owner", "2026-09"), None)
        .reserved
        == 0
    )
    snapshot(state, "utc-and-permissions")


@pytest.mark.parametrize("subject", ["owner", "member"])
def test_disabled_target_fences_first_save(
    playground: Fixture, monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    state = playground
    original = state.client.transact_write_items

    def disable(
        *,
        TransactItems: Sequence[TransactWriteItemTypeDef],  # noqa: N803
    ) -> TransactWriteItemsOutputTypeDef:
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": f"MEMBER#{subject}"},
            UpdateExpression="SET enabled = :off ADD #v :one",
            ExpressionAttributeNames={"#v": "version"},
            ExpressionAttributeValues={":off": False, ":one": 1},
        )
        return original(TransactItems=TransactItems)

    monkeypatch.setattr(state.client, "transact_write_items", disable)
    state.request(
        "PATCH", API + "/policies", 409, json=policy(100) | {"subjectId": subject}
    )
    assert "Item" not in state.store.table.get_item(
        Key={"pk": "ORG#org", "sk": f"POLICY#account#{subject}"}, ConsistentRead=True
    )
    if subject == "member":
        assert (
            state.request("GET", API + "/balance?scope=account&subjectId=member")[
                "used"
            ]
            == 0
        )
        state.request(
            "PATCH", API + "/policies", 403, json=policy(100) | {"subjectId": subject}
        )
    snapshot(state, "disabled-target")


def test_malformed_account_policy_fails_closed(playground: Fixture) -> None:
    state = playground
    enable_org(state)
    key = issue(state)
    state.store.table.put_item(
        Item={"pk": "ORG#org", "sk": "POLICY#account#owner", "version": 1}
    )
    with pytest.raises(AccessDeniedError, match="policy_unavailable"):
        reserve(state, key.secret)
    state.request("PATCH", API + "/policies", 400, json=policy(-1))
    state.request("PATCH", API + "/policies", 400, json=policy(10) | {"scope": "team"})
    snapshot(state, "malformed-account")
