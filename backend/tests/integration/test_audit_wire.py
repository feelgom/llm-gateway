"""Partial audit values survive storage and real HTTP serialization."""

import json
from pathlib import Path
from urllib.parse import urlencode

import psycopg
import pytest
from fastapi import FastAPI
from jsonschema import Draft202012Validator

from llm_gateway.dsql import UsageStore
from llm_gateway.dsql_models import AuditEvent, AuditValues
from tests.integration import dsql_fixture, playground_admin_fixture
from tests.integration.test_admin_usage import PARAMS

connection = dsql_fixture.connection
database_url = dsql_fixture.database_url
ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = (
    ROOT / ".omo/evidence/serverless-llm-gateway/resume-20261020/usage-api-compat"
)


def test_partial_audit_wire(
    connection: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = UsageStore(connection)
    original = playground_admin_fixture.admin_fixture.create_app

    def app(*args: object) -> FastAPI:
        return original(*args, audit=store.query_audit)

    monkeypatch.setattr(playground_admin_fixture.admin_fixture, "create_app", app)
    with playground_admin_fixture.admin_fixture.fixture(tmp_path) as state:
        state.initialize()
        for identifier, values in (
            ("version", {"version": 1}),
            ("known", {"knownCost": 5}),
            ("unknown", {"knownCost": None}),
        ):
            assert store.put_audit(
                AuditEvent(
                    event_id=identifier,
                    org_id="org",
                    actor_user_sub="owner",
                    action="policy_updated",
                    target_id="org",
                    created_at=PARAMS["from"],
                    before=AuditValues.model_validate(values),
                    after=AuditValues.model_validate(values),
                    reason=None,
                    evidence_reference=None,
                )
            )
        response = state.http.get(
            "/admin/organizations/org/audit?" + urlencode(PARAMS),
            headers={"Authorization": f"Bearer {state.token('owner')}"},
        )
        assert response.status_code == 200
        result = response.json()
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "audit-http-latest.json").write_text(
            json.dumps({"status": 200, "body": result}, indent=2)
        )
        schema = json.loads((ROOT / "contracts/admin.openapi.yaml").read_text())
        validator = Draft202012Validator(
            schema | {"$ref": "#/components/schemas/Audit"}
        )
        for event in result["items"]:
            validator.validate(event)
            expected = {
                "version": {"version": 1},
                "known": {"knownCost": 5},
                "unknown": {"knownCost": None},
            }[event["eventId"]]
            assert event["before"] == expected
            assert event["after"] == expected
    (EVIDENCE / "http-cleanup.json").write_text((tmp_path / "cleanup.json").read_text())
