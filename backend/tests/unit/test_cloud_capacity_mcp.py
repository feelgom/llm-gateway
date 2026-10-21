import runpy
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import pytest
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa.cloud_capacity_render import bind_target  # noqa: E402
from scripts import cleanup  # noqa: E402
from scripts.preflight import Target  # noqa: E402

from tests.unit.test_cloud_cleanup import FakeAWS, owned_manifest  # noqa: E402

PHASES = (
    ROOT
    / ".omo/evidence/serverless-llm-gateway/resume-20261020"
    / "cloud-capacity-preparation/mcp_phases.py"
)


def load_phases(
    path: Path, call_boto3: Callable[..., Awaitable[dict[str, JsonValue]]]
) -> dict[str, object]:
    with TemporaryDirectory(prefix="gateway-test-phases-") as directory:
        configured = Path(directory) / "phases.py"
        configured.write_text(bind_target(path.read_text()))
        return runpy.run_path(str(configured), init_globals={"call_boto3": call_boto3})


@pytest.mark.parametrize(
    "mode",
    [
        "plan",
        "wrong-token",
        "foreign-vm",
        "unapproved",
        "terminate",
        "delete",
        "readback",
    ],
)
def test_mcp_phase_uses_exact_creation_and_cleanup_contract(mode: str) -> None:
    manifest = owned_manifest()
    fake = FakeAWS(manifest)
    if mode == "wrong-token":
        fake.token = "wrong-original-" + "create-token"
    if mode == "foreign-vm":
        fake.extra_vm = True
    if mode in {"delete", "readback"}:
        fake.states = dict.fromkeys(fake.states, "TERMINATED")
    if mode == "readback":
        fake.status = "DELETE_COMPLETE"
    calls: list[str] = []
    request = {
        "phase": {
            "plan": "cleanup-plan",
            "wrong-token": "cleanup-terminate",
            "foreign-vm": "cleanup-terminate",
            "unapproved": "cleanup-terminate",
            "terminate": "cleanup-terminate",
            "delete": "cleanup-delete",
            "readback": "cleanup-readback",
        }[mode],
        "manifest": manifest.model_dump(mode="json"),
        "reviewed_plan": cleanup.plan(manifest),
        "rootApproved": mode != "unapproved",
    }
    if mode in {"wrong-token", "foreign-vm", "unapproved"}:
        with pytest.raises(
            ValueError,
            match=r"original_creation_token|vm_inventory|execution_not_released",
        ):
            run_phase(fake, request, calls)
        assert fake.mutations == []
    else:
        result = run_phase(fake, request, calls)
        if mode == "plan":
            assert result == cleanup.plan(manifest)
            assert fake.mutations == []
        elif mode == "terminate":
            assert calls.count("TerminateMicrovm") == 2
            assert "DeleteStack" not in calls
        elif mode == "delete":
            assert calls.count("DeleteStack") == 1
        else:
            assert result["complete"] is True
            assert calls.count("GetMicrovm") == 2
            assert "ListMicrovms" not in calls


def run_phase(
    fake: FakeAWS, request: dict[str, JsonValue], calls: list[str]
) -> JsonValue:
    manifest = fake.manifest
    operations = {
        "GetCallerIdentity": ("sts", "get-caller-identity"),
        "DescribeStacks": ("cloudformation", "describe-stacks"),
        "GetTemplate": ("cloudformation", "get-template"),
        "ListStackResources": ("cloudformation", "list-stack-resources"),
        "DescribeStackEvents": ("cloudformation", "describe-stack-events"),
        "ListMicrovms": ("lambda-microvms", "list-microvms"),
        "GetMicrovm": ("lambda-microvms", "get-microvm"),
        "TerminateMicrovm": ("lambda-microvms", "terminate-microvm"),
        "DeleteStack": ("cloudformation", "delete-stack"),
    }

    async def call_boto3(**kwargs: JsonValue) -> dict[str, JsonValue]:
        operation = str(kwargs["operation_name"])
        calls.append(operation)
        params = kwargs["params"]
        assert isinstance(params, dict)
        if operation == "Scan":
            return {"Items": []}
        args = list(operations[operation])
        if "NextToken" in params:
            args.extend(("--next-token", str(params["NextToken"])))
        if "microvmIdentifier" in params:
            if params["microvmIdentifier"] == "vm-foreign":
                return {"microvmId": "vm-foreign"}
            args.extend(("--microvm-identifier", str(params["microvmIdentifier"])))
        if "StackName" in params:
            assert params["StackName"] == manifest.stack_id
            args.extend(("--stack-name", str(params["StackName"])))
        return fake(Target(), *args)

    namespace = load_phases(PHASES, call_boto3)
    return anyio.run(namespace["phase"], request)
