"""Own snapshot-sensitive clients and conditionally register runtime generations."""

from __future__ import annotations

import secrets
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Annotated,
    ClassVar,
    Final,
    Literal,
    Protocol,
    TypedDict,
    overload,
)

import anyio
import boto3.session
import httpx
from botocore.config import Config
from pydantic import BaseModel, ConfigDict, Field, StrictInt

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource, Table

    from llm_gateway.provider_credentials import SecretsClient


class DynamoSession(Protocol):
    """Narrow boto3's optional-service overloads to the installed DynamoDB types."""

    def resource(
        self, service_name: Literal["dynamodb"], *, config: Config
    ) -> DynamoDBServiceResource:
        """Create a DynamoDB resource from the fresh runtime session."""
        ...

    @overload
    def client(
        self, service_name: Literal["dynamodb"], *, config: Config
    ) -> DynamoDBClient: ...

    @overload
    def client(
        self, service_name: Literal["secretsmanager"], *, config: Config
    ) -> RuntimeSecrets: ...


class SecretValue(TypedDict):
    """Raw secret response required by the provider resolver."""

    SecretString: str


class RuntimeSecrets(Protocol):
    """Fresh Secrets Manager client with explicit lifecycle ownership."""

    def get_secret_value(self, *, SecretId: str) -> SecretValue:  # noqa: N803
        """Read the configured server credential."""
        ...

    def close(self) -> None:
        """Close this runtime's connection pool."""
        ...


def runtime_service_clients(
    session: DynamoSession,
) -> tuple[DynamoDBClient, RuntimeSecrets]:
    """Bound both storage services within the cancellation cleanup allowance."""
    config = Config(connect_timeout=3, read_timeout=3, retries={"max_attempts": 0})
    return session.client("dynamodb", config=config), session.client(
        "secretsmanager", config=config
    )


MAX_PAYLOAD_BYTES: Final = 4095


def runtime_database(session: DynamoSession) -> DynamoDBServiceResource:
    """Bound storage retries within the platform hook's thirty-second deadline."""
    return session.resource(
        "dynamodb",
        config=Config(connect_timeout=3, read_timeout=3, retries={"max_attempts": 1}),
    )


class RuntimeConfig(BaseModel):
    """Non-secret resource references supplied by the trusted router."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    pool_table: Annotated[
        str, Field(alias="poolTable", pattern=r"^[A-Za-z0-9_.-]{3,255}$")
    ]
    control_table: Annotated[
        str, Field(alias="controlTable", pattern=r"^[A-Za-z0-9_.-]{3,255}$")
    ]
    ledger_table: Annotated[
        str, Field(alias="ledgerTable", pattern=r"^[A-Za-z0-9_.-]{3,255}$")
    ]
    region: Literal["ap-northeast-1"]


class RunPayload(BaseModel):
    """Application payload nested inside AWS's runHookPayload string."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    slot: Annotated[StrictInt, Field(ge=0, le=2)]
    generation: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    config: RuntimeConfig


class RunRequest(BaseModel):
    """AWS Lambda MicroVM runtime/v1 run request envelope."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    microvm_id: Annotated[str, Field(alias="microvmId", min_length=1, max_length=256)]
    run_hook_payload: Annotated[str, Field(alias="runHookPayload", max_length=4095)]


@dataclass(frozen=True, slots=True)
class RuntimeClients:
    """Clients and ephemeral cache replaced together at each run/resume boundary."""

    session: boto3.session.Session
    pool: Table
    http: httpx.AsyncClient
    instance_id: str
    cache: dict[str, str]
    control: Table
    ledger: DynamoDBClient
    secrets: SecretsClient


class LifecycleError(RuntimeError):
    """A lifecycle transition cannot safely admit application traffic."""


class Lifecycle:
    """Mutable state for one VM; hook transitions serialize and fail closed."""

    def __init__(self) -> None:
        """Create only in-memory state safe to snapshot without runtime identity."""
        self.ready: bool = False
        self.clients: RuntimeClients | None = None
        self.payload: RunPayload | None = None
        self.microvm_id: str | None = None
        self.terminated: bool = False
        self.lock: anyio.Lock = anyio.Lock()
        self.resources: AsyncExitStack = AsyncExitStack()
        self.active: set[anyio.CancelScope] = set()
        self.drained: anyio.Event = anyio.Event()
        self.drained.set()

    async def close(self) -> None:
        """Disable traffic before dropping credentials, connections, and caches."""
        self.ready = False
        for scope in self.active:
            scope.cancel()
        await self.drained.wait()
        if self.clients is not None:
            self.clients.cache.clear()
        self.clients = None
        await self.resources.aclose()

    async def activate(self, request: RunRequest | None = None) -> None:
        """Fresh credentials and a successful generation write precede readiness."""
        async with self.lock:
            await self.close()
            if self.terminated:
                msg = "runtime_terminated"
                raise LifecycleError(msg)
            if request is not None:
                payload = RunPayload.model_validate_json(request.run_hook_payload)
                if len(request.run_hook_payload.encode()) > MAX_PAYLOAD_BYTES:
                    msg = "run_payload_too_large"
                    raise LifecycleError(msg)
                if self.payload is not None and (
                    self.payload != payload or self.microvm_id != request.microvm_id
                ):
                    msg = "runtime_identity_changed"
                    raise LifecycleError(msg)
                self.payload, self.microvm_id = payload, request.microvm_id
            if self.payload is None or self.microvm_id is None:
                msg = "run_required"
                raise LifecycleError(msg)
            try:
                session = boto3.session.Session(region_name=self.payload.config.region)
                credentials = await anyio.to_thread.run_sync(session.get_credentials)
                if credentials is None:
                    msg = "runtime_credentials_unavailable"
                    raise LifecycleError(msg)
                _ = await anyio.to_thread.run_sync(credentials.get_frozen_credentials)
                database = runtime_database(session)
                _ = self.resources.callback(database.meta.client.close)
                ledger_client, secret_client = runtime_service_clients(session)
                _ = self.resources.callback(secret_client.close)
                _ = self.resources.callback(ledger_client.close)
                http = await self.resources.enter_async_context(
                    httpx.AsyncClient(
                        timeout=httpx.Timeout(connect=10, read=120, write=10, pool=10),
                        limits=httpx.Limits(
                            max_connections=8, max_keepalive_connections=8
                        ),
                        transport=httpx.AsyncHTTPTransport(retries=0),
                        trust_env=False,
                    )
                )
                clients = RuntimeClients(
                    session,
                    database.Table(self.payload.config.pool_table),
                    http,
                    secrets.token_hex(32),
                    {},
                    database.Table(self.payload.config.control_table),
                    ledger_client,
                    secret_client,
                )
                await anyio.to_thread.run_sync(self.register, clients)
                self.clients = clients
                self.ready = True
            finally:
                if not self.ready:
                    await self.close()

    def register(self, clients: RuntimeClients) -> None:
        """Prevent stale VMs from overwriting replacement slots, even on resume."""
        if self.payload is None or self.microvm_id is None:
            msg = "run_required"
            raise LifecycleError(msg)
        _ = clients.pool.update_item(
            Key={"pk": f"SLOT#{self.payload.slot}", "sk": "META"},
            UpdateExpression=(
                "SET microvmId = :vm, #status = :ready, runtimeInstanceId = :instance"
            ),
            ConditionExpression=(
                "generation = :generation AND #status IN (:provisioning, :ready) "
                "AND (attribute_not_exists(microvmId) OR microvmId = :vm) "
                "AND expiresAt > :now"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":generation": self.payload.generation,
                ":vm": self.microvm_id,
                ":ready": "ready",
                ":provisioning": "provisioning",
                ":instance": clients.instance_id,
                ":now": int(time.time()),
            },
        )

    async def suspend(self, *, terminate: bool = False) -> None:
        """Keep slot ownership intact while removing snapshot-sensitive resources."""
        async with self.lock:
            self.terminated = self.terminated or terminate
            await self.close()
