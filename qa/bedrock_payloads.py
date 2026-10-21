"""Synthetic Converse JSON and CRC-checked AWS eventstream wire frames."""

import json
import struct
import zlib
from collections.abc import Iterator

from pydantic import JsonValue


def event_frame(event: str, payload: str) -> bytes:
    """Encode AWS string headers, prelude CRC and message CRC (network byte order)."""
    headers = b""
    exception = event.endswith("Exception")
    for name, value in (
        (":message-type", "exception" if exception else "event"),
        (":exception-type" if exception else ":event-type", event),
        (":content-type", "application/json"),
    ):
        key, text = name.encode(), value.encode()
        headers += bytes([len(key)]) + key + b"\x07" + struct.pack(">H", len(text)) + text
    body = payload.encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(body), len(headers))
    message = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + body
    return message + struct.pack(">I", zlib.crc32(message))


def bedrock_payloads(tools: bool, usage: bool, stream: bool) -> Iterator[str]:
    tokens = {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}
    finish = "tool_use" if tools else "end_turn"
    block: JsonValue = (
        {"toolUse": {"toolUseId": "fixture-call", "name": "weather", "input": {"city": "Seoul"}}}
        if tools else {"text": "fixture hello"}
    )
    if not stream:
        yield json.dumps({"output": {"message": {"role": "assistant", "content": [block]}},
                          "stopReason": finish, "metrics": {"latencyMs": 1}}
                         | ({"usage": tokens} if usage else {}))
        return
    yield json.dumps({"messageStart": {"role": "assistant"}})
    if tools:
        yield json.dumps({"contentBlockStart": {"contentBlockIndex": 0, "start": {
            "toolUse": {"toolUseId": "fixture-call", "name": "weather"}}}})
    for fragment in ('{"city":', '"Seoul"}') if tools else ("fixture ", "hello"):
        delta = {"toolUse": {"input": fragment}} if tools else {"text": fragment}
        yield json.dumps({"contentBlockDelta": {"contentBlockIndex": 0, "delta": delta}})
    yield json.dumps({"contentBlockStop": {"contentBlockIndex": 0}})
    yield json.dumps({"messageStop": {"stopReason": finish}})
    if usage:
        yield json.dumps({"metadata": {"usage": tokens, "metrics": {"latencyMs": 1}}})
