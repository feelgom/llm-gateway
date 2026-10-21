import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa.cloud_capacity_state import (  # noqa: E402
    Observation,
    Vm,
    capacity_observations,
    creation,
    idle_resume,
    natural_expiry,
    record_vms,
)
from qa.paid_guard import GuardError  # noqa: E402
from scripts import cleanup  # noqa: E402
from scripts.deploy import dictionary  # noqa: E402
from scripts.preflight import Target  # noqa: E402

from tests.unit.test_cloud_cleanup import FakeAWS, owned_manifest, template  # noqa: E402


def creation_input() -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
    manifest = owned_manifest()
    fake = FakeAWS(manifest)
    stacks = fake(Target(), "cloudformation", "describe-stacks")["Stacks"]
    assert isinstance(stacks, list)
    first = fake(Target(), "cloudformation", "list-stack-resources")[
        "StackResourceSummaries"
    ]
    second = fake(
        Target(), "cloudformation", "list-stack-resources", "--next-token", "second"
    )["StackResourceSummaries"]
    assert isinstance(first, list)
    assert isinstance(second, list)
    return (
        {
            "run": manifest.run,
            "creation_token": manifest.creation_token,
            "template_sha256": manifest.template_sha256,
        },
        {
            "stack": stacks[0],
            "template": template(),
            "events": fake(Target(), "cloudformation", "describe-stack-events")[
                "StackEvents"
            ],
            "resources": first + second,
        },
    )


def test_creation_receipt_reuses_cleanup_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate, receipt = creation_input()
    result = creation(candidate, receipt)
    fake = FakeAWS(result)
    monkeypatch.setattr(cleanup, "aws", fake)
    assert cleanup.verify(result, Target()) == "CREATE_COMPLETE"
    assert cleanup.plan(result)["deleteStackId"] == result.stack_id
    assert fake.mutations == []


@pytest.mark.parametrize("fault", ["token", "stack", "partial", "template", "resource"])
def test_creation_rejects_unowned_or_partial_state(fault: str) -> None:
    candidate, receipt = creation_input()
    if fault == "token":
        candidate["creation_token"] = "another-create-" + "12345678"
    if fault == "stack":
        dictionary(receipt["stack"], "stack")["StackName"] = "production"
    if fault == "partial":
        dictionary(receipt["stack"], "stack")["StackStatus"] = "ROLLBACK_FAILED"
    if fault == "template":
        receipt["template"] = {}
    if fault == "resource":
        receipt["resources"] = []
    with pytest.raises((GuardError, ValueError, RuntimeError)):
        creation(candidate, receipt)


def vm(index: int = 0, duration: int = 1800) -> Vm:
    manifest = owned_manifest()
    return Vm.model_validate(
        {
            "microvm_id": f"vm-{index}",
            "image_arn": manifest.image_arn,
            "image_version": "1",
            "execution_role_arn": (
                f"arn:aws:iam::{manifest.account}:role/{manifest.run}-runtimerole"
            ),
            "started_at": datetime.now(UTC) - timedelta(seconds=1500),
            "generation": f"generation-{index}",
            "runtime_instance_id": f"instance-{index}",
            "maximum_duration": duration,
            "idle_seconds": 300,
            "state": "RUNNING",
        }
    )


def idle_states() -> tuple[Observation, Observation, Observation]:
    before = Observation(
        at=datetime.now(UTC) - timedelta(seconds=400),
        vms=tuple(vm(i) for i in range(3)),
        active_permits=0,
    )
    suspended = before.model_copy(
        update={
            "at": before.at + timedelta(seconds=310),
            "vms": tuple(
                v.model_copy(update={"state": "SUSPENDED"}) for v in before.vms
            ),
        }
    )
    resumed = suspended.model_copy(
        update={
            "at": suspended.at + timedelta(seconds=10),
            "vms": (
                before.vms[0].model_copy(update={"runtime_instance_id": "fresh"}),
                *suspended.vms[1:],
            ),
        }
    )
    return before, suspended, resumed


def test_idle_requires_real_interval_same_generation_and_fresh_instance() -> None:
    idle_resume(*idle_states())


@pytest.mark.parametrize(
    "fault", ["early", "no-suspend", "new-generation", "stale-instance"]
)
def test_idle_rejects_substitutes(fault: str) -> None:
    before, suspended, resumed = idle_states()
    if fault == "early":
        suspended = suspended.model_copy(
            update={"at": before.at + timedelta(seconds=299)}
        )
    if fault == "no-suspend":
        suspended = suspended.model_copy(update={"vms": before.vms})
    if fault == "new-generation":
        resumed = resumed.model_copy(
            update={
                "vms": (
                    resumed.vms[0].model_copy(update={"generation": "new"}),
                    *resumed.vms[1:],
                )
            }
        )
    if fault == "stale-instance":
        resumed = resumed.model_copy(update={"vms": before.vms})
    with pytest.raises(GuardError):
        idle_resume(before, suspended, resumed)


def test_natural_expiry_and_replacement_require_terminal_and_new_generation() -> None:
    old = vm(duration=1200)
    before = Observation(at=old.started_at, vms=(old,), active_permits=0)
    expired = before.model_copy(
        update={
            "at": old.started_at + timedelta(seconds=1201),
            "vms": (old.model_copy(update={"state": "TERMINATED"}),),
        }
    )
    replacement = expired.model_copy(
        update={
            "at": expired.at + timedelta(seconds=10),
            "vms": (
                old.model_copy(
                    update={
                        "microvm_id": "replacement",
                        "generation": "new",
                        "started_at": expired.at + timedelta(seconds=1),
                    }
                ),
            ),
        }
    )
    natural_expiry(before, expired, replacement)
    with pytest.raises(GuardError, match="capacity_expiry_too_early"):
        natural_expiry(
            before,
            expired.model_copy(update={"at": old.started_at + timedelta(seconds=1199)}),
            replacement,
        )
    with pytest.raises(GuardError, match="capacity_expiry_not_terminal"):
        natural_expiry(before, expired.model_copy(update={"vms": (old,)}), replacement)


def test_provider_count_and_native_limits_are_required() -> None:
    row = Observation(
        at=datetime.now(UTC),
        vms=tuple(vm(i) for i in range(3)),
        active_permits=24,
        provider_counts=(1,) * 72,
        rss_kib_by_vm={f"vm-{i}": 1024 for i in range(3)},
    )
    capacity_observations((row,))
    with pytest.raises(GuardError, match="capacity_provider_counts"):
        capacity_observations((row.model_copy(update={"provider_counts": (2,) * 72}),))
    with pytest.raises(GuardError, match="capacity_limit_exceeded"):
        capacity_observations((row.model_copy(update={"active_permits": 25}),))


def test_foreign_vm_cannot_enter_cleanup_receipt() -> None:
    manifest = owned_manifest()
    foreign = vm().model_copy(
        update={"image_arn": "production", "started_at": datetime.now(UTC)}
    )
    with pytest.raises(GuardError, match="capacity_foreign_vm"):
        record_vms(
            manifest,
            Observation(at=datetime.now(UTC), vms=(foreign,), active_permits=0),
        )
