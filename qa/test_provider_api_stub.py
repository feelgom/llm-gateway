import json
import socket
import time
from collections.abc import Iterator
from dataclasses import asdict

import httpx
import pytest

from qa.provider_api_stub import Mode, ProviderAPIStub


@pytest.fixture
def stub() -> Iterator[ProviderAPIStub]:
    with ProviderAPIStub() as server:
        yield server


@pytest.fixture(params=["/v1/chat/completions", "/api/v1/chat/completions", "/v1/messages",
                       "/v1beta/models/gemini-fixture:generateContent"])
def path(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def endpoint(path: str, stream: bool) -> str:
    return path.replace(":generateContent", ":streamGenerateContent?alt=sse") if stream else path


@pytest.mark.parametrize("tools", [False, True])
def test_native_json_response_when_request_is_valid(stub: ProviderAPIStub, path: str, tools: bool) -> None:
    body = {"stream": False, "tools": [{"name": "weather"}] if tools else []}
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + path, json=body)
    assert response.status_code == 200
    payload = response.json()
    assert len(stub.requests) == 1
    if "chat/completions" in path:
        assert payload["usage"]["prompt_tokens"] == 7
        message = payload["choices"][0]["message"]
        assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"city": "Seoul"} if tools else message["content"] == "fixture hello"
    elif "messages" in path:
        assert payload["usage"]["cache_creation_input_tokens"] == 1
        assert payload["content"][0]["input"] == {"city": "Seoul"} if tools else payload["content"][0]["text"] == "fixture hello"
    else:
        assert payload["usageMetadata"]["thoughtsTokenCount"] == 1
        part = payload["candidates"][0]["content"]["parts"][0]
        assert part["functionCall"]["args"] == {"city": "Seoul"} if tools else part["text"] == "fixture hello"


@pytest.mark.parametrize("tools", [False, True])
def test_native_sse_arrives_incrementally_when_streaming(stub: ProviderAPIStub, path: str, tools: bool) -> None:
    body = {"stream": True, "tools": [{"name": "weather"}] if tools else []}
    events: list[str] = []
    times: list[float] = []
    with httpx.Client(trust_env=False) as client, client.stream("POST", stub.base_url + endpoint(path, True), json=body) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if line.startswith("data: "):
                events.append(line[6:])
                times.append(time.monotonic())
    assert len(events) >= 2 and times[-1] - times[0] >= 0.025
    assert len(stub.requests) == 1
    if "chat/completions" in path:
        assert events[-1] == "[DONE]"
        parsed = [json.loads(event) for event in events[:-1]]
        assert parsed[-1]["usage"]["completion_tokens_details"]["reasoning_tokens"] == 1
        if tools:
            fragments = [call["function"]["arguments"] for event in parsed for choice in event["choices"]
                         for call in choice["delta"].get("tool_calls", [])]
            assert fragments == ['{"city":', '"Seoul"}']
    elif "messages" in path:
        parsed = [json.loads(event) for event in events]
        assert [event["type"] for event in parsed] == ["message_start", "content_block_start",
            "content_block_delta", "content_block_delta", "content_block_stop", "message_delta", "message_stop"]
        if tools:
            assert [event["delta"]["partial_json"] for event in parsed if event["type"] == "content_block_delta"] == ['{"city":', '"Seoul"}']
    else:
        parsed = [json.loads(event) for event in events]
        assert parsed[-1]["candidates"][0]["finishReason"] == "STOP"
        assert parsed[-1]["usageMetadata"]["cachedContentTokenCount"] == 2
        if tools:
            assert parsed[0]["candidates"][0]["content"]["parts"][0]["functionCall"]["args"] == {"city": "Seoul"}


@pytest.mark.parametrize("stream", [False, True])
def test_usage_is_absent_when_configured(stub: ProviderAPIStub, path: str, stream: bool) -> None:
    stub.configure("missing_usage")
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + endpoint(path, stream), json={"stream": stream})
    assert response.status_code == 200
    assert '"usage"' not in response.text and '"usageMetadata"' not in response.text


@pytest.mark.parametrize("mode", ["401", "429", "500"])
def test_native_http_status_when_failure_is_configured(stub: ProviderAPIStub, path: str, mode: Mode) -> None:
    stub.configure(mode)
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + path, json={})
    assert response.status_code == int(mode)
    assert len(stub.requests) == 1


def test_invalid_json_when_malformed_response_is_configured(stub: ProviderAPIStub, path: str) -> None:
    stub.configure("malformed")
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + path, json={})
    with pytest.raises(json.JSONDecodeError):
        response.json()


@pytest.mark.parametrize("stream", [False, True])
def test_connection_fails_when_disconnected(stub: ProviderAPIStub, path: str, stream: bool) -> None:
    stub.configure("disconnect")
    with httpx.Client(trust_env=False) as client, pytest.raises(httpx.RemoteProtocolError):
        client.post(stub.base_url + endpoint(path, stream), json={"stream": stream})


def test_read_timeout_when_delay_is_configured(stub: ProviderAPIStub, path: str) -> None:
    stub.configure("timeout")
    with httpx.Client(trust_env=False, timeout=0.05) as client, pytest.raises(httpx.ReadTimeout):
        client.post(stub.base_url + path, json={})


@pytest.mark.parametrize("body", ["{", "[]", '{"stream":"true"}', "x" * 65_537])
def test_request_is_rejected_when_invalid(stub: ProviderAPIStub, body: str) -> None:
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + "/v1/chat/completions", content=body)
    assert response.status_code in (400, 413) and len(stub.requests) == 0


def test_captures_remain_private_when_metadata_is_serialized(stub: ProviderAPIStub) -> None:
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + "/v1/messages", json={"messages": [{"content": "fixture-private-canary"}]},
                               headers={"x-api-key": "fixture-private-secret"})
    assert response.status_code == 200
    serialized = json.dumps([asdict(record) for record in stub.records])
    assert "fixture-private" not in serialized and stub.records[0].auth_present


def test_listener_closes_when_fixture_restarts() -> None:
    for _ in range(3):
        with ProviderAPIStub() as server, httpx.Client(trust_env=False) as client:
            response = client.post(server.base_url + "/v1/chat/completions", json={})
            port = server.server.server_port
            assert response.status_code == 200 and len(server.requests) == 1
        assert not server.thread.is_alive()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize("path", ["/models/gemini-fixture:generateContent", "/models/gemini-fixture:streamGenerateContent?alt=sse"])
def test_gemini_missing_api_version_is_rejected(stub: ProviderAPIStub, path: str) -> None:
    with httpx.Client(trust_env=False) as client:
        response = client.post(stub.base_url + path, json={})
    assert response.status_code == 404
    assert not stub.requests
