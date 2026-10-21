"""Validate MCP creation and lifecycle receipts before preparing exact cleanup."""
# ruff: noqa: INP001

from __future__ import annotations

from datetime import UTC, datetime
from typing import ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from qa.paid_guard import GuardError
from scripts.cleanup import Manifest, Microvm, Resource, digest, validate
from scripts.deploy import dictionary
from scripts.preflight import ACCOUNT, REGION, Target

MAX_VMS: Final = 3
MAX_PERMITS: Final = 24
IDLE_SECONDS: Final = 300
PHASE1_SECONDS: Final = 1800
PHASE2_SECONDS: Final = 1200


class Vm(BaseModel):
    """Join native VM identity with its generation-bound pool metadata."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    microvm_id: str
    image_arn: str
    image_version: str
    execution_role_arn: str
    started_at: datetime
    generation: str
    runtime_instance_id: str
    maximum_duration: Literal[1800, 1200]
    idle_seconds: Literal[300]
    state: str


class Observation(BaseModel):
    """Keep native state and counts at one recorded observation time."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    at: datetime
    vms: tuple[Vm, ...]
    active_permits: int
    provider_counts: tuple[int, ...] = ()
    rss_kib_by_vm: dict[str, int] = Field(default_factory=dict)


def creation(
    candidate: dict[str, JsonValue],
    receipt: dict[str, JsonValue],
) -> Manifest:
    """Require original create events before constructing the cleanup contract."""
    stack = dictionary(receipt["stack"], "stack")
    template = dictionary(receipt["template"], "template")
    raw_resources, events = receipt["resources"], receipt["events"]
    if not isinstance(raw_resources, list) or not isinstance(events, list):
        raise GuardError(code="capacity_creation_receipt_invalid")
    resources = tuple(
        Resource(
            logical_id=str(dictionary(row, "resource")["LogicalResourceId"]),
            physical_id=str(dictionary(row, "resource")["PhysicalResourceId"]),
            resource_type=str(dictionary(row, "resource")["ResourceType"]),
        )
        for row in raw_resources
    )
    manifest = Manifest(
        created_at=datetime.fromisoformat(str(stack["CreationTime"])),
        account=ACCOUNT,
        region=REGION,
        run=str(candidate["run"]),
        stack_id=str(stack["StackId"]),
        creation_token=str(candidate["creation_token"]),
        template_sha256=str(candidate["template_sha256"]),
        resources=resources,
        image_arn=f"arn:aws:lambda:{REGION}:{ACCOUNT}:microvm-image:{candidate['run']}",
        microvms=(),
    )
    validate(manifest, Target())
    tags = stack.get("Tags")
    if (
        stack.get("StackName") != manifest.run
        or stack.get("StackStatus") != "CREATE_COMPLETE"
    ):
        raise GuardError(code="capacity_creation_incomplete")
    if not isinstance(tags, list) or {
        str(dictionary(tag, "tag").get("Key")): dictionary(tag, "tag").get("Value")
        for tag in tags
    } != {"qa-run": manifest.run, "project": "llm-gateway-qa"}:
        raise GuardError(code="capacity_creation_tags")
    if digest(template) != manifest.template_sha256:
        raise GuardError(code="capacity_creation_template")
    expected = [
        (
            manifest.stack_id,
            manifest.stack_id,
            "AWS::CloudFormation::Stack",
            "CREATE_IN_PROGRESS",
        )
    ]
    expected.extend(
        (row.logical_id, row.physical_id, row.resource_type, "CREATE_COMPLETE")
        for row in resources
    )
    for logical, physical, resource_type, status in expected:
        if not any(
            dictionary(event, "event").get("StackId") == manifest.stack_id
            and dictionary(event, "event").get("PhysicalResourceId") == physical
            and dictionary(event, "event").get("ResourceType") == resource_type
            and dictionary(event, "event").get("ResourceStatus") == status
            and dictionary(event, "event").get("ClientRequestToken")
            == manifest.creation_token
            and (
                physical == manifest.stack_id
                or dictionary(event, "event").get("LogicalResourceId") == logical
            )
            for event in events
        ):
            raise GuardError(code="capacity_creation_token_unproven")
    return manifest


def record_vms(manifest: Manifest, observation: Observation) -> Manifest:
    """Add only exact native identities belonging to the newly created image."""
    if observation.at.tzinfo is None or observation.at > datetime.now(UTC):
        raise GuardError(code="capacity_observation_time")
    known = {vm.microvm_id: vm for vm in manifest.microvms}
    for vm in observation.vms:
        if (
            vm.image_arn != manifest.image_arn
            or vm.execution_role_arn
            != f"arn:aws:iam::{manifest.account}:role/{manifest.run}-runtimerole"
            or vm.started_at.tzinfo is None
            or not manifest.created_at <= vm.started_at <= observation.at
        ):
            raise GuardError(code="capacity_foreign_vm")
        receipt = Microvm(
            microvm_id=vm.microvm_id,
            image_version=vm.image_version,
            started_at=vm.started_at,
        )
        if vm.microvm_id in known and known[vm.microvm_id] != receipt:
            raise GuardError(code="capacity_vm_identity_changed")
        known[vm.microvm_id] = receipt
    result = manifest.model_copy(update={"microvms": tuple(known.values())})
    validate(result, Target())
    return result


def capacity_observations(observations: tuple[Observation, ...]) -> None:
    """Require both native capacity peaks and exactly-once provider counts."""
    if not observations:
        raise GuardError(code="capacity_observations_missing")
    if any(
        row.active_permits > MAX_PERMITS
        or row.active_permits < 0
        or sum(vm.state != "TERMINATED" for vm in row.vms) > MAX_VMS
        for row in observations
    ):
        raise GuardError(code="capacity_limit_exceeded")
    if max(row.active_permits for row in observations) != MAX_PERMITS:
        raise GuardError(code="capacity_peak_unobserved")
    if (
        max(sum(vm.state != "TERMINATED" for vm in row.vms) for row in observations)
        != MAX_VMS
    ):
        raise GuardError(code="capacity_three_vms_unobserved")
    if observations[-1].provider_counts != (1,) * 72:
        raise GuardError(code="capacity_provider_counts")
    final = observations[-1]
    if set(final.rss_kib_by_vm) != {vm.microvm_id for vm in final.vms} or any(
        value <= 0 for value in final.rss_kib_by_vm.values()
    ):
        raise GuardError(code="capacity_vm_memory_missing")


def idle_resume(
    before: Observation, suspended: Observation, resumed: Observation
) -> None:
    """Reject early suspend, generation rotation, and a missing fresh instance."""
    if len(before.vms) != MAX_VMS or not before.at < suspended.at < resumed.at:
        raise GuardError(code="capacity_idle_order")
    if (suspended.at - before.at).total_seconds() < IDLE_SECONDS:
        raise GuardError(code="capacity_idle_too_early")
    original = {vm.microvm_id: vm for vm in before.vms}
    if set(original) != {vm.microvm_id for vm in suspended.vms} or set(original) != {
        vm.microvm_id for vm in resumed.vms
    }:
        raise GuardError(code="capacity_idle_vm_changed")
    if any(
        vm.state != "SUSPENDED" or vm.maximum_duration != PHASE1_SECONDS
        for vm in suspended.vms
    ):
        raise GuardError(code="capacity_idle_not_suspended")
    changed = 0
    for vm in resumed.vms:
        old = original[vm.microvm_id]
        if (old.generation, old.started_at, old.image_version) != (
            vm.generation,
            vm.started_at,
            vm.image_version,
        ):
            raise GuardError(code="capacity_resume_generation_changed")
        if old.runtime_instance_id != vm.runtime_instance_id:
            changed += 1
            if vm.state != "RUNNING":
                raise GuardError(code="capacity_resume_not_running")
    if changed != 1:
        raise GuardError(code="capacity_resume_instance_missing")


def natural_expiry(
    before: Observation, expired: Observation, replacement: Observation
) -> None:
    """Require actual terminal state after expiry before accepting replacement."""
    if len(before.vms) != 1 or len(expired.vms) != 1 or len(replacement.vms) != 1:
        raise GuardError(code="capacity_expiry_vm_count")
    old, ended, new = before.vms[0], expired.vms[0], replacement.vms[0]
    if old.maximum_duration != PHASE2_SECONDS or new.maximum_duration != PHASE2_SECONDS:
        raise GuardError(code="capacity_expiry_duration")
    if (
        not before.at < expired.at <= replacement.at
        or (expired.at - old.started_at).total_seconds() < PHASE2_SECONDS
    ):
        raise GuardError(code="capacity_expiry_too_early")
    if (
        ended.microvm_id != old.microvm_id
        or ended.started_at != old.started_at
        or ended.state != "TERMINATED"
    ):
        raise GuardError(code="capacity_expiry_not_terminal")
    if (
        new.microvm_id == old.microvm_id
        or new.generation == old.generation
        or new.state != "RUNNING"
    ):
        raise GuardError(code="capacity_replacement_missing")
    if (
        new.started_at < expired.at
        or new.image_arn != old.image_arn
        or new.image_version != old.image_version
    ):
        raise GuardError(code="capacity_replacement_identity")
