"""Versioned provider configuration and exact conservative reservation bounds."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Annotated, assert_never

from pydantic import AwareDatetime, Field, StrictBool

from llm_gateway.catalog_request import ChatRequest
from llm_gateway.entities import Identifier, Integer, Record, Version, VersionStamp

type Money = Annotated[Integer, Field(ge=0, le=9007199254740991)]
type Ceiling = Annotated[Integer, Field(ge=1, le=9007199254740991)]


class CatalogError(ValueError):
    """Safe error code for the HTTP adapter; contains no provider input."""


class Provider(StrEnum):
    """Supported SDK provider routes."""

    BEDROCK = "bedrock"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    OPENROUTER = "openrouter"


class Verification(Record):
    """Internal server-issued receipt, never accepted from ModelCreate/Patch."""

    fingerprint: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    verified_at: AwareDatetime
    valid_until: AwareDatetime
    evidence_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    sources: Annotated[tuple[str, ...], Field(min_length=1)]


class StandardPricing(Record):
    """Actual standard billing rates, covered by the model's price receipt."""

    input_microdollars_per_million: Money
    output_microdollars_per_million: Money
    cached_input_microdollars_per_million: Money


class CatalogModel(Record):
    """Public Model fields plus an internal configuration-bound verification."""

    org_id: Identifier
    alias: Identifier
    provider: Provider
    provider_model_id: Annotated[
        str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")
    ]
    context_token_ceiling: Ceiling
    output_token_ceiling: Ceiling
    max_input_microdollars_per_million: Money
    max_output_microdollars_per_million: Money
    max_fixed_microdollars: Money
    max_request_microdollars: Money
    price_version: Version
    price_date: date
    credential_reference: (
        Annotated[
            str,
            Field(
                pattern=r"^arn:aws:secretsmanager:ap-northeast-1:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+$"
            ),
        ]
        | None
    )
    reasoning_bound_verified: StrictBool
    enabled: StrictBool
    version: Version
    verification: Verification | None = None
    standard_pricing: StandardPricing | None = None

    def fingerprint(self) -> str:
        """Invalidate receipts when any price, capability or credential changes."""
        raw = self.model_dump_json(exclude={"verification", "enabled"})
        return sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Readiness:
    """Current server credential availability and injected UTC clock."""

    now: datetime
    available_secrets: frozenset[str]
    bedrock_iam_available: bool


@dataclass(frozen=True, slots=True)
class PreparedCall:
    """Admission must fence model_stamp and authority before dispatching once."""

    request: ChatRequest
    provider_model: str
    reservation_microdollars: int
    model_stamp: VersionStamp
    price_version: int
    credential_reference: str | None
    output_limit: int
    model_snapshot: CatalogModel | None = None


def validate_enable(model: CatalogModel, readiness: Readiness) -> None:
    """Admin enable and admission share current server verification requirements."""
    proof = model.verification
    if (
        proof is None
        or proof.fingerprint != model.fingerprint()
        or readiness.now.tzinfo is None
        or not proof.verified_at <= readiness.now < proof.valid_until
        or model.price_date > readiness.now.date()
        or not model.reasoning_bound_verified
        or "://" in model.provider_model_id
    ):
        msg = "verification_unavailable"
        raise CatalogError(msg)
    match model.provider:
        case Provider.BEDROCK:
            credentials_ready = (
                readiness.bedrock_iam_available and model.credential_reference is None
            )
        case (
            Provider.OPENAI | Provider.ANTHROPIC | Provider.GEMINI | Provider.OPENROUTER
        ):
            credentials_ready = (
                model.credential_reference in readiness.available_secrets
            )
        case _:
            assert_never(model.provider)
    if not credentials_ready:
        msg = "missing_secret"
        raise CatalogError(msg)


def prepare_call(
    model: CatalogModel, request: ChatRequest, readiness: Readiness
) -> PreparedCall:
    """Validate current configuration and reserve every allowed billed category."""
    if not model.enabled or model.alias != request.model:
        msg = "model_unavailable"
        raise CatalogError(msg)
    validate_enable(model, readiness)
    output = (
        request.max_completion_tokens
        or request.max_tokens
        or min(4096, model.output_token_ceiling)
    )
    if output > min(model.output_token_ceiling, model.context_token_ceiling):
        msg = "output_ceiling_exceeded"
        raise CatalogError(msg)
    numerator = (
        model.context_token_ceiling * model.max_input_microdollars_per_million
        + output * model.max_output_microdollars_per_million
    )
    bound = (numerator + 999999) // 1000000 + model.max_fixed_microdollars
    if bound > model.max_request_microdollars:
        msg = "request_cost_ceiling_exceeded"
        raise CatalogError(msg)
    return PreparedCall(
        request=request.model_copy(
            deep=True,
            update={
                "model": f"{model.provider.value}/{model.provider_model_id}",
                "max_tokens": None,
                "max_completion_tokens": output,
            },
        ),
        provider_model=f"{model.provider.value}/{model.provider_model_id}",
        reservation_microdollars=bound,
        model_stamp=VersionStamp(
            f"ORG#{model.org_id}", f"MODEL#{model.alias}", model.version
        ),
        price_version=model.price_version,
        credential_reference=model.credential_reference,
        output_limit=output,
        model_snapshot=model,
    )
