import json
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import anyio
import httpx
import pytest

if TYPE_CHECKING:
    from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from qa.cloud_capacity_http import Collector, consume  # noqa: E402
from qa.paid_guard import GuardError  # noqa: E402


@contextmanager
def native_gateway(mode: str) -> Iterator[tuple[str, dict[str, int]]]:
    counts = {"active": 0, "peak": 0, "accepted": 0, "overflow": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version: ClassVar[str] = "HTTP/1.1"

        def log_message(self, message_format: str, *args: str) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw)
            assert body["model"] == "fixture"
            with lock:
                busy = counts["active"] >= 24
                if busy:
                    counts["overflow"] += 1
                else:
                    counts["active"] += 1
                    counts["accepted"] += 1
                    counts["peak"] = max(counts["peak"], counts["active"])
            if busy:
                self.send_response(429 if mode != "bad-overflow" else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            first = b'data: {"choices":[{"delta":{"content":"fixture"}}]}\n\n'
            tail = (
                b'data: {"choices":[{"delta":{"content":"last"},'
                b'"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            )
            if mode == "missing-done":
                tail = b""
            if mode == "invalid-json":
                first = b"data: malformed\n\n"
            payload_size = len(first) + len(tail)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if mode == "delayed-eof":
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", str(payload_size))
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                if mode == "delayed-eof":
                    body = first + tail
                    self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                    self.wfile.flush()
                    time.sleep(20.1)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return
                self.wfile.write(first)
                self.wfile.flush()
                time.sleep(20.05 if mode in {"pass", "bad-overflow"} else 0.05)
                self.wfile.write(tail)
                self.wfile.flush()
            finally:
                with lock:
                    counts["active"] -= 1

    class Server(ThreadingHTTPServer):
        request_queue_size: ClassVar[int] = 64
        daemon_threads: ClassVar[bool] = True

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", counts
        finally:
            server.shutdown()
            thread.join()


def test_native_http_24_by_3_and_25th_429(tmp_path: Path) -> None:
    with native_gateway("pass") as (url, counts):
        result = anyio.run(Collector(url, "local-only", tmp_path).run)
    saved = json.loads((tmp_path / "capacity-http.json").read_text())
    assert result["streams"] == 72
    assert counts == {"active": 0, "peak": 24, "accepted": 72, "overflow": 3}
    assert saved["passed"] is True
    assert saved["cloud_verified"] is False
    assert len(saved["streams"]) == 72
    assert all(row["first_to_last_data_ms"] >= 20000 for row in saved["streams"])
    assert "local-only" not in (tmp_path / "capacity-http.json").read_text()
    _ = sys.stdout.write(
        json.dumps(
            {
                "surface": "native_loopback_http",
                "counts": counts,
                "metadata_artifact": str(tmp_path / "capacity-http.json"),
            }
        )
        + "\n"
    )


@pytest.mark.parametrize("mode", ["missing-done", "invalid-json", "short"])
def test_native_http_failures_preserve_partial_evidence(
    tmp_path: Path, mode: str
) -> None:
    with (
        native_gateway(mode) as (url, counts),
        pytest.raises(GuardError, match="capacity_round_failed"),
    ):
        anyio.run(Collector(url, "local-only", tmp_path).run)
    saved = json.loads((tmp_path / "capacity-http.json").read_text())
    assert saved["passed"] is False
    assert any(row["error"] for row in saved["streams"])
    assert counts["accepted"] <= 25


def test_immediate_sse_with_delayed_http_eof_is_rejected() -> None:
    record: dict[str, JsonValue] = {}

    async def request(url: str) -> None:
        async with (
            httpx.AsyncClient(trust_env=False, timeout=30) as client,
            client.stream("POST", url, json={"model": "fixture"}) as response,
        ):
            await consume(response, record, anyio.Event(), time.monotonic())

    with native_gateway("delayed-eof") as (url, counts):
        started = time.monotonic()
        with pytest.raises(GuardError, match="capacity_stream_too_short"):
            anyio.run(request, url)
        elapsed = time.monotonic() - started
    assert elapsed >= 20
    assert counts["active"] == 0
    assert record["first_to_last_data_ms"] < 1000
    _ = sys.stdout.write(
        json.dumps(
            {
                "surface": "immediate_sse_delayed_eof",
                "elapsed_seconds": elapsed,
                "record": record,
                "rejected": True,
            }
        )
        + "\n"
    )
