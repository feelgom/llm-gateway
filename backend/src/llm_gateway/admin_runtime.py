"""Production Cognito/JWKS composition; local fixture authentication is separate."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol, overload

import jwt
from boto3.session import Session
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey  # noqa: TC002 - Pydantic runtime schema
from mangum import Mangum
from pydantic import BaseModel, ConfigDict, ValidationError

if TYPE_CHECKING:
    from collections.abc import Generator

    from mypy_boto3_cognito_idp import CognitoIdentityProviderClient
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource

    from llm_gateway.dsql_models import AuditEvent, QueryCursor, QueryScope, UsageEvent
    from llm_gateway.usage_summary import UsageAggregate
    from llm_gateway.worker import Signer

from llm_gateway.admin import create_app
from llm_gateway.admin_credentials import CredentialClient, Credentials
from llm_gateway.admin_models import MemberProfile
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import CognitoVerifier, Identity
from llm_gateway.dsql import UsageStore, iam_connection
from llm_gateway.entities import AccessDeniedError


class AdminSession(Protocol):
    """Type the used SDK services without importing unrelated service stubs."""

    def resource(self, service_name: Literal["dynamodb"]) -> DynamoDBServiceResource:
        """Return the typed DynamoDB resource."""
        ...

    @overload
    def client(self, service_name: Literal["dynamodb"]) -> DynamoDBClient: ...

    @overload
    def client(
        self, service_name: Literal["cognito-idp"]
    ) -> CognitoIdentityProviderClient: ...

    @overload
    def client(self, service_name: Literal["dsql"]) -> Signer: ...

    @overload
    def client(self, service_name: Literal["secretsmanager"]) -> CredentialClient: ...


class SigningKey(BaseModel):
    """Validate PyJWT's untyped key attribute before cryptographic use."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        arbitrary_types_allowed=True, from_attributes=True, frozen=True
    )
    key: RSAPublicKey
    key_id: str


@dataclass(frozen=True, slots=True)
class CognitoDirectory:
    """Resolve subjects from the configured pool, not supplied identity data."""

    client: CognitoIdentityProviderClient
    pool_id: str

    def profile(self, user_sub: str) -> MemberProfile:
        """Enrich authorized subjects only; directory outages leave nullable fields."""
        try:
            result = self.client.list_users(
                UserPoolId=self.pool_id, Filter=f'sub = "{user_sub}"', Limit=2
            )
        except (BotoCoreError, ClientError):
            return MemberProfile()
        for user in result.get("Users", []):
            attributes = {a["Name"]: a.get("Value") for a in user.get("Attributes", [])}
            if attributes.get("sub") == user_sub:
                return MemberProfile(
                    email=attributes.get("email"), name=attributes.get("name")
                )
        return MemberProfile()

    def require_user(self, user_sub: str) -> None:
        """Only active existing Cognito subjects can receive membership."""
        result = self.client.list_users(
            UserPoolId=self.pool_id, Filter=f'sub = "{user_sub}"', Limit=2
        )
        if not any(
            u.get("Enabled")
            and any(
                a.get("Name") == "sub" and a.get("Value") == user_sub
                for a in u.get("Attributes", [])
            )
            for u in result.get("Users", [])
        ):
            msg = "user_not_found"
            raise AccessDeniedError(msg, 404)


@dataclass(frozen=True, slots=True)
class ProductionVerifier:
    """JWKS keys come only from the deployed Cognito issuer with bounded retrieval."""

    issuer: str
    client_id: str
    jwks: jwt.PyJWKClient

    def verify(self, token: str, scopes: frozenset[str]) -> Identity:
        """Refresh rotated keys and apply the shared access-token contract."""
        try:
            signing = SigningKey.model_validate(
                self.jwks.get_signing_key_from_jwt(token)
            )
        except (jwt.PyJWTError, ValidationError) as error:
            msg = "invalid_token"
            raise AccessDeniedError(msg, 401) from error
        return CognitoVerifier(
            self.issuer, self.client_id, {signing.key_id: signing.key}
        ).verify(token, scopes)


def application(session: AdminSession) -> Mangum:
    """Load deployment configuration without any fixture or endpoint override."""
    issuer = os.environ["COGNITO_ISSUER"]
    verifier = ProductionVerifier(
        issuer,
        os.environ["COGNITO_CLIENT_ID"],
        jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", timeout=5),
    )
    store = AdminStore(
        session.resource("dynamodb").Table(os.environ["CONTROL_TABLE"]),
        session.client("dynamodb"),
        os.environ["LEDGER_TABLE"],
    )
    directory = CognitoDirectory(
        session.client("cognito-idp"), os.environ["COGNITO_POOL_ID"]
    )

    @contextmanager
    def usage_store() -> Generator[UsageStore]:
        endpoint = os.environ.get("DSQL_ENDPOINT")
        if not endpoint:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503)
        signer = session.client("dsql")
        with iam_connection(
            endpoint,
            "gateway_admin_reader",
            lambda: signer.generate_db_connect_auth_token(Hostname=endpoint),
        ) as connection:
            yield UsageStore(connection)

    def usage(scope: QueryScope, cursor: QueryCursor | None) -> list[UsageEvent]:
        with usage_store() as projection:
            return projection.query_usage(scope, cursor)

    def summary(scope: QueryScope) -> UsageAggregate:
        with usage_store() as projection:
            return projection.summarize(scope)

    def audit(scope: QueryScope, cursor: QueryCursor | None) -> list[AuditEvent]:
        with usage_store() as projection:
            return projection.query_audit(scope, cursor)

    return Mangum(
        create_app(
            store,
            verifier.verify,
            directory.require_user,
            directory.profile,
            usage,
            usage_summary=summary,
            audit=audit,
            credentials=Credentials(
                session.client("secretsmanager"),
                os.environ.get("AWS_ACCOUNT_ID", ""),
                bedrock_iam_available=os.environ.get("BEDROCK_IAM_AVAILABLE") == "true",
            ),
        ),
        lifespan="off",
    )


handler = application(Session())
