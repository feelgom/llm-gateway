"""Exercise the real cleanup entrypoint against a stateful synthetic AWS adapter."""

import os
import runpy
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import final

import pytest
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts import cleanup, preflight  # noqa: E402
from scripts.deploy import read  # noqa: E402


def owned_manifest() -> cleanup.Manifest:
    run = "llmgw-qa-cap-synthetic-12345678"
    prefix = f"arn:aws:lambda:{preflight.REGION}:{preflight.ACCOUNT}:"
    names = {
        name: f"{run}-{name.lower()}"
        for name in (
            "Control",
            "Ledger",
            "Pool",
            "BuildRole",
            "RuntimeRole",
            "RouterRole",
        )
    } | {
        "Image": f"{prefix}microvm-image:{run}",
        "Router": run,
        "Logs": f"/qa/{run}",
        "URL": f"{prefix}function:{run}",
        "Secret": (
            f"arn:aws:secretsmanager:{preflight.REGION}:{preflight.ACCOUNT}:"
            f"secret:{run}/synthetic-provider-AbCd12"
        ),
        "URLPermission": f"{run}-URLPermission-123456",
        "InvokePermission": f"{run}-InvokePermission-123456",
    }
    return cleanup.Manifest(
        created_at=datetime.now(UTC),
        account=preflight.ACCOUNT,
        region=preflight.REGION,
        run=run,
        stack_id=f"arn:aws:cloudformation:{preflight.REGION}:{preflight.ACCOUNT}:stack/{run}/12345678-abcd-1234-abcd-123456789abc",
        creation_token="qa-create-synthetic-12345678",  # noqa: S106 - idempotency token
        template_sha256=cleanup.digest(template()),
        resources=tuple(
            cleanup.Resource(
                logical_id=name, physical_id=names[name], resource_type=kind
            )
            for name, kind in cleanup.RESOURCE_TYPES.items()
        ),
        image_arn=names["Image"],
        microvms=tuple(
            cleanup.Microvm(
                microvm_id=identifier, image_version="1", started_at=datetime.now(UTC)
            )
            for identifier in ("vm-first", "vm-second")
        ),
    )


def template() -> dict[str, JsonValue]:
    return {
        "Resources": {
            name: {"Type": kind} for name, kind in cleanup.RESOURCE_TYPES.items()
        }
    }


@final
class FakeAWS:
    """Mutable synthetic service state; every request and mutation is captured."""

    def __init__(self, manifest: cleanup.Manifest) -> None:
        self.manifest = manifest
        self.account = preflight.ACCOUNT
        self.stack_id = manifest.stack_id
        self.run = manifest.run
        self.token = manifest.creation_token
        self.image = manifest.image_arn
        self.resource_id = manifest.resources[0].physical_id
        self.status = "CREATE_COMPLETE"
        self.states = dict.fromkeys(manifest.microvm_ids, "RUNNING")
        self.trace: list[list[str]] = []
        self.mutations: list[list[str]] = []
        self.fail_second = False
        self.hung = False
        self.cancel = False
        self.extra_vm = False
        self.bad_template = False
        self.imported = False
        self.cycle = False
        self.generation = "1"
        self.delete_failed = False
        self.delete_hung = False
        self.retained = False
        self.change_owner = False
        self.missing_vm = False

    def __call__(  # noqa: C901, PLR0911, PLR0912 - synthetic dispatcher
        self, target: preflight.Target, *args: str
    ) -> dict[str, JsonValue]:
        target.check()
        self.trace.append(list(args))
        operation = args[1]
        manifest = self.manifest
        if operation == "get-caller-identity":
            return {"Account": self.account}
        if operation == "describe-stacks":
            return {
                "Stacks": [
                    {
                        "StackId": self.stack_id,
                        "StackName": manifest.run,
                        "CreationTime": manifest.created_at.isoformat(),
                        "StackStatus": self.status,
                        "Tags": [
                            {"Key": "project", "Value": "llm-gateway-qa"},
                            {"Key": "qa-run", "Value": self.run},
                        ],
                    }
                ]
            }
        if operation == "describe-stack-events":
            events: list[JsonValue] = [
                {
                    "StackId": self.stack_id,
                    "PhysicalResourceId": self.stack_id,
                    "ResourceType": "AWS::CloudFormation::Stack",
                    "ResourceStatus": "CREATE_IN_PROGRESS",
                    "ClientRequestToken": self.token,
                }
            ]
            events.extend(
                {
                    "StackId": self.stack_id,
                    "LogicalResourceId": row.logical_id,
                    "PhysicalResourceId": row.physical_id,
                    "ResourceType": row.resource_type,
                    "ResourceStatus": "IMPORT_COMPLETE"
                    if self.imported
                    else "CREATE_COMPLETE",
                    "ClientRequestToken": self.token,
                }
                for row in manifest.resources
            )
            return {"StackEvents": events}
        if operation == "get-template":
            return {"TemplateBody": {} if self.bad_template else template()}
        if operation == "list-stack-resources":
            rows: list[JsonValue] = [
                {
                    "LogicalResourceId": row.logical_id,
                    "PhysicalResourceId": self.resource_id
                    if index == 0
                    else row.physical_id,
                    "ResourceType": row.resource_type,
                    "ResourceStatus": (
                        "DELETE_COMPLETE"
                        if self.status == "DELETE_COMPLETE" and not self.retained
                        else "CREATE_COMPLETE"
                    ),
                }
                for index, row in enumerate(manifest.resources)
            ]
            if "--next-token" not in args or self.cycle:
                return {"StackResourceSummaries": rows[:1], "NextToken": "second"}
            return {"StackResourceSummaries": rows[1:]}
        if operation == "list-microvms":
            ids = list(self.states) + (["vm-foreign"] if self.extra_vm else [])
            return {"items": [{"microvmId": identifier} for identifier in ids]}
        if operation == "get-microvm":
            if self.missing_vm:
                raise preflight.DeploymentError("synthetic_missing_vm")  # noqa: EM101
            identifier = args[3]
            owned = next(vm for vm in manifest.microvms if vm.microvm_id == identifier)
            return {
                "microvmId": identifier,
                "imageArn": self.image,
                "state": self.states[identifier],
                "imageVersion": self.generation,
                "startedAt": owned.started_at.isoformat(),
                "executionRoleArn": (
                    f"arn:aws:iam::{preflight.ACCOUNT}:role/{manifest.run}-runtimerole"
                ),
            }
        if operation == "terminate-microvm":
            identifier = args[3]
            if self.cancel:
                raise KeyboardInterrupt
            if self.fail_second and identifier == "vm-second":
                raise preflight.DeploymentError("synthetic_partial_failure")  # noqa: EM101
            self.mutations.append(list(args))
            if not self.hung:
                self.states[identifier] = "TERMINATED"
            if self.change_owner:
                self.run = "changed-between-mutations"
            return {}
        if operation == "delete-stack":
            assert args[3] == manifest.stack_id
            assert set(self.states.values()) == {"TERMINATED"}
            self.mutations.append(list(args))
            self.status = (
                "DELETE_FAILED"
                if self.delete_failed
                else "DELETE_IN_PROGRESS"
                if self.delete_hung
                else "DELETE_COMPLETE"
            )
            return {}
        raise AssertionError(args)

    def receipt(self) -> dict[str, JsonValue]:
        return {
            "requests": [list(row) for row in self.trace],
            "mutations": [list(row) for row in self.mutations],
            "stackStatus": self.status,
            "vmStates": dict(self.states),
            "syntheticOnly": True,
        }


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAWS]:
    client = FakeAWS(owned_manifest())
    monkeypatch.setattr(cleanup, "aws", client)

    def no_sleep(seconds: float) -> None:
        del seconds

    monkeypatch.setattr(time, "sleep", no_sleep)
    yield client
    destination = os.environ.get("CLEANUP_TEST_EVIDENCE")
    if destination:
        name = os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" ")[0]
        preflight.atomic_json(Path(destination) / f"{name}.json", client.receipt())


def test_plan_execute_retry_and_idempotence(fake: FakeAWS) -> None:
    assert cleanup.verify(fake.manifest, preflight.Target()) == "CREATE_COMPLETE"
    assert fake.mutations == []
    fake.fail_second = True
    with pytest.raises(preflight.DeploymentError, match="partial"):
        cleanup.execute(fake.manifest, preflight.Target())
    assert fake.states == {"vm-first": "TERMINATED", "vm-second": "RUNNING"}
    assert fake.status == "CREATE_COMPLETE"
    fake.fail_second = False
    cleanup.execute(fake.manifest, preflight.Target())
    assert len(fake.mutations) == 3
    cleanup.execute(fake.manifest, preflight.Target())
    assert len(fake.mutations) == 3
    assert fake.status == "DELETE_COMPLETE"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("account", "000000000000"),
        ("stack_id", "GatewayData"),
        ("run", "other-run"),
        ("token", "unrelated-creation-token"),
        ("image", "production-image"),
        ("resource_id", "GatewayData-Control"),
        ("extra_vm", True),
        ("bad_template", True),
        ("imported", True),
        ("cycle", True),
        ("generation", "wrong-generation"),
    ],
)
def test_live_guard_zero_mutations(
    fake: FakeAWS,
    field: str,
    value: str | bool,  # noqa: FBT001
) -> None:
    setattr(fake, field, value)
    with pytest.raises(preflight.DeploymentError):
        cleanup.execute(fake.manifest, preflight.Target())
    assert fake.mutations == []


@pytest.mark.parametrize(
    "changes",
    [
        {"account": "000000000000"},
        {"region": "us-east-1"},
        {"stack_id": "GatewayCompute"},
        {"stack_id": "arn:aws:cloudformation:us-east-1:111122223333:stack/foreign/id"},
        {"created_at": datetime.now(UTC) + timedelta(days=2)},
        {"created_at": datetime.now(UTC).replace(tzinfo=None)},
        {"run": "llmgw-qa-wrong-collision"},
        {
            "image_arn": (
                "arn:aws:lambda:ap-northeast-1:111122223333:microvm-image:production"
            )
        },
    ],
)
def test_manifest_guard_before_requests(
    fake: FakeAWS, changes: dict[str, JsonValue | datetime]
) -> None:
    manifest = cleanup.Manifest.model_validate(fake.manifest.model_dump() | changes)
    with pytest.raises(preflight.DeploymentError):
        cleanup.execute(manifest, preflight.Target())
    assert fake.trace == []
    assert fake.mutations == []


def test_protected_resource_manifest_rejected(fake: FakeAWS) -> None:
    resources = list(fake.manifest.resources)
    resources[0] = resources[0].model_copy(
        update={"physical_id": "GatewayData-Control"}
    )
    manifest = fake.manifest.model_copy(update={"resources": tuple(resources)})
    with pytest.raises(preflight.DeploymentError, match="protected"):
        cleanup.execute(manifest, preflight.Target())
    assert fake.trace == []


@pytest.mark.parametrize("field", ["delete_failed", "delete_hung", "retained"])
def test_no_completion_without_resource_readback(fake: FakeAWS, field: str) -> None:
    setattr(fake, field, True)
    with pytest.raises(preflight.DeploymentError):
        cleanup.execute(fake.manifest, preflight.Target())
    assert len(fake.trace) < 150


def test_duplicate_or_older_vm_receipt_rejected(fake: FakeAWS) -> None:
    first = fake.manifest.microvms[0]
    for vms in (
        (first, first),
        (
            first.model_copy(
                update={"started_at": first.started_at - timedelta(days=1)}
            ),
        ),
    ):
        with pytest.raises(preflight.DeploymentError):
            cleanup.execute(
                fake.manifest.model_copy(update={"microvms": vms}), preflight.Target()
            )
    assert fake.trace == []


def test_reviewed_manifest_revalidated_before_each_mutation(fake: FakeAWS) -> None:
    assert cleanup.verify(fake.manifest, preflight.Target()) == "CREATE_COMPLETE"
    _ = cleanup.plan(fake.manifest)
    fake.run = "changed-after-plan"
    with pytest.raises(preflight.DeploymentError, match="tags"):
        cleanup.execute(fake.manifest, preflight.Target())
    assert fake.mutations == []


def test_owner_change_stops_remaining_mutations(fake: FakeAWS) -> None:
    fake.change_owner = True
    with pytest.raises(preflight.DeploymentError, match="tags"):
        cleanup.execute(fake.manifest, preflight.Target())
    assert len(fake.mutations) == 1
    assert fake.states["vm-second"] == "RUNNING"
    assert fake.status == "CREATE_COMPLETE"


@pytest.mark.parametrize("field", ["hung", "cancel"])
def test_bounded_timeout_and_cancel(fake: FakeAWS, field: str) -> None:
    setattr(fake, field, True)
    with pytest.raises((preflight.DeploymentError, KeyboardInterrupt)):
        cleanup.execute(fake.manifest, preflight.Target())
    assert fake.status == "CREATE_COMPLETE"
    assert not any(row[1] == "delete-stack" for row in fake.mutations)
    assert len(fake.trace) < 100


@pytest.mark.parametrize(
    "mode",
    [
        "dry-run",
        "execute",
        "wrong-account",
        "wrong-region",
        "wrong-profile",
        "wrong-plan",
        "partial",
        "cancel",
        "malformed",
        "older-owned-stack",
        "deleted-stack-running-vms",
        "deleted-stack-terminal-vms",
        "deleted-stack-wrong-image",
        "deleted-stack-missing-vm",
    ],
)
def test_real_cli_synthetic_only(tmp_path: Path, mode: str) -> None:
    command = [sys.executable, str(Path(__file__).resolve()), mode, str(tmp_path)]
    result = subprocess.run(  # noqa: S603 - fixed synthetic test child
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=dict(os.environ, AWS_EC2_METADATA_DISABLED="true"),
    )
    successful = {
        "dry-run",
        "execute",
        "older-owned-stack",
        "deleted-stack-terminal-vms",
    }
    expected = 0 if mode in successful else 1
    assert result.returncode == expected, result.stderr
    trace = read(tmp_path / "trace.json")
    assert bool(trace["mutations"]) == (
        mode in {"execute", "partial", "older-owned-stack"}
    )
    assert (tmp_path / "complete.json").exists() == (mode in successful - {"dry-run"})
    assert (tmp_path / "failure.json").exists() == (expected == 1)
    if mode.startswith("deleted-stack-"):
        requests = trace["requests"]
        assert isinstance(requests, list)
        readbacks = [
            row for row in requests if isinstance(row, list) and row[1] == "get-microvm"
        ]
        assert readbacks
        if mode == "deleted-stack-terminal-vms":
            assert all(
                any(row[3] == identifier for row in readbacks)
                for identifier in ("vm-first", "vm-second")
            )
        assert trace["mutations"] == []
    destination = os.environ.get("CLEANUP_TEST_EVIDENCE")
    if destination:
        preflight.atomic_json(
            Path(destination) / f"cli-{mode}.json",
            {
                "argv": command,
                "exitCode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "artifactDirectory": str(tmp_path),
                "trace": trace,
            },
        )


def cli_child(mode: str, destination: Path) -> None:
    manifest = owned_manifest()
    if mode == "older-owned-stack":
        manifest = manifest.model_copy(
            update={
                "created_at": manifest.created_at - timedelta(days=2),
                "microvms": tuple(
                    vm.model_copy(
                        update={"started_at": vm.started_at - timedelta(days=2)}
                    )
                    for vm in manifest.microvms
                ),
            }
        )
    client = FakeAWS(manifest)
    if mode.startswith("deleted-stack-"):
        client.status = "DELETE_COMPLETE"
        if mode != "deleted-stack-running-vms":
            client.states = dict.fromkeys(manifest.microvm_ids, "TERMINATED")
        if mode == "deleted-stack-wrong-image":
            client.image = "unowned-image"
        client.missing_vm = mode == "deleted-stack-missing-vm"
    client.account = "wrong" if mode == "wrong-account" else preflight.ACCOUNT
    client.fail_second = mode == "partial"
    client.cancel = mode == "cancel"
    preflight.aws = client
    manifest_path = destination / "manifest.json"
    _ = manifest_path.write_text(manifest.model_dump_json())
    if mode == "malformed":
        _ = manifest_path.write_text('{"arbitraryS3Prefix":"production/"}')
    plan_path = destination / "reviewed-plan.json"
    preflight.atomic_json(
        plan_path, cleanup.plan(manifest) if mode != "wrong-plan" else {}
    )
    _ = (destination / "complete.json").write_text('{"staleSuccess":true}')
    sys.argv = [
        "scripts/cleanup.py",
        "--manifest",
        str(manifest_path),
        "--evidence",
        str(destination),
    ]
    if mode != "dry-run":
        sys.argv.extend(["--execute-plan", str(plan_path)])
    if mode == "wrong-region":
        sys.argv.extend(["--region", "us-east-1"])
    if mode == "wrong-profile":
        sys.argv.extend(["--profile", "production"])
    try:
        _ = runpy.run_path(str(ROOT / "scripts/cleanup.py"), run_name="__main__")
    finally:
        preflight.atomic_json(destination / "trace.json", client.receipt())


if __name__ == "__main__":
    cli_child(sys.argv[1], Path(sys.argv[2]))
