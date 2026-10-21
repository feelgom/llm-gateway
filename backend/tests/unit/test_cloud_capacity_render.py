from __future__ import annotations

import copy
import json
import runpy
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest

if TYPE_CHECKING:
    from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa import cloud_capacity_render as renderer  # noqa: E402
from scripts import cleanup  # noqa: E402

from tests.unit import test_cloud_capacity_mcp as mcp  # noqa: E402
from tests.unit.test_cloud_cleanup import (  # noqa: E402
    FakeAWS,
    owned_manifest,
    template,
)


@pytest.fixture
def prepared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    source = (renderer.CAPACITY / "candidate-h2/mcp_phases.py").read_text()
    for name in ("candidate-h1", "candidate-final", "candidate-h2"):
        (tmp_path / name).mkdir()
    _ = (tmp_path / "candidate-h1/candidate.json").write_text(
        json.dumps({"template_sha256": cleanup.digest(template())})
    )
    _ = (tmp_path / "candidate-final/template.json").write_text(json.dumps(template()))
    _ = (tmp_path / "candidate-h2/mcp_phases.py").write_text(source)
    monkeypatch.setattr(renderer, "CAPACITY", tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "mode",
    ["plan", "terminate", "delete", "changed-template", "changed-manifest",
     "changed-plan", "wrong-token", "foreign-vm", "unapproved"],
)
def test_h2_remote_guards(
    prepared: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    manifest = owned_manifest()
    fake = FakeAWS(manifest)
    request = {
        "phase": "cleanup-plan" if mode == "plan" else "cleanup-terminate",
        "manifest": manifest.model_dump(mode="json"),
        "rootApproved": mode != "unapproved",
        "reviewed_plan": cleanup.plan(manifest),
    }
    if mode in {"delete", "changed-plan"}:
        request["phase"] = "cleanup-delete"
        fake.states = dict.fromkeys(fake.states, "TERMINATED")
    path = prepared / "rendered.py"
    _ = path.write_text(renderer.render_source(request))
    monkeypatch.setattr(mcp, "PHASES", path)
    if mode == "changed-template":
        fake.bad_template = True
    if mode == "changed-manifest":
        request["manifest"]["creation_token"] += "-changed"
    if mode == "changed-plan":
        request["reviewed_plan"]["deleteStackId"] += "-changed"
    if mode == "wrong-token":
        fake.token = "changed-" + "token"
    if mode == "foreign-vm":
        fake.extra_vm = True
    calls = []
    if mode not in {"plan", "terminate", "delete"}:
        with pytest.raises(
            ValueError,
            match=r"template_changed|manifest_changed|cleanup_plan_changed|"
            r"original_creation_token|vm_inventory|execution_not_released",
        ):
            mcp.run_phase(fake, request, calls)
        assert fake.mutations == []
    else:
        result = mcp.run_phase(fake, request, calls)
        if mode == "plan":
            assert result == cleanup.plan(manifest)
        else:
            operation = "DeleteStack" if mode == "delete" else "TerminateMicrovm"
            assert calls.count(operation) == (1 if mode == "delete" else 2)


@pytest.mark.parametrize("target", ["template", "manifest", "create"])
def test_h2_local_hash_validation(prepared: Path, target: str) -> None:
    manifest = owned_manifest().model_dump(mode="json")
    request = {"manifest": manifest}
    if target == "template":
        _ = (prepared / "candidate-final/template.json").write_text("{}")
    elif target == "manifest":
        manifest["template_sha256"] = "0" * 64
    else:
        request = {
            "candidate": {"template_sha256": cleanup.digest(template())},
            "create_input": {"TemplateBody": "{}"},
        }
    with pytest.raises(ValueError, match="template_changed"):
        renderer.render_source(request)


def test_h2_normalization_distinguishes_boolean_from_integer(
    prepared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = owned_manifest()
    request = {"phase": "cleanup-plan", "manifest": manifest.model_dump(mode="json")}
    request["manifest"]["comparison_probe"] = True
    with pytest.raises(ValueError, match="extra_forbidden"):
        renderer.render_source(request)
    boolean_template = template() | {"comparison_probe": True}
    _ = (prepared / "candidate-final/template.json").write_text(
        json.dumps(boolean_template)
    )
    _ = (prepared / "candidate-h1/candidate.json").write_text(
        json.dumps({"template_sha256": cleanup.digest(boolean_template)})
    )
    candidate = {"template_sha256": cleanup.digest(boolean_template)}
    changed = copy.deepcopy(boolean_template)
    changed["comparison_probe"] = 1
    with pytest.raises(ValueError, match="create_template_changed"):
        renderer.render_source(
            {
                "candidate": candidate,
                "create_input": {"TemplateBody": json.dumps(changed)},
            }
        )


@pytest.mark.parametrize("changed", [False, True])
def test_h2_create_rejects_remote_boolean_integer_change(
    prepared: Path, *, changed: bool
) -> None:
    original = template() | {"comparison_probe": True}
    digest = cleanup.digest(original)
    _ = (prepared / "candidate-final/template.json").write_text(json.dumps(original))
    _ = (prepared / "candidate-h1/candidate.json").write_text(
        json.dumps({"template_sha256": digest})
    )
    request = {
        "phase": "create",
        "rootApproved": True,
        "upload_versions_verified": True,
        "candidate": {
            "run": "qa-synthetic",
            "creation_token": "synthetic",
            "template_sha256": digest,
        },
        "create_input": {
            "StackName": "qa-synthetic",
            "ClientRequestToken": "synthetic",
            "OnFailure": "ROLLBACK",
            "TemplateBody": json.dumps(original),
        },
    }
    path = prepared / "create.py"
    _ = path.write_text(renderer.render_source(request))
    if changed:
        altered = original | {"comparison_probe": 1}
        request["create_input"]["TemplateBody"] = json.dumps(altered)
    mutations = []

    async def call_boto3(**kwargs: JsonValue) -> dict[str, JsonValue]:
        if kwargs["operation_name"] == "GetCallerIdentity":
            return {"Account": "111122223333"}
        mutations.append(kwargs)
        return {"StackId": "synthetic"}

    namespace = runpy.run_path(str(path), init_globals={"call_boto3": call_boto3})
    if changed:
        with pytest.raises(ValueError, match="create_input_changed"):
            anyio.run(namespace["phase"], request)
        assert mutations == []
    else:
        assert anyio.run(namespace["phase"], request) == {"StackId": "synthetic"}
        assert len(mutations) == 1
