"""Offline AWS SDK boundary checks for the operator setup CLI."""

import argparse
import importlib.util
import warnings
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.stub import Stubber
from mypy_boto3_cognito_idp.literals import UserStatusTypeType
from mypy_boto3_cognito_idp.type_defs import AdminGetUserResponseTypeDef

SPEC = importlib.util.spec_from_file_location(
    "bootstrap_setup", Path(__file__).parents[3] / "scripts/bootstrap.py"
)
assert SPEC is not None
assert SPEC.loader is not None
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)
ACCOUNT = "111122223333"
REGION = "ap-northeast-1"
SECRET = "llm-gateway/providers/gemini"  # noqa: S105 - secret name only
ARN = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{SECRET}-abcdef"
POOL = f"{REGION}_synthetic"
EMAIL = "owner@example.invalid"


@pytest.fixture
def session() -> boto3.Session:
    return boto3.Session(
        aws_access_key_id="synthetic",
        aws_secret_access_key="synthetic",  # noqa: S106 - offline SDK fixture
        region_name=REGION,
    )


def test_secret_registration_when_absent_uses_raw_payload(
    session: boto3.Session, capsys: pytest.CaptureFixture[str]
) -> None:
    # Given: synthetic key remains in memory; SDK rejects unexpected operations.
    client = session.client("secretsmanager")
    key = "synthetic-value-for-setup-test"
    with Stubber(client) as stub:
        stub.add_client_error(
            "describe_secret",
            "ResourceNotFoundException",
            expected_params={"SecretId": SECRET},
        )
        stub.add_response(
            "create_secret",
            {"ARN": ARN, "Name": SECRET},
            {"Name": SECRET, "SecretString": key},
        )
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", return_value=key),
        ):
            # When
            result = setup.register_secret(session, SECRET)
        # Then
        assert result == {"secretArn": ARN, "created": True}
        assert key not in capsys.readouterr().out
        stub.assert_no_pending_responses()


def test_secret_registration_when_existing_preserves_value(
    session: boto3.Session,
) -> None:
    # Given
    client = session.client("secretsmanager")
    with Stubber(client) as stub:
        stub.add_response(
            "describe_secret", {"ARN": ARN, "Name": SECRET}, {"SecretId": SECRET}
        )
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", side_effect=AssertionError("prompt")),
        ):
            # When
            result = setup.register_secret(session, SECRET)
        # Then
        assert result == {"secretArn": ARN, "created": False}
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    "argv",
    [
        ["register-secret", "--account-id", "000000000000"],
        ["register-secret", "--region", "us-east-1"],
        ["register-secret", "--secret-name", "outside/gemini"],
    ],
)
def test_cli_when_scope_invalid_rejects_before_aws(argv: list[str]) -> None:
    # Given
    # When / Then
    with (
        patch.object(setup.boto3, "Session", side_effect=AssertionError("AWS")),
        pytest.raises(SystemExit) as error,
    ):
        setup.main(argv)
    assert error.value.code == 2


@pytest.mark.parametrize("value", ["", "   "])
def test_hidden_input_when_empty_rejects(value: str) -> None:
    # Given
    # When / Then
    with (
        patch.object(setup.sys.stdin, "isatty", return_value=True),
        patch.object(setup.getpass, "getpass", return_value=value),
        pytest.raises(setup.SetupError),
    ):
        setup.hidden_input("synthetic prompt")


def test_hidden_input_when_not_tty_rejects_without_read() -> None:
    # Given
    # When / Then
    with (
        patch.object(setup.sys.stdin, "isatty", return_value=False),
        patch.object(setup.getpass, "getpass", side_effect=AssertionError("read")),
        pytest.raises(setup.SetupError),
    ):
        setup.hidden_input("synthetic prompt")


def test_hidden_input_when_getpass_would_echo_rejects() -> None:
    # Given
    def fallback(prompt: str) -> None:
        warnings.warn("synthetic fallback", setup.getpass.GetPassWarning, stacklevel=2)
        message = "must not read"
        raise AssertionError(message)

    # When / Then
    with (
        patch.object(setup.sys.stdin, "isatty", return_value=True),
        patch.object(setup.getpass, "getpass", side_effect=fallback),
        pytest.raises(setup.getpass.GetPassWarning),
    ):
        setup.hidden_input("synthetic prompt")


def test_cli_when_actual_account_differs_performs_only_sts(
    session: boto3.Session,
) -> None:
    # Given
    client = session.client("sts")
    with Stubber(client) as stub:
        stub.add_response("get_caller_identity", {"Account": "000000000000"})
        # When / Then
        with (
            patch.object(setup.boto3, "Session", return_value=session),
            patch.object(session, "client", return_value=client),
            pytest.raises(SystemExit) as error,
        ):
            setup.main(["register-secret"])
        assert error.value.code == 1
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("failure", [EOFError(), KeyboardInterrupt()])
def test_cli_when_input_cancelled_has_no_create_or_leak(
    session: boto3.Session,
    capsys: pytest.CaptureFixture[str],
    failure: EOFError | KeyboardInterrupt,
) -> None:
    # Given
    sts = session.client("sts")
    secrets = session.client("secretsmanager")
    with Stubber(sts) as identity, Stubber(secrets) as stub:
        identity.add_response("get_caller_identity", {"Account": ACCOUNT})
        stub.add_client_error(
            "describe_secret",
            "ResourceNotFoundException",
            expected_params={"SecretId": SECRET},
        )
        # When / Then
        with (
            patch.object(setup.boto3, "Session", return_value=session),
            patch.object(
                session,
                "client",
                side_effect=lambda service, **kw: {
                    "sts": sts,
                    "secretsmanager": secrets,
                }[service],
            ),
            patch.object(setup, "hidden_input", side_effect=failure),
            pytest.raises(SystemExit) as error,
        ):
            setup.main(["register-secret"])
        assert error.value.code == 130
        assert capsys.readouterr().out == ""
        stub.assert_no_pending_responses()


def test_cli_when_sdk_message_contains_value_redacts_it(
    session: boto3.Session, capsys: pytest.CaptureFixture[str]
) -> None:
    # Given
    key = "synthetic-private-value"
    sts = session.client("sts")
    secrets = session.client("secretsmanager")
    with Stubber(sts) as identity, Stubber(secrets) as stub:
        identity.add_response("get_caller_identity", {"Account": ACCOUNT})
        stub.add_client_error(
            "describe_secret",
            "ResourceNotFoundException",
            expected_params={"SecretId": SECRET},
        )
        stub.add_client_error(
            "create_secret",
            "ResourceExistsException",
            key,
            expected_params={"Name": SECRET, "SecretString": key},
        )
        # When / Then
        with (
            patch.object(setup.boto3, "Session", return_value=session),
            patch.object(
                session,
                "client",
                side_effect=lambda service, **kw: {
                    "sts": sts,
                    "secretsmanager": secrets,
                }[service],
            ),
            patch.object(setup, "hidden_input", return_value=key),
            pytest.raises(SystemExit) as error,
        ):
            setup.main(["register-secret"])
        assert error.value.code == 1
        output = capsys.readouterr()
        assert key not in output.out + output.err
        assert output.out == ""
        stub.assert_no_pending_responses()


def owner_response(
    status: UserStatusTypeType = "CONFIRMED",
) -> AdminGetUserResponseTypeDef:
    return {
        "Username": EMAIL,
        "Enabled": True,
        "UserStatus": status,
        "UserAttributes": [
            {"Name": "sub", "Value": "synthetic-sub"},
            {"Name": "email", "Value": EMAIL},
        ],
    }


@pytest.mark.parametrize(
    "status", ["CONFIRMED", "FORCE_CHANGE_PASSWORD", "EXTERNAL_PROVIDER"]
)
def test_owner_when_existing_never_changes_password(
    session: boto3.Session, status: UserStatusTypeType
) -> None:
    # Given
    client = session.client("cognito-idp")
    args = argparse.Namespace(user_pool_id=POOL, email=EMAIL, command="prepare-owner")
    with Stubber(client) as stub:
        stub.add_response(
            "admin_get_user",
            owner_response(status),
            {"UserPoolId": POOL, "Username": EMAIL},
        )
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", side_effect=AssertionError("prompt")),
        ):
            # When / Then
            if status == "CONFIRMED":
                assert setup.prepare_owner(session, args) == {
                    "ownerSub": "synthetic-sub",
                    "created": False,
                }
            else:
                with pytest.raises(setup.SetupError):
                    setup.prepare_owner(session, args)
        stub.assert_no_pending_responses()


def test_owner_when_new_suppresses_mail_and_sets_supplied_password(
    session: boto3.Session,
) -> None:
    # Given
    client = session.client("cognito-idp")
    password = "Synthetic-test-password-42!"  # noqa: S105 - offline fixture
    args = argparse.Namespace(user_pool_id=POOL, email=EMAIL, command="prepare-owner")
    user = owner_response("FORCE_CHANGE_PASSWORD")
    user["Attributes"] = user.pop("UserAttributes")
    with Stubber(client) as stub:
        stub.add_client_error(
            "admin_get_user",
            "UserNotFoundException",
            expected_params={"UserPoolId": POOL, "Username": EMAIL},
        )
        stub.add_response(
            "admin_create_user",
            {"User": user},
            {
                "UserPoolId": POOL,
                "Username": EMAIL,
                "MessageAction": "SUPPRESS",
                "TemporaryPassword": password,
                "UserAttributes": [
                    {"Name": "email", "Value": EMAIL},
                    {"Name": "email_verified", "Value": "true"},
                ],
            },
        )
        stub.add_response(
            "admin_set_user_password",
            {},
            {
                "UserPoolId": POOL,
                "Username": EMAIL,
                "Password": password,
                "Permanent": True,
            },
        )
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", return_value=password),
        ):
            # When
            result = setup.prepare_owner(session, args)
        # Then
        assert result == {"ownerSub": "synthetic-sub", "created": True}
        stub.assert_no_pending_responses()


def test_owner_when_confirmation_differs_has_no_create(session: boto3.Session) -> None:
    # Given
    client = session.client("cognito-idp")
    args = argparse.Namespace(user_pool_id=POOL, email=EMAIL, command="prepare-owner")
    with Stubber(client) as stub:
        stub.add_client_error(
            "admin_get_user",
            "UserNotFoundException",
            expected_params={"UserPoolId": POOL, "Username": EMAIL},
        )
        # When / Then
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", side_effect=["one", "two"]),
            pytest.raises(setup.SetupError),
        ):
            setup.prepare_owner(session, args)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("status", ["FORCE_CHANGE_PASSWORD", "CONFIRMED"])
def test_finish_owner_when_pending_is_explicit_and_confirmed_is_protected(
    session: boto3.Session, status: UserStatusTypeType
) -> None:
    # Given
    client = session.client("cognito-idp")
    args = argparse.Namespace(user_pool_id=POOL, email=EMAIL, command="finish-owner")
    password = "Synthetic-resume-password-42!"  # noqa: S105 - offline fixture
    with Stubber(client) as stub:
        stub.add_response(
            "admin_get_user",
            owner_response(status),
            {"UserPoolId": POOL, "Username": EMAIL},
        )
        if status == "FORCE_CHANGE_PASSWORD":
            stub.add_response(
                "admin_set_user_password",
                {},
                {
                    "UserPoolId": POOL,
                    "Username": EMAIL,
                    "Password": password,
                    "Permanent": True,
                },
            )
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", return_value=password),
        ):
            # When / Then
            if status == "FORCE_CHANGE_PASSWORD":
                assert setup.prepare_owner(session, args)["ownerSub"] == "synthetic-sub"
            else:
                with pytest.raises(setup.SetupError):
                    setup.prepare_owner(session, args)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("requested_owner", ["original-owner", "different-owner"])
def test_bootstrap_when_org_exists_checks_owner_and_preserves_name(
    session: boto3.Session,
    requested_owner: str,
) -> None:
    # Given: no transaction response is allowed, so any overwrite fails the test.
    resource = session.resource("dynamodb")
    table = resource.Table("control")
    store = setup.AdminStore(table, session.client("dynamodb"), "ledger")
    org = setup.StoredOrganization(
        org_id="synthetic-org", name="Original", enabled=True, version=7, owner_count=1
    )
    item = {
        key: TypeSerializer().serialize(value)
        for key, value in org.model_dump(by_alias=True).items()
    }
    with Stubber(resource.meta.client) as stub, Stubber(store.client):
        stub.add_response(
            "get_item",
            {"Item": item},
            {
                "TableName": "control",
                "Key": {"pk": "ORG#synthetic-org", "sk": "META"},
                "ConsistentRead": True,
            },
        )
        member = {
            "orgId": "synthetic-org",
            "userSub": "original-owner",
            "role": "owner",
            "enabled": True,
            "teamMemberships": [],
            "version": 1,
        }
        stub.add_response(
            "get_item",
            {
                "Item": {
                    key: TypeSerializer().serialize(value)
                    for key, value in member.items()
                }
            }
            if requested_owner == "original-owner"
            else {},
            {
                "TableName": "control",
                "Key": {"pk": "ORG#synthetic-org", "sk": f"MEMBER#{requested_owner}"},
                "ConsistentRead": True,
            },
        )
        # When / Then: replay preserves the record only for the current owner.
        if requested_owner == "original-owner":
            result = setup.bootstrap(
                store,
                org.model_copy(update={"name": "Replacement"}),
                setup.UserSub(requested_owner),
            )
            assert result == org
        else:
            with pytest.raises(setup.SetupError, match="owner_conflict"):
                setup.bootstrap(
                    store,
                    org.model_copy(update={"name": "Replacement"}),
                    setup.UserSub(requested_owner),
                )
        stub.assert_no_pending_responses()


def test_secret_registration_when_pending_deletion_preserves_state(
    session: boto3.Session,
) -> None:
    # Given
    client = session.client("secretsmanager")
    with Stubber(client) as stub:
        stub.add_response(
            "describe_secret",
            {
                "ARN": ARN,
                "Name": SECRET,
                "DeletedDate": datetime(2026, 1, 1, tzinfo=UTC),
            },
            {"SecretId": SECRET},
        )
        # When / Then
        with (
            patch.object(session, "client", return_value=client),
            patch.object(setup, "hidden_input", side_effect=AssertionError("prompt")),
            pytest.raises(setup.SetupError),
        ):
            setup.register_secret(session, SECRET)
        stub.assert_no_pending_responses()


def test_cli_when_owner_is_existing_discovers_pool_and_returns_subject(
    session: boto3.Session,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Given: all calls cross real boto3 request/response validation, no credentials.
    sts = session.client("sts")
    cfn = session.client("cloudformation")
    cognito = session.client("cognito-idp")
    with Stubber(sts) as identity, Stubber(cfn) as stack, Stubber(cognito) as users:
        identity.add_response("get_caller_identity", {"Account": ACCOUNT})
        stack.add_response(
            "describe_stacks",
            {
                "Stacks": [
                    {
                        "StackName": "GatewayIdentity",
                        "CreationTime": datetime(2026, 1, 1, tzinfo=UTC),
                        "StackStatus": "CREATE_COMPLETE",
                        "Outputs": [{"OutputKey": "UserPoolId", "OutputValue": POOL}],
                    }
                ]
            },
            {"StackName": "GatewayIdentity"},
        )
        users.add_response(
            "admin_get_user",
            owner_response(),
            {
                "UserPoolId": POOL,
                "Username": EMAIL,
            },
        )
        with (
            patch.object(setup.boto3, "Session", return_value=session),
            patch.object(
                session,
                "client",
                side_effect=lambda service, **kw: {
                    "sts": sts,
                    "cloudformation": cfn,
                    "cognito-idp": cognito,
                }[service],
            ),
            patch.object(setup, "hidden_input", side_effect=AssertionError("prompt")),
        ):
            # When
            setup.main(["prepare-owner", "--email", EMAIL])
        # Then
        assert '"ownerSub": "synthetic-sub"' in capsys.readouterr().out
        identity.assert_no_pending_responses()
        stack.assert_no_pending_responses()
        users.assert_no_pending_responses()
