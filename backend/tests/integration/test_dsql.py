"""Local PostgreSQL proves SQL contracts, never Aurora DSQL compatibility."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.errors import SerializationFailure
from pydantic import ValidationError

from llm_gateway.dsql import StorageConflictError, UsageStore, transaction
from llm_gateway.dsql_migrations import MigrationError, migrate
from llm_gateway.dsql_models import AuditEvent, QueryCursor, QueryScope, UsageEvent

from . import dsql_fixture

connection = dsql_fixture.connection
database_url = dsql_fixture.database_url

ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 10, 16, tzinfo=UTC)


def usage(revision: int = 1, **changes: str | int) -> UsageEvent:
    values = {
        "schemaVersion": 1,
        "eventId": f"event_{revision}",
        "attemptId": "attempt_1",
        "requestId": "request_1",
        "revision": revision,
        "orgId": "org_1",
        "teamId": "team_1",
        "keyId": "key_1",
        "userId": "user_1",
        "provider": "openai",
        "model": "model_1",
        "priceVersion": 1,
        "tokens": {
            "input": 4,
            "output": 3,
            "cacheRead": 0,
            "cacheWrite": 0,
            "reasoning": 0,
        },
        "knownCost": revision * 100,
        "reservedCost": 1000,
        "confidence": "confirmed",
        "status": "settled",
        "createdAt": "2026-10-15T00:00:00Z",
        "updatedAt": "2026-10-15T00:00:00Z",
        "billingMonth": "2026-10",
        "latencyMs": 100,
        "ttftMs": 10,
        "errorCode": None,
    }
    values.update(changes)
    return UsageEvent.model_validate(values)


def scope(org_id: str = "org_1") -> QueryScope:
    return QueryScope(org_id=org_id, start=NOW - timedelta(days=90), end=NOW)


def test_migration_twice(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: the first migration completed in the local database.
    before = connection.execute(
        "SELECT * FROM schema_migrations ORDER BY statement_id"
    ).fetchall()
    # When: the exact migration is run again.
    migrate(connection, ROOT / "backend/migrations", local_postgres=True)
    # Then: its durable execution ledger is unchanged.
    assert (
        before
        == connection.execute(
            "SELECT * FROM schema_migrations ORDER BY statement_id"
        ).fetchall()
    )
    indexes = connection.execute(
        """SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname='public' AND tablename IN ('usage_events','audit_events')"""
    ).fetchall()
    assert {
        name: (table, definition.rsplit("(", 1)[1].removesuffix(")"))
        for table, name, definition in indexes
    } == {
        "usage_events_pkey": ("usage_events", "attempt_id"),
        "usage_org_date": ("usage_events", "org_id, created_at, attempt_id"),
        "usage_team_date": ("usage_events", "org_id, team_id, created_at, attempt_id"),
        "usage_key_date": ("usage_events", "org_id, key_id, created_at, attempt_id"),
        "audit_events_pkey": ("audit_events", "event_id"),
        "audit_org_date": ("audit_events", "org_id, created_at, event_id"),
    }
    assert len(before) == 6


def test_upsert_revision(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: an initial persisted attempt.
    store = UsageStore(connection)
    store.put_usage(usage())
    # When: a higher revision arrives.
    assert store.put_usage(usage(2))
    # Then: the current row is replaced, never incremented.
    assert store.query_usage(scope()) == [usage(2)]
    assert connection.execute(
        "SELECT SUM(known_cost)::text FROM usage_events"
    ).fetchone() == ("200",)


def test_older_revision(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: a newer revision was delivered first.
    store = UsageStore(connection)
    store.put_usage(usage(2))
    # When: an older delivery is replayed.
    assert not store.put_usage(usage())
    # Then: current cost and revision remain unchanged.
    assert store.query_usage(scope()) == [usage(2)]


def test_duplicate_event(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: a committed metadata-only audit event.
    store = UsageStore(connection)
    event = AuditEvent.model_validate(
        {
            "eventId": "audit_1",
            "orgId": "org_1",
            "actorUserSub": "user_1",
            "action": "policy_updated",
            "targetId": "policy_1",
            "createdAt": "2026-10-15T00:00:00Z",
            "before": {"version": 1},
            "after": {"version": 2},
            "reason": None,
            "evidenceReference": None,
        }
    )
    store.put_audit(event)
    # When: the identical delivery is repeated.
    assert not store.put_audit(event)
    # Then: only one row is queryable.
    assert store.query_audit(scope()) == [event]


def test_query_scope(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: another organization has rows in the same time window.
    store = UsageStore(connection)
    store.put_usage(usage())
    store.put_usage(usage(attemptId="foreign", orgId="org_2"))
    # When: the trusted org scope is applied.
    rows = store.query_usage(scope())
    # Then: foreign rows are excluded.
    assert [row.attempt_id for row in rows] == ["attempt_1"]


def test_query_scope_injection(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: the query boundary accepts identifier-shaped organization IDs only.
    UsageStore(connection).put_usage(usage())
    # When: a SQL fragment is passed as an identifier.
    with pytest.raises(ValidationError):
        scope("org_1' OR 1=1 --")
    # Then: the stored table remains intact.
    assert connection.execute("SELECT count(*)::text FROM usage_events").fetchone() == (
        "1",
    )


def test_query_scope_foreign_cursor(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: a cursor was obtained under another organization.
    cursor = QueryCursor(scope=scope("org_2"), created_at=NOW, record_id="foreign")
    # When: it is reused in a different authorized scope.
    with pytest.raises(StorageConflictError, match="cursor scope"):
        UsageStore(connection).query_usage(scope(), cursor)
    # Then: no cross-scope query is executed.


def test_query_scope_keyset_90days(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: tied timestamps, a foreign key, and a row outside the 90-day window.
    store = UsageStore(connection)
    for identifier in ("a", "b", "c"):
        store.put_usage(usage(attemptId=identifier))
    store.put_usage(usage(attemptId="old", createdAt="2026-07-01T00:00:00Z"))
    store.put_usage(usage(attemptId="other_key", keyId="key_2"))
    selected = scope().model_copy(
        update={"limit": 2, "team_id": "team_1", "key_id": "key_1"}
    )
    first = store.query_usage(selected)
    cursor = QueryCursor(
        scope=selected, created_at=first[-1].created_at, record_id=first[-1].attempt_id
    )
    # When: the next page is requested using the last tuple of the first page.
    second = store.query_usage(selected, cursor)
    # Then: every selected row occurs once and boundaries are honored.
    assert [event.attempt_id for event in first + second] == ["c", "b", "a"]


def test_query_scope_over_90days() -> None:
    # Given: a query exceeds the retention window.
    values = {"org_id": "org_1", "start": NOW - timedelta(days=91), "end": NOW}
    # When: the boundary parses it.
    with pytest.raises(ValidationError, match="90 days"):
        QueryScope.model_validate(values)
    # Then: no database operation can be made with that scope.


@pytest.mark.parametrize("always_conflict", [False, True])
def test_serialization_retry(
    connection: psycopg.Connection[tuple[str, ...]],
    database_url: str,
    *,
    always_conflict: bool,
) -> None:
    # Given: a real second transaction can invalidate the repeatable-read snapshot.
    UsageStore(connection).put_usage(usage())
    attempts: list[int] = []
    with psycopg.connect(database_url, autocommit=True) as other:

        def write() -> str:
            attempts.append(1)
            connection.execute("SELECT known_cost FROM usage_events").fetchone()
            if always_conflict or len(attempts) == 1:
                other.execute("UPDATE usage_events SET known_cost=known_cost+1")
            connection.execute("UPDATE usage_events SET known_cost=known_cost+100")
            return "committed"

        # When: the complete transaction is retried after actual SQLSTATE 40001.
        if always_conflict:
            with pytest.raises(SerializationFailure):
                transaction(connection, write)
        else:
            assert transaction(connection, write) == "committed"
    # Then: conflicts stop after five attempts and aborted writes never commit.
    assert len(attempts) == (5 if always_conflict else 2)
    expected_cost = "105" if always_conflict else "201"
    assert connection.execute(
        "SELECT known_cost::text FROM usage_events"
    ).fetchone() == (expected_cost,)


def test_migration_hash_drift(
    connection: psycopg.Connection[tuple[str, ...]],
    tmp_path: Path,
) -> None:
    # Given: a committed migration is edited after application.
    for path in (ROOT / "backend/migrations").glob("*.sql"):
        (tmp_path / path.name).write_text(
            path.read_text().replace("known_cost BIGINT", "known_cost TEXT")
        )
    # When: migration is retried with the edited source.
    with pytest.raises(MigrationError, match="hash drift"):
        migrate(connection, tmp_path, local_postgres=True)
    # Then: no success is reported for changed SQL.


def test_migration_recovers_after_ddl(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: DDL committed but completion recording was interrupted.
    connection.execute(
        """UPDATE schema_migrations SET completed=false
        WHERE statement_id='001_usage.sql:1'"""
    )
    # When: migration resumes from the persisted intent and real catalog.
    migrate(connection, ROOT / "backend/migrations", local_postgres=True)
    # Then: the existing valid index is recovered without another DDL execution.
    assert connection.execute(
        """SELECT completed::text,recovered::text FROM schema_migrations
        WHERE statement_id='001_usage.sql:1'"""
    ).fetchone() == ("true", "true")


def test_migration_stale_success(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: the ledger says complete but an index was removed externally.
    connection.execute("DROP INDEX audit_org_date")
    try:
        # When: a completed migration is checked again.
        with pytest.raises(MigrationError, match="missing or invalid"):
            migrate(connection, ROOT / "backend/migrations", local_postgres=True)
        # Then: the stale success marker is rejected.
    finally:
        connection.execute(
            "CREATE INDEX audit_org_date ON audit_events (org_id, created_at, event_id)"
        )


def test_usage_identity_conflict(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: an attempt is already owned by an organization.
    store = UsageStore(connection)
    store.put_usage(usage())
    # When: a later revision attempts to move it across organizations.
    with pytest.raises(StorageConflictError, match="identity"):
        store.put_usage(usage(2, orgId="org_2"))
    # Then: the original current row is preserved.
    assert store.query_usage(scope()) == [usage()]


@pytest.mark.parametrize("field", ["createdAt", "updatedAt"])
def test_metadata_non_utc(field: str) -> None:
    # Given: wire timestamps must be UTC.
    # When: a non-UTC timestamp crosses the event boundary.
    with pytest.raises(ValidationError, match="UTC"):
        usage(**{field: "2026-10-15T09:00:00+09:00"})
    # Then: the malformed event cannot reach SQL.


@pytest.mark.parametrize("field", ["prompt", "response", "authorization"])
def test_metadata_forbidden_raw_fields(field: str) -> None:
    # Given: arbitrary original content is prohibited by the event schema.
    # When: a delivery includes an original-content field.
    with pytest.raises(ValidationError, match="Extra inputs"):
        usage(**{field: "synthetic-sensitive-canary"})
    # Then: storage never sees that payload.
