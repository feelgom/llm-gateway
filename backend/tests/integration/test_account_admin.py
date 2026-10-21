"""Account console key authority, transactions and scoped profile enrichment."""

import importlib
import json
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from llm_gateway.admin import create_app
from llm_gateway.admin_models import MemberProfile
from llm_gateway.admin_store import AdminStore, Mutation
from llm_gateway.auth import key_digest
from llm_gateway.entities import StoredKey
from tests.integration import playground_admin_fixture, test_admin_runtime
from tests.integration.playground_admin_fixture import API, Fixture, issue

playground = playground_admin_fixture.playground
production_verifier = test_admin_runtime.production_verifier
jwks_url = test_admin_runtime.jwks_url
signing_key = test_admin_runtime.signing_key


def body(**changes: object) -> dict[str, object]:
    return {
        "teamId": "playground",
        "ownerUserSub": "member",
        "name": "account key",
        "allowedModels": ["gemini-default"],
        "expiresAt": "2099-01-01T00:00:00Z",
        "policyVersion": 1,
        "expectedVersion": 2,
        "targetMembershipVersion": 1,
    } | changes


def test_other_owner_and_patch_copies(playground: Fixture) -> None:
    state = playground
    response = state.http.post(
        API + "/keys",
        json=body(),
        headers={"Authorization": f"Bearer {state.token('owner')}"},
    )
    assert response.status_code == 201
    created = response.json()
    key_id = created["keyId"]
    changed = state.request(
        "PATCH",
        API + "/keys/" + key_id,
        json={
            "expectedVersion": 1,
            "name": "changed",
            "allowedModels": ["gemini-default"],
            "expiresAt": "2098-01-01T00:00:00Z",
        },
    )
    assert changed["ownerUserSub"] == "member"
    assert changed["version"] == 2
    assert "secret" not in changed
    assert "digest" not in changed
    org_copy = state.store.authority.read(("ORG#org", f"KEY#{key_id}"), StoredKey)
    lookup = state.store.authority.read(
        (f"KEY#{key_digest(created['secret'])}", "META"), StoredKey
    )
    assert org_copy == lookup
    assert lookup.name == "changed"
    for table in ("control", "ledger"):
        assert created["secret"] not in json.dumps(
            state.client.scan(TableName=table)["Items"]
        )
    audit = json.dumps(state.client.scan(TableName="ledger")["Items"])
    assert "key_updated" in audit
    assert "changed" not in audit
    state.request(
        "PATCH",
        API + "/keys/" + key_id,
        409,
        json={"expectedVersion": 1, "name": "stale"},
    )
    state.request(
        "PATCH",
        API + "/keys/" + key_id,
        403,
        subject="member",
        json={"expectedVersion": 2, "name": "denied"},
    )
    for field, value in (
        ("ownerUserSub", "owner"),
        ("teamId", "other"),
        ("name", None),
        ("allowedModels", []),
    ):
        state.request(
            "PATCH",
            API + "/keys/" + key_id,
            400,
            json={"expectedVersion": 2, field: value},
        )
    state.request("DELETE", API + "/keys/" + key_id + "?expectedVersion=2", 204)
    state.request(
        "PATCH",
        API + "/keys/" + key_id,
        403,
        json={"expectedVersion": 3, "name": "disabled"},
    )


@pytest.mark.parametrize(
    ("changes", "status", "actor"),
    [
        ({"targetMembershipVersion": None}, 400, "owner"),
        ({"targetMembershipVersion": 9}, 409, "owner"),
        ({"ownerUserSub": "outsider"}, 403, "owner"),
        (
            {
                "ownerUserSub": "owner",
                "targetMembershipVersion": 2,
                "expectedVersion": 1,
            },
            403,
            "member",
        ),
    ],
)
def test_other_owner_rejections(
    playground: Fixture, changes: dict, status: int, actor: str
) -> None:
    playground.request(
        "POST", API + "/keys", status, subject=actor, json=body(**changes)
    )


@pytest.mark.parametrize(
    ("record", "operation"),
    [
        ("MEMBER#member", "create"),
        ("TEAM#playground", "create"),
        ("MEMBER#owner", "create"),
        ("MEMBER#owner", "patch"),
        ("TEAM#playground", "patch"),
        ("MODEL#gemini-default", "patch"),
    ],
)
def test_authority_races(
    playground: Fixture, monkeypatch: pytest.MonkeyPatch, record: str, operation: str
) -> None:
    state = playground
    key = issue(state) if operation == "patch" else None
    original = AdminStore.commit
    before = state.client.scan(TableName="ledger")["Count"]

    def race(store: AdminStore, mutation: Mutation) -> None:
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": record},
            UpdateExpression="SET enabled = :off ADD #v :one",
            ExpressionAttributeNames={"#v": "version"},
            ExpressionAttributeValues={":off": False, ":one": 1},
        )
        original(store, mutation)

    monkeypatch.setattr(AdminStore, "commit", race)
    if key:
        state.request(
            "PATCH",
            API + "/keys/" + key.key_id,
            409,
            json={"expectedVersion": 1, "name": "race"},
        )
        assert (
            state.store.authority.read(
                ("ORG#org", f"KEY#{key.key_id}"), StoredKey
            ).version
            == 1
        )
    else:
        state.request("POST", API + "/keys", 409, json=body())
        assert not any(
            row["pk"]["S"].startswith("KEY#")
            for row in state.client.scan(TableName="control")["Items"]
        )
    assert state.client.scan(TableName="ledger")["Count"] == before


def test_profiles_follow_authorization(playground: Fixture) -> None:
    state = playground
    profile = Mock(
        return_value=MemberProfile(email="member@example.invalid", name="Member")
    )
    with TestClient(
        create_app(state.store, state.verifier.verify, state.existing_user, profile)
    ) as client:
        headers = {"Authorization": f"Bearer {state.token('member')}"}
        assert client.get(API + "/members", headers=headers).status_code == 403
        assert (
            client.get(
                "/admin/organizations/other/members", headers=headers
            ).status_code
            == 403
        )
        profile.assert_not_called()
        response = client.get(
            API + "/members",
            headers={"Authorization": f"Bearer {state.token('owner')}"},
        )
        assert response.status_code == 200
        assert {call.args[0] for call in profile.call_args_list} == {"owner", "member"}
        assert all(row["name"] == "Member" for row in response.json()["items"])


@pytest.mark.parametrize("mode", ["found", "missing", "failure"])
def test_directory_is_scoped_and_optional(
    production_verifier: object, mode: str
) -> None:
    runtime = importlib.import_module("llm_gateway.admin_runtime")
    client = Mock()
    client.list_users.return_value = (
        {
            "Users": [
                {
                    "Attributes": [
                        {"Name": "sub", "Value": "member"},
                        {"Name": "email", "Value": "member@example.invalid"},
                        {"Name": "name", "Value": "Member"},
                        {"Name": "phone_number", "Value": "private"},
                    ]
                }
            ]
        }
        if mode == "found"
        else {"Users": []}
    )
    if mode == "failure":
        client.list_users.side_effect = ClientError(
            {"Error": {"Code": "TooManyRequestsException"}}, "ListUsers"
        )
    profile = runtime.CognitoDirectory(client, "configured-pool").profile("member")
    client.list_users.assert_called_once_with(
        UserPoolId="configured-pool", Filter='sub = "member"', Limit=2
    )
    assert profile.model_dump() == (
        {"email": "member@example.invalid", "name": "Member"}
        if mode == "found"
        else {"email": None, "name": None}
    )


@pytest.mark.parametrize("record", ["MEMBER#member", "TEAM#playground"])
def test_disabled_target_rejected(playground: Fixture, record: str) -> None:
    playground.store.table.update_item(
        Key={"pk": "ORG#org", "sk": record},
        UpdateExpression="SET enabled = :off",
        ExpressionAttributeValues={":off": False},
    )
    playground.request("POST", API + "/keys", 403, json=body())


def test_admin_can_issue_other_account(playground: Fixture) -> None:
    state = playground
    state.request(
        "POST",
        API + "/members",
        201,
        json={
            "userSub": "admin",
            "role": "admin",
            "teamMemberships": [],
        },
    )
    response = state.http.post(
        API + "/keys",
        json=body(expectedVersion=1),
        headers={"Authorization": f"Bearer {state.token('admin')}"},
    )
    assert response.status_code == 201
    assert response.json()["ownerUserSub"] == "member"


def test_profile_team_admin_only_resolves_visible_members(playground: Fixture) -> None:
    state = playground
    state.request(
        "POST",
        API + "/members",
        201,
        json={
            "userSub": "team-admin",
            "role": "member",
            "teamMemberships": [{"teamId": "playground", "isAdmin": True}],
        },
    )
    state.request(
        "POST",
        API + "/members",
        201,
        json={
            "userSub": "outsider",
            "role": "member",
            "teamMemberships": [],
        },
    )
    profile = Mock(return_value=MemberProfile())
    with TestClient(
        create_app(state.store, state.verifier.verify, state.existing_user, profile)
    ) as client:
        response = client.get(
            API + "/members",
            headers={"Authorization": f"Bearer {state.token('team-admin')}"},
        )
    assert response.status_code == 200
    assert {call.args[0] for call in profile.call_args_list} == {
        "owner",
        "member",
        "team-admin",
    }
    assert all(
        row["email"] is None and row["name"] is None for row in response.json()["items"]
    )


def test_patch_rejects_unready_model_and_target_team_membership(
    playground: Fixture,
) -> None:
    state = playground
    key = issue(state)
    state.store.table.update_item(
        Key={"pk": "ORG#org", "sk": "MODEL#gemini-default"},
        UpdateExpression="SET enabled = :off",
        ExpressionAttributeValues={":off": False},
    )
    state.request(
        "PATCH",
        API + "/keys/" + key.key_id,
        503,
        json={"expectedVersion": 1, "name": "unready"},
    )
    assert (
        state.store.authority.read(("ORG#org", f"KEY#{key.key_id}"), StoredKey).version
        == 1
    )
    state.store.table.update_item(
        Key={"pk": "ORG#org", "sk": "MEMBER#member"},
        UpdateExpression="SET teamMemberships = :empty",
        ExpressionAttributeValues={":empty": []},
    )
    state.request("POST", API + "/keys", 403, json=body())
