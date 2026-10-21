"""Long-lived fixture host, invoked only by local_service.py; not a passing QA claim."""

import json
import os
import time
from pathlib import Path

import pytest
from llm_gateway import reconcile, worker
from tests.integration import dsql_fixture, pipeline_fixture, test_providers

from qa import local_chain_fixture, local_controls
from qa.local_chain_fixture import Chain
from qa.provider_api_stub import ProviderAPIStub

connection = dsql_fixture.connection
pipeline = pipeline_fixture.pipeline
wire = test_providers.wire
chain = local_chain_fixture.chain
controls = local_controls.controls


@pytest.fixture
def database_endpoint() -> str:
    return os.environ["LOCAL_DATABASE_ENDPOINT"]


@pytest.fixture
def database_url() -> str:
    return os.environ["LOCAL_DATABASE_URL"]


def test_host(chain: Chain, wire: ProviderAPIStub) -> None:
    """Own listeners until an explicit stop file, continuously project actual outbox."""
    ready = Path(os.environ["LOCAL_SERVICE_READY"])
    stop = ready.with_suffix(".stop")
    ready.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "uiUrl": str(chain.public.base_url),
                "fixture": [
                    "local-chain",
                    "signed-JWT-PKCE",
                    "native-provider-HTTP",
                    "DynamoDB-Local",
                    "PostgreSQL",
                    "SQS-S3-HTTP",
                ],
                "status": "ready_for_browser_not_passed",
            },
            indent=2,
        )
    )
    ready.chmod(0o600)
    sink = chain.pipeline[2]
    consumed = 0
    while not stop.exists():
        reconcile.handler({}, None)
        pending = sink.messages[consumed:]
        if pending:
            assert worker.handler(
                {
                    "Records": [
                        {"messageId": str(index), "body": message}
                        for index, message in enumerate(pending)
                    ]
                },
                None,
            ) == {"batchItemFailures": []}
            consumed += len(pending)
        attempts = [
            json.loads(row["payload"])
            for row in chain.pipeline[0].ledger.scan(ConsistentRead=True)["Items"]
            if row["pk"].startswith("ATTEMPT#")
        ]
        sql = [
            json.loads(row[0])
            for row in chain.pipeline[3]
            .execute("SELECT payload FROM usage_events")
            .fetchall()
        ]
        summary = {
            "attempts": [
                {
                    key: item[key]
                    for key in ("requestId", "attemptId", "revision", "status")
                }
                for item in attempts
            ],
            "sql": [
                {
                    key: item[key]
                    for key in ("requestId", "attemptId", "revision", "status")
                }
                for item in sql
            ],
            "providerCalls": len(wire.records),
            "archiveObjects": len(sink.objects),
        }
        path = Path(os.environ["LOCAL_CHAIN_PROJECTION"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(summary))
        temporary.replace(path)
        time.sleep(0.2)
