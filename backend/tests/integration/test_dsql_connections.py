"""Local authentication seams and DSQL job-view fixtures, not AWS validation."""

from __future__ import annotations

import psycopg
import pytest

from llm_gateway import dsql, dsql_migrations
from llm_gateway.dsql import StorageConflictError
from llm_gateway.dsql_migrations import MigrationError, statements

from . import dsql_fixture
from .dsql_fixture import ROOT

connection = dsql_fixture.connection
database_url = dsql_fixture.database_url


def test_iam_connection_closes_and_refreshes_token(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
) -> None:
    # Given: signing and TLS authentication are isolated from the real local DB socket.
    original_connect = psycopg.connect
    tokens: list[str] = []
    connections: list[psycopg.Connection[tuple[str, ...]]] = []

    def sign() -> str:
        token = f"synthetic-token-{len(tokens)}"
        tokens.append(token)
        return token

    def connect(**kwargs: str | int | bool) -> psycopg.Connection[tuple[str, ...]]:
        assert kwargs["sslmode"] == "verify-full"
        assert kwargs["user"] == "gateway_runtime"
        assert kwargs["password"] == tokens[-1]
        connection = original_connect(database_url, autocommit=True)
        connections.append(connection)
        return connection

    monkeypatch.setattr(dsql.psycopg, "connect", connect)
    # When: a successful batch and a failed batch each open their own connection.
    with dsql.iam_connection(
        "synthetic.dsql.ap-northeast-1.on.aws", "gateway_runtime", sign
    ) as first:
        assert first.execute("SELECT 'live'").fetchone() == ("live",)

    def failed_batch() -> None:
        with dsql.iam_connection(
            "synthetic.dsql.ap-northeast-1.on.aws", "gateway_runtime", sign
        ):
            message = "batch failure"
            raise StorageConflictError(message)

    with pytest.raises(StorageConflictError):
        failed_batch()
    # Then: both sockets are closed and both batches signed independently.
    assert tokens == ["synthetic-token-0", "synthetic-token-1"]
    assert all(connection.closed for connection in connections)


def test_runtime_rejects_admin_connection() -> None:
    # Given: runtime is accidentally configured with the migration principal.
    # When: its connection context is entered.
    with (
        pytest.raises(StorageConflictError, match="reserved for migration"),
        dsql.iam_connection("synthetic", "admin", lambda: "not-used"),
    ):
        pytest.fail("admin runtime connection must not open")
    # Then: rejection occurs before contacting a database.


@pytest.mark.parametrize("status", ["completed", "failed", "processing"])
def test_async_index_monitor_local_fixture(
    connection: psycopg.Connection[tuple[str, ...]],
    status: str,
) -> None:
    # Given: local sys.jobs and a real PostgreSQL index catalog.
    connection.execute("CREATE SCHEMA IF NOT EXISTS sys")
    connection.execute("""
    CREATE TABLE IF NOT EXISTS sys.jobs (
        job_id TEXT, status TEXT, object_name TEXT,
        job_type TEXT, start_time TIMESTAMPTZ
    )""")
    connection.execute("DELETE FROM sys.jobs")
    connection.execute(
        """INSERT INTO sys.jobs VALUES
        ('local-fixture-job',%s,'public.usage_org_date','INDEX_BUILD',now())""",
        (status,),
    )
    connection.execute(
        "UPDATE pg_index SET indisvalid=%s WHERE indexrelid='usage_org_date'::regclass",
        (status == "completed",),
    )
    statement = statements(ROOT / "backend/migrations")[1]
    try:
        # When: the production monitor observes the local job/catalog fixture.
        if status == "completed":
            dsql_migrations._finish_index(connection, statement, timeout=0)
        else:
            with pytest.raises(MigrationError, match=r"failed|timed out"):
                dsql_migrations._finish_index(connection, statement, timeout=0)
        # Then: the observed job ID is persisted, with no false completion.
        assert connection.execute(
            "SELECT job_id FROM schema_migrations WHERE statement_id=%s",
            (statement.statement_id,),
        ).fetchone() == ("local-fixture-job",)
    finally:
        connection.execute(
            """UPDATE pg_index SET indisvalid=true
            WHERE indexrelid='usage_org_date'::regclass"""
        )
        connection.execute("UPDATE schema_migrations SET job_id=null")
        connection.execute("DROP TABLE sys.jobs")
        connection.execute("DROP SCHEMA sys")
