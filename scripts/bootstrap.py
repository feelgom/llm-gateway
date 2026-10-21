"""Run with uv run --project backend python scripts/bootstrap.py --help."""

import argparse
import getpass
import json
import re
import sys
import warnings
from pathlib import Path
from typing import Final

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from llm_gateway.admin_attempts import resolve_attempt
from llm_gateway.admin_models import PolicyWrite, ResolutionCommand
from llm_gateway.admin_organizations import Organizations
from llm_gateway.admin_policy_routes import update_policy
from llm_gateway.admin_seed import approve_model, seed_playground
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import Identity
from llm_gateway.deployment_env import env_value
from llm_gateway.entities import (
    AccessDeniedError,
    Identifier,
    Membership,
    OrgId,
    ResourceScope,
    Role,
    StoredOrganization,
    UserSub,
)
from pydantic import JsonValue, TypeAdapter, ValidationError

ACCOUNT: Final = env_value("GATEWAY_ACCOUNT")
REGION: Final = env_value("AWS_REGION", "ap-northeast-1")
PROFILE: Final = env_value("AWS_PROFILE")
SETUP_ORDER: Final = (
    "순서: register-secret → prepare-owner → organization (--owner-sub 사용)."
)
SECRET_NOTICE: Final = (
    "Provider API 키를 AWS Secrets Manager에 raw SecretString으로 저장합니다."
)
OWNER_NOTICE: Final = (
    "입력 비밀번호는 Cognito에 설정합니다. 초대 메일은 보내지 않습니다(SUPPRESS)."
)


class SetupError(RuntimeError):
    """Safe operator-facing failure; never contains credentials or SDK payloads."""


def hidden_input(prompt: str) -> str:
    """Reject redirects and getpass's echoing fallback before reading a value."""
    if not sys.stdin.isatty():
        raise SetupError("interactive_tty_required")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass(prompt)
    if not value.strip():
        raise SetupError("empty_input")
    return value


def register_secret(session: boto3.Session, name: str) -> dict[str, str | bool]:
    """Create a raw-string credential once; an existing value is never read."""
    if not re.fullmatch(r"llm-gateway/providers/[A-Za-z0-9/_+=.@-]+", name):
        raise SetupError("invalid_secret_name")
    client = session.client(
        "secretsmanager", config=Config(connect_timeout=5, read_timeout=20)
    )
    try:
        existing = client.describe_secret(SecretId=name)
    except client.exceptions.ResourceNotFoundException:
        print(
            f"{SETUP_ORDER}\n{SECRET_NOTICE}\n저장 위치: {REGION}/{ACCOUNT}/{name}",
            file=sys.stderr,
        )
        value = hidden_input("Provider API key (hidden): ")
        result = client.create_secret(Name=name, SecretString=value)
        return {"secretArn": result["ARN"], "created": True}
    if existing.get("DeletedDate"):
        raise SetupError("secret_pending_deletion")
    return {"secretArn": existing["ARN"], "created": False}


def prepare_owner(
    session: boto3.Session, args: argparse.Namespace
) -> dict[str, str | bool]:
    """Create without mail; existing users keep their password and attributes."""
    client = session.client(
        "cognito-idp", config=Config(connect_timeout=5, read_timeout=20)
    )
    created = False
    password = None
    try:
        user = client.admin_get_user(UserPoolId=args.user_pool_id, Username=args.email)
    except client.exceptions.UserNotFoundException:
        if args.command == "finish-owner":
            raise SetupError("owner_missing") from None
        print(
            f"{SETUP_ORDER}\n{OWNER_NOTICE}\nUser pool: {args.user_pool_id}",
            file=sys.stderr,
        )
        password = hidden_input("Owner password (hidden): ")
        if password != hidden_input("Confirm owner password (hidden): "):
            raise SetupError("password_confirmation_mismatch")
        user = client.admin_create_user(
            UserPoolId=args.user_pool_id,
            Username=args.email,
            UserAttributes=[
                {"Name": "email", "Value": args.email},
                {"Name": "email_verified", "Value": "true"},
            ],
            TemporaryPassword=password,
            MessageAction="SUPPRESS",
        )["User"]
        created = True
    if not user.get("Enabled"):
        raise SetupError("owner_disabled")
    attributes = {
        a["Name"]: a.get("Value", "")
        for a in user.get("UserAttributes", user.get("Attributes", []))
    }
    owner = UserSub(TypeAdapter(Identifier).validate_python(attributes.get("sub")))
    if attributes.get("email") != args.email:
        raise SetupError("owner_email_mismatch")
    if args.command == "finish-owner":
        if user.get("UserStatus") != "FORCE_CHANGE_PASSWORD":
            raise SetupError("owner_password_already_set")
        print(
            f"{SETUP_ORDER}\n{OWNER_NOTICE}\nUser pool: {args.user_pool_id}",
            file=sys.stderr,
        )
        password = hidden_input("Owner password (hidden): ")
        if password != hidden_input("Confirm owner password (hidden): "):
            raise SetupError("password_confirmation_mismatch")
    if password is not None:
        client.admin_set_user_password(
            UserPoolId=args.user_pool_id,
            Username=args.email,
            Password=password,
            Permanent=True,
        )
    elif user.get("UserStatus") != "CONFIRMED":
        raise SetupError("owner_pending_password_use_finish_owner")
    return {"ownerSub": owner, "created": created}


def bootstrap(
    store: AdminStore, org: StoredOrganization, owner: UserSub
) -> StoredOrganization:
    """Only a matching active owner can replay an existing organization seed."""
    try:
        existing = store.authority.read(
            (f"ORG#{org.org_id}", "META"), StoredOrganization
        )
    except AccessDeniedError as error:
        if error.status != 403:
            raise
        try:
            return Organizations(store).initialize(org, Identity(owner))
        except AccessDeniedError as error:
            if error.status != 409:
                raise
            existing = store.authority.read(
                (f"ORG#{org.org_id}", "META"), StoredOrganization
            )
    try:
        member = store.authority.read(
            (f"ORG#{org.org_id}", f"MEMBER#{owner}"), Membership
        )
    except AccessDeniedError as error:
        if error.status != 403:
            raise
        raise SetupError("owner_conflict") from None
    if (
        member.role != Role.OWNER
        or not member.enabled
        or member.user_sub != owner
        or member.org_id != org.org_id
    ):
        raise SetupError("owner_conflict")
    return existing


def main(argv: list[str] | None = None) -> None:
    """Keep legacy owner-sub invocation; add independent credential setup steps."""
    parser = argparse.ArgumentParser(description=__doc__, epilog=SETUP_ORDER)
    commands = parser.add_subparsers(dest="command", required=True)
    descriptions = {
        "register-secret": SECRET_NOTICE + " 기본 위치: llm-gateway/providers/gemini.",
        "prepare-owner": OWNER_NOTICE + " 기존 Owner와 비밀번호는 보존합니다.",
        "finish-owner": OWNER_NOTICE
        + " FORCE_CHANGE_PASSWORD 상태의 중단 복구만 수행합니다.",
        "organization": "기존 활성 Owner sub로 조직을 연결합니다. Owner 불일치는 owner_conflict로 거절합니다.",
        "approve-model": "검증 산출물이 일치하는 비활성 모델 revision을 승인합니다.",
        "policy": "현재 owner 권한과 정책 버전으로 명시한 microUSD 예산을 설정합니다.",
        "resolve": "현재 owner 권한과 revision·증빙으로 unknown 비용을 정산합니다.",
    }
    for command, description in descriptions.items():
        child = commands.add_parser(
            command, help=description, description=description, epilog=SETUP_ORDER
        )
        child.add_argument("--account-id", default=ACCOUNT)
        child.add_argument("--region", default=REGION)
        if command == "register-secret":
            child.add_argument("--secret-name", default="llm-gateway/providers/gemini")
        else:
            child.add_argument("--user-pool-id")
            if command in {"organization", "policy", "resolve", "approve-model"}:
                for name in ("org-id", "owner-sub"):
                    child.add_argument(f"--{name}", required=True)
                child.add_argument("--control-table")
                child.add_argument("--ledger-table")
                if command == "organization":
                    child.add_argument("--name", required=True)
                    child.add_argument(
                        "--playground",
                        action="store_true",
                        help="초기 팀·정책·검증 모델을 멱등 설정합니다. 기존 예산은 보존합니다.",
                    )
                elif command == "approve-model":
                    child.add_argument("--config", type=Path, required=True)
                    child.add_argument("--expected-version", type=int, required=True)
                elif command == "policy":
                    child.add_argument(
                        "--scope",
                        choices=("organization", "team", "key"),
                        required=True,
                    )
                    child.add_argument("--subject-id", required=True)
                    for name in (
                        "monthly-budget-microdollars",
                        "rpm",
                        "expected-version",
                    ):
                        child.add_argument(f"--{name}", type=int, required=True)
                else:
                    for name in ("attempt-id", "reason", "evidence-reference"):
                        child.add_argument(f"--{name}", required=True)
                    for name in ("known-cost", "expected-revision"):
                        child.add_argument(f"--{name}", type=int, required=True)
            else:
                child.add_argument("--email", default=env_value("GATEWAY_OWNER_EMAIL"))
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0].startswith("--") and arguments[0] != "--help":
        arguments.insert(0, "organization")
    args = parser.parse_args(arguments)
    if not re.fullmatch(r"\d{12}", ACCOUNT) or not PROFILE.strip():
        parser.error("missing_or_invalid_deployment_environment")
    if REGION != "ap-northeast-1":
        parser.error("unsupported_deployment_region")
    if args.account_id != ACCOUNT or args.region != REGION:
        parser.error("account_or_region_mismatch")
    if args.command == "register-secret" and not re.fullmatch(
        r"llm-gateway/providers/[A-Za-z0-9/_+=.@-]+", args.secret_name
    ):
        parser.error("invalid_secret_name")
    if args.command in {"prepare-owner", "finish-owner"} and not re.fullmatch(
        r"[^\s@]+@[^\s@]+\.[^\s@]+", args.email
    ):
        parser.error("invalid_email")
    try:
        session = boto3.Session(profile_name=PROFILE, region_name=REGION)
        if session.client("sts").get_caller_identity()["Account"] != ACCOUNT:
            raise SetupError("account_mismatch")
        if args.command == "register-secret":
            result = register_secret(session, args.secret_name)
        else:
            if not args.user_pool_id:
                args.user_pool_id = stack_output(
                    session, "GatewayIdentity", "UserPoolId"
                )
            if not re.fullmatch(r"ap-northeast-1_[A-Za-z0-9]+", args.user_pool_id):
                raise SetupError("invalid_user_pool_region")
            if args.command in {"organization", "policy", "resolve", "approve-model"}:
                args.control_table = args.control_table or stack_output(
                    session, "GatewayData", "ControlTableName"
                )
                args.ledger_table = args.ledger_table or stack_output(
                    session, "GatewayData", "LedgerTableName"
                )
                result = (
                    initialize_organization(session, args)
                    if args.command == "organization"
                    else operate(session, args)
                )
            else:
                result = prepare_owner(session, args)
    except SetupError as error:
        parser.exit(1, f"setup: {error}\n")
    except (KeyboardInterrupt, EOFError):
        parser.exit(130, "setup: cancelled; rerun to inspect existing state\n")
    except (getpass.GetPassWarning, OSError):
        parser.exit(1, "setup: secure_input_or_io_unavailable\n")
    except (BotoCoreError, ClientError, ValidationError, AccessDeniedError):
        # SDK errors can contain submitted credentials; never print their text.
        parser.exit(
            1, "setup: request_failed; rerun safely, pending owner uses finish-owner\n"
        )
    print(json.dumps(result))


def stack_output(session: boto3.Session, stack: str, key: str) -> str:
    """Discover resource names from the deployed stack in the verified account."""
    response = session.client("cloudformation").describe_stacks(StackName=stack)
    outputs = response["Stacks"][0].get("Outputs", [])
    for output in outputs:
        if output["OutputKey"] == key:
            return output["OutputValue"]
    raise SetupError("stack_output_missing")


def operator_store(
    session: boto3.Session, args: argparse.Namespace
) -> tuple[AdminStore, UserSub]:
    """Verify an active Cognito subject before current domain authorization."""
    if not all(
        re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", name)
        for name in (args.control_table, args.ledger_table)
    ):
        raise SetupError("invalid_table_name")
    owner = UserSub(TypeAdapter(Identifier).validate_python(args.owner_sub))
    users = session.client("cognito-idp").list_users(
        UserPoolId=args.user_pool_id, Filter=f'sub = "{owner}"', Limit=2
    )
    if not any(
        user.get("Enabled")
        and any(
            a.get("Name") == "sub" and a.get("Value") == owner
            for a in user.get("Attributes", [])
        )
        for user in users.get("Users", [])
    ):
        raise SetupError("existing_enabled_cognito_subject_required")
    store = AdminStore(
        session.resource("dynamodb").Table(args.control_table),
        session.client("dynamodb"),
        args.ledger_table,
    )
    return store, owner


def initialize_organization(
    session: boto3.Session, args: argparse.Namespace
) -> dict[str, str | int]:
    """Validate the existing enabled subject before the atomic organization seed."""
    store, owner = operator_store(session, args)
    org = StoredOrganization(
        org_id=OrgId(args.org_id),
        name=args.name,
        enabled=True,
        version=1,
        owner_count=1,
    )
    result = bootstrap(store, org, owner)
    if getattr(args, "playground", False):
        seed_playground(
            store,
            Identity(owner),
            Path(__file__).resolve().parents[1] / "config/models.playground.json",
            org_id=result.org_id,
        )
    return {"orgId": result.org_id, "version": result.version}


def operate(session: boto3.Session, args: argparse.Namespace) -> JsonValue:
    """Use current owner authority and the same domain mutations as authenticated HTTP."""
    store, owner = operator_store(session, args)
    context = store.authority.current(
        Identity(owner), ResourceScope(org_id=OrgId(args.org_id))
    )
    if args.command == "approve-model":
        approved = approve_model(
            store,
            Identity(owner),
            args.config,
            org_id=args.org_id,
            expected_version=args.expected_version,
        )
        return {
            "orgId": approved.org_id,
            "alias": approved.alias,
            "version": approved.version,
        }
    if args.command == "policy":
        result = update_policy(
            store,
            context,
            PolicyWrite(
                scope=args.scope,
                subject_id=args.subject_id,
                monthly_budget_microdollars=args.monthly_budget_microdollars,
                rpm=args.rpm,
                expected_version=args.expected_version,
            ),
        )
    else:
        result = resolve_attempt(
            store,
            context,
            ResolutionCommand(
                attempt_id=args.attempt_id,
                expected_revision=args.expected_revision,
                known_cost=args.known_cost,
                reason=args.reason,
                evidence_reference=args.evidence_reference,
            ),
        )
    return TypeAdapter(JsonValue).validate_json(result.model_dump_json(by_alias=True))


if __name__ == "__main__":
    main()
