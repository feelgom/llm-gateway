# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = []
# ///
# How to run: uv run --project backend --frozen python qa/run_cloud.py --help
"""Verify deployment inputs and execute explicitly guarded cloud smoke requests."""

from __future__ import annotations

import argparse
import getpass
import json
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final, NoReturn, override

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import JsonValue, ValidationError

from llm_gateway.admin_seed import verified_model
from llm_gateway.catalog import CatalogError, Readiness, prepare_call
from llm_gateway.catalog_request import ChatRequest, Message, Tool, ToolFunction
from llm_gateway.entities import AccessDeniedError

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from qa.cloud_capacity import prepare as prepare_capacity  # noqa: E402
from qa.cloud_deployment import MANIFEST  # noqa: E402
from qa.cloud_scenarios import CONFIG, JOURNAL, PlannedCall, Progress, run, smoke  # noqa: E402
from qa.paid_guard import CAP, GuardError, initialize, inspect, validate_limit  # noqa: E402
from scripts.bootstrap import SetupError, hidden_input  # noqa: E402
from scripts.preflight import ACCOUNT, PROFILE, REGION, DeploymentError, Target  # noqa: E402


def smoke_plan() -> tuple[PlannedCall, ...]:
    """Three gateway calls and one owner submit; no retries or load on real models."""
    return tuple(
        PlannedCall(
            scenario,
            ChatRequest(
                model="gemini-default",
                messages=[Message(role="user", content="Reply briefly.")],
                max_completion_tokens=512,
                stream=scenario in {"sse", "owner-stream"},
                tools=[
                    Tool(
                        type="function",
                        function=ToolFunction(
                            name="smoke",
                            parameters={"type": "object", "properties": {}},
                        ),
                    )
                ]
                if scenario == "tool-call"
                else None,
                tool_choice="required" if scenario == "tool-call" else None,
            ),
        )
        for scenario in ("nonstream", "sse", "tool-call", "owner-stream")
    )


class Arguments(argparse.Namespace):
    """Typed values parsed by the repository's standard argparse CLI."""

    scenario: str = "gemini-smoke"
    profile: str = PROFILE
    region: str = REGION
    account_id: str = ACCOUNT
    max_reservation_usd: str = "5"
    dry_run: bool = False
    initialize_journal: bool = False
    evidence: Path | None = None
    deployment_manifest: Path = MANIFEST
    execute_paid: bool = False
    capacity_run: str = ""
    capacity_base_version: str = ""


class CloudArgumentParser(argparse.ArgumentParser):
    """Keep parser rejection inside the metadata-only evidence boundary."""

    @override
    def error(self, message: str) -> NoReturn:
        raise GuardError(code="invalid_arguments")


def main() -> int:  # noqa: C901, PLR0912, PLR0915 - keep CLI parsing and evidence together
    """Emit metadata only; a plan is never reported as completed cloud QA."""
    parser = CloudArgumentParser(description=__doc__)
    _ = parser.add_argument("--scenario", default="gemini-smoke")
    _ = parser.add_argument("--profile", default=PROFILE)
    _ = parser.add_argument("--region", default=REGION)
    _ = parser.add_argument("--account-id", default=ACCOUNT)
    _ = parser.add_argument("--max-reservation-usd", default="5")
    _ = parser.add_argument("--dry-run", action="store_true")
    _ = parser.add_argument("--initialize-journal", action="store_true")
    _ = parser.add_argument("--evidence", type=Path)
    _ = parser.add_argument("--deployment-manifest", type=Path, default=MANIFEST)
    _ = parser.add_argument("--execute-paid", action="store_true")
    _ = parser.add_argument("--capacity-run", default="")
    _ = parser.add_argument("--capacity-base-version", default="")
    args = Arguments()
    result: dict[str, JsonValue] = {
        "status": "rejected",
        "invocations": 0,
        "cloud_verified": False,
    }
    exit_code = 2
    progress: Progress = {"invocations": 0, "calls": []}
    try:
        evidence_parser = CloudArgumentParser(add_help=False, allow_abbrev=False)
        _ = evidence_parser.add_argument("--evidence", type=Path)
        _ = evidence_parser.parse_known_args(namespace=args)
        _ = parser.parse_args(namespace=args)
        amount = Decimal(args.max_reservation_usd) * 1_000_000
        if (
            not amount.is_finite()
            or amount != amount.to_integral_value()
            or not 0 < amount <= CAP
        ):
            raise GuardError(code="invalid_limit")  # noqa: TRY301 - CLI rejection boundary
        maximum = int(amount)
        validate_limit(maximum)
        Target(
            profile=args.profile, region=args.region, account_id=args.account_id
        ).check()
        if args.scenario == "capacity-prepare":
            if (
                not args.dry_run
                or args.execute_paid
                or args.initialize_journal
                or args.evidence is None
            ):
                parser.error("capacity_prepare_requires_dry_run_evidence")
            result.update(
                prepare_capacity(
                    args.evidence, args.capacity_run, args.capacity_base_version
                )
            )
            exit_code = 0
        elif args.initialize_journal:
            if args.dry_run:
                raise GuardError(code="dry_run_cannot_initialize")  # noqa: TRY301 - CLI rejection boundary
            initialize(JOURNAL)
            result.update(status="journal_initialized", journal=str(JOURNAL))
            exit_code = 0
        elif not args.dry_run and args.scenario in {
            "deployment-state",
            "deployment-denials",
            "gemini-smoke",
        }:
            if args.scenario == "gemini-smoke" and not args.execute_paid:
                raise GuardError(code="explicit_paid_execution_required")  # noqa: TRY301 - CLI rejection boundary
            deployment = run(args.scenario, args.deployment_manifest)
            if args.scenario == "gemini-smoke":
                smoke(
                    deployment,
                    smoke_plan(),
                    progress,
                    key=hidden_input("QA virtual key (hidden): "),
                    maximum=maximum,
                )
            result.update(
                status="pending",
                deployed_artifacts_verified=True,
                anonymous_and_cors_verified=True,
                pending=[
                    "native_runtime_dsql_roles",
                    "private_ingress_and_lifecycle_denials",
                ],
            )
            if args.scenario == "gemini-smoke":
                result["pending"] = [
                    "dsql_projection",
                    "owner_ego_submit",
                    "isolated_cloud_capacity",
                ]
        elif args.scenario != "gemini-smoke" or not args.dry_run:
            raise GuardError(code="cloud_scenario_not_implemented")  # noqa: TRY301 - CLI rejection boundary
        else:
            model = verified_model(CONFIG, "seed")
            readiness = Readiness(
                datetime.now(UTC),
                frozenset({model.credential_reference})
                if model.credential_reference
                else frozenset(),
                bedrock_iam_available=False,
            )
            plan = smoke_plan()
            bounds = [
                prepare_call(model, step.request, readiness).reservation_microdollars
                for step in plan
            ]
            calls: list[JsonValue] = [
                {
                    "scenario": step.scenario,
                    "bound_microdollars": bound,
                    "output_limit": step.request.max_completion_tokens,
                }
                for step, bound in zip(plan, bounds, strict=True)
            ]
            planned = sum(bounds)
            prior = inspect(JOURNAL).total if JOURNAL.exists() else 0
            result.update(
                status="dry_run",
                calls=calls,
                planned_call_count=len(calls),
                planned_microdollars=planned,
                prior_microdollars=prior,
                combined_microdollars=prior + planned,
                maximum_microdollars=maximum,
                journal=str(JOURNAL),
                journal_initialized=JOURNAL.exists(),
                fingerprint=model.fingerprint(),
            )
            if prior + planned > maximum:
                raise GuardError(code="budget_exhausted")  # noqa: TRY301 - CLI rejection boundary
            exit_code = 0
    except KeyboardInterrupt:
        result.update(status="rejected", error="interrupted")
    except (GuardError, CatalogError, AccessDeniedError) as error:
        result.update(status="rejected", error=str(error))
        if str(error) == "archive_projection_pending":
            result["status"] = "pending"
    except (
        getpass.GetPassWarning,
        EOFError,
        zipfile.BadZipFile,
        OSError,
        ValidationError,
        InvalidOperation,
        httpx.HTTPError,
        BotoCoreError,
        ClientError,
        SetupError,
        DeploymentError,
        subprocess.SubprocessError,
        KeyError,
        ValueError,
    ):
        result.update(status="rejected", error="invalid_or_unavailable_state")
    if progress["invocations"]:
        result.update(invocations=progress["invocations"], calls=progress["calls"])
    _ = sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    if args.evidence is not None:
        args.evidence.mkdir(parents=True, exist_ok=True)
        _ = (args.evidence / "manifest.json").write_text(
            json.dumps(result, indent=2) + "\n"
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
