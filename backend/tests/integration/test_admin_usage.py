"""Real local HTTP, current DynamoDB authority and PostgreSQL usage keysets."""

import base64
import importlib
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlencode

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.admin import create_app
from llm_gateway.admin_models import MemberProfile
from llm_gateway.admin_usage_routes import decode_cursor
from llm_gateway.dsql import UsageStore
from llm_gateway.dsql_models import QueryCursor, QueryScope
from llm_gateway.entities import AccessDeniedError
from tests.integration import dsql_fixture, playground_admin_fixture, test_admin_runtime
from tests.integration.test_dsql import usage
from tests.unit.test_auth import key_template

production_verifier = test_admin_runtime.production_verifier
jwks_url = test_admin_runtime.jwks_url
signing_key = test_admin_runtime.signing_key

connection = dsql_fixture.connection
database_url = dsql_fixture.database_url
PARAMS = {"from": "2026-10-01T00:00:00Z", "to": "2026-10-19T00:00:00Z"}
API = "/admin/organizations/org/usage/requests"


def test_usage_http_security_and_pagination(  # noqa: PLR0915 - one real HTTP lifecycle
    connection: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sql = UsageStore(connection)
    profile = Mock(
        return_value=MemberProfile(name="Synthetic Owner", email="owner@example.test")
    )
    original = playground_admin_fixture.admin_fixture.create_app

    def app(*args: object) -> FastAPI:
        return original(*args, profile=profile, usage=sql.query_usage)

    monkeypatch.setattr(playground_admin_fixture.admin_fixture, "create_app", app)
    with playground_admin_fixture.admin_fixture.fixture(tmp_path) as state:
        state.initialize()
        for user, role in (("member", "member"), ("admin", "admin")):
            state.request(
                "POST",
                "/admin/organizations/org/members",
                201,
                json={
                    "userSub": user,
                    "role": role,
                    "teamMemberships": [],
                },
            )
        state.request(
            "POST", "/admin/organizations/org/teams", 201, json={"name": "Usage team"}
        )
        # Match the returned real team identifier, without relying on random IDs.
        team = state.request("GET", "/admin/organizations/org/teams")["items"][0][
            "teamId"
        ]
        for attempt, org in (("a", "org"), ("b", "org"), ("foreign", "foreign")):
            sql.put_usage(
                usage(attemptId=attempt, orgId=org, teamId=team).model_copy(
                    update={
                        "known_cost": None,
                        "confidence": "unknown",
                        "status": "unknown",
                        "latency_ms": None,
                        "tokens": usage().tokens.model_copy(update={"input": None}),
                    }
                )
            )

        def get(
            expected: int = 200, subject: str = "owner", **changes: str | int
        ) -> dict:
            return state.request(
                "GET", API + "?" + urlencode(PARAMS | changes), expected, subject
            )

        me = state.request("GET", "/admin/me?userSub=outsider")
        assert me["name"] == "Synthetic Owner"
        assert me["email"] == "owner@example.test"
        profile.assert_called_once_with("owner")
        first = get(limit=1)
        assert [row["attemptId"] for row in first["items"]] == ["b"]
        assert first["items"][0]["knownCost"] is None
        assert first["items"][0]["tokens"]["input"] is None
        assert first["items"][0]["latencyMs"] is None
        second = get(limit=1, cursor=first["nextCursor"])
        assert [row["attemptId"] for row in second["items"]] == ["a"]
        assert get(limit=1, cursor=second["nextCursor"]) == {
            "items": [],
            "nextCursor": None,
        }
        assert len(get(subject="admin")["items"]) == 2
        get(403, subject="member")
        get(403, subject="member", userId="owner")
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "MEMBER#member"},
            UpdateExpression="SET teamMemberships = :teams",
            ExpressionAttributeValues={
                ":teams": [
                    {"teamId": team, "isAdmin": True, "enabled": True, "version": 1}
                ]
            },
        )
        get(403, subject="member", teamId=team)

        assert state.http.get(API, params=PARAMS).status_code == 401
        assert len(get(teamId=team)["items"]) == 2
        get(403, teamId="foreign")
        get(403, keyId="foreign")
        key = key_template().model_dump(mode="json", by_alias=True) | {
            "keyId": "key_1",
            "teamId": team,
            "digest": "0" * 64,
        }
        state.store.table.put_item(Item=key | {"pk": "ORG#org", "sk": "KEY#key_1"})
        assert len(get(keyId="key_1", teamId=team)["items"]) == 2
        state.store.table.put_item(
            Item=key | {"pk": "ORG#org", "sk": "KEY#key_1", "orgId": "foreign"}
        )
        get(403, keyId="key_1")
        state.store.table.put_item(
            Item=key | {"pk": "ORG#org", "sk": "KEY#key_1", "teamId": "other"}
        )
        get(403, keyId="key_1", teamId=team)
        state.store.table.put_item(
            Item={
                "pk": "ORG#org",
                "sk": "TEAM#foreign",
                "orgId": "foreign",
                "teamId": "foreign",
                "name": "Foreign",
                "enabled": True,
                "version": 1,
            }
        )
        get(403, teamId="foreign")

        state.request(
            "GET", API.replace("/org/", "/foreign/") + "?" + urlencode(PARAMS), 403
        )
        for changes in (
            {"from": "2026-10-01T00:00:00"},
            {"from": "2026-06-01T00:00:00Z"},
            {"from": PARAMS["to"]},
            {"to": PARAMS["from"]},
            {"from": "bad"},
            {"from": "1790812800"},
            {"limit": 0},
            {"limit": 101},
            {"cursor": "!"},
            {"cursor": "a" * 2049},
            {"cursor": ""},
            {"limit": 2, "cursor": first["nextCursor"]},
            {"teamId": team, "limit": 1, "cursor": first["nextCursor"]},
            {"from": "2026-10-02T00:00:00Z", "limit": 1, "cursor": first["nextCursor"]},
        ):
            get(400, **changes)
        assert len(get(**{"from": "2026-10-01T09:00:00+09:00"})["items"]) == 2
        parsed = json.loads(base64.urlsafe_b64decode(first["nextCursor"]))
        for field, value in (("extra", True), ("createdAt", "2020-01-01T00:00:00Z")):
            forged = base64.urlsafe_b64encode(
                json.dumps(parsed | {field: value}).encode()
            ).decode()
            get(400, limit=1, cursor=forged)
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "MEMBER#owner"},
            UpdateExpression="SET enabled = :off",
            ExpressionAttributeValues={":off": False},
        )
        get(403, limit=1, cursor=first["nextCursor"])
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "MEMBER#owner"},
            UpdateExpression="SET enabled = :on",
            ExpressionAttributeValues={":on": True},
        )
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "META"},
            UpdateExpression="SET enabled = :off",
            ExpressionAttributeValues={":off": False},
        )
        get(403, limit=1, cursor=first["nextCursor"])
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "META"},
            UpdateExpression="SET enabled = :on",
            ExpressionAttributeValues={":on": True},
        )
        connection.close()
        assert get(503)["error"]["code"] == "usage_unavailable"
        with TestClient(
            create_app(state.store, state.verifier.verify, state.existing_user)
        ) as client:
            headers = {"Authorization": f"Bearer {state.token('owner')}"}
            assert client.get(API, params=PARAMS, headers=headers).status_code == 503
            default_me = client.get("/admin/me", headers=headers).json()
            assert default_me["name"] is None
            assert default_me["email"] is None


def test_cursor_strict_scope() -> None:

    scope = QueryScope(org_id="org", start=PARAMS["from"], end=PARAMS["to"])
    parsed = json.loads(
        QueryCursor(
            scope=scope, created_at=scope.start, record_id="a"
        ).model_dump_json()
    )
    for field, value in (
        ("org_id", "foreign"),
        ("limit", "50"),
        ("key_id", "foreign"),
        ("end", "2026-10-18T00:00:00Z"),
    ):
        changed = parsed | {"scope": parsed["scope"] | {field: value}}
        encoded = base64.urlsafe_b64encode(json.dumps(changed).encode()).decode()
        with pytest.raises(AccessDeniedError) as error:
            decode_cursor(encoded, scope)
        assert error.value.status == 400


def test_production_usage_reader_role_and_missing_endpoint(
    monkeypatch: pytest.MonkeyPatch, production_verifier: object
) -> None:

    runtime = importlib.import_module("llm_gateway.admin_runtime")
    factory = Mock(return_value=Mock())
    monkeypatch.setattr(runtime, "create_app", factory)
    session = Mock()
    runtime.application(session)
    reader = factory.call_args.args[4]
    scope = QueryScope(org_id="org", start=PARAMS["from"], end=PARAMS["to"])
    monkeypatch.delenv("DSQL_ENDPOINT", raising=False)
    with pytest.raises(AccessDeniedError) as error:
        reader(scope, None)
    assert error.value.status == 503
    monkeypatch.setenv("DSQL_ENDPOINT", "synthetic.dsql.test")
    connection = Mock()
    connect = Mock(return_value=nullcontext(connection))
    monkeypatch.setattr(runtime, "iam_connection", connect)
    projection = Mock()
    projection.return_value.query_usage.return_value = []
    monkeypatch.setattr(runtime, "UsageStore", projection)
    assert reader(scope, None) == []
    assert connect.call_args.args[:2] == ("synthetic.dsql.test", "gateway_admin_reader")
    signer = session.client.return_value
    connect.call_args.args[2]()
    signer.generate_db_connect_auth_token.assert_called_once_with(
        Hostname="synthetic.dsql.test"
    )
    projection.return_value.query_usage.assert_called_once_with(scope, None)

    summary_reader = factory.call_args.kwargs["usage_summary"]
    audit_reader = factory.call_args.kwargs["audit"]
    assert summary_reader(scope) == projection.return_value.summarize.return_value
    assert audit_reader(scope, None) == projection.return_value.query_audit.return_value
    projection.return_value.summarize.assert_called_once_with(scope)
    projection.return_value.query_audit.assert_called_once_with(scope, None)
    assert connect.call_count == 3
    assert all(
        call.args[:2] == ("synthetic.dsql.test", "gateway_admin_reader")
        for call in connect.call_args_list
    )
