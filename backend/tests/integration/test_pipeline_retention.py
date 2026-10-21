"""Actual SQL retention boundaries, role isolation and revision fencing."""

import json
import os
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from llm_gateway.dsql import UsageStore
from llm_gateway.dsql_models import AuditEvent
from llm_gateway.dsql_roles import bootstrap_roles
from tests.integration import dsql_fixture
from tests.integration.test_dsql import usage
from tests.integration.test_dsql_roles import BINDINGS

database_url = dsql_fixture.database_url
connection = dsql_fixture.connection


@pytest.fixture(autouse=True)
def retention_evidence(
    connection: psycopg.Connection[tuple[str, ...]], request: pytest.FixtureRequest
) -> Generator[None]:
    yield
    if directory := os.environ.get("PIPELINE_TEST_EVIDENCE"):
        (Path(directory) / (request.node.name + ".json")).write_text(
            json.dumps(
                {
                    "scenario": request.node.nodeid,
                    "usage": connection.execute(
                        "SELECT payload FROM usage_events ORDER BY attempt_id"
                    ).fetchall(),
                    "audit": connection.execute(
                        "SELECT payload FROM audit_events"
                    ).fetchall(),
                    "roles": connection.execute(
                        """SELECT grantee,table_name,privilege_type
                        FROM information_schema.role_table_grants
                        WHERE grantee LIKE 'gateway_%' ORDER BY 1,2,3"""
                    ).fetchall(),
                },
                indent=2,
                default=str,
            )
        )


def test_retention_passes_recently_resolved_old_candidates(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: a full first page was created long ago but only just resolved.
    store = UsageStore(connection)
    now = datetime.now(UTC)
    old = now - timedelta(days=91)
    for number in range(100):
        store.put_usage(
            usage(
                attemptId=f"recent{number:03}",
                createdAt=(old - timedelta(days=1)).isoformat(),
                updatedAt=now.isoformat(),
            )
        )
    store.put_usage(
        usage(
            attemptId="eligible", createdAt=old.isoformat(), updatedAt=old.isoformat()
        )
    )
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute("SET ROLE gateway_worker")
    try:
        # When: bounded retention examines the next page too.
        store.prune(now)
        # Then: recent resolutions survive but cannot starve the expired row.
        assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (
            100,
        )
        assert (
            connection.execute(
                "SELECT attempt_id FROM usage_events WHERE attempt_id='eligible'"
            ).fetchone()
            is None
        )
    finally:
        connection.execute("RESET ROLE")


def test_retention_unknown_and_stale_revision_are_preserved(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: an unresolved row and an obsolete terminal observation are old.
    store = UsageStore(connection)
    now = datetime.now(UTC)
    old = now - timedelta(days=91)
    terminal = usage(createdAt=old.isoformat(), updatedAt=old.isoformat())
    unknown = terminal.model_copy(
        update={
            "attempt_id": "unknown",
            "status": "unknown",
            "known_cost": None,
            "confidence": "unknown",
        }
    )
    store.put_usage(unknown)
    store.put_usage(terminal)
    newer = terminal.model_copy(update={"revision": 2, "updated_at": now})
    store.put_usage(newer)
    # When: stale revision deletion and regular retention run.
    assert not store.delete_expired(terminal, now - timedelta(days=90))
    store.prune(now)
    # Then: unknown and the new current revision both survive.
    assert connection.execute(
        "SELECT attempt_id,revision FROM usage_events ORDER BY attempt_id"
    ).fetchall() == [("attempt_1", 2), ("unknown", 1)]


def test_retention_audit_age_and_bounded_eventual_deletion(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: 101 expired terminal records plus old and fresh immutable audits.
    now = datetime.now(UTC)
    old = now - timedelta(days=91)
    store = UsageStore(connection)
    for number in range(101):
        store.put_usage(
            usage(
                attemptId=f"old{number}",
                createdAt=old.isoformat(),
                updatedAt=old.isoformat(),
            )
        )
    for event_id, created_at in (("old", old), ("fresh", now)):
        store.put_audit(
            AuditEvent(
                event_id=event_id,
                org_id="org_1",
                actor_user_sub="owner",
                action="attempt_resolved",
                target_id="attempt",
                created_at=created_at,
                before=None,
                after=None,
                reason=None,
                evidence_reference=None,
            )
        )
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute("SET ROLE gateway_worker")
    try:
        # When: repeated bounded scheduled cleanup completes its remaining page.
        store.prune(now)
        assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (
            1,
        )
        store.prune(now)
        # Then: terminal backlog eventually clears; recent audit remains.
        assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (
            0,
        )
        assert connection.execute("SELECT event_id FROM audit_events").fetchall() == [
            ("fresh",)
        ]
    finally:
        connection.execute("RESET ROLE")
