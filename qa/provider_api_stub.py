"""Loopback HTTP fixture; raw request captures stay in memory and must not be logged."""

import json
import socket
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import TracebackType
from typing import ClassVar, Literal, Self, final, override
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from qa.bedrock_payloads import event_frame
from qa.provider_api_payloads import Protocol, payloads

type Mode = Literal["success", "missing_usage", "malformed", "401", "429", "500", "timeout", "disconnect", "stream_error", "corrupt_crc", "truncated_frame"]


class NativeRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True, extra="allow")
    stream: bool = False
    tools: list[JsonValue] = []


@dataclass(frozen=True, slots=True)
class CapturedRequest:
    path: str
    headers: dict[str, str]
    body: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class RequestRecord:
    protocol: Protocol
    stream: bool
    has_tools: bool
    auth_present: bool
    body_bytes: int


@final
class ProviderAPIStub:
    """Own mutable per-test mode/captures and join all request threads on context exit."""

    def __init__(self) -> None:
        self.mode: Mode = "success"
        self.error_message = "synthetic provider failure"
        self.requests: list[CapturedRequest] = []
        self.records: list[RequestRecord] = []
        self.stopping = Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.server.daemon_threads = False
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def configure(self, mode: Mode) -> None:
        self.mode = TypeAdapter(Mode).validate_python(mode)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fixture = self

        @final
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            connection: socket.socket

            @override
            def log_message(self, format: str, *args: str) -> None:
                return

            @override
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(1)

            def reply(self, status: int, body: str) -> None:
                raw = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                _ = self.wfile.write(raw)
                self.close_connection = True

            def do_POST(self) -> None:
                try:
                    self.respond()
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    self.close_connection = True

            def respond(self) -> None:
                path = urlsplit(self.path).path
                protocol: Protocol
                if path.endswith("/chat/completions"):
                    protocol = "openai"
                elif path.endswith("/messages"):
                    protocol = "anthropic"
                elif path.startswith("/v1beta/models/") and path.endswith((":generateContent", ":streamGenerateContent")):
                    protocol = "gemini"
                elif path.startswith("/model/") and path.endswith(("/converse", "/converse-stream")):
                    protocol = "bedrock"
                else:
                    self.reply(404, '{"error":{"message":"fixture route not found"}}')
                    return
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                    self.reply(400, '{"error":{"message":"invalid framing"}}')
                    return
                try:
                    length = int(lengths[0])
                    if not 0 <= length <= 65_536:
                        self.reply(413, '{"error":{"message":"body limit"}}')
                        return
                    raw = self.rfile.read(length)
                    request = NativeRequest.model_validate_json(raw)
                    body = TypeAdapter(dict[str, JsonValue]).validate_json(raw)
                except (ValueError, ValidationError):
                    self.reply(400, '{"error":{"message":"invalid request"}}')
                    return
                stream = request.stream or path.endswith((":streamGenerateContent", "/converse-stream"))
                has_tools = bool(request.tools or body.get("toolConfig"))
                headers = {key.lower(): value for key, value in self.headers.items()}
                fixture.requests.append(CapturedRequest(self.path, headers, body))
                fixture.records.append(RequestRecord(protocol, stream, has_tools,
                    bool(headers.get("authorization") or headers.get("x-api-key") or headers.get("x-goog-api-key")
                         or "key=" in urlsplit(self.path).query), len(raw)))
                mode = fixture.mode
                if mode in ("401", "429", "500"):
                    self.reply(int(mode), json.dumps({"error": {"message": fixture.error_message,
                        "type": "fixture_error", "code": int(mode)}}))
                    return
                if mode == "timeout":
                    _ = fixture.stopping.wait(2)
                if mode == "malformed":
                    self.reply(200, "{invalid-json")
                    return
                response = payloads(protocol, tools=has_tools, usage=mode != "missing_usage", stream=stream)
                if not stream:
                    if mode == "disconnect":
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.close_connection = True
                        return
                    self.reply(200, next(response))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.amazon.eventstream" if protocol == "bedrock" else "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                for index, payload in enumerate(response):
                    event = f"event: {json.loads(payload)['type']}\n" if protocol == "anthropic" else ""
                    chunk = f"{event}data: {payload}\n\n".encode()
                    if protocol == "bedrock":
                        envelope = json.loads(payload)
                        name = next(iter(envelope))
                        chunk = event_frame(name, json.dumps(envelope[name]))
                        if name == "metadata" and mode == "corrupt_crc":
                            chunk = chunk[:-1] + bytes([chunk[-1] ^ 1])
                        if name == "metadata" and mode == "truncated_frame":
                            chunk = chunk[:-1]
                        if mode == "stream_error" and index == 1:
                            chunk = event_frame("modelStreamErrorException",
                                                '{"message":"synthetic stream failure","originalStatusCode":500}')
                    _ = self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                    if protocol == "bedrock" and mode == "stream_error" and index == 1:
                        break
                    if mode == "disconnect" and index == 0:
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.close_connection = True
                        return
                    if fixture.stopping.wait(0.04):
                        return
                _ = self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                self.close_connection = True

        return Handler
