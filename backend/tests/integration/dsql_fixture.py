"""Task5-owned PostgreSQL fixtures; never reuse an external database."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import anyio
import psycopg
import pytest
from psycopg import IsolationLevel

from llm_gateway.dsql_migrations import migrate

if TYPE_CHECKING:
    from collections.abc import Iterator
    from subprocess import CompletedProcess

ROOT = Path(__file__).resolve().parents[3]


async def docker(arguments: list[str]) -> CompletedProcess[bytes]:
    with anyio.fail_after(60):
        return await anyio.run_process(["docker", *arguments], check=False)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    container = f"llmgw-task5-{uuid4().hex}"
    started = anyio.run(
        docker,
        [
            "run",
            "--detach",
            "--rm",
            "--name",
            container,
            "--env",
            "POSTGRES_PASSWORD=task5-local-only",
            "--env",
            "POSTGRES_DB=task5",
            "--publish",
            "127.0.0.1::5432",
            "postgres:16-alpine",
        ],
    )
    assert started.returncode == 0, started.stderr.decode()
    try:
        port = (
            anyio.run(docker, ["port", container, "5432"])
            .stdout.decode()
            .strip()
            .rsplit(":", 1)[1]
        )
        deadline = time.monotonic() + 20
        while (
            anyio.run(
                docker,
                [
                    "exec",
                    container,
                    "pg_isready",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "postgres",
                    "-d",
                    "task5",
                ],
            ).returncode
            != 0
        ):
            if time.monotonic() >= deadline:
                pytest.fail("owned PostgreSQL container did not become ready")
            time.sleep(0.1)
        yield f"postgresql://postgres:task5-local-only@127.0.0.1:{port}/task5"
    finally:
        removed = anyio.run(docker, ["rm", "--force", container])
        assert removed.returncode == 0, removed.stderr.decode()


@pytest.fixture
def connection(database_url: str) -> Iterator[psycopg.Connection[tuple[str, ...]]]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.isolation_level = IsolationLevel.REPEATABLE_READ
        migrate(conn, ROOT / "backend/migrations", local_postgres=True)
        conn.execute("DELETE FROM usage_events")
        conn.execute("DELETE FROM audit_events")
        yield conn
