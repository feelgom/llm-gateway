"""Validated control-table authority records and admission version fences."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, ClassVar, NewType, Self, final

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    model_validator,
)
from pydantic.alias_generators import to_camel

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import ConditionCheckTypeDef

OrgId = NewType("OrgId", str)
TeamId = NewType("TeamId", str)
UserSub = NewType("UserSub", str)
KeyId = NewType("KeyId", str)


def storage_integer(value: Decimal | int) -> Decimal | int:
    """DynamoDB returns Decimal; convert only integral values without truncation."""
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    return value


type Integer = Annotated[StrictInt, BeforeValidator(storage_integer)]
type Version = Annotated[Integer, Field(ge=1, le=9007199254740991)]
type Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


@final
class AccessDeniedError(Exception):
    """Safe error metadata for HTTP boundaries; never includes credential input."""

    def __init__(self, code: str = "permission_denied", status: int = 403) -> None:
        """Carry an HTTP status and safe machine-readable error code."""
        self.code = code
        self.status = status
        super().__init__(code)


class Record(BaseModel):
    """Parse control records once, preserving the public camelCase contract."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", populate_by_name=True, alias_generator=to_camel
    )


class Role(StrEnum):
    """Current organization roles."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Action(StrEnum):
    """Server-selected permission classes, never accepted from request bodies."""

    ORGANIZATION = "organization"
    BUDGET = "budget"
    ROLES = "roles"
    RECONCILE = "reconcile"
    TEAMS = "teams"
    MEMBERS = "members"
    MODELS = "models"
    KEYS = "keys"
    READ = "read"
    PLAYGROUND = "playground"


class Organization(Record):
    """Current organization state."""

    org_id: Annotated[OrgId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    name: Annotated[str, Field(min_length=1, max_length=256)]
    enabled: StrictBool
    version: Version


class Team(Organization):
    """Current team state under one organization."""

    team_id: Annotated[TeamId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class StoredOrganization(Organization):
    """Owner mutations atomically fence/update ownerCount and organization.version."""

    owner_count: Version


class TeamMembership(Record):
    """Team authority embedded in a versioned organization membership."""

    team_id: Annotated[TeamId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    is_admin: StrictBool
    enabled: StrictBool
    version: Version


class Membership(Record):
    """Current membership; every embedded team change bumps the parent version."""

    org_id: Annotated[OrgId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    user_sub: Annotated[UserSub, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    role: Role
    enabled: StrictBool
    team_memberships: tuple[TeamMembership, ...]
    version: Version

    @model_validator(mode="after")
    def unique_teams(self) -> Self:
        """Reject ambiguous team authority at the storage boundary."""
        if len({t.team_id for t in self.team_memberships}) != len(
            self.team_memberships
        ):
            msg = "duplicate team membership"
            raise ValueError(msg)
        return self


class Policy(Record):
    """Versioned budget policy; organization budgets cannot be unlimited."""

    org_id: Annotated[OrgId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    scope: Annotated[str, Field(pattern=r"^(organization|team|account|key)$")]
    subject_id: Identifier
    monthly_budget_microdollars: (
        Annotated[Integer, Field(ge=0, le=9007199254740991)] | None
    )
    rpm: Annotated[Integer, Field(ge=1, le=1000000)] | None
    version: Annotated[Integer, Field(ge=0, le=9007199254740991)]

    @model_validator(mode="after")
    def bounded_organization(self) -> Self:
        """Reject missing organization limits before any admission work."""
        if self.version == 0 and (
            self.scope != "account"
            or self.monthly_budget_microdollars is not None
            or self.rpm is not None
        ):
            msg = "version zero is only an implicit unlimited account policy"
            raise ValueError(msg)
        if self.scope == "organization" and self.monthly_budget_microdollars is None:
            msg = "organization budget must be finite"
            raise ValueError(msg)
        return self


class Key(Record):
    """Public key metadata, without the bearer credential."""

    key_id: Annotated[KeyId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    org_id: Annotated[OrgId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    team_id: Annotated[TeamId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    owner_user_sub: Annotated[UserSub, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    name: Annotated[str, Field(min_length=1, max_length=256)]
    allowed_models: tuple[Identifier, ...]
    expires_at: AwareDatetime
    enabled: StrictBool
    policy_version: Version
    version: Version


class StoredKey(Key):
    """Persistable key record; its digest is the only credential material."""

    digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class IssuedKey(Record):
    """Creation-only result; callers explicitly unwrap secret for that response."""

    record: StoredKey
    secret: SecretStr = Field(repr=False)


class ResourceScope(Record):
    """Target scope compared against current server-loaded authority."""

    org_id: Annotated[OrgId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    team_id: Annotated[TeamId, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")] | None = None
    owner_user_sub: (
        Annotated[UserSub, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")] | None
    ) = None


@dataclass(frozen=True, slots=True)
class VersionStamp:
    """Base-table identity and version consumed in the admission transaction."""

    pk: str
    sk: str
    version: int

    def condition(self, table_name: str) -> ConditionCheckTypeDef:
        """Join this check to the admission transaction, never execute it separately."""
        if self.version == 0:
            return {
                "TableName": table_name,
                "Key": {"pk": {"S": self.pk}, "sk": {"S": self.sk}},
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        return {
            "TableName": table_name,
            "Key": {"pk": {"S": self.pk}, "sk": {"S": self.sk}},
            "ConditionExpression": "#version = :version",
            "ExpressionAttributeNames": {"#version": "version"},
            "ExpressionAttributeValues": {":version": {"N": str(self.version)}},
        }


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Current authority plus all rows whose versions must remain unchanged."""

    organization: StoredOrganization
    membership: Membership
    team: Team | None
    versions: tuple[VersionStamp, ...]
    key: StoredKey | None = None


def guard_last_owner(
    current: Membership, proposed: Membership | None, active_owners: int
) -> None:
    """Caller must fence the owner count and membership versions atomically."""
    remains_owner = (
        proposed is not None and proposed.enabled and proposed.role == Role.OWNER
    )
    if (
        current.enabled
        and current.role == Role.OWNER
        and not remains_owner
        and active_owners <= 1
    ):
        msg = "last_owner"
        raise AccessDeniedError(msg, 409)
