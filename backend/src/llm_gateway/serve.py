"""Separate API and platform-hook listeners sharing one lifecycle and event loop."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal, assert_never

import anyio
import uvicorn
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from llm_gateway.lifecycle import Lifecycle, LifecycleError, RunRequest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.types import Receive, Scope, Send

HOOK_PREFIX: Final = "/aws/lambda-microvms/runtime/v1"
MAX_HOOK_BODY: Final = 8192
Hook = Literal["ready", "validate", "run", "resume", "suspend", "terminate"]


async def invoke_hook(hook: Hook, request: Request, lifecycle: Lifecycle) -> Response:
    """Dispatch the platform-only protocol with bounded input and fail-closed state."""
    match hook:
        case "ready" | "validate":
            if lifecycle.payload is not None or lifecycle.clients is not None:
                return Response(status_code=503)
        case "run":
            lifecycle.ready = False
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_HOOK_BODY:
                    return Response(status_code=413)
            await lifecycle.activate(RunRequest.model_validate_json(bytes(body)))
        case "resume":
            await lifecycle.activate()
        case "suspend":
            await lifecycle.suspend()
        case "terminate":
            await lifecycle.suspend(terminate=True)
        case _:
            assert_never(hook)
    return Response(status_code=200)


def applications(lifecycle: Lifecycle) -> tuple[FastAPI, FastAPI]:
    """Build-time hooks never initialize runtime clients or enable API requests."""
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    hooks = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    async def gateway(scope: Scope, receive: Receive, send: Send) -> None:
        # Importing LiteLLM is deferred until a Run-owned request reaches the API.
        from llm_gateway.app import GatewayRequest  # noqa: PLC0415

        await GatewayRequest(Request(scope, receive), lifecycle, send).handle()

    api.mount("/v1", gateway)

    @api.middleware("http")
    async def readiness(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not lifecycle.ready:
            return JSONResponse({"error": "runtime_unavailable"}, status_code=503)
        return await call_next(request)

    @api.get("/health/ready")
    async def health() -> Response:
        return Response(status_code=200)

    @hooks.post(HOOK_PREFIX + "/{hook}")
    async def transition(hook: Hook, request: Request) -> Response:
        try:
            with anyio.fail_after(30):
                return await invoke_hook(hook, request, lifecycle)
        except (
            ValidationError,
            LifecycleError,
            BotoCoreError,
            ClientError,
            TimeoutError,
        ):
            await lifecycle.close()
            return JSONResponse({"error": "lifecycle_unavailable"}, status_code=503)

    return api, hooks


async def main() -> None:
    """Open both listeners without accessing AWS or tenant state before /run."""
    lifecycle = Lifecycle()
    api, hooks = applications(lifecycle)
    try:
        async with anyio.create_task_group() as tasks:
            for app, port in ((api, 8080), (hooks, 8081)):
                server = uvicorn.Server(
                    uvicorn.Config(
                        app,
                        host="0.0.0.0",  # noqa: S104 - platform ingress needs both listeners
                        port=port,
                        access_log=False,
                        log_level="warning",
                    )
                )
                _ = tasks.start_soon(server.serve)
    finally:
        await lifecycle.close()


if __name__ == "__main__":
    anyio.run(main)
