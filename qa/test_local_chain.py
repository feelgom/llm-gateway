"""Cross-boundary assertions, without repeating the source-stable component suites."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from botocore.exceptions import ClientError
from llm_gateway import relay, worker
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.events import Transition
from llm_gateway.ledger import Ledger
from tests.integration import (
    dsql_fixture,
    gateway_fixture,
    pipeline_fixture,
    test_gateway_concurrency,
    test_providers,
)
from tests.integration.pipeline_fixture import queue, stream
from tests.unit.test_usage_settlement import gemini_call

from qa import local_chain_fixture
from qa.local_chain_assertions import body, observe
from qa.local_chain_fixture import Chain
from qa.provider_api_stub import ProviderAPIStub

database_endpoint = gateway_fixture.database_endpoint
database_url = dsql_fixture.database_url
connection = dsql_fixture.connection
pipeline = pipeline_fixture.pipeline
wire = test_providers.wire
chain = local_chain_fixture.chain
gate = test_gateway_concurrency.gate


@pytest.mark.parametrize(
    ("streaming", "tools"), [(False, False), (True, False), (True, True)]
)
def test_success_chain(
    chain: Chain, wire: ProviderAPIStub, *, streaming: bool, tools: bool
) -> None:
    # Given: a real JWT authenticated admin issued the key used by the public client.
    models = chain.public.get("/v1/models")
    assert models.status_code == 200
    assert [item["id"] for item in models.json()["data"]] == ["fixture"]
    # When: provider native wire and metadata stores share the request identity.
    response = chain.public.post(
        "/v1/chat/completions", json=body(streaming=streaming, tools=tools)
    )
    # Then: success was durably settled before the complete public response.
    assert response.status_code == 200
    assert len(wire.records) == 1
    assert wire.records[0].protocol == "gemini"
    assert wire.records[0].has_tools == tools
    if streaming:
        assert response.text.endswith("data: [DONE]\n\n")
    if tools:
        frames = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ") and "[DONE]" not in line
        ]
        arguments = "".join(
            tool["function"].get("arguments", "")
            for frame in frames
            for choice in frame["choices"]
            for tool in choice.get("delta", {}).get("tool_calls", [])
        )
        assert json.loads(arguments) == {"city": "Seoul"}
    event = observe(chain, response.headers["x-request-id"], "success")
    assert event.status == "settled"
    assert event.known_cost == 12


def test_success_admin_usage_and_audit(chain: Chain, wire: ProviderAPIStub) -> None:
    # Given: a fresh chain whose worker has projected nothing into SQL yet.
    now = datetime.now(UTC)
    window = {
        "from": (now - timedelta(days=1)).isoformat(),
        "to": (now + timedelta(days=1)).isoformat(),
    }
    base = "/admin/organizations/fixture"
    summary = chain.admin.get(base + "/usage", params=window)
    assert summary.status_code == 200, summary.text
    assert summary.json()["requestCount"] == 0
    assert summary.json()["knownCostMicrodollars"] is None
    assert summary.json()["daily"] == []
    for path in ("/usage/requests", "/audit"):
        page = chain.admin.get(base + path, params=window)
        assert page.status_code == 200, page.text
        assert page.json() == {"items": [], "nextCursor": None}
    # When: one real completion settles and relay/worker project the outbox.
    response = chain.public.post("/v1/chat/completions", json=body())
    assert response.status_code == 200
    event = observe(chain, response.headers["x-request-id"], "admin-usage")
    # Then: the readers behind the dashboard and usage pages return those rows.
    summary = chain.admin.get(base + "/usage", params=window)
    assert summary.status_code == 200, summary.text
    assert summary.json()["requestCount"] == 1
    assert summary.json()["unknownCount"] == 0
    assert summary.json()["knownCostMicrodollars"] == 12
    assert [day["requestCount"] for day in summary.json()["daily"]] == [1]
    requests = chain.admin.get(base + "/usage/requests", params=window)
    assert requests.status_code == 200, requests.text
    assert [
        (item["requestId"], item["attemptId"], item["status"], item["knownCost"])
        for item in requests.json()["items"]
    ] == [(event.request_id, event.attempt_id, "settled", 12)]
    audit = chain.admin.get(base + "/audit", params=window)
    assert audit.status_code == 200, audit.text
    assert [
        (item["action"], item["targetId"], item["actorUserSub"])
        for item in audit.json()["items"]
    ] == [("key_created", chain.key.key_id, "user")]
    assert len(wire.records) == 1
    # And: the reads run as production's reader role; pipeline re-grants it per test.
    chain.pipeline[3].execute("REVOKE SELECT ON usage_events FROM gateway_admin_reader")
    summary = chain.admin.get(base + "/usage", params=window)
    assert summary.status_code == 503, summary.text


def test_fault_revoked_key(chain: Chain, wire: ProviderAPIStub) -> None:
    # Given: key revoked through the same real admin API.
    response = chain.admin.delete(
        f"/admin/organizations/fixture/keys/{chain.key.key_id}",
        params={"expectedVersion": 1},
    )
    assert response.status_code == 204
    # When
    response = chain.public.post("/v1/chat/completions", json=body())
    # Then
    assert response.status_code == 401
    assert not wire.requests
    assert not [
        row
        for row in chain.pipeline[0].ledger.scan()["Items"]
        if row["pk"].startswith("ATTEMPT#")
    ]


@pytest.mark.parametrize("mode", ["missing_usage", "disconnect"])
def test_fault_unknown_retains_reservation(
    chain: Chain, wire: ProviderAPIStub, mode: str
) -> None:
    # Given
    wire.configure(mode)
    # When
    response = chain.public.post("/v1/chat/completions", json=body(streaming=True))
    # Then
    assert "[DONE]" not in response.text
    assert response.status_code >= 400 or "event: error" in response.text
    event = observe(chain, response.headers["x-request-id"], mode)
    assert (
        event.status == "unknown"
        and event.known_cost is None
        and event.reserved_cost > 0
    )
    assert len(wire.records) == 1
    balances = [
        row
        for row in chain.pipeline[0].ledger.scan()["Items"]
        if row["sk"].startswith("BUDGET#")
    ]
    assert all(
        row["reserved"] == event.reserved_cost and row["used"] == 0 for row in balances
    )


def test_fault_sink_restart(
    chain: Chain, wire: ProviderAPIStub, database_url: str
) -> None:
    # Given: completed product request followed by archive HTTP failure.
    response = chain.public.post("/v1/chat/completions", json=body())
    assert response.status_code == 200
    fixture, ledger, sink, conn, *_ = chain.pipeline
    event = next(
        UsageEvent.model_validate_json(row["payload"])
        for row in fixture.ledger.scan()["Items"]
        if row["pk"].startswith("ATTEMPT#")
    )
    assert relay.handler(stream(event), None) == {"batchItemFailures": []}
    sink.fail = "put"
    assert worker.handler(queue(event), None)["batchItemFailures"]
    sink.fail = ""
    # When: a fresh worker process reads durable DDB/SQL state after failed delivery.
    restarted = subprocess.run(
        [sys.executable, "qa/local_worker.py"],
        input=json.dumps(queue(event)),
        env=os.environ | {"LOCAL_DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    receipt = json.loads(restarted.stdout)
    assert receipt["pid"] != os.getpid() and receipt["result"] == {
        "batchItemFailures": []
    }
    if directory := os.environ.get("LOCAL_CHAIN_EVIDENCE"):
        (Path(directory) / "worker-restart.json").write_text(json.dumps(receipt))
    # Then
    terminal = observe(chain, response.headers["x-request-id"], "sink-restart")
    assert terminal == ledger.read(event.attempt_id)
    assert conn.execute("SELECT count(*) FROM usage_events").fetchone() == (1,)
    assert len(wire.records) == 1


def test_fault_budget_race(chain: Chain, wire: ProviderAPIStub) -> None:
    # Given: only one request bound remains; missing usage keeps it reserved.
    fixture = chain.pipeline[0]
    bound = gemini_call().reservation_microdollars
    fixture.control.update_item(
        Key={"pk": "ORG#fixture", "sk": "POLICY#organization#fixture"},
        UpdateExpression="SET monthlyBudgetMicrodollars=:limit",
        ExpressionAttributeValues={":limit": bound},
    )
    wire.configure("missing_usage")
    # When: concurrent requests cross Node and runtime admission.
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(chain.public.post, "/v1/chat/completions", json=body())
            for _ in range(2)
        ]
        responses = [future.result(timeout=20) for future in futures]
    # Then: one admission, one denial, no overspend or duplicate provider execution.
    assert sorted(response.status_code for response in responses) == [429, 502]
    assert len(wire.records) == 1
    admitted = next(response for response in responses if response.status_code == 502)
    event = observe(chain, admitted.headers["x-request-id"], "budget-race")
    assert event.reserved_cost == bound and event.status == "unknown"


def test_fault_client_disconnect(
    chain: Chain, wire: ProviderAPIStub, gate: Event
) -> None:
    # Given / When: close the real public socket before the provider usage frame.
    with chain.public.stream(
        "POST", "/v1/chat/completions", json=body(streaming=True)
    ) as response:
        assert next(line for line in response.iter_lines() if line.startswith("data: "))
        request_id = response.headers["x-request-id"]
    deadline = time.monotonic() + 5
    while chain.pipeline[0].lifecycle.active:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    # Then: disconnect did not trigger a retry or refund.
    event = observe(chain, request_id, "client-disconnect")
    assert event.status == "unknown" and event.reserved_cost > 0
    assert len(wire.records) == 1
    gate.set()


def test_success_first_delta_before_usage(
    chain: Chain, wire: ProviderAPIStub, gate: Event
) -> None:
    # Given / When: the provider blocks final native usage until the client receives a delta.
    with chain.public.stream(
        "POST", "/v1/chat/completions", json=body(streaming=True)
    ) as response:
        lines = response.iter_lines()
        assert next(line for line in lines if line.startswith("data: "))
        fixture = chain.pipeline[0]
        attempt = next(
            json.loads(row["payload"])
            for row in fixture.ledger.scan()["Items"]
            if row["pk"].startswith("ATTEMPT#")
        )
        # Then: data passed both HTTP hops while settlement was still blocked.
        assert attempt["status"] == "dispatched" and not gate.is_set()
        gate.set()
        assert "data: [DONE]" in list(lines)
    assert (
        observe(chain, response.headers["x-request-id"], "early-delta").status
        == "settled"
    )


def test_fault_settlement_write(
    chain: Chain, wire: ProviderAPIStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: inject only the storage failure, preserving provider and ledger admissions.
    original = Ledger.transition

    def fail(
        self: Ledger, attempt_id: str, change: Transition, now: datetime
    ) -> UsageEvent:
        if change.status == "settled":
            raise ClientError(
                {"Error": {"Code": "InternalServerError"}}, "TransactWriteItems"
            )
        return original(self, attempt_id, change, now)

    monkeypatch.setattr(Ledger, "transition", fail)
    # When
    response = chain.public.post("/v1/chat/completions", json=body(streaming=True))
    # Then: no false DONE, no duplicate call, durable unknown with reservation.
    assert "[DONE]" not in response.text and "event: error" in response.text
    assert (
        observe(chain, response.headers["x-request-id"], "settlement-failure").status
        == "unknown"
    )
    assert len(wire.records) == 1
