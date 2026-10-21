"""Cloud scenario orchestration; unfinished role/owner/capacity proof stays pending."""
# ruff: noqa: INP001 - existing QA namespace

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypedDict
from uuid import uuid4

import boto3
from botocore.config import Config
from qa.cloud_configuration import configuration
from qa.cloud_deployment import ROOT, denials, load
from qa.cloud_http import GatewayCall
from qa.cloud_ledger import LedgerCheck
from qa.paid_guard import GuardError, Scenario, inspect, reserve_and_call
from scripts.deploy import dictionary
from scripts.preflight import Target, aws

from llm_gateway.auth import key_digest
from llm_gateway.dsql_models import UsageEvent

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from pydantic import JsonValue
    from qa.cloud_deployment import Deployment
    from qa.cloud_http import CallMetadata

    from llm_gateway.catalog_request import ChatRequest

JOURNAL: Final = ROOT / ".omo/runtime/paid-guard"
CONFIG: Final = ROOT / "config/models.playground.json"
PROJECTION_READS: Final = 6


class DynamoSession(Protocol):
    """Use the installed DynamoDB stub without unrelated optional service stubs."""

    def client(
        self, service_name: Literal["dynamodb"], *, config: Config
    ) -> DynamoDBClient:
        """Return the one service used for strongly consistent QA readback."""
        ...


def ledger_client(session: DynamoSession) -> DynamoDBClient:
    """Narrow the SDK's optional service overloads at the typed boundary."""
    return session.client(
        "dynamodb",
        config=Config(
            retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=20
        ),
    )


@dataclass(frozen=True, slots=True)
class PlannedCall:
    """One fixed smoke scenario and its exact request limits."""

    scenario: Scenario
    request: ChatRequest


class Progress(TypedDict):
    """Mutable metadata survives a rejected downstream invocation."""

    invocations: int
    calls: list[JsonValue]


def archive_check(bucket: str, event: UsageEvent) -> None:
    """Read the deterministic terminal object; never infer projection from HTTP200."""
    key = (
        f"terminal/{event.org_id}/{event.attempt_id}/"
        f"{event.revision}/{event.event_id}.json"
    )
    for attempt in range(PROJECTION_READS):
        listing = aws(
            Target(),
            "s3api",
            "list-objects-v2",
            "--bucket",
            bucket,
            "--prefix",
            key,
            "--cli-connect-timeout",
            "5",
            "--cli-read-timeout",
            "5",
        )
        contents = listing.get("Contents", [])
        if not isinstance(contents, list):
            raise GuardError(code="invalid_archive_listing")
        if any(dictionary(item, "archive_item").get("Key") == key for item in contents):
            break
        if attempt == PROJECTION_READS - 1:
            raise GuardError(code="archive_projection_pending")
        sleep(1)
    with tempfile.NamedTemporaryFile() as downloaded:
        _ = aws(
            Target(),
            "s3api",
            "get-object",
            "--bucket",
            bucket,
            "--key",
            key,
            downloaded.name,
        )
        projected = UsageEvent.model_validate_json(Path(downloaded.name).read_bytes())
    if projected != event:
        raise GuardError(code="archive_projection_mismatch")


def smoke(
    deployment: Deployment,
    plan: tuple[PlannedCall, ...],
    progress: Progress,
    *,
    key: str,
    maximum: int,
) -> None:
    """Read a previously issued QA key safely; never create or raise org budgets."""
    _ = inspect(JOURNAL)
    _ = key_digest(key)
    target = Target()
    target.check()
    session: DynamoSession = boto3.Session(
        profile_name=target.profile, region_name=target.region
    )
    ledger = LedgerCheck(
        ledger_client(session),
        deployment.data["LedgerTableName"],
        key,
    )
    for step in plan[:3]:
        call_id = uuid4()
        invoke = GatewayCall(deployment.receipt.compute["GatewayUrl"], key, call_id)
        record: dict[str, JsonValue] = {
            "call_id": str(call_id),
            "scenario": step.scenario,
            "status": "dispatched",
        }

        def dispatch(
            request: ChatRequest,
            invoke: GatewayCall = invoke,
            record: dict[str, JsonValue] = record,
        ) -> CallMetadata:
            progress["invocations"] += 1
            progress["calls"].append(record)
            return invoke(request)

        metadata = reserve_and_call(
            JOURNAL,
            CONFIG,
            call_id,
            step.scenario,
            step.request,
            dispatch,
            authorized=True,
            maximum=maximum,
        )
        record["request_id"] = str(metadata.request_id)
        event = ledger.read(metadata)
        record.update(
            {
                "attempt_id": event.attempt_id,
                "revision": event.revision,
                "status": event.status,
                "known_cost": event.known_cost,
            }
        )
        archive_check(deployment.data["ArchiveBucketName"], event)


def run(scenario: str, manifest: Path) -> Deployment:
    """Each executable scenario first checks the same immutable deployed inputs."""
    deployment = load(manifest)
    configuration(deployment)
    denials(deployment)
    if scenario not in {"deployment-state", "deployment-denials", "gemini-smoke"}:
        raise GuardError(code="cloud_scenario_not_implemented")
    return deployment
