"""Installed AWS shapes and concrete ZIP/web bytes exercise deployment checks."""

import base64
import hashlib
import io
import json
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import boto3
import httpx
import pytest
from botocore.validate import validate_parameters
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa import cloud_artifacts, cloud_configuration  # noqa: E402
from qa.cloud_deployment import Deployment, Receipt  # noqa: E402
from qa.paid_guard import GuardError  # noqa: E402
from scripts.deploy import Manifest  # noqa: E402
from scripts.preflight import Target  # noqa: E402


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "updated",
        "image",
        "image-arn",
        "active-version",
        "version-arn",
        "version-number",
        "version-state",
        "version-status",
        "base-version",
        "base-arn",
        "artifact-uri",
        "lambda",
        "router",
        "web",
        "zip",
        "cors-config",
    ],
)
def test_actual_artifact_bytes_and_installed_image_contract(  # noqa: C901 - exercise each AWS fixture response
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Given: concrete build bytes and installed SDK shapes; no cloud calls.
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_bytes(b"web-fixture")
    asset = tmp_path / "asset.router"
    asset.mkdir()
    (asset / "handler.js").write_bytes(b"router-fixture")
    (tmp_path / "GatewayCompute.template.json").write_text(
        json.dumps(
            {
                "Resources": {
                    "Router": {
                        "Properties": {
                            "Handler": "handler.handler",
                            "Code": {"S3Key": "router.zip"},
                        }
                    }
                }
            }
        )
    )
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr(
            "handler.js", b"changed" if mode == "router" else b"router-fixture"
        )
    code = body.getvalue()
    digest = hashlib.sha256(b"microvm-fixture").hexdigest()
    manifest = Manifest(
        created_at=datetime.now(UTC),
        account="111122223333",
        region="ap-northeast-1",
        base_version="1",
        sources={},
        artifacts={},
        assembly=str(tmp_path),
        web_dist=str(web),
        microvm_zip="/fixture",
        microvm_sha256=digest,
        image_id="sha256:" + "a" * 64,
        image_tag="fixture",
        preflight="/fixture",
        diff_review="/fixture",
    )
    uri = "111122223333.dkr.ecr.ap-northeast-1.amazonaws.com/fixture@sha256:" + "a" * 64
    compute = {
        "GatewayUrl": "https://gateway.example",
        "AdminApiUrl": "https://admin.example",
        "MicrovmImageArn": (
            "arn:aws:lambda:ap-northeast-1:111122223333:microvm-image:fixture"
        ),
        "MicrovmImageVersion": "1",
        **{
            name + "FunctionName": name
            for name in ("Router", "Admin", "relay", "worker", "reconcile")
        },
    }
    deployment = Deployment(
        receipt=Receipt(
            imageUri=uri,
            compute=compute,
            web={"UiUrl": "https://web.example"},
            invalidation={},
            sourceHashes={},
        ),
        manifest=manifest,
        identity={
            "LoginUrl": "https://login.example",
            "UserPoolClientId": "client",
            "UserPoolId": "pool",
        },
        data={"ArtifactsBucketName": "artifacts"},
    )
    version: dict[str, JsonValue] = {
        "state": "SUCCESSFUL",
        "status": "ACTIVE",
        "baseImageVersion": "2.0" if mode == "base-version" else "1.0",
        "codeArtifact": {"uri": f"s3://artifacts/microvm/{digest}.zip"},
        "baseImageArn": "arn:aws:lambda:ap-northeast-1:aws:microvm-image:al2023-1",
        "buildRoleArn": "arn:aws:iam::111122223333:role/build",
        "imageArn": compute["MicrovmImageArn"],
        "imageVersion": "1",
        "createdAt": datetime.now(UTC).isoformat(),
    }
    version.update(
        {
            field: value
            for case, field, value in (
                (
                    "version-arn",
                    "imageArn",
                    "arn:aws:lambda:ap-northeast-1:111122223333:microvm-image:wrong",
                ),
                ("version-number", "imageVersion", "2"),
                ("version-state", "state", "FAILED"),
                ("version-status", "status", "INACTIVE"),
                (
                    "base-arn",
                    "baseImageArn",
                    "arn:aws:lambda:ap-northeast-1:aws:microvm-image:wrong",
                ),
            )
            if mode == case
        }
    )
    if mode == "artifact-uri":
        version["codeArtifact"] = {"uri": "s3://wrong/microvm/wrong.zip"}
    sdk = boto3.Session(
        region_name="ap-northeast-1",
        aws_access_key_id="fixture",
        aws_secret_access_key="fixture",  # noqa: S106 - no AWS connection
    ).client("lambda-microvms")
    validate_parameters(
        version,
        sdk.meta.service_model.operation_model("GetMicrovmImageVersion").output_shape,
    )

    def aws(target: Target, *args: str) -> dict[str, JsonValue]:  # noqa: PLR0911 - read-only service fixture
        operation = args[1]
        if operation == "describe-images":
            return {"imageDetails": [{"imageDigest": "sha256:" + "a" * 64}]}
        if operation == "get-microvm-image":
            return {
                "imageArn": "wrong"
                if mode == "image-arn"
                else compute["MicrovmImageArn"],
                "state": "CREATE_FAILED"
                if mode == "image"
                else ("UPDATED" if mode == "updated" else "CREATED"),
                "latestActiveImageVersion": "2" if mode == "active-version" else "1",
            }
        if operation == "get-microvm-image-version":
            return version
        if operation == "get-object":
            Path(args[-1]).write_bytes(
                b"changed" if mode == "zip" else b"microvm-fixture"
            )
            return {}
        if operation == "get-function":
            name = args[-1]
            memory = 512 if name in {"Admin", "worker", "reconcile"} else 256
            return {
                "Configuration": {
                    "State": "Active",
                    "LastUpdateStatus": "Successful",
                    "MemorySize": 128 if mode == "lambda" else memory,
                    "Timeout": 900 if name == "Router" else 30,
                    "Environment": {"Variables": {"WEB_ORIGIN": "https://web.example"}},
                    "CodeSha256": base64.b64encode(
                        hashlib.sha256(code).digest()
                    ).decode(),
                },
                "Code": {"Location": "https://code.example", "ResolvedImageUri": uri},
            }
        if operation == "get-function-concurrency":
            return {
                "ReservedConcurrentExecutions": {
                    "Router": 32,
                    "Admin": 10,
                    "relay": 2,
                    "worker": 2,
                    "reconcile": 1,
                }[args[-1]]
            }
        if operation == "describe-user-pool-client":
            return {
                "UserPoolClient": {"CallbackURLs": ["https://web.example/callback"]}
            }
        raise AssertionError(operation)

    def wire(request: httpx.Request) -> httpx.Response:
        if request.url.host == "code.example":
            return httpx.Response(200, content=code)
        if request.url.path == "/config.json":
            return httpx.Response(
                200,
                json={
                    "apiBaseUrl": compute["AdminApiUrl"],
                    "gatewayUrl": "wrong"
                    if mode == "cors-config"
                    else compute["GatewayUrl"],
                    "cognitoDomain": "https://login.example",
                    "clientId": "client",
                    "redirectUri": "https://web.example/callback",
                },
            )
        return httpx.Response(
            200, content=b"changed" if mode == "web" else b"web-fixture"
        )

    for module in (cloud_configuration, cloud_artifacts):
        monkeypatch.setattr(module, "aws", aws)
        monkeypatch.setattr(
            module, "client", lambda: httpx.Client(transport=httpx.MockTransport(wire))
        )
    # When / Then: changing deployed bytes/settings fails independently of receipt text.
    if mode in {"ok", "updated"}:
        cloud_configuration.configuration(deployment)
    else:
        with pytest.raises(GuardError):
            cloud_configuration.configuration(deployment)
