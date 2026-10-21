import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from llm_gateway.dsql_models import UsageEvent
from tests.integration import (
    dsql_fixture,
    gateway_fixture,
    pipeline_fixture,
    test_providers,
)

from qa import local_chain_fixture
from qa.local_chain_assertions import observe
from qa.local_chain_fixture import Chain
from qa.provider_api_stub import ProviderAPIStub

database_endpoint = gateway_fixture.database_endpoint
connection = dsql_fixture.connection
pipeline = pipeline_fixture.pipeline
chain = local_chain_fixture.chain


@pytest.fixture(scope="session")
def database_url() -> Generator[str]:
    with contextmanager(dsql_fixture.database_url.__wrapped__)() as url:
        yield url
    parsed = urlsplit(url)
    assert parsed.port is not None
    with socket.socket() as probe:
        probe.settimeout(1)
        closed = probe.connect_ex(("127.0.0.1", parsed.port)) != 0
    Path(os.environ["LOCAL_CHAIN_EVIDENCE"], "sdk-postgres-cleanup.json").write_text(
        json.dumps({"ownedContainerRemoved": True, "portClosed": closed})
    )
    assert closed


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Generator[ProviderAPIStub]:
    with contextmanager(test_providers.wire.__wrapped__)(monkeypatch) as stub:
        yield stub
    closed = stub.server.socket.fileno() == -1
    joined = not stub.thread.is_alive()
    Path(os.environ["LOCAL_CHAIN_EVIDENCE"], "sdk-provider-cleanup.json").write_text(
        json.dumps({"listenerClosed": closed, "threadJoined": joined})
    )
    assert closed and joined


def render_examples(base: str, alias: str) -> dict[str, str]:
    rendered = subprocess.run(
        [
            "node",
            "--input-type=module",
            "--eval",
            "const {sdkExamples} = await import(process.argv[1]);"
            "console.log(JSON.stringify(sdkExamples({gatewayUrl:process.argv[2]},process.argv[3])));",
            os.environ["SDK_GUIDE_MODULE"],
            base,
            alias,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    examples = json.loads(rendered.stdout)
    assert set(examples) == {"curl", "Python", "JavaScript"}
    return examples


def test_rendered_sdk_examples(chain: Chain, wire: ProviderAPIStub) -> None:
    evidence = Path(os.environ["LOCAL_CHAIN_EVIDENCE"])
    catalog = chain.public.get("/v1/models")
    assert catalog.status_code == 200
    alias = catalog.json()["data"][0]["id"]
    base = str(chain.public.base_url).rstrip("/")
    examples = render_examples(base, alias)
    commands = {"curl": ["sh"], "Python": [sys.executable], "JavaScript": ["node"]}
    suffixes = {"curl": "sh", "Python": "py", "JavaScript": "mjs"}
    environment = os.environ | {"GATEWAY_API_KEY": chain.key.secret}
    environment.pop("OPENAI_API_KEY", None)
    receipts = []
    fixture = chain.pipeline[0]

    for language, source in examples.items():
        snippet = evidence / ("example." + suffixes[language])
        snippet.write_text(source)
        assert chain.key.secret not in source
        for mode in ("success", "500"):
            wire.configure(mode)
            before = {
                row["pk"]
                for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
                if row["pk"].startswith("ATTEMPT#")
            }
            count = len(wire.records)
            command = [*commands[language], str(snippet)]
            completed = subprocess.run(
                command,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert chain.key.secret not in completed.stdout + completed.stderr
            deadline = time.monotonic() + 5
            while fixture.lifecycle.active:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            rows = [
                row
                for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
                if row["pk"].startswith("ATTEMPT#") and row["pk"] not in before
            ]
            assert len(rows) == 1
            assert len(wire.records) - count == 1
            record = wire.records[-1]
            assert record.protocol == "gemini" and record.stream and record.auth_present
            event = UsageEvent.model_validate_json(rows[0]["payload"])
            event = observe(chain, event.request_id, f"sdk-{language}-{mode}")
            if mode == "success":
                assert completed.returncode == 0
                output = completed.stdout
                if language == "curl":
                    assert output.endswith("data: [DONE]\n\n")
                    frames = [
                        json.loads(line[6:])
                        for line in output.splitlines()
                        if line.startswith("data: ") and line != "data: [DONE]"
                    ]
                    output = "".join(
                        choice["delta"].get("content") or ""
                        for frame in frames
                        for choice in frame["choices"]
                    )
                assert output == "fixture hello"
                assert event.status == "settled" and event.known_cost == 12
            else:
                assert completed.returncode != 0
                assert event.status == "unknown" and event.known_cost is None
                assert event.reserved_cost > 0
            receipts.append(
                {
                    "language": language,
                    "mode": mode,
                    "argv": command,
                    "sourceSha256": hashlib.sha256(source.encode()).hexdigest(),
                    "exitCode": completed.returncode,
                    "providerRequests": 1,
                    "automaticRetries": 0,
                    "providerProtocol": record.protocol,
                    "stream": record.stream,
                    "alias": alias,
                    "responseBytes": len(completed.stdout.encode()),
                    "expectedResponseMatched": mode == "success",
                    "attemptId": event.attempt_id,
                    "requestId": event.request_id,
                    "status": event.status,
                    "knownCost": event.known_cost,
                    "reservedCost": event.reserved_cost,
                }
            )
            (evidence / "sdk-results.json").write_text(json.dumps(receipts, indent=2))

    balances = [
        row
        for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
        if row["sk"].startswith("BUDGET#")
    ]
    expected_reserved = sum(
        row["reservedCost"] for row in receipts if row["mode"] == "500"
    )
    assert balances and all(
        row["used"] == 36 and row["reserved"] == expected_reserved for row in balances
    )
    assert len(receipts) == 6 and len(wire.records) == 6
    (evidence / "sdk-ledger-summary.json").write_text(
        json.dumps(
            {
                "successes": 3,
                "unknowns": 3,
                "providerRequests": 6,
                "usedMicrodollarsPerScope": 36,
                "reservedMicrodollarsPerScope": expected_reserved,
                "scopes": len(balances),
                "rawCredentialsRecorded": False,
            },
            indent=2,
        )
    )

    wire.configure("success")
    marker = evidence / "injection-must-not-execute"
    attack = f"""'";$(touch {marker});`touch {marker}`\n"""
    rejected = []
    for target, url, model in (
        ("alias", base, attack),
        ("url", base + "/v1/" + attack, alias),
        ("stale-model", base, "no-longer-permitted"),
    ):
        for language, source in render_examples(url, model).items():
            snippet = evidence / f"invalid-{target}.{suffixes[language]}"
            snippet.write_text(source)
            completed = subprocess.run(
                [*commands[language], str(snippet)],
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert completed.returncode != 0
            assert not marker.exists()
            assert len(wire.records) == 6
            rejected.append(
                {
                    "target": target,
                    "language": language,
                    "sourceSha256": hashlib.sha256(source.encode()).hexdigest(),
                    "exitCode": completed.returncode,
                    "markerCreated": False,
                    "additionalProviderRequests": 0,
                }
            )
    assert (
        len(
            [
                row
                for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
                if row["pk"].startswith("ATTEMPT#")
            ]
        )
        == 6
    )
    (evidence / "sdk-injection-results.json").write_text(json.dumps(rejected, indent=2))
