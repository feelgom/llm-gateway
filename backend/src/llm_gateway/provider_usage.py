"""Retain native usage evidence because LiteLLM can synthesize missing counts."""

import struct
from collections.abc import AsyncIterator
from typing import ClassVar, override

import anyio
import httpx
from botocore.eventstream import EventStreamBuffer, ParserError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError


class EventPrelude(BaseModel):
    """Parse botocore attributes without relying on its incorrect prelude stubs."""

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True, frozen=True)
    total_length: int


class NativeFrame(BaseModel):
    """Only the validated AWS frame attributes needed for usage observation."""

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True, frozen=True)
    prelude: EventPrelude
    headers: dict[str, JsonValue]
    payload: bytes


class NativeMessage(BaseModel):
    """Extract only the native usage location from a provider frame."""

    usage: dict[str, JsonValue] | None = None


class NativeEvent(NativeMessage):
    """Gemini and Anthropic use distinct native usage envelopes."""

    usage_metadata: dict[str, JsonValue] | None = Field(None, alias="usageMetadata")
    message: NativeMessage | None = None


class UsageEvidence:
    """Mutable per-call metadata; absent categories stay absent, never zero."""

    def __init__(self) -> None:
        """Start with no usage evidence, rather than SDK defaults."""
        self.native: dict[str, JsonValue] = {}
        self.complete: bool = False
        self.invalid: bool = False
        self.buffer: bytes = b""
        self.streaming: bool = False
        self.eventstream: EventStreamBuffer | None = None
        self.eventstream_pending: int = 0
        self.bedrock_stopped: bool = False

    def observe(self, data: bytes) -> None:
        """Parse complete SSE lines without changing delivery order."""
        if self.eventstream is not None:
            self.observe_bedrock(data)
            return
        self.buffer += data
        if self.streaming:
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                if line.startswith(b"data:"):
                    self.parse(line[5:].strip())

    def observe_bedrock(self, data: bytes) -> None:
        """Inspect CRC-validated Converse metadata while forwarding original bytes."""
        if self.invalid or self.eventstream is None:
            return
        self.eventstream_pending += len(data)
        # AWS permits at most 24 MiB payload + 128 KiB headers + 16 framing bytes.
        if self.eventstream_pending > 24 * 1024 * 1024 + 128 * 1024 + 16:
            self.invalid = True
        else:
            self.eventstream.add_data(data)
            try:
                for message in self.eventstream:
                    frame = NativeFrame.model_validate(message)
                    self.eventstream_pending -= frame.prelude.total_length
                    if frame.headers.get(":message-type") != "event":
                        self.invalid = True
                    elif frame.headers.get(":event-type") == "messageStop":
                        self.bedrock_stopped = True
                    elif frame.headers.get(":event-type") == "metadata":
                        metadata = NativeMessage.model_validate_json(frame.payload)
                        if not self.bedrock_stopped or metadata.usage is None:
                            self.invalid = True
                        else:
                            self.native = metadata.usage
            except (ParserError, ValidationError, ValueError, KeyError, struct.error):
                self.invalid = True
        if self.invalid:
            self.native = {}
            self.eventstream = EventStreamBuffer()
            self.eventstream_pending = 0

    def parse(self, data: bytes) -> None:
        """Ignore content and retain only usage-bearing frames."""
        if data == b"[DONE]":
            return
        try:
            parsed = NativeEvent.model_validate_json(data)
        except ValidationError:
            self.invalid = True
            return
        if (
            "usage_metadata" in parsed.model_fields_set
            and parsed.usage_metadata is None
        ):
            self.invalid = True
            return
        if parsed.usage_metadata is not None:
            # Gemini frames are cumulative snapshots, not category deltas.
            self.native = parsed.usage_metadata
            return
        for usage in (
            parsed.usage,
            parsed.message.usage if parsed.message else None,
        ):
            if usage is not None:
                self.native.update(usage)


class UsageStream(httpx.AsyncByteStream):
    """Observe wire usage while forwarding each original byte chunk."""

    def __init__(self, source: httpx.AsyncByteStream, evidence: UsageEvidence) -> None:
        """Borrow the response stream until this request closes."""
        self.source: httpx.AsyncByteStream = source
        self.evidence: UsageEvidence = evidence

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for data in self.source:
            self.evidence.observe(data)
            yield data
        if self.evidence.eventstream is not None:
            if self.evidence.eventstream_pending or not self.evidence.bedrock_stopped:
                self.evidence.invalid = True
                self.evidence.native = {}
        elif not self.evidence.streaming:
            self.evidence.parse(self.evidence.buffer)
        elif self.evidence.buffer.strip():
            self.evidence.invalid = True
        self.evidence.buffer = b""
        self.evidence.complete = True

    @override
    async def aclose(self) -> None:
        self.evidence.buffer = b""
        self.evidence.eventstream = None
        self.evidence.eventstream_pending = 0
        await self.source.aclose()


class UsageTransport(httpx.AsyncHTTPTransport):
    """HTTP transport with retries disabled and request-local evidence."""

    def __init__(self, evidence: UsageEvidence) -> None:
        """Keep usage tracking isolated from all other requests."""
        super().__init__(retries=0)
        self.evidence: UsageEvidence = evidence
        self.response: httpx.Response | None = None

    @override
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        self.response = response
        self.evidence.streaming = "text/event-stream" in response.headers.get(
            "content-type", ""
        )
        if "application/vnd.amazon.eventstream" in response.headers.get(
            "content-type", ""
        ):
            self.evidence.eventstream = EventStreamBuffer()
        if not isinstance(response.stream, httpx.AsyncByteStream):
            msg = "expected_async_response"
            raise TypeError(msg)
        response.stream = UsageStream(response.stream, self.evidence)
        return response

    @override
    async def aclose(self) -> None:
        with anyio.CancelScope(shield=True):
            if self.response is not None:
                await self.response.aclose()
            await super().aclose()
