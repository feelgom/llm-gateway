"""Serialize safe OpenAI errors and ordered, backpressured SSE frames."""

import json
from typing import final

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Send


@final
class RuntimeOutput:
    """Track whether this invocation has committed its HTTP response headers."""

    def __init__(self, request: Request, send: Send) -> None:
        """Own only this invocation's HTTP output state."""
        self.request = request
        self.send = send
        self.started = False

    async def watch_disconnect(self, scope: anyio.CancelScope) -> None:
        """Cancel request execution when the downstream peer closes its connection."""
        while True:
            message = await self.request.receive()
            if message["type"] == "http.disconnect":
                scope.cancel()
                return

    async def error(self, code: str, status: int) -> None:
        """Expose stable codes without upstream exceptions or user content."""
        body = {
            "error": {
                "message": code,
                "type": "gateway_error",
                "code": code,
                "param": None,
            }
        }
        if self.started:
            await self.frame("event: error\ndata: " + json.dumps(body), final=True)
        else:
            await JSONResponse(body, status_code=status)(
                self.request.scope, self.request.receive, self.send
            )

    async def frame(self, text: str, *, final: bool = False) -> None:
        """Await each send so downstream backpressure bounds the provider reader."""
        if not self.started:
            await self.send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/event-stream"),
                        (b"cache-control", b"no-cache"),
                    ],
                }
            )
            self.started = True
        await self.send(
            {
                "type": "http.response.body",
                "body": (text + "\n\n").encode(),
                "more_body": not final,
            }
        )
