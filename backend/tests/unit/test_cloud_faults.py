import copy
import json
from collections.abc import Iterator
from pathlib import Path

import anyio
import anyio.lowlevel
import httpx
import pytest
from botocore.exceptions import ClientError
from qa.cloud_faults import (
    CAPACITY,
    FAULTS,
    budget_transaction,
    check_abort,
    check_revoke,
    http_probe,
    render,
)
from scripts.preflight import Target

from tests.unit.test_cloud_capacity_mcp import load_phases
from tests.unit.test_cloud_cleanup import FakeAWS, owned_manifest


def invoke(  # noqa: C901 - stateful synthetic AWS adapter
    phase: str = "ddb100",
    *,
    wrong_token: bool = False,
    release: bool = True,
    lifecycle: bool = True,
    injected: Exception | None = None,
) -> tuple[dict, list[str]]:
    manifest = owned_manifest()
    fake = FakeAWS(manifest)
    if wrong_token:
        fake.token = "foreign"  # noqa: S105 - synthetic creation token
    calls, storage = [], {}
    operations = {
        "GetCallerIdentity": ("sts", "get-caller-identity"),
        "DescribeStacks": ("cloudformation", "describe-stacks"),
        "GetTemplate": ("cloudformation", "get-template"),
        "ListStackResources": ("cloudformation", "list-stack-resources"),
        "DescribeStackEvents": ("cloudformation", "describe-stack-events"),
        "ListMicrovms": ("lambda-microvms", "list-microvms"),
        "GetMicrovm": ("lambda-microvms", "get-microvm"),
    }

    async def call_boto3(**kwargs: object) -> dict:  # noqa: C901 - synthetic dispatcher
        operation, params = kwargs["operation_name"], kwargs["params"]
        calls.append(operation)
        if operation == "Scan":
            return {"Items": []}
        if operation == "FilterLogEvents":
            return {"events": [{"message": "qa-fault-prompt-canary-secret"}]}
        if operation == "GetItem":
            return (
                {"Item": storage[params["Key"]["pk"]["S"]]}
                if params["Key"]["pk"]["S"] in storage
                else {}
            )
        if operation == "TransactWriteItems":
            await anyio.lowlevel.checkpoint()
            if injected:
                raise injected
            first, second = params["TransactItems"]
            pk = first["Put"]["Item"]["pk"]["S"]
            if pk in storage:
                raise ClientError(
                    {
                        "Error": {"Code": "TransactionCanceledException"},
                        "CancellationReasons": [
                            {"Code": "ConditionalCheckFailed"},
                            {"Code": "None"},
                        ],
                    },
                    operation,
                )
            storage[pk] = first["Put"]["Item"]
            storage["winner"] = second["Put"]["Item"]
            return {}
        if operation == "Query":
            return {"Items": [storage["winner"]] if "winner" in storage else []}
        args = list(operations[operation])
        if "NextToken" in params:
            args.extend(("--next-token", params["NextToken"]))
        if "nextToken" in params:
            args.extend(("--next-token", params["nextToken"]))
        if "StackName" in params:
            args.extend(("--stack-name", params["StackName"]))
        if "microvmIdentifier" in params:
            args.extend(("--microvm-identifier", params["microvmIdentifier"]))
        return fake(Target(), *args)

    namespace = load_phases(CAPACITY / "mcp_phases.py", call_boto3)
    exec(  # noqa: S102 - execute the exact local MCP source under a fake API
        compile(
            (CAPACITY / "candidate-h2/mcp_faults.py").read_text(),
            str(CAPACITY / "candidate-h2/mcp_faults.py"),
            "exec",
        ),
        namespace,
    )
    request = {
        "phase": phase,
        "manifest": manifest.model_dump(mode="json"),
        "rootApproved": release,
        "lifecycleComplete": lifecycle,
        "budget_transaction": budget_transaction(manifest.run + "-ledger"),
        "logs": True,
        "start_ms": 1000,
        "end_ms": 2000,
    }
    return anyio.run(namespace["faults"], request), calls


def test_production_budget_100_same_revision_transactions() -> None:
    result, calls = invoke()
    assert result["passed"] is True
    assert (result["committed"], result["conflict"], result["winner_rows"]) == (
        1,
        99,
        1,
    )
    assert calls.count("TransactWriteItems") == 100
    assert result["final_reserved"] == {"N": "1"}
    assert result["final_available"] == {"N": "0"}
    assert result["gateway_requests"] == 0


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"wrong_token": True}, "original_creation_token"),
        ({"release": False}, "execution_not_released"),
        ({"lifecycle": False}, "lifecycle_not_complete"),
    ],
)
def test_guards(kwargs: dict, code: str) -> None:
    with pytest.raises(ValueError, match=code):
        invoke(**kwargs)


def test_transport_errors_are_not_budget_conflicts() -> None:
    result, _ = invoke(injected=RuntimeError("not a transaction conflict"))
    assert result["passed"] is False
    assert result["unclassified_errors"] == 100


def test_canary_scan_does_not_return_raw_text() -> None:
    result, _ = invoke("observe")
    assert result["privacy_zero"] is False
    assert (
        result["privacy"]["cloudwatch"]["canary_hits"]["qa-fault-prompt-canary-"] == 1
    )
    assert "canary-secret" not in json.dumps(result)


def abort_fixture(status: str = "unknown") -> tuple[dict, dict, dict]:
    event = {
        "attemptId": "attempt",
        "requestId": "request",
        "status": status,
        "reservedCost": 100,
        "knownCost": None if status == "unknown" else 10,
        "confidence": "unknown" if status == "unknown" else "confirmed",
        "tokens": {"input": 7, "output": 3, "cacheRead": 0, "reasoning": 0},
        "billingMonth": "2026-10",
    }
    before = {"providers": {"old": 1}, "attempts": [], "budgets": {}}
    after = {
        "providers": {"old": 1, "new": 1},
        "attempts": [event],
        "budgets": {
            "ORG#fixture|BUDGET#" + scope + "#2026-10": {
                "used": 0 if status == "unknown" else 10,
                "reserved": 100 if status == "unknown" else 0,
            }
            for scope in (
                "organization#fixture",
                "team#team",
                "key#key",
                "account#user",
            )
        },
    }
    return (
        before,
        after,
        {"closed_after_content": True, "status": 200, "request_id": "request"},
    )


@pytest.mark.parametrize("status", ["unknown", "settled"])
def test_abort_requires_exact_financial_outcome(status: str) -> None:
    assert check_abort(*abort_fixture(status))["passed"] is True


@pytest.mark.parametrize(
    "fault",
    [
        "released",
        "reserved",
        "dispatched",
        "refund",
        "retry",
        "wrong-charge",
        "wrong-tokens",
    ],
)
def test_abort_rejects_unsafe_or_unfinished_results(fault: str) -> None:
    before, after, http = abort_fixture(
        "settled" if fault in {"wrong-charge", "wrong-tokens"} else "unknown"
    )
    if fault in {"released", "reserved", "dispatched"}:
        after["attempts"][0]["status"] = fault
    elif fault == "refund":
        next(iter(after["budgets"].values()))["reserved"] = 0
    elif fault == "retry":
        after["providers"]["new"] = 2
    elif fault == "wrong-charge":
        after["attempts"][0]["knownCost"] = 0
    else:
        after["attempts"][0]["tokens"]["input"] = 8
    with pytest.raises(ValueError, match=r"abort_|provider_|settled_"):
        check_abort(before, after, http)


def test_revoke_requires_denial_and_no_provider_or_ledger_changes() -> None:
    before, _, _ = abort_fixture()
    after = copy.deepcopy(before)
    assert check_revoke(before, after, {"status": 403})["passed"] is True
    after["providers"]["new"] = 1
    with pytest.raises(ValueError, match="revocation_"):
        check_revoke(before, after, {"status": 403})


def test_render_is_local_only_and_contains_owned_production_condition() -> None:
    candidate = json.loads((CAPACITY / "candidate-h1/candidate.json").read_text())
    manifest = owned_manifest().model_copy(
        update={"template_sha256": candidate["template_sha256"]}
    )
    code = render(
        {
            "phase": "ddb100",
            "manifest": manifest.model_dump(mode="json"),
            "rootApproved": False,
            "lifecycleComplete": False,
        }
    )
    assert "'attribute_not_exists(pk)'" in code
    assert manifest.run + "-ledger" in code
    compile(code, "<mcp>", "exec", flags=__import__("ast").PyCF_ALLOW_TOP_LEVEL_AWAIT)


def test_http_abort_closes_after_first_content_without_second_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:

    sent, closed = [], []

    class Stream(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            yield (
                b'data: {"choices":[{"delta":{"content":"qa-response-canary-0"}}]}\n\n'
            )
            msg = "abort consumed beyond first content"
            raise AssertionError(msg)

        def close(self) -> None:
            closed.append(True)

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-request-id": "12345678-1234-4234-8234-123456789abc",
            },
            stream=Stream(),
        )

    monkeypatch.setattr(
        httpx, "HTTPTransport", lambda **kwargs: httpx.MockTransport(handle)
    )
    manifest = owned_manifest()
    key = tmp_path / "key"
    key.write_text("sk-gw-synthetic-test-only")
    key.chmod(0o600)
    url = "https://synthetic.lambda-url.ap-northeast-1.on.aws/"
    request = {
        "phase": "abort",
        "manifest": manifest.model_dump(mode="json"),
        "rootApproved": True,
        "lifecycleComplete": True,
        "call_id": "aaaaaaaa-1234-4234-8234-123456789abc",
        "key_file": str(key),
        "url": url,
        "readiness": {
            "url": {
                "FunctionUrl": url,
                "FunctionArn": (
                    f"arn:aws:lambda:{manifest.region}:{manifest.account}:"
                    f"function:{manifest.run}"
                ),
            }
        },
    }
    result = http_probe(request)
    assert result["closed_after_content"] is True
    assert len(sent) == len(closed) == 1
    assert key.read_text() not in json.dumps(result)


def test_bounded_scan_refuses_truncated_inventory() -> None:
    calls = []

    async def call_boto3(**kwargs: object) -> dict:
        calls.append(kwargs)
        return {"Items": [], "LastEvaluatedKey": {"pk": {"S": "more"}}}

    namespace = {"call_boto3": call_boto3, "REGION": "ap-northeast-1", "json": json}
    exec(compile((FAULTS / "mcp_faults.py").read_text(), "<faults>", "exec"), namespace)  # noqa: S102 - local source under fake API
    with pytest.raises(ValueError, match="fault_scan_page_limit"):
        anyio.run(namespace["bounded_rows"], "synthetic")
    assert len(calls) == 8
