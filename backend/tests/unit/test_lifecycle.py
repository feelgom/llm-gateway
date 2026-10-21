import json
from collections.abc import Iterator

import boto3.session
import pytest
from botocore.stub import ANY, Stubber
from fastapi.testclient import TestClient
from pydantic import ValidationError

from llm_gateway import lifecycle as lifecycle_module
from llm_gateway.lifecycle import Lifecycle, RunPayload
from llm_gateway.serve import HOOK_PREFIX, applications


@pytest.fixture
def pool_stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[Stubber]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "synthetic")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    database = boto3.session.Session(region_name="ap-northeast-1").resource("dynamodb")
    monkeypatch.setattr(lifecycle_module, "runtime_database", lambda session: database)
    with Stubber(database.meta.client) as stub:
        yield stub
    database.meta.client.close()


@pytest.fixture
def run_payload() -> str:
    return json.dumps(
        {
            "slot": 0,
            "generation": "generation-a",
            "config": {
                "poolTable": "Pool",
                "controlTable": "Control",
                "ledgerTable": "Ledger",
                "region": "ap-northeast-1",
            },
        }
    )


@pytest.mark.parametrize(
    "microvm_id",
    ["microvm-6e357c54-2dde-362c-b549-5a97ef55e0eb", "mvm-fixture", "a", "a" * 256],
)
def test_run_registers_sdk_identifier(
    pool_stub: Stubber, run_payload: str, microvm_id: str
) -> None:
    # Given: the AWS registration boundary accepts the supplied runtime identity.
    pool_stub.add_response(
        "update_item",
        {},
        {
            "TableName": "Pool",
            "Key": {"pk": "SLOT#0", "sk": "META"},
            "UpdateExpression": ANY,
            "ConditionExpression": ANY,
            "ExpressionAttributeNames": ANY,
            "ExpressionAttributeValues": {
                ":generation": "generation-a",
                ":vm": microvm_id,
                ":ready": "ready",
                ":provisioning": "provisioning",
                ":instance": ANY,
                ":now": ANY,
            },
        },
    )
    lifecycle = Lifecycle()
    api, hooks = applications(lifecycle)
    with TestClient(hooks) as client, TestClient(api) as public:
        # When: AWS delivers its run envelope through the real ASGI hook.
        response = client.post(
            HOOK_PREFIX + "/run",
            json={"microvmId": microvm_id, "runHookPayload": run_payload},
        )
        try:
            # Then: only the registered runtime becomes ready.
            assert response.status_code == 200, response.text
            assert public.get("/health/ready").status_code == 200
            assert lifecycle.microvm_id == microvm_id
            assert lifecycle.clients is not None
            pool_stub.assert_no_pending_responses()
        finally:
            assert client.post(HOOK_PREFIX + "/terminate").status_code == 200


@pytest.mark.parametrize("microvm_id", ["", "a" * 257, 123, None])
def test_invalid_identifier_keeps_runtime_unavailable(
    pool_stub: Stubber, run_payload: str, microvm_id: str | int | None
) -> None:
    # Given: an invalid identifier and no permitted AWS registration operation.
    lifecycle = Lifecycle()
    api, hooks = applications(lifecycle)
    with TestClient(hooks) as client, TestClient(api) as public:
        # When: malformed identity reaches the platform hook.
        response = client.post(
            HOOK_PREFIX + "/run",
            json={"microvmId": microvm_id, "runHookPayload": run_payload},
        )
        # Then: it fails closed without clients or readiness.
        assert response.status_code == 503
        assert public.get("/health/ready").status_code == 503
        assert lifecycle.clients is None
        assert lifecycle.microvm_id is None
        pool_stub.assert_no_pending_responses()


def test_native_identifier_requires_generation_registration(
    pool_stub: Stubber, run_payload: str
) -> None:
    # Given: the native ID is valid but the slot generation has been replaced.
    pool_stub.add_client_error("update_item", "ConditionalCheckFailedException")
    lifecycle = Lifecycle()
    api, hooks = applications(lifecycle)
    with TestClient(hooks) as client, TestClient(api) as public:
        # When: the stale runtime tries to activate through its run hook.
        response = client.post(
            HOOK_PREFIX + "/run",
            json={
                "microvmId": "microvm-6e357c54-2dde-362c-b549-5a97ef55e0eb",
                "runHookPayload": run_payload,
            },
        )
        # Then: accepting its identifier cannot bypass durable registration.
        assert response.status_code == 503
        assert public.get("/health/ready").status_code == 503
        assert lifecycle.clients is None
        pool_stub.assert_no_pending_responses()


def test_build_hooks_do_not_enable_runtime() -> None:
    # Given: an uninitialized snapshot with no AWS credentials or clients.
    lifecycle = Lifecycle()
    api, hooks = applications(lifecycle)
    # When: the platform builds and validates the snapshot.
    with TestClient(hooks) as client:
        statuses = [
            client.post("/aws/lambda-microvms/runtime/v1/" + hook).status_code
            for hook in ("ready", "validate")
        ]
    # Then: build succeeds without accepting runtime traffic.
    assert statuses == [200, 200]
    assert lifecycle.clients is None
    with TestClient(api) as client:
        assert client.get("/health/ready").status_code == 503


@pytest.mark.parametrize(
    "changes",
    [{"slot": 3}, {"generation": ""}, {"secret": "forbidden"}, {"slot": True}],
)
def test_invalid_payload_is_rejected(changes: dict[str, str | int]) -> None:
    # Given: the router's ordinary non-secret configuration.
    payload = {
        "slot": 0,
        "generation": "generation-a",
        "config": {
            "poolTable": "Pool",
            "controlTable": "Control",
            "ledgerTable": "Ledger",
            "region": "ap-northeast-1",
        },
    }
    # When / Then: malformed and extra values cannot enter the runtime.
    with pytest.raises(ValidationError):
        RunPayload.model_validate_json(json.dumps(payload | changes))


def test_resume_before_run_remains_unavailable() -> None:
    # Given: a fresh image, not a previously suspended runtime.
    lifecycle = Lifecycle()
    _, hooks = applications(lifecycle)
    # When: a resume arrives out of order.
    with TestClient(hooks) as client:
        response = client.post("/aws/lambda-microvms/runtime/v1/resume")
    # Then: it cannot become ready without a generation registration.
    assert response.status_code == 503
    assert not lifecycle.ready
