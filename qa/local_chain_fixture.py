"""Real product HTTP chain; synthetic identity, Secrets and MicroVM destination only."""

import json
import os
import socket
import subprocess
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx
import jwt
import psycopg
import pytest
from anyio.from_thread import start_blocking_portal
from cryptography.hazmat.primitives.asymmetric import rsa
from llm_gateway.admin import create_app
from llm_gateway.admin_models import KeyCreated
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import CognitoVerifier
from llm_gateway.dsql import UsageStore
from llm_gateway.serve import HOOK_PREFIX, applications
from pydantic import SecretStr
from tests.integration.gateway_fixture import FixtureSecrets, ReadyServer
from tests.integration.pipeline_fixture import Pipeline

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class Chain:
    public: httpx.Client
    admin: httpx.Client
    key: KeyCreated
    pipeline: Pipeline


@pytest.fixture
def chain(pipeline: Pipeline, database_url: str, tmp_path: Path) -> Generator[Chain]:
    fixture, ledger, *_ = pipeline
    signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = CognitoVerifier(
        "https://synthetic.invalid/pool", "synthetic", {"local": signing.public_key()}
    )
    token = jwt.encode(
        {
            "sub": "user",
            "iss": verifier.issuer,
            "client_id": verifier.client_id,
            "token_use": "access",
            "scope": "gateway/read gateway/write",
            "exp": int(time.time()) + 3600,
        },
        signing,
        algorithm="RS256",
        headers={"kid": "local"},
    )

    def reader[T](query: Callable[..., T]) -> Callable[..., T]:
        """Production's per-call reader role; only the DSQL IAM login is replaced."""

        def read(*arguments: object) -> T:
            with psycopg.connect(database_url, autocommit=True) as connection:
                connection.execute("SET ROLE gateway_admin_reader")
                return query(UsageStore(connection), *arguments)

        return read

    admin = create_app(
        AdminStore(fixture.control, ledger.client, fixture.ledger.name),
        verifier.verify,
        lambda _subject: None,
        usage=reader(UsageStore.query_usage),
        usage_summary=reader(UsageStore.summarize),
        audit=reader(UsageStore.query_audit),
    )
    api, hooks = applications(fixture.lifecycle)
    servers, futures, sockets, urls = [], [], [], []
    process = None
    with start_blocking_portal() as portal:
        try:
            for app in (api, hooks, admin):
                sock = socket.socket()
                sock.bind(("127.0.0.1", 0))
                server = ReadyServer(app)
                sockets.append(sock)
                servers.append(server)
                futures.append(
                    portal.start_task_soon(partial(server.serve, sockets=[sock]))
                )
                assert server.ready.wait(10)
                urls.append(f"http://127.0.0.1:{sock.getsockname()[1]}")
            payload = json.dumps(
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
            )
            fixture.pool.update_item(
                Key={"pk": "SLOT#0", "sk": "META"},
                UpdateExpression="SET clientToken=:g, createdAt=:now, runInput=:input",
                ExpressionAttributeValues={
                    ":g": fixture.generation,
                    ":now": int(time.time()),
                    ":input": {
                        "imageIdentifier": "synthetic",
                        "imageVersion": "1",
                        "clientToken": fixture.generation,
                        "runHookPayload": payload,
                    },
                },
            )
            with httpx.Client(timeout=15) as client:
                assert (
                    client.post(
                        urls[1] + HOOK_PREFIX + "/run",
                        json={"microvmId": "mvm-fixture", "runHookPayload": payload},
                    ).status_code
                    == 200
                )
            clients = fixture.lifecycle.clients
            assert clients is not None
            fixture.lifecycle.clients = replace(clients, secrets=FixtureSecrets())
            ready = tmp_path / "router.json"
            environment = os.environ | {
                "AWS_REGION": "ap-northeast-1",
                "MICROVM_IMAGE_ARN": "synthetic",
                "MICROVM_IMAGE_VERSION": "1",
                "MICROVM_EXECUTION_ROLE_ARN": "synthetic",
                "WEB_ORIGIN": "http://127.0.0.1",
                "LOCAL_RUNTIME_URL": urls[0],
                "LOCAL_ADMIN_URL": urls[2],
                "LOCAL_AUTH_TOKEN": token,
                "LOCAL_CHAIN_PROJECTION": str(tmp_path / "projection.json"),
                "LOCAL_ROUTER_READY": str(ready),
            }
            environment.pop("AWS_PROFILE", None)
            environment.pop("AWS_DEFAULT_PROFILE", None)
            with (tmp_path / "router.log").open("w") as log:
                process = subprocess.Popen(
                    ["node", str(ROOT / "qa/local_router.mjs")],
                    env=environment,
                    stdout=log,
                    stderr=log,
                )
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert process.poll() is None, (tmp_path / "router.log").read_text()
                assert time.monotonic() < deadline
                time.sleep(0.02)
            router = json.loads(ready.read_text())
            if os.environ.get("LOCAL_SERVICE_READY"):
                os.environ["LOCAL_CHAIN_PROJECTION"] = str(tmp_path / "projection.json")
            with httpx.Client(
                base_url=urls[2],
                headers={"Authorization": "Bearer " + token},
                timeout=15,
            ) as admin_http:
                assert (
                    admin_http.get(
                        "/admin/me", headers={"Authorization": "Bearer forged"}
                    ).status_code
                    == 401
                )
                issued = admin_http.post(
                    "/admin/organizations/fixture/keys",
                    json={
                        "teamId": "team",
                        "ownerUserSub": "user",
                        "name": "Local synthetic",
                        "allowedModels": ["fixture"],
                        "expiresAt": (
                            datetime.now(UTC) + timedelta(days=1)
                        ).isoformat(),
                        "policyVersion": 1,
                        "expectedVersion": 1,
                    },
                )
                assert issued.status_code == 201, issued.status_code
                key = KeyCreated.model_validate(issued.json())
                fixture.key = SecretStr(key.secret)
                with httpx.Client(
                    base_url=router["url"],
                    headers={"Authorization": "Bearer " + key.secret},
                    timeout=20,
                ) as public:
                    yield Chain(public, admin_http, key, pipeline)
            if directory := os.environ.get("LOCAL_CHAIN_EVIDENCE"):
                (Path(directory) / (fixture.generation + "-boundary.json")).write_text(
                    json.dumps(
                        {
                            "router": router,
                            "runtime": urls[0],
                            "admin": urls[2],
                            "jwtSignatureVerified": True,
                            "adminIssuedKeyId": key.key_id,
                            "rawKeyRecorded": False,
                            "cloudCalls": 0,
                            "pkce": "not exercised by HTTP scenario; browser handoff required",
                        },
                        indent=2,
                    )
                )
        finally:
            if process is not None:
                process.terminate()
                process.wait(timeout=10)
            portal.call(fixture.lifecycle.close)
            for server in servers:
                server.should_exit = True
            for future in futures:
                future.result(timeout=15)
            for sock in sockets:
                sock.close()
            if directory := os.environ.get("LOCAL_CHAIN_EVIDENCE"):
                (
                    Path(directory) / (fixture.generation + "-runtime-cleanup.json")
                ).write_text(
                    json.dumps(
                        {
                            "routerExit": None
                            if process is None
                            else process.returncode,
                            "serverTasksJoined": all(f.done() for f in futures),
                            "runtimeClientsClosed": fixture.lifecycle.clients is None,
                            "listenersClosed": all(
                                sock.fileno() == -1 for sock in sockets
                            ),
                        }
                    )
                )
