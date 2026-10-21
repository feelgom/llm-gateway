"""Single-dispatch HTTP probes; response contents never leave this boundary."""
# ruff: noqa: INP001 - existing QA namespace

from __future__ import annotations

from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, ClassVar
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter
from qa.paid_guard import GuardError

if TYPE_CHECKING:
    from llm_gateway.catalog_request import ChatRequest


def client() -> httpx.Client:
    """Use the installed project client with no implicit resend or proxy."""
    return httpx.Client(
        transport=httpx.HTTPTransport(retries=0),
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(30, connect=5),
    )


class Choice(BaseModel):
    """Only structural completion fields are inspected, never persisted."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    finish_reason: str | None = None
    message: dict[str, JsonValue] = {}
    delta: dict[str, JsonValue] = {}


class Completion(BaseModel):
    """Validate the OpenAI response shape without retaining generated text."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    id: str
    model: str
    choices: list[Choice]


@dataclass(frozen=True, slots=True)
class CallMetadata:
    """Public request identity and observable completion flags only."""

    call_id: UUID
    request_id: UUID
    stream: bool
    tool_call: bool


@dataclass(frozen=True, slots=True)
class GatewayCall:
    """One authenticated HTTP request, entirely inside a paid guard callback."""

    url: str
    key: str = field(repr=False)
    call_id: UUID

    def __call__(self, request: ChatRequest) -> CallMetadata:  # noqa: C901, PLR0912 - one bounded wire exchange
        """Reject incomplete or mismatched responses without a second dispatch."""
        tool = False
        finished = False
        done = False
        chunks = 0
        with (
            client() as connection,
            connection.stream(
                "POST",
                self.url.rstrip("/") + "/v1/chat/completions",
                headers={
                    "Authorization": "Bearer " + self.key,
                    "Idempotency-Key": str(self.call_id),
                    "Content-Type": "application/json",
                },
                content=request.model_dump_json(exclude_none=True),
                # Allow the router's 840s deadline plus transport margin.
                timeout=httpx.Timeout(30, connect=5, read=900),
            ) as response,
        ):
            if response.status_code != HTTPStatus.OK:
                raise GuardError(code="gateway_http_rejected")
            try:
                request_id = TypeAdapter(UUID).validate_python(
                    response.headers.get("x-request-id", "")
                )
            except ValueError as error:
                raise GuardError(code="missing_request_metadata") from error
            if request.stream:
                if "text/event-stream" not in response.headers.get("content-type", ""):
                    raise GuardError(code="invalid_stream_type")
                for line in response.iter_lines():
                    if line.startswith("event: error"):
                        raise GuardError(code="gateway_stream_failed")
                    if not line.startswith("data: "):
                        continue
                    if done:
                        raise GuardError(code="stream_after_done")
                    if line == "data: [DONE]":
                        done = True
                        continue
                    chunk = Completion.model_validate_json(line[6:])
                    if chunk.model != request.model:
                        raise GuardError(code="response_model_mismatch")
                    chunks += 1
                    finished |= any(c.finish_reason is not None for c in chunk.choices)
                    tool |= any(bool(c.delta.get("tool_calls")) for c in chunk.choices)
                if not (done and finished and chunks):
                    raise GuardError(code="incomplete_stream")
            else:
                chunk = Completion.model_validate_json(response.read())
                if chunk.model != request.model or not chunk.choices:
                    raise GuardError(code="invalid_completion")
                finished = all(c.finish_reason is not None for c in chunk.choices)
                tool = any(bool(c.message.get("tool_calls")) for c in chunk.choices)
                if not finished:
                    raise GuardError(code="incomplete_completion")
            if request.tools and not tool:
                raise GuardError(code="missing_tool_call")
        return CallMetadata(self.call_id, request_id, request.stream, tool)
