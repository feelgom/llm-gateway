"""Prepare immutable artifacts locally, then deploy only a reviewed manifest."""
# Standalone CLI uses fixed tool names and safe operator error codes; no shell.
# ruff: noqa: INP001, EM101, EM102, S603, S607

import argparse
import hashlib
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar, Final
from uuid import uuid4

from llm_gateway.deployment_env import required_env
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.cost_estimate import Scenario, estimate
from scripts.preflight import (
    ACCOUNT,
    BASE_IMAGE,
    PROFILE,
    REGION,
    DeploymentError,
    Target,
    atomic_json,
    aws,
    inspect,
)

ROOT: Final = Path(__file__).resolve().parents[1]
SOURCE_DIRS: Final = (
    "backend/src",
    "backend/migrations",
    "infra/lib",
    "infra/bin",
    "router/src",
    "web/src",
    "runtime",
    "scripts",
    "config",
    "contracts",
)
SOURCE_FILES: Final = (
    "backend/uv.lock",
    "backend/pyproject.toml",
    "pnpm-lock.yaml",
    "package.json",
    "pnpm-workspace.yaml",
    "router/package.json",
    "web/package.json",
    "infra/package.json",
    "infra/tsconfig.json",
    "router/tsconfig.json",
    "web/tsconfig.json",
    "web/index.html",
)


class Manifest(BaseModel):
    """Source and local artifacts are bound before any cloud mutation."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")
    created_at: datetime
    account: str
    region: str
    base_version: str
    sources: dict[str, str]
    artifacts: dict[str, str]
    assembly: str
    web_dist: str
    microvm_zip: str
    microvm_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    image_tag: str
    preflight: str
    diff_review: str


def sha(path: Path) -> str:
    """Digest exact file bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources(root: Path = ROOT) -> dict[str, str]:
    """Include all production build inputs without caches or generated output."""
    paths = [root / name for name in SOURCE_FILES]
    paths.extend(
        path
        for directory in SOURCE_DIRS
        for path in (root / directory).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )
    return {str(path.relative_to(root)): sha(path) for path in sorted(paths)}


def run(
    command: list[str],
    log: Path,
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
) -> None:
    """Record actual command completion without interpreting success-looking text."""
    with log.open("w") as output:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=1200,
            check=False,
        )
    if result.returncode:
        raise DeploymentError(f"command_failed:{log.name}:exit_{result.returncode}")


def dictionary(value: JsonValue, name: str) -> dict[str, JsonValue]:
    """Narrow an AWS JSON object at the CLI boundary."""
    if not isinstance(value, dict):
        raise DeploymentError(f"missing_or_invalid:{name}")
    return value


def read(path: Path) -> dict[str, JsonValue]:
    """Parse a JSON object from an artifact."""
    return TypeAdapter(dict[str, JsonValue]).validate_json(path.read_bytes())


def retained_diff(
    before: dict[str, JsonValue], after: dict[str, JsonValue]
) -> list[str]:
    """Reject removal, replacement and unreviewed foundation edits."""
    old = dictionary(before.get("Resources"), "old_resources")
    new = dictionary(after.get("Resources"), "new_resources")
    changes: list[str] = []
    for key, value in old.items():
        original = dictionary(value, key)
        current = dictionary(new.get(key), f"missing_retained_resource:{key}")
        if original.get("Type") != current.get("Type"):
            raise DeploymentError(f"retained_replacement:{key}")
        for policy in ("DeletionPolicy", "UpdateReplacePolicy"):
            if original.get(policy) == "Retain" and current.get(policy) != "Retain":
                raise DeploymentError(f"retained_policy_removed:{key}")
        old_props = dictionary(original.get("Properties", {}), key)
        new_props = dictionary(current.get("Properties", {}), key)
        fields = {
            field
            for field in old_props.keys() | new_props.keys()
            if old_props.get(field) != new_props.get(field)
        }
        allowed: set[str] = (
            {"PolicyDocument"}
            if original.get("Type") in {"AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"}
            else set()
        )
        if original.get("Type") == "AWS::S3::Bucket" and key.startswith("Archive"):
            allowed = {"LifecycleConfiguration"}
        if fields - allowed:
            field_names = ",".join(sorted(fields - allowed))
            raise DeploymentError(
                f"unreviewed_or_replacement_change:{key}:{field_names}"
            )
        if fields:
            changes.append(f"{key}:{','.join(sorted(fields))}")
    changes.extend(f"added:{key}" for key in new.keys() - old.keys())
    return sorted(changes)


def validate(manifest: Manifest, root: Path = ROOT) -> None:  # noqa: C901 - fail-closed gates
    """Fail closed on stale, missing or mismatched receipts before mutations."""
    if (manifest.account, manifest.region) != (ACCOUNT, REGION):
        raise DeploymentError("wrong_account_or_region")
    if not estimate(
        Scenario.model_validate_json((root / "config/cost-scenario.json").read_bytes())
    )["below50"]:
        raise DeploymentError("budget_exceeded")
    if manifest.created_at.tzinfo is None or not timedelta(0) <= datetime.now(
        UTC
    ) - manifest.created_at <= timedelta(hours=24):
        raise DeploymentError("stale_manifest")
    if manifest.base_version != "1":
        raise DeploymentError("unreviewed_base_version")
    if not manifest.sources or sources(root) != manifest.sources:
        raise DeploymentError("stale_source_hash")
    required = {
        manifest.microvm_zip,
        str(Path(manifest.assembly) / "manifest.json"),
        manifest.diff_review,
        manifest.preflight,
    }
    required.update(
        str(Path(manifest.assembly) / f"{name}.template.json")
        for name in ("GatewayData", "GatewayIdentity", "GatewayWeb", "GatewayCompute")
    )
    required.update(
        str(path)
        for directory in (manifest.assembly, manifest.web_dist)
        for path in Path(directory).rglob("*")
        if path.is_file()
    )
    required.add(str(Path(manifest.web_dist) / "index.html"))
    if not required <= manifest.artifacts.keys():
        raise DeploymentError("missing_artifact_receipt")
    for name, digest in manifest.artifacts.items():
        if not Path(name).is_file() or sha(Path(name)) != digest:
            raise DeploymentError("stale_artifact_hash")
    if sha(Path(manifest.microvm_zip)) != manifest.microvm_sha256:
        raise DeploymentError("stale_zip_hash")
    review = read(Path(manifest.diff_review))
    if review.get("replacementCount") != 0 or review.get("cloudMutations") != 0:
        raise DeploymentError("retained_replacement_or_missing_review")


def microvm_archive(root: Path = ROOT) -> str:
    """Validate source, lock and bundled bytes before any external operation."""
    receipt = read(root / "build/microvm/build.json")
    inputs = dictionary(receipt.get("sourceSha256"), "microvm_sources")
    if not inputs or any(
        not (root / name).is_file() or sha(root / name) != digest
        for name, digest in inputs.items()
    ):
        raise DeploymentError("stale_microvm_build")
    archive = receipt.get("zip")
    if not isinstance(archive, str) or sha(Path(archive)) != receipt.get("sha256"):
        raise DeploymentError("stale_microvm_zip")
    with zipfile.ZipFile(archive) as bundle:
        bundled_sources = [
            name
            for name in bundle.namelist()
            if name.startswith("llm_gateway/") and name.endswith(".py")
        ]
        required_inputs = {
            "runtime/Dockerfile",
            "backend/uv.lock",
            "backend/pyproject.toml",
            "scripts/build_microvm.py",
        }
        required_inputs.update(f"backend/src/{name}" for name in bundled_sources)
        if not required_inputs <= inputs.keys() or not bundled_sources:
            raise DeploymentError("missing_microvm_source_hash")
        for name in bundled_sources:
            if (
                hashlib.sha256(bundle.read(name)).hexdigest()
                != inputs[f"backend/src/{name}"]
            ):
                raise DeploymentError("stale_microvm_bundled_source")
        if bundle.read("Dockerfile") != (root / "runtime/Dockerfile").read_bytes():
            raise DeploymentError("stale_microvm_dockerfile")
        if hashlib.sha256(bundle.read("requirements.txt")).hexdigest() != receipt.get(
            "requirementsSha256"
        ):
            raise DeploymentError("stale_microvm_requirements")
    for dockerfile in ("runtime/Dockerfile", "runtime/lambda.Dockerfile"):
        if "@sha256:" not in (root / dockerfile).read_text().splitlines()[0]:
            raise DeploymentError("unpinned_base_image")
    return archive


def prepare(target: Target, evidence: Path) -> Path:
    """Build against frozen source; generate only a completed hash-bound manifest."""
    target.check()
    callback_url = required_env("GATEWAY_CALLBACK_URL")
    destination = evidence / "deployment-manifest.json"
    destination.unlink(missing_ok=True)
    initial = sources()
    archive = microvm_archive()
    _ = inspect(target, evidence / "preflight")
    for package in ("router", "web"):
        run(
            ["pnpm", "--filter", f"@llm-gateway/{package}", "build"],
            evidence / f"{package}-build.log",
        )
    run(["node", "router/test/bundle-smoke.mjs"], evidence / "bundle-smoke.log")
    iid = evidence / "admin-image-id"
    tag = (
        "llm-gateway-admin:"
        + hashlib.sha256(json.dumps(initial, sort_keys=True).encode()).hexdigest()
    )
    with tempfile.TemporaryDirectory(prefix="gateway-admin-build-") as directory:
        context = Path(directory)
        (context / "runtime").mkdir()
        for name in ("lambda.Dockerfile", "admin-requirements.txt"):
            _ = shutil.copyfile(ROOT / "runtime" / name, context / "runtime" / name)
        exported = context / "requirements.txt"
        run(
            [
                "uv",
                "export",
                "--project",
                "backend",
                "--frozen",
                "--extra",
                "admin",
                "--no-default-groups",
                "--no-emit-project",
                "--output-file",
                str(exported),
            ],
            evidence / "requirements-export.log",
        )
        dependency_lines = [
            [
                line
                for line in path.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            for path in (exported, context / "runtime/admin-requirements.txt")
        ]
        if dependency_lines[0] != dependency_lines[1]:
            raise DeploymentError("stale_lambda_requirements")
        _ = shutil.copytree(
            ROOT / "backend/src",
            context / "backend/src",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        run(
            [
                "docker",
                "build",
                "--provenance=false",
                "--platform",
                "linux/arm64",
                "--file",
                str(context / "runtime/lambda.Dockerfile"),
                "--tag",
                tag,
                "--iidfile",
                str(iid),
                str(context),
            ],
            evidence / "admin-build.log",
        )
    inspected_iid = evidence / "admin-inspected-image-id"
    run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        inspected_iid,
    )
    run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python",
            "--env",
            "AWS_EC2_METADATA_DISABLED=true",
            "--env",
            "AWS_DEFAULT_REGION=ap-northeast-1",
            "--env",
            "AWS_ACCESS_KEY_ID=fixture",
            "--env",
            "AWS_SECRET_ACCESS_KEY=fixture",
            "--env",
            "COGNITO_ISSUER=https://example.test",
            "--env",
            "COGNITO_CLIENT_ID=fixture",
            "--env",
            "COGNITO_POOL_ID=fixture",
            "--env",
            "CONTROL_TABLE=fixture",
            "--env",
            "LEDGER_TABLE=fixture",
            tag,
            "-c",
            "\n".join(  # noqa: FLY002 - executable statements, not prose formatting
                [
                    "import os,ssl; from pathlib import Path",
                    "import llm_gateway.admin_runtime,llm_gateway.relay",
                    "import llm_gateway.worker,llm_gateway.reconcile",
                    "p=Path(os.environ['PGSSLROOTCERT']); assert p.is_file()",
                    "roots=ssl.create_default_context(cafile=str(p)).cert_store_stats()",
                    "assert roots['x509_ca']>0",
                    "print('handlers=4 trust_roots=verified')",
                ]
            ),
        ],
        evidence / "admin-import.log",
    )
    assembly = evidence / "assembly"
    environment = dict(
        os.environ,
        GATEWAY_ACCOUNT=ACCOUNT,
        CDK_DEFAULT_ACCOUNT=ACCOUNT,
        CDK_DEFAULT_REGION=REGION,
        GATEWAY_CALLBACK_URL=callback_url,
        GATEWAY_PUBLIC_STORAGE="false",
        CDK_OUTDIR=str(assembly),
    )
    run(
        ["pnpm", "--filter", "@llm-gateway/infra", "synth"],
        evidence / "synth.log",
        env=environment,
    )
    changes: dict[str, list[str]] = {}
    for stack in ("GatewayData", "GatewayIdentity", "GatewayWeb"):
        old = dictionary(
            read(evidence / "preflight" / f"{stack}.template.json").get("TemplateBody"),
            "template",
        )
        changes[stack] = retained_diff(old, read(assembly / f"{stack}.template.json"))
    run(
        [
            "pnpm",
            "--filter",
            "@llm-gateway/infra",
            "exec",
            "cdk",
            "diff",
            "--app",
            str(assembly),
            "--no-change-set",
            "--profile",
            target.profile,
            "--region",
            target.region,
        ],
        evidence / "cdk-diff.log",
        env=environment,
    )
    review = evidence / "diff-review.json"
    atomic_json(
        review, {"changes": changes, "replacementCount": 0, "cloudMutations": 0}
    )
    if initial != sources():
        raise DeploymentError("source_changed_during_build")
    artifact_paths = [
        path
        for folder in (assembly, ROOT / "web/dist")
        for path in folder.rglob("*")
        if path.is_file()
    ]
    artifact_paths += [
        Path(archive),
        review,
        evidence / "preflight/manifest.json",
        iid,
        inspected_iid,
        evidence / "admin-import.log",
    ]
    manifest = Manifest(
        created_at=datetime.now(UTC),
        account=ACCOUNT,
        region=REGION,
        base_version="1",
        sources=initial,
        artifacts={str(p): sha(p) for p in artifact_paths},
        assembly=str(assembly),
        web_dist=str(ROOT / "web/dist"),
        microvm_zip=archive,
        microvm_sha256=sha(Path(archive)),
        image_id=inspected_iid.read_text().strip(),
        image_tag=tag,
        preflight=str(evidence / "preflight/manifest.json"),
        diff_review=str(review),
    )
    validate(manifest)
    atomic_json(destination, manifest.model_dump(mode="json"))
    return destination


def output_values(target: Target, stack: str) -> dict[str, str]:
    """Read the actual outputs rather than invent deployment endpoints."""
    response = aws(target, "cloudformation", "describe-stacks", "--stack-name", stack)
    rows = response.get("Stacks")
    if not isinstance(rows, list) or not rows:
        raise DeploymentError("missing_stack_outputs")
    outputs = dictionary(rows[0], stack).get("Outputs")
    if not isinstance(outputs, list):
        raise DeploymentError("missing_stack_outputs")
    return {
        str(row["OutputKey"]): str(row["OutputValue"])
        for row in outputs
        if isinstance(row, dict)
    }


def review_change_set(  # noqa: C901 - fail-closed paginated AWS boundary
    target: Target, stack: str, name: str, evidence: Path
) -> str | None:
    """Inspect every native page before returning an executable immutable ARN."""
    pages: list[dict[str, JsonValue]] = []
    tokens: set[str] = set()
    arguments = [
        "cloudformation",
        "describe-change-set",
        "--stack-name",
        stack,
        "--change-set-name",
        name,
        "--no-paginate",
        "--include-property-values",
    ]
    while True:
        page = aws(target, *arguments)
        pages.append(page)
        atomic_json(evidence / f"{stack}-changeset-pages.json", pages)
        if page.get("StackName") != stack:
            raise DeploymentError("changeset_stack_mismatch")
        identity = (
            page.get("ChangeSetId"),
            page.get("Status"),
            page.get("ExecutionStatus"),
        )
        first = pages[0]
        if identity != (
            first.get("ChangeSetId"),
            first.get("Status"),
            first.get("ExecutionStatus"),
        ):
            raise DeploymentError("changeset_page_mismatch")
        changes = page.get("Changes", [])
        if not isinstance(changes, list):
            raise DeploymentError("missing_changeset_changes")
        for change in changes:
            resource = dictionary(
                dictionary(change, "change").get("ResourceChange"), "resource_change"
            )
            # This minimum deployment conservatively preserves every existing resource.
            if resource.get("Action") == "Remove" or resource.get("Replacement") in (
                "True",
                "Conditional",
            ):
                raise DeploymentError("retained_changeset_removal_or_replacement")
        token = page.get("NextToken")
        if not token:
            break
        if not isinstance(token, str) or token in tokens:
            raise DeploymentError("invalid_changeset_pagination")
        tokens.add(token)
        arguments = [*arguments[:8], "--next-token", token]
    first = pages[0]
    if (
        first.get("Status") == "FAILED"
        and first.get("StatusReason")
        in (
            "The submitted information didn't contain changes.",
            (
                "The submitted information didn't contain changes. "
                "Submit different information to create a change set."
            ),
            "No updates are to be performed.",
        )
        and all(page.get("Changes", []) == [] for page in pages)
    ):
        return None
    arn = first.get("ChangeSetId")
    if (
        first.get("Status") != "CREATE_COMPLETE"
        or first.get("ExecutionStatus") != "AVAILABLE"
        or not any(page.get("Changes") for page in pages)
        or not isinstance(arn, str)
        or not arn.startswith(
            f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:changeSet/{name}/"
        )
    ):
        raise DeploymentError("changeset_not_executable")
    return arn


def deploy_change_sets(
    target: Target, manifest: Manifest, evidence: Path, image_uri: str
) -> None:
    """Prepare, review and execute one stack at a time in dependency order."""
    for stack in ("GatewayData", "GatewayIdentity", "GatewayWeb", "GatewayCompute"):
        validate(manifest)
        name = f"gateway-reviewed-{uuid4().hex}"
        command = [
            "pnpm",
            "--filter",
            "@llm-gateway/infra",
            "exec",
            "cdk",
            "deploy",
            stack,
            "--exclusively",
            "--method",
            "prepare-change-set",
            "--change-set-name",
            name,
            "--force",
            "--app",
            manifest.assembly,
            "--profile",
            target.profile,
            "--region",
            target.region,
            "--require-approval",
            "never",
            "--rollback",
        ]
        if stack == "GatewayCompute":
            command.extend(
                [
                    "--parameters",
                    f"GatewayCompute:MicrovmBaseImageVersion={manifest.base_version}",
                    "--parameters",
                    f"GatewayCompute:MicrovmArtifactSha256={manifest.microvm_sha256}",
                    "--parameters",
                    f"GatewayCompute:AdminImageUri={image_uri}",
                    "--parameters",
                    f"GatewayCompute:AdminImageOverride={image_uri}",
                ]
            )
        # CDK reuses .cache ZIPs; publish from fresh, hash-bound inputs only.
        with tempfile.TemporaryDirectory(prefix="gateway-cdk-publish-") as directory:
            assembly = Path(manifest.assembly)
            scratch = Path(directory)
            copied = {
                scratch / Path(path).relative_to(assembly): digest
                for path, digest in manifest.artifacts.items()
                if Path(path).is_relative_to(assembly)
            }
            for path in copied:
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = shutil.copyfile(assembly / path.relative_to(scratch), path)
            command[command.index("--app") + 1] = directory
            if any(sha(path) != digest for path, digest in copied.items()):
                raise DeploymentError("stale_publish_artifact_hash")
            run(command, evidence / f"{stack}-prepare-changeset.log")
            if any(
                not path.is_file() or sha(path) != digest
                for path, digest in copied.items()
            ):
                raise DeploymentError("stale_publish_artifact_hash")
        reviewed = review_change_set(target, stack, name, evidence)
        validate(manifest)
        if reviewed is None:
            continue
        stacks = aws(
            target, "cloudformation", "describe-stacks", "--stack-name", stack
        ).get("Stacks")
        if not isinstance(stacks, list) or len(stacks) != 1:
            raise DeploymentError("missing_changeset_stack")
        state = dictionary(stacks[0], stack).get("StackStatus")
        operation = {
            "REVIEW_IN_PROGRESS": "stack-create-complete",
            "CREATE_COMPLETE": "stack-update-complete",
            "UPDATE_COMPLETE": "stack-update-complete",
            "UPDATE_ROLLBACK_COMPLETE": "stack-update-complete",
        }.get(str(state))
        if operation is None:
            raise DeploymentError("changeset_stack_not_ready")
        validate(manifest)
        arn = reviewed
        _ = aws(
            target,
            "cloudformation",
            "execute-change-set",
            "--stack-name",
            stack,
            "--change-set-name",
            arn,
        )
        run(
            [
                "aws",
                "cloudformation",
                "wait",
                operation,
                "--stack-name",
                stack,
                "--profile",
                target.profile,
                "--region",
                target.region,
                "--no-cli-pager",
            ],
            evidence / f"{stack}-wait.log",
        )


def validate_ecr_image(target: Target, repository: str, digest: str) -> None:
    """Lambda accepts a single-image manifest, not a provenance image index."""
    response = aws(
        target,
        "ecr",
        "batch-get-image",
        "--repository-name",
        repository,
        "--image-ids",
        f"imageDigest={digest}",
    )
    images = response.get("images")
    if not isinstance(images, list) or len(images) != 1:
        raise DeploymentError("missing_ecr_manifest")
    published = dictionary(images[0], "ecr_image")
    body = published.get("imageManifest")
    if (
        not isinstance(body, str)
        or dictionary(published.get("imageId"), "ecr_image_id").get("imageDigest")
        != digest
        or "sha256:" + hashlib.sha256(body.encode()).hexdigest() != digest
    ):
        raise DeploymentError("ecr_manifest_digest_mismatch")
    media_type = TypeAdapter(dict[str, JsonValue]).validate_json(body).get("mediaType")
    if (
        media_type
        not in (
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        )
        or published.get("imageManifestMediaType") != media_type
    ):
        raise DeploymentError("unsupported_lambda_image_manifest")


def deploy(target: Target, manifest: Manifest, evidence: Path) -> None:  # noqa: C901, PLR0915 - ordered deployment phases
    """Mutating phase; caller must review prepare artifacts before invoking."""
    target.check()
    validate(manifest)
    _ = inspect(target, evidence / "preflight", manifest.base_version)
    for stack in ("GatewayData", "GatewayIdentity", "GatewayWeb"):
        live = dictionary(
            aws(target, "cloudformation", "get-template", "--stack-name", stack).get(
                "TemplateBody"
            ),
            stack,
        )
        _ = retained_diff(
            live, read(Path(manifest.assembly) / f"{stack}.template.json")
        )
    image = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", manifest.image_tag],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    if image.stdout.strip() != manifest.image_id:
        raise DeploymentError("stale_docker_image")
    data = output_values(target, "GatewayData")
    bootstrap = output_values(target, "CDKToolkit")
    repository = bootstrap["ImageRepositoryName"]
    registry = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
    remote = f"{registry}/{repository}:{manifest.image_id.removeprefix('sha256:')}"
    # Password exists only in pipe memory, never argv, receipt or command logs.
    with tempfile.TemporaryDirectory(prefix="gateway-ecr-auth-") as docker_config:
        environment = dict(os.environ, DOCKER_CONFIG=docker_config)
        password = subprocess.run(
            [
                "aws",
                "ecr",
                "get-login-password",
                "--profile",
                target.profile,
                "--region",
                target.region,
            ],
            capture_output=True,
            check=True,
            timeout=60,
        )
        _ = subprocess.run(
            ["docker", "login", "--username", "AWS", "--password-stdin", registry],
            input=password.stdout,
            env=environment,
            capture_output=True,
            check=True,
            timeout=60,
        )
        run(
            ["docker", "tag", manifest.image_tag, remote],
            evidence / "tag.log",
            env=environment,
        )
        run(["docker", "push", remote], evidence / "push.log", env=environment)
    details = aws(
        target,
        "ecr",
        "describe-images",
        "--repository-name",
        repository,
        "--image-ids",
        f"imageTag={manifest.image_id.removeprefix('sha256:')}",
    )
    images = details.get("imageDetails")
    if not isinstance(images, list) or not images:
        raise DeploymentError("missing_ecr_digest")
    digest = dictionary(images[0], "image").get("imageDigest")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise DeploymentError("missing_ecr_digest")
    validate_ecr_image(target, repository, digest)
    uri = f"{registry}/{repository}@{digest}"
    _ = aws(
        target,
        "s3api",
        "put-object",
        "--bucket",
        data["ArtifactsBucketName"],
        "--key",
        f"microvm/{manifest.microvm_sha256}.zip",
        "--body",
        manifest.microvm_zip,
    )
    deploy_change_sets(target, manifest, evidence, uri)
    compute = output_values(target, "GatewayCompute")
    image_state = aws(
        target,
        "lambda-microvms",
        "get-microvm-image",
        "--image-identifier",
        compute["MicrovmImageArn"],
    )
    if (
        image_state.get("state") not in {"CREATED", "UPDATED"}
        or image_state.get("imageArn") != compute["MicrovmImageArn"]
        or image_state.get("latestActiveImageVersion") != compute["MicrovmImageVersion"]
    ):
        raise DeploymentError("microvm_image_not_available")
    version = aws(
        target,
        "lambda-microvms",
        "get-microvm-image-version",
        "--image-identifier",
        compute["MicrovmImageArn"],
        "--image-version",
        compute["MicrovmImageVersion"],
    )
    expected_artifact = f"s3://{data['ArtifactsBucketName']}/microvm/{manifest.microvm_sha256}.zip"
    if (
        version.get("imageArn") != compute["MicrovmImageArn"]
        or version.get("imageVersion") != compute["MicrovmImageVersion"]
        or version.get("state") != "SUCCESSFUL"
        or version.get("status") != "ACTIVE"
        or version.get("baseImageArn") != BASE_IMAGE
        or version.get("baseImageVersion") != f"{manifest.base_version}.0"
        or dictionary(version.get("codeArtifact"), "artifact").get("uri")
        != expected_artifact
    ):
        raise DeploymentError("microvm_artifact_mismatch")
    atomic_json(evidence / "microvm-image-version.json", version)
    atomic_json(evidence / "microvm-image.json", image_state)
    for name, memory, concurrency in (
        ("Router", 256, 32),
        ("Admin", 512, 10),
        ("relay", 256, 2),
        ("worker", 512, 2),
        ("reconcile", 512, 1),
    ):
        function_name = compute[f"{name}FunctionName"]
        function = aws(
            target, "lambda", "get-function", "--function-name", function_name
        )
        configuration = dictionary(function.get("Configuration"), name)
        if (
            configuration.get("State") != "Active"
            or configuration.get("LastUpdateStatus") != "Successful"
            or configuration.get("MemorySize") != memory
            or configuration.get("Timeout") != (900 if name == "Router" else 30)
        ):
            raise DeploymentError(f"lambda_configuration_mismatch:{name}")
        reserved = aws(
            target,
            "lambda",
            "get-function-concurrency",
            "--function-name",
            function_name,
        )
        if reserved.get("ReservedConcurrentExecutions") != concurrency:
            raise DeploymentError(f"lambda_concurrency_mismatch:{name}")
        if (
            name != "Router"
            and dictionary(function.get("Code"), name).get("ResolvedImageUri") != uri
        ):
            raise DeploymentError(f"lambda_image_mismatch:{name}")
        atomic_json(evidence / f"{name}-configuration.json", configuration)
    identity = output_values(target, "GatewayIdentity")
    web = output_values(target, "GatewayWeb")
    config = {
        "apiBaseUrl": compute["AdminApiUrl"],
        "gatewayUrl": compute["GatewayUrl"].rstrip("/"),
        "cognitoDomain": identity["LoginUrl"],
        "clientId": identity["UserPoolClientId"],
        "redirectUri": web["UiUrl"].rstrip("/") + "/callback",
    }
    atomic_json(evidence / "config.json", config)
    for path in sorted(Path(manifest.web_dist).rglob("*")):
        if path.is_file() and path.name != "config.json":
            _ = aws(
                target,
                "s3api",
                "put-object",
                "--bucket",
                data["WebBucketName"],
                "--key",
                str(path.relative_to(manifest.web_dist)),
                "--body",
                str(path),
                "--content-type",
                mimetypes.guess_type(path)[0] or "application/octet-stream",
            )
    _ = aws(
        target,
        "s3api",
        "put-object",
        "--bucket",
        data["WebBucketName"],
        "--key",
        "config.json",
        "--body",
        str(evidence / "config.json"),
        "--content-type",
        "application/json",
        "--cache-control",
        "no-store",
    )
    invalidation = aws(
        target,
        "cloudfront",
        "create-invalidation",
        "--distribution-id",
        web["DistributionId"],
        "--paths",
        "/*",
    )
    atomic_json(
        evidence / "deployment.json",
        {
            "imageUri": uri,
            "compute": compute,
            "web": web,
            "invalidation": invalidation,
            "sourceHashes": manifest.sources,
        },
    )


class Arguments(BaseModel):
    """Required target and exclusive deployment modes parsed at the CLI boundary."""

    profile: str
    region: str
    account_id: str
    prepare: bool
    manifest: Path | None
    evidence: Path


def main() -> int:
    """Publish no success receipt on validation or command failure."""
    command = argparse.ArgumentParser(description=__doc__)
    _ = command.add_argument("--profile", default=PROFILE)
    _ = command.add_argument("--region", default=REGION)
    _ = command.add_argument("--account-id", default=ACCOUNT)
    mode = command.add_mutually_exclusive_group(required=True)
    _ = mode.add_argument("--prepare", action="store_true")
    _ = mode.add_argument("--manifest", type=Path)
    _ = command.add_argument("--evidence", type=Path, required=True)
    args = Arguments.model_validate(vars(command.parse_args()))
    evidence = args.evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    for name in ("deployment.json", "failure.json"):
        (evidence / name).unlink(missing_ok=True)
    if args.prepare:
        (evidence / "deployment-manifest.json").unlink(missing_ok=True)
    try:
        target = Target(
            profile=args.profile, region=args.region, account_id=args.account_id
        )
        target.check()
        if args.prepare:
            _ = prepare(target, evidence)
        else:
            if args.manifest is None:
                raise DeploymentError("missing_manifest")  # noqa: TRY301 - CLI boundary
            deploy(
                target,
                Manifest.model_validate_json(args.manifest.read_bytes()),
                evidence,
            )
    except (
        DeploymentError,
        OSError,
        ValueError,
        KeyError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ) as error:
        reason = (
            str(error) if isinstance(error, DeploymentError) else type(error).__name__
        )
        atomic_json(evidence / "failure.json", {"status": "failed", "reason": reason})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
