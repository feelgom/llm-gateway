"""Verify deployed compute and public web artifacts."""
# ruff: noqa: INP001 - existing QA namespace

from __future__ import annotations

import hashlib
import tempfile
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

from qa.cloud_artifacts import image_digest, router_bytes
from qa.cloud_http import client
from qa.paid_guard import GuardError
from scripts.deploy import dictionary, sha
from scripts.preflight import BASE_IMAGE, Target, aws

if TYPE_CHECKING:
    from qa.cloud_deployment import Deployment


def configuration(deployment: Deployment) -> None:  # noqa: C901, PLR0912 - explicit deployed settings checks
    """Compare actual image, Lambda settings and public bytes against the receipt."""
    compute = deployment.receipt.compute
    image_digest(deployment)
    image = aws(
        Target(),
        "lambda-microvms",
        "get-microvm-image",
        "--image-identifier",
        compute["MicrovmImageArn"],
    )
    if (
        image.get("state") not in {"CREATED", "UPDATED"}
        or image.get("imageArn") != compute["MicrovmImageArn"]
        or image.get("latestActiveImageVersion") != compute["MicrovmImageVersion"]
    ):
        raise GuardError(code="microvm_image_not_available")
    version = aws(
        Target(),
        "lambda-microvms",
        "get-microvm-image-version",
        "--image-identifier",
        compute["MicrovmImageArn"],
        "--image-version",
        compute["MicrovmImageVersion"],
    )
    artifact = dictionary(version.get("codeArtifact"), "artifact").get("uri")
    expected_uri = f"s3://{deployment.data['ArtifactsBucketName']}/microvm/{deployment.manifest.microvm_sha256}.zip"
    if (
        version.get("imageArn") != compute["MicrovmImageArn"]
        or version.get("imageVersion") != compute["MicrovmImageVersion"]
        or version.get("state") != "SUCCESSFUL"
        or version.get("status") != "ACTIVE"
        or artifact != expected_uri
        or version.get("baseImageArn") != BASE_IMAGE
        or version.get("baseImageVersion") != f"{deployment.manifest.base_version}.0"
    ):
        raise GuardError(code="microvm_artifact_mismatch")
    with tempfile.NamedTemporaryFile() as downloaded:
        _ = aws(
            Target(),
            "s3api",
            "get-object",
            "--bucket",
            deployment.data["ArtifactsBucketName"],
            "--key",
            f"microvm/{deployment.manifest.microvm_sha256}.zip",
            downloaded.name,
        )
        if sha(Path(downloaded.name)) != deployment.manifest.microvm_sha256:
            raise GuardError(code="deployed_zip_hash_mismatch")
    for name, memory, concurrency in (
        ("Router", 256, 32),
        ("Admin", 512, 10),
        ("relay", 256, 2),
        ("worker", 512, 2),
        ("reconcile", 512, 1),
    ):
        function = aws(
            Target(),
            "lambda",
            "get-function",
            "--function-name",
            compute[f"{name}FunctionName"],
        )
        config = dictionary(function.get("Configuration"), "configuration")
        if (
            config.get("State") != "Active"
            or config.get("LastUpdateStatus") != "Successful"
            or config.get("MemorySize") != memory
            or config.get("Timeout") != (900 if name == "Router" else 30)
        ):
            raise GuardError(code="lambda_configuration_mismatch")
        reserved = aws(
            Target(),
            "lambda",
            "get-function-concurrency",
            "--function-name",
            compute[f"{name}FunctionName"],
        )
        if reserved.get("ReservedConcurrentExecutions") != concurrency:
            raise GuardError(code="lambda_concurrency_mismatch")
        if (
            name != "Router"
            and dictionary(function.get("Code"), "code").get("ResolvedImageUri")
            != deployment.receipt.image_uri
        ):
            raise GuardError(code="lambda_image_mismatch")
        if name == "Router":
            router_bytes(deployment, function)
            variables = dictionary(
                dictionary(config.get("Environment"), "environment").get("Variables"),
                "variables",
            )
            if variables.get("WEB_ORIGIN") != deployment.receipt.web["UiUrl"].rstrip(
                "/"
            ):
                raise GuardError(code="router_origin_mismatch")
    identity = deployment.identity
    origin = deployment.receipt.web["UiUrl"].rstrip("/")
    expected = {
        "apiBaseUrl": compute["AdminApiUrl"],
        "gatewayUrl": compute["GatewayUrl"].rstrip("/"),
        "cognitoDomain": identity["LoginUrl"],
        "clientId": identity["UserPoolClientId"],
        "redirectUri": origin + "/callback",
    }
    with client() as connection:
        config_response = connection.get(origin + "/config.json")
        if (
            config_response.status_code != HTTPStatus.OK
            or config_response.json() != expected
        ):
            raise GuardError(code="web_config_mismatch")
        for path in sorted(Path(deployment.manifest.web_dist).rglob("*")):
            if path.is_file() and path.name != "config.json":
                response = connection.get(
                    origin
                    + "/"
                    + path.relative_to(deployment.manifest.web_dist).as_posix()
                )
                if response.status_code != HTTPStatus.OK or hashlib.sha256(
                    response.content
                ).hexdigest() != sha(path):
                    raise GuardError(code="web_asset_mismatch")
    pool = aws(
        Target(),
        "cognito-idp",
        "describe-user-pool-client",
        "--user-pool-id",
        identity["UserPoolId"],
        "--client-id",
        identity["UserPoolClientId"],
    )
    if dictionary(pool.get("UserPoolClient"), "client").get("CallbackURLs") != [
        origin + "/callback"
    ]:
        raise GuardError(code="cognito_callback_mismatch")
