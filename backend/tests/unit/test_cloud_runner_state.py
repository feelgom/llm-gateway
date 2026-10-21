"""Source/artifact gates reject stale state before any cloud access."""

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa import cloud_deployment  # noqa: E402
from qa.paid_guard import GuardError  # noqa: E402
from scripts.deploy import Manifest, sha, sources  # noqa: E402
from scripts.preflight import DeploymentError, Target  # noqa: E402


@pytest.fixture
def manifest_path(tmp_path: Path) -> Path:
    assembly = tmp_path / "assembly"
    assembly.mkdir()
    web = tmp_path / "web"
    web.mkdir()
    for name in ("GatewayData", "GatewayIdentity", "GatewayWeb", "GatewayCompute"):
        (assembly / f"{name}.template.json").write_text('{"Resources": {}}')
    (assembly / "manifest.json").write_text("{}")
    (web / "index.html").write_text("fixture")
    for name in ("microvm.zip", "preflight.json"):
        (tmp_path / name).write_text("fixture")
    (tmp_path / "review.json").write_text(
        '{"replacementCount": 0, "cloudMutations": 0}'
    )
    manifest = Manifest(
        created_at=datetime.now(UTC),
        account="111122223333",
        region="ap-northeast-1",
        base_version="1",
        sources=sources(),
        artifacts={
            str(path): sha(path) for path in tmp_path.rglob("*") if path.is_file()
        },
        assembly=str(assembly),
        web_dist=str(web),
        microvm_zip=str(tmp_path / "microvm.zip"),
        microvm_sha256=sha(tmp_path / "microvm.zip"),
        image_id="sha256:" + "a" * 64,
        image_tag="fixture",
        preflight=str(tmp_path / "preflight.json"),
        diff_review=str(tmp_path / "review.json"),
    )
    path = tmp_path / "manifest.json"
    path.write_text(manifest.model_dump_json())
    return path


@pytest.mark.parametrize(
    "mode", ["stale", "dirty", "artifact", "missing", "wrong-account"]
)
def test_stale_inputs_reject_before_any_aws_access(
    manifest_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Given: valid generated artifacts bound to current production source bytes.
    raw = json.loads(manifest_path.read_text())
    if mode == "stale":
        raw["created_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    if mode == "dirty":
        raw["sources"]["backend/src/llm_gateway/app.py"] = "0" * 64
    if mode == "artifact":
        (manifest_path.parent / "web/index.html").write_text("changed")
    if mode == "missing":
        raw["artifacts"] = {}
    if mode == "wrong-account":
        raw["account"] = "000000000000"
    manifest_path.write_text(json.dumps(raw))
    calls: list[str] = []

    def aws(target: Target, *args: str) -> dict[str, JsonValue]:
        calls.append(args[0])
        message = "AWS must not be reached"
        raise AssertionError(message)

    monkeypatch.setattr(cloud_deployment, "aws", aws)
    # When / Then
    with pytest.raises(DeploymentError):
        cloud_deployment.load(manifest_path)
    assert calls == []


def test_misleading_receipt_cannot_override_reviewed_source(
    manifest_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a success-looking deployment receipt containing a different source set.
    receipt = manifest_path.parent / "deployment.json"
    receipt.write_text(
        json.dumps(
            {
                "imageUri": "111122223333.dkr.ecr.ap-northeast-1.amazonaws.com/"
                "fixture@sha256:" + "a" * 64,
                "compute": {},
                "web": {},
                "invalidation": {},
                "sourceHashes": {"wrong.py": "a" * 64},
            }
        )
    )
    monkeypatch.setattr(cloud_deployment, "DEPLOYMENT", receipt)
    # When / Then
    with pytest.raises(GuardError, match="deployment_source_mismatch"):
        cloud_deployment.load(manifest_path)
