import ast
import json
import subprocess
import sys
from pathlib import Path

from tests.unit.test_cloud_capacity_state import creation_input
from tests.unit.test_cloud_cleanup import owned_manifest

ROOT = Path(__file__).resolve().parents[3]
PHASES = (
    ROOT
    / ".omo/evidence/serverless-llm-gateway/resume-20261020"
    / "cloud-capacity-preparation/local_phases.py"
)


def test_local_capture_cli_emits_existing_cleanup_manifest(tmp_path: Path) -> None:
    candidate, receipt = creation_input()
    request = tmp_path / "request.json"
    output = tmp_path / "response.json"
    request.write_text(json.dumps({"candidate": candidate, "receipt": receipt}))
    result = subprocess.run(  # noqa: S603 - fixed synthetic test child
        [
            sys.executable,
            str(PHASES),
            "capture",
            "--input",
            str(request),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(output.read_text())
    assert response["cloud_verified"] is False
    assert response["cleanup_plan"]["deleteStackId"] == response["manifest"]["stack_id"]


def test_local_seed_cli_never_persists_virtual_key(tmp_path: Path) -> None:
    key = tmp_path / "key"
    key.write_text("sk-gw-" + "a" * 43)
    key.chmod(0o600)
    request = tmp_path / "request.json"
    output = tmp_path / "response.json"
    request.write_text(
        json.dumps(
            {
                "manifest": owned_manifest().model_dump(mode="json"),
                "key_file": str(key),
            }
        )
    )
    result = subprocess.run(  # noqa: S603 - fixed synthetic test child
        [
            sys.executable,
            str(PHASES),
            "seed",
            "--input",
            str(request),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert len(json.loads(output.read_text())["put_items"]) == 8
    assert key.read_text() not in output.read_text() + result.stdout + result.stderr


def test_render_cli_produces_mcp_top_level_await_without_cloud_access(
    tmp_path: Path,
) -> None:
    request = tmp_path / "request.json"
    output = tmp_path / "phase.py"
    request.write_text(
        json.dumps(
            {
                "phase": "observe",
                "manifest": owned_manifest().model_dump(mode="json"),
            }
        )
    )
    result = subprocess.run(  # noqa: S603 - fixed synthetic test child
        [
            sys.executable,
            str(PHASES),
            "render",
            "--input",
            str(request),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    _ = compile(
        output.read_text(), str(output), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    )
    assert "result = await phase(" in output.read_text()


def test_collect_cli_requires_root_execution_release(tmp_path: Path) -> None:
    request = tmp_path / "request.json"
    output = tmp_path / "response.json"
    request.write_text(
        json.dumps(
            {
                "manifest": owned_manifest().model_dump(mode="json"),
                "url": "https://not-dispatched.invalid",
            }
        )
    )
    result = subprocess.run(  # noqa: S603 - fixed synthetic test child
        [
            sys.executable,
            str(PHASES),
            "collect",
            "--input",
            str(request),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "execution_not_released" in result.stderr
    assert not output.exists()
