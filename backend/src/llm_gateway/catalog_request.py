"""Public chat boundary: only bounded text and client-side function tools."""

from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictInt,
    model_validator,
)


class RequestRecord(BaseModel):
    """Reject unknown provider options before constructing SDK arguments."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", strict=True
    )


class FunctionCall(RequestRecord):
    """Opaque function arguments are forwarded, never executed."""

    name: Annotated[str, Field(min_length=1, max_length=64)]
    arguments: str


class ToolCall(RequestRecord):
    """Completed tool-call history accepted by the chat API."""

    id: str
    type: Literal["function"]
    function: FunctionCall


class Message(RequestRecord):
    """Text-only message with optional client tool-call history."""

    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None


class ToolFunction(RequestRecord):
    """JSON schema describes client functions, never provider-side tools."""

    name: Annotated[str, Field(min_length=1, max_length=64)]
    description: str | None = None
    parameters: dict[str, JsonValue]
    strict: StrictBool | None = None


class Tool(RequestRecord):
    """Only function tools have a bounded provider billing contract."""

    type: Literal["function"]
    function: ToolFunction


class FunctionName(RequestRecord):
    """Named function selection."""

    name: str


class ToolChoice(RequestRecord):
    """Select a client function without accepting arbitrary provider options."""

    type: Literal["function"]
    function: FunctionName


class ChatRequest(RequestRecord):
    """Allowlist shared by reservation and dispatch; unknown fields fail closed."""

    model: str
    messages: Annotated[list[Message], Field(min_length=1)]
    stream: StrictBool = False
    n: Annotated[StrictInt, Field(ge=1, le=1)] = 1
    max_tokens: Annotated[StrictInt, Field(ge=1)] | None = None
    max_completion_tokens: Annotated[StrictInt, Field(ge=1)] | None = None
    temperature: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None = None
    tools: list[Tool] | None = None
    tool_choice: Literal["auto", "none", "required"] | ToolChoice | None = None

    @model_validator(mode="after")
    def exclusive_output_limit(self) -> Self:
        """Two competing output limits cannot define one reservation."""
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            msg = "conflicting_output_limits"
            raise ValueError(msg)
        return self
