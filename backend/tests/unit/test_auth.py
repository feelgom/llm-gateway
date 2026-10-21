import hashlib
from datetime import UTC, datetime, timedelta

import boto3
import jwt
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.stub import Stubber
from cryptography.hazmat.primitives.asymmetric import rsa
from mypy_boto3_dynamodb.service_resource import Table

from llm_gateway.auth import (
    Authority,
    CognitoVerifier,
    issue_key,
    key_digest,
    require_permission,
)
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    IssuedKey,
    Key,
    Membership,
    ResourceScope,
)


@pytest.fixture
def records() -> dict:
    return {
        "org": {
            "orgId": "org",
            "name": "Org",
            "enabled": True,
            "version": 1,
            "ownerCount": 1,
        },
        "team": {
            "orgId": "org",
            "teamId": "team",
            "name": "Team",
            "enabled": True,
            "version": 2,
        },
        "member": {
            "orgId": "org",
            "userSub": "user",
            "role": "member",
            "enabled": True,
            "version": 3,
            "teamMemberships": [
                {"teamId": "team", "isAdmin": False, "enabled": True, "version": 4}
            ],
        },
    }


def key_template() -> Key:
    return Key.model_validate(
        {
            "keyId": "key",
            "orgId": "org",
            "teamId": "team",
            "ownerUserSub": "user",
            "name": "Key",
            "allowedModels": ["model"],
            "expiresAt": "2099-01-01T00:00:00Z",
            "enabled": True,
            "policyVersion": 1,
            "version": 1,
        }
    )


def test_key_when_issued_has_only_digest_in_storage() -> None:
    # Given / When
    issued = issue_key(key_template())
    secret = issued.secret.get_secret_value()
    # Then
    assert len(secret) == 49
    assert issued.record.digest == hashlib.sha256(secret.encode()).hexdigest()
    assert secret not in issued.record.model_dump_json()
    assert secret not in repr(issued)
    assert secret not in issued.model_dump_json()
    assert issue_key(key_template()).record.digest != issued.record.digest


def authority_reads(stubber: Stubber, records: dict, issued: IssuedKey) -> None:
    serializer = TypeSerializer()
    rows = [
        (
            f"KEY#{issued.record.digest}",
            "META",
            issued.record.model_dump(mode="json", by_alias=True),
        ),
        ("ORG#org", "META", records["org"]),
        ("ORG#org", "MEMBER#user", records["member"]),
        ("ORG#org", "TEAM#team", records["team"]),
    ]
    for pk, sk, row in rows:
        stubber.add_response(
            "get_item",
            {"Item": {k: serializer.serialize(v) for k, v in row.items()}},
            {
                "TableName": "control",
                "Key": {"pk": pk, "sk": sk},
                "ConsistentRead": True,
            },
        )


def table() -> Table:
    credential = "synthetic"
    return boto3.resource(
        "dynamodb",
        region_name="ap-northeast-1",
        aws_access_key_id="synthetic",
        aws_secret_access_key=credential,
    ).Table("control")


def test_valid_member_and_key(records: dict) -> None:
    # Given
    issued, control = issue_key(key_template()), table()
    with Stubber(control.meta.client) as stubber:
        authority_reads(stubber, records, issued)
        # When
        context = Authority(control).virtual_key(
            issued.secret.get_secret_value(), datetime.now(UTC)
        )
        # Then
        assert context.membership.user_sub == "user"
        assert [s.version for s in context.versions] == [1, 3, 2, 1]
        assert context.key.allowed_models == ("model",)
        stubber.assert_no_pending_responses()


@pytest.mark.parametrize(
    ("target", "changes"),
    [
        ("org", {"enabled": False}),
        ("team", {"enabled": False}),
        ("member", {"enabled": False}),
        ("member", {"teamMemberships": []}),
        ("team", {"orgId": "other"}),
    ],
)
def test_revoked_or_cross_org_authority(
    records: dict, target: str, changes: dict
) -> None:
    # Given
    records[target].update(changes)
    issued, control = issue_key(key_template()), table()
    with Stubber(control.meta.client) as stubber:
        authority_reads(stubber, records, issued)
        # When / Then
        with pytest.raises(AccessDeniedError) as error:
            Authority(control).virtual_key(
                issued.secret.get_secret_value(), datetime.now(UTC)
            )
        assert error.value.status == 403


def test_expired_key(records: dict) -> None:
    # Given
    issued, control = issue_key(key_template()), table()
    with Stubber(control.meta.client) as stubber:
        authority_reads(stubber, records, issued)
        # When / Then
        with pytest.raises(AccessDeniedError) as error:
            Authority(control).virtual_key(
                issued.secret.get_secret_value(), datetime(2099, 1, 1, tzinfo=UTC)
            )
        assert error.value.status == 401


@pytest.mark.parametrize(
    "secret", ["", "sk-gw-short", "Bearer sk-gw-" + "a" * 43, "sk-gw-" + "☃" * 43]
)
def test_key_when_malformed(secret: str) -> None:
    # Given / When / Then
    with pytest.raises(AccessDeniedError):
        key_digest(secret)


@pytest.fixture
def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def claims() -> dict:
    return {
        "iss": "https://cognito-idp.ap-northeast-1.amazonaws.com/pool",
        "client_id": "client",
        "token_use": "access",
        "sub": "user",
        "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        "scope": "gateway/read gateway/write",
        "role": "owner",
        "orgId": "attacker",
    }


def verifier(signing_key: rsa.RSAPrivateKey) -> CognitoVerifier:
    return CognitoVerifier(
        issuer=claims()["iss"],
        client_id="client",
        keys={"local": signing_key.public_key()},
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "wrong"},
        {"client_id": "wrong"},
        {"token_use": "id"},
        {"exp": 1},
        {"scope": "gateway/reader"},
        {"sub": ""},
        {"exp": "9999999999"},
    ],
)
def test_jwt_when_expired_or_invalid(
    signing_key: rsa.RSAPrivateKey, changes: dict
) -> None:
    # Given
    token = jwt.encode(
        claims() | changes, signing_key, algorithm="RS256", headers={"kid": "local"}
    )
    # When / Then
    with pytest.raises(AccessDeniedError):
        verifier(signing_key).verify(token, frozenset({"gateway/read"}))


@pytest.mark.parametrize("token", ["garbage", "e30.e30.", "", "a.b.c"])
def test_jwt_when_malformed(signing_key: rsa.RSAPrivateKey, token: str) -> None:
    # Given / When / Then
    with pytest.raises(AccessDeniedError):
        verifier(signing_key).verify(token, frozenset({"gateway/read"}))


def test_jwt_when_signature_is_wrong(signing_key: rsa.RSAPrivateKey) -> None:
    # Given
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(claims(), stranger, algorithm="RS256", headers={"kid": "local"})
    # When / Then
    with pytest.raises(AccessDeniedError):
        verifier(signing_key).verify(token, frozenset({"gateway/read"}))


def test_stale_jwt_role_is_not_authority(
    signing_key: rsa.RSAPrivateKey, records: dict
) -> None:
    # Given
    token = jwt.encode(
        claims(), signing_key, algorithm="RS256", headers={"kid": "local"}
    )
    # When
    identity = verifier(signing_key).verify(token, frozenset({"gateway/read"}))
    # Then
    assert identity.user_sub == "user"
    assert not hasattr(identity, "role")
    with pytest.raises(AccessDeniedError):
        require_permission(
            Membership.model_validate(records["member"]),
            Action.ORGANIZATION,
            ResourceScope(org_id="org"),
        )


@pytest.mark.parametrize(
    ("role", "team_admin", "action", "allowed"),
    [
        ("owner", False, Action.ORGANIZATION, True),
        ("admin", False, Action.ORGANIZATION, False),
        ("admin", False, Action.MEMBERS, True),
        ("member", False, Action.MEMBERS, False),
        ("member", True, Action.MEMBERS, True),
        ("member", True, Action.MODELS, False),
        ("member", False, Action.KEYS, True),
        ("member", False, Action.READ, True),
    ],
)
def test_role_matrix(
    records: dict, role: str, action: Action, *, team_admin: bool, allowed: bool
) -> None:
    # Given
    records["member"]["role"] = role
    records["member"]["teamMemberships"][0]["isAdmin"] = team_admin
    member = Membership.model_validate(records["member"])
    scope = ResourceScope(org_id="org", team_id="team", owner_user_sub="user")
    # When / Then
    if allowed:
        require_permission(member, action, scope)
    else:
        with pytest.raises(AccessDeniedError):
            require_permission(member, action, scope)
