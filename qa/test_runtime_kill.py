import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import httpx
from llm_gateway import reconcile
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.ledger import Ledger
from llm_gateway.lifecycle import Lifecycle, RunRequest
from llm_gateway.provider_usage import UsageTransport
from llm_gateway.serve import applications
from tests.integration import (
    dsql_fixture,
    gateway_fixture,
    pipeline_fixture,
    test_gateway_concurrency,
    test_providers,
)
from tests.integration.gateway_fixture import FixtureSecrets, ReadyServer
from tests.integration.pipeline_fixture import Pipeline

database_endpoint = gateway_fixture.database_endpoint
database_url = dsql_fixture.database_url
connection = dsql_fixture.connection
pipeline = pipeline_fixture.pipeline
gate = test_gateway_concurrency.gate
wire = test_providers.wire


async def child() -> None:
    config = json.loads(sys.stdin.readline())
    lifecycle = Lifecycle()
    await lifecycle.activate(RunRequest.model_validate(config["run"]))
    lifecycle.clients = replace(lifecycle.clients, secrets=FixtureSecrets())
    original = UsageTransport.handle_async_request

    async def local(self, request):
        origin = httpx.URL(config["provider"])
        request.url = request.url.copy_with(
            scheme=origin.scheme, host=origin.host, port=origin.port
        )
        return await original(self, request)

    UsageTransport.handle_async_request = local
    if config.get("before_dispatch"):
        original_transition = Ledger.transition

        def before_dispatch(self, attempt_id, change, now, **kwargs):
            if change.status == "dispatched":
                Path(config["before_dispatch"]).write_text(attempt_id)
                Event().wait(60)
                raise TimeoutError("parent did not kill reserved runtime")
            return original_transition(self, attempt_id, change, now, **kwargs)

        Ledger.transition = before_dispatch
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = ReadyServer(applications(lifecycle)[0])
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.ready.is_set():
        await asyncio.sleep(0.01)
    Path(config["ready"]).write_text(
        json.dumps(
            {"pid": os.getpid(), "url": f"http://127.0.0.1:{sock.getsockname()[1]}"}
        )
    )
    await task


def test_sigkill_after_dispatched(pipeline: Pipeline, wire, gate, tmp_path) -> None:
    run_kill(pipeline, wire, gate, tmp_path, before_dispatch=False)


def test_sigkill_after_reserved(pipeline: Pipeline, wire, gate, tmp_path) -> None:
    run_kill(pipeline, wire, gate, tmp_path, before_dispatch=True)


def run_kill(
    pipeline: Pipeline, wire, gate, tmp_path, *, before_dispatch: bool
) -> None:
    fixture, ledger, *_ = pipeline
    ready = tmp_path / "ready.json"
    config = {
        "provider": wire.base_url,
        "ready": str(ready),
        "run": {
            "microvmId": "mvm-fixture",
            "runHookPayload": json.dumps(
                {
                    "slot": 0,
                    "generation": fixture.generation,
                    "config": {
                        "poolTable": fixture.pool.name,
                        "controlTable": fixture.control.name,
                        "ledgerTable": fixture.ledger.name,
                        "region": "ap-northeast-1",
                    },
                }
            ),
        },
    }
    dispatch_ready = tmp_path / "dispatch-ready"
    if before_dispatch:
        config["before_dispatch"] = str(dispatch_ready)
    with (tmp_path / "child.log").open("w") as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--child"],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            text=True,
        )
        try:
            process.stdin.write(json.dumps(config) + "\n")
            process.stdin.close()
            deadline = time.monotonic() + 20
            while not ready.exists():
                assert process.poll() is None, (tmp_path / "child.log").read_text()
                assert time.monotonic() < deadline
                time.sleep(0.02)
            runtime = json.loads(ready.read_text())
            assert runtime["pid"] == process.pid != os.getpid()
            http_status = None
            if before_dispatch:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(
                        httpx.post,
                        runtime["url"] + "/v1/chat/completions",
                        headers=fixture.headers(),
                        timeout=30,
                        json={
                            "model": "fixture",
                            "messages": [{"role": "user", "content": "hello"}],
                        },
                    )
                    try:
                        deadline = time.monotonic() + 20
                        while not dispatch_ready.exists():
                            assert process.poll() is None and not future.done()
                            assert time.monotonic() < deadline
                            time.sleep(0.02)
                        before = UsageEvent.model_validate(fixture.attempt())
                        assert before.status == "reserved" and before.revision == 1
                        assert dispatch_ready.read_text() == before.attempt_id
                    finally:
                        process.kill()
                        assert process.wait(timeout=10) == -signal.SIGKILL
                    try:
                        future.result(timeout=5)
                    except httpx.RemoteProtocolError:
                        pass
                    else:
                        raise AssertionError(
                            "killed runtime returned a successful HTTP response"
                        )
            else:
                with (
                    httpx.Client(timeout=15) as client,
                    client.stream(
                        "POST",
                        runtime["url"] + "/v1/chat/completions",
                        headers=fixture.headers(),
                        json={
                            "model": "fixture",
                            "messages": [{"role": "user", "content": "hello"}],
                            "stream": True,
                        },
                    ) as response,
                ):
                    assert response.status_code == 200
                    http_status = response.status_code
                    assert next(
                        line
                        for line in response.iter_lines()
                        if line.startswith("data: ")
                    )
                    before = UsageEvent.model_validate(fixture.attempt())
                    assert before.status == "dispatched" and not gate.is_set()
                    process.kill()
                    assert process.wait(timeout=10) == -signal.SIGKILL
            assert UsageEvent.model_validate(fixture.attempt()) == before
            now = datetime.now(UTC) + timedelta(seconds=961)
            reconcile.recover_attempt(ledger, before, now)
            after = UsageEvent.model_validate(fixture.attempt())
            reconcile.recover_attempt(ledger, after, now)
            assert after.status == ("released" if before_dispatch else "unknown")
            assert after.known_cost == (0 if before_dispatch else None)
            assert after.reserved_cost == before.reserved_cost > 0
            assert UsageEvent.model_validate(fixture.attempt()) == after
            balances = [
                row
                for row in fixture.ledger.scan(ConsistentRead=True)["Items"]
                if row["sk"].startswith("BUDGET#")
            ]
            assert balances and all(
                row["used"] == 0
                and row["reserved"] == (0 if before_dispatch else before.reserved_cost)
                for row in balances
            )
            assert len(wire.records) == (0 if before_dispatch else 1)
            with socket.socket() as probe:
                assert (
                    probe.connect_ex(("127.0.0.1", httpx.URL(runtime["url"]).port)) != 0
                )
            if directory := os.environ.get("LOCAL_CHAIN_EVIDENCE"):
                filename = (
                    "sigkill-reserved.json" if before_dispatch else "sigkill.json"
                )
                (Path(directory) / filename).write_text(
                    json.dumps(
                        {
                            "parentPid": os.getpid(),
                            "runtime": runtime,
                            "returncode": process.returncode,
                            "httpStatus": http_status,
                            "boundary": "reserved-before-dispatch"
                            if before_dispatch
                            else "dispatched-before-DONE",
                            "recoveryIdempotent": True,
                            "before": before.model_dump(mode="json"),
                            "after": after.model_dump(mode="json"),
                            "balances": balances,
                            "providerCalls": len(wire.records),
                            "runtimePortClosed": True,
                        },
                        default=str,
                        indent=2,
                    )
                )
        finally:
            gate.set()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


if __name__ == "__main__":
    asyncio.run(child())
