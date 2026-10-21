from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import pytest
from botocore.exceptions import ClientError
from qa import provider_api_stub
from qa.provider_api_payloads import Protocol
from qa.provider_api_stub import ProviderAPIStub

from llm_gateway.catalog import PreparedCall
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.entities import AuthContext
from llm_gateway.events import Admission, Transition
from llm_gateway.ledger import Ledger
from tests.integration import gateway_fixture, test_providers
from tests.integration.gateway_fixture import GatewayFixture
from tests.integration.test_gateway_api import wait_finished

database_endpoint = gateway_fixture.database_endpoint
gateway = gateway_fixture.gateway
wire = test_providers.wire


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Iterator[Event]:
    original = provider_api_stub.payloads
    release = Event()

    def delayed(
        protocol: Protocol, *, tools: bool, usage: bool, stream: bool
    ) -> Iterator[str]:
        for index, payload in enumerate(
            original(protocol, tools=tools, usage=usage, stream=stream)
        ):
            yield payload
            if stream and index == 0:
                assert release.wait(10)

    monkeypatch.setattr(provider_api_stub, "payloads", delayed)
    try:
        yield release
    finally:
        release.set()


def test_first_delta_precedes_usage_and_settlement(
    gateway: GatewayFixture, wire: ProviderAPIStub, gate: Event
) -> None:
    # Given: native provider completion is blocked after its first wire frame.
    headers = gateway.headers()
    # When: the actual HTTP client receives the first SSE frame.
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
        first = next(line for line in lines if line.startswith("data: "))
        # Then: data arrived while native usage/EOF and durable settlement are pending.
        assert "fixture" in first
        assert gateway.attempt()["status"] == "dispatched"
        assert not gate.is_set()
        gate.set()
        assert "data: [DONE]" in list(lines)
    assert gateway.attempt()["status"] == "settled"
    assert len(wire.requests) == 1


def test_client_disconnect_preserves_unknown(
    gateway: GatewayFixture, wire: ProviderAPIStub, gate: Event
) -> None:
    # Given
    headers = gateway.headers()
    # When: disconnect before native usage can be produced.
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
        assert next(line for line in response.iter_lines() if line.startswith("data: "))
    wait_finished(gateway)
    # Then: independent durable read retains all reserved money.
    assert gateway.attempt()["status"] == "unknown"
    assert gateway.attempt()["knownCost"] is None
    assert len(wire.requests) == 1
    gate.set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
def test_settlement_write_failure_has_no_success(
    gateway: GatewayFixture,
    wire: ProviderAPIStub,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream: bool,
    persistent: bool,
) -> None:
    # Given: a storage failure at the settlement write, after real admission/dispatch.
    original = Ledger.transition

    def fail(
        self: Ledger, attempt_id: str, change: Transition, now: datetime
    ) -> UsageEvent:
        if change.status == "settled" or (persistent and change.status == "unknown"):
            raise ClientError(
                {"Error": {"Code": "InternalServerError"}}, "TransactWriteItems"
            )
        return original(self, attempt_id, change, now)

    monkeypatch.setattr(Ledger, "transition", fail)
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=gateway.headers(),
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": stream,
        },
    )
    # Then
    assert response.status_code == 503 or (stream and "event: error" in response.text)
    assert "[DONE]" not in response.text
    wait_finished(gateway)
    assert gateway.attempt()["status"] == ("dispatched" if persistent else "unknown")
    assert len(wire.requests) == 1


def test_reconciler_release_before_dispatch_prevents_provider(
    gateway: GatewayFixture, wire: ProviderAPIStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a real durable release wins while a dispatcher is delayed after reserve.
    original = Ledger.reserve

    def released(
        self: Ledger,
        context: AuthContext,
        prepared: PreparedCall,
        admission: Admission,
        now: datetime,
    ) -> UsageEvent:
        event = original(self, context, prepared, admission, now)
        self.transition(
            admission.attempt_id, Transition(status="released"), datetime.now(UTC)
        )
        return event

    monkeypatch.setattr(Ledger, "reserve", released)
    # When
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=gateway.headers(),
        json={"model": "fixture", "messages": [{"role": "user", "content": "hello"}]},
    )
    # Then: the terminal idempotent Ledger return is not permission to dispatch.
    assert response.status_code == 409
    assert gateway.attempt()["status"] == "released"
    assert not wire.requests


@pytest.mark.parametrize("stream", [False, True])
def test_success_waits_for_durable_settlement(
    gateway: GatewayFixture,
    wire: ProviderAPIStub,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream: bool,
) -> None:
    # Given: the actual settlement transaction is blocked before its durable write.
    original = Ledger.transition
    blocked, release, completed = Event(), Event(), Event()

    def held(
        self: Ledger, attempt_id: str, change: Transition, now: datetime
    ) -> UsageEvent:
        if change.status == "settled":
            blocked.set()
            assert release.wait(10)
        return original(self, attempt_id, change, now)

    monkeypatch.setattr(Ledger, "transition", held)
    headers = gateway.headers()

    def call() -> int:
        response = gateway.http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "fixture",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": stream,
            },
        )
        completed.set()
        if stream:
            assert "data: [DONE]" in response.text
        return response.status_code

    # When: native usage exists while the durable settlement write remains blocked.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(call)
        try:
            assert blocked.wait(10)
            # Then: neither final nonstream response nor SSE DONE passes the barrier.
            assert not completed.wait(0.1)
            assert gateway.attempt()["status"] == "dispatched"
        finally:
            release.set()
        assert pending.result(timeout=10) == 200
    assert gateway.attempt()["status"] == "settled"
    assert len(wire.requests) == 1
