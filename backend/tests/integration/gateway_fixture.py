"""Real HTTP/DynamoDB fixture with synthetic Secrets Manager credentials."""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Generator
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import uuid4

import boto3
import httpx
import pytest
import uvicorn
from anyio.from_thread import start_blocking_portal
from botocore.exceptions import ConnectionClosedError, EndpointConnectionError
from fastapi import FastAPI

from llm_gateway.provider_credentials import SecretValue
from llm_gateway.serve import HOOK_PREFIX, applications
from tests.integration.gateway_seed import GatewayFixture


class FixtureSecrets:
    def get_secret_value(self, *, SecretId: str) -> SecretValue:  # noqa: N803
        return {"SecretString": "synthetic-provider-key"}


class ReadyServer(uvicorn.Server):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(uvicorn.Config(app, access_log=False, log_level="critical"))
        self.ready = threading.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self.ready.set()


@pytest.fixture(scope="module")
def database_endpoint() -> Generator[str]:
    name = "gateway-task5-" + uuid4().hex[:12]
    docker = shutil.which("docker")
    assert docker is not None
    subprocess.run(  # noqa: S603 - fixed image and owned local container
        [
            docker,
            "run",
            "--rm",
            "-d",
            "--name",
            name,
            "-p",
            "127.0.0.1::8000",
            "amazon/dynamodb-local:3.3.0",
            "-jar",
            "DynamoDBLocal.jar",
            "-inMemory",
            "-sharedDb",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        mapping = subprocess.check_output(  # noqa: S603 - owned container
            [docker, "port", name, "8000/tcp"], text=True, timeout=10
        )
        endpoint = "http://127.0.0.1:" + mapping.strip().rsplit(":", 1)[1]
        client = boto3.Session(
            aws_access_key_id="synthetic",
            aws_secret_access_key="synthetic",  # noqa: S106 - DynamoDB Local only
            region_name="ap-northeast-1",
        ).client("dynamodb", endpoint_url=endpoint)
        deadline = time.monotonic() + 30
        while True:
            try:
                client.list_tables()
                break
            except (ConnectionClosedError, EndpointConnectionError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield endpoint
        client.close()
    finally:
        subprocess.run(  # noqa: S603 - owned container
            [docker, "rm", "-f", name], check=True, capture_output=True, timeout=15
        )
        if directory := os.environ.get("GATEWAY_TEST_EVIDENCE"):
            (Path(directory) / (name + "-cleanup.json")).write_text(
                json.dumps(
                    {
                        "container": name,
                        "dockerRemovalExit": 0,
                        "fixture": "DynamoDB Local; synthetic credentials",
                    }
                )
            )


@pytest.fixture
def gateway(
    database_endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Generator[GatewayFixture]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "synthetic")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ENDPOINT_URL_DYNAMODB", database_endpoint)
    fixture = GatewayFixture(database_endpoint)
    api, hooks = applications(fixture.lifecycle)
    # Both listeners share an event loop just like the production entrypoint.
    with start_blocking_portal() as portal:
        servers, futures, sockets, urls = [], [], [], []
        for app in (api, hooks):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            server = ReadyServer(app)
            futures.append(
                portal.start_task_soon(partial(server.serve, sockets=[sock]))
            )
            assert server.ready.wait(10)
            servers.append(server)
            sockets.append(sock)
            urls.append(f"http://127.0.0.1:{sock.getsockname()[1]}")
        try:
            with httpx.Client(base_url=urls[0], timeout=15) as http:
                fixture.http = http
                fixture.hooks_url = urls[1]
                run = {
                    "microvmId": "mvm-fixture",
                    "runHookPayload": json.dumps(
                        {
                            "slot": 0,
                            "generation": fixture.generation,
                            "config": {
                                "poolTable": fixture.pool.name,
                                "controlTable": fixture.control.name,
                                "ledgerTable": fixture.ledger.name,
                                "region": "ap-northeast-1",
                            },
                        }
                    ),
                }
                assert (
                    http.post(urls[1] + HOOK_PREFIX + "/run", json=run).status_code
                    == 200
                )
                clients = fixture.lifecycle.clients
                assert clients is not None
                fixture.lifecycle.clients = replace(clients, secrets=FixtureSecrets())
                yield fixture
        finally:
            portal.call(fixture.lifecycle.close)
            if directory := os.environ.get("GATEWAY_TEST_EVIDENCE"):
                rows = fixture.ledger.scan(ConsistentRead=True)["Items"]
                (Path(directory) / (fixture.generation + "-state.json")).write_text(
                    json.dumps(
                        {
                            "scenario": request.node.nodeid,
                            "independentLedgerScan": rows,
                            "pool": fixture.pool.scan(ConsistentRead=True)["Items"],
                        },
                        default=str,
                        indent=2,
                    )
                )
            for server in servers:
                server.should_exit = True
            for future in futures:
                future.result(timeout=15)
            for sock in sockets:
                sock.close()
            if directory := os.environ.get("GATEWAY_TEST_EVIDENCE"):
                (Path(directory) / (fixture.generation + "-listeners.json")).write_text(
                    json.dumps(
                        {
                            "listeners": urls,
                            "serverTasksJoined": all(f.done() for f in futures),
                            "activeRequests": len(fixture.lifecycle.active),
                            "runtimeClientsClosed": fixture.lifecycle.clients is None,
                        }
                    )
                )
            for table in fixture.tables.values():
                table.delete()
            fixture.database.meta.client.close()
