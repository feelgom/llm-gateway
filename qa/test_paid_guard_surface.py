# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = []
# ///
# How to run (from repository root):
# uv run --project backend --frozen python qa/test_paid_guard_surface.py EVIDENCE_DIR
"""Harmless localhost HTTP proves authorization and durable pre-dispatch ordering."""
# ruff: noqa: S101, PLR2004 - this executable test asserts observable fixture values

from __future__ import annotations

import json
import os
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import TYPE_CHECKING, override
from uuid import uuid4

import httpx
import pytest

if TYPE_CHECKING:
    from llm_gateway.catalog_request import ChatRequest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))
from tests.model_receipt import model_config

from qa.paid_guard import GuardError, initialize, inspect, reserve_and_call  # noqa: E402
from qa.run_cloud import smoke_plan  # noqa: E402


def main(evidence: Path) -> None:
    """Use the actual OS fsync, journal, TCP listener and HTTP client once."""
    evidence.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="paid-http-") as temporary:
        config = model_config(Path(temporary) / "seed")
        journal = Path(temporary) / "journal"
        initialize(journal)
        syncs: list[int] = []
        received: list[int] = []
        real_fsync = os.fsync

        def sync(fd: int) -> None:
            real_fsync(fd)
            syncs.append(os.fstat(fd).st_ino)

        class Handler(BaseHTTPRequestHandler):
            """Capture only the pre-dispatch durable reservation, never request text."""

            def do_POST(self) -> None:
                if len(syncs) != 3 or inspect(journal).total != 568_536:
                    self.send_error(409)
                    return
                received.append(inspect(journal).total)
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: str) -> None:
                """Suppress raw HTTP logging at the fixture boundary."""

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            port = server.server_port
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with httpx.Client(timeout=5, trust_env=False) as client:

                    def invoke(request: ChatRequest) -> int:
                        assert request.max_completion_tokens == 512
                        response = client.post(f"http://127.0.0.1:{port}/counter")
                        _ = response.raise_for_status()
                        return response.status_code

                    with pytest.MonkeyPatch.context() as patch:
                        patch.setattr(os, "fsync", sync)
                        with pytest.raises(GuardError, match="not_authorized"):
                            _ = reserve_and_call(
                                journal,
                                config,
                                uuid4(),
                                "owner-stream",
                                smoke_plan()[3].request,
                                invoke,
                                authorized=False,
                            )
                        denied_counter = len(received)
                        assert denied_counter == 0
                        status = reserve_and_call(
                            journal,
                            config,
                            uuid4(),
                            "owner-stream",
                            smoke_plan()[3].request,
                            invoke,
                            authorized=True,
                        )
                    assert status == 204
                    assert len(received) == 1
                    assert syncs == [
                        (journal / "reservations.jsonl").stat().st_ino,
                        (journal / "head.json").stat().st_ino,
                        journal.stat().st_ino,
                    ]
                    for name in ("reservations.jsonl", "head.json"):
                        _ = (evidence / name).write_bytes((journal / name).read_bytes())
            finally:
                server.shutdown()
                thread.join(timeout=5)
                assert not thread.is_alive()
        with socket.socket() as probe:
            probe.settimeout(1)
            closed = probe.connect_ex(("127.0.0.1", port)) != 0
        assert closed
    result = {
        "fixture": "harmless_loopback_http",
        "pid": os.getpid(),
        "port": port,
        "provider_calls": 0,
        "unauthorized_http_counter": denied_counter,
        "authorized_http_counter": len(received),
        "fsync_before_http": ["reservations.jsonl", "head.json", "journal_directory"],
        "reserved_microdollars": received[0],
        "status_code": status,
        "cleanup": {
            "thread_stopped": True,
            "port_closed": closed,
            "temporary_directory_removed": not Path(temporary).exists(),
        },
    }
    _ = (evidence / "manual-http.json").write_text(json.dumps(result, indent=2) + "\n")
    _ = sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
