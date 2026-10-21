"""Metadata-only storage boundaries matching the shared usage and audit contracts."""

from datetime import datetime, timedelta
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

from llm_gateway.entities import Identifier, Record, Version

type Counter = Annotated[StrictInt, Field(ge=0, le=9007199254740991)]
type ShortText = Annotated[str, Field(min_length=1, max_length=256)]


def _utc_datetime(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        message = "event timestamp must be UTC"
        raise ValueError(message)
    return value


type UTCDateTime = Annotated[AwareDatetime, AfterValidator(_utc_datetime)]


class Tokens(Record):
    """Categories overlap; consumers must not sum them into total tokens."""

    input: Counter | None
    output: Counter | None
    cache_read: Counter | None
    cache_write: Counter | None
    reasoning: Counter | None


class UsageEvent(Record):
    """Validated SQS metadata; raw request/response fields are forbidden."""

    schema_version: Annotated[StrictInt, Field(ge=1, le=1)]
    event_id: Identifier
    attempt_id: Identifier
    request_id: Identifier
    revision: Version
    org_id: Identifier
    team_id: Identifier
    key_id: Identifier
    user_id: Identifier
    provider: Literal["bedrock", "openai", "anthropic", "gemini", "openrouter"]
    model: Identifier
    price_version: Version
    tokens: Tokens
    known_cost: Counter | None
    reserved_cost: Counter
    confidence: Literal["confirmed", "unknown", "admin_adjusted"]
    status: Literal["reserved", "dispatched", "settled", "unknown", "released"]
    created_at: UTCDateTime
    updated_at: UTCDateTime
    account_budget_applied: StrictBool = False
    billing_month: Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
    latency_ms: Counter | None
    ttft_ms: Counter | None
    error_code: (
        Literal[
            "invalid_request",
            "invalid_api_key",
            "permission_denied",
            "rate_limit_exceeded",
            "budget_exceeded",
            "gateway_capacity_exceeded",
            "provider_error",
            "runtime_unavailable",
            "policy_unavailable",
            "pricing_unavailable",
            "timeout",
            "client_disconnected",
            "internal_error",
        ]
        | None
    )

    @model_validator(mode="after")
    def cost_state(self) -> Self:
        """Unknown usage must not masquerade as zero confirmed cost."""
        invalid = (
            (
                self.status == "unknown"
                and (self.known_cost is not None or self.confidence != "unknown")
            )
            or (
                self.status == "settled"
                and (self.known_cost is None or self.confidence == "unknown")
            )
            or (self.status == "released" and self.known_cost != 0)
        )
        if invalid:
            message = "inconsistent usage cost state"
            raise ValueError(message)
        return self


class AuditValues(Record):
    """Only versions and money are permitted in audit before/after values."""

    version: Version | None = None
    known_cost: Counter | None = None
    reserved_cost: Counter | None = None

    @model_validator(mode="after")
    def required_values_when_present(self) -> Self:
        """Preserve OpenAPI's distinction between an absent value and explicit null."""
        if ("version" in self.model_fields_set and self.version is None) or (
            "reserved_cost" in self.model_fields_set and self.reserved_cost is None
        ):
            message = "version and reservedCost cannot be null when present"
            raise ValueError(message)
        return self


class AuditEvent(Record):
    """The public OpenAPI Audit shape, without arbitrary resource snapshots."""

    event_id: Identifier
    org_id: Identifier
    actor_user_sub: Identifier
    action: Literal[
        "organization_created",
        "organization_updated",
        "organization_disabled",
        "team_created",
        "team_updated",
        "team_disabled",
        "membership_created",
        "membership_updated",
        "membership_disabled",
        "key_created",
        "key_updated",
        "key_revoked",
        "model_created",
        "model_updated",
        "model_disabled",
        "policy_updated",
        "attempt_resolved",
    ]
    target_id: Identifier
    created_at: UTCDateTime
    before: AuditValues | None
    after: AuditValues | None
    reason: ShortText | None
    evidence_reference: ShortText | None


class QueryScope(Record):
    """Server-authorized filters; route handlers still enforce current membership."""

    org_id: Identifier
    start: AwareDatetime
    end: AwareDatetime
    team_id: Identifier | None = None
    key_id: Identifier | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=100)] = 50

    @model_validator(mode="after")
    def bounded_window(self) -> Self:
        """Bound a query to ninety days, with an exclusive end."""
        if not timedelta(0) < self.end - self.start <= timedelta(days=90):
            message = "query window must be within 90 days"
            raise ValueError(message)
        return self


class QueryCursor(Record):
    """Bind keyset position to every filter to prevent cross-scope reuse."""

    scope: QueryScope
    created_at: AwareDatetime
    record_id: Identifier
    resource: Literal["usage", "audit"] = "usage"
