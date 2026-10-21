"""Loopback-only synthetic provider fixture; never a gateway or a real model client."""

import argparse
import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar, Final, final, override

from pydantic import BaseModel, ConfigDict, ValidationError

BODY_LIMIT: Final = 65_536
MODES: Final = (
    "success", "tool-fragments", "provider-error", "missing-usage", "disconnect", "stream-error",
)
USAGE: Final = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}


class FixtureRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True)
    stream: bool = False


class Arguments(argparse.Namespace):
    port: int = 8002
    ready_file: Path | None = None


@final
class ProviderFixture(BaseHTTPRequestHandler):
    """Serve stateless canned responses without retaining or echoing request data."""

    protocol_version = "HTTP/1.1"
    connection: socket.socket

    @override
    def log_message(self, format: str, *args: str) -> None:
        """Suppress access logs so request paths and headers never enter evidence."""

    @override
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(1)

    def send_json(self, status: int, payload: str) -> None:
        body = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        _ = self.wfile.write(body)
        self.close_connection = True

    def reject(self, status: int, code: str) -> None:
        self.send_json(status, json.dumps({"error": {
            "message": "Synthetic fixture rejection", "type": "fixture_error",
            "param": None, "code": code,
        }}))

    def do_GET(self) -> None:
        if self.path != "/health":
            self.reject(404, "fixture_route_not_found")
            return
        self.send_json(200, '{"fixture":"provider-stub","status":"ready"}')

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.reject(404, "fixture_route_not_found")
            return
        if self.headers.get("Transfer-Encoding"):
            self.reject(400, "unsupported_transfer_encoding")
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1:
            self.reject(411, "content_length_required")
            return
        try:
            length = int(lengths[0])
        except ValueError:
            self.reject(400, "invalid_content_length")
            return
        if not 0 <= length <= BODY_LIMIT:
            self.reject(413, "body_limit_exceeded")
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                self.reject(400, "incomplete_body")
                return
            request = FixtureRequest.model_validate_json(raw)
        except TimeoutError:
            self.reject(408, "body_timeout")
            return
        except ValidationError:
            self.reject(400, "invalid_json")
            return
        mode = self.headers.get("X-Fixture-Mode", "success")
        if mode not in MODES:
            self.reject(400, "unknown_fixture_mode")
            return
        if mode == "provider-error":
            self.reject(503, "synthetic_provider_failure")
            return
        if not request.stream:
            if mode in ("disconnect", "stream-error", "tool-fragments"):
                self.reject(400, "stream_required")
                return
            response = {
                "id": "fixture-chat", "object": "chat.completion", "created": 0,
                "model": "fixture-model", "choices": [{"index": 0,
                    "message": {"role": "assistant", "content": "fixture hello"},
                    "finish_reason": "stop"}],
            }
            self.send_json(200, json.dumps(response | (
                {"usage": USAGE} if mode != "missing-usage" else {}
            )))
            return
        try:
            self.stream(mode)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def event(self, payload: str) -> None:
        body = f"data: {payload}\n\n".encode()
        _ = self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
        self.wfile.flush()

    def stream(self, mode: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        deltas = [{"role": "assistant"}, {"content": "fixture "}, {"content": "hello"}]
        if mode == "tool-fragments":
            deltas = [{"role": "assistant"}, {"tool_calls": [{"index": 0,
                "id": "fixture-call", "type": "function", "function": {
                    "name": "weather", "arguments": '{"city":'}}]},
                {"tool_calls": [{"index": 0, "function": {"arguments": '"Seoul"}'}}]}]
        for index, delta in enumerate(deltas):
            self.event(json.dumps({"id": "fixture-chat", "object": "chat.completion.chunk",
                "created": 0, "model": "fixture-model", "choices": [{"index": 0,
                    "delta": delta, "finish_reason": None}]}))
            if mode == "disconnect" and index == 0:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            # Delays are the wire fixture behavior being measured, not test synchronization.
            time.sleep(0.12)
        if mode == "stream-error":
            self.event('{"error":{"message":"Synthetic stream failure","type":"fixture_error",' +
                       '"param":null,"code":"synthetic_stream_failure"}}')
        else:
            self.event(json.dumps({"id": "fixture-chat", "object": "chat.completion.chunk",
                "created": 0, "model": "fixture-model", "choices": [{"index": 0,
                    "delta": {}, "finish_reason": "tool_calls" if mode == "tool-fragments" else "stop"}]}))
            if mode != "missing-usage":
                self.event(json.dumps({"id": "fixture-chat", "object": "chat.completion.chunk",
                    "created": 0, "model": "fixture-model", "choices": [], "usage": USAGE}))
            self.event("[DONE]")
        _ = self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self.close_connection = True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--port", type=int, default=8002)
    _ = parser.add_argument("--ready-file", type=Path)
    args = parser.parse_args(namespace=Arguments())
    with ThreadingHTTPServer(("127.0.0.1", args.port), ProviderFixture) as server:
        if args.ready_file:
            with args.ready_file.open("x") as ready:
                os.chmod(args.ready_file, 0o600)
                json.dump({"pid": os.getpid(), "url": f"http://127.0.0.1:{server.server_port}"}, ready)
        server.serve_forever(poll_interval=0.1)


if __name__ == "__main__":
    main()
