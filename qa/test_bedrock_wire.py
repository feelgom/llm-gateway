import json
import socket
import time
from collections.abc import Callable

import httpx
import pytest
from botocore.eventstream import ChecksumMismatch, EventStreamBuffer, EventStreamMessage
from pydantic import JsonValue, TypeAdapter

from qa.bedrock_payloads import event_frame
from qa.provider_api_stub import ProviderAPIStub


@pytest.mark.parametrize("tools", [False, True])
def test_bedrock_native_stream_arrives_incrementally(
    tools: bool, record_property: Callable[[str, str], None]
) -> None:
    body = {"toolConfig": {"tools": [{"toolSpec": {"name": "weather"}}]}} if tools else {}
    events = []
    times = []
    decoder = EventStreamBuffer()
    with ProviderAPIStub() as stub, httpx.Client(trust_env=False) as client:
        with client.stream("POST", stub.base_url + "/model/fixture/converse-stream", json=body) as response:
            assert response.headers["content-type"] == "application/vnd.amazon.eventstream"
            for part in response.iter_bytes():
                decoder.add_data(part)
                for message in decoder:
                    headers = TypeAdapter(dict[str, JsonValue]).validate_python(message.headers)
                    name = headers[":event-type"]
                    assert isinstance(name, str)
                    events.append((name, json.loads(message.payload)))
                    times.append(time.monotonic())
        assert len(stub.requests) == 1
        assert times[-1] - times[0] >= 0.025
        record_property("native_wire_timing", json.dumps({
            "event_offsets_seconds": [value - times[0] for value in times],
            "event_types": [name for name, _ in events],
            "request_count": len(stub.requests),
        }))
        assert events[-1][0] == "metadata"
        assert events[-1][1]["usage"] == {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}
        deltas = [body["delta"] for name, body in events if name == "contentBlockDelta"]
        if tools:
            assert [delta["toolUse"]["input"] for delta in deltas] == ['{"city":', '"Seoul"}']
        else:
            assert [delta["text"] for delta in deltas] == ["fixture ", "hello"]
        port = stub.server.server_port
    assert not stub.thread.is_alive()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_bedrock_frame_survives_byte_fragments() -> None:
    frame = event_frame("messageStart", '{"role":"assistant"}')
    decoder = EventStreamBuffer()
    messages: list[EventStreamMessage] = []
    for byte in frame:
        decoder.add_data(bytes([byte]))
        messages.extend(decoder)
    assert len(messages) == 1
    headers = TypeAdapter(dict[str, JsonValue]).validate_python(messages[0].headers)
    assert headers[":event-type"] == "messageStart"
    assert json.loads(messages[0].payload) == {"role": "assistant"}


@pytest.mark.parametrize("offset", [8, -1])
def test_bedrock_corrupt_crc_is_rejected(offset: int) -> None:
    frame = bytearray(event_frame("messageStart", '{"role":"assistant"}'))
    frame[offset] ^= 1
    decoder = EventStreamBuffer()
    decoder.add_data(bytes(frame))
    with pytest.raises(ChecksumMismatch):
        _ = list(decoder)
