"""Execute one admitted HTTP request through durable settlement and permit release."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from hashlib import sha256
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, final

import anyio
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, JsonValue, ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse

from llm_gateway.auth import Authority
from llm_gateway.catalog import CatalogError, CatalogModel, Readiness, prepare_call
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.entities import AccessDeniedError
from llm_gateway.events import Admission, Transition
from llm_gateway.ledger import Ledger
from llm_gateway.provider_credentials import secrets_provider_call
from llm_gateway.providers import ProviderError
from llm_gateway.runtime_http import RuntimeOutput
from llm_gateway.runtime_permit import Permit
from llm_gateway.usage_settlement import settle_gemini

if TYPE_CHECKING:
    from starlette.types import Send

    from llm_gateway.catalog import PreparedCall
    from llm_gateway.entities import AuthContext
    from llm_gateway.lifecycle import Lifecycle, RuntimeClients

MAX_BODY: Final = 1024 * 1024


@final
class GatewayRequest:
    """Mutable response/attempt state belongs exclusively to one HTTP invocation."""

    def __init__(self, request: Request, lifecycle: Lifecycle, send: Send) -> None:
        """Retain no request state beyond this invocation."""
        self.request = request
        self.lifecycle = lifecycle
        self.send = send
        self.output = RuntimeOutput(request, send)
        self.dispatched = False
        self.finished = False
        self.permit: Permit | None = None
        self.ledger: Ledger | None = None

    async def handle(self) -> None:  # noqa: C901 - centralize typed HTTP failure mapping
        """Keep resource ownership through the final response and shielded cleanup."""
        clients = self.lifecycle.clients
        if not self.lifecycle.ready or clients is None:
            await self.output.error("runtime_unavailable", 503)
            return
        with anyio.CancelScope() as scope:
            if not self.lifecycle.active:
                self.lifecycle.drained = anyio.Event()
            self.lifecycle.active.add(scope)
            try:
                permit = Permit.headers(self.request.headers)
                deadline = await anyio.to_thread.run_sync(
                    permit.verify, self.lifecycle, clients
                )
                self.permit = permit
                remaining = deadline - time.time()
                if remaining <= 0:
                    await self.output.error("request_expired", 408)
                    return
                with anyio.fail_after(remaining):
                    await self.run(clients)
            except (AccessDeniedError, ProviderError) as error:
                await self.output.error(error.code, error.status)
            except (ValidationError, UnicodeDecodeError, CatalogError):
                await self.output.error("invalid_request", 400)
            except TimeoutError:
                await self.output.error("request_timeout", 504)
            except (BotoCoreError, ClientError):
                await self.output.error("state_unavailable", 503)
            except anyio.get_cancelled_exc_class():
                with anyio.move_on_after(1, shield=True):
                    await self.output.error("runtime_interrupted", 503)
                raise
            except (ClientDisconnect, OSError):
                # A closed peer cannot receive an error; settlement still runs below.
                self.output.started = True
            finally:
                await self.cleanup(clients)
                self.lifecycle.active.discard(scope)
                if not self.lifecycle.active:
                    self.lifecycle.drained.set()

    async def cleanup(self, clients: RuntimeClients) -> None:
        """Preserve durable recovery state if bounded cleanup cannot reach storage."""
        try:
            with anyio.move_on_after(20, shield=True):
                if self.dispatched and not self.finished:
                    await self.transition(
                        Transition(status="unknown", reason="request_interrupted")
                    )
        except (BotoCoreError, ClientError, AccessDeniedError):
            self.finished = False  # Dispatched state remains discoverable for recovery.
        finally:
            try:
                with anyio.move_on_after(10, shield=True):
                    if self.permit is not None:
                        await anyio.to_thread.run_sync(self.permit.release, clients)
            except (BotoCoreError, ClientError):
                self.finished = False  # The lease retains ownership until expiry.

    async def transition(self, change: Transition) -> None:
        """All money changes use the same admitted attempt and original ledger."""
        if self.ledger is None or self.permit is None:
            code = "runtime_unavailable"
            raise AccessDeniedError(code, 503)
        event = await anyio.to_thread.run_sync(
            self.ledger.transition,
            str(self.permit.attempt_id),
            change,
            datetime.now(UTC),
        )
        if event.status != change.status:
            code = "attempt_state_changed"
            raise AccessDeniedError(code, 409)

    async def run(self, clients: RuntimeClients) -> None:
        """Authenticate fresh authority before models visibility or admission."""
        authorization = self.request.headers.get("authorization", "")
        if not authorization.startswith("Bearer "):
            code = "invalid_api_key"
            raise AccessDeniedError(code, 401)
        authority = Authority(clients.control)
        context = await anyio.to_thread.run_sync(
            authority.virtual_key, authorization[7:], datetime.now(UTC)
        )
        key = context.key
        if key is None or self.permit is None or self.lifecycle.payload is None:
            code = "invalid_api_key"
            raise AccessDeniedError(code, 401)
        if self.request.method == "GET" and self.request.url.path == "/v1/models":
            await self.models(authority, context)
            return
        if (
            self.request.method != "POST"
            or self.request.url.path != "/v1/chat/completions"
        ):
            code = "not_found"
            raise AccessDeniedError(code, 404)
        raw = bytearray()
        async for chunk in self.request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_BODY:
                code = "request_too_large"
                raise AccessDeniedError(code, 413)
        chat = ChatRequest.model_validate_json(raw.decode("utf-8"))
        if chat.model not in key.allowed_models:
            raise AccessDeniedError
        model = await anyio.to_thread.run_sync(
            authority.read, (f"ORG#{key.org_id}", f"MODEL#{chat.model}"), CatalogModel
        )
        prepared = prepare_call(
            model,
            chat,
            Readiness(
                datetime.now(UTC),
                frozenset([model.credential_reference])
                if model.credential_reference
                else frozenset(),
                bedrock_iam_available=True,
            ),
        )
        self.ledger = Ledger(
            clients.ledger, authority, self.lifecycle.payload.config.ledger_table
        )
        admission = Admission(
            attempt_id=str(self.permit.attempt_id),
            request_id=str(self.permit.request_id),
            body_hash=sha256(raw).hexdigest(),
            idempotency_key=self.request.headers.get("idempotency-key"),
        )
        _ = await anyio.to_thread.run_sync(
            self.ledger.reserve, context, prepared, admission, datetime.now(UTC)
        )
        await self.transition(Transition(status="dispatched"))
        self.dispatched = True
        await self.chat(clients, prepared)

    async def models(self, authority: Authority, context: AuthContext) -> None:
        """List only current enabled aliases granted to this virtual key."""
        key = context.key
        if key is None:
            raise AccessDeniedError
        models: list[dict[str, JsonValue]] = []
        for alias in key.allowed_models:
            try:
                model = await anyio.to_thread.run_sync(
                    authority.read,
                    (f"ORG#{key.org_id}", f"MODEL#{alias}"),
                    CatalogModel,
                )
            except AccessDeniedError as error:
                if error.status != HTTPStatus.FORBIDDEN:
                    raise
                continue
            if model.enabled and model.org_id == key.org_id and model.alias == alias:
                models.append(
                    {
                        "id": alias,
                        "object": "model",
                        "created": 0,
                        "owned_by": "gateway",
                    }
                )
        await JSONResponse({"object": "list", "data": models})(
            self.request.scope, self.request.receive, self.send
        )

    async def chat(self, clients: RuntimeClients, prepared: PreparedCall) -> None:
        """Forward SDK frames once; native evidence alone authorizes success."""
        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(self.output.watch_disconnect, tasks.cancel_scope)
            try:
                async with secrets_provider_call(prepared, clients.secrets) as result:
                    response = None
                    async for chunk in result.chunks:
                        data = BaseModel.model_dump(
                            chunk, mode="json", exclude_none=True
                        )
                        data["model"] = prepared.model_stamp.sk.removeprefix("MODEL#")
                        if prepared.request.stream:
                            await self.output.frame("data: " + json.dumps(data))
                        else:
                            response = data
                    change = settle_gemini(prepared, result.usage)
                    with anyio.fail_after(20, shield=True):
                        await self.transition(change)
                        self.finished = True
                    if change.status != "settled":
                        await self.output.error("usage_unavailable", 502)
                    elif prepared.request.stream:
                        await self.output.frame("data: [DONE]", final=True)
                    elif response is not None:
                        await JSONResponse(response)(
                            self.request.scope, self.request.receive, self.send
                        )
                    else:
                        await self.output.error("provider_error", 502)
            except (ProviderError, AccessDeniedError) as error:
                await self.output.error(error.code, error.status)
            except (BotoCoreError, ClientError, TimeoutError):
                await self.output.error("state_unavailable", 503)
            except (ClientDisconnect, OSError):
                self.output.started = True  # A closed peer cannot receive an error.
            finally:
                tasks.cancel_scope.cancel()
