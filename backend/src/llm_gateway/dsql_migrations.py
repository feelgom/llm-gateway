"""Durable per-statement migration intent, catalog recovery, and async index wait."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from llm_gateway.dsql import Connection, StorageConflictError, transaction

if TYPE_CHECKING:
    from pathlib import Path

LEDGER: Final = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    statement_id VARCHAR(256) PRIMARY KEY,
    sql_text TEXT NOT NULL,
    sql_hash VARCHAR(64) NOT NULL,
    job_id VARCHAR(128),
    completed BOOLEAN NOT NULL,
    recovered BOOLEAN NOT NULL
)
"""


class MigrationError(Exception):
    """Migration drift or unavailable catalog state requires operator review."""


@dataclass(frozen=True, slots=True)
class Statement:
    """Only the committed CREATE TABLE/INDEX grammar is accepted by this runner."""

    statement_id: str
    text: str
    kind: str
    name: str
    table: str
    columns: str

    @property
    def digest(self) -> str:
        """Hash the exact normalized statement, including its declared definition."""
        return hashlib.sha256(self.text.encode()).hexdigest()


def statements(directory: Path) -> list[Statement]:
    """Reject arbitrary scripts instead of pretending to parse general SQL."""
    result: list[Statement] = []
    for path in sorted(directory.glob("*.sql")):
        for index, source in enumerate(path.read_text().split(";")):
            text = " ".join(source.split())
            if not text:
                continue
            match = re.fullmatch(
                r"""CREATE\ (TABLE|INDEX\ ASYNC)\ IF\ NOT\ EXISTS\ ([a-z_]+)
                (?:\ ON\ ([a-z_]+))?\ \((.+)\)""",
                text,
                flags=re.VERBOSE,
            )
            if match is None:
                message = f"unsupported migration syntax: {path.name}:{index}"
                raise MigrationError(message)
            kind, name, table, columns = match.groups()
            result.append(
                Statement(
                    f"{path.name}:{index}", text, kind, name, table or name, columns
                )
            )
    if not result:
        message = "empty migration directory"
        raise MigrationError(message)
    return result


def _exists(connection: Connection, name: str) -> bool:
    return (
        connection.execute(
            """SELECT relname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname=%s""",
            (name,),
        ).fetchone()
        is not None
    )


def _verify(connection: Connection, statement: Statement) -> bool:
    if statement.kind == "TABLE":
        actual = connection.execute(
            """SELECT column_name, data_type, is_nullable,
            character_maximum_length::text FROM information_schema.columns
            WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position""",
            (statement.name,),
        ).fetchall()
        expected: list[tuple[str | None, ...]] = []
        for definition in statement.columns.split(","):
            name, column_type, *constraints = definition.split()
            varchar = re.fullmatch(r"VARCHAR\((\d+)\)", column_type)
            types = {
                "BIGINT": "bigint",
                "TIMESTAMPTZ": "timestamp with time zone",
                "TEXT": "text",
            }
            expected.append(
                (
                    name,
                    "character varying" if varchar else types[column_type],
                    "NO" if constraints else "YES",
                    varchar[1] if varchar else None,
                )
            )
        primary = connection.execute(
            """SELECT k.column_name FROM information_schema.table_constraints t
            JOIN information_schema.key_column_usage k
            ON t.constraint_name=k.constraint_name
            AND t.table_schema=k.table_schema AND t.table_name=k.table_name
            WHERE t.table_schema='public' AND t.table_name=%s
            AND t.constraint_type='PRIMARY KEY'""",
            (statement.name,),
        ).fetchall()
        if actual != expected or primary != [(statement.columns.split()[0],)]:
            message = f"table definition drift: {statement.name}"
            raise MigrationError(message)
        return True
    row = connection.execute(
        """SELECT i.indisvalid::text, pg_get_indexdef(i.indexrelid)
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname=%s""",
        (statement.name,),
    ).fetchone()
    if row is None:
        return False
    definition = re.sub(r" USING btree(?:_index)?", "", row[1], flags=re.IGNORECASE)
    expected_index = " ".join(
        (
            f"CREATE INDEX {statement.name}",
            f"ON public.{statement.table}",
            f"({statement.columns})",
        )
    )
    if definition != expected_index:
        message = f"index definition drift: {statement.name}"
        raise MigrationError(message)
    return row[0] == "true"


def _finish_index(
    connection: Connection,
    statement: Statement,
    *,
    timeout: float,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        job = connection.execute(
            """SELECT job_id, status FROM sys.jobs WHERE object_name=%s
            AND job_type='INDEX_BUILD' ORDER BY start_time DESC LIMIT 1""",
            (f"public.{statement.name}",),
        ).fetchone()
        if job is not None:
            _ = connection.execute(
                "UPDATE schema_migrations SET job_id=%s WHERE statement_id=%s",
                (job[0], statement.statement_id),
            )
            if job[1] == "failed":
                message = f"index build failed: {statement.name}"
                raise MigrationError(message)
        if _verify(connection, statement):
            return
        if time.monotonic() >= deadline:
            message = f"index wait timed out: {statement.name}"
            raise MigrationError(message)
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))


def migrate(
    connection: Connection,
    directory: Path,
    *,
    local_postgres: bool = False,
    index_timeout: float = 120,
) -> None:
    """Run admin migrations; local mode explicitly uses synchronous indexes."""
    if not connection.autocommit:
        message = "migration requires autocommit for separate DDL and DML"
        raise StorageConflictError(message)
    pending = statements(directory)
    _ = _ddl(connection, LEDGER.encode())
    recorded = {
        row[0]
        for row in connection.execute("SELECT statement_id FROM schema_migrations")
    }
    if recorded - {statement.statement_id for statement in pending}:
        message = "recorded migration removed from source"
        raise MigrationError(message)
    for statement in pending:
        _apply(
            connection, statement, local_postgres=local_postgres, timeout=index_timeout
        )


def _claim(connection: Connection, statement: Statement) -> tuple[str, ...]:
    row = connection.execute(
        """SELECT sql_hash, completed::text, sql_text FROM schema_migrations
        WHERE statement_id=%s""",
        (statement.statement_id,),
    ).fetchone()
    if row is not None:
        if row[2] != statement.text:
            message = f"migration SQL/hash drift: {statement.statement_id}"
            raise MigrationError(message)
        return row[:2]
    if _exists(connection, statement.name):
        message = f"untracked existing relation: {statement.name}"
        raise MigrationError(message)
    _ = connection.execute(
        """INSERT INTO schema_migrations
        (statement_id,sql_text,sql_hash,completed,recovered)
        VALUES (%s,%s,%s,false,false)""",
        (statement.statement_id, statement.text, statement.digest),
    )
    return (statement.digest, "false")


def _ddl(connection: Connection, command: bytes) -> str | None:
    def execute() -> str | None:
        with connection.cursor() as cursor:
            _ = cursor.execute(command)
            row = cursor.fetchone() if cursor.description is not None else None
            return row[0] if row is not None else None

    return transaction(connection, execute)


def _apply(
    connection: Connection,
    statement: Statement,
    *,
    local_postgres: bool,
    timeout: float,
) -> None:

    digest, completed = transaction(connection, lambda: _claim(connection, statement))
    if digest != statement.digest:
        message = f"migration hash drift: {statement.statement_id}"
        raise MigrationError(message)
    exists = _exists(connection, statement.name)
    if completed == "true":
        if not exists or not _verify(connection, statement):
            message = f"completed migration missing or invalid: {statement.name}"
            raise MigrationError(message)
        return
    if exists:
        _ = connection.execute(
            "UPDATE schema_migrations SET recovered=true WHERE statement_id=%s",
            (statement.statement_id,),
        )
    else:
        command = (
            statement.text.replace("INDEX ASYNC", "INDEX")
            if local_postgres
            else statement.text
        )
        job_id = _ddl(connection, command.encode())
        if job_id is not None:
            _ = connection.execute(
                "UPDATE schema_migrations SET job_id=%s WHERE statement_id=%s",
                (job_id, statement.statement_id),
            )
    if statement.kind != "TABLE" and not local_postgres:
        _finish_index(connection, statement, timeout=timeout)
    if not _verify(connection, statement):
        message = f"migration catalog incomplete: {statement.name}"
        raise MigrationError(message)
    _ = connection.execute(
        "UPDATE schema_migrations SET completed=true WHERE statement_id=%s",
        (statement.statement_id,),
    )
