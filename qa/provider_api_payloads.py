"""Synthetic native provider wire responses; no production provider behavior implied."""

import json
from collections.abc import Iterator
from typing import Literal, assert_never

from pydantic import JsonValue

from qa.bedrock_payloads import bedrock_payloads

type Protocol = Literal["openai", "anthropic", "gemini", "bedrock"]


def openai_payloads(tools: bool, usage: bool, stream: bool) -> Iterator[str]:
    base = {"id": "fixture-chat", "object": "chat.completion.chunk" if stream else "chat.completion",
            "created": 0, "model": "fixture-model"}
    tokens = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10,
              "prompt_tokens_details": {"cached_tokens": 2},
              "completion_tokens_details": {"reasoning_tokens": 1}}
    call: JsonValue = {"id": "fixture-call", "type": "function",
            "function": {"name": "weather", "arguments": '{"city":"Seoul"}'}}
    finish = "tool_calls" if tools else "stop"
    if not stream:
        message: dict[str, JsonValue] = {"role": "assistant", "content": None if tools else "fixture hello"}
        if tools:
            message["tool_calls"] = [call]
        yield json.dumps(base | {"choices": [{"index": 0, "message": message,
                                             "finish_reason": finish}]} | ({"usage": tokens} if usage else {}))
        return
    deltas = [{"role": "assistant"}, {"content": "fixture "}, {"content": "hello"}]
    if tools:
        deltas = [{"role": "assistant"}, {"tool_calls": [{"index": 0, "id": "fixture-call",
            "type": "function", "function": {"name": "weather", "arguments": '{"city":'}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": '"Seoul"}'}}]}]
    for delta in deltas:
        yield json.dumps(base | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    yield json.dumps(base | {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    if usage:
        yield json.dumps(base | {"choices": [], "usage": tokens})
    yield "[DONE]"


def anthropic_payloads(tools: bool, usage: bool, stream: bool) -> Iterator[str]:
    tokens = {"input_tokens": 7, "output_tokens": 3,
              "cache_read_input_tokens": 2, "cache_creation_input_tokens": 1}
    block = {"type": "tool_use", "id": "fixture-call", "name": "weather", "input": {"city": "Seoul"}}
    finish = "tool_use" if tools else "end_turn"
    base: dict[str, JsonValue] = {"id": "fixture-message", "type": "message", "role": "assistant",
                                 "model": "fixture-model", "stop_sequence": None}
    if not stream:
        yield json.dumps(base | {"content": [block if tools else {"type": "text", "text": "fixture hello"}],
                                "stop_reason": finish} | ({"usage": tokens} if usage else {}))
        return
    yield json.dumps({"type": "message_start", "message": base | {"content": [], "stop_reason": None}
                      | ({"usage": tokens | {"output_tokens": 0}} if usage else {})})
    yield json.dumps({"type": "content_block_start", "index": 0,
                      "content_block": block | {"input": {}} if tools else {"type": "text", "text": ""}})
    for fragment in ('{"city":', '"Seoul"}') if tools else ("fixture ", "hello"):
        delta = {"type": "input_json_delta", "partial_json": fragment} if tools else {"type": "text_delta", "text": fragment}
        yield json.dumps({"type": "content_block_delta", "index": 0, "delta": delta})
    yield json.dumps({"type": "content_block_stop", "index": 0})
    yield json.dumps({"type": "message_delta", "delta": {"stop_reason": finish, "stop_sequence": None}}
                     | ({"usage": {"output_tokens": 3}} if usage else {}))
    yield json.dumps({"type": "message_stop"})


def gemini_payloads(tools: bool, usage: bool, stream: bool) -> Iterator[str]:
    """Emit Gemini native JSON: functionCall args are objects, never JSON string fragments."""
    tokens = {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 11,
              "cachedContentTokenCount": 2, "thoughtsTokenCount": 1}
    parts = [{"functionCall": {"name": "weather", "args": {"city": "Seoul"}}}] if tools else [{"text": "fixture hello"}]
    if stream and not tools:
        for fragment in ("fixture ", "hello"):
            yield json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": fragment}]}, "index": 0}]})
        parts = []
    if stream and tools:
        yield json.dumps({"candidates": [{"content": {"role": "model", "parts": parts}, "index": 0}]})
        parts = []
    yield json.dumps({"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}],
                      "modelVersion": "fixture-model"} | ({"usageMetadata": tokens} if usage else {}))


def payloads(protocol: Protocol, *, tools: bool, usage: bool, stream: bool) -> Iterator[str]:
    match protocol:
        case "openai":
            yield from openai_payloads(tools, usage, stream)
        case "anthropic":
            yield from anthropic_payloads(tools, usage, stream)
        case "gemini":
            yield from gemini_payloads(tools, usage, stream)
        case "bedrock":
            yield from bedrock_payloads(tools, usage, stream)
        case _:
            assert_never(protocol)
