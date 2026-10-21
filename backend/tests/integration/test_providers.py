import json
import socket
import time
from collections.abc import Callable, Generator

import anyio
import anyio.lowlevel
import httpx
import pytest
from pydantic import JsonValue, SecretStr
from qa.provider_api_stub import Mode, ProviderAPIStub

from llm_gateway.catalog import PreparedCall
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.entities import VersionStamp
from llm_gateway.provider_usage import UsageStream, UsageTransport
from llm_gateway.providers import ProviderError, provider_call

MODELS = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-20241022",
    "gemini": "gemini-2.0-flash",
    "openrouter": "openai/gpt-4o-mini",
}
NATIVE_MODELS = {
    **MODELS,
    "bedrock": "anthropic.claude-3-5-sonnet-20241022-v2:0",
}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Generator[ProviderAPIStub]:
    connect = socket.socket.connect

    def loopback(self: socket.socket, address: tuple[str, int]) -> None:
        assert address[0] in {"127.0.0.1", "::1"}, "non-loopback socket blocked"
        connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFIXTUREONLY000000")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-fixture-secret")
    monkeypatch.setenv("AWS_REGION_NAME", "us-east-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    for name in (
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    ):
        monkeypatch.delenv(name, raising=False)
    with ProviderAPIStub() as stub:
        original = UsageTransport.handle_async_request

        async def local(self: UsageTransport, request: httpx.Request) -> httpx.Response:
            origin = httpx.URL(stub.base_url)
            request.url = request.url.copy_with(
                scheme=origin.scheme, host=origin.host, port=origin.port
            )
            request.extensions["timeout"] = {
                "connect": 1,
                "read": 0.3,
                "write": 1,
                "pool": 1,
            }
            return await original(self, request)

        monkeypatch.setattr(UsageTransport, "handle_async_request", local)
        yield stub


def prepared(
    provider: str, *, stream: bool = False, tools: bool = False
) -> PreparedCall:
    body: dict[str, JsonValue] = {
        "model": f"{provider}/{NATIVE_MODELS[provider]}",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
        "max_completion_tokens": 30,
    }
    if tools:
        body["tools"] = [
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
    request = ChatRequest.model_validate(body)
    return PreparedCall(
        request,
        request.model,
        10,
        VersionStamp("ORG#fixture", "MODEL#fixture", 1),
        1,
        "arn:aws:secretsmanager:ap-northeast-1:123456789012:secret:fixture",
        30,
    )


async def consume(call: PreparedCall, credential: SecretStr | None) -> None:
    async with provider_call(call, credential) as result:
        async for _ in result.chunks:
            pass


@pytest.mark.parametrize("provider", NATIVE_MODELS)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tools", [False, True])
def test_native_success(
    wire: ProviderAPIStub,
    provider: str,
    record_property: Callable[[str, str], None],
    *,
    stream: bool,
    tools: bool,
) -> None:
    async def scenario() -> None:
        started = time.monotonic()
        async with provider_call(
            prepared(provider, stream=stream, tools=tools), SecretStr("fixture-key")
        ) as result:
            chunks = []
            arrivals = []
            async for chunk in result.chunks:
                chunks.append(chunk.model_dump(mode="json"))
                arrivals.append(time.monotonic() - started)
            serialized = json.dumps(chunks)
            assert ("weather" if tools else "fixture") in serialized
            messages = [
                choice.get("delta", choice.get("message", {}))
                for chunk in chunks
                for choice in chunk["choices"]
            ]
            if tools:
                fragments = [
                    tool["function"].get("arguments", "") or ""
                    for message in messages
                    for tool in message.get("tool_calls") or []
                ]
                assert json.loads("".join(fragments)) == {"city": "Seoul"}
            else:
                assert (
                    "".join(message.get("content") or "" for message in messages)
                    == "fixture hello"
                )
            usage = result.usage.native
            if provider == "bedrock":
                record_property(
                    "bedrock_wire",
                    json.dumps(
                        {
                            "protocol": "ConverseStream" if stream else "Converse",
                            "request_count": len(wire.requests),
                            "chunk_arrivals_seconds": arrivals,
                            "native_usage": usage,
                            "native_usage_invalid": result.usage.invalid,
                            "native_usage_complete": result.usage.complete,
                            "sdk_final_usage": chunks[-1].get("usage"),
                            "tools": tools,
                            "authorization": "[REDACTED]",
                        }
                    ),
                )
                assert (
                    wire.requests[0]
                    .headers["authorization"]
                    .startswith("AWS4-HMAC-SHA256 Credential=AKIAFIXTUREONLY000000/")
                )
                assert "fixture-key" not in wire.requests[0].headers["authorization"]
                assert wire.requests[0].path.endswith(
                    "/converse-stream" if stream else "/converse"
                )
                assert wire.records[0].has_tools == tools
                assert wire.requests[0].headers["x-amz-date"]
                assert usage == {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}
            elif provider == "anthropic":
                assert usage == {
                    "input_tokens": 7,
                    "output_tokens": 3,
                    "cache_read_input_tokens": 2,
                    "cache_creation_input_tokens": 1,
                }
            elif provider == "gemini":
                assert usage == {
                    "promptTokenCount": 7,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 11,
                    "cachedContentTokenCount": 2,
                    "thoughtsTokenCount": 1,
                }
            else:
                assert usage == {
                    "prompt_tokens": 7,
                    "completion_tokens": 3,
                    "total_tokens": 10,
                    "prompt_tokens_details": {"cached_tokens": 2},
                    "completion_tokens_details": {"reasoning_tokens": 1},
                }
            assert len(wire.requests) == 1
            assert wire.records[0].auth_present
            if provider == "openrouter":
                assert wire.requests[0].body["provider"] == {"allow_fallbacks": False}
                assert wire.requests[0].body["model"] == "openai/gpt-4o-mini"

    anyio.run(scenario)


@pytest.mark.parametrize("provider", NATIVE_MODELS)
@pytest.mark.parametrize(
    "mode", ["401", "429", "500", "malformed", "timeout", "disconnect"]
)
def test_failure_is_safe_and_never_retried(
    wire: ProviderAPIStub, provider: str, mode: Mode
) -> None:
    wire.configure(mode)

    async def scenario() -> None:
        with pytest.raises(ProviderError) as raised:
            await consume(
                prepared(provider, stream=mode == "disconnect"),
                SecretStr("fixture-key"),
            )
        assert str(raised.value) in {"provider_error", "provider_timeout"}
        assert len(wire.requests) == 1

    anyio.run(scenario)


@pytest.mark.parametrize("provider", NATIVE_MODELS)
@pytest.mark.parametrize("stream", [False, True])
def test_missing_usage_stays_unknown(
    wire: ProviderAPIStub, provider: str, *, stream: bool
) -> None:
    wire.configure("missing_usage")

    async def scenario() -> None:
        async with provider_call(
            prepared(provider, stream=stream), SecretStr("fixture-key")
        ) as result:
            failure = None
            try:
                async for _ in result.chunks:
                    pass
            except ProviderError as error:
                failure = error.code
            assert failure in {None, "provider_error"}
            assert result.usage.native == {}

    anyio.run(scenario)


@pytest.mark.parametrize("provider", MODELS)
def test_missing_credential_sends_nothing(wire: ProviderAPIStub, provider: str) -> None:
    async def scenario() -> None:
        with pytest.raises(ProviderError, match="missing_credential"):
            await consume(prepared(provider), None)
        assert not wire.requests

    anyio.run(scenario)


@pytest.mark.parametrize("provider", NATIVE_MODELS)
def test_cancel_closes_wire(
    wire: ProviderAPIStub, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = []
    original = UsageStream.aclose

    async def close(self: UsageStream) -> None:
        await original(self)
        closed.append(True)

    monkeypatch.setattr(UsageStream, "aclose", close)

    async def scenario() -> None:
        with anyio.CancelScope() as scope:
            async with provider_call(
                prepared(provider, stream=True), SecretStr("fixture-key")
            ) as result:
                async for _ in result.chunks:
                    scope.cancel()
                    await anyio.lowlevel.checkpoint()
        assert closed
        assert len(wire.requests) == 1

    anyio.run(scenario)


@pytest.mark.parametrize("provider", NATIVE_MODELS)
def test_errors_do_not_leak(
    wire: ProviderAPIStub,
    provider: str,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "synthetic-sensitive-canary"
    wire.error_message = canary
    wire.configure("401")

    async def scenario() -> None:
        with pytest.raises(ProviderError) as raised:
            await consume(prepared(provider), SecretStr(canary))
        assert canary not in str(raised.value)

    anyio.run(scenario)
    captured = capsys.readouterr()
    assert canary not in captured.out + captured.err + caplog.text


def test_bedrock_iam_works_without_provider_api_key(wire: ProviderAPIStub) -> None:
    async def scenario() -> None:
        await consume(prepared("bedrock"), None)
        assert len(wire.requests) == 1
        assert (
            wire.requests[0]
            .headers["authorization"]
            .startswith("AWS4-HMAC-SHA256 Credential=AKIAFIXTUREONLY000000/")
        )

    anyio.run(scenario)


def test_bedrock_stream_exception_is_not_success(wire: ProviderAPIStub) -> None:
    wire.configure("stream_error")

    async def scenario() -> None:
        with pytest.raises(ProviderError, match="provider_error"):
            await consume(prepared("bedrock", stream=True), None)
        assert len(wire.requests) == 1

    anyio.run(scenario)


@pytest.mark.parametrize("mode", ["corrupt_crc", "truncated_frame", "stream_error"])
def test_bedrock_invalid_stream_never_confirms_usage(
    wire: ProviderAPIStub, mode: Mode
) -> None:
    wire.configure(mode)

    async def scenario() -> None:
        async with provider_call(prepared("bedrock", stream=True), None) as result:
            try:
                async for _ in result.chunks:
                    pass
            except ProviderError:
                assert not result.usage.complete or result.usage.invalid
            assert result.usage.invalid
            assert result.usage.native == {}
        assert len(wire.requests) == 1

    anyio.run(scenario)


@pytest.mark.parametrize("mode", ["401", "429", "500", "timeout", "malformed"])
def test_bedrock_failure_before_stream_is_not_retried(
    wire: ProviderAPIStub, mode: Mode
) -> None:
    wire.configure(mode)

    async def scenario() -> None:
        with pytest.raises(ProviderError):
            await consume(prepared("bedrock", stream=True), None)
        assert len(wire.requests) == 1

    anyio.run(scenario)


def test_bedrock_wire_blocks_non_loopback_connections(wire: ProviderAPIStub) -> None:
    with (
        socket.socket() as connection,
        pytest.raises(AssertionError, match="non-loopback socket blocked"),
    ):
        connection.connect(("192.0.2.1", 443))
    assert not wire.requests
