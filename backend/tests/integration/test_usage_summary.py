"""Real PostgreSQL aggregates, revisions, nullable metrics and KST boundaries."""

import json
from pathlib import Path
from urllib.parse import urlencode

import psycopg
import pytest
from fastapi import FastAPI
from jsonschema import Draft202012Validator

from llm_gateway.dsql import UsageStore
from llm_gateway.dsql_models import AuditEvent, QueryScope, Tokens
from tests.integration import dsql_fixture, playground_admin_fixture
from tests.integration.test_admin_usage import PARAMS
from tests.integration.test_dsql import usage
from tests.unit.test_auth import key_template

connection = dsql_fixture.connection
database_url = dsql_fixture.database_url
ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / ".omo/evidence/serverless-llm-gateway/resume-20261020/usage-api"


def populate(store: UsageStore, team: str = "team") -> None:
    for identifier, timestamp, latency in (
        ("a", "2026-10-14T14:59:59Z", 100),
        ("b", "2026-10-14T15:00:00Z", 300),
    ):
        event = usage(
            attemptId=identifier,
            orgId="org",
            teamId=team,
            createdAt=timestamp,
            updatedAt=timestamp,
            latencyMs=latency,
        )
        assert store.put_usage(event)
        assert not store.put_usage(event)
        if identifier == "a":
            assert store.put_usage(
                event.model_copy(update={"revision": 2, "known_cost": 250})
            )
            assert not store.put_usage(event)
    unknown = usage(attemptId="unknown", orgId="org", teamId="other").model_copy(
        update={
            "known_cost": None,
            "confidence": "unknown",
            "status": "unknown",
            "latency_ms": None,
            "error_code": "timeout",
            "tokens": Tokens(
                input=None,
                output=None,
                cache_read=None,
                cache_write=None,
                reasoning=None,
            ),
        }
    )
    assert store.put_usage(unknown)
    assert store.put_usage(usage(attemptId="foreign", orgId="foreign"))


def test_sql_summary(
    connection: psycopg.Connection,
) -> None:
    store = UsageStore(connection)
    populate(store)
    scope = QueryScope(org_id="org", start=PARAMS["from"], end=PARAMS["to"])
    aggregate = store.summarize(scope)
    assert aggregate.request_count == 3
    assert aggregate.known_cost_microdollars == 350
    assert aggregate.unknown_count == 1
    assert aggregate.error_count == 1
    assert aggregate.error_rate == pytest.approx(1 / 3)
    assert aggregate.tokens.input == 8
    assert aggregate.unknown_tokens.input == 1
    assert aggregate.latency_sample_count == 2
    assert aggregate.latency_p50_ms == 200
    assert aggregate.latency_p95_ms == 290
    assert [str(day.date) for day in aggregate.daily] == ["2026-10-14", "2026-10-15"]
    assert aggregate.daily[0].request_count == 1
    assert aggregate.daily[1].request_count == 2
    assert aggregate.as_of.isoformat() == "2026-10-15T00:00:00+00:00"
    assert (
        store.summarize(scope.model_copy(update={"team_id": "team"})).request_count == 2
    )
    assert (
        store.summarize(scope.model_copy(update={"key_id": "key_1"})).request_count == 3
    )
    empty = store.summarize(scope.model_copy(update={"key_id": "absent"}))
    assert empty.request_count == 0
    assert empty.known_cost_microdollars is None
    assert empty.tokens.input is None
    assert empty.latency_p50_ms is None
    assert empty.error_rate is None
    assert empty.as_of is None
    assert empty.daily == ()
    unknown = store.summarize(scope.model_copy(update={"team_id": "other"}))
    assert unknown.known_cost_microdollars is None
    assert unknown.tokens.input is None
    assert unknown.unknown_count == 1
    boundary = scope.model_copy(update={"end": aggregate.daily[0].as_of})
    assert store.summarize(boundary).request_count == 0
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "sql-results.json").write_text(
        json.dumps(
            {
                "aggregate": aggregate.model_dump(mode="json", by_alias=True),
                "empty": empty.model_dump(mode="json", by_alias=True),
                "unknown": unknown.model_dump(mode="json", by_alias=True),
                "database": "local PostgreSQL 16; not actual Aurora DSQL",
            },
            indent=2,
        )
    )


def test_summary_audit_http(  # noqa: PLR0915 - one HTTP lifecycle
    connection: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = UsageStore(connection)
    original = playground_admin_fixture.admin_fixture.create_app

    def app(*args: object) -> FastAPI:
        return original(
            *args,
            usage=store.query_usage,
            usage_summary=store.summarize,
            audit=store.query_audit,
        )

    monkeypatch.setattr(playground_admin_fixture.admin_fixture, "create_app", app)
    with playground_admin_fixture.admin_fixture.fixture(tmp_path) as state:
        state.initialize()
        state.request(
            "POST",
            "/admin/organizations/org/members",
            201,
            json={"userSub": "member", "role": "member", "teamMemberships": []},
        )
        state.request(
            "POST", "/admin/organizations/org/teams", 201, json={"name": "Usage"}
        )
        team = state.request("GET", "/admin/organizations/org/teams")["items"][0][
            "teamId"
        ]
        populate(store, team)
        audit = AuditEvent(
            event_id="audit_a",
            org_id="org",
            actor_user_sub="owner",
            action="policy_updated",
            target_id="org",
            created_at=usage().created_at,
            before=None,
            after=None,
            reason=None,
            evidence_reference=None,
        )
        assert store.put_audit(audit)
        assert store.put_audit(audit.model_copy(update={"event_id": "audit_b"}))
        assert store.put_audit(
            audit.model_copy(update={"event_id": "audit_foreign", "org_id": "foreign"})
        )
        base = "/admin/organizations/org/"
        receipts = []

        def get(
            path: str, status: int = 200, subject: str = "owner", **params: str | int
        ) -> dict:
            result = state.request(
                "GET", base + path + "?" + urlencode(PARAMS | params), status, subject
            )
            receipts.append(
                {
                    "path": path,
                    "subject": subject,
                    "status": status,
                    "params": params,
                    "body": result,
                }
            )
            return result

        summary = get("usage")
        assert summary["requestCount"] == 3
        assert summary["knownCostMicrodollars"] == 350
        assert summary["asOf"] != summary["queriedAt"]
        assert get("usage", teamId=team)["requestCount"] == 2
        key = key_template().model_dump(mode="json", by_alias=True) | {
            "keyId": "key_1",
            "teamId": team,
            "digest": "0" * 64,
        }
        state.store.table.put_item(Item=key | {"pk": "ORG#org", "sk": "KEY#key_1"})
        assert get("usage", keyId="key_1", teamId=team)["requestCount"] == 2
        empty = get("usage", **{"from": "2026-10-17T00:00:00Z"})
        assert empty["asOf"] is None
        assert empty["requestCount"] == 0
        state.request(
            "POST",
            base + "members",
            201,
            json={"userSub": "admin", "role": "admin", "teamMemberships": []},
        )
        assert get("usage", subject="admin")["requestCount"] == 3
        assert len(get("audit", subject="admin")["items"]) == 2
        for endpoint in ("usage", "audit"):
            response = state.http.get(base + endpoint, params=PARAMS)
            assert response.status_code == 401
            receipts.append(
                {
                    "path": endpoint,
                    "status": response.status_code,
                    "body": response.json(),
                }
            )
            state.request(
                "GET",
                base.replace("/org/", "/foreign/") + endpoint + "?" + urlencode(PARAMS),
                403,
            )
            get(endpoint, 403, subject="member")
            get(endpoint, 400, **{"from": PARAMS["to"]})
            get(endpoint, 400, **{"from": "2026-01-01T00:00:00Z"})
        get("usage", 403, teamId="foreign")
        get("usage", 403, keyId="foreign")
        get("audit", 400, teamId=team)
        get("audit", 400, keyId="key_1")
        first = get("audit", limit=1)
        assert first["items"][0]["eventId"] == "audit_b"
        second = get("audit", limit=1, cursor=first["nextCursor"])
        assert second["items"][0]["eventId"] == "audit_a"
        assert get("audit", limit=1, cursor=second["nextCursor"])["items"] == []
        get("audit", 400, cursor="!")
        get("audit", 400, cursor=first["nextCursor"], limit=2)
        get("usage/requests", 400, cursor=first["nextCursor"], limit=1)
        schema = json.loads((ROOT / "contracts/admin.openapi.yaml").read_text())
        validator = Draft202012Validator(
            schema | {"$ref": "#/components/schemas/UsageSummary"}
        )
        validator.validate(summary)
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "MEMBER#owner"},
            UpdateExpression="SET enabled = :value",
            ExpressionAttributeValues={":value": False},
        )
        get("usage", 403)
        get("audit", 403, cursor=first["nextCursor"], limit=1)
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": "MEMBER#owner"},
            UpdateExpression="SET enabled = :value",
            ExpressionAttributeValues={":value": True},
        )
        connection.close()
        get("usage", 503)
        get("audit", 503)
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "http-results.json").write_text(json.dumps(receipts, indent=2))
