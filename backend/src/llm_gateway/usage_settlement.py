"""Settle only complete native Gemini usage against the admitted price snapshot."""

from typing import Annotated, Literal

from pydantic import Field, StrictInt, ValidationError

from llm_gateway.catalog import PreparedCall, Provider
from llm_gateway.dsql_models import Tokens
from llm_gateway.entities import Record
from llm_gateway.events import Transition
from llm_gateway.provider_usage import UsageEvidence

type Count = Annotated[StrictInt, Field(ge=0, le=9007199254740991)]


class TextTokens(Record):
    """The gateway admits only text modalities."""

    modality: Literal["TEXT"]
    token_count: Count


class GeminiUsage(Record):
    """Parse native counts; new billing categories need an explicit contract."""

    prompt_token_count: Count
    candidates_token_count: Count
    # Proto3 implicit-presence optional categories omit zero in native JSON.
    thoughts_token_count: Count = 0
    cached_content_token_count: Count = 0
    total_token_count: Count
    service_tier: Literal["standard", "unspecified"] = "unspecified"
    tool_use_prompt_token_count: Annotated[StrictInt, Field(ge=0, le=0)] = 0
    prompt_tokens_details: list[TextTokens] | None = None
    cache_tokens_details: list[TextTokens] | None = None
    candidates_tokens_details: list[TextTokens] | None = None
    tool_use_prompt_tokens_details: list[TextTokens] | None = None


def settle_gemini(call: PreparedCall, evidence: UsageEvidence) -> Transition:
    """Return a ledger transition; unknown never releases an admitted reservation."""
    model = call.model_snapshot
    if (
        model is None
        or model.provider != Provider.GEMINI
        or model.standard_pricing is None
        or model.verification is None
        or model.verification.fingerprint != model.fingerprint()
        or call.price_version != model.price_version
        or call.model_stamp.version != model.version
        or call.model_stamp.pk != f"ORG#{model.org_id}"
        or call.model_stamp.sk != f"MODEL#{model.alias}"
        or call.provider_model != f"gemini/{model.provider_model_id}"
    ):
        return Transition(status="unknown", reason="usage_price_mismatch")
    if not evidence.complete or evidence.invalid:
        return Transition(status="unknown", reason="usage_incomplete")
    try:
        usage = GeminiUsage.model_validate(evidence.native)
    except ValidationError:
        return Transition(status="unknown", reason="usage_invalid")
    output = usage.candidates_token_count + usage.thoughts_token_count
    details = (
        (usage.prompt_tokens_details, usage.prompt_token_count),
        (usage.cache_tokens_details, usage.cached_content_token_count),
        (usage.candidates_tokens_details, usage.candidates_token_count),
        (usage.tool_use_prompt_tokens_details, usage.tool_use_prompt_token_count),
    )
    if (
        usage.total_token_count != usage.prompt_token_count + output
        or usage.cached_content_token_count > usage.prompt_token_count
        or usage.prompt_token_count > model.context_token_ceiling
        or output > min(call.output_limit, model.output_token_ceiling)
        or any(
            parts is not None and sum(p.token_count for p in parts) != count
            for parts, count in details
        )
    ):
        return Transition(status="unknown", reason="usage_inconsistent")
    price = model.standard_pricing
    numerator = (
        (usage.prompt_token_count - usage.cached_content_token_count)
        * price.input_microdollars_per_million
        + usage.cached_content_token_count * price.cached_input_microdollars_per_million
        + output * price.output_microdollars_per_million
    )
    cost = (numerator + 999999) // 1000000
    if cost > call.reservation_microdollars:
        return Transition(status="unknown", reason="usage_exceeds_reservation")
    return Transition(
        status="settled",
        known_cost=cost,
        tokens=Tokens(
            input=usage.prompt_token_count,
            output=output,
            cache_read=usage.cached_content_token_count,
            cache_write=None,
            reasoning=usage.thoughts_token_count,
        ),
    )
