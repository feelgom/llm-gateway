"""Metadata-only observations shared by local-chain surface scenarios."""

import json
import os
import time
from pathlib import Path
from typing import NotRequired, TypedDict

from llm_gateway import relay, worker
from llm_gateway.dsql_models import AuditEvent, UsageEvent
from pydantic import JsonValue
from tests.integration.pipeline_fixture import stream

from qa.local_chain_fixture import Chain


class ChatBody(TypedDict):
    model: str
    messages: list[dict[str, str]]
    max_completion_tokens: int
    stream: bool
    tools: NotRequired[list[dict[str, JsonValue]]]


def body(*, streaming: bool = False, tools: bool = False) -> ChatBody:
    result: ChatBody = {
        "model": "fixture",
        "messages": [{"role": "user", "content": "LOCAL_CHAIN_PRIVATE_PROMPT_34971"}],
        "max_completion_tokens": 30,
        "stream": streaming,
    }
    if tools:
        result["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": "weather",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                    },
                },
            }
        ]
    return result


def project(chain: Chain) -> None:
    fixture, _, wire, *_ = chain.pipeline
    events = [
        json.loads(row["payload"])
        for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
        if row["pk"].startswith("OUTBOX#")
    ]
    for payload in events:
        event = (
            AuditEvent.model_validate(payload)
            if "action" in payload
            else UsageEvent.model_validate(payload)
        )
        assert relay.handler(stream(event), None) == {"batchItemFailures": []}
    # Consume actual bodies accepted by the HTTP SQS fixture, not fabricated events.
    assert worker.handler(
        {
            "Records": [
                {"messageId": str(index), "body": message}
                for index, message in enumerate(wire.messages)
            ]
        },
        None,
    ) == {"batchItemFailures": []}


def observe(chain: Chain, request_id: str, label: str) -> UsageEvent:
    fixture, ledger, wire, conn, *_ = chain.pipeline
    deadline = time.monotonic() + 5
    while fixture.lifecycle.active:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    attempts = [
        UsageEvent.model_validate_json(row["payload"])
        for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
        if row["pk"].startswith("ATTEMPT#")
    ]
    event = next(item for item in attempts if item.request_id == request_id)
    project(chain)
    rows = conn.execute(
        "SELECT payload FROM usage_events WHERE attempt_id = %s", (event.attempt_id,)
    ).fetchall()
    assert len(rows) == 1
    stored = UsageEvent.model_validate_json(rows[0][0])
    assert (stored.request_id, stored.attempt_id, stored.revision) == (
        event.request_id,
        event.attempt_id,
        event.revision,
    )
    assert any(
        json.loads(raw)["requestId"] == request_id
        for raw in wire.objects.values()
        if "requestId" in json.loads(raw)
    )
    retained = json.dumps(
        {
            "ledger": fixture.ledger.scan(ConsistentRead=True)["Items"],
            "sql": rows,
            "archive": [raw.decode() for raw in wire.objects.values()],
        },
        default=str,
    )
    assert all(
        value not in retained
        for value in (
            chain.key.secret,
            "synthetic-provider-key",
            "LOCAL_CHAIN_PRIVATE_PROMPT_34971",
            "fixture hello",
        )
    )
    if directory := os.environ.get("LOCAL_CHAIN_EVIDENCE"):
        (Path(directory) / f"{label}-{event.attempt_id}.json").write_text(
            json.dumps(
                {
                    "requestId": event.request_id,
                    "attemptId": event.attempt_id,
                    "status": event.status,
                    "revision": event.revision,
                    "knownCost": event.known_cost,
                    "reservedCost": event.reserved_cost,
                    "sqlRevision": stored.revision,
                    "sameRequestIdAcrossSinks": True,
                    "privacyMatches": 0,
                    "source": "admin-issued virtual key -> Node bundle route/Pool/Intake -> runtime -> LiteLLM/native Gemini HTTP -> DDB -> relay/SQS HTTP -> worker/Postgres/S3 HTTP",
                },
                indent=2,
            )
        )
    return ledger.read(event.attempt_id)
