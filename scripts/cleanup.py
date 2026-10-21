"""Plan or execute cleanup of one creation-bound capacity QA stack."""
# ruff: noqa: INP001, EM101

import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.deploy import dictionary, read
from scripts.preflight import ACCOUNT, REGION, DeploymentError, Target, atomic_json, aws

POLL_LIMIT: Final = 60
RESOURCE_TYPES: Final = {
    "Control": "AWS::DynamoDB::Table",
    "Ledger": "AWS::DynamoDB::Table",
    "Pool": "AWS::DynamoDB::Table",
    "Logs": "AWS::Logs::LogGroup",
    "Secret": "AWS::SecretsManager::Secret",
    "BuildRole": "AWS::IAM::Role",
    "RuntimeRole": "AWS::IAM::Role",
    "RouterRole": "AWS::IAM::Role",
    "Image": "AWS::Lambda::MicrovmImage",
    "Router": "AWS::Lambda::Function",
    "URL": "AWS::Lambda::Url",
    "URLPermission": "AWS::Lambda::Permission",
    "InvokePermission": "AWS::Lambda::Permission",
}


class Resource(BaseModel):
    """Exact stack-owned compute identity captured by the creating QA run."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    logical_id: str
    physical_id: str
    resource_type: str


class Microvm(BaseModel):
    """Exact RunMicrovm response identity, generation and creation time."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    microvm_id: str
    image_version: str
    started_at: datetime


class Manifest(BaseModel):
    """Creation receipt; a name or tag alone does not grant ownership."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    created_at: datetime
    account: str
    region: str
    run: str = Field(pattern=r"^llmgw-qa-[a-z0-9-]{8,64}$")
    stack_id: str
    creation_token: str = Field(pattern=r"^[a-zA-Z0-9][-a-zA-Z0-9]{15,127}$")
    template_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    resources: tuple[Resource, ...] = Field(min_length=1)
    image_arn: str
    microvms: tuple[Microvm, ...]

    @property
    def microvm_ids(self) -> tuple[str, ...]:
        """Keep all actions bound to the recorded RunMicrovm results."""
        return tuple(vm.microvm_id for vm in self.microvms)


def digest(value: JsonValue) -> str:
    """Hash canonical JSON for a portable reviewed plan."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def pages(
    target: Target,
    arguments: tuple[str, ...],
    field: str,
    cursor_key: str = "NextToken",
) -> list[dict[str, JsonValue]]:
    """Bound pagination and reject cycles instead of silently truncating ownership."""
    rows: list[dict[str, JsonValue]] = []
    seen: set[str] = set()
    request = arguments
    for _ in range(POLL_LIMIT):
        response = aws(target, *request)
        items = response.get(field)
        if not isinstance(items, list):
            raise DeploymentError("invalid_inventory")
        rows.extend(dictionary(item, field) for item in items)
        next_token = response.get(cursor_key)
        if not next_token:
            return rows
        if not isinstance(next_token, str) or next_token in seen:
            raise DeploymentError("invalid_pagination")
        seen.add(next_token)
        request = (*arguments, "--next-token", next_token)
    raise DeploymentError("pagination_limit")


def validate(manifest: Manifest, target: Target) -> None:  # noqa: C901 - ownership gates
    """Reject unproven, protected or foreign targets before AWS calls."""
    target.check()
    if (manifest.account, manifest.region) != (ACCOUNT, REGION):
        raise DeploymentError("wrong_account_or_region")
    if manifest.created_at.tzinfo is None or manifest.created_at > datetime.now(UTC):
        raise DeploymentError("invalid_creation_time")
    prefix = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/{manifest.run}/"
    if not manifest.stack_id.startswith(prefix) or not manifest.stack_id[len(prefix) :]:
        raise DeploymentError("invalid_stack_id")
    lambda_prefix = f"arn:aws:lambda:{REGION}:{ACCOUNT}:"
    if manifest.image_arn != f"{lambda_prefix}microvm-image:{manifest.run}":
        raise DeploymentError("invalid_image")
    if (
        len(manifest.resources) != len(RESOURCE_TYPES)
        or {row.logical_id: row.resource_type for row in manifest.resources}
        != RESOURCE_TYPES
    ):
        raise DeploymentError("unsupported_or_protected_resources")
    names = {
        name: f"{manifest.run}-{name.lower()}"
        for name in (
            "Control",
            "Ledger",
            "Pool",
            "BuildRole",
            "RuntimeRole",
            "RouterRole",
        )
    } | {
        "Image": manifest.image_arn,
        "Logs": f"/qa/{manifest.run}",
        "Router": manifest.run,
        "URL": f"{lambda_prefix}function:{manifest.run}",
    }
    prefixes = {
        "Secret": (
            f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:"
            f"secret:{manifest.run}/synthetic-provider-"
        ),
        "URLPermission": f"{manifest.run}-URLPermission-",
        "InvokePermission": f"{manifest.run}-InvokePermission-",
    }
    for resource in manifest.resources:
        if resource.logical_id in names:
            if resource.physical_id != names[resource.logical_id]:
                raise DeploymentError("protected_resource_identity")
        elif not resource.physical_id.startswith(prefixes[resource.logical_id]):
            raise DeploymentError("protected_resource_identity")
    if len(set(manifest.microvm_ids)) != len(manifest.microvm_ids) or any(
        not identifier or "/" in identifier for identifier in manifest.microvm_ids
    ):
        raise DeploymentError("invalid_microvm_ids")
    if any(
        vm.started_at.tzinfo is None
        or not manifest.created_at <= vm.started_at <= datetime.now(UTC)
        or not vm.image_version
        for vm in manifest.microvms
    ):
        raise DeploymentError("invalid_microvm_creation")


def verify(manifest: Manifest, target: Target) -> str:  # noqa: C901, PLR0912 - fail closed
    """Verify live creation token, stack template, resource identities and every VM."""
    validate(manifest, target)
    if aws(target, "sts", "get-caller-identity").get("Account") != ACCOUNT:
        raise DeploymentError("wrong_live_account")
    stack_rows = aws(
        target, "cloudformation", "describe-stacks", "--stack-name", manifest.stack_id
    ).get("Stacks")
    if not isinstance(stack_rows, list) or len(stack_rows) != 1:
        raise DeploymentError("missing_owned_stack")
    stack = dictionary(stack_rows[0], "stack")
    if (
        stack.get("StackId") != manifest.stack_id
        or stack.get("StackName") != manifest.run
        or stack.get("CreationTime") != manifest.created_at.isoformat()
    ):
        raise DeploymentError("stack_ownership_mismatch")
    tags = stack.get("Tags")
    if not isinstance(tags, list) or {
        str(dictionary(tag, "tag").get("Key")): dictionary(tag, "tag").get("Value")
        for tag in tags
    } != {"qa-run": manifest.run, "project": "llm-gateway-qa"}:
        raise DeploymentError("stack_tags_mismatch")
    events = pages(
        target,
        ("cloudformation", "describe-stack-events", "--stack-name", manifest.stack_id),
        "StackEvents",
    )
    if not any(
        event.get("StackId") == manifest.stack_id
        and event.get("PhysicalResourceId") == manifest.stack_id
        and event.get("ResourceType") == "AWS::CloudFormation::Stack"
        and event.get("ResourceStatus") == "CREATE_IN_PROGRESS"
        and event.get("ClientRequestToken") == manifest.creation_token
        for event in events
    ):
        raise DeploymentError("unproven_creation")
    for resource in manifest.resources:
        if not any(
            event.get("StackId") == manifest.stack_id
            and event.get("LogicalResourceId") == resource.logical_id
            and event.get("PhysicalResourceId") == resource.physical_id
            and event.get("ResourceType") == resource.resource_type
            and event.get("ResourceStatus") == "CREATE_COMPLETE"
            and event.get("ClientRequestToken") == manifest.creation_token
            for event in events
        ):
            raise DeploymentError("unproven_resource_creation")
    template = aws(
        target, "cloudformation", "get-template", "--stack-name", manifest.stack_id
    ).get("TemplateBody")
    if (
        digest(template) != manifest.template_sha256
        or not isinstance(template, dict)
        or template.get("Transform")
        or {
            name: dictionary(resource, "resource").get("Type")
            for name, resource in dictionary(
                template.get("Resources"), "resources"
            ).items()
        }
        != RESOURCE_TYPES
        or any(
            dictionary(resource, "resource").get("DeletionPolicy", "Delete") != "Delete"
            for resource in dictionary(template.get("Resources"), "resources").values()
        )
    ):
        raise DeploymentError("template_mismatch")
    resources = pages(
        target,
        ("cloudformation", "list-stack-resources", "--stack-name", manifest.stack_id),
        "StackResourceSummaries",
    )
    if sorted(
        [
            (
                row.get("LogicalResourceId"),
                row.get("PhysicalResourceId"),
                row.get("ResourceType"),
            )
            for row in resources
        ],
        key=str,
    ) != sorted(
        [
            (row.logical_id, row.physical_id, row.resource_type)
            for row in manifest.resources
        ],
        key=str,
    ):
        raise DeploymentError("resource_mismatch")
    status = stack.get("StackStatus")
    if status not in {
        "CREATE_COMPLETE",
        "DELETE_FAILED",
        "DELETE_IN_PROGRESS",
        "DELETE_COMPLETE",
    }:
        raise DeploymentError("unsafe_stack_state")
    if status == "DELETE_COMPLETE" and any(
        row.get("ResourceStatus") != "DELETE_COMPLETE" for row in resources
    ):
        raise DeploymentError("incomplete_resource_deletion")
    live_ids: set[str] = set()
    if status != "DELETE_COMPLETE":
        vms = pages(
            target,
            (
                "lambda-microvms",
                "list-microvms",
                "--image-identifier",
                manifest.image_arn,
            ),
            "items",
            "nextToken",
        )
        live_ids = {str(vm.get("microvmId")) for vm in vms}
        if not live_ids <= set(manifest.microvm_ids):
            raise DeploymentError("vm_inventory_mismatch")
    for owned in manifest.microvms:
        identifier = owned.microvm_id
        vm = aws(
            target,
            "lambda-microvms",
            "get-microvm",
            "--microvm-identifier",
            identifier,
        )
        if (
            vm.get("microvmId") != identifier
            or vm.get("imageArn") != manifest.image_arn
            or vm.get("imageVersion") != owned.image_version
            or vm.get("startedAt") != owned.started_at.isoformat()
            or vm.get("executionRoleArn")
            != f"arn:aws:iam::{ACCOUNT}:role/{manifest.run}-runtimerole"
        ):
            raise DeploymentError("vm_image_mismatch")
        if identifier not in live_ids and vm.get("state") != "TERMINATED":
            raise DeploymentError("vm_inventory_mismatch")
    return str(status)


def plan(manifest: Manifest) -> dict[str, JsonValue]:
    """Bind concrete actions to all creation receipt bytes."""
    return {
        "manifestSha256": digest(manifest.model_dump(mode="json")),
        "terminateMicrovms": list(manifest.microvm_ids),
        "deleteStackId": manifest.stack_id,
        "deleteObjects": [],
    }


def execute(manifest: Manifest, target: Target) -> None:  # noqa: C901 - bounded teardown
    """Revalidate immediately before mutations and require terminal readback."""
    if verify(manifest, target) == "DELETE_COMPLETE":
        return
    for identifier in manifest.microvm_ids:
        _ = verify(manifest, target)
        vm = aws(
            target, "lambda-microvms", "get-microvm", "--microvm-identifier", identifier
        )
        if vm.get("state") != "TERMINATED":
            _ = aws(
                target,
                "lambda-microvms",
                "terminate-microvm",
                "--microvm-identifier",
                identifier,
            )
        for _ in range(POLL_LIMIT):
            vm = aws(
                target,
                "lambda-microvms",
                "get-microvm",
                "--microvm-identifier",
                identifier,
            )
            if vm.get("state") == "TERMINATED":
                break
            time.sleep(2)
        else:
            raise DeploymentError("vm_cleanup_timeout")
    status = verify(manifest, target)
    if status != "DELETE_IN_PROGRESS":
        _ = aws(
            target, "cloudformation", "delete-stack", "--stack-name", manifest.stack_id
        )
    for _ in range(POLL_LIMIT):
        response = aws(
            target,
            "cloudformation",
            "describe-stacks",
            "--stack-name",
            manifest.stack_id,
        )
        rows = response.get("Stacks")
        if not isinstance(rows, list) or len(rows) != 1:
            raise DeploymentError("missing_delete_readback")
        stack = dictionary(rows[0], "stack")
        if stack.get("StackId") != manifest.stack_id:
            raise DeploymentError("delete_readback_mismatch")
        if stack.get("StackStatus") == "DELETE_COMPLETE":
            _ = verify(manifest, target)
            return
        if stack.get("StackStatus") == "DELETE_FAILED":
            raise DeploymentError("stack_delete_failed")
        time.sleep(2)
    raise DeploymentError("stack_cleanup_timeout")


class Arguments(BaseModel):
    """Typed CLI boundary."""

    manifest: Path
    evidence: Path
    execute_plan: Path | None
    profile: str
    region: str


def main() -> int:
    """Default read-only; execution requires the exact previously reviewed plan."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--manifest", required=True, type=Path)
    _ = parser.add_argument("--evidence", required=True, type=Path)
    _ = parser.add_argument("--execute-plan", type=Path)
    _ = parser.add_argument("--profile", default=Target().profile)
    _ = parser.add_argument("--region", default=REGION)
    args = Arguments.model_validate(vars(parser.parse_args()))
    evidence = args.evidence
    evidence.mkdir(parents=True, exist_ok=True)
    for name in ("complete.json", "failure.json"):
        (evidence / name).unlink(missing_ok=True)
    try:
        manifest = Manifest.model_validate_json(args.manifest.read_bytes())
        target = Target(profile=args.profile, region=args.region)
        _ = verify(manifest, target)
        actions = plan(manifest)
        if args.execute_plan:
            if read(args.execute_plan) != actions:
                raise DeploymentError("reviewed_plan_mismatch")  # noqa: TRY301
            execute(manifest, target)
            atomic_json(evidence / "complete.json", {"complete": True, "plan": actions})
        else:
            atomic_json(evidence / "plan.json", actions)
    except (
        DeploymentError,
        ValidationError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyboardInterrupt,
    ) as error:
        reason = (
            str(error) if isinstance(error, DeploymentError) else type(error).__name__
        )
        atomic_json(evidence / "failure.json", {"complete": False, "error": reason})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
