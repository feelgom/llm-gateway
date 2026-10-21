"""Bind deployed Lambda bytes and ECR digest to the reviewed local assembly."""
# ruff: noqa: INP001 - existing QA namespace

from __future__ import annotations

import base64
import hashlib
import io
import zipfile
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

from qa.cloud_http import client
from qa.paid_guard import GuardError
from scripts.deploy import dictionary, read
from scripts.preflight import Target, aws

if TYPE_CHECKING:
    from pydantic import JsonValue
    from qa.cloud_deployment import Deployment


def router_bytes(deployment: Deployment, function: dict[str, JsonValue]) -> None:
    """Compare unzipped live function bytes, not just two claimed digest strings."""
    template = read(Path(deployment.manifest.assembly) / "GatewayCompute.template.json")
    resources = dictionary(template.get("Resources"), "resources")
    assets: list[Path] = []
    for resource in resources.values():
        properties = dictionary(
            dictionary(resource, "resource").get("Properties", {}), "properties"
        )
        if properties.get("Handler") == "handler.handler":
            key = dictionary(properties.get("Code"), "code").get("S3Key")
            if not isinstance(key, str) or not key.endswith(".zip"):
                raise GuardError(code="missing_router_asset")
            assets.append(Path(deployment.manifest.assembly) / ("asset." + key[:-4]))
    if len(assets) != 1 or not assets[0].is_dir():
        raise GuardError(code="missing_router_asset")
    location = dictionary(function.get("Code"), "code").get("Location")
    if not isinstance(location, str) or not location.startswith("https://"):
        raise GuardError(code="invalid_lambda_code_location")
    with client() as connection:
        response = connection.get(location)
        if response.status_code != HTTPStatus.OK:
            raise GuardError(code="lambda_code_unavailable")
        digest = base64.b64encode(hashlib.sha256(response.content).digest()).decode()
        if digest != dictionary(function.get("Configuration"), "configuration").get(
            "CodeSha256"
        ):
            raise GuardError(code="lambda_code_digest_mismatch")
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            expected = {
                path.relative_to(assets[0]).as_posix(): path.read_bytes()
                for path in assets[0].rglob("*")
                if path.is_file()
            }
            actual = {
                name: archive.read(name)
                for name in archive.namelist()
                if not name.endswith("/")
            }
            if actual != expected:
                raise GuardError(code="router_code_mismatch")


def image_digest(deployment: Deployment) -> None:
    """Resolve the pushed immutable tag to the digest in the deploy receipt."""
    uri = deployment.receipt.image_uri
    repository = uri.split("/", 1)[1].split("@", 1)[0]
    response = aws(
        Target(),
        "ecr",
        "describe-images",
        "--repository-name",
        repository,
        "--image-ids",
        "imageTag=" + deployment.manifest.image_id.removeprefix("sha256:"),
    )
    rows = response.get("imageDetails")
    if (
        not isinstance(rows, list)
        or len(rows) != 1
        or dictionary(rows[0], "image").get("imageDigest") != uri.split("@", 1)[1]
    ):
        raise GuardError(code="deployed_image_digest_mismatch")
