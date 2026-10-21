"""Read-only deployment prerequisites; run with uv run --project backend --frozen."""
# Standalone CLI uses installed tool names and stable safe error codes; no shell.
# ruff: noqa: INP001, EM101, EM102, S603, S607

import argparse
import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Final

from llm_gateway.deployment_env import env_value
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

ACCOUNT: Final = env_value("GATEWAY_ACCOUNT")
REGION: Final = env_value("AWS_REGION", "ap-northeast-1")
PROFILE: Final = env_value("AWS_PROFILE")
BASE_IMAGE: Final = f"arn:aws:lambda:{REGION}:aws:microvm-image:al2023-1"
STACKS: Final = ("CDKToolkit", "GatewayData", "GatewayIdentity", "GatewayWeb")
type JsonDocument = (
    bool
    | int
    | float
    | str
    | Sequence[JsonDocument]
    | Mapping[str, JsonDocument]
    | None
)
REQUIRED_UNRESERVED: Final = 147


class DeploymentError(RuntimeError):
    """Safe deployment failure without service response or credential payloads."""


class Target(BaseModel):
    """Only the explicitly authorized deployment target is accepted."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    profile: str = PROFILE
    region: str = REGION
    account_id: str = ACCOUNT

    def check(self) -> None:
        """Reject targets outside the approved account and region."""
        if not re.fullmatch(r"\d{12}", ACCOUNT) or not PROFILE.strip():
            raise DeploymentError("missing_or_invalid_deployment_environment")
        if REGION != "ap-northeast-1":
            raise DeploymentError("unsupported_deployment_region")
        if (self.profile, self.region, self.account_id) != (PROFILE, REGION, ACCOUNT):
            raise DeploymentError("wrong_account_region_or_profile")


def aws(target: Target, *arguments: str) -> dict[str, JsonValue]:
    """Execute a bounded AWS CLI request; never print raw failures."""
    target.check()
    result = subprocess.run(
        [
            "aws",
            *arguments,
            "--profile",
            target.profile,
            "--region",
            target.region,
            "--output",
            "json",
            "--no-cli-pager",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise DeploymentError(f"aws_failed:{arguments[0]}:{arguments[1]}")
    return TypeAdapter(dict[str, JsonValue]).validate_json(result.stdout or "{}")


def atomic_json(path: Path, value: JsonDocument) -> None:
    """Publish a completed receipt atomically, never a partial success."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    _ = temporary.write_text(json.dumps(value, indent=2) + "\n")
    _ = temporary.replace(path)


def inspect(
    target: Target, evidence: Path, base_version: str = "1"
) -> dict[str, JsonValue]:
    """Read actual identity, retained stacks, quota and managed image metadata."""
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "manifest.json").unlink(missing_ok=True)
    target.check()
    identity = aws(target, "sts", "get-caller-identity")
    if identity.get("Account") != ACCOUNT:
        raise DeploymentError("wrong_account")
    atomic_json(
        evidence / "identity.json", {"account": identity["Account"], "region": REGION}
    )
    outputs: dict[str, JsonValue] = {}
    for stack in STACKS:
        response = aws(
            target, "cloudformation", "describe-stacks", "--stack-name", stack
        )
        atomic_json(evidence / f"{stack}.json", response)
        rows = response.get("Stacks")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise DeploymentError(f"missing_retained_stack:{stack}")
        state = rows[0]
        if state.get("StackStatus") not in {
            "CREATE_COMPLETE",
            "UPDATE_COMPLETE",
            "UPDATE_ROLLBACK_COMPLETE",
        }:
            raise DeploymentError(f"stack_not_stable:{stack}")
        outputs[stack] = state.get("Outputs", [])
        template = aws(target, "cloudformation", "get-template", "--stack-name", stack)
        atomic_json(evidence / f"{stack}.template.json", template)
    settings = aws(target, "lambda", "get-account-settings")
    atomic_json(evidence / "lambda-quota.json", settings)
    limit = settings.get("AccountLimit")
    unreserved = (
        limit.get("UnreservedConcurrentExecutions") if isinstance(limit, dict) else None
    )
    if not isinstance(unreserved, int) or unreserved < REQUIRED_UNRESERVED:
        raise DeploymentError(
            "insufficient_lambda_concurrency:need_47_reserved_plus_100_unreserved"
        )
    quotas = aws(
        target, "service-quotas", "list-service-quotas", "--service-code", "lambda"
    )
    atomic_json(evidence / "service-quotas.json", quotas)
    quota_rows = quotas.get("Quotas")
    if not isinstance(quota_rows, list):
        raise DeploymentError("missing_microvm_quotas")
    values = {
        str(row.get("QuotaCode")): row.get("Value")
        for row in quota_rows
        if isinstance(row, dict)
    }
    for code, minimum in {
        "L-72E0D058": 1,
        "L-B430C318": 8,
        "L-CD1C0CC4": 6,
        "L-772D8D8F": 8,
    }.items():
        value = values.get(code)
        if not isinstance(value, (int, float)) or value < minimum:
            raise DeploymentError(f"insufficient_microvm_quota:{code}")
    versions = aws(
        target,
        "lambda-microvms",
        "list-managed-microvm-image-versions",
        "--image-identifier",
        BASE_IMAGE,
    )
    atomic_json(evidence / "managed-versions.json", versions)
    items = versions.get("items")
    if not isinstance(items, list) or not any(
        isinstance(item, dict) and item.get("imageVersion") == base_version
        for item in items
    ):
        raise DeploymentError("missing_managed_base_version")
    result: dict[str, JsonValue] = {
        "checkedAt": datetime.now(UTC).isoformat(),
        "account": ACCOUNT,
        "region": REGION,
        "baseVersion": base_version,
        "outputs": outputs,
        "readOnly": True,
        "cloudMutations": 0,
    }
    atomic_json(evidence / "manifest.json", result)
    return result


class Arguments(BaseModel):
    """The required command-line fields populated by argparse."""

    profile: str
    region: str
    account_id: str
    base_version: str
    evidence: Path


def parser() -> argparse.ArgumentParser:
    """Require an explicit target and evidence destination."""
    command = argparse.ArgumentParser(description=__doc__)
    _ = command.add_argument("--profile", default=PROFILE)
    _ = command.add_argument("--region", default=REGION)
    _ = command.add_argument("--account-id", default=ACCOUNT)
    _ = command.add_argument("--base-version", default="1")
    _ = command.add_argument("--evidence", type=Path, required=True)
    return command


def main() -> int:
    """Record success only after every read-only prerequisite passes."""
    args = Arguments.model_validate(vars(parser().parse_args()))
    try:
        _ = inspect(
            Target(
                profile=args.profile, region=args.region, account_id=args.account_id
            ),
            args.evidence,
            args.base_version,
        )
    except (DeploymentError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        reason = (
            str(error) if isinstance(error, DeploymentError) else type(error).__name__
        )
        atomic_json(
            args.evidence / "failure.json",
            {"status": "failed", "reason": reason, "cloudMutations": 0},
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
