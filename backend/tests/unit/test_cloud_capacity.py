import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from qa.cloud_capacity import ROUTER_SHA, RUNTIME_SHA, duration_handler, prepare  # noqa: E402
from qa.paid_guard import GuardError  # noqa: E402
from scripts.cleanup import RESOURCE_TYPES, digest  # noqa: E402


def test_prepare_preserves_production_entries_and_all_duration_contracts(
    tmp_path: Path,
) -> None:
    result = prepare(tmp_path, "llmgw-qa-capacity-20261020-review", "1")
    template = json.loads((tmp_path / "template.json").read_text())
    assert digest(template) == result["template_sha256"]
    resources = template["Resources"]
    assert {key: value["Type"] for key, value in resources.items()} == RESOURCE_TYPES
    assert resources["URL"]["Properties"]["AuthType"] == "NONE"
    assert resources["Router"]["Properties"]["Handler"] == "phase1800.handler"
    statements = resources["RuntimeRole"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"]
    assert {"Effect": "Deny", "Action": "bedrock:*", "Resource": "*"} in statements
    source = ROOT / "build/microvm" / f"{RUNTIME_SHA}.zip"
    with (
        zipfile.ZipFile(source) as original,
        zipfile.ZipFile(tmp_path / "runtime.zip") as qa,
    ):
        assert set(qa.namelist()) == set(original.namelist()) | {"qa_entrypoint.py"}
        for name in original.namelist():
            if name == "Dockerfile":
                assert qa.read(name).startswith(original.read(name))
            else:
                assert qa.read(name) == original.read(name)
        assert b'"/v1beta/models/' in qa.read("qa_entrypoint.py")
        assert b'"http://127.0.0.1:9090/v1beta"' in qa.read("qa_entrypoint.py")
        assert b"rssHighWaterKiBAtDispatch" in qa.read("qa_entrypoint.py")
        assert b'os.environ["QA_VM_ID"] = lifecycle.microvm_id' in qa.read(
            "qa_entrypoint.py"
        )
        _ = compile(qa.read("qa_entrypoint.py"), "qa_entrypoint.py", "exec")
    with zipfile.ZipFile(tmp_path / "router.zip") as qa:
        source_handler = qa.read("handler.mjs")
        assert hashlib.sha256(source_handler).hexdigest() == ROUTER_SHA
        for duration in (1800, 1200):
            assert qa.read(f"phase{duration}.mjs") == source_handler.replace(
                b"28800", str(duration).encode()
            )
    assert result["execution_authorized"] is False
    assert (
        json.loads((tmp_path / "create-stack-input.json").read_text())["OnFailure"]
        == "ROLLBACK"
    )


@pytest.mark.parametrize(
    "run", ["production", "llmgw-qa-cap-20261017-dlbnge", "llmgw-qa-../../unsafe"]
)
def test_prepare_rejects_nonfresh_namespace(tmp_path: Path, run: str) -> None:
    with pytest.raises(GuardError, match="invalid_capacity_run"):
        prepare(tmp_path, run, "1")
    assert list(tmp_path.iterdir()) == []


def test_prepare_rejects_overwrite_of_prior_run(tmp_path: Path) -> None:
    (tmp_path / "candidate.json").write_text("{}")
    with pytest.raises(GuardError, match="capacity_evidence_already_exists"):
        prepare(tmp_path, "llmgw-qa-capacity-20261020-review", "1")


def test_duration_rejects_partial_or_unexpected_source() -> None:
    with pytest.raises(GuardError, match="capacity_duration_contract_mismatch"):
        duration_handler(b"28800 " * 4, 1800)


def test_archive_is_repeatable(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    prepare(first, "llmgw-qa-capacity-20261020-review", "1")
    prepare(second, "llmgw-qa-capacity-20261020-review", "1")
    assert (first / "runtime.zip").read_bytes() == (second / "runtime.zip").read_bytes()
    assert zipfile.is_zipfile(io.BytesIO((first / "router.zip").read_bytes()))
