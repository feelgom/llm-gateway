"""Actual boto3 HTTP wire fixture for SQS and metadata-only S3 fault injection."""

import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

if TYPE_CHECKING:
    from pydantic import JsonValue


class Wire:
    """HTTP requests mutate synthetic sink state and explicit fault controls."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.messages: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.metrics: list[JsonValue] = []
        self.fail = ""
        self.paused = ""
        self.entered = Event()
        self.resume = Event()


def serve(wire: Wire) -> tuple[ThreadingHTTPServer, Thread]:  # noqa: C901 - wire fixture
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: str) -> None:
            return

        def respond(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def fault(self, operation: str) -> bool:
            wire.calls.append((operation, self.path))
            if wire.paused == operation:
                wire.paused = ""
                wire.entered.set()
                assert wire.resume.wait(15)
            if wire.fail == operation:
                self.respond(
                    503,
                    b"<Error><Code>ServiceUnavailable</Code></Error>",
                    "application/xml",
                )
                return True
            return False

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("X-Amz-Target", "").endswith(".PutMetricData"):
                wire.calls.append(("metric", self.path))
                wire.metrics.append(json.loads(body))
                self.respond(200, b"{}", "application/x-amz-json-1.0")
                return
            if self.fault("send"):
                return
            message = json.loads(body)["MessageBody"]
            wire.messages.append(message)
            result = {
                "MessageId": str(len(wire.messages)),
                "MD5OfMessageBody": hashlib.md5(
                    message.encode(), usedforsecurity=False
                ).hexdigest(),
            }
            self.respond(200, json.dumps(result).encode(), "application/x-amz-json-1.0")

        def do_PUT(self) -> None:
            key = unquote(urlsplit(self.path).path).split("/", 2)[2]
            source = self.headers.get("x-amz-copy-source")
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.fault("copy" if source else "put"):
                return
            if source:
                source_key = unquote(source).lstrip("/").split("/", 1)[1]
                if source_key not in wire.objects:
                    self.respond(
                        404, b"<Error><Code>NoSuchKey</Code></Error>", "application/xml"
                    )
                    return
                body = wire.objects[source_key]
            wire.objects[key] = body
            self.respond(
                200,
                b'<CopyObjectResult><ETag>"fixture"</ETag></CopyObjectResult>'
                if source
                else b"",
                "application/xml",
            )

        def do_GET(self) -> None:
            if self.fault("list"):
                return
            prefix = parse_qs(urlsplit(self.path).query)["prefix"][0]
            keys = [key for key in sorted(wire.objects) if key.startswith(prefix)]
            content = "".join(
                f"<Contents><Key>{escape(key)}</Key></Contents>" for key in keys
            )
            self.respond(
                200,
                f"<ListBucketResult><IsTruncated>false</IsTruncated>{content}</ListBucketResult>".encode(),
                "application/xml",
            )

        def do_DELETE(self) -> None:
            if self.fault("delete"):
                return
            key = unquote(urlsplit(self.path).path).split("/", 2)[2]
            wire.objects.pop(key, None)
            self.respond(204, b"", "application/xml")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread
