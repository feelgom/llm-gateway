import json
from uuid import uuid4

import pytest
from qa.provider_api_stub import ProviderAPIStub

from llm_gateway.serve import HOOK_PREFIX
from tests.integration import gateway_fixture, test_gateway_concurrency, test_providers
from tests.integration.gateway_seed import GatewayFixture
from tests.integration.test_gateway_api import wait_finished

database_endpoint = gateway_fixture.database_endpoint
gateway = gateway_fixture.gateway
wire = test_providers.wire
gate = test_gateway_concurrency.gate


@pytest.mark.parametrize(
    ("field", "value"),
    [("generation", "old"), ("microvmId", "mvm-other"), ("status", "provisioning")],
)
def test_stale_runtime_cannot_call_provider(
    gateway: GatewayFixture, wire: ProviderAPIStub, field: str, value: str
) -> None:
    # Given: the durable runtime identity no longer matches this process.
    headers = gateway.headers()
    gateway.pool.update_item(
        Key={"pk": "SLOT#0", "sk": "META"},
        UpdateExpression="SET #field = :value",
        ExpressionAttributeNames={"#field": field},
        ExpressionAttributeValues={":value": value},
    )
    # When
    response = gateway.http.get("/v1/models", headers=headers)
    # Then
    assert response.status_code == 403
    assert not wire.requests


def test_stale_release_preserves_replacement_permit(
    gateway: GatewayFixture, wire: ProviderAPIStub, gate: test_gateway_concurrency.Event
) -> None:
    # Given: a real in-flight SDK stream owns the original permit.
    headers = gateway.headers()
    replacement = str(uuid4())
    with gateway.http.stream(
        "POST",
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        },
    ) as response:
        lines = response.iter_lines()
        assert next(line for line in lines if line.startswith("data: "))
        gateway.pool.update_item(
            Key={"pk": "SLOT#0", "sk": "PERMIT#0"},
            UpdateExpression="SET attemptId = :new",
            ExpressionAttributeValues={":new": replacement},
        )
        # When: the old request completes and attempts its conditional release.
        gate.set()
        assert "data: [DONE]" in list(lines)
    wait_finished(gateway)
    # Then
    assert (
        gateway.pool.get_item(
            Key={"pk": "SLOT#0", "sk": "PERMIT#0"}, ConsistentRead=True
        )["Item"]["attemptId"]
        == replacement
    )
    assert len(wire.requests) == 1


def test_suspend_cancels_active_request_before_client_close(
    gateway: GatewayFixture, wire: ProviderAPIStub, gate: test_gateway_concurrency.Event
) -> None:
    # Given: an active request waiting for native usage.
    original = gateway.lifecycle.clients
    assert original is not None
    with gateway.http.stream(
        "POST",
        "/v1/chat/completions",
        headers=gateway.headers(),
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        },
    ) as response:
        lines = response.iter_lines()
        assert next(line for line in lines if line.startswith("data: "))
        # When: the real hook listener suspends this runtime.
        suspended = gateway.http.post(gateway.hooks_url + HOOK_PREFIX + "/suspend")
        # Then: reservation survives, no DONE can claim completion, and clients close.
        assert suspended.status_code == 200
        assert gateway.attempt()["status"] == "unknown"
        assert not gateway.lifecycle.active
        assert gateway.lifecycle.clients is None
        assert original.http.is_closed
        remaining = list(lines)
        assert "event: error" in remaining
        assert "data: [DONE]" not in remaining
    gate.set()
    assert len(wire.requests) == 1
    assert (
        gateway.http.post(gateway.hooks_url + HOOK_PREFIX + "/resume").status_code
        == 200
    )
    resumed = gateway.lifecycle.clients
    assert resumed is not None
    assert resumed.session is not original.session
    assert resumed.ledger is not original.ledger
    assert resumed.control is not original.control
    assert resumed.secrets is not original.secrets


def test_disabled_model_is_not_listed(gateway: GatewayFixture) -> None:
    # Given
    gateway.control.update_item(
        Key={"pk": "ORG#fixture", "sk": "MODEL#fixture"},
        UpdateExpression="SET enabled = :disabled",
        ExpressionAttributeValues={":disabled": False},
    )
    # When
    response = gateway.http.get("/v1/models", headers=gateway.headers())
    # Then
    assert response.status_code == 200
    assert response.json()["data"] == []


def test_provider_exception_content_is_private(
    gateway: GatewayFixture,
    wire: ProviderAPIStub,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Given: synthetic sensitive upstream text is deliberately returned as an error.
    canary = "private-task5-upstream-canary"
    wire.error_message = canary
    wire.configure("500")
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=gateway.headers(),
        json={"model": "fixture", "messages": [{"role": "user", "content": canary}]},
    )
    # Then
    wait_finished(gateway)
    captured = capsys.readouterr()
    assert response.status_code == 502
    assert canary not in response.text + captured.out + captured.err + caplog.text
    stored = gateway.ledger.scan(ConsistentRead=True)["Items"]
    assert canary not in json.dumps(stored, default=str)
