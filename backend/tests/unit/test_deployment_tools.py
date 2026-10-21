"""Exercise deployment rejection through the real CLI before AWS mutation."""

import hashlib
import json
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts import deploy  # noqa: E402 - standalone CLI import
from scripts.deploy import Manifest, microvm_archive, retained_diff, sources, validate  # noqa: E402 - standalone CLI import
from scripts.preflight import DeploymentError, Target  # noqa: E402 - standalone CLI import


def manifest(**changes: JsonValue | datetime) -> Manifest:
    values = {
        "created_at": datetime.now(UTC),
        "account": "111122223333",
        "region": "ap-northeast-1",
        "base_version": "1",
        "sources": {"missing.py": "0" * 64},
        "artifacts": {},
        "assembly": "/missing",
        "web_dist": "/missing",
        "microvm_zip": "/missing.zip",
        "microvm_sha256": "0" * 64,
        "image_id": "sha256:" + "0" * 64,
        "image_tag": "test",
        "preflight": "/missing-preflight",
        "diff_review": "/missing-review",
    }
    return Manifest(**(values | changes))


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"account": "000000000000"}, "wrong_account"),
        ({"region": "us-east-1"}, "wrong_account_or_region"),
        ({"created_at": datetime.now(UTC) - timedelta(days=2)}, "stale_manifest"),
        ({"sources": {}}, "stale_source_hash"),
        ({"base_version": "latest"}, "unreviewed_base_version"),
    ],
)
def test_wrong_account_stale_or_missing_receipt_rejects(
    changes: dict[str, JsonValue | datetime], reason: str
) -> None:
    # Given: a malformed deployment receipt. When: validate before any upload.
    with pytest.raises(DeploymentError, match=reason):
        validate(manifest(**changes))
    # Then: no cloud adapter exists in this pure validation path.


@pytest.mark.parametrize(
    "after",
    [
        {"Resources": {}},
        {
            "Resources": {
                "Data": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {},
                    "DeletionPolicy": "Retain",
                }
            }
        },
        {
            "Resources": {
                "Data": {
                    "Type": "AWS::DynamoDB::Table",
                    "Properties": {"TableName": "replacement"},
                    "DeletionPolicy": "Retain",
                }
            }
        },
    ],
)
def test_missing_retained_resource_or_replacement_rejects(
    after: dict[str, JsonValue],
) -> None:
    # Given: a retained DynamoDB table in the deployed template.
    before = {
        "Resources": {
            "Data": {
                "Type": "AWS::DynamoDB::Table",
                "Properties": {},
                "DeletionPolicy": "Retain",
            }
        }
    }
    # When / Then: removal, type replacement and name replacement all fail closed.
    with pytest.raises(DeploymentError):
        retained_diff(before, after)


def test_retention_only_change_is_reviewable() -> None:
    # Given: the existing archive logical ID and retention policy.
    before = {
        "Resources": {
            "Archive123": {
                "Type": "AWS::S3::Bucket",
                "DeletionPolicy": "Retain",
                "Properties": {"LifecycleConfiguration": {"Rules": []}},
            }
        }
    }
    after = json.loads(json.dumps(before))
    after["Resources"]["Archive123"]["Properties"]["LifecycleConfiguration"][
        "Rules"
    ] = [{"Prefix": "terminal/"}]
    # When / Then: the scoped in-place change is identified.
    assert retained_diff(before, after) == ["Archive123:LifecycleConfiguration"]


def test_missing_artifact_with_current_source_rejects() -> None:
    # Given: current source hashes but missing build artifacts.
    receipt = manifest(sources=sources())
    # When / Then: fresh sources alone cannot authorize a deployment.
    with pytest.raises(DeploymentError, match="missing_artifact_receipt"):
        validate(receipt)


def test_budget_exceeds_rejects_deployment(tmp_path: Path) -> None:
    # Given: a higher active-hours workload without reducing capacity/security.
    scenario = json.loads((ROOT / "config/cost-scenario.json").read_text())
    scenario["activeVmHours"] = 250
    (tmp_path / "config").mkdir()
    (tmp_path / "config/cost-scenario.json").write_text(json.dumps(scenario))
    # When / Then: deployment validation refuses the USD50 target miss first.
    with pytest.raises(DeploymentError, match="budget_exceeded"):
        validate(manifest(), tmp_path)


@pytest.mark.parametrize("case", ["malformed", "missing_price"])
def test_malformed_cost_cannot_leave_old_success(tmp_path: Path, case: str) -> None:
    # Given: an old successful receipt and now-malformed pricing input.
    (tmp_path / "manifest.json").write_text('{"below50":true}')
    scenario = tmp_path / "scenario.json"
    content = json.loads((ROOT / "config/cost-scenario.json").read_text())
    if case == "missing_price":
        del content["rates"]["vm_cpu"]
    else:
        content = {"private": "sensitive-sentinel"}
    scenario.write_text(json.dumps(content))
    # When: invoke the actual cost CLI at its untrusted file boundary.
    result = subprocess.run(  # noqa: S603 - fixed local CLI executable
        [
            sys.executable,
            str(ROOT / "scripts/cost_estimate.py"),
            "--scenario",
            str(scenario),
            "--evidence",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    # Then: nonzero and no stale success or input payload disclosure.
    assert result.returncode == 1
    assert not (tmp_path / "manifest.json").exists()
    assert (
        "sensitive-sentinel"
        not in (tmp_path / "failure.json").read_text() + result.stderr
    )


@pytest.mark.parametrize("mutation", ["none", "source", "missing", "zip"])
def test_microvm_receipt_matches_actual_bundled_bytes(
    tmp_path: Path, mutation: str
) -> None:
    # Given: a real ZIP and its source receipt, using only local fixture files.
    content = {
        "runtime/Dockerfile": "FROM base@sha256:" + "1" * 64,
        "runtime/lambda.Dockerfile": "FROM base@sha256:" + "2" * 64,
        "backend/uv.lock": "locked",
        "backend/pyproject.toml": "project",
        "scripts/build_microvm.py": "builder",
        "backend/src/llm_gateway/__init__.py": "",
    }
    for name, value in content.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    output = tmp_path / "build/microvm"
    output.mkdir(parents=True)
    archive = output / "runtime.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("llm_gateway/__init__.py", "")
        bundle.writestr("Dockerfile", content["runtime/Dockerfile"])
        bundle.writestr("requirements.txt", "locked")
    receipt = {
        "zip": str(archive),
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "sourceSha256": {
            name: hashlib.sha256(value.encode()).hexdigest()
            for name, value in content.items()
        },
        "requirementsSha256": hashlib.sha256(b"locked").hexdigest(),
    }
    if mutation == "source":
        (tmp_path / "backend/src/llm_gateway/__init__.py").write_text("changed")
    if mutation == "missing":
        del receipt["sourceSha256"]["backend/uv.lock"]
    if mutation == "zip":
        with zipfile.ZipFile(archive, "a") as bundle:
            bundle.writestr("extra", "tampered")
    (output / "build.json").write_text(json.dumps(receipt))
    # When / Then: valid bytes pass; stale source, missing locks and tampering fail.
    if mutation == "none":
        assert microvm_archive(tmp_path) == str(archive)
    else:
        with pytest.raises(DeploymentError):
            microvm_archive(tmp_path)


@pytest.mark.parametrize(
    "case",
    ["wrong_account", "wrong_region", "wrong_profile", "stale", "missing", "malformed"],
)
def test_real_deploy_cli_rejects_before_aws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given: a fake AWS executable records any accidental invocation.
    marker = tmp_path / "aws-called"
    executable = tmp_path / "aws"
    executable.write_text(f"#!/bin/sh\nprintf called > '{marker}'\nexit 91\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    receipt = tmp_path / "manifest.json"
    receipt.write_text("{" if case == "malformed" else manifest().model_dump_json())
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "deployment.json").write_text('{"status":"old-success"}')
    account = "000000000000" if case == "wrong_account" else "111122223333"
    if case == "missing":
        receipt.unlink()
    # When: invoke the actual deploy entrypoint.
    completed = subprocess.run(  # noqa: S603 - fixed local test executable
        [
            sys.executable,
            str(ROOT / "scripts/deploy.py"),
            "--profile",
            "wrong-profile" if case == "wrong_profile" else "gateway-test",
            "--region",
            "us-east-1" if case == "wrong_region" else "ap-northeast-1",
            "--account-id",
            account,
            "--manifest",
            str(receipt),
            "--evidence",
            str(evidence),
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    # Then: nonzero, durable failure, no AWS invocation or success receipt.
    assert completed.returncode == 1
    assert json.loads((evidence / "failure.json").read_text())["status"] == "failed"
    assert not marker.exists()
    assert not (evidence / "deployment.json").exists()


@pytest.mark.parametrize(
    ("hours", "code", "total"),
    [
        (200, 0, "46.06038316800000000000000000"),
        (250, 1, "53.76774646800000000000000000"),
    ],
)
@pytest.mark.parametrize("pricing_metadata", [True, False])
def test_real_cost_cli_budget_exceeds_fails(
    tmp_path: Path, hours: int, code: int, total: str, *, pricing_metadata: bool
) -> None:
    # Given: fixed capacity and security; only active hours vary.
    scenario = json.loads((ROOT / "config/cost-scenario.json").read_text())
    scenario["activeVmHours"] = hours
    if not pricing_metadata:
        del scenario["pricingRetrievedAt"]
        del scenario["pricingVerification"]
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    # When: run the actual cost CLI.
    completed = subprocess.run(  # noqa: S603 - fixed local test executable
        [
            sys.executable,
            str(ROOT / "scripts/cost_estimate.py"),
            "--scenario",
            str(path),
            "--evidence",
            str(tmp_path),
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    # Then: a target miss cannot report a successful exit.
    assert completed.returncode == code
    result = json.loads((tmp_path / "manifest.json").read_text())
    assert result["totalUsd"] == total
    assert result["hardCap"] is False
    assert result["pricingRetrievedAt"] == scenario.get("pricingRetrievedAt")
    assert result["pricingVerification"] == scenario.get("pricingVerification")
    assert Decimal(result["marginUsd"]) == 50 - Decimal(total)
    assert result["lineItemCalculations"].keys() == result["lineItemsUsd"].keys()
    for name, components in result["lineItemCalculations"].items():
        assert sum(
            (
                Decimal(part["quantity"]) * Decimal(part["unitPriceUsd"])
                for part in components
            ),
            Decimal(0),
        ) == Decimal(result["lineItemsUsd"][name])
    assert sum(map(Decimal, result["lineItemsUsd"].values())) == Decimal(total)


def test_command_success_text_cannot_override_failed_exit(tmp_path: Path) -> None:
    # Given: a local child prints success but exits with an error.
    log = tmp_path / "misleading.log"
    # When / Then: only the exit status determines command success.
    with pytest.raises(DeploymentError, match="exit_7"):
        deploy.run(
            [sys.executable, "-c", "print('success'); raise SystemExit(7)"],
            log,
        )
    assert log.read_text().strip() == "success"


@pytest.mark.parametrize("interruption", ["timeout", "cancelled"])
def test_interrupted_prepare_removes_old_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    # Given: an interrupted build and old success receipts in its owned directory.
    for name in ("deployment.json", "deployment-manifest.json"):
        (tmp_path / name).write_text('{"status":"old-success"}')

    def interrupted(_target: Target, _evidence: Path) -> Path:
        if interruption == "timeout":
            command = "fixture-build"
            raise subprocess.TimeoutExpired(command, 1200)
        raise KeyboardInterrupt

    monkeypatch.setattr(deploy, "prepare", interrupted)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "deploy.py",
            "--prepare",
            "--profile",
            "gateway-test",
            "--region",
            "ap-northeast-1",
            "--account-id",
            "111122223333",
            "--evidence",
            str(tmp_path),
        ],
    )
    # When / Then: neither timeout nor cancellation can reuse a success receipt.
    if interruption == "timeout":
        assert deploy.main() == 1
        assert json.loads((tmp_path / "failure.json").read_text()) == {
            "status": "failed",
            "reason": "TimeoutExpired",
        }
    else:
        with pytest.raises(KeyboardInterrupt):
            deploy.main()
    assert not (tmp_path / "deployment.json").exists()
    assert not (tmp_path / "deployment-manifest.json").exists()


@pytest.mark.parametrize(
    "case",
    [
        "safe",
        "create",
        "remove",
        "true",
        "conditional",
        "second_page",
        "unfinished",
        "failed",
        "no_changes",
        "no_changes_omitted",
        "wrong_arn",
    ],
)
def test_native_changeset_sdk_pages(  # noqa: C901 - table-driven AWS failure states
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    client = boto3.client(
        "cloudformation",
        region_name="ap-northeast-1",
        aws_access_key_id="fixture",
        aws_secret_access_key="fixture",  # noqa: S106 - inert SDK Stubber credentials
    )
    name = "gateway-reviewed-fixture"
    arn = f"arn:aws:cloudformation:ap-northeast-1:111122223333:changeSet/{name}/id"
    stack = "GatewayCompute" if case == "create" else "GatewayData"
    page = {
        "ChangeSetId": arn,
        "ChangeSetName": name,
        "StackName": stack,
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE",
        "Changes": [
            {
                "Type": "Resource",
                "ResourceChange": {
                    "Action": "Add" if case == "create" else "Modify",
                    "LogicalResourceId": "Table",
                    "ResourceType": "AWS::DynamoDB::Table",
                    "Replacement": "False",
                },
            }
        ],
    }
    if case in {"true", "conditional"}:
        page["Changes"][0]["ResourceChange"]["Replacement"] = case.title()
    if case == "remove":
        page["Changes"][0]["ResourceChange"]["Action"] = "Remove"
    if case == "unfinished":
        page["Status"] = "CREATE_IN_PROGRESS"
    if case in {"failed", "no_changes", "no_changes_omitted"}:
        page.update(
            Status="FAILED",
            ExecutionStatus="UNAVAILABLE",
            Changes=[],
            StatusReason="No updates are to be performed."
            if case in {"no_changes", "no_changes_omitted"}
            else "Invalid template",
        )
    if case == "no_changes_omitted":
        del page["Changes"]
    if case == "wrong_arn":
        page["ChangeSetId"] = arn.replace("/id", "-other/id")
    second = json.loads(json.dumps(page))
    if case == "second_page":
        page["NextToken"] = "page2"
        second["Changes"][0]["ResourceChange"]["Replacement"] = "Conditional"

    def adapter(_target: Target, *arguments: str) -> dict[str, JsonValue]:
        request = {
            "StackName": stack,
            "ChangeSetName": name,
            "IncludePropertyValues": "--include-property-values" in arguments,
        }
        if "--next-token" in arguments:
            request["NextToken"] = arguments[arguments.index("--next-token") + 1]
        return client.describe_change_set(**request)

    monkeypatch.setattr(deploy, "aws", adapter)
    with Stubber(client) as stub:
        stub.add_response(
            "describe_change_set",
            page,
            {"StackName": stack, "ChangeSetName": name, "IncludePropertyValues": True},
        )
        if case == "second_page":
            stub.add_response(
                "describe_change_set",
                second,
                {
                    "StackName": stack,
                    "ChangeSetName": name,
                    "NextToken": "page2",
                    "IncludePropertyValues": True,
                },
            )
        target = Target(
            profile="gateway-test",
            region="ap-northeast-1",
            account_id="111122223333",
        )
        if case in {"safe", "create"}:
            result = deploy.review_change_set(target, stack, name, tmp_path)
            assert result == arn
        elif case in {"no_changes", "no_changes_omitted"}:
            assert deploy.review_change_set(target, stack, name, tmp_path) is None
        else:
            with pytest.raises(DeploymentError):
                deploy.review_change_set(target, stack, name, tmp_path)
        stub.assert_no_pending_responses()
    pages = json.loads((tmp_path / f"{stack}-changeset-pages.json").read_text())
    assert len(pages) == (2 if case == "second_page" else 1)


@pytest.mark.parametrize(
    "case", ["cache", "scratch_tamper", "artifact_tamper", "poisoned_cache"]
)
def test_cdk_publisher_cache_isolated_from_reviewed_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given: hash-bound assembly inputs and a publisher that creates its ZIP cache.
    assembly = tmp_path / "assembly"
    assembly.mkdir()
    for name in ("GatewayData", "GatewayIdentity", "GatewayWeb", "GatewayCompute"):
        (assembly / f"{name}.template.json").write_text('{"Resources":{}}')
    (assembly / "manifest.json").write_text("{}")
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("reviewed")
    archive = tmp_path / "microvm.zip"
    archive.write_bytes(b"reviewed-zip")
    review = tmp_path / "review.json"
    review.write_text('{"replacementCount":0,"cloudMutations":0}')
    preflight = tmp_path / "preflight.json"
    preflight.write_text("{}")
    receipt = manifest(
        sources=sources(),
        assembly=str(assembly),
        web_dist=str(web),
        microvm_zip=str(archive),
        microvm_sha256=deploy.sha(archive),
        diff_review=str(review),
        preflight=str(preflight),
        artifacts={
            str(path): deploy.sha(path)
            for path in tmp_path.rglob("*")
            if path.is_file()
        },
    )
    scratch_paths: list[Path] = []

    def publisher(command: list[str], log: Path) -> None:
        if "GatewayCompute" in command:
            assert "GatewayCompute:AdminImageUri=fixture" in command
            assert "GatewayCompute:AdminImageOverride=fixture" in command
        scratch = Path(command[command.index("--app") + 1])
        assert scratch != assembly
        assert not (scratch / ".cache").exists()
        assert (scratch / "manifest.json").read_text() == "{}"
        scratch_paths.append(scratch)
        (scratch / ".cache").mkdir()
        (scratch / ".cache/asset.zip").write_bytes(b"generated")
        if case == "scratch_tamper":
            (scratch / "manifest.json").write_text("tampered")
        log.write_text("publisher completed")

    def no_changes(_target: Target, _stack: str, _name: str, _evidence: Path) -> None:
        return None

    monkeypatch.setattr(deploy, "run", publisher)
    monkeypatch.setattr(deploy, "review_change_set", no_changes)
    if case == "artifact_tamper":
        (assembly / "manifest.json").write_text("tampered")
    if case == "poisoned_cache":
        (assembly / ".cache").mkdir()
        (assembly / ".cache/asset.zip").write_bytes(b"poisoned")
    target = Target(
        profile="gateway-test",
        region="ap-northeast-1",
        account_id="111122223333",
    )
    # When / Then: generated cache is isolated; changed bound inputs fail closed.
    if case == "cache":
        deploy.deploy_change_sets(target, receipt, tmp_path, "fixture")
        validate(receipt)
        assert len(scratch_paths) == 4
        assert not (assembly / ".cache").exists()
    else:
        with pytest.raises(
            DeploymentError,
            match=r"stale_publish_artifact_hash|stale_artifact_hash|missing_artifact_receipt",
        ):
            deploy.deploy_change_sets(target, receipt, tmp_path, "fixture")
        assert len(scratch_paths) == (1 if case == "scratch_tamper" else 0)
    assert all(not path.exists() for path in scratch_paths)


@pytest.mark.parametrize(
    "media_type",
    [
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    ],
)
@pytest.mark.parametrize("tampered", [False, True])
def test_published_image_rejects_indexes_and_changed_digest(
    monkeypatch: pytest.MonkeyPatch, media_type: str, *, tampered: bool
) -> None:
    # Given: ECR returns the exact digest's native manifest through the real SDK.
    body = json.dumps({"schemaVersion": 2, "mediaType": media_type})
    digest = "sha256:" + hashlib.sha256(body.encode()).hexdigest()
    client = boto3.client(
        "ecr",
        region_name="ap-northeast-1",
        aws_access_key_id="fixture",
        aws_secret_access_key="fixture",  # noqa: S106 - SDK Stubber only
    )

    def adapter(_target: Target, *arguments: str) -> dict[str, JsonValue]:
        assert arguments == (
            "ecr",
            "batch-get-image",
            "--repository-name",
            "fixture",
            "--image-ids",
            f"imageDigest={digest}",
        )
        return client.batch_get_image(
            repositoryName="fixture", imageIds=[{"imageDigest": digest}]
        )

    monkeypatch.setattr(deploy, "aws", adapter)
    target = Target(
        profile="gateway-test",
        region="ap-northeast-1",
        account_id="111122223333",
    )
    with Stubber(client) as stub:
        stub.add_response(
            "batch_get_image",
            {
                "images": [
                    {
                        "imageId": {"imageDigest": digest},
                        "imageManifest": body + (" " if tampered else ""),
                        "imageManifestMediaType": media_type,
                    }
                ]
            },
            {"repositoryName": "fixture", "imageIds": [{"imageDigest": digest}]},
        )
        # When / Then: only unchanged single-image manifests cross the CFN boundary.
        if not tampered and media_type in {
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        }:
            deploy.validate_ecr_image(target, "fixture", digest)
        else:
            with pytest.raises(DeploymentError):
                deploy.validate_ecr_image(target, "fixture", digest)
        stub.assert_no_pending_responses()
