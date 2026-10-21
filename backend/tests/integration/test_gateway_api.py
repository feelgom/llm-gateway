import json
import time
from collections.abc import Callable
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import JsonValue
from qa.provider_api_stub import ProviderAPIStub

from llm_gateway.lifecycle import Lifecycle
from llm_gateway.serve import applications
from tests.integration import gateway_fixture, test_providers
from tests.integration.gateway_fixture import GatewayFixture

database_endpoint = gateway_fixture.database_endpoint
gateway = gateway_fixture.gateway
wire = test_providers.wire


def test_models_without_runtime_clients_fails_closed() -> None:
    # Given: readiness alone cannot supply runtime identity or permit ownership.
    lifecycle = Lifecycle()
    lifecycle.ready = True
    api, _ = applications(lifecycle)
    # When
    with TestClient(api) as client:
        response = client.get("/v1/models")
    # Then
    assert response.status_code == 503


def test_models_uses_current_allowed_catalog(gateway: GatewayFixture) -> None:
    # Given / When: the real API sees a valid current permit and virtual key.
    response = gateway.http.get("/v1/models", headers=gateway.headers())
    # Then
    assert response.status_code == 200
    assert [m["id"] for m in response.json()["data"]] == ["fixture"]


@pytest.mark.parametrize("stream", [False, True])
def test_chat_settles_before_success(
    gateway: GatewayFixture, wire: ProviderAPIStub, *, stream: bool
) -> None:
    # Given
    headers = gateway.headers()
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "max_completion_tokens": 30,
            "stream": stream,
        },
    )
    # Then: actual HTTP, installed SDK native wire, and independent DDB state agree.
    assert response.status_code == 200, response.text
    assert "fixture hello" in response.text if not stream else "[DONE]" in response.text
    assert len(wire.requests) == 1
    attempt = gateway.attempt()
    assert attempt["status"] == "settled"
    assert attempt["knownCost"] == 12
    balances = [
        row
        for row in gateway.ledger.scan(ConsistentRead=True)["Items"]
        if row["sk"].startswith("BUDGET#")
    ]
    assert {row["sk"].split("#")[1] for row in balances} == {
        "organization",
        "team",
        "key",
        "account",
    }
    assert all(row["used"] == 12 and row["reserved"] == 0 for row in balances)


@pytest.mark.parametrize(
    "mode", ["missing_usage", "401", "429", "500", "malformed", "timeout", "disconnect"]
)
@pytest.mark.parametrize("stream", [False, True])
def test_provider_failure_retains_reservation(
    gateway: GatewayFixture,
    wire: ProviderAPIStub,
    mode: str,
    record_property: Callable[[str, JsonValue], None],
    *,
    stream: bool,
) -> None:
    # Given
    wire.configure(mode)
    headers = gateway.headers()
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "max_completion_tokens": 30,
            "stream": stream,
        },
    )
    # Then
    assert response.status_code >= 400 or (stream and "event: error" in response.text)
    assert "[DONE]" not in response.text
    assert len(wire.requests) == 1
    wait_finished(gateway)
    attempt = gateway.attempt()
    record_property("attempt", attempt)
    assert attempt["status"] == "unknown"
    assert attempt["knownCost"] is None
    assert attempt["reservedCost"] > 0
    balances = [
        row
        for row in gateway.ledger.scan(ConsistentRead=True)["Items"]
        if row["sk"].startswith("BUDGET#")
    ]
    assert {row["sk"].split("#")[1] for row in balances} == {
        "organization",
        "team",
        "key",
        "account",
    }
    assert all(
        row["used"] == 0 and row["reserved"] == attempt["reservedCost"]
        for row in balances
    )


def wait_finished(gateway: GatewayFixture) -> None:
    deadline = time.monotonic() + 5
    while gateway.lifecycle.active:
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"{", 400),
        (b"\xff", 400),
        (b"x" * (1024 * 1024 + 1), 413),
        (b'{"model":"fixture","messages":[]}', 400),
    ],
)
def test_bad_body_never_reserves(
    gateway: GatewayFixture, wire: ProviderAPIStub, body: bytes, status: int
) -> None:
    # Given / When
    response = gateway.http.post(
        "/v1/chat/completions", headers=gateway.headers(), content=body
    )
    # Then
    assert response.status_code == status
    assert not wire.requests
    assert not gateway.attempt()
    wait_finished(gateway)
    assert "Item" not in gateway.pool.get_item(
        Key={"pk": "SLOT#0", "sk": "PERMIT#0"}, ConsistentRead=True
    )


@pytest.mark.parametrize(
    "field", ["x-gateway-generation", "x-gateway-request-id", "x-gateway-attempt-id"]
)
def test_forged_ownership_keeps_real_permit(
    gateway: GatewayFixture, wire: ProviderAPIStub, field: str
) -> None:
    # Given
    headers = gateway.headers()
    headers[field] = str(uuid4())
    # When
    response = gateway.http.get("/v1/models", headers=headers)
    # Then
    assert response.status_code == 403
    assert not wire.requests
    assert "Item" in gateway.pool.get_item(
        Key={"pk": "SLOT#0", "sk": "PERMIT#0"}, ConsistentRead=True
    )


def test_expired_deadline_never_restarts_840_seconds(
    gateway: GatewayFixture, wire: ProviderAPIStub
) -> None:
    # Given: permit cleanup grace remains, but execution deadline passed.
    headers = gateway.headers()
    gateway.pool.update_item(
        Key={"pk": "SLOT#0", "sk": "PERMIT#0"},
        UpdateExpression="SET expiresAt = :expiry",
        ExpressionAttributeValues={":expiry": int(time.time()) + 119},
    )
    # When
    response = gateway.http.get("/v1/models", headers=headers)
    # Then
    assert response.status_code == 408
    assert not wire.requests


@pytest.mark.parametrize(
    ("denial", "status"), [("auth", 401), ("budget", 429), ("rate", 429)]
)
def test_admission_denial_sends_no_provider_request(
    gateway: GatewayFixture, wire: ProviderAPIStub, denial: str, status: int
) -> None:
    # Given
    headers = gateway.headers()
    if denial == "auth":
        headers["authorization"] = "Bearer malformed"
    else:
        field = "monthlyBudgetMicrodollars" if denial == "budget" else "rpm"
        gateway.control.update_item(
            Key={"pk": "ORG#fixture", "sk": "POLICY#organization#fixture"},
            UpdateExpression="SET #field = :zero",
            ExpressionAttributeNames={"#field": field},
            ExpressionAttributeValues={":zero": 1 if denial == "rate" else 0},
        )
        if denial == "rate":
            for window in (int(time.time()) // 60, int(time.time()) // 60 + 1):
                gateway.ledger.put_item(
                    Item={
                        "pk": "ORG#fixture",
                        "sk": f"RPM#organization#fixture#{window}",
                        "count": 1,
                    }
                )
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "fixture", "messages": [{"role": "user", "content": "hello"}]},
    )
    # Then
    assert response.status_code == status, response.text
    assert not wire.requests
    assert not gateway.attempt()


def test_duplicate_idempotency_never_calls_twice(
    gateway: GatewayFixture, wire: ProviderAPIStub
) -> None:
    # Given: one completed request under the same credential and idempotency key.
    body = {"model": "fixture", "messages": [{"role": "user", "content": "hello"}]}
    headers = gateway.headers() | {"idempotency-key": "same"}
    assert (
        gateway.http.post(
            "/v1/chat/completions", headers=headers, json=body
        ).status_code
        == 200
    )
    wait_finished(gateway)
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=gateway.headers() | {"idempotency-key": "same"},
        json=body,
    )
    # Then
    assert response.status_code == 409
    assert len(wire.requests) == 1
    assert not gateway.attempt()


def test_tool_arguments_survive_ordered_stream(
    gateway: GatewayFixture, wire: ProviderAPIStub
) -> None:
    # Given
    body = {
        "model": "fixture",
        "messages": [{"role": "user", "content": "weather"}],
        "stream": True,
        "tools": [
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
        ],
    }
    # When
    response = gateway.http.post(
        "/v1/chat/completions", headers=gateway.headers(), json=body
    )
    # Then
    frames = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    fragments = [
        tool["function"].get("arguments", "")
        for frame in frames
        for choice in frame["choices"]
        for tool in choice.get("delta", {}).get("tool_calls", [])
    ]
    assert json.loads("".join(fragments)) == {"city": "Seoul"}
    assert response.text.endswith("data: [DONE]\n\n")
    assert len(wire.requests) == 1
