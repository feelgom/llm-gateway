"""Server-side Secrets Manager resolution, without a process-global key cache."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Protocol, TypedDict, runtime_checkable

import anyio
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import SecretStr

from llm_gateway.catalog import PreparedCall
from llm_gateway.providers import ProviderError, ProviderResult, provider_call


class SecretValue(TypedDict):
    """Secrets Manager raw-string credential response."""

    SecretString: str


@runtime_checkable
class SecretsClient(Protocol):
    """The existing boto3 client surface used by the resolver."""

    def get_secret_value(self, *, SecretId: str) -> SecretValue:  # noqa: N803
        """Keep the AWS SDK parameter spelling at this external boundary."""
        ...


@asynccontextmanager
async def secrets_provider_call(
    call: PreparedCall, client: SecretsClient
) -> AsyncGenerator[ProviderResult]:
    """Use a fresh lifecycle-owned Secrets Manager client; secret is a raw API key."""
    credential = None
    if not call.provider_model.startswith("bedrock/"):
        if call.credential_reference is None:
            code = "missing_credential"
            raise ProviderError(code, 503)

        def load() -> SecretValue:
            return client.get_secret_value(SecretId=call.credential_reference or "")

        try:
            value = await anyio.to_thread.run_sync(load)
            credential = SecretStr(value["SecretString"])
        except (BotoCoreError, ClientError, KeyError, TypeError):
            code = "credential_unavailable"
            raise ProviderError(code, 503) from None
    async with provider_call(call, credential) as result:
        yield result
