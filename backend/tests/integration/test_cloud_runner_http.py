"""Real localhost wire failures retain one reservation and never resend."""

import json
import socket
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from pydantic import JsonValue  # noqa: E402
from qa import cloud_deployment  # noqa: E402
from qa.cloud_deployment import Deployment, Receipt  # noqa: E402
from qa.cloud_http import GatewayCall  # noqa: E402
from qa.paid_guard import GuardError, initialize, inspect, reserve_and_call  # noqa: E402
from qa.run_cloud import smoke_plan  # noqa: E402
from scripts.deploy import Manifest  # noqa: E402
from scripts.preflight import Target  # noqa: E402

from tests.model_receipt import model_config  # noqa: E402


class Wire:
    """Mutable server fixture accumulates requests and selects failure responses."""

    def __init__(self) -> None:
        self.url = ""
        self.mode = "ok"
        self.requests: list[str] = []
        self.request_id = str(uuid4())
        self.header_delay: float = 0.0
        self.stop: Event = Event()


@pytest.fixture
def wire() -> Iterator[Wire]:  # noqa: C901 - explicit wire failure fixture
    state = Wire()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: str) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            state.requests.append(self.path)
            self.send_response(200 if state.mode == "anonymous-open" else 401)
            self.end_headers()

        def do_OPTIONS(self) -> None:
            state.requests.append(self.path)
            allowed = self.headers.get("Origin") == state.url
            self.send_response(204 if allowed else 403)
            if allowed or state.mode == "cors-open":
                self.send_header("access-control-allow-origin", self.headers["Origin"])
            self.end_headers()

        def do_POST(self) -> None:
            state.requests.append(self.path)
            request = json.loads(self.rfile.read(int(self.headers["content-length"])))
            if state.stop.wait(state.header_delay):
                return
            if state.mode == "disconnect":
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if state.mode == "redirect":
                self.send_response(307)
                self.send_header("Location", state.url + "/redirect-target")
                self.end_headers()
                return
            self.send_response(503 if state.mode == "failure" else 200)
            if state.mode != "missing-id":
                self.send_header("x-request-id", state.request_id)
            self.send_header(
                "Content-Type",
                "text/event-stream" if request.get("stream") else "application/json",
            )
            self.end_headers()
            chunk = {
                "id": "fixture-completion",
                "model": "gemini-default",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": "response-private-sentinel",
                            "tool_calls": [{"id": "fixture"}],
                        },
                        "delta": {"content": "response-private-sentinel"},
                    }
                ],
            }
            if state.mode == "wrong-model":
                chunk["model"] = "wrong-model"
            if request.get("stream"):
                body = "data: " + json.dumps(chunk) + "\n\n"
                if state.mode != "incomplete":
                    body += "data: [DONE]\n\n"
            else:
                body = json.dumps(chunk)
            self.wfile.write(body.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = False
        state.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield state
        finally:
            state.stop.set()
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_completion_survives_cold_start_before_response_headers(
    wire: Wire, record_property: Callable[[str, str | float | int], None]
) -> None:
    # Given: the gateway can spend 30 seconds starting a VM before upstream work.
    wire.header_delay = 31
    call = GatewayCall(wire.url, "key-private-sentinel", uuid4())
    started = monotonic()
    # When: the real socket receives no response headers during cold startup.
    try:
        metadata = call(smoke_plan()[0].request)
    finally:
        record_property("elapsed_seconds", monotonic() - started)
        record_property("header_delay_seconds", wire.header_delay)
        record_property("http_dispatches", len(wire.requests))
        record_property("loopback_url", wire.url)
    # Then: one completed response with the server's identity, without a resend.
    assert str(metadata.request_id) == wire.request_id
    assert monotonic() - started >= wire.header_delay
    assert wire.requests == ["/v1/chat/completions"]


@pytest.mark.parametrize("index", [0, 1, 2])
def test_reserved_http_success_has_matching_identity(
    wire: Wire, tmp_path: Path, index: int
) -> None:
    # Given: real guard and a real localhost HTTP server, never a provider.
    journal = tmp_path / "journal"
    initialize(journal)
    step = smoke_plan()[index]
    call_id = uuid4()
    # When
    metadata = reserve_and_call(
        journal,
        model_config(tmp_path / "seed"),
        call_id,
        step.scenario,
        step.request,
        GatewayCall(wire.url, "key-private-sentinel", call_id),
        authorized=True,
    )
    # Then
    assert str(metadata.request_id) == wire.request_id
    assert wire.requests == ["/v1/chat/completions"]
    assert inspect(journal).total == 568536
    assert metadata.tool_call is (index != 1)
    assert "private-sentinel" not in repr(metadata) + repr(inspect(journal))


@pytest.mark.parametrize("mode", ["ok", "anonymous-open", "cors-open", "vm-increase"])
def test_deployment_denials_use_real_http_and_inventory(
    wire: Wire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Given: real HTTP probes and read-only AWS inventory fixtures.
    wire.mode = mode
    manifest = Manifest(
        created_at=datetime.now(UTC),
        account="111122223333",
        region="ap-northeast-1",
        base_version="1",
        sources={},
        artifacts={},
        assembly=str(tmp_path),
        web_dist=str(tmp_path),
        microvm_zip="/fixture",
        microvm_sha256="a" * 64,
        image_id="sha256:" + "a" * 64,
        image_tag="fixture",
        preflight="/fixture",
        diff_review="/fixture",
    )
    receipt = Receipt(
        imageUri="111122223333.dkr.ecr.ap-northeast-1.amazonaws.com/fixture@sha256:"
        + "a" * 64,
        compute={
            "GatewayUrl": wire.url,
            "AdminApiUrl": wire.url,
            "MicrovmImageArn": "fixture",
        },
        web={"UiUrl": wire.url},
        invalidation={},
        sourceHashes={},
    )
    deployment = Deployment(
        receipt=receipt, manifest=manifest, identity={}, data={"PoolTableName": "pool"}
    )
    inventories: list[str] = []

    def aws(target: Target, *args: str) -> dict[str, JsonValue]:
        if args[1] == "scan":
            return {"Items": []}
        inventories.append(args[1])
        return {
            "items": [{"microvmId": "unexpected"}]
            if mode == "vm-increase" and len(inventories) == 2
            else []
        }

    monkeypatch.setattr(cloud_deployment, "aws", aws)
    # When / Then
    if mode == "ok":
        cloud_deployment.denials(deployment)
        assert len(wire.requests) == 4
        assert len(inventories) == 2
    else:
        with pytest.raises(GuardError):
            cloud_deployment.denials(deployment)


@pytest.mark.parametrize(
    ("mode", "index"),
    [
        ("redirect", 0),
        ("disconnect", 0),
        ("missing-id", 0),
        ("failure", 0),
        ("wrong-model", 0),
        ("incomplete", 1),
    ],
)
def test_wire_failure_keeps_one_reservation_without_retry(
    wire: Wire, tmp_path: Path, mode: str, index: int
) -> None:
    # Given
    wire.mode = mode
    journal = tmp_path / "journal"
    initialize(journal)
    step = smoke_plan()[index]
    call_id = uuid4()
    # When
    with pytest.raises((GuardError, httpx.HTTPError, ValidationError)):
        reserve_and_call(
            journal,
            model_config(tmp_path / "seed"),
            call_id,
            step.scenario,
            step.request,
            GatewayCall(wire.url, "key-private-sentinel", call_id),
            authorized=True,
        )
    # Then: even a disconnect/redirect cannot refund or duplicate the dispatch.
    assert wire.requests == ["/v1/chat/completions"]
    assert len(inspect(journal).records) == 1
    assert inspect(journal).total == 568536
