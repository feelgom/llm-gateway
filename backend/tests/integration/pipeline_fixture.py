"""Isolated real DynamoDB/Postgres plus boto3-to-HTTP SQS/S3 fixtures."""

import json
import os
import socket
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Protocol, TypedDict

import httpx
import psycopg
import pytest
from anyio.from_thread import start_blocking_portal
from botocore.config import Config

from llm_gateway import worker
from llm_gateway.admin import create_app
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import Authority, Identity
from llm_gateway.catalog import PreparedCall
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.dsql_models import AuditEvent, UsageEvent
from llm_gateway.dsql_roles import bootstrap_roles
from llm_gateway.entities import AuthContext, UserSub, VersionStamp
from llm_gateway.events import Admission
from llm_gateway.ledger import Ledger
from tests.integration.gateway_fixture import ReadyServer
from tests.integration.gateway_seed import GatewayFixture
from tests.integration.pipeline_wire import Wire, serve
from tests.integration.test_dsql_roles import BINDINGS


class Reserve(Protocol):
    def __call__(self, identifier: str = "attempt", age: int = 0) -> UsageEvent: ...


type Pipeline = tuple[
    GatewayFixture,
    Ledger,
    Wire,
    psycopg.Connection[tuple[str, ...]],
    Reserve,
    AuthContext,
    datetime,
]


@pytest.fixture
def pipeline(
    database_endpoint: str,
    connection: psycopg.Connection[tuple[str, ...]],
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Generator[Pipeline]:
    fixture = GatewayFixture(database_endpoint)
    wire = Wire()
    server, thread = serve(wire)
    endpoint = f"http://127.0.0.1:{server.server_port}"
    for name, value in {
        "AWS_ACCESS_KEY_ID": "synthetic",
        "AWS_SECRET_ACCESS_KEY": "synthetic",
        "AWS_DEFAULT_REGION": "ap-northeast-1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_ENDPOINT_URL_DYNAMODB": database_endpoint,
        "AWS_ENDPOINT_URL_SQS": endpoint,
        "AWS_ENDPOINT_URL_S3": endpoint,
        "AWS_ENDPOINT_URL_CLOUDWATCH": endpoint,
        "LEDGER_TABLE": fixture.ledger.name,
        "CONTROL_TABLE": fixture.control.name,
        "POOL_TABLE": fixture.pool.name,
        "USAGE_QUEUE_URL": endpoint + "/queue",
        "ARCHIVE_BUCKET": "archive",
        "DSQL_ENDPOINT": "synthetic.dsql.local",
        "AWS_MAX_ATTEMPTS": "1",
        "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
    }.items():
        monkeypatch.setenv(name, value)
    attributes = [{"AttributeName": key, "AttributeType": "S"} for key in ("pk", "sk")]
    indexes = []
    for index, pk, sk in (
        ("pending-outbox", "pendingPk", "pendingSk"),
        ("unfinished-attempts", "unfinishedPk", "unfinishedSk"),
    ):
        attributes.extend(
            [
                {"AttributeName": pk, "AttributeType": "S"},
                {"AttributeName": sk, "AttributeType": "S"},
            ]
        )
        indexes.append(
            {
                "IndexName": index,
                "KeySchema": [
                    {"AttributeName": pk, "KeyType": "HASH"},
                    {"AttributeName": sk, "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        )
    fixture.ledger.delete()
    fixture.ledger = fixture.database.create_table(
        TableName=fixture.ledger.name,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=attributes,
        GlobalSecondaryIndexes=indexes,
    )
    fixture.tables["ledger"] = fixture.ledger
    bootstrap_roles(connection, BINDINGS, local_postgres=True)

    @contextmanager
    def local_connection(
        endpoint: str, user: str, token: Callable[[], str]
    ) -> Generator[psycopg.Connection[tuple[str, ...]]]:
        assert user == "gateway_worker"
        with psycopg.connect(database_url, autocommit=True) as conn:
            conn.execute("SET ROLE gateway_worker")
            yield conn

    monkeypatch.setattr(worker, "iam_connection", local_connection)
    client = fixture.session.client(
        "dynamodb",
        endpoint_url=database_endpoint,
        config=Config(retries={"max_attempts": 0}),
    )
    ledger = Ledger(client, Authority(fixture.control), fixture.ledger.name)
    now = datetime.now(UTC)
    context = ledger.control.virtual_key(fixture.key.get_secret_value(), now)
    call = PreparedCall(
        ChatRequest(model="fixture", messages=[{"role": "user", "content": "fixture"}]),
        "gemini/fixture",
        100,
        VersionStamp("ORG#fixture", "MODEL#fixture", 1),
        1,
        None,
        1,
    )

    def reserve(identifier: str = "attempt", age: int = 0) -> UsageEvent:
        return ledger.reserve(
            context,
            call,
            Admission(
                attempt_id=identifier,
                request_id="request_" + identifier,
                body_hash="a" * 64,
            ),
            now - timedelta(seconds=age),
        )

    try:
        yield fixture, ledger, wire, connection, reserve, context, now
    finally:
        if directory := os.environ.get("PIPELINE_TEST_EVIDENCE"):
            path = Path(directory) / (request.node.name + ".json")
            path.write_text(
                json.dumps(
                    {
                        "scenario": request.node.nodeid,
                        "fixture": "real DynamoDB Local/Postgres; HTTP SQS/S3",
                        "ledger": fixture.ledger.scan(ConsistentRead=True)["Items"],
                        "pool": fixture.pool.scan(ConsistentRead=True)["Items"],
                        "usage": connection.execute(
                            "SELECT payload FROM usage_events"
                        ).fetchall(),
                        "audit": connection.execute(
                            "SELECT payload FROM audit_events"
                        ).fetchall(),
                        "archive": {
                            key: json.loads(value)
                            for key, value in wire.objects.items()
                        },
                        "httpCalls": wire.calls,
                        "metricRequests": wire.metrics,
                    },
                    indent=2,
                    default=str,
                )
            )
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()
        for table in fixture.tables.values():
            table.delete()
        client.close()
        fixture.database.meta.client.close()
        if directory := os.environ.get("PIPELINE_TEST_EVIDENCE"):
            (Path(directory) / (request.node.name + "-cleanup.json")).write_text(
                json.dumps(
                    {
                        "httpPort": server.server_port,
                        "httpThreadJoined": not thread.is_alive(),
                        "httpSocketClosed": server.socket.fileno() == -1,
                        "tableDeleteCallsCompleted": list(fixture.tables),
                        "clientsClosed": True,
                    }
                )
            )


class StreamInput(TypedDict):
    Records: list[dict[str, dict[str, str | dict[str, dict[str, str]]]]]


class QueueItem(TypedDict):
    messageId: str
    body: str


class QueueInput(TypedDict):
    Records: list[QueueItem]


def stream(event: UsageEvent | AuditEvent) -> StreamInput:
    return {
        "Records": [
            {
                "dynamodb": {
                    "Keys": {"pk": {"S": "OUTBOX#" + event.event_id}},
                    "SequenceNumber": event.event_id,
                }
            }
        ]
    }


def queue(*events: UsageEvent | AuditEvent) -> QueueInput:
    return {
        "Records": [
            {
                "messageId": event.event_id,
                "body": event.model_dump_json(by_alias=True, exclude_unset=True),
            }
            for event in events
        ]
    }


@pytest.fixture
def owner_http(pipeline: Pipeline) -> Generator[httpx.Client]:
    fixture, ledger, *_ = pipeline
    app = create_app(
        AdminStore(fixture.control, ledger.client, fixture.ledger.name),
        lambda _token, _scopes: Identity(UserSub("user")),
        lambda _user: None,
    )
    server = ReadyServer(app)
    with socket.socket() as sock, start_blocking_portal() as portal:
        sock.bind(("127.0.0.1", 0))
        future = portal.start_task_soon(partial(server.serve, sockets=[sock]))
        assert server.ready.wait(10)
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{sock.getsockname()[1]}",
                headers={"Authorization": "Bearer synthetic"},
                timeout=10,
            ) as http:
                yield http
        finally:
            server.should_exit = True
            future.result(timeout=15)
