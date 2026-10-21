from dataclasses import replace
from typing import Literal, assert_never

import anyio
import httpx
import pytest
from botocore.eventstream import EventStreamBuffer
from pydantic import JsonValue
from qa.bedrock_payloads import event_frame

from llm_gateway.catalog import CatalogModel, PreparedCall, prepare_call
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.provider_usage import UsageEvidence, UsageStream
from llm_gateway.usage_settlement import settle_gemini
from tests.unit.test_reservation_bound import ready, verified_model


def gemini_call() -> PreparedCall:
    data = verified_model("gemini", "gemini-3.5-flash-lite").model_dump(by_alias=True)
    data.update(
        contextTokenCeiling=1048576,
        outputTokenCeiling=65536,
        maxInputMicrodollarsPerMillion=540000,
        maxOutputMicrodollarsPerMillion=4500000,
        maxFixedMicrodollars=0,
        maxRequestMicrodollars=1000000,
        standardPricing={
            "inputMicrodollarsPerMillion": 300000,
            "outputMicrodollarsPerMillion": 2500000,
            "cachedInputMicrodollarsPerMillion": 30000,
        },
    )
    model = CatalogModel.model_validate(data)
    assert model.verification is not None
    model = model.model_copy(
        update={
            "verification": model.verification.model_copy(
                update={"fingerprint": model.fingerprint()}
            )
        }
    )
    return prepare_call(
        model,
        ChatRequest.model_validate(
            {
                "model": "fixture",
                "messages": [{"role": "user", "content": "hi"}],
                "max_completion_tokens": 30,
            }
        ),
        ready(),
    )


def evidence() -> UsageEvidence:
    result = UsageEvidence()
    result.complete = True
    result.native = {
        "promptTokenCount": 7,
        "candidatesTokenCount": 3,
        "thoughtsTokenCount": 1,
        "cachedContentTokenCount": 2,
        "totalTokenCount": 11,
    }
    return result


def test_bedrock_usage_when_native_frames_arrive_one_byte_at_a_time() -> None:
    usage = UsageEvidence()
    usage.eventstream = EventStreamBuffer()
    frames = event_frame("messageStop", '{"stopReason":"end_turn"}') + event_frame(
        "metadata", '{"usage":{"inputTokens":7,"outputTokens":3,"totalTokens":10}}'
    )
    for byte in frames:
        usage.observe(bytes([byte]))
    assert usage.native == {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}
    assert not usage.invalid
    assert usage.eventstream_pending == 0
    assert usage.buffer == b""


@pytest.mark.parametrize(
    "fault", ["crc", "truncated", "exception", "missing_stop", "oversized"]
)
def test_invalid_bedrock_frames_cannot_create_known_cost(
    fault: Literal["crc", "truncated", "exception", "missing_stop", "oversized"],
) -> None:
    usage = evidence()
    usage.complete = False
    usage.eventstream = EventStreamBuffer()
    stop = event_frame("messageStop", '{"stopReason":"end_turn"}')
    metadata = event_frame(
        "metadata", '{"usage":{"inputTokens":7,"outputTokens":3,"totalTokens":10}}'
    )
    frames = stop + metadata
    match fault:
        case "crc":
            frames = frames[:-1] + bytes([frames[-1] ^ 1])
        case "truncated":
            frames = frames[:-1]
        case "exception":
            frames += event_frame(
                "modelStreamErrorException", '{"message":"synthetic failure"}'
            )
        case "missing_stop":
            frames = metadata
        case "oversized":
            frames = b"x" * (24 * 1024 * 1024 + 128 * 1024 + 17)
        case unreachable:
            assert_never(unreachable)
    stream = UsageStream(httpx.ByteStream(frames), usage)

    async def scenario() -> None:
        async for _ in stream:
            pass
        result = settle_gemini(gemini_call(), usage)
        assert result.status == "unknown"
        assert result.known_cost is None
        assert usage.invalid
        assert usage.native == {}
        await stream.aclose()
        assert usage.eventstream is None
        assert usage.eventstream_pending == 0

    anyio.run(scenario)


def test_standard_cost_counts_cache_once_and_thoughts_once() -> None:
    # Given
    call, usage = gemini_call(), evidence()
    # When
    result = settle_gemini(call, usage)
    # Then: ceil(5*.30 + 2*.03 + 4*2.50) = 12 microdollars.
    assert result.status == "settled"
    assert result.known_cost == 12
    assert result.tokens is not None
    assert result.tokens.model_dump() == {
        "input": 7,
        "output": 4,
        "cache_read": 2,
        "cache_write": None,
        "reasoning": 1,
    }


@pytest.mark.parametrize(
    "field",
    [
        "promptTokenCount",
        "candidatesTokenCount",
        "totalTokenCount",
    ],
)
def test_missing_category_is_unknown(field: str) -> None:
    # Given
    usage = evidence()
    del usage.native[field]
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then
    assert result.status == "unknown"
    assert result.known_cost is None


@pytest.mark.parametrize(
    "change",
    [
        {"promptTokenCount": True},
        {"promptTokenCount": "7"},
        {"promptTokenCount": 7.0},
        {"thoughtsTokenCount": -1},
        {"cachedContentTokenCount": 8},
        {"totalTokenCount": 10},
        {"candidatesTokenCount": 30, "totalTokenCount": 38},
        {"promptTokenCount": 1048577, "totalTokenCount": 1048581},
        {"toolUsePromptTokenCount": 1},
        {"newBillableCategory": 1},
        {"serviceTier": "priority"},
        {"serviceTier": "flex"},
        {"thoughtsTokenCount": None},
        {"cachedContentTokenCount": None},
        {"toolUsePromptTokenCount": None},
        {"promptTokensDetails": [{"modality": "TEXT", "tokenCount": 8}]},
        {"candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 3}]},
    ],
)
def test_malformed_or_inconsistent_usage_is_unknown(
    change: dict[str, JsonValue],
) -> None:
    # Given
    usage = evidence()
    usage.native.update(change)
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then
    assert result.status == "unknown"
    assert result.known_cost is None


def test_sdk_end_without_raw_eof_is_unknown() -> None:
    # Given
    usage = evidence()
    usage.complete = False
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then
    assert result.status == "unknown"
    assert result.known_cost is None


def test_native_proto_zero_omission_is_distinct_from_missing_required_counts() -> None:
    # Given: proto3 omits implicit zero cache/thought/tool-use scalars.
    usage = evidence()
    usage.native = {
        "promptTokenCount": 7,
        "candidatesTokenCount": 3,
        "totalTokenCount": 10,
        "serviceTier": "standard",
        "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 7}],
    }
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then: the standard charge rounds up to ten microdollars.
    assert result.status == "settled"
    assert result.known_cost == 10
    assert result.tokens is not None
    assert result.tokens.cache_read == result.tokens.reasoning == 0


@pytest.mark.parametrize(
    "frame", [b'{"usageMetadata":"malformed"}', b'{"usageMetadata":null}']
)
def test_malformed_frame_cannot_reuse_previous_usage(frame: bytes) -> None:
    # Given
    usage = evidence()
    usage.parse(frame)
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then
    assert result.status == "unknown"
    assert result.known_cost is None


def test_partial_snapshot_cannot_merge_previous_categories() -> None:
    # Given
    usage = evidence()
    usage.parse(b'{"usageMetadata":{"candidatesTokenCount":3}}')
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then
    assert result.status == "unknown"


@pytest.mark.parametrize(
    "tail",
    [
        b'data: {"usageMetadata":"bad"}\n\n',
        b'data: {"usageMetadata":null}\n\n',
        b"data: {",
    ],
)
def test_raw_stream_malformed_tail_never_settles(tail: bytes) -> None:
    # Given
    usage = evidence()
    usage.complete = False
    usage.streaming = True
    stream = UsageStream(httpx.ByteStream(tail), usage)

    async def scenario() -> None:
        # When
        async for _ in stream:
            pass
        result = settle_gemini(gemini_call(), usage)
        # Then: even raw EOF cannot certify malformed trailing metadata.
        assert usage.complete
        assert result.status == "unknown"
        assert result.known_cost is None

    anyio.run(scenario)


def test_changed_standard_price_invalidates_receipt() -> None:
    # Given
    call = gemini_call()
    model = call.model_snapshot
    assert model is not None
    assert model.standard_pricing is not None
    changed = model.model_copy(
        update={
            "standard_pricing": model.standard_pricing.model_copy(
                update={"output_microdollars_per_million": 1}
            )
        }
    )
    # When
    result = settle_gemini(replace(call, model_snapshot=changed), evidence())
    # Then
    assert result.status == "unknown"


@pytest.mark.parametrize(
    "change",
    [
        {"price_version": 2},
        {"reservation_microdollars": 11},
        {"model_snapshot": None},
        {"provider_model": "openai/other"},
    ],
)
def test_call_price_or_reservation_mismatch_is_unknown(change: dict) -> None:
    # Given
    call = replace(gemini_call(), **change)
    # When
    result = settle_gemini(call, evidence())
    # Then
    assert result.status == "unknown"
    assert result.known_cost is None


@pytest.mark.parametrize(
    ("prompt", "output", "expected"), [(1, 0, 1), (10, 0, 3), (0, 0, 0)]
)
def test_integer_rounding_boundaries(prompt: int, output: int, expected: int) -> None:
    # Given
    usage = evidence()
    usage.native.update(
        promptTokenCount=prompt,
        candidatesTokenCount=output,
        thoughtsTokenCount=0,
        cachedContentTokenCount=0,
        totalTokenCount=prompt + output,
    )
    # When
    result = settle_gemini(gemini_call(), usage)
    # Then
    assert result.known_cost == expected
