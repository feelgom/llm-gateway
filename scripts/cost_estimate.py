"""Fixed Tokyo workload estimate without credits; this is not a spending cap."""
# Standalone CLI retains the external pricing document's field names.
# ruff: noqa: INP001, N815

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.preflight import atomic_json


class Rate(BaseModel):
    """Official published price and source provenance."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    usd: Decimal = Field(ge=0)
    unit: str
    sku: str
    publicationDate: str
    sourceUrl: str
    sourceSha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Scenario(BaseModel):
    """Explicit workload knobs for the one reviewed deployment."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    region: Literal["ap-northeast-1"]
    currency: Literal["USD"]
    freeTierOrCreditsApplied: Literal[False]
    cloudfrontViewerRegion: Literal["Japan"]
    activeVmHours: Decimal = Field(ge=0, le=2190)
    extraBaselineFraction: Decimal = Field(ge=0)
    requests: int = Field(ge=0)
    monthHours: int = Field(gt=0)
    monthlyLimitUsd: Literal[50]
    pricingRetrievedAt: AwareDatetime | None = None
    pricingVerification: str | None = None
    rates: dict[str, Rate]


def estimate(s: Scenario) -> dict[str, JsonValue]:
    """Apply the reviewed 30-user scenario, preserving each service's units."""
    n, h = s.requests, s.monthHours
    active_seconds = s.activeVmHours * 3600
    burst_seconds = active_seconds * s.extraBaselineFraction
    quantities: dict[str, dict[str, Decimal | int]] = {
        "microvm_active": {"vm_cpu": active_seconds, "vm_memory": active_seconds * 2},
        "microvm_burst": {"vm_cpu": burst_seconds, "vm_memory": burst_seconds * 2},
        "microvm_build": {"vm_cpu": 7200, "vm_memory": 14400},
        "snapshot_reads": {"snapshot_read": 600},
        "snapshot_writes": {"snapshot_write": 400},
        "snapshot_image_storage": {"snapshot_storage": 4 * h},
        "snapshot_suspended_storage": {"snapshot_storage": 200},
        "microvm_request_fee": {},
        "lambda_router": {"lambda_compute": n * Decimal("7.5"), "lambda_requests": n},
        "lambda_admin": {"lambda_compute": 2500, "lambda_requests": 10000},
        "lambda_relay": {"lambda_compute": 1320, "lambda_requests": 26400},
        "lambda_worker": {"lambda_compute": 6600, "lambda_requests": 13200},
        "lambda_reconcile": {"lambda_compute": h * 12, "lambda_requests": h * 12},
        "lambda_response_streaming": {"lambda_stream_bytes": 1},
        "lambda_additional_ephemeral_storage": {},
        "ddb_reads": {"ddb_read": n * 120 + 20000},
        "ddb_writes": {"ddb_write": n * 80 + 15000},
        "ddb_storage": {"ddb_storage": 1},
        "ddb_pitr": {"ddb_pitr": 1},
        "ddb_lambda_stream_reads": {},
        "dsql_activity": {"dsql_dpu": n * 10 + 50000},
        "dsql_storage": {"dsql_storage": 1},
        "sqs": {"sqs": n * 6 + 2 * h * 180},
        "s3_storage": {"s3_storage": 5},
        "s3_put": {"s3_put": 66000},
        "s3_get": {"s3_get": 50000},
        "cloudfront_transfer": {"cf_out": 5},
        "cloudfront_https": {"cf_https": 50000},
        "cloudfront_functions": {"cf_function": 50000},
        "cloudwatch_ingest": {"log_ingest": 1},
        "cloudwatch_storage": {"log_store": Decimal(14) / 30},
        "cloudwatch_metrics": {"metric": 5},
        "cloudwatch_alarms": {"alarm": 8},
        "secrets": {"secret": 1, "secret_api": n},
        "cognito": {"cognito": 30},
        "http_api": {"http_api": 10000},
        "ecr": {"ecr_storage": 4},
        "internet_transfer": {"internet_out": 5},
        "regional_transfer": {"regional_transfer": 1},
        "eventbridge_schedule_allowance": {"scheduler": h * 12},
        "budget_monitoring": {},
    }
    items = {
        name: sum(
            (quantity * s.rates[rate].usd for rate, quantity in components.items()),
            Decimal(0),
        )
        for name, components in quantities.items()
    }
    total = sum(items.values())
    return {
        "status": "conditional_estimate"
        if total < s.monthlyLimitUsd
        else "budget_exceeded",
        "totalUsd": str(total),
        "marginUsd": str(s.monthlyLimitUsd - total),
        "below50": total < s.monthlyLimitUsd,
        "hardCap": False,
        "formula": (
            "lineItemUsd = sum(quantity * unitPriceUsd); "
            "totalUsd = sum(lineItemUsd); marginUsd = 50 - totalUsd"
        ),
        "pricingRetrievedAt": s.pricingRetrievedAt.isoformat()
        if s.pricingRetrievedAt is not None
        else None,
        "pricingVerification": s.pricingVerification,
        "lineItemsUsd": {key: str(value) for key, value in items.items()},
        "lineItemCalculations": {
            name: [
                {
                    "rate": rate,
                    "quantity": str(quantity),
                    "unit": s.rates[rate].unit,
                    "unitPriceUsd": str(s.rates[rate].usd),
                }
                for rate, quantity in components.items()
            ]
            for name, components in quantities.items()
        },
        "workload": s.model_dump(mode="json"),
        "assumptions": {
            "baselineVcpu": 1,
            "baselineMemoryGiB": 2,
            "maxVms": 3,
            "permitsPerVm": 8,
            "lambdaMemoryMiB": {
                "router": 256,
                "admin": 512,
                "relay": 256,
                "worker": 512,
                "reconcile": 512,
            },
            "alarms": 8,
            "customMetricAllowance": 5,
            "starts": 100,
            "suspendResumeCycles": 200,
            "snapshotGiB": 2,
            "suspendedHoursPerCycle": "0.5",
            "imageCount": 2,
            "lambdaSeconds": {
                "router": 30,
                "admin": "0.5",
                "relay": "0.2",
                "worker": 1,
                "reconcile": 2,
            },
            "storageGiB": {
                "ddb": 1,
                "dsql": 1,
                "s3IncludingBootstrapVersions": 5,
                "ecr": 4,
            },
            "logsIngestGiB": 1,
            "logsRetentionDays": 14,
            "eventbridge": (
                "5 minute Rule; Scheduler rate retained as conservative allowance"
            ),
            "zeroRates": (
                "No separate published MicroVM request SKU; Lambda event-source "
                "stream reads exempt; default ephemeral512MiB; budget without actions"
            ),
            "exclusions": (
                "tax, currency conversion, account-wide paid support, "
                "model provider usage"
            ),
        },
    }


class Arguments(BaseModel):
    """Required local input and evidence paths."""

    scenario: Path
    evidence: Path


def main() -> int:
    """Emit the estimate and return nonzero when the USD50 target is missed."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--scenario", type=Path, required=True)
    _ = parser.add_argument("--evidence", type=Path, required=True)
    args = Arguments.model_validate(vars(parser.parse_args()))
    (args.evidence / "manifest.json").unlink(missing_ok=True)
    (args.evidence / "failure.json").unlink(missing_ok=True)
    try:
        result = estimate(Scenario.model_validate_json(args.scenario.read_bytes()))
    except (OSError, ValueError, KeyError):
        atomic_json(
            args.evidence / "failure.json",
            {"status": "failed", "reason": "invalid_cost_scenario"},
        )
        return 1
    atomic_json(args.evidence / "manifest.json", result)
    _ = sys.stdout.write(
        json.dumps({"totalUsd": result["totalUsd"], "below50": result["below50"]})
        + "\n"
    )
    return 0 if result["below50"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
