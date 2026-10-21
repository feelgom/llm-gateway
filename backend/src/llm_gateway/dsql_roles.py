"""Bootstrap fixed least-privilege runtime roles and verified IAM bindings."""

from typing import Annotated, Self

from psycopg import sql
from pydantic import Field, model_validator

from llm_gateway.dsql import Connection, transaction
from llm_gateway.dsql_migrations import MigrationError
from llm_gateway.entities import Record

type RoleArn = Annotated[
    str, Field(pattern=r"^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9_+=,.@/-]{1,512}$")
]


class RuntimeBindings(Record):
    """Deployment supplies distinct reader/worker IAM role ARNs from stack outputs."""

    reader_arn: RoleArn
    worker_arn: RoleArn

    @model_validator(mode="after")
    def distinct_roles(self) -> Self:
        """Prevent one IAM principal from acquiring both runtime roles."""
        if self.reader_arn == self.worker_arn:
            message = "reader and worker IAM roles must differ"
            raise ValueError(message)
        return self


def _command(connection: Connection, command: sql.SQL | sql.Composed) -> None:
    _ = transaction(connection, lambda: connection.execute(command))


def _role(connection: Connection, name: str) -> None:
    role = connection.execute(
        """SELECT rolcanlogin::text, rolsuper::text, rolcreaterole::text,
        rolcreatedb::text, rolreplication::text, rolbypassrls::text
        FROM pg_roles WHERE rolname=%s""",
        (name,),
    ).fetchone()
    if role is None:
        _command(
            connection,
            sql.SQL("CREATE ROLE {} WITH LOGIN").format(sql.Identifier(name)),
        )
    elif role != ("true", "false", "false", "false", "false", "false"):
        message = f"unexpected runtime role privileges: {name}"
        raise MigrationError(message)
    inherited = connection.execute(
        """SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member
        WHERE r.rolname=%s""",
        (name,),
    ).fetchone()
    owned = connection.execute(
        """SELECT c.relname FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner
        WHERE r.rolname=%s LIMIT 1""",
        (name,),
    ).fetchone()
    if inherited is not None or owned is not None:
        message = f"runtime role must not inherit privileges or own tables: {name}"
        raise MigrationError(message)


def _bind(connection: Connection, name: str, arn: str) -> None:
    other_roles = connection.execute(
        """SELECT pg_role_name FROM sys.iam_pg_role_mappings
        WHERE arn=%s AND pg_role_name<>%s""",
        (arn, name),
    ).fetchall()
    if other_roles:
        message = f"IAM principal already maps to another database role: {name}"
        raise MigrationError(message)
    mappings = connection.execute(
        "SELECT arn FROM sys.iam_pg_role_mappings WHERE pg_role_name=%s",
        (name,),
    ).fetchall()
    if mappings:
        if mappings != [(arn,)]:
            message = f"unexpected IAM mapping: {name}"
            raise MigrationError(message)
        return
    _command(
        connection,
        sql.SQL("AWS IAM GRANT {} TO {}").format(
            sql.Identifier(name),
            sql.Literal(arn),
        ),
    )
    if connection.execute(
        "SELECT arn FROM sys.iam_pg_role_mappings WHERE pg_role_name=%s",
        (name,),
    ).fetchall() != [(arn,)]:
        message = f"IAM mapping was not established: {name}"
        raise MigrationError(message)


def bootstrap_roles(
    connection: Connection,
    bindings: RuntimeBindings,
    *,
    local_postgres: bool = False,
) -> None:
    """Reset fixed grants idempotently; local mode omits the AWS-only IAM binding."""
    if local_postgres:
        _command(connection, sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
    # DSQL protects the public schema; verify its ACL instead of changing it.
    if (
        connection.execute(
            """SELECT privilege_type FROM pg_namespace,
        LATERAL aclexplode(nspacl) WHERE nspname='public'
        AND grantee=0 AND privilege_type='CREATE'"""
        ).fetchone()
        is not None
    ):
        message = "PUBLIC must not have CREATE on schema public"
        raise MigrationError(message)
    for name, arn, usage, audit in (
        (
            "gateway_admin_reader",
            bindings.reader_arn,
            sql.SQL("SELECT"),
            sql.SQL("SELECT"),
        ),
        (
            "gateway_worker",
            bindings.worker_arn,
            sql.SQL("SELECT, INSERT, UPDATE, DELETE"),
            sql.SQL("SELECT, INSERT, DELETE"),
        ),
    ):
        _role(connection, name)
        identifier = sql.Identifier(name)
        if local_postgres:
            _command(
                connection,
                sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(identifier),
            )
            _command(
                connection,
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(identifier),
            )
        if connection.execute(
            """SELECT has_schema_privilege(%s,'public','USAGE')::text,
            has_schema_privilege(%s,'public','CREATE')::text""",
            (name, name),
        ).fetchone() != ("true", "false"):
            message = f"runtime role requires only USAGE on schema public: {name}"
            raise MigrationError(message)
        _command(
            connection,
            sql.SQL(
                """REVOKE ALL ON TABLE usage_events,
                audit_events, schema_migrations FROM {}"""
            ).format(identifier),
        )
        for table, privileges in (("usage_events", usage), ("audit_events", audit)):
            command = sql.SQL("GRANT {} ON TABLE {} TO {}").format(
                privileges,
                sql.Identifier(table),
                identifier,
            )
            _command(connection, command)
        if not local_postgres:
            _bind(connection, name, arn)
