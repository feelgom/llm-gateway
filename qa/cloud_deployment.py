"""Read-only deployment checks bound to the reviewed deployment artifacts."""
# ruff: noqa: INP001 - existing QA namespace

from __future__ import annotations

import hashlib
import json
import re
from http import HTTPStatus
from pathlib import Path
from typing import ClassVar, Final
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from qa.cloud_http import client
from qa.paid_guard import GuardError
from scripts.deploy import Manifest, output_values, read, validate
from scripts.preflight import ACCOUNT, REGION, Target, aws

ROOT: Final = Path(__file__).resolve().parents[1]
EVIDENCE: Final = ROOT / ".omo/evidence/serverless-llm-gateway/minimum-deploy"
DEPLOYMENT: Final = EVIDENCE / "task-11-deploy/deployment.json"
MANIFEST: Final = EVIDENCE / "task-10-artifacts/attempt2/deployment-manifest.json"


class Receipt(BaseModel):
    """Parse the existing deploy.py receipt, with no invented success flags."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    image_uri: str = Field(
        alias="imageUri",
        pattern=rf"^{re.escape(ACCOUNT)}\.dkr\.ecr\.{re.escape(REGION)}\.amazonaws\.com/[^@]+@sha256:[a-f0-9]{{64}}$",
    )
    compute: dict[str, str]
    web: dict[str, str]
    invalidation: dict[str, JsonValue]
    source_hashes: dict[str, str] = Field(alias="sourceHashes")


class Deployment(BaseModel):
    """Verified local inputs and live stack output identities."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    receipt: Receipt
    manifest: Manifest
    identity: dict[str, str]
    data: dict[str, str]


def load(manifest_path: Path) -> Deployment:
    """Validate source/artifact bytes before querying even the account identity."""
    manifest = Manifest.model_validate_json(manifest_path.read_bytes())
    validate(manifest)
    receipt = Receipt.model_validate_json(DEPLOYMENT.read_bytes())
    if receipt.source_hashes != manifest.sources:
        raise GuardError(code="deployment_source_mismatch")
    if aws(Target(), "sts", "get-caller-identity").get("Account") != manifest.account:
        raise GuardError(code="wrong_account")
    for name, expected in (
        ("GatewayCompute", receipt.compute),
        ("GatewayWeb", receipt.web),
    ):
        if output_values(Target(), name) != expected:
            raise GuardError(code="deployment_output_mismatch")
    for name in ("GatewayData", "GatewayIdentity", "GatewayWeb", "GatewayCompute"):
        live = aws(Target(), "cloudformation", "get-template", "--stack-name", name)
        if live.get("TemplateBody") != read(
            Path(manifest.assembly) / f"{name}.template.json"
        ):
            raise GuardError(code="deployment_template_mismatch")
    for url in (
        receipt.compute["GatewayUrl"],
        receipt.compute["AdminApiUrl"],
        receipt.web["UiUrl"],
    ):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise GuardError(code="unsafe_deployment_url")
    return Deployment(
        receipt=receipt,
        manifest=manifest,
        identity=output_values(Target(), "GatewayIdentity"),
        data=output_values(Target(), "GatewayData"),
    )


def pool_state(deployment: Deployment) -> str:
    """Fingerprint pool rows and the image's live VM inventory before/after probes."""
    response = aws(
        Target(),
        "dynamodb",
        "scan",
        "--table-name",
        deployment.data["PoolTableName"],
        "--consistent-read",
    )
    # AWS CLI paginates Scan automatically; compare rows without unordered wire order.
    rows = response.get("Items")
    if not isinstance(rows, list):
        raise GuardError(code="missing_pool_state")
    vms = aws(
        Target(),
        "lambda-microvms",
        "list-microvms",
        "--image-identifier",
        deployment.receipt.compute["MicrovmImageArn"],
    )
    items = vms.get("items")
    if not isinstance(items, list):
        raise GuardError(code="missing_vm_inventory")
    rows = [*rows, *items]
    return hashlib.sha256(
        json.dumps(sorted(json.dumps(row, sort_keys=True) for row in rows)).encode()
    ).hexdigest()


def denials(deployment: Deployment) -> None:
    """No credentials or provider-capable requests; require no pool state change."""
    before = pool_state(deployment)
    compute = deployment.receipt.compute
    origin = deployment.receipt.web["UiUrl"].rstrip("/")
    with client() as connection:
        for url in (
            compute["AdminApiUrl"].rstrip("/") + "/admin/organizations",
            compute["GatewayUrl"].rstrip("/") + "/v1/models",
        ):
            response = connection.get(url)
            if response.status_code != HTTPStatus.UNAUTHORIZED:
                raise GuardError(code="anonymous_not_denied")
        url = compute["GatewayUrl"].rstrip("/") + "/v1/chat/completions"
        allowed = connection.options(
            url, headers={"Origin": origin, "Access-Control-Request-Method": "POST"}
        )
        denied = connection.options(
            url,
            headers={
                "Origin": "https://invalid.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        if (
            allowed.status_code != HTTPStatus.NO_CONTENT
            or allowed.headers.get("access-control-allow-origin") != origin
            or denied.status_code != HTTPStatus.FORBIDDEN
            or "access-control-allow-origin" in denied.headers
        ):
            raise GuardError(code="cors_mismatch")
    if pool_state(deployment) != before:
        raise GuardError(code="pool_changed_during_denials")
