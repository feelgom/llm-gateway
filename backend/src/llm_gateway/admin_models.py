"""Validated management request and response contracts."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self, override

from pydantic import (
    AwareDatetime,
    Field,
    SecretStr,
    StrictBool,
    computed_field,
    model_validator,
)

from llm_gateway.budget import Bucket
from llm_gateway.catalog import CatalogModel, Ceiling, Money, Provider, StandardPricing
from llm_gateway.entities import Identifier, Key, Membership, Record, Role, Version


class NamedCreate(Record):
    """Create a named organization or team."""

    name: Annotated[str, Field(min_length=1, max_length=256)]


class NamedPatch(Record):
    """Versioned update with omitted values preserved."""

    expected_version: Version
    name: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    enabled: StrictBool | None = None


class TeamAssignment(Record):
    """Initial membership in an existing team."""

    team_id: Identifier
    is_admin: StrictBool


class TeamChange(TeamAssignment):
    """Explicit team state guarded by its embedded version."""

    enabled: StrictBool
    expected_version: Version


class MemberCreate(Record):
    """Assign an existing Cognito subject."""

    user_sub: Identifier
    role: Role
    team_memberships: tuple[TeamAssignment, ...]


class MemberPatch(Record):
    """Changes to current membership, never JWT authority."""

    expected_version: Version
    role: Role | None = None
    enabled: StrictBool | None = None
    team_memberships: tuple[TeamChange, ...] | None = None

    @model_validator(mode="after")
    def concrete_changes(self) -> Self:
        """Reject explicit null while preserving omitted patch fields."""
        if (
            "team_memberships" in self.model_fields_set
            and self.team_memberships is None
        ):
            message = "teamMemberships cannot be null"
            raise ValueError(message)
        return self


class MemberProfile(Record):
    """Optional directory attributes, never persisted membership authority."""

    email: str | None = None
    name: str | None = None


class MemberView(Membership, MemberProfile):
    """Authorized membership enriched with public directory attributes."""


class Me(MemberProfile):
    """Current memberships discovered through subject partition links."""

    user_sub: Identifier
    memberships: tuple[Membership, ...]


class Page[T: Record](Record):
    """Bounded page with a scope-bound continuation."""

    items: tuple[T, ...]
    next_cursor: str | None


class KeyCreate(NamedCreate):
    """Issue a key to its current authenticated team member."""

    team_id: Identifier
    owner_user_sub: Identifier
    allowed_models: Annotated[tuple[Identifier, ...], Field(min_length=1)]
    expires_at: AwareDatetime
    policy_version: Annotated[int, Field(strict=True, ge=1, le=1)]
    expected_version: Version
    target_membership_version: Version | None = None


class KeyPatch(Record):
    """Metadata-only edits; omitted fields retain their current values."""

    expected_version: Version
    name: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    allowed_models: Annotated[tuple[Identifier, ...], Field(min_length=1)] | None = None
    expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def concrete_changes(self) -> Self:
        """Reject explicit null for non-nullable key metadata."""
        if any(getattr(self, field) is None for field in self.model_fields_set):
            message = "key metadata cannot be null"
            raise ValueError(message)
        return self


class KeyCreated(Key):
    """The only response containing a bearer secret."""

    secret: str = Field(repr=False)


class PolicyWrite(Record):
    """Explicit policy replacement; money counters are never client writable."""

    scope: Annotated[str, Field(pattern=r"^(organization|team|account|key)$")]
    subject_id: Identifier
    monthly_budget_microdollars: Money | None
    rpm: Annotated[int, Field(strict=True, ge=1, le=1000000)] | None
    expected_version: Annotated[int, Field(strict=True, ge=0, le=9007199254740991)]

    @model_validator(mode="after")
    def initial_account_only(self) -> Self:
        """Only an implicit account policy can start at version zero."""
        if self.expected_version == 0 and self.scope != "account":
            message = "initial version requires account scope"
            raise ValueError(message)
        return self


class AttemptResolution(Record):
    """Owner evidence and expected revision for a previously unknown attempt."""

    expected_revision: Version
    known_cost: Money
    reason: Annotated[str, Field(min_length=1, max_length=256)]
    evidence_reference: Annotated[str, Field(min_length=1, max_length=256)]


class Balance(Bucket):
    """Expose remaining money separately from spent and retained reservations."""

    @computed_field
    @property
    @override
    def available(self) -> int | None:
        """A policy reduction can leave a negative remaining balance."""
        return super().available


class ResolutionCommand(AttemptResolution):
    """Shared operator command; HTTP obtains attempt_id from the path."""

    attempt_id: Identifier


class ModelCreate(Record):
    """Unverified configuration; HTTP cannot issue capability or price receipts."""

    alias: Identifier
    provider: Provider
    provider_model_id: str
    context_token_ceiling: Ceiling
    output_token_ceiling: Ceiling
    max_input_microdollars_per_million: Money
    max_output_microdollars_per_million: Money
    max_fixed_microdollars: Money
    max_request_microdollars: Money
    price_version: Version
    price_date: date
    credential_reference: str | None
    standard_pricing: StandardPricing | None = None
    enabled: StrictBool = False
    secret: Annotated[SecretStr, Field(min_length=1, max_length=4096)] | None = None

    @model_validator(mode="after")
    def initially_disabled(self) -> Self:
        """Creation cannot bypass operator approval and enable checks."""
        if self.enabled:
            message = "new models must be disabled"
            raise ValueError(message)
        return self


class ModelPatch(Record):
    """Only operator-approved unchanged configurations can be enabled."""

    expected_version: Version
    provider: Provider | None = None
    provider_model_id: str | None = None
    context_token_ceiling: Ceiling | None = None
    output_token_ceiling: Ceiling | None = None
    max_input_microdollars_per_million: Money | None = None
    max_output_microdollars_per_million: Money | None = None
    max_fixed_microdollars: Money | None = None
    max_request_microdollars: Money | None = None
    price_version: Version | None = None
    price_date: date | None = None
    credential_reference: str | None = None
    standard_pricing: StandardPricing | None = None
    enabled: StrictBool | None = None
    secret: Annotated[SecretStr, Field(min_length=1, max_length=4096)] | None = None

    @model_validator(mode="after")
    def concrete_changes(self) -> Self:
        """Nullable credential/pricing fields may be cleared; others may not."""
        if any(
            getattr(self, field) is None
            for field in self.model_fields_set
            - {"credential_reference", "standard_pricing"}
        ):
            message = "model configuration cannot be null"
            raise ValueError(message)
        return self


class ModelView(CatalogModel):
    """Expose proof status without changing the persisted catalog fingerprint."""

    verification_status: Literal["verified", "unverified", "expired"]

    @classmethod
    def from_catalog(cls, model: CatalogModel) -> Self:
        """Derive status locally; credentials and runtime IAM remain enable checks."""
        now = datetime.now(UTC)
        proof = model.verification
        status = "unverified"
        if (
            proof is not None
            and proof.fingerprint == model.fingerprint()
            and model.reasoning_bound_verified
            and model.price_date <= now.date()
            and proof.verified_at <= now
        ):
            status = "verified" if now < proof.valid_until else "expired"
        return cls.model_validate(model.model_dump() | {"verification_status": status})
