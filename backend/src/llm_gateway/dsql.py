"""Short-lived IAM connections and revision-safe PostgreSQL/DSQL projections."""

from __future__ import annotations

import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import psycopg
from psycopg import IsolationLevel, sql
from psycopg.errors import SerializationFailure, UniqueViolation

from llm_gateway.dsql_models import AuditEvent, QueryCursor, QueryScope, UsageEvent
from llm_gateway.usage_summary import UsageAggregate

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from datetime import datetime

type Connection = psycopg.Connection[tuple[str, ...]]
type Parameter = str | int | datetime | None
MAX_ATTEMPTS: Final = 5
RETENTION_BATCH_SIZE: Final = 100


class StorageConflictError(Exception):
    """An immutable event identity or cursor scope disagrees with stored state."""


@contextmanager
def iam_connection(
    endpoint: str, user: str, token: Callable[[], str]
) -> Generator[Connection]:
    """Call the bound SDK signer anew per invocation/batch; always close on exit."""
    if user == "admin":
        message = "admin is reserved for migration"
        raise StorageConflictError(message)
    with psycopg.connect(
        host=endpoint,
        dbname="postgres",
        user=user,
        password=token(),
        sslmode="verify-full",
        connect_timeout=10,
        autocommit=True,
    ) as connection:
        connection.isolation_level = IsolationLevel.REPEATABLE_READ
        yield connection


def transaction[T](connection: Connection, operation: Callable[[], T]) -> T:
    """Replay the entire transaction after OCC or concurrent first-insert races."""
    if not connection.autocommit:
        message = "transaction requires an autocommit connection"
        raise StorageConflictError(message)
    for attempt in range(MAX_ATTEMPTS):
        try:
            with connection.transaction():
                return operation()
        except (SerializationFailure, UniqueViolation):
            if attempt == MAX_ATTEMPTS - 1:
                raise
            time.sleep(secrets.randbelow((1 << attempt) * 50 + 1) / 1000)
    message = "retry attempts exhausted"
    raise StorageConflictError(message)


@dataclass(frozen=True, slots=True)
class UsageStore:
    """One batch-scoped connection; routes supply already-authorized query scopes."""

    connection: Connection

    def delete_expired(self, event: UsageEvent, cutoff: datetime) -> bool:
        """Delete only a terminal observation still at the same current revision."""
        if event.status not in {"settled", "released"} or event.updated_at > cutoff:
            return False
        return transaction(
            self.connection,
            lambda: (
                self.connection.execute(
                    "DELETE FROM usage_events WHERE attempt_id=%s AND revision=%s",
                    (event.attempt_id, event.revision),
                ).rowcount
                == 1
            ),
        )

    def prune(self, now: datetime) -> None:
        """Page past recent resolutions; delete at most 100 usage and 100 audits."""
        cutoff = now - timedelta(days=90)
        cursor: tuple[datetime, str] | None = None
        deleted = 0
        while deleted < RETENTION_BATCH_SIZE:
            after = "" if cursor is None else " AND (created_at,attempt_id) > (%s,%s)"
            parameters: tuple[Parameter, ...] = (
                (cutoff,) if cursor is None else (cutoff, *cursor)
            )
            rows = self.connection.execute(
                sql.SQL(
                    """SELECT payload FROM usage_events WHERE known_cost IS NOT NULL
                    AND created_at <= %s {} ORDER BY created_at,attempt_id LIMIT 100"""
                ).format(sql.SQL(after)),
                parameters,
            ).fetchall()
            if not rows:
                break
            for row in rows:
                event = UsageEvent.model_validate_json(row[0])
                cursor = (event.created_at, event.attempt_id)
                deleted += self.delete_expired(event, cutoff)
                if deleted == RETENTION_BATCH_SIZE:
                    break
        audits = self.connection.execute(
            """SELECT event_id FROM audit_events WHERE created_at <= %s
            ORDER BY created_at, event_id LIMIT 100""",
            (cutoff,),
        ).fetchall()
        for row in audits:
            _ = transaction(
                self.connection,
                lambda row=row: self.connection.execute(
                    "DELETE FROM audit_events WHERE event_id=%s AND created_at <= %s",
                    (row[0], cutoff),
                ),
            )

    def put_usage(self, event: UsageEvent) -> bool:
        """Replace only higher revisions, with immutable attempt identity."""

        def write() -> bool:
            row = self.connection.execute(
                "SELECT payload FROM usage_events WHERE attempt_id = %s",
                (event.attempt_id,),
            ).fetchone()
            if row is not None:
                current = UsageEvent.model_validate_json(row[0])
                identity = (
                    "org_id",
                    "team_id",
                    "key_id",
                    "user_id",
                    "request_id",
                    "created_at",
                )
                if any(
                    getattr(current, key) != getattr(event, key) for key in identity
                ):
                    message = "attempt identity conflict"
                    raise StorageConflictError(message)
                if current.revision >= event.revision:
                    return False
            values: tuple[Parameter, ...] = (
                event.revision,
                event.org_id,
                event.team_id,
                event.key_id,
                event.created_at,
                event.known_cost,
                event.reserved_cost,
                event.tokens.input,
                event.tokens.output,
                event.tokens.cache_read,
                event.tokens.cache_write,
                event.tokens.reasoning,
                event.model_dump_json(by_alias=True),
                event.attempt_id,
            )
            if row is None:
                _ = self.connection.execute(
                    """INSERT INTO usage_events (revision, org_id, team_id, key_id,
                    created_at, known_cost, reserved_cost, input_tokens, output_tokens,
                    cache_read_tokens, cache_write_tokens, reasoning_tokens, payload,
                    attempt_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    values,
                )
            else:
                _ = self.connection.execute(
                    """UPDATE usage_events SET revision=%s, org_id=%s, team_id=%s,
                    key_id=%s, created_at=%s, known_cost=%s, reserved_cost=%s,
                    input_tokens=%s, output_tokens=%s, cache_read_tokens=%s,
                    cache_write_tokens=%s, reasoning_tokens=%s, payload=%s
                    WHERE attempt_id=%s AND revision < %s""",
                    (*values, event.revision),
                )
            return True

        return transaction(self.connection, write)

    def put_audit(self, event: AuditEvent) -> bool:
        """Deduplicate immutable audit IDs; conflicting payloads fail closed."""

        def write() -> bool:
            row = self.connection.execute(
                "SELECT payload FROM audit_events WHERE event_id=%s", (event.event_id,)
            ).fetchone()
            if row is not None:
                if AuditEvent.model_validate_json(row[0]) != event:
                    message = "audit identity conflict"
                    raise StorageConflictError(message)
                return False
            _ = self.connection.execute(
                """INSERT INTO audit_events (event_id,org_id,created_at,payload)
                VALUES (%s,%s,%s,%s)""",
                (
                    event.event_id,
                    event.org_id,
                    event.created_at,
                    event.model_dump_json(by_alias=True, exclude_unset=True),
                ),
            )
            return True

        return transaction(self.connection, write)

    def query_usage(
        self, scope: QueryScope, cursor: QueryCursor | None = None
    ) -> list[UsageEvent]:
        """Read current rows in stable descending (createdAt, attemptId) order."""
        return [
            UsageEvent.model_validate_json(row[0])
            for row in self._query("usage_events", "attempt_id", scope, cursor)
        ]

    def query_audit(
        self, scope: QueryScope, cursor: QueryCursor | None = None
    ) -> list[AuditEvent]:
        """Read organization audit rows; team/key filters are not audit fields."""
        if scope.team_id is not None or scope.key_id is not None:
            message = "audit does not support team/key filters"
            raise StorageConflictError(message)
        return [
            AuditEvent.model_validate_json(row[0])
            for row in self._query("audit_events", "event_id", scope, cursor)
        ]

    def summarize(self, scope: QueryScope) -> UsageAggregate:
        """Aggregate current rows in SQL; NULL observations never become zero."""
        predicates: list[sql.Composable] = [
            sql.SQL("org_id=%s AND created_at >= %s AND created_at < %s")
        ]
        parameters: list[Parameter] = [scope.org_id, scope.start, scope.end]
        for column, value in (("team_id", scope.team_id), ("key_id", scope.key_id)):
            if value is not None:
                predicates.append(sql.SQL("{}=%s").format(sql.Identifier(column)))
                parameters.append(value)
        query = sql.SQL("""
            WITH selected AS (
                SELECT *, payload::jsonb AS data,
                    (created_at AT TIME ZONE 'Asia/Seoul')::date AS day
                FROM usage_events WHERE {where}
            ), metrics AS (
                SELECT day, jsonb_build_object(
                    'requestCount', count(*),
                    'unknownCount', count(*) - count(known_cost),
                    'knownCostMicrodollars', sum(known_cost),
                    'errorCount', count(data->>'errorCode'),
                    'errorRate', count(data->>'errorCode')::double precision
                        / nullif(count(*), 0),
                    'tokens', jsonb_build_object(
                        'input', sum(input_tokens), 'output', sum(output_tokens),
                        'cacheRead', sum(cache_read_tokens),
                        'cacheWrite', sum(cache_write_tokens),
                        'reasoning', sum(reasoning_tokens)),
                    'unknownTokens', jsonb_build_object(
                        'input', count(*) - count(input_tokens),
                        'output', count(*) - count(output_tokens),
                        'cacheRead', count(*) - count(cache_read_tokens),
                        'cacheWrite', count(*) - count(cache_write_tokens),
                        'reasoning', count(*) - count(reasoning_tokens)),
                    'latencySampleCount', count(data->>'latencyMs'),
                    'latencyP50Ms', percentile_cont(0.5) WITHIN GROUP
                        (ORDER BY (data->>'latencyMs')::double precision),
                    'latencyP95Ms', percentile_cont(0.95) WITHIN GROUP
                        (ORDER BY (data->>'latencyMs')::double precision),
                    'asOf', max((data->>'updatedAt')::timestamptz)
                ) AS value
                FROM selected GROUP BY GROUPING SETS ((), (day))
            )
            SELECT (value || jsonb_build_object('daily', (
                SELECT coalesce(jsonb_agg(value || jsonb_build_object('date', day)
                    ORDER BY day), '[]'::jsonb) FROM metrics WHERE day IS NOT NULL
            )))::text FROM metrics WHERE day IS NULL
            """).format(where=sql.SQL(" AND ").join(predicates))
        row = self.connection.execute(query, parameters).fetchone()
        if row is None:
            message = "missing aggregate result"
            raise StorageConflictError(message)
        return UsageAggregate.model_validate_json(row[0])

    def _query(
        self, table: str, key: str, scope: QueryScope, cursor: QueryCursor | None
    ) -> list[tuple[str, ...]]:
        predicates: list[sql.Composable] = [
            sql.SQL("org_id=%s AND created_at >= %s AND created_at < %s")
        ]
        parameters: list[Parameter] = [scope.org_id, scope.start, scope.end]
        for column, value in (("team_id", scope.team_id), ("key_id", scope.key_id)):
            if value is not None:
                predicates.append(sql.SQL("{}=%s").format(sql.Identifier(column)))
                parameters.append(value)
        if cursor is not None:
            if cursor.scope != scope:
                message = "cursor scope conflict"
                raise StorageConflictError(message)
            predicates.append(
                sql.SQL("(created_at, {}) < (%s,%s)").format(sql.Identifier(key))
            )
            parameters.extend((cursor.created_at, cursor.record_id))
        query = sql.SQL("""SELECT payload FROM {} WHERE {}
            ORDER BY created_at DESC, {} DESC LIMIT %s""").format(
            sql.Identifier(table),
            sql.SQL(" AND ").join(predicates),
            sql.Identifier(key),
        )
        return self.connection.execute(query, (*parameters, scope.limit)).fetchall()
