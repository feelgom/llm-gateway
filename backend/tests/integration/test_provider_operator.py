import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import boto3
import pytest
from botocore.stub import Stubber
from qa.provider_api_stub import ProviderAPIStub

from llm_gateway.catalog_request import Message
from llm_gateway.provider_credentials import SecretsClient, secrets_provider_call
from tests.integration.test_providers import MODELS, prepared
from tests.integration.test_providers import wire as wire  # noqa: PLC0414 -- pytest fixture export
from tests.unit.test_reservation_bound import verified_model

ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = """
import runpy, sys, httpx
from llm_gateway.provider_usage import UsageTransport
original = UsageTransport.handle_async_request
origin = httpx.URL(sys.argv.pop(1))
async def local(self, request):
    request.url = request.url.copy_with(
        scheme=origin.scheme, host=origin.host, port=origin.port)
    return await original(self, request)
UsageTransport.handle_async_request = local
runpy.run_path('scripts/provider_smoke.py', run_name='__main__')
"""


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tools", [False, True])
def test_operator_cli_calls_native_api(
    tmp_path: Path, provider: str, *, stream: bool, tools: bool
) -> None:
    model = verified_model(provider, MODELS[provider])
    now = datetime.now(UTC)
    model = model.model_copy(update={"price_date": now.date()})
    assert model.verification is not None
    model = model.model_copy(
        update={
            "verification": model.verification.model_copy(
                update={
                    "fingerprint": model.fingerprint(),
                    "verified_at": now - timedelta(minutes=1),
                    "valid_until": now + timedelta(hours=1),
                }
            )
        }
    )
    catalog = tmp_path / "catalog.json"
    catalog.write_text(model.model_dump_json(by_alias=True))
    request = tmp_path / "request.json"
    request.write_text(
        prepared(provider, stream=stream, tools=tools)
        .request.model_copy(
            update={
                "model": "fixture",
                "max_completion_tokens": 20,
                "messages": [Message(role="user", content="cli-prompt-canary")],
            }
        )
        .model_dump_json()
    )
    with ProviderAPIStub() as stub:
        result = subprocess.run(  # noqa: S603 -- fixed interpreter and test-owned inputs
            [
                sys.executable,
                "-c",
                LAUNCHER,
                stub.base_url,
                "--catalog",
                str(catalog),
                "--request",
                str(request),
                "--credential-env",
                "PROVIDER_TEST_KEY",
            ],
            cwd=ROOT,
            env=os.environ
            | {
                "PROVIDER_TEST_KEY": "cli-key-canary",
                "PYTHONPATH": str(ROOT / "backend/src"),
            },
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert '"native_usage"' in result.stdout
        assert ("weather" if tools else "fixture") in result.stdout
        assert len(stub.requests) == 1
        assert "cli-key-canary" not in result.stdout + result.stderr
        assert "cli-prompt-canary" not in result.stdout + result.stderr
        (tmp_path / "cli-result.json").write_text(
            json.dumps(
                {
                    "provider": provider,
                    "stream": stream,
                    "tools": tools,
                    "returncode": result.returncode,
                    "request_count": len(stub.requests),
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                }
            )
        )
    catalog.unlink()
    request.unlink()


@pytest.mark.parametrize("provider", MODELS)
def test_secrets_manager_refreshes_per_call(
    wire: ProviderAPIStub, provider: str
) -> None:
    call = prepared(provider)
    with (
        closing(
            boto3.Session().client(
                "secretsmanager",
                region_name="ap-northeast-1",
                aws_access_key_id="fixture",
                aws_secret_access_key="fixture",  # noqa: S106 -- botocore Stubber only
            )
        ) as client,
        Stubber(client) as stub,
    ):
        for key in ("first-key", "rotated-key"):
            stub.add_response(
                "get_secret_value",
                {"SecretString": key},
                {"SecretId": call.credential_reference},
            )
        assert isinstance(client, SecretsClient)

        async def scenario() -> None:
            for _ in range(2):
                async with secrets_provider_call(call, client) as result:
                    async for _ in result.chunks:
                        pass

        anyio.run(scenario)
        stub.assert_no_pending_responses()
    assert len(wire.requests) == 2
    captured = [json.dumps(item.headers) + item.path for item in wire.requests]
    assert "first-key" in captured[0]
    assert "rotated-key" in captured[1]
