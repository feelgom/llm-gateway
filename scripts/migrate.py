#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = []
# ///
# How to run: uv run --project backend --extra worker python scripts/migrate.py --help
"""Migrate with admin IAM authentication or an explicit loopback PostgreSQL fixture."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg
from botocore.session import Session
from botocore.signers import dsql_generate_db_connect_admin_auth_token
from llm_gateway.deployment_env import env_value
from llm_gateway.dsql_migrations import migrate
from llm_gateway.dsql_roles import RuntimeBindings, bootstrap_roles
from psycopg.conninfo import conninfo_to_dict

if TYPE_CHECKING:
    from collections.abc import Sequence


class Options(argparse.Namespace):
    """Argparse mutates these typed options at the CLI boundary."""

    endpoint: str | None = None
    profile: str = ""
    local_postgres: bool = False
    reader_role_arn: str = ""
    worker_role_arn: str = ""


def main(argv: Sequence[str] | None = None) -> None:
    """Keep local fixture authentication entirely separate from the DSQL admin path."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--endpoint")
    _ = parser.add_argument("--profile", default=env_value("AWS_PROFILE"))
    _ = parser.add_argument("--local-postgres", action="store_true")
    _ = parser.add_argument("--reader-role-arn", default=env_value("GATEWAY_READER_ROLE_ARN"))
    _ = parser.add_argument("--worker-role-arn", default=env_value("GATEWAY_WORKER_ROLE_ARN"))
    args = parser.parse_args(argv, namespace=Options())
    bindings = RuntimeBindings(
        reader_arn=args.reader_role_arn, worker_arn=args.worker_role_arn
    )
    directory = Path(__file__).resolve().parents[1] / "backend/migrations"
    if args.local_postgres:
        connection_info = os.environ.get("TASK5_DATABASE_URL", "")
        if conninfo_to_dict(connection_info).get("host") not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            parser.error("local PostgreSQL mode requires a loopback TASK5_DATABASE_URL")
        if args.endpoint:
            parser.error("--endpoint cannot be combined with --local-postgres")
        with psycopg.connect(connection_info, autocommit=True) as connection:
            migrate(connection, directory, local_postgres=True)
            bootstrap_roles(connection, bindings, local_postgres=True)
        return
    endpoint = args.endpoint or env_value("GATEWAY_DSQL_ENDPOINT")
    profile: str = args.profile
    if not profile.strip():
        parser.error("missing_environment:AWS_PROFILE")
    if endpoint is None or not endpoint.endswith(".dsql.ap-northeast-1.on.aws"):
        parser.error("--endpoint must be an ap-northeast-1 DSQL hostname")
    client = Session(profile=profile).create_client(
        "dsql", region_name="ap-northeast-1"
    )
    with psycopg.connect(
        host=endpoint,
        dbname="postgres",
        user="admin",
        autocommit=True,
        password=dsql_generate_db_connect_admin_auth_token(
            client, endpoint, "ap-northeast-1"
        ),
        sslmode="verify-full",
        connect_timeout=10,
    ) as connection:
        migrate(connection, directory)
        bootstrap_roles(connection, bindings)


if __name__ == "__main__":
    main()
