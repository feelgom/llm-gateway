from collections.abc import Callable
from dataclasses import replace
from urllib.parse import urlsplit

import anyio
import pytest
from pydantic import JsonValue, SecretStr
from qa.provider_api_stub import ProviderAPIStub

from llm_gateway.providers import provider_call
from llm_gateway.usage_settlement import settle_gemini
from tests.integration import test_providers
from tests.unit.test_usage_settlement import gemini_call

wire = test_providers.wire


@pytest.mark.parametrize("stream", [False, True])
def test_prepared_output_limit_reaches_native_wire(
    wire: ProviderAPIStub,
    record_property: Callable[[str, JsonValue], None],
    *,
    stream: bool,
) -> None:
    # Given
    call = gemini_call()
    call = replace(call, request=call.request.model_copy(update={"stream": stream}))

    async def scenario() -> None:
        # When: installed LiteLLM performs real loopback HTTP, no SDK mocks.
        async with provider_call(call, SecretStr("fixture-key")) as result:
            async for _ in result.chunks:
                pass
            settlement = settle_gemini(call, result.usage)
            record_property("raw_http_complete", result.usage.complete)
            record_property("settlement", settlement.model_dump(mode="json"))
            record_property("native_usage", result.usage.native)
            record_property(
                "native_generation_config", wire.requests[0].body["generationConfig"]
            )
            # Then: native body and the same call's observed usage agree.
            assert len(wire.requests) == 1
            config = wire.requests[0].body["generationConfig"]
            assert isinstance(config, dict)
            assert config["max_output_tokens"] == call.output_limit == 30
            target = urlsplit(wire.requests[0].path)
            method = "streamGenerateContent" if stream else "generateContent"
            assert target.path == f"/v1beta/models/gemini-3.5-flash-lite:{method}"
            assert target.query == ("alt=sse" if stream else "")
            assert result.usage.native == {
                "promptTokenCount": 7,
                "candidatesTokenCount": 3,
                "thoughtsTokenCount": 1,
                "cachedContentTokenCount": 2,
                "totalTokenCount": 11,
            }
            assert result.usage.complete
            assert settlement.status == "settled"
            assert settlement.known_cost == 12

    anyio.run(scenario)
