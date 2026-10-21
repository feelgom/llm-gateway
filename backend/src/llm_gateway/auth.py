"""Cognito identity verification and current control-table authorization."""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, assert_never

import jwt
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, ValidationError

from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    IssuedKey,
    Key,
    Membership,
    Record,
    ResourceScope,
    Role,
    StoredKey,
    StoredOrganization,
    Team,
    UserSub,
    VersionStamp,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
    from mypy_boto3_dynamodb.service_resource import Table


def key_digest(secret: str) -> str:
    """Reject malformed credentials before any storage lookup."""
    if re.fullmatch(r"sk-gw-[A-Za-z0-9_-]{43}", secret) is None:
        msg = "invalid_api_key"
        raise AccessDeniedError(msg, 401)
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def issue_key(metadata: Key) -> IssuedKey:
    """Return a 256-bit bearer secret once, separate from persistable metadata."""
    secret = "sk-gw-" + secrets.token_urlsafe(32)
    record = StoredKey.model_validate(
        metadata.model_dump() | {"digest": key_digest(secret)}
    )
    return IssuedKey(record=record, secret=SecretStr(secret))


class AccessClaims(BaseModel):
    """Only identity claims survive token validation; role claims are discarded."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    sub: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    iss: str
    client_id: str
    token_use: Literal["access"]
    exp: StrictInt
    scope: str


class TokenHeader(BaseModel):
    """Constrain unsigned routing metadata before choosing a trusted key."""

    kid: str
    alg: str


@dataclass(frozen=True, slots=True)
class Identity:
    """Verified Cognito subject, without organization or role assertions."""

    user_sub: UserSub


@dataclass(frozen=True, slots=True)
class CognitoVerifier:
    """Keys must originate from the configured issuer's trusted JWKS loader."""

    issuer: str
    client_id: str
    keys: Mapping[str, RSAPublicKey]

    def verify(self, token: str, scopes: frozenset[str]) -> Identity:
        """Verify Cognito access tokens and exact scope membership."""
        try:
            header = TokenHeader.model_validate(jwt.get_unverified_header(token))
            if header.alg != "RS256" or header.kid not in self.keys:
                msg = "invalid_token"
                raise AccessDeniedError(msg, 401)
            claims = AccessClaims.model_validate(
                jwt.decode(
                    token,
                    self.keys[header.kid],
                    algorithms=["RS256"],
                    issuer=self.issuer,
                    options={
                        "verify_aud": False,
                        "require": [
                            "sub",
                            "iss",
                            "exp",
                            "client_id",
                            "token_use",
                            "scope",
                        ],
                    },
                )
            )
        except (jwt.InvalidTokenError, ValidationError) as error:
            msg = "invalid_token"
            raise AccessDeniedError(msg, 401) from error
        if claims.client_id != self.client_id:
            msg = "invalid_token"
            raise AccessDeniedError(msg, 401)
        if not scopes.issubset(claims.scope.split()):
            raise AccessDeniedError
        return Identity(UserSub(claims.sub))


def require_permission(
    member: Membership, action: Action, scope: ResourceScope
) -> None:
    """Enforce organization isolation before applying the current role matrix."""
    if not member.enabled or member.org_id != scope.org_id:
        raise AccessDeniedError
    team = next(
        (
            t
            for t in member.team_memberships
            if t.team_id == scope.team_id and t.enabled
        ),
        None,
    )
    match member.role:
        case Role.OWNER:
            return
        case Role.ADMIN:
            allowed = action in {
                Action.TEAMS,
                Action.MEMBERS,
                Action.MODELS,
                Action.KEYS,
                Action.READ,
                Action.PLAYGROUND,
            }
        case Role.MEMBER:
            allowed = team is not None and (
                action == Action.READ
                or (
                    action in {Action.KEYS, Action.PLAYGROUND}
                    and scope.owner_user_sub == member.user_sub
                )
                or (
                    team.is_admin
                    and action in {Action.TEAMS, Action.MEMBERS, Action.KEYS}
                )
            )
        case _:
            assert_never(member.role)
    if not allowed:
        raise AccessDeniedError


@dataclass(frozen=True, slots=True)
class Authority:
    """Strong reads of base-table authority; never uses eventually consistent GSI."""

    table: Table

    def read[T: Record](self, identity: tuple[str, str], schema: type[T]) -> T:
        """Parse persisted records and fail closed for absent or malformed state."""
        response = self.table.get_item(
            Key={"pk": identity[0], "sk": identity[1]}, ConsistentRead=True
        )
        item = response.get("Item")
        if item is None:
            raise AccessDeniedError
        data = {
            k: v
            for k, v in item.items()
            if k not in {"pk", "sk", "orgPk", "orgSk", "ttlEpochSeconds"}
        }
        try:
            return schema.model_validate(data)
        except ValidationError as error:
            msg = "policy_unavailable"
            raise AccessDeniedError(msg, 503) from error

    def current(self, identity: Identity, scope: ResourceScope) -> AuthContext:
        """Treat requested organization/team as selectors, never as authority."""
        pk = f"ORG#{scope.org_id}"
        org = self.read((pk, "META"), StoredOrganization)
        member = self.read((pk, f"MEMBER#{identity.user_sub}"), Membership)
        team = self.read((pk, f"TEAM#{scope.team_id}"), Team) if scope.team_id else None
        if (
            not org.enabled
            or not member.enabled
            or org.org_id != scope.org_id
            or member.org_id != org.org_id
            or member.user_sub != identity.user_sub
        ):
            raise AccessDeniedError
        versions = (
            VersionStamp(pk, "META", org.version),
            VersionStamp(pk, f"MEMBER#{identity.user_sub}", member.version),
        )
        if team is not None:
            if (
                not team.enabled
                or team.org_id != org.org_id
                or team.team_id != scope.team_id
            ):
                raise AccessDeniedError
            versions += (VersionStamp(pk, f"TEAM#{team.team_id}", team.version),)
        return AuthContext(org, member, team, versions)

    def virtual_key(self, secret: str, now: datetime) -> AuthContext:
        """Recheck key owner membership and team membership on every request."""
        digest = key_digest(secret)
        try:
            key = self.read((f"KEY#{digest}", "META"), StoredKey)
        except AccessDeniedError as error:
            if error.status == HTTPStatus.FORBIDDEN:
                msg = "invalid_api_key"
                raise AccessDeniedError(msg, 401) from error
            raise
        if key.digest != digest or not key.enabled or key.expires_at <= now:
            msg = "invalid_api_key"
            raise AccessDeniedError(msg, 401)
        scope = ResourceScope(
            org_id=key.org_id, team_id=key.team_id, owner_user_sub=key.owner_user_sub
        )
        current = self.current(Identity(key.owner_user_sub), scope)
        if not any(
            t.team_id == key.team_id and t.enabled
            for t in current.membership.team_memberships
        ):
            raise AccessDeniedError
        return AuthContext(
            current.organization,
            current.membership,
            current.team,
            (*current.versions, VersionStamp(f"KEY#{digest}", "META", key.version)),
            key,
        )
