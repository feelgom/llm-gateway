"""One admitted provider call; settlement and gateway DONE belong to the caller."""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final

import anyio
import httpx
import litellm
from litellm import ModelResponse, ModelResponseStream
from litellm.exceptions import Timeout
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai import APIError, AsyncOpenAI
from pydantic import JsonValue, SecretStr, TypeAdapter

from llm_gateway.catalog import PreparedCall
from llm_gateway.provider_usage import UsageEvidence, UsageTransport

type SDKArgument = JsonValue | AsyncOpenAI | AsyncHTTPHandler | httpx.Timeout

ENDPOINTS: Final = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openrouter": "https://openrouter.ai/api/v1",
}


class ProviderError(Exception):
    """Only stable safe codes cross the upstream error boundary."""

    def __init__(self, code: str, status: int) -> None:
        """Accept safe gateway codes, never the SDK exception text."""
        self.code: str = code
        self.status: int = status
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ProviderResult:
    """Ordered SDK chunks plus native, potentially incomplete usage evidence."""

    chunks: AsyncIterator[ModelResponse | ModelResponseStream]
    usage: UsageEvidence


async def _responses(
    arguments: dict[str, SDKArgument],
) -> AsyncGenerator[ModelResponse | ModelResponseStream]:
    try:
        response = await litellm.acompletion(**arguments)
        if isinstance(response, ModelResponse):
            yield response
        else:
            try:
                async for chunk in response:
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
    except (TimeoutError, httpx.TimeoutException, Timeout):
        code = "provider_timeout"
        raise ProviderError(code, 504) from None
    except (APIError, httpx.HTTPError, ValueError, KeyError, TypeError):
        code = "provider_error"
        raise ProviderError(code, 502) from None


@asynccontextmanager
async def provider_call(
    call: PreparedCall, credential: SecretStr | None
) -> AsyncGenerator[ProviderResult]:
    """Consume inside the context; exit cancels/closes this call's connections.

    The trusted server resolves credential_reference before entering. Credentials
    are never read implicitly from process environment for direct API providers.
    A fresh context after resume owns fresh clients, without SDK global mutation.
    """
    provider = call.provider_model.split("/", 1)[0]
    if provider not in {*ENDPOINTS, "bedrock"}:
        code = "provider_unavailable"
        raise ProviderError(code, 503)
    if provider != "bedrock" and (
        credential is None or not credential.get_secret_value()
    ):
        code = "missing_credential"
        raise ProviderError(code, 503)
    timeout = httpx.Timeout(120, connect=10)
    usage = UsageEvidence()
    async with httpx.AsyncClient(
        timeout=timeout,
        trust_env=False,
        transport=UsageTransport(usage),
        headers={"Accept-Encoding": "identity"},
    ) as http:
        handler = AsyncHTTPHandler(timeout=timeout)
        await handler.close()
        handler.client = http
        key = (
            credential.get_secret_value()
            if credential is not None and provider != "bedrock"
            else None
        )
        client = (
            AsyncOpenAI(api_key=key, http_client=http, max_retries=0)
            if provider == "openai"
            else handler
        )
        arguments: dict[str, SDKArgument] = dict(
            TypeAdapter(dict[str, JsonValue]).validate_python(
                call.request.model_dump(exclude_none=True)
            )
        )
        arguments.update(
            model=call.provider_model,
            api_key=key,
            api_base=ENDPOINTS.get(provider),
            client=client,
            timeout=timeout,
            num_retries=0,
            max_retries=0,
            fallbacks=[],
            caching=False,
            metadata={"no-log": True},
        )
        arguments["no-log"] = True
        if provider == "openrouter":
            arguments["extra_body"] = {"provider": {"allow_fallbacks": False}}
        if call.request.stream:
            arguments["stream_options"] = {"include_usage": True}

        iterator = _responses(arguments)
        try:
            with anyio.fail_after(840):
                yield ProviderResult(iterator, usage)
        except TimeoutError:
            code = "provider_timeout"
            raise ProviderError(code, 504) from None
        finally:
            with anyio.CancelScope(shield=True):
                await iterator.aclose()
                await http.aclose()
