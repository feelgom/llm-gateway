"""Real localhost model API and DynamoDB transactions; no provider/AWS calls."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from llm_gateway.admin import create_app
from llm_gateway.admin_credentials import Credentials
from llm_gateway.admin_seed import approve_model, seed_playground
from llm_gateway.admin_store import AdminStore, Mutation
from llm_gateway.auth import Identity
from llm_gateway.catalog import CatalogModel
from llm_gateway.entities import AccessDeniedError, UserSub
from tests.integration.playground_admin_fixture import (
    API,
    ROOT,
    Fixture,
    admin_fixture,
    operator_cli,
)
from tests.model_receipt import model_config

REFERENCE = (
    "arn:aws:secretsmanager:ap-northeast-1:111122223333:secret:"
    "llm-gateway/providers/org/model-abcdef"
)


@pytest.fixture
def state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Fixture]:
    evidence = tmp_path
    client = Mock()
    client.describe_secret.side_effect = lambda **kw: {"ARN": kw["SecretId"]}
    client.create_secret.side_effect = lambda **kw: {
        "ARN": "arn:aws:secretsmanager:ap-northeast-1:111122223333:secret:"
        + kw["Name"]
        + "-abcdef"
    }
    monkeypatch.setattr(
        admin_fixture,
        "create_app",
        lambda *args: create_app(
            *args, credentials=Credentials(client, "111122223333")
        ),
    )
    with admin_fixture.fixture(evidence) as fixture:
        fixture.initialize()
        fixture.secret_client = client
        fixture.request(
            "POST",
            API + "/members",
            201,
            json={"userSub": "member", "role": "member", "teamMemberships": []},
        )
        yield fixture


def body(alias: str = "new-model", provider: str = "gemini") -> dict:
    config = json.loads((ROOT / "config/models.playground.json").read_text())["model"]
    for field in ["orgId", "version", "reasoningBoundVerified", "verification"]:
        config.pop(field, None)
    return config | {
        "alias": alias,
        "provider": provider,
        "enabled": False,
        "credentialReference": None if provider == "bedrock" else REFERENCE,
    }


def approval_config(state: Fixture, alias: str) -> Path:
    config = json.loads(model_config(state.evidence).read_text())
    model = CatalogModel.model_validate(
        config["model"]
        | body(alias)
        | {"orgId": "org", "version": 1, "reasoningBoundVerified": True}
    )
    config["model"] = model.model_dump(mode="json", by_alias=True)
    config["modelFingerprint"] = model.fingerprint()
    folder = state.evidence / "config"
    folder.mkdir(exist_ok=True)
    path = folder / "approval.json"
    path.write_text(json.dumps(config))
    return path


def test_full_lifecycle(state: Fixture) -> None:
    for provider in ["bedrock", "openai", "anthropic", "gemini", "openrouter"]:
        created = state.request(
            "POST", API + "/models", 201, json=body(provider, provider)
        )
        assert not created["enabled"]
        assert not created["reasoningBoundVerified"]
        assert "verification" not in created
        assert created["verificationStatus"] == "unverified"
    path = API + "/models/gemini"
    state.request("PATCH", path, 503, json={"expectedVersion": 1, "enabled": True})
    operator_cli(
        state,
        [
            "approve-model",
            "--config",
            str(approval_config(state, "gemini")),
            "--expected-version",
            "1",
        ],
    )
    approved = state.store.authority.read(("ORG#org", "MODEL#gemini"), CatalogModel)
    assert approved.version == 2
    assert not approved.enabled
    state.request("PATCH", path, json={"expectedVersion": 2, "enabled": True})
    state.request("DELETE", path + "?expectedVersion=3", 204)
    result = state.request("PATCH", path, json={"expectedVersion": 4, "enabled": True})
    assert result["enabled"]
    assert result["version"] == 5
    assert result["verificationStatus"] == "verified"
    state.request("PATCH", path, 409, json={"expectedVersion": 4, "enabled": False})
    changed = state.request(
        "PATCH", path, json={"expectedVersion": 5, "outputTokenCeiling": 100}
    )
    assert not changed["enabled"]
    assert not changed["reasoningBoundVerified"]
    assert changed["verificationStatus"] == "unverified"
    state.request("PATCH", path, 503, json={"expectedVersion": 6, "enabled": True})
    audit = json.dumps(state.client.scan(TableName="ledger")["Items"])
    assert all(
        action in audit
        for action in ["model_created", "model_updated", "model_disabled"]
    )
    with pytest.raises(AccessDeniedError):
        approve_model(
            state.store,
            Identity(UserSub("owner")),
            state.evidence / "config/approval.json",
            org_id="org",
            expected_version=6,
        )


def test_rejects_untrusted_inputs_and_authority(state: Fixture) -> None:
    for extra in [
        {"verification": {}},
        {"reasoningBoundVerified": True},
        {"enabled": True},
        {"enabled": 0},
        {"contextTokenCeiling": True},
        {"providerModelId": "https://evil.invalid"},
        {"secret": ""},
    ]:
        state.request("POST", API + "/models", 400, json=body() | extra)
    for reference in [
        REFERENCE.replace("/org/", "/other/"),
        REFERENCE.replace("111122223333", "123456789012"),
        REFERENCE.replace("ap-northeast-1", "us-east-1"),
    ]:
        state.request(
            "POST",
            API + "/models",
            400,
            json=body() | {"credentialReference": reference},
        )
    state.request("POST", API + "/models", 403, subject="member", json=body())
    state.request("POST", "/admin/organizations/other/models", 403, json=body())
    state.request("POST", API + "/models", 201, json=body())
    state.request("POST", API + "/models", 409, json=body())
    for extra in [
        {"verification": {}},
        {"reasoningBoundVerified": True},
        {"provider": None},
        {"alias": "changed"},
    ]:
        state.request(
            "PATCH", API + "/models/new-model", 400, json={"expectedVersion": 1} | extra
        )
    state.secret_client.create_secret.assert_not_called()


def test_write_only_secret_and_compensation(state: Fixture) -> None:
    secret = "synthetic-private-material"  # noqa: S105 - synthetic leak marker
    created = state.request(
        "POST",
        API + "/models",
        201,
        json=body() | {"credentialReference": None, "secret": secret},
    )
    reference = created["credentialReference"]
    state.request(
        "POST",
        API + "/models",
        409,
        json=body() | {"credentialReference": None, "secret": secret},
    )
    deleted = state.secret_client.delete_secret.call_args.kwargs["SecretId"]
    assert deleted != reference
    state.request("GET", API + "/models")
    for table in ["control", "ledger"]:
        assert secret not in json.dumps(state.client.scan(TableName=table)["Items"])
    assert secret not in json.dumps(state.requests)
    state.secret_client.get_secret_value.assert_not_called()
    state.secret_client.put_secret_value.assert_not_called()
    state.secret_client.create_secret.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": secret}}, "CreateSecret"
    )
    state.request(
        "PATCH",
        API + "/models/new-model",
        503,
        json={"expectedVersion": 1, "secret": secret},
    )
    assert (
        state.store.authority.read(
            ("ORG#org", "MODEL#new-model"), CatalogModel
        ).credential_reference
        == reference
    )


@pytest.mark.parametrize("target", ["MEMBER#owner", "META", "MODEL#new-model"])
def test_fences_current_role_and_revision(
    state: Fixture, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    state.request("POST", API + "/models", 201, json=body())
    before = state.client.scan(TableName="ledger")["Count"]
    original = AdminStore.commit

    def race(store: AdminStore, mutation: Mutation) -> None:
        state.store.table.update_item(
            Key={"pk": "ORG#org", "sk": target},
            UpdateExpression="SET enabled = :off ADD #v :one",
            ExpressionAttributeNames={"#v": "version"},
            ExpressionAttributeValues={":one": 1, ":off": False},
        )
        original(store, mutation)

    monkeypatch.setattr(AdminStore, "commit", race)
    state.request(
        "PATCH",
        API + "/models/new-model",
        409,
        json={"expectedVersion": 1, "secret": "synthetic-private-material"},
    )
    state.secret_client.delete_secret.assert_called_once()
    assert state.client.scan(TableName="ledger")["Count"] == before


def test_cleanup_failure_is_safe_and_traceable(
    state: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    state.request("POST", API + "/models", 201, json=body())
    marker = "synthetic-secret-must-not-appear"
    state.secret_client.delete_secret.side_effect = ClientError(
        {"Error": {"Code": "Denied", "Message": marker}}, "DeleteSecret"
    )
    state.request(
        "POST",
        API + "/models",
        503,
        json=body() | {"credentialReference": None, "secret": marker},
    )
    reference = state.secret_client.delete_secret.call_args.kwargs["SecretId"]
    assert reference in caplog.text
    assert marker not in caplog.text
    assert marker not in json.dumps(state.requests)
    assert (
        state.store.authority.read(
            ("ORG#org", "MODEL#new-model"), CatalogModel
        ).credential_reference
        == REFERENCE
    )
    (state.evidence / "safe-cleanup-log.txt").write_text(caplog.text)


def test_approval_and_enable_fail_closed(state: Fixture) -> None:
    state.request("POST", API + "/models", 201, json=body())
    config = approval_config(state, "new-model")
    with pytest.raises(AccessDeniedError, match="version_conflict"):
        approve_model(
            state.store,
            Identity(UserSub("owner")),
            config,
            org_id="org",
            expected_version=2,
        )
    with pytest.raises(AccessDeniedError):
        approve_model(
            state.store,
            Identity(UserSub("member")),
            config,
            org_id="org",
            expected_version=1,
        )
    approve_model(
        state.store,
        Identity(UserSub("owner")),
        config,
        org_id="org",
        expected_version=1,
    )
    state.secret_client.describe_secret.side_effect = ClientError(
        {"Error": {"Code": "ResourceNotFoundException"}}, "DescribeSecret"
    )
    state.request(
        "PATCH",
        API + "/models/new-model",
        503,
        json={"expectedVersion": 2, "enabled": True},
    )
    state.secret_client.describe_secret.side_effect = lambda **kw: {
        "ARN": kw["SecretId"]
    }
    state.store.table.update_item(
        Key={"pk": "ORG#org", "sk": "MODEL#new-model"},
        UpdateExpression="SET outputTokenCeiling = :different",
        ExpressionAttributeValues={":different": 123},
    )
    state.request(
        "PATCH",
        API + "/models/new-model",
        503,
        json={"expectedVersion": 2, "enabled": True},
    )
    artifact = next(iter(json.loads(config.read_text())["artifacts"]))
    (state.evidence / artifact).write_text("changed artifact")
    with pytest.raises(AccessDeniedError, match="verification_unavailable"):
        approve_model(
            state.store,
            Identity(UserSub("owner")),
            config,
            org_id="org",
            expected_version=2,
        )


def test_existing_verified_legacy_credential_can_reenable(state: Fixture) -> None:
    seed_playground(
        state.store,
        Identity(UserSub("owner")),
        model_config(state.evidence / "seed"),
        org_id="org",
    )
    path = API + "/models/gemini-default"
    state.request("DELETE", path + "?expectedVersion=1", 204)
    result = state.request("PATCH", path, json={"expectedVersion": 2, "enabled": True})
    assert result["enabled"]
    assert result["version"] == 3
    state.request(
        "POST",
        API + "/models",
        400,
        json=body() | {"credentialReference": result["credentialReference"]},
    )

    rotated = state.request(
        "PATCH",
        path,
        json={"expectedVersion": 3, "secret": "synthetic-private-material"},
    )
    assert not rotated["enabled"]
    assert rotated["verificationStatus"] == "unverified"
    assert "/providers/org/" in rotated["credentialReference"]


def test_uncertain_commit_retains_only_new_reference(
    state: Fixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    original = AdminStore.commit

    def lost_response(store: AdminStore, mutation: Mutation) -> None:
        original(store, mutation)
        raise EndpointConnectionError(endpoint_url="https://synthetic.invalid")

    monkeypatch.setattr(AdminStore, "commit", lost_response)
    marker = "synthetic-private-material"
    state.request(
        "POST",
        API + "/models",
        503,
        json=body() | {"credentialReference": None, "secret": marker},
    )
    stored = state.store.authority.read(("ORG#org", "MODEL#new-model"), CatalogModel)
    assert not stored.enabled
    assert stored.credential_reference in caplog.text
    assert marker not in caplog.text
    assert marker not in json.dumps(state.requests)
    state.secret_client.delete_secret.assert_not_called()
    (state.evidence / "safe-uncertain-log.txt").write_text(caplog.text)


def test_public_verification_status_without_secret_calls(state: Fixture) -> None:
    seed_playground(
        state.store,
        Identity(UserSub("owner")),
        model_config(state.evidence / "seed"),
        org_id="org",
    )
    model = state.store.authority.read(
        ("ORG#org", "MODEL#gemini-default"), CatalogModel
    )
    fingerprint = model.fingerprint()
    items = state.request("GET", API + "/models")["items"]
    assert items[0]["verificationStatus"] == "verified"
    assert "verification" not in items[0]
    assert (
        state.store.authority.read(
            ("ORG#org", "MODEL#gemini-default"), CatalogModel
        ).fingerprint()
        == fingerprint
    )
    state.secret_client.describe_secret.assert_not_called()
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    state.store.table.update_item(
        Key={"pk": "ORG#org", "sk": "MODEL#gemini-default"},
        UpdateExpression="SET verification.validUntil = :expired",
        ExpressionAttributeValues={":expired": yesterday},
    )
    assert (
        state.request("GET", API + "/models")["items"][0]["verificationStatus"]
        == "expired"
    )
    state.store.table.update_item(
        Key={"pk": "ORG#org", "sk": "MODEL#gemini-default"},
        UpdateExpression="SET outputTokenCeiling = :changed",
        ExpressionAttributeValues={":changed": 123},
    )
    assert (
        state.request("GET", API + "/models")["items"][0]["verificationStatus"]
        == "unverified"
    )
    state.secret_client.describe_secret.assert_not_called()
