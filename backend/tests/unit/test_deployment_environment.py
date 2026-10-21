import json
import os
import sys
from pathlib import Path

import pytest

from llm_gateway import deployment_env
from llm_gateway.admin_seed import SeedConfig, verified_model
from llm_gateway.entities import AccessDeniedError
from tests.model_receipt import model_config

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts import preflight  # noqa: E402


def test_dotenv_is_data_and_process_environment_takes_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".env"
    path.write_text("CHECK_SETTING='${HOME} $(echo unsafe)'\n")
    monkeypatch.setattr(deployment_env, "ENV_FILE", path)
    monkeypatch.delenv("CHECK_SETTING", raising=False)
    assert deployment_env.env_value("CHECK_SETTING") == "${HOME} $(echo unsafe)"
    assert "CHECK_SETTING" not in os.environ
    monkeypatch.setenv("CHECK_SETTING", "explicit")
    assert deployment_env.env_value("CHECK_SETTING") == "explicit"
    monkeypatch.setenv("CHECK_SETTING", "")
    with pytest.raises(ValueError, match=r"^missing_environment:CHECK_SETTING$"):
        deployment_env.required_env("CHECK_SETTING")


@pytest.mark.parametrize("setting", ["ACCOUNT", "PROFILE"])
def test_missing_setting_rejects_before_aws(
    tmp_path: Path, setting: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preflight, setting, "")
    monkeypatch.setattr(sys, "argv", ["preflight.py", "--evidence", str(tmp_path)])
    monkeypatch.setattr(preflight, "aws", forbid_cloud)
    assert preflight.main() == 1
    failure = json.loads((tmp_path / "failure.json").read_text())
    assert failure["reason"] == "missing_or_invalid_deployment_environment"
    assert failure["cloudMutations"] == 0
    assert not (tmp_path / "identity.json").exists()


def forbid_cloud(*_args: object) -> None:
    pytest.fail("configuration rejection must happen before AWS access")


def test_cli_override_cannot_switch_the_configured_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "preflight.py",
            "--account-id",
            "999999999999",
            "--evidence",
            str(tmp_path),
        ],
    )
    monkeypatch.setattr(preflight, "aws", forbid_cloud)
    assert preflight.main() == 1
    assert json.loads((tmp_path / "failure.json").read_text())["reason"] == (
        "wrong_account_region_or_profile"
    )


def test_environment_reference_keeps_the_model_fingerprint_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = model_config(tmp_path)
    raw = json.loads(path.read_text())
    reference = os.environ["GATEWAY_GEMINI_SECRET_ARN"]
    raw["model"]["credentialReference"] = "${GATEWAY_GEMINI_SECRET_ARN}"
    parsed = SeedConfig.model_validate(raw)
    assert parsed.model.credential_reference == reference
    assert parsed.model.fingerprint() == parsed.model_fingerprint
    path.write_text(json.dumps(raw))
    assert verified_model(path, "org").credential_reference == reference
    monkeypatch.setenv("GATEWAY_GEMINI_SECRET_ARN", reference + "-changed")
    with pytest.raises(AccessDeniedError, match="verification_unavailable"):
        verified_model(path, "org")
    monkeypatch.setenv("GATEWAY_GEMINI_SECRET_ARN", "")
    with pytest.raises(AccessDeniedError, match="verification_unavailable"):
        verified_model(path, "org")
