"""Build the real ARM64 runtime and content-address its allowlisted source ZIP."""

import hashlib
import json
import shutil
import subprocess
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    """Only a successful Docker build produces a deployment artifact receipt."""
    output = ROOT / "build" / "microvm"
    output.mkdir(parents=True, exist_ok=True)
    for name in ("build.json", "build.json.tmp", "image-id", "runtime.zip"):
        (output / name).unlink(missing_ok=True)
    started_at = datetime.now(UTC).isoformat()
    modules = ("__init__", "auth", "entities", "catalog", "catalog_request",
               "budget", "ledger", "events", "dsql_models", "lifecycle", "serve",
               "providers", "provider_credentials", "provider_usage",
               "app", "runtime_permit", "runtime_http", "usage_settlement")
    inputs = [ROOT / "runtime/Dockerfile", ROOT / "backend/uv.lock",
              ROOT / "backend/pyproject.toml", Path(__file__).resolve(),
              *(ROOT / "backend/src/llm_gateway" / f"{name}.py" for name in modules)]
    source_hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in inputs}
    with tempfile.TemporaryDirectory(prefix="microvm-build-") as directory:
        context = Path(directory)
        shutil.copyfile(ROOT / "runtime/Dockerfile", context / "Dockerfile")
        subprocess.run([
            "uv", "export", "--project", str(ROOT / "backend"), "--frozen",
            "--extra", "gateway", "--no-default-groups", "--no-emit-project",
            "--no-annotate", "--no-header", "--output-file", str(context / "requirements.txt"),
        ], check=True, timeout=120)
        source = context / "llm_gateway"
        source.mkdir()
        for name in modules:
            path = ROOT / "backend/src/llm_gateway" / f"{name}.py"
            shutil.copyfile(path, source / path.name)
        archive = output / "runtime.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(context.rglob("*")):
                if path.is_file():
                    entry = zipfile.ZipInfo(path.relative_to(context).as_posix(), (2026, 1, 1, 0, 0, 0))
                    entry.external_attr = 0o100644 << 16
                    bundle.writestr(entry, path.read_bytes())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        image_tag = f"llm-gateway-microvm:{digest}"
        with (output / "docker-build.log").open("w") as log:
            subprocess.run([
                "docker", "build", "--platform", "linux/arm64", "--progress=plain",
                "--tag", image_tag, "--iidfile", str(output / "image-id"), str(context),
            ], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1200)
        if any(hashlib.sha256(path.read_bytes()).hexdigest() != source_hashes[str(path.relative_to(ROOT))]
               for path in inputs):
            raise RuntimeError("MicroVM build inputs changed during the build")
        target = output / f"{digest}.zip"
        archive.replace(target)
        receipt = {"zip": str(target), "sha256": digest, "startedAt": started_at,
                   "imageId": (output / "image-id").read_text().strip(),
                   "imageTag": image_tag,
                   "architecture": "arm64", "sourceFiles": [p.name for p in source.iterdir()],
                   "sourceSha256": source_hashes,
                   "baseImage": (context / "Dockerfile").read_text().splitlines()[0].removeprefix("FROM "),
                   "requirementsSha256": hashlib.sha256((context / "requirements.txt").read_bytes()).hexdigest(),
                   "lockSha256": source_hashes["backend/uv.lock"]}
        pending_receipt = output / "build.json.tmp"
        pending_receipt.write_text(json.dumps(receipt, indent=2))
        pending_receipt.replace(output / "build.json")
        print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
