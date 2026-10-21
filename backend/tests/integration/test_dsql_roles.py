"""Real local SQL privilege checks; AWS IAM binding needs Task22 verification."""

from typing import LiteralString

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege
from pydantic import ValidationError

from llm_gateway import dsql_roles
from llm_gateway.dsql import UsageStore
from llm_gateway.dsql_migrations import MigrationError
from llm_gateway.dsql_roles import RuntimeBindings, bootstrap_roles

from . import dsql_fixture
from .test_dsql import scope, usage

connection = dsql_fixture.connection
database_url = dsql_fixture.database_url
BINDINGS = RuntimeBindings(
    reader_arn="arn:aws:iam::123456789012:role/synthetic-reader",
    worker_arn="arn:aws:iam::123456789012:role/synthetic-worker",
)


def test_role_bootstrap_twice(connection: psycopg.Connection[tuple[str, ...]]) -> None:
    # Given: both fixed runtime roles already have their grants.
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    before = connection.execute("""SELECT grantee,table_name,privilege_type
        FROM information_schema.role_table_grants WHERE grantee LIKE 'gateway_%'
        ORDER BY grantee,table_name,privilege_type""").fetchall()
    # When: bootstrap is executed again.
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    # Then: effective table grants are unchanged.
    after = connection.execute("""SELECT grantee,table_name,privilege_type
        FROM information_schema.role_table_grants WHERE grantee LIKE 'gateway_%'
        ORDER BY grantee,table_name,privilege_type""").fetchall()
    assert after == before


def test_dsql_bootstrap_rejects_public_create(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    connection.execute("GRANT CREATE ON SCHEMA public TO PUBLIC")
    try:
        with pytest.raises(MigrationError, match="PUBLIC must not have CREATE"):
            bootstrap_roles(connection, BINDINGS)
        assert connection.execute(
            """SELECT privilege_type FROM pg_namespace,
            LATERAL aclexplode(nspacl) WHERE nspname='public'
            AND grantee=0 AND privilege_type='CREATE'"""
        ).fetchone() == ("CREATE",)
    finally:
        connection.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")


def test_bootstrap_removes_runtime_create(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute("GRANT CREATE ON SCHEMA public TO gateway_worker")
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    assert connection.execute(
        """SELECT rolname,has_schema_privilege(rolname,'public','CREATE')::text
        FROM pg_roles WHERE rolname IN ('gateway_admin_reader','gateway_worker')
        ORDER BY rolname"""
    ).fetchall() == [("gateway_admin_reader", "false"), ("gateway_worker", "false")]


def test_dsql_bootstrap_rejects_runtime_create(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute("GRANT CREATE ON SCHEMA public TO gateway_admin_reader")
    try:
        with pytest.raises(MigrationError, match="requires only USAGE"):
            bootstrap_roles(connection, BINDINGS)
        assert connection.execute(
            """SELECT has_schema_privilege(
            'gateway_admin_reader','public','CREATE')::text"""
        ).fetchone() == ("true",)
    finally:
        connection.execute("REVOKE CREATE ON SCHEMA public FROM gateway_admin_reader")


@pytest.mark.parametrize("role", ["gateway_admin_reader", "gateway_worker"])
@pytest.mark.parametrize(
    "command",
    [
        "CREATE TABLE forbidden_runtime_table (id INT)",
        "SELECT * FROM schema_migrations",
        "UPDATE audit_events SET payload='forbidden'",
    ],
)
def test_runtime_role_denies_privilege_escalation(
    connection: psycopg.Connection[tuple[str, ...]],
    role: str,
    command: LiteralString,
) -> None:
    # Given: runtime SQL privileges were bootstrapped by the migration principal.
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute(
        psycopg.sql.SQL("SET ROLE {}").format(psycopg.sql.Identifier(role))
    )
    try:
        # When: runtime attempts DDL, migration access, or ungranted mutation.
        with pytest.raises(InsufficientPrivilege):
            connection.execute(command)
        # Then: PostgreSQL itself rejects the forbidden operation.
    finally:
        connection.execute("RESET ROLE")


def test_reader_reads_but_cannot_write(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: usage exists and reader grants are installed.
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    UsageStore(connection).put_usage(usage())
    connection.execute("SET ROLE gateway_admin_reader")
    try:
        # When: a reader fetches usage and attempts a newer revision.
        rows = UsageStore(connection).query_usage(scope())
        with pytest.raises(InsufficientPrivilege):
            UsageStore(connection).put_usage(usage(2))
        # Then: querying works while storage remains unchanged.
        assert rows == [usage()]
        assert UsageStore(connection).query_usage(scope()) == rows
    finally:
        connection.execute("RESET ROLE")


@pytest.mark.parametrize("table", ["usage_events", "audit_events"])
def test_reader_cannot_delete_retention_rows(
    connection: psycopg.Connection[tuple[str, ...]], table: str
) -> None:
    # Given: the worker retention grant does not belong to the reader role.
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute("SET ROLE gateway_admin_reader")
    try:
        # When: the reader attempts deletion.
        with pytest.raises(InsufficientPrivilege):
            connection.execute(
                psycopg.sql.SQL("DELETE FROM {}").format(psycopg.sql.Identifier(table))
            )
        # Then: the database rejects the operation.
    finally:
        connection.execute("RESET ROLE")


def test_worker_writes_current_revision(
    connection: psycopg.Connection[tuple[str, ...]],
) -> None:
    # Given: worker grants are installed without DDL or admin access.
    bootstrap_roles(connection, BINDINGS, local_postgres=True)
    connection.execute("SET ROLE gateway_worker")
    try:
        # When: worker projects initial and newer revisions.
        store = UsageStore(connection)
        store.put_usage(usage())
        store.put_usage(usage(2))
        # Then: its actual allowed SQL path stores one current row.
        assert store.query_usage(scope()) == [usage(2)]
    finally:
        connection.execute("RESET ROLE")


@pytest.mark.parametrize("foreign", [False, True])
def test_iam_binding_resume_local_fixture(
    connection: psycopg.Connection[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    foreign: bool,
) -> None:
    # Given: only the AWS-specific GRANT is emulated; mapping queries use real SQL.
    connection.execute("CREATE SCHEMA sys")
    connection.execute(
        "CREATE TABLE sys.iam_pg_role_mappings (arn TEXT, pg_role_name TEXT)"
    )

    def aws_grant(
        conn: dsql_roles.Connection, command: psycopg.sql.SQL | psycopg.sql.Composed
    ) -> None:
        expected = 'AWS IAM GRANT "gateway_admin_reader" TO ' + repr(
            BINDINGS.reader_arn
        )
        assert command.as_string(conn) == expected
        conn.execute(
            "INSERT INTO sys.iam_pg_role_mappings VALUES (%s,%s)",
            (BINDINGS.reader_arn, "gateway_admin_reader"),
        )

    monkeypatch.setattr(dsql_roles, "_command", aws_grant)
    try:
        if foreign:
            connection.execute(
                "INSERT INTO sys.iam_pg_role_mappings VALUES (%s,'admin')",
                (BINDINGS.reader_arn,),
            )
        else:
            dsql_roles._bind(connection, "gateway_admin_reader", BINDINGS.reader_arn)
        # When: binding resumes after a prior grant or meets conflicting authority.
        if foreign:
            with pytest.raises(MigrationError, match="another database role"):
                dsql_roles._bind(
                    connection, "gateway_admin_reader", BINDINGS.reader_arn
                )
        else:
            dsql_roles._bind(connection, "gateway_admin_reader", BINDINGS.reader_arn)
        # Then: no duplicate mapping or privilege expansion is written.
        assert connection.execute(
            "SELECT count(*)::text FROM sys.iam_pg_role_mappings"
        ).fetchone() == ("1",)
    finally:
        connection.execute("DROP TABLE sys.iam_pg_role_mappings")
        connection.execute("DROP SCHEMA sys")


def test_malformed_iam_arn_rejected() -> None:
    # Given: deployment ARN arguments are untrusted input.
    # When: an ARN contains a SQL fragment.
    with pytest.raises(ValidationError):
        RuntimeBindings(
            reader_arn="arn:aws:iam::123456789012:role/x';DROP ROLE admin;--",
            worker_arn=BINDINGS.worker_arn,
        )
    # Then: the boundary rejects it before any SQL executes.
